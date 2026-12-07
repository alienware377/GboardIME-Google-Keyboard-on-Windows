package com.gboardrelay;

import android.app.Activity;
import android.app.admin.DevicePolicyManager;
import android.content.ComponentName;
import android.content.Context;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.KeyEvent;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.view.inputmethod.InputMethodManager;
import android.view.View;
import android.view.MotionEvent;
import android.widget.TextView;
import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.PrintWriter;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;

/**
 * GboardRelay — bridges Gboard IME input to a Windows host via TCP.
 *
 * Protocol (newline-delimited):
 *   TEXT:<chars>   — forward these characters
 *   DEL:<n>        — send n backspaces
 *   KEY:ENTER      — send Enter
 *   KEY:TAB        — send Tab
 *   PING           keepalive, both ways (the host sends one every 5 s)
 */
public class MainActivity extends Activity {

    private static final int HOST_PORT = 9876;
    private static final String HOST_ADDR = "127.0.0.1";
    private static final int CONNECT_TIMEOUT_MS = 5000;
    private static final int SILENCE_TIMEOUT_MS = 15000;   // host PINGs every 5 s
    private static final int RECONNECT_MS = 2000;           // wait between tries while the host is up
    private static final int RECONNECT_MAX_MS = 10000;      // ... and when it stays down
    private static final int FAST_RETRIES = 5;              // tries at RECONNECT_MS before backing off
    private static final int MAX_BATCH = 64;                // commands joined into one write

    private RelayEditText inputField;
    private Handler mainHandler;
    private ExecutorService ioExecutor;
    /** Single-threaded so wire commands are written in the EXACT order they're
     *  produced. A multi-threaded pool races DEL/TEXT writes out of order, which
     *  jumbles corrections, swipe spacing, and commit-then-delete sequences. */
    private ExecutorService sendExecutor;
    /** Commands waiting for sendExecutor. Several are often pending at once (a swipe
     *  commits as DEL + TEXT), so one task writes everything queued so far in a single
     *  socket write. Only that one thread removes from it, so the order is kept. */
    private final ConcurrentLinkedQueue<String> sendQueue = new ConcurrentLinkedQueue<>();

    private volatile PrintWriter socketOut;
    private volatile Socket activeSocket;
    private volatile boolean linkUp;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);
        // Paint the window (and the status/nav-bar regions) the same dark slate as the
        // input field, so the hidden-bar / cutout insets never show as a black strip
        // above the box. Must run before/with hideSystemBars().
        final int SLATE = 0xFF263238;
        getWindow().setBackgroundDrawable(new android.graphics.drawable.ColorDrawable(SLATE));
        // Colour the bars SLATE (not transparent): in Lock Task / kiosk mode the system
        // keeps a status bar on screen and the app's immersive hide doesn't always stick,
        // so a transparent bar shows as a black band. Slate makes it blend with the input
        // field, so there's no visible black bar even when the bar is forced on.
        getWindow().setStatusBarColor(SLATE);
        getWindow().setNavigationBarColor(SLATE);
        hideSystemBars();   // after setContentView: needs the decor view / insets controller

        inputField = findViewById(R.id.input_field);
        TextView exitKioskBtn = findViewById(R.id.exit_kiosk_btn);
        exitKioskBtn.setOnClickListener(v -> toggleKiosk(exitKioskBtn));
        // Restore the dimmed look after a recreation (see kioskActive) so the button
        // does not come back looking "on" while kiosk is actually off.
        exitKioskBtn.setAlpha(kioskActive ? 1.0f : 0.5f);
        mainHandler = new Handler(Looper.getMainLooper());
        ioExecutor = Executors.newCachedThreadPool();
        sendExecutor = Executors.newSingleThreadExecutor();

        // Forward Gboard's actual InputConnection operations (commit, composing,
        // delete, swipe-delete) straight to the Windows host — no fragile diff.
        inputField.setSender(this::sendCmd);

        // Only re-pin if the user has not deliberately left kiosk. Switching the
        // navigation overlay is a CONFIGURATION CHANGE, so this activity is destroyed
        // and recreated moments after the eject button turns kiosk off. Calling
        // enterKioskMode() unconditionally here re-pinned it immediately, which made
        // the button look like it did nothing (and left the next tap toggling the
        // wrong way). kioskActive is static so it survives that recreation.
        if (kioskActive) enterKioskMode();
        showKeyboard();
        connectLoop();
    }

    // ── Lock Task (kiosk) mode ──────────────────────────────────────────────────

    /** If this app has been made Device Owner
     *  (`adb shell dpm set-device-owner com.gboardrelay/.RelayAdminReceiver`),
     *  whitelist itself and pin into Lock Task mode. That fully disables Home,
     *  Recents, and the gesture-nav swipe-up, so the keyboard can't be accidentally
     *  swiped away. If we're not Device Owner, this is a harmless no-op. */
    private void enterKioskMode() {
        try {
            DevicePolicyManager dpm =
                    (DevicePolicyManager) getSystemService(Context.DEVICE_POLICY_SERVICE);
            ComponentName admin = new ComponentName(this, RelayAdminReceiver.class);
            if (dpm != null && dpm.isDeviceOwnerApp(getPackageName())) {
                dpm.setLockTaskPackages(admin, new String[]{ getPackageName() });
                // NOTE: do NOT call setLockTaskFeatures(LOCK_TASK_FEATURE_NONE) here.
                // On this image it also engaged screen-capture protection, which made
                // capture-backed surfaces - the text-selection handles, magnifier and
                // the Copy/Paste floating toolbar - render as BLACK BOXES (and broke
                // adb screencap). Default lock-task features keep those working; the
                // black status-bar band is handled by colouring the bars slate.
                try { dpm.setLockTaskFeatures(admin,
                        DevicePolicyManager.LOCK_TASK_FEATURE_GLOBAL_ACTIONS); } catch (Exception ignored2) {}
            }
            // startLockTask() works when the package is lock-task-whitelisted (above);
            // otherwise it falls back to screen-pinning (which shows a confirm dialog),
            // so only call it when we're whitelisted as Device Owner.
            if (dpm != null && dpm.isLockTaskPermitted(getPackageName())) {
                startLockTask();
            }
        } catch (Exception ignored) {
            // Not provisioned as Device Owner — keyboard still works normally.
        }
    }

    /** Tracks whether we're currently pinned in Lock Task mode (only meaningful when
     *  Device Owner). Toggled by the on-screen eject button. */
    /** STATIC on purpose: toggling the navigation overlay is a configuration change,
     *  so this activity is recreated right after the eject button runs. A per-instance
     *  field would reset to true on that recreation and the app would re-pin itself. */
    private static boolean kioskActive = true;

    /** Toggle Lock Task (kiosk) mode from the on-screen eject button. Exiting lets
     *  Home / Recents / gesture-nav work again so the user can leave the app or move
     *  it; tapping again re-pins it. No-op (other than the toast) if we're not the
     *  Device Owner, since Lock Task was never engaged. */
    private void toggleKiosk(TextView btn) {
        try {
            DevicePolicyManager dpm =
                    (DevicePolicyManager) getSystemService(Context.DEVICE_POLICY_SERVICE);
            boolean owner = dpm != null && dpm.isDeviceOwnerApp(getPackageName());
            if (kioskActive) {
                try { stopLockTask(); } catch (Exception ignored) {}
                kioskActive = false;
                // Leaving kiosk must also restore navigation GESTURES. They are forced
                // off while pinned (three-button overlay) because with the navigation
                // bar hidden the keyboard sits in the swipe-up-from-bottom home strip,
                // and that gesture escapes Lock Task. Flipping the overlay needs shell
                // permissions this app does not hold, so the Windows host does it for us.
                sendCmd("NAV:GESTURE");
                btn.setText("⏏");
                btn.setAlpha(0.5f);
                android.widget.Toast.makeText(this,
                        owner ? "Kiosk off — Home/Recents gestures enabled"
                              : "Not in kiosk mode (not Device Owner)",
                        android.widget.Toast.LENGTH_SHORT).show();
            } else {
                if (owner && dpm.isLockTaskPermitted(getPackageName())) {
                    startLockTask();
                }
                kioskActive = true;
                // Re-pinning: kill the gestures again, or the kiosk is escapable.
                sendCmd("NAV:BUTTON");
                btn.setText("⏏");
                btn.setAlpha(1.0f);
                android.widget.Toast.makeText(this,
                        owner ? "Kiosk on — locked to foreground"
                              : "Not Device Owner — cannot lock",
                        android.widget.Toast.LENGTH_SHORT).show();
            }
        } catch (Exception e) {
            android.util.Log.e("RELAYKIOSK", "toggleKiosk failed", e);
        }
    }

    // ── Immersive mode (hide the Android status/navigation bars) ────────────────

    /** Hide the system status + navigation bars so the relay window is all app,
     *  shortening the wasted strip at the top of the emulator. The bars stay hidden
     *  permanently — swiping from the bottom does NOT reveal the navbar or open
     *  recents/home, preventing accidental app exits. */
    private void hideSystemBars() {
        // Draw edge-to-edge: the activity content extends behind (and replaces) the
        // status + navigation bars, so there's no fixed black inset band at the top.
        if (android.os.Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
            // Render into the camera-cutout area too, so there's no reserved black
            // strip at the top of the Pixel display profile.
            WindowManager.LayoutParams lp = getWindow().getAttributes();
            lp.layoutInDisplayCutoutMode =
                    WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_ALWAYS;
            getWindow().setAttributes(lp);
            WindowInsetsController c = getWindow().getInsetsController();
            if (c != null) {
                c.hide(WindowInsets.Type.statusBars() | WindowInsets.Type.navigationBars());
                // BEHAVIOR_SHOW_BARS_BY_TOUCH only shows on touch in the bar area — prevents gesture
                // navigation from triggering recents/home on swipe-up from bottom
                c.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_BARS_BY_TOUCH);
            }
        } else {
            View decor = getWindow().getDecorView();
            decor.setSystemUiVisibility(
                    View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                  | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                  | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                  | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                  | View.SYSTEM_UI_FLAG_FULLSCREEN
                  | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);
        }
    }

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) hideSystemBars();
    }

    @Override
    public boolean dispatchKeyEvent(KeyEvent event) {
        if (event.getAction() == KeyEvent.ACTION_DOWN) {
            switch (event.getKeyCode()) {
                case KeyEvent.KEYCODE_BACK:
                    // Consume back button — prevent accidental exit
                    return true;
                case KeyEvent.KEYCODE_ENTER:
                    sendCmd("KEY:ENTER");
                    return true;
                case KeyEvent.KEYCODE_TAB:
                    sendCmd("KEY:TAB");
                    return true;
            }
        }
        return super.dispatchKeyEvent(event);
    }

    @Override
    public boolean dispatchTouchEvent(MotionEvent event) {
        // Block all touches in the bottom gesture-nav area (~80px) to prevent swipe-up
        // from opening recents/app switcher. This intercepts BEFORE the system gesture
        // handler sees the touch, at the earliest dispatch point.
        float bottomThreshold = getWindow().getDecorView().getHeight() - 80;
        if (event.getY() > bottomThreshold) {
            // Block the gesture — return true to consume and prevent system handling
            return true;
        }
        return super.dispatchTouchEvent(event);
    }

    // ── Networking ───────────────────────────────────────────────────────────

    private void connectLoop() {
        ioExecutor.submit(() -> {
            int misses = 0;   // sessions in a row that ended without a word from the host
            while (!Thread.currentThread().isInterrupted()) {
                Socket s = new Socket();
                boolean heard = false;
                try {
                    s.connect(new InetSocketAddress(HOST_ADDR, HOST_PORT), CONNECT_TIMEOUT_MS);
                    s.setTcpNoDelay(true);
                    // The host sends PING every few seconds. Silence for longer than this
                    // means the adb tunnel died half-way: our end still looks connected to
                    // adbd while the host side is gone, so readLine would wait forever and
                    // typing would stop reaching Windows. Time out and reconnect instead.
                    s.setSoTimeout(SILENCE_TIMEOUT_MS);
                    activeSocket = s;
                    socketOut = new PrintWriter(s.getOutputStream(), true);
                    noteConnection(true);

                    // Read ACK / server messages (optional, keeps socket alive)
                    BufferedReader reader = new BufferedReader(
                            new InputStreamReader(s.getInputStream()));
                    String line;
                    while ((line = reader.readLine()) != null) {
                        heard = true;
                        if ("CLEAR".equals(line)) {
                            // Reposition CLEAR: install the shadow buffer (not a truly
                            // empty field) so Gboard keeps its editing panel enabled.
                            mainHandler.post(() -> inputField.enterShadowBuffer());
                        } else if (line.startsWith("SYNC:")) {
                            final String payload = line.substring(5);
                            mainHandler.post(() -> handleSync(payload));
                        } else if (line.startsWith("CURSOR:")) {
                            final String payload = line.substring(7);
                            mainHandler.post(() -> handleCursor(payload));
                        }
                    }
                } catch (Exception e) {
                    // fall through to retry (includes the silence timeout above)
                }
                try { s.close(); } catch (Exception ignored) {}
                socketOut = null;
                activeSocket = null;
                noteConnection(false);
                // A tunnel that is up with no host behind it accepts and drops at once, so
                // only a session that heard from the host counts as a working link. While the
                // host stays away, retry less and less often instead of every 2 s.
                misses = heard ? 0 : misses + 1;
                long wait = misses <= FAST_RETRIES ? RECONNECT_MS
                        : Math.min(RECONNECT_MAX_MS, RECONNECT_MS * (misses - FAST_RETRIES + 1));
                try { Thread.sleep(wait); } catch (InterruptedException ie) { break; }
            }
        });
    }

    private void sendCmd(final String cmd) {
        // Serialize on a single thread so commands keep their submission order.
        sendQueue.add(cmd);
        sendExecutor.execute(this::flushSendQueue);
    }

    /** Runs on sendExecutor: writes every command queued so far in one go. A task whose
     *  commands were already written by an earlier one finds the queue empty. */
    private void flushSendQueue() {
        String cmd = sendQueue.poll();
        if (cmd == null) return;
        StringBuilder batch = new StringBuilder(cmd.length() + 1).append(cmd).append('\n');
        int n = 1;
        while (n < MAX_BATCH && (cmd = sendQueue.poll()) != null) {
            batch.append(cmd).append('\n');
            n++;
        }
        PrintWriter out = socketOut;
        if (out != null) {
            try { out.print(batch.toString()); out.flush(); }
            catch (Exception ignored) {}
        }
    }

    // ── Host→app command handlers ────────────────────────────────────────────

    /** SYNC:<base64text>:<sel_start>:<sel_end>
     *  Replace the relay buffer with the current Windows field text and cursor. */
    private void handleSync(String payload) {
        try {
            // payload format: <base64>:<start>:<end>  (base64 has no colons)
            int c1 = payload.indexOf(':');
            int c2 = payload.indexOf(':', c1 + 1);
            if (c1 < 0 || c2 < 0) return;
            byte[] decoded = android.util.Base64.decode(
                    payload.substring(0, c1), android.util.Base64.DEFAULT);
            String text     = new String(decoded, "UTF-8");
            int    selStart = Integer.parseInt(payload.substring(c1 + 1, c2));
            int    selEnd   = Integer.parseInt(payload.substring(c2 + 1));
            android.util.Log.d("RELAYSYNC", "SYNC len=" + text.length()
                    + " sel=" + selStart + ":" + selEnd);
            inputField.syncFromHost(text, selStart, selEnd);
        } catch (Exception e) {
            android.util.Log.e("RELAYSYNC", "handleSync failed", e);
        }
    }

    /** CURSOR:<sel_start>:<sel_end>
     *  Move the relay cursor to match a mouse-click reposition in Windows. */
    private void handleCursor(String payload) {
        try {
            int colon = payload.indexOf(':');
            if (colon < 0) return;
            int selStart = Integer.parseInt(payload.substring(0, colon));
            int selEnd   = Integer.parseInt(payload.substring(colon + 1));
            android.util.Log.d("RELAYSYNC", "CURSOR sel=" + selStart + ":" + selEnd);
            inputField.setCursorFromHost(selStart, selEnd);
        } catch (Exception e) {
            android.util.Log.e("RELAYSYNC", "handleCursor failed", e);
        }
    }

    // ── UI helpers ───────────────────────────────────────────────────────────

    /** Logs link changes only, so a host that stays down does not cost a log line
     *  or a UI pass on every retry. */
    private void noteConnection(boolean up) {
        if (up == linkUp) return;
        linkUp = up;
        android.util.Log.d("RELAYNET", up ? "connected" : "disconnected");
    }

    private void showKeyboard() {
        inputField.requestFocus();
        inputField.postDelayed(() -> {
            InputMethodManager imm = (InputMethodManager)
                    getSystemService(INPUT_METHOD_SERVICE);
            if (imm != null) {
                imm.showSoftInput(inputField, InputMethodManager.SHOW_FORCED);
            }
        }, 300);
    }

    @Override
    protected void onDestroy() {
        super.onDestroy();
        ioExecutor.shutdownNow();
        sendExecutor.shutdownNow();
        try { if (activeSocket != null) activeSocket.close(); }
        catch (Exception ignored) {}
    }
}
