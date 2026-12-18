"""
GboardIME Host — Windows side
Receives keystrokes from the GboardRelay Android app (via ADB reverse TCP)
and injects them into whatever Windows app currently has focus.

Hotkey: Ctrl+Alt+K  — show/hide the emulator window
System tray: right-click for options
"""

import ctypes
import ctypes.wintypes
import socket
import re
import subprocess
import sys
import threading
import time
import os
import json
import winreg

import base64

import pystray
from PIL import Image, ImageDraw, ImageFont

# ── DPI awareness ────────────────────────────────────────────────────────────
# MUST run before any window/geometry call. Without this the process is DPI
# *virtualized*: GetWindowRect returns logical (scaled) pixels while SetWindowRgn
# takes PHYSICAL pixels — a mismatch equal to the display scale (2x at 200%),
# which made the keyboard-only crop land as a middle strip instead of the bottom
# band. Per-monitor-aware makes every coordinate physical and self-consistent.
def _enable_dpi_awareness():
    try:
        # PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass
_enable_dpi_awareness()

# Never let a child process's start-up failure turn into a modal popup. Windows runs a
# new process with its parent's error mode, and pythonw starts with every hard-error
# dialog switched on, so one failed adb start used to show "unable to start correctly
# (0xc0000142)" and sit there, alive, until someone clicked OK. SEM_FAILCRITICALERRORS
# makes such a child just fail with an exit code we can check and retry. GP-fault
# reporting (SEM_NOGPFAULTERRORBOX) is left alone so real crashes still reach WER.
def _quiet_child_errors():
    try:
        k = ctypes.windll.kernel32
        k.SetErrorMode(k.GetErrorMode() | 0x0001 | 0x8000)   # FAILCRITICAL | NOOPENFILEERRORBOX
    except Exception:
        pass
_quiet_child_errors()

# Our own taskbar identity. Without it every window (like the extra keys editor) is
# grouped under pythonw.exe and the taskbar shows Python's icon instead of ours.
try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("GboardIME.Keyboard")
except Exception:
    pass

def _window_scale(hwnd):
    """Display scale factor (1.0 at 96 DPI, 2.0 at 200%) for the window's monitor.
    Reliable now that the process is per-monitor DPI aware."""
    try:
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd)
        if dpi:
            return dpi / 96.0
    except Exception:
        pass
    return 1.0

# ── Logging (host runs windowless under pythonw, so print() is invisible) ─────
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gboard_host.log")
def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line)
    except Exception:
        pass

# Extra key rows/columns (Ctrl, Alt, Tab, arrows, F-keys...) live in extras.py. If it
# fails to load for any reason the keyboard must keep working without it.
try:
    import extras
except Exception as _e:
    extras = None
    log(f"[extras] not loaded: {_e}")

# Window look (transparency, bar styles and thickness, settings window) lives in look.py.
try:
    import look
except Exception as _e:
    look = None
    log(f"[look] not loaded: {_e}")

# Update checks (tray items, quiet daily check, update window). The host runs without them.
try:
    import updater
except Exception as _e:
    updater = None
    log(f"[update] not loaded: {_e}")

def _extras_handle(kind, arg):
    """Let sticky modifiers (Ctrl/Alt/Shift/Win/Fn on the extra rows) apply to a key
    typed on Gboard. Returns True if extras handled it, False to inject normally."""
    if extras is None:
        return False
    try:
        if kind == "text":
            return extras.handle_text(arg)
        if kind == "del":
            return extras.handle_del(arg)
        if kind == "key":
            return extras.handle_key(arg)
    except Exception as e:
        log(f"[extras] {kind} handling failed: {e}")
    return False

# ── Windows API constants ────────────────────────────────────────────────────
INPUT_MOUSE         = 0
INPUT_KEYBOARD      = 1
KEYEVENTF_UNICODE   = 0x0004
KEYEVENTF_KEYUP     = 0x0002
KEYEVENTF_EXTENDEDKEY = 0x0001

VK_BACK    = 0x08
VK_RETURN  = 0x0D
VK_TAB     = 0x09
VK_LEFT    = 0x25
VK_RIGHT   = 0x27
VK_UP      = 0x26
VK_DOWN    = 0x28
VK_DELETE  = 0x2E
VK_HOME    = 0x24
VK_END     = 0x23
VK_PRIOR   = 0x21   # Page Up
VK_NEXT    = 0x22   # Page Down
VK_INSERT  = 0x2D
# Modifiers
VK_SHIFT   = 0x10
VK_CONTROL = 0x11
VK_MENU    = 0x12   # Alt
# Letters used in Ctrl-combos (copy/paste/cut/select-all/undo)
VK_A = 0x41
VK_C = 0x43
VK_V = 0x56
VK_X = 0x58
VK_Z = 0x5A

SW_HIDE    = 0
SW_SHOWNOACTIVATE = 4   # restore (un-minimize) to last size without activating
SW_SHOW    = 5
SW_SHOWNA  = 8   # show without activating (no focus steal)
SW_RESTORE = 9

# Extended window styles — the "touch keyboard" recipe
GWL_EXSTYLE        = -20
GWL_STYLE          = -16
WS_EX_TOPMOST      = 0x00000008
WS_EX_TOOLWINDOW   = 0x00000080
WS_EX_APPWINDOW    = 0x00040000   # force a taskbar button (so a minimized window can be restored)
WS_EX_NOACTIVATE   = 0x08000000   # window never takes focus, even on click
WS_SYSMENU         = 0x00080000   # system menu (required for the min/close caption buttons)
WS_MINIMIZEBOX     = 0x00020000   # minimize button in the caption
WS_MAXIMIZEBOX     = 0x00010000
WS_CAPTION         = 0x00C00000   # title bar (WS_BORDER | WS_DLGFRAME)
WS_THICKFRAME      = 0x00040000   # sizing border
WS_POPUP           = 0x80000000   # borderless popup

# System-menu manipulation (used to disable the close button so an accidental
# click can't terminate the emulator). A tool window shows ONLY a close (X)
# button in its slim caption; we grey it out and rely on Ctrl+Alt+K / auto-hide.
SC_CLOSE     = 0xF060
MF_BYCOMMAND = 0x00000000
MF_GRAYED    = 0x00000001
MF_DISABLED  = 0x00000002

# SetWindowPos
HWND_TOPMOST    = -1
HWND_NOTOPMOST  = -2
SWP_NOSIZE      = 0x0001
SWP_NOMOVE      = 0x0002
SWP_NOACTIVATE  = 0x0010
SWP_SHOWWINDOW  = 0x0040
SWP_NOZORDER    = 0x0004
SWP_FRAMECHANGED = 0x0020

# 64-bit-safe Get/SetWindowLongPtr bindings
try:
    _GetWindowLongPtr = ctypes.windll.user32.GetWindowLongPtrW
    _SetWindowLongPtr = ctypes.windll.user32.SetWindowLongPtrW
except AttributeError:                       # 32-bit Python fallback
    _GetWindowLongPtr = ctypes.windll.user32.GetWindowLongW
    _SetWindowLongPtr = ctypes.windll.user32.SetWindowLongW
_GetWindowLongPtr.restype  = ctypes.c_longlong
_GetWindowLongPtr.argtypes = [ctypes.c_void_p, ctypes.c_int]
_SetWindowLongPtr.restype  = ctypes.c_longlong
_SetWindowLongPtr.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_longlong]

_SetWindowPos = ctypes.windll.user32.SetWindowPos
_SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                          ctypes.c_uint]

# Window-region clipping (to crop the emulator down to just the keyboard band)
_CreateRectRgn = ctypes.windll.gdi32.CreateRectRgn
_CreateRectRgn.restype  = ctypes.c_void_p
_CreateRectRgn.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
_SetWindowRgn = ctypes.windll.user32.SetWindowRgn
_SetWindowRgn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
_SetWindowRgn.restype  = ctypes.c_int

class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]
class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
_GetWindowRect = ctypes.windll.user32.GetWindowRect
_GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
_GetClientRect = ctypes.windll.user32.GetClientRect
_GetClientRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
_ClientToScreen = ctypes.windll.user32.ClientToScreen
_ClientToScreen.argtypes = [ctypes.c_void_p, ctypes.POINTER(_POINT)]

def _window_geometry(hwnd):
    """Return (win_w, win_h, client_top_offset, client_h) in the window's own
    coordinate space — read live so aspect-locked resizes are respected."""
    wr = _RECT(); _GetWindowRect(hwnd, ctypes.byref(wr))
    cr = _RECT(); _GetClientRect(hwnd, ctypes.byref(cr))
    pt = _POINT(0, 0); _ClientToScreen(hwnd, ctypes.byref(pt))
    win_w = wr.right - wr.left
    win_h = wr.bottom - wr.top
    client_top = pt.y - wr.top          # window-y where the device screen begins
    client_h   = cr.bottom - cr.top
    return win_w, win_h, client_top, client_h

WM_HOTKEY  = 0x0312
MOD_CONTROL = 0x0002
MOD_ALT     = 0x0001
VK_K        = 0x4B

HOST_PORT   = 9877   # Windows host listens here (9876 is taken by BlenderMCP)
DEVICE_PORT = 9876   # what the Android relay APK connects to inside the emulator
ADB_PATH   = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk",
                           "platform-tools", "adb.exe")

# ── SendInput structs ────────────────────────────────────────────────────────
class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk",         ctypes.wintypes.WORD),
        ("wScan",       ctypes.wintypes.WORD),
        ("dwFlags",     ctypes.wintypes.DWORD),
        ("time",        ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx",          ctypes.wintypes.LONG),
        ("dy",          ctypes.wintypes.LONG),
        ("mouseData",   ctypes.wintypes.DWORD),
        ("dwFlags",     ctypes.wintypes.DWORD),
        ("time",        ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]

class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("_pad", ctypes.c_byte * 28)]

class INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.wintypes.DWORD), ("u", _INPUT_UNION)]

_SendInput = ctypes.windll.user32.SendInput
_SendInput.restype  = ctypes.c_uint
_SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int]

def _make_ki(vk=0, scan=0, flags=0):
    i = INPUT()
    i.type = INPUT_KEYBOARD
    i.u.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0,
                        dwExtraInfo=None)
    return i

def _send(*inputs):
    arr = (INPUT * len(inputs))(*inputs)
    _SendInput(len(inputs), arr, ctypes.sizeof(INPUT))

def inject_unicode_char(ch):
    """Type one character, including emoji and other characters above U+FFFF.

    wScan is 16 bits, so a code point past U+FFFF (every emoji, and CJK extensions)
    does not fit and used to be silently truncated into a different character or
    nothing at all. Windows expects those as a UTF-16 SURROGATE PAIR: two key events
    carrying the high and low halves. They must go in ONE SendInput call - split
    across two calls another app's input can interleave between the halves and the
    pair is discarded.
    """
    units = ch.encode("utf-16-le")
    events = []
    for i in range(0, len(units), 2):
        s = units[i] | (units[i + 1] << 8)
        events.append(_make_ki(scan=s, flags=KEYEVENTF_UNICODE))
        events.append(_make_ki(scan=s, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
    _send(*events)

def inject_vk(vk, extended=False):
    flags = KEYEVENTF_EXTENDEDKEY if extended else 0
    _send(
        _make_ki(vk=vk, flags=flags),
        _make_ki(vk=vk, flags=flags | KEYEVENTF_KEYUP),
    )

def inject_combo(mod_vks, vk, extended=False):
    """Press modifier keys (Shift/Ctrl/Alt), tap vk, release modifiers in reverse.
    Powers selection (Shift+arrows), word jumps, and Ctrl+A/C/V/X/Z."""
    flags = KEYEVENTF_EXTENDEDKEY if extended else 0
    seq = [_make_ki(vk=m) for m in mod_vks]
    seq.append(_make_ki(vk=vk, flags=flags))
    seq.append(_make_ki(vk=vk, flags=flags | KEYEVENTF_KEYUP))
    seq.extend(_make_ki(vk=m, flags=KEYEVENTF_KEYUP) for m in reversed(mod_vks))
    _send(*seq)

# Named keys -> (vk, is_extended). Extended = the grey nav cluster (arrows, home,
# end, delete, page up/down, insert) so Windows treats them as the nav keys.
_KEY_VK = {
    "ENTER": (VK_RETURN, False), "TAB": (VK_TAB, False),
    "BACKSPACE": (VK_BACK, False), "BACK": (VK_BACK, False),
    "DELETE": (VK_DELETE, True), "INSERT": (VK_INSERT, True),
    "LEFT": (VK_LEFT, True), "RIGHT": (VK_RIGHT, True),
    "UP": (VK_UP, True), "DOWN": (VK_DOWN, True),
    "HOME": (VK_HOME, True), "END": (VK_END, True),
    "PAGEUP": (VK_PRIOR, True), "PAGEDOWN": (VK_NEXT, True),
    "A": (VK_A, False), "C": (VK_C, False), "V": (VK_V, False),
    "X": (VK_X, False), "Z": (VK_Z, False),
}
_MOD_VK = {"SHIFT": VK_SHIFT, "CTRL": VK_CONTROL, "CONTROL": VK_CONTROL, "ALT": VK_MENU}

def inject_key_spec(spec):
    """spec like 'LEFT', 'SHIFT+LEFT', 'CTRL+A', 'CTRL+SHIFT+HOME', optionally with a
    trailing repeat count on the key: 'LEFT*5', 'SHIFT+RIGHT*3'. The repeat lets a
    multi-char caret move be sent as one command instead of N separate ones."""
    parts = spec.split("+")
    name = parts[-1].strip().upper()
    repeat = 1
    if "*" in name:
        name, _, cnt = name.partition("*")
        name = name.strip()
        try:
            repeat = max(1, min(1000, int(cnt.strip())))
        except ValueError:
            repeat = 1
    mods = [_MOD_VK[p.strip().upper()] for p in parts[:-1] if p.strip().upper() in _MOD_VK]
    if name in _KEY_VK:
        vk, ext = _KEY_VK[name]
        for _ in range(repeat):
            inject_combo(mods, vk, ext)
        return True
    return False

def inject_text(text):
    """Inject a string of text character by character."""
    for ch in text:
        if ch == '\n':
            inject_vk(VK_RETURN)
        elif ch == '\t':
            inject_vk(VK_TAB)
        else:
            inject_unicode_char(ch)
        time.sleep(0.002)          # tiny gap prevents dropped chars

def inject_backspace(count=1):
    for _ in range(count):
        inject_vk(VK_BACK)
        time.sleep(0.002)

# ── Target window tracking ───────────────────────────────────────────────────
# We continuously track the last foreground window that is NOT the emulator.
# Before injecting keystrokes we restore focus there, bypassing Windows'
# SetForegroundWindow restriction via AttachThreadInput.

_target_hwnd: int = 0
_target_lock  = threading.Lock()
_last_inject_time: float = 0.0   # time of last SendInput; guards cursor-sync debounce
_last_relay_edit: float = 0.0    # when the relay last sent TEXT/DEL/KEY (see the SYNC guard)
_last_emu_touch: float = 0.0     # last touch contact on the emulator window (same guard)

def _is_emulator_window(hwnd: int) -> bool:
    buf = ctypes.create_unicode_buffer(512)
    ctypes.windll.user32.GetWindowTextW(hwnd, buf, 512)
    t = buf.value.lower()
    return any(k in t for k in ("emulator", "pixel_6", "avd", "android emulator"))

# Clicking the tray icon makes the taskbar (or the tray overflow flyout) the
# foreground window for a moment. Those, and our own windows (tray menu, settings,
# bars), are never where typing should go, so they must not replace the remembered
# text box.
_NOT_A_TARGET_CLASSES = {
    "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "NotifyIconOverflowWindow",
    "TopLevelWindowForOverflowXamlIsland", "XamlExplorerHostIslandWindow",
    "Windows.UI.Core.CoreWindow", "#32768",
}

def _is_target_candidate(hwnd):
    if not hwnd or _is_emulator_window(hwnd):
        return False
    pid = ctypes.wintypes.DWORD(0)
    ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
    if pid.value == os.getpid():
        return False
    cls = ctypes.create_unicode_buffer(128)
    ctypes.windll.user32.GetClassNameW(ctypes.c_void_p(hwnd), cls, 128)
    return cls.value not in _NOT_A_TARGET_CLASSES

def _target_tracker():
    """Background thread: update _target_hwnd to the last window typing should go to."""
    global _target_hwnd
    while True:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if _is_target_candidate(hwnd):
            with _target_lock:
                _target_hwnd = hwnd
        time.sleep(0.15)

def _refocus_target_soon():
    """After a tray click, hand the foreground back to the window that had it before,
    so its text box keeps the caret. Windows restores that window's own focused
    control along with it. Delayed a little: the taskbar is still finishing the click."""
    def work():
        time.sleep(0.2)
        with _target_lock:
            target = _target_hwnd
        if target and ctypes.windll.user32.IsWindow(target):
            _force_foreground(target)
    threading.Thread(target=work, daemon=True).start()

def _emu_z():
    """Where the emulator goes when its 'always on top' is re-asserted: straight under
    the extra key overlays that sit on top of it, or plain HWND_TOPMOST when none show.
    Using HWND_TOPMOST every time briefly put the emulator over the top row and the
    editor button (every second, and on every drag step): they flashed."""
    if look is not None:
        try:
            a = look.z_anchor()          # the see-through overlay is the lowest thing above it
            if a:
                return ctypes.c_void_p(a)
        except Exception:
            pass
    if extras is not None:
        try:
            a = extras.z_anchor()
            if a:
                return ctypes.c_void_p(a)
        except Exception:
            pass
    return ctypes.c_void_p(HWND_TOPMOST)

def _emu_setpos(hwnd, x, y, w, h, flags):
    """SetWindowPos for the emulator, placed under the extra key rows (see _emu_z). If
    the anchor window disappeared in the meantime, retry plainly so the move or resize
    still happens."""
    if not _SetWindowPos(hwnd, _emu_z(), x, y, w, h, flags):
        _SetWindowPos(hwnd, ctypes.c_void_p(HWND_TOPMOST), x, y, w, h, flags)

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)      # private: own argtypes
_k32.OpenProcess.restype = ctypes.c_void_p
_k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
_k32.CloseHandle.argtypes = [ctypes.c_void_p]
_k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
_k32.SetProcessInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
_k32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
_k32.GetLogicalProcessorInformationEx.argtypes = [ctypes.c_int, ctypes.c_void_p,
                                                  ctypes.POINTER(ctypes.c_uint32)]
_PCORES = None
_tuned = {"pid": None, "at": 0.0}

def _pcore_mask():
    """Affinity mask of the performance cores on a hybrid CPU (P + E cores), else 0."""
    global _PCORES
    if _PCORES is None:
        _PCORES = 0
        try:
            n = ctypes.c_uint32(0)
            _k32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(n))   # 0 = cores
            buf = ctypes.create_string_buffer(n.value)
            if _k32.GetLogicalProcessorInformationEx(0, buf, ctypes.byref(n)):
                raw, off, by_class = buf.raw, 0, {}
                while off + 40 <= n.value:
                    size = int.from_bytes(raw[off + 4:off + 8], "little")
                    eff = raw[off + 9]                                     # EfficiencyClass
                    mask = int.from_bytes(raw[off + 32:off + 40], "little")  # group 0 mask
                    by_class[eff] = by_class.get(eff, 0) | mask
                    off += max(size, 1)
                if len(by_class) > 1:
                    _PCORES = by_class[max(by_class)]
        except Exception as e:
            log(f"[tune] core types unknown: {e}")
    return _PCORES

def _tune_emulator_process(hwnd):
    """Keep the emulator quick while other apps are busy. The keyboard window never
    takes focus, so Windows treats it as background work: Normal priority, free to be
    put on the slow efficiency cores and power-throttled (EcoQoS). With VNyan, Unity
    and friends running, swipes then lagged and were misread. Re-applied every 30 s,
    so an emulator restart (height change, watchdog, relaunch) can never undo it."""
    pid = _get_window_pid(hwnd)
    now = time.time()
    if not pid or (pid == _tuned["pid"] and now - _tuned["at"] < 30):
        return
    fresh = pid != _tuned["pid"]
    _tuned.update(pid=pid, at=now)
    h = _k32.OpenProcess(0x0200 | 0x0400, False, pid)   # SET_INFORMATION | QUERY_INFORMATION
    if not h:
        return
    try:
        _k32.SetPriorityClass(h, 0x8000)                   # ABOVE_NORMAL_PRIORITY_CLASS
        state = (ctypes.c_uint32 * 3)(1, 1, 0)             # control EXECUTION_SPEED, never EcoQoS
        _k32.SetProcessInformation(h, 4, state, 12)        # ProcessPowerThrottling
        mask = _pcore_mask()
        if mask:
            _k32.SetProcessAffinityMask(h, mask)
        if fresh:
            log(f"[tune] emulator pid {pid}: above-normal priority, no throttling"
                + (f", P-cores {mask:#x}" if mask else ""))
    finally:
        _k32.CloseHandle(h)

class _THREADENTRY32(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32),
                ("th32ThreadID", ctypes.c_uint32), ("th32OwnerProcessID", ctypes.c_uint32),
                ("tpBasePri", ctypes.c_long), ("tpDeltaPri", ctypes.c_long),
                ("dwFlags", ctypes.c_uint32)]

_k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
_k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
_k32.Thread32First.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_k32.Thread32Next.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
_k32.OpenThread.restype = ctypes.c_void_p
_k32.OpenThread.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
_k32.GetThreadTimes.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] * 4

def _thread_cpu_times(pid):
    """{thread id: CPU seconds} for every thread of a process."""
    out = {}
    snap = _k32.CreateToolhelp32Snapshot(0x4, 0)            # TH32CS_SNAPTHREAD
    if not snap or snap == ctypes.c_void_p(-1).value:
        return out
    try:
        te = _THREADENTRY32()
        te.dwSize = ctypes.sizeof(_THREADENTRY32)
        ok = _k32.Thread32First(snap, ctypes.byref(te))
        while ok:
            if te.th32OwnerProcessID == pid:
                h = _k32.OpenThread(0x0800, False, te.th32ThreadID)  # QUERY_LIMITED_INFORMATION
                if h:
                    t = [ctypes.c_uint64() for _ in range(4)]
                    if _k32.GetThreadTimes(h, *[ctypes.byref(x) for x in t]):
                        out[te.th32ThreadID] = (t[2].value + t[3].value) / 1e7
                    _k32.CloseHandle(h)
            ok = _k32.Thread32Next(snap, ctypes.byref(te))
    finally:
        _k32.CloseHandle(snap)
    return out

def _heal_adb_transport(reason):
    """Restart adbd inside the emulator and put the tunnel back. Clears both faults seen
    so far: a relay socket left half-open after the tunnel broke, and the emulator's
    main loop spinning at 100% on the adb plumbing (typing crawls until this is done)."""
    log(f"[heal] {reason}: restarting the emulator's adb service")
    run_adb("root", timeout=30)
    time.sleep(3)
    run_adb("wait-for-device", timeout=30)
    # Back to the normal (non-root) adbd. "unroot" can report a timeout while adbd is
    # still coming back, so check the real state and retry.
    for _ in range(3):
        run_adb("unroot", timeout=30)
        time.sleep(3)
        run_adb("wait-for-device", timeout=30)
        rc, out, _ = run_adb("shell", "id -u", timeout=10)
        if rc == 0 and out.strip() == "2000":
            break
    else:
        log("[heal] adbd may still be running as root")
    _serial_cache["serial"] = None
    log(f"[heal] done, reverse {'ok' if setup_adb_reverse() else 'FAILED'}")

def _spin_watch_thread():
    """Watch the emulator for one thread pinned at a full core. On 2026-11-11 its main
    loop span at 100% on the adb plumbing twice (keyboard frames 110-150 ms instead of
    17, emulator 140% CPU with the GPU idle) and only a restart of adbd cleared it. Sample
    every 20 s; a thread above 85% for three samples in a row triggers the heal, at most
    once every 10 minutes."""
    prev, strikes, last_heal = {}, 0, 0.0
    while True:
        time.sleep(20)
        try:
            hwnd = _find_emulator_hwnd()
            pid = _get_window_pid(hwnd) if hwnd else 0
            if not pid:
                prev, strikes = {}, 0
                continue
            cur = _thread_cpu_times(pid)
            busiest = max((cur[t] - prev[t] for t in cur if t in prev), default=0.0) / 20.0
            prev = cur
            strikes = strikes + 1 if busiest > 0.85 else 0
            if strikes >= 3 and time.time() - last_heal > 600:
                last_heal, strikes = time.time(), 0
                _heal_adb_transport(f"an emulator thread at {busiest * 100:.0f}% for a minute")
        except Exception as e:
            log(f"[heal] watch error: {e}")

def _keyboard_watchdog():
    """While the keyboard is visible, keep re-stamping the (lazily-recreated) Qt
    child render window with WS_EX_NOACTIVATE and re-assert topmost, so a tap on
    Gboard never starts stealing focus again after Qt rebuilds its surface."""
    while True:
        time.sleep(1.0)
        if not _emulator_visible and not _crop_active:
            continue
        hwnd = _find_emulator_hwnd()
        if not hwnd:
            continue
        _stamp_children_noactivate(hwnd)
        _hide_emulator_toolbar(hwnd)
        if look is not None:
            look.apply_emulator_alpha(hwnd)     # Qt may rebuild its window and drop the alpha
        try:
            _tune_emulator_process(hwnd)
        except Exception as e:
            log(f"[tune] {e}")
        if extras is not None and extras.STATE.get("visible"):
            # Rows are showing: let the Tk thread re-pin it right after it raises them,
            # so nothing can lift a row in between (see extras.request_repin).
            extras.request_repin()
        else:
            # Plain topmost, or straight under the see-through overlay when one is up.
            _SetWindowPos(hwnd, _emu_z(), 0, 0, 0, 0,
                          SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        # Re-assert the crop region — Qt clears it whenever it rebuilds its surface.
        if _crop_active:
            _apply_crop_region(hwnd)

def _force_foreground(hwnd: int):
    """Set hwnd as foreground even from a background process (AttachThreadInput trick)."""
    if not hwnd or not ctypes.windll.user32.IsWindow(hwnd):
        return
    GetCurrentThreadId     = ctypes.windll.kernel32.GetCurrentThreadId
    GetWindowThreadProcessId = ctypes.windll.user32.GetWindowThreadProcessId
    AttachThreadInput      = ctypes.windll.user32.AttachThreadInput
    SetForegroundWindow    = ctypes.windll.user32.SetForegroundWindow
    BringWindowToTop       = ctypes.windll.user32.BringWindowToTop

    cur_tid = GetCurrentThreadId()
    tgt_tid = GetWindowThreadProcessId(hwnd, None)
    if cur_tid != tgt_tid:
        AttachThreadInput(cur_tid, tgt_tid, True)
    SetForegroundWindow(hwnd)
    BringWindowToTop(hwnd)
    if cur_tid != tgt_tid:
        AttachThreadInput(cur_tid, tgt_tid, False)

def _inject_into_target(fn):
    """Restore focus to target window, run fn() to inject, leave focus there."""
    global _last_inject_time
    with _target_lock:
        target = _target_hwnd
    if target:
        _force_foreground(target)
        time.sleep(0.04)   # let activation settle before SendInput
    _last_inject_time = time.time()
    fn()

_NAV_GESTURAL   = "com.android.internal.systemui.navbar.gestural"
_NAV_THREEBUTTON = "com.android.internal.systemui.navbar.threebutton"

def _set_nav_mode(mode: str):
    """Switch the navigation overlay. mode is 'GESTURE' or 'BUTTON'.

    Always enable the wanted overlay AND explicitly disable the other one: enabling
    one alone leaves both marked enabled, and which wins after a reboot is not
    defined. Runs off the dispatch thread because each adb call takes ~100-300ms.
    """
    want, other = ((_NAV_GESTURAL, _NAV_THREEBUTTON) if mode == "GESTURE"
                   else (_NAV_THREEBUTTON, _NAV_GESTURAL))
    try:
        for action, pkg in (("enable", want), ("disable", other)):
            subprocess.run([ADB_PATH, "-s", "emulator-5554", "shell",
                            "cmd", "overlay", action, pkg],
                           capture_output=True, timeout=10,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # The overlay change is applied ASYNCHRONOUSLY: navigation_mode still reads the
        # old value for a moment after `cmd overlay` returns. Poll instead of reading
        # once, or every toggle logs a warning that is simply wrong.
        expect = "2" if mode == "GESTURE" else "0"
        now = ""
        for _ in range(12):                     # up to ~6s
            r = subprocess.run([ADB_PATH, "-s", "emulator-5554", "shell",
                                "settings", "get", "secure", "navigation_mode"],
                               capture_output=True, text=True, timeout=10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            now = (r.stdout or "").strip()
            if now == expect:
                break
            time.sleep(0.5)
        if now == expect:
            log(f"[nav] {mode.lower()} navigation active (navigation_mode={now})")
        else:
            log(f"[nav] WARNING: asked for {mode}, navigation_mode={now!r} (expected {expect})")
    except Exception as e:
        log(f"[nav] failed to set {mode}: {e}")

# ── Command dispatcher ───────────────────────────────────────────────────────
def dispatch(cmd: str):
    global _last_relay_edit
    cmd = cmd.rstrip("\r\n")   # only strip the line terminator — keep payload spaces
    if cmd.startswith(("TEXT:", "DEL:", "KEY:")):
        _last_relay_edit = time.time()
    if cmd.startswith("TEXT:"):
        text = cmd[5:]
        if not _extras_handle("text", text):
            _inject_into_target(lambda: inject_text(text))
    elif cmd.startswith("DEL:"):
        try:
            n = int(cmd[4:])
            if not _extras_handle("del", n):
                _inject_into_target(lambda: inject_backspace(n))
        except ValueError:
            pass
    elif cmd.startswith("KEY:"):
        # Generic key spec with optional modifiers, e.g. KEY:ENTER, KEY:SHIFT+LEFT,
        # KEY:CTRL+A, KEY:CTRL+SHIFT+HOME. Backward compatible with all old KEY:* names.
        spec = cmd[4:]
        if _extras_handle("key", spec):
            return
        parts = spec.split("+")
        keyname = parts[-1].strip().upper()
        base = keyname.split("*")[0].strip()   # strip any '*N' repeat suffix
        if base in _KEY_VK:
            _inject_into_target(lambda: inject_key_spec(spec))
            # A bare Enter often submits a chat message and blanks the input box.
            # Arm a re-sync so Gboard's buffer follows the now-empty field.
            if base == "ENTER" and len(parts) == 1:
                _arm_resync()
                log("[resync] Enter received -> resync armed")
        else:
            log(f"[key] unknown key spec: {spec!r}")
    elif cmd.startswith("NAV:"):
        # The relay app sends this when the kiosk (eject) button is toggled.
        # While pinned we force THREE-BUTTON navigation, because the navigation bar is
        # hidden (qemu.hw.mainkeys=1) and that puts the keyboard directly in the
        # swipe-up-from-bottom home strip - a gesture that escapes Lock Task (the HOME
        # key event is correctly blocked, but the quickstep gesture reaches the launcher
        # first, and Android refuses app gesture-exclusion for the home gesture).
        # Leaving kiosk restores the gestural overlay so Home/Recents work again.
        # The app cannot flip overlays itself: `cmd overlay` needs CHANGE_OVERLAY_PACKAGES,
        # a signature|privileged permission. The host has adb, so it does it here.
        # NOTE: this restores GESTURES only. The visible bar cannot come back without a
        # reboot - hasNavigationBar() is decided at display init, and it is measured that
        # setprop qemu.hw.mainkeys 0 plus a SystemUI restart does NOT bring it back.
        mode = cmd[4:].strip().upper()
        threading.Thread(target=_set_nav_mode, args=(mode,), daemon=True).start()
    elif cmd.startswith("CROP:"):
        arg = cmd[5:].strip()
        log(f"[crop] CROP command received: arg={arg!r}")
        if arg.upper() == "OFF":
            _set_crop(False)
        else:
            try:
                _set_crop(True, float(arg))
            except ValueError:
                log(f"[crop] bad CROP arg: {arg!r}")
    elif cmd == "PING":
        pass  # keepalive

# ── TCP server ───────────────────────────────────────────────────────────────
_client_conn = None
_client_lock = threading.Lock()

def server_thread():
    global _client_conn
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            srv.bind(("127.0.0.1", HOST_PORT))
        except OSError as e:
            print(f"[GboardHost] Cannot bind port {HOST_PORT}: {e}")
            return
        srv.listen(1)
        print(f"[GboardHost] Listening on 127.0.0.1:{HOST_PORT}")
        while True:
            try:
                conn, addr = srv.accept()
            except Exception:
                break
            log(f"[link] relay connected from {addr}")
            with _client_lock:
                _client_conn = conn
            try:
                buf = ""
                with conn:
                    conn.settimeout(5.0)
                    while True:
                        try:
                            chunk = conn.recv(4096).decode("utf-8", errors="replace")
                        except socket.timeout:
                            continue
                        if not chunk:
                            break
                        buf += chunk
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            if line.strip():
                                dispatch(line)
            except Exception as e:
                log(f"[link] connection lost: {e}")
            finally:
                with _client_lock:
                    _client_conn = None
            log("[link] relay disconnected, waiting for it to reconnect")

def _keepalive_thread():
    """PING the relay every 5 s. The relay times out after 15 s of silence and reconnects:
    on 2026-11-11 the adb tunnel broke half-way, the relay kept waiting on a socket that
    only reached adbd (the host side was gone), typing stopped reaching Windows for 40
    minutes, and an emulator thread spun at 100% on the dead stream until adbd restarted."""
    while True:
        time.sleep(5)
        send_to_android("PING")

# ── ADB helpers ──────────────────────────────────────────────────────────────
_NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_serial_cache = {"serial": None, "at": 0.0}

def run_adb(*args, timeout=8, serial=True, text=True):
    """Run one adb command hidden and bounded. Returns (rc, stdout, stderr); rc is
    None when it timed out or could not start.

    Every adb start MUST pass CREATE_NO_WINDOW. adb is a console program and pythonw
    has no console, so without the flag Windows builds a brand-new console for each
    call and, with "let Windows decide" as the default terminal, hands it to Windows
    Terminal. Two of those back to back ('adb devices' then 'adb reverse') sometimes
    lose Terminal's hand-off race, and the second adb dies in start-up with 0xc0000142
    (about one host start in 15 before this fix)."""
    cmd = [ADB_PATH]
    if serial:
        cmd += ["-s", _emulator_serial()]
    cmd += [str(a) for a in args]
    empty = "" if text else b""
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, creationflags=_NOWIN)
    except Exception as e:
        return None, empty, str(e)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        try:
            p.communicate(timeout=2)   # bounded: an inherited pipe must not hang us
        except Exception:
            pass
        return None, empty, "timeout"
    if text:
        out = out.decode("utf-8", "replace")
        err = err.decode("utf-8", "replace")
    return p.returncode, out, err

def _rc_text(rc):
    return "timeout" if rc is None else f"{rc & 0xFFFFFFFF:#x}"

def _emulator_serial():
    """Return the emulator serial (e.g. emulator-5554); handles a physical phone
    being connected at the same time so adb never errors with 'more than one device'.
    Cached for a minute; falls back to emulator-5554, the serial launch.ps1 uses."""
    now = time.time()
    if _serial_cache["serial"] and now - _serial_cache["at"] < 60:
        return _serial_cache["serial"]
    serial = None
    rc, out, _ = run_adb("devices", timeout=5, serial=False)
    if rc == 0:
        for line in out.splitlines():
            if line.startswith("emulator-") and "\tdevice" in line:
                serial = line.split("\t", 1)[0]
                break
    _serial_cache.update(serial=serial, at=now)
    return serial or "emulator-5554"

def adb(*args, timeout=8):
    """Run an adb command hidden; log a failure. Returns True on success."""
    rc, out, err = run_adb(*args, timeout=timeout)
    if rc != 0:
        _serial_cache["serial"] = None          # re-check the device next time
        log(f"[adb] {' '.join(map(str, args))} failed: rc={_rc_text(rc)} "
            f"{(err or out).strip()[:160]}")
    return rc == 0

def reverse_present():
    """Is the device:9876 -> host:9877 reverse mapping registered right now?"""
    rc, out, _ = run_adb("reverse", "--list", timeout=5)
    return rc == 0 and bool(re.search(rf"tcp:{DEVICE_PORT}\s+tcp:{HOST_PORT}\b", out))

def setup_adb_reverse():
    """Map the emulator's :9876 (what the APK connects to) to the Windows host's
    :9877. (9876 on Windows is taken by BlenderMCP.) Returns True once verified."""
    ok = adb("reverse", f"tcp:{DEVICE_PORT}", f"tcp:{HOST_PORT}") and reverse_present()
    log(f"[adb] reverse {'ok' if ok else 'FAILED'}: device:{DEVICE_PORT} -> host:{HOST_PORT}")
    return ok

# ── Emulator window management ───────────────────────────────────────────────
_emulator_visible = None   # None = unknown; will be synced on first toggle
# Auto show/hide ("act like the Windows touch keyboard"):
_auto_mode   = True        # master enable for focus-driven show/hide
_auto_shown  = False       # True only when the keyboard was raised BY auto-focus
# Set by the title bar's minimize button: the button is a no-activate overlay, so
# focus STAYS in the text field and auto-show would re-raise the keyboard on the
# very next tick, negating the click. The watcher consumes this by suppressing
# auto-show for the CURRENTLY focused field only (same mechanism as the physical-
# typing suppression) — moving focus to another field resumes auto show/hide.
_suppress_request = threading.Event()
                           # (not by the Ctrl+Alt+K hotkey). Physical typing only
                           # auto-hides an auto-shown keyboard, so a manual show stays put.

def _find_emulator_hwnd():
    """Find the main Android Emulator window, visible OR hidden."""
    best = ctypes.c_void_p(0)
    fallback = ctypes.c_void_p(0)

    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_long)

    def _cb(hwnd, _):
        buf = ctypes.create_unicode_buffer(512)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, 512)
        title = buf.value
        tl = title.lower()
        # NEVER touch the emulator's auxiliary windows (Extended Controls, etc.) —
        # only the main device window should be docked / styled.
        if "extended controls" in tl or "extended-controls" in tl:
            return True
        # Prefer the specific titled main window (visible or not)
        if "android emulator" in tl:
            best.value = hwnd
            return False
        # Fallback: any window with emulator/pixel/avd keywords (still not aux)
        if any(k in tl for k in ("emulator", "pixel_6", "avd")):
            fallback.value = hwnd
        return True

    ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return best.value or fallback.value or None

def _get_window_pid(hwnd):
    pid = ctypes.wintypes.DWORD(0)
    ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
    return pid.value

def _hide_emulator_toolbar(main_hwnd=None):
    """Hide the emulator's separate white control-strip window. It's a distinct
    top-level window (class Qt653QWindowToolSaveBits, title 'Emulator', same PID
    as the main device window). Hiding it removes the sidebar without touching the
    Android screen. Re-asserted by the watchdog because Qt may recreate it."""
    main_hwnd = main_hwnd or _find_emulator_hwnd()
    if not main_hwnd:
        return
    main_pid = _get_window_pid(main_hwnd)
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_long)

    def _cb(hwnd, _):
        if hwnd == main_hwnd:
            return True
        if _get_window_pid(hwnd) != main_pid:
            return True
        cls = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetClassNameW(ctypes.c_void_p(hwnd), cls, 256)
        if "ToolSaveBits" in cls.value:
            ctypes.windll.user32.ShowWindow(ctypes.c_void_p(hwnd), SW_HIDE)
        return True

    ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)

# Pen gestures that Windows performs ITSELF before the app sees the input. With a
# tablet pen, holding still on a key triggers "press and hold = right-click" (the
# ring animation), so Gboard got a right-click instead of a long press and its
# accent/symbol popup never opened. Fingers and mice have no such gesture, which is
# why only the pen was affected. Flicks are off too: a fast glide stroke can be read
# as a navigation flick.
# This is a per-window PROPERTY, read by DefWindowProc when the pen service asks the
# window which gestures it wants (WM_TABLET_QUERYSYSTEMGESTURESTATUS). No hook, no
# input interception, no system-wide setting - other apps keep press-and-hold.
_TABLET_PROP = "MicrosoftTabletPenServiceProperty"
_TABLET_DISABLE_PRESSANDHOLD = 0x00000001
_TABLET_DISABLE_FLICKS       = 0x00010000
_TABLET_FLAGS = _TABLET_DISABLE_PRESSANDHOLD | _TABLET_DISABLE_FLICKS

_SetPropW = ctypes.windll.user32.SetPropW
_SetPropW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p]
_SetPropW.restype = ctypes.c_bool
_GetPropW = ctypes.windll.user32.GetPropW
_GetPropW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
_GetPropW.restype = ctypes.c_void_p

def _disable_pen_gestures(hwnd):
    """Turn off pen press-and-hold and flicks for one window (see _TABLET_PROP)."""
    try:
        if (_GetPropW(hwnd, _TABLET_PROP) or 0) != _TABLET_FLAGS:
            _SetPropW(hwnd, _TABLET_PROP, _TABLET_FLAGS)
    except Exception:
        pass

def _stamp_noactivate(hwnd):
    """OR WS_EX_NOACTIVATE onto a single window's exstyle, and switch off the pen
    gestures that would otherwise eat Gboard's long press."""
    ex = _GetWindowLongPtr(hwnd, GWL_EXSTYLE)
    if not (ex & WS_EX_NOACTIVATE):
        _SetWindowLongPtr(hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE)
    _disable_pen_gestures(hwnd)

def _stamp_children_noactivate(parent):
    """Recursively apply WS_EX_NOACTIVATE to every descendant window.
    The emulator's Qt/QEMU render surface is a CHILD window — it's the one that
    grabs activation on a tap, so the top-level style alone isn't enough."""
    count = [0]
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_long)

    def _cb(child, _):
        _stamp_noactivate(child)
        count[0] += 1
        # Recurse into this child's own children
        ctypes.windll.user32.EnumChildWindows(child, WNDENUMPROC(_cb), 0)
        return True

    ctypes.windll.user32.EnumChildWindows(parent, WNDENUMPROC(_cb), 0)
    return count[0]

def _disable_close_button(hwnd):
    """Grey out and disable the window's close (X) button (and Alt+F4) so an
    accidental click can't terminate the emulator process. The user hides the
    keyboard via Ctrl+Alt+K, the tray, or auto-hide instead."""
    if not hwnd:
        return
    try:
        u = ctypes.windll.user32
        hmenu = u.GetSystemMenu(ctypes.c_void_p(hwnd), False)
        if hmenu:
            u.EnableMenuItem(ctypes.c_void_p(hmenu), SC_CLOSE,
                             MF_BYCOMMAND | MF_GRAYED | MF_DISABLED)
            # Force the caption to repaint so the X greys out immediately.
            u.DrawMenuBar(ctypes.c_void_p(hwnd))
    except Exception as e:
        print(f"[GboardHost] disable close button failed: {e}")


def _make_keyboard_window(hwnd):
    """Apply the touch-keyboard window styles: no-activate + always-on-top.
    After this, clicking the emulator/Gboard never steals focus from your app."""
    if not hwnd:
        return
    ex = _GetWindowLongPtr(hwnd, GWL_EXSTYLE)
    ex |= WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW  # no taskbar button
    ex &= ~WS_EX_APPWINDOW
    _SetWindowLongPtr(hwnd, GWL_EXSTYLE, ex)
    # Borderless: strip the native title bar / sizing border entirely. The custom
    # dark-grey title bar (with a minimize button) is drawn by _titlebar_thread() as
    # a separate host-owned overlay floating directly above this window. This avoids
    # the native dilemma where a slim (tool-window) caption can ONLY show a close
    # button and never a minimize button.
    st = _GetWindowLongPtr(hwnd, GWL_STYLE)
    st &= ~(WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX)
    st |= WS_POPUP
    _SetWindowLongPtr(hwnd, GWL_STYLE, st)
    _disable_pen_gestures(hwnd)
    if look is not None:
        look.apply_emulator_alpha(hwnd)     # the layered style must survive every re-style
    # The clickable render surface is a child window — stamp the whole tree so a
    # tap on Gboard can't activate the emulator and steal Windows focus.
    n = _stamp_children_noactivate(hwnd)
    # Hide the emulator's separate white toolbar window (same PID).
    _hide_emulator_toolbar(hwnd)
    # Re-assert topmost z-order + apply the frame change without activating
    _emu_setpos(hwnd, 0, 0, 0, 0,
                  SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED)
    print(f"[GboardHost] Applied no-activate + topmost styles (top-level + {n} child windows)")

# "Keyboard only" is now achieved by giving the AVD a SHORT physical resolution
# (hw.lcd.height in config.ini), so the whole emulator window is naturally compact.
# The old SetWindowRgn clip is abandoned: on this Qt/GL window it never visually
# clipped (DWM composites the render surface past the region) — it only killed
# mouse hit-testing on the top, which made the window unmovable and the toggle
# button untappable. We now just keep the window region NULL (whole window shown).
# ── Persisted tray settings ──────────────────────────────────────────────────
# Small JSON store next to the run marker. Autostart lives in the registry (it has
# to, Windows reads it), but everything else the tray menu changes belongs here so
# it survives Quit -> Start. Written atomically via os.replace so a crash mid-write
# cannot leave a truncated file that would throw away the user's settings.
_SETTINGS_PATH = os.path.join(os.environ.get("LOCALAPPDATA", ""),
                              "GboardIME", "settings.json")

def _settings_load():
    try:
        # utf-8-sig, not utf-8: Windows editors and PowerShell's Set-Content write a
        # UTF-8 BOM, and plain utf-8 raises on it - which would silently discard the
        # user's settings the first time anyone touched this file by hand.
        with open(_SETTINGS_PATH, "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except FileNotFoundError:
        # Logged, not silent. A missing file and a file that failed to restore look
        # identical in the log otherwise, which made one "my size was forgotten"
        # report much harder to explain than it needed to be.
        log("[settings] no settings file yet - using defaults")
        return {}
    except Exception as e:
        log(f"[settings] unreadable ({e}) - using defaults")
        return {}

def _settings_set(key, value):
    d = _settings_load()
    if d.get(key) == value:
        return                      # nothing changed; skip the disk write
    d[key] = value
    try:
        os.makedirs(os.path.dirname(_SETTINGS_PATH), exist_ok=True)
        tmp = _SETTINGS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, _SETTINGS_PATH)
        log(f"[settings] saved {key}={value!r}")
    except Exception as e:
        log(f"[settings] could not save {key}: {e}")

_emulator_size = (380, 470)   # current (w, h) logical; compact aspect ~1080x1300

# Restore the last keyboard size chosen from the tray. Bounds-checked rather than
# trusted: a hand-edited or corrupted file must not be able to size the window to
# something unusable, since the tray menu is inside that window.
_saved_size = _settings_load().get("keyboard_size")
if (isinstance(_saved_size, (list, tuple)) and len(_saved_size) == 2
        and all(isinstance(v, int) and 200 <= v <= 2000 for v in _saved_size)):
    _emulator_size = (int(_saved_size[0]), int(_saved_size[1]))
    log(f"[settings] restored keyboard size {_emulator_size}")
elif _saved_size is not None:
    log(f"[settings] ignoring invalid saved keyboard size {_saved_size!r}")

# Window position the user dragged to. None means "dock to the bottom-right", which
# is both the default and what the Dock menu item restores.
_manual_pos = None
_saved_pos = _settings_load().get("window_pos")
if (isinstance(_saved_pos, (list, tuple)) and len(_saved_pos) == 2
        and all(isinstance(v, int) for v in _saved_pos)):
    # Not range-checked here: _position_emulator clamps into the current work area,
    # which is the only place that knows the monitor layout.
    _manual_pos = (int(_saved_pos[0]), int(_saved_pos[1]))
    log(f"[settings] restored window position {_manual_pos}")

# Auto show/hide follows the focused Windows text field. Persisted so turning it off
# stays off across Quit -> Start. _auto_mode is declared earlier (it defaults True);
# this reassigns it once the settings file is readable.
_saved_auto = _settings_load().get("auto_mode")
if isinstance(_saved_auto, bool):
    _auto_mode = _saved_auto
    log(f"[settings] restored auto show/hide = {_auto_mode}")

_crop_active   = False        # retained for compatibility; always False now

def _apply_crop_region(hwnd):
    """Always clear any window region (no clip). Kept so leftover regions from an
    older host build get cleared on the next dock."""
    try:
        _SetWindowRgn(hwnd, None, True)   # NULL region → whole window visible
    except Exception:
        pass

DOCK_MARGIN = 10   # gap from the work-area edges when docked

def _work_area():
    """Primary display work area (screen minus taskbar/appbars), physical px.
    We are per-monitor DPI aware, so these are real pixels on any display."""
    try:
        r = _RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
            if r.right > r.left and r.bottom > r.top:
                return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    sw = ctypes.windll.user32.GetSystemMetrics(0)
    sh = ctypes.windll.user32.GetSystemMetrics(1)
    return 0, 0, sw, sh

def _set_manual_pos(x, y):
    """Remember a position the user dragged the window to, so it is restored next
    session instead of snapping back to the bottom-right corner."""
    global _manual_pos
    _manual_pos = (int(x), int(y))
    _settings_set("window_pos", [int(x), int(y)])

def _clear_manual_pos():
    """Back to docked behaviour - used by the 'Dock to bottom-right' menu item."""
    global _manual_pos
    _manual_pos = None
    _settings_set("window_pos", None)

def _position_emulator():
    """Size the emulator and place it: at the user's remembered position if they have
    dragged it, otherwise docked to the bottom-right of the work area."""
    hwnd = _find_emulator_hwnd()
    if not hwnd:
        return
    _make_keyboard_window(hwnd)
    # _emulator_size is in LOGICAL units (chosen while the host was DPI-virtualized);
    # now that we're DPI-aware, scale to PHYSICAL pixels to keep the same visual size.
    scale = _window_scale(hwnd)
    w = int(_emulator_size[0] * scale)
    h = int(_emulator_size[1] * scale)
    # Dock inside the WORK AREA, not the raw screen: the work area excludes the
    # taskbar, so the keyboard never sits under it. (The old code used the full
    # screen height with a hardcoded 50px gap, which is smaller than the taskbar
    # on a scaled display - at 200% it is ~96px - so the window covered it.)
    wl, wt, wr, wb = _work_area()
    # Everything glued around the emulator has to fit too: the top drag handle, the
    # bottom title bar, and any extra key rows/columns. (Before the extras existed
    # the bottom bar was left out, so a docked keyboard pushed it onto the taskbar.)
    # Real current heights (0 when a bar is switched off), the same numbers the bars use.
    if look is not None:
        top_h, bar_h = look.top_px(scale), look.bottom_px(scale)
    else:
        top_h = max(22, int(round(18 * scale)))
        bar_h = max(28, int(round(24 * scale)))
    el, et, er, eb = (0, 0, 0, bar_h)
    if extras is not None:
        try:
            el, et, er, eb = extras.get_extents(scale, bar_h)
        except Exception as e:
            log(f"[extras] extents failed: {e}")
    et += top_h
    aw_max = (wr - wl) - 2 * DOCK_MARGIN - el - er
    ah_max = (wb - wt) - 2 * DOCK_MARGIN - et - eb
    # Clamp so a tall AVD (or a small screen) can never exceed the usable area.
    w = max(120, min(w, aw_max))
    h = max(120, min(h, ah_max))
    # First set the requested width; the emulator aspect-locks the height itself.
    _emu_setpos(hwnd,
                  wr - w - DOCK_MARGIN - er, wb - h - DOCK_MARGIN - eb, w, h, SWP_NOACTIVATE)
    # Re-read the ACTUAL size Qt settled on (aspect lock may have changed the
    # height), clamp again, then dock bottom-right by that real size.
    aw, ah, _, _ = _window_geometry(hwnd)
    if ah > ah_max:
        # Too tall for the work area: shrink by width and let Qt re-lock the aspect.
        w = max(120, int(w * (ah_max / float(ah))))
        _emu_setpos(hwnd,
                      wr - w - DOCK_MARGIN - er, wt + DOCK_MARGIN + et, w, ah_max, SWP_NOACTIVATE)
        aw, ah, _, _ = _window_geometry(hwnd)
    if _manual_pos is None:
        x, y = wr - aw - DOCK_MARGIN - er, wb - ah - DOCK_MARGIN - eb
    else:
        # Clamp into the work area: the saved position may be off-screen now (monitor
        # unplugged, resolution changed), and an unreachable keyboard cannot be
        # dragged back because its drag handles would be off-screen too.
        x = max(wl + el, min(_manual_pos[0], wr - aw - er))
        y = max(wt + et, min(_manual_pos[1], wb - ah - eb))
    _emu_setpos(hwnd, x, y, aw, ah, SWP_NOACTIVATE)
    _apply_crop_region(hwnd)

def _dock_emulator_bottom(w=None, h=None):
    """Move emulator window to the bottom-right of the primary display, topmost."""
    global _emulator_size
    if w is not None and h is not None:
        _emulator_size = (w, h)
    _position_emulator()

def _set_size(w, h):
    """Resize the emulator to (w, h), re-dock to bottom-right, and remember it."""
    global _emulator_size
    _emulator_size = (w, h)
    _position_emulator()
    _settings_set("keyboard_size", [w, h])

def _set_crop(active, frac=None):
    """No-op shim. Keyboard-only is handled by the compact AVD resolution now, so
    the old Windows-side clip does nothing except guarantee the region is cleared.
    Kept so the relay app's CROP messages and the tray menu don't error."""
    log(f"[crop] ignored (handled by compact AVD resolution) active={active}")
    hwnd = _find_emulator_hwnd()
    if hwnd:
        _apply_crop_region(hwnd)

def _nudge_crop(px):
    """No-op (the old manual crop nudge). Kept so the tray menu doesn't error."""
    log("[crop] nudge ignored (handled by compact AVD resolution)")

def _is_emu_shown(hwnd):
    """Real on-screen state — True only if the window is visible AND not minimized.
    The watcher trusts THIS, not the _emulator_visible flag, so a manual minimize or
    any other out-of-band change can't desync auto show/hide."""
    if not hwnd:
        return False
    try:
        if not ctypes.windll.user32.IsWindowVisible(hwnd):
            return False
        if ctypes.windll.user32.IsIconic(hwnd):   # minimized
            return False
    except Exception:
        return False
    return True

# ── GPU boost while the keyboard is showing (NVIDIA only, optional) ──────────
# Glide typing needs the emulator's frames on time: when the GPU parks in its idle
# state (P8, 210 MHz on an RTX 3090 Ti) frames come out late, touch points reach the
# guest clumped (about 20% arriving in the same instant) and Gboard misreads glides.
# A per-app "Prefer maximum performance" profile fixes that but holds the card at P0
# (~113 W) for as long as the emulator process exists, shown, hidden or even paused.
# Instead, two scheduled tasks created once with admin approval lock the GPU's
# minimum clock while the keyboard is visible and reset it afterwards:
#   \GboardIME\GPU Boost   = nvidia-smi --lock-gpu-clocks=1500,2115
#   \GboardIME\GPU Release = nvidia-smi --reset-gpu-clocks
# Measured: 1500 MHz is as smooth as full speed (3.0% vs 3.2% clumped) at ~38 W, and
# release returns to ~33 W within 2 s. The tasks run with highest privileges but only
# ever execute those two fixed commands, and the host can only start them. If the
# tasks do not exist (no NVIDIA card, or the user declined), all of this is a no-op.
_GPU_TASK_BOOST   = r"\GboardIME\GPU Boost"
_GPU_TASK_RELEASE = r"\GboardIME\GPU Release"
_GPU_RELEASE_DELAY = 10.0   # seconds hidden before releasing, so hide/show doesn't flap
_gpu = {"available": None, "boosted": None, "lock": threading.Lock()}
_gpu_wake = threading.Event()   # set when the keyboard is shown, so a parked watcher looks now

def _gpu_tasks_available():
    if _gpu["available"] is None:
        try:
            r = subprocess.run(["schtasks", "/query", "/tn", _GPU_TASK_BOOST],
                               capture_output=True, timeout=10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            _gpu["available"] = (r.returncode == 0)
        except Exception:
            _gpu["available"] = False
        log(f"[gpu] boost tasks {'found' if _gpu['available'] else 'not installed - boost disabled'}")
    return _gpu["available"]

def _gpu_set(boost):
    """Boost or release the GPU clock floor. Cheap and idempotent."""
    if not _gpu_tasks_available():
        return
    with _gpu["lock"]:
        if _gpu["boosted"] == boost:
            return
        _gpu["boosted"] = boost
    try:
        subprocess.run(["schtasks", "/run", "/tn", _GPU_TASK_BOOST if boost else _GPU_TASK_RELEASE],
                       capture_output=True, timeout=10,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        log(f"[gpu] {'boost' if boost else 'release'}")
    except Exception as e:
        log(f"[gpu] {'boost' if boost else 'release'} failed: {e}")

def _gpu_boost_thread():
    """Follow the keyboard's REAL on-screen state (covers the hotkey, auto show/hide,
    the minimize buttons and anything else) and boost/release to match."""
    hidden_since = None
    hwnd, hwnd_at = None, 0.0
    while True:
        # Hidden and already released (or no boost tasks at all): nothing to follow
        # quickly, show_emulator() wakes this thread itself, and a window that appears
        # by other means is noticed within a second.
        parked = (_gpu["available"] is False
                  or (hidden_since is not None
                      and time.monotonic() - hidden_since >= _GPU_RELEASE_DELAY
                      and _gpu["boosted"] is not True))
        _gpu_wake.wait(1.0 if parked else 0.25)
        _gpu_wake.clear()
        try:
            now = time.monotonic()
            if not hwnd or now - hwnd_at > 5.0:     # EnumWindows is not free; cache it
                hwnd, hwnd_at = _find_emulator_hwnd(), now
            shown = bool(hwnd) and _is_emu_shown(hwnd)
        except Exception:
            shown = False
        if shown:
            hidden_since = None
            _gpu_set(True)
        elif hidden_since is None:
            hidden_since = time.monotonic()
        elif time.monotonic() - hidden_since >= _GPU_RELEASE_DELAY:
            _gpu_set(False)

def show_emulator(manual=False):
    """Raise the keyboard without stealing focus. manual=True marks it as a hotkey
    show (so physical typing won't auto-hide it)."""
    global _emulator_visible, _auto_shown, _target_hwnd
    # Start the GPU clock ramp straight away (it takes ~0.5 s) rather than waiting for
    # the watcher's next tick. Off-thread so the show itself is never delayed.
    threading.Thread(target=_gpu_set, args=(True,), daemon=True).start()
    _gpu_wake.set()
    hwnd = _find_emulator_hwnd()
    if not hwnd:
        log("[auto] show: emulator window not found")
        return
    # Snapshot the current target BEFORE showing the emulator so we don't
    # accidentally overwrite it with the emulator hwnd.
    cur_fg = ctypes.windll.user32.GetForegroundWindow()
    if _is_target_candidate(cur_fg):
        with _target_lock:
            _target_hwnd = cur_fg
    # Apply touch-keyboard styles so taps never steal focus, then show without
    # activating. If it was MINIMIZED, SW_SHOWNA leaves it minimized — use
    # SW_SHOWNOACTIVATE to un-minimize without stealing focus.
    _make_keyboard_window(hwnd)
    if ctypes.windll.user32.IsIconic(hwnd):
        ctypes.windll.user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    else:
        ctypes.windll.user32.ShowWindow(hwnd, SW_SHOWNA)
    _emu_setpos(hwnd, 0, 0, 0, 0,
                  SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
    _emulator_visible = True
    _auto_shown = (not manual)
    log(f"[auto] shown (manual={manual})")

def hide_emulator():
    global _emulator_visible, _auto_shown
    hwnd = _find_emulator_hwnd()
    if not hwnd:
        return
    ctypes.windll.user32.ShowWindow(hwnd, SW_HIDE)
    _emulator_visible = False
    _auto_shown = False
    log("[auto] hidden")

def toggle_emulator():
    hwnd = _find_emulator_hwnd()
    if not hwnd:
        log("[auto] toggle: emulator window not found")
        return
    # Decide from the REAL window state (visible & not minimized), so the hotkey
    # works even if the flag desynced (e.g. after a manual minimize).
    if _is_emu_shown(hwnd):
        hide_emulator()
    else:
        show_emulator(manual=True)

# ── Edge bars ────────────────────────────────────────────────────────────────
# A borderless emulator window has no caption to drag or minimize, so look.py draws a
# bar (or a small tab, or nothing) on its top and bottom edges: a drag handle plus a
# minimize button that hides the keyboard like Ctrl+Alt+K. Their style, thickness and
# transparency are set from the tray's "Window look..." window.

def _minimize_from_bar():
    """The bar's minimize button. Suppress BEFORE hiding so the watcher can't re-show in
    between: the bar never takes focus, so the text field stays focused and auto-show
    would otherwise negate the click on the next tick."""
    _suppress_request.set()
    hide_emulator()

def _titlebar_thread():
    """Owns the host's one Tk interpreter. The bars (look.py) and the extra key bars
    (extras.py) are toplevels of its hidden root; Tk is not thread-safe, so every window
    has to live in this thread."""
    try:
        import tkinter as tk
    except Exception as e:
        log(f"[titlebar] tkinter unavailable, skipping custom bar: {e}")
        return
    root = tk.Tk()
    root.withdraw()
    if look is not None:
        try:
            look.attach(root)
            log("[titlebar] edge bars started")
        except Exception as e:
            log(f"[look] attach failed: {e}")
    if extras is not None:
        try:
            extras.attach(root)
        except Exception as e:
            log(f"[extras] attach failed: {e}")
    try:
        root.mainloop()
    except Exception as e:
        log(f"[titlebar] mainloop ended: {e}")

# ── Android bi-directional sync (host → relay app) ───────────────────────────

# Re-sync coordination. After a bare Enter (which usually submits a chat message and
# blanks the input box) we want ONE fresh SYNC so Gboard follows the now-empty field.
# The stable-key logic suppresses it (same field identity), so we arm a short retry
# DEADLINE the focus watcher honours. A deadline (not a one-shot Event) is used because
# Electron/UIA focus detection flickers — a single attempt at a fixed delay often lands
# on a tick where the field reads as non-editable and is silently missed. The watcher
# retries every tick until it catches an editable focus, or the window expires.
_last_sync_key      = None   # owned by the focus watcher; module-level so Enter can reset it
_resync_deadline    = 0.0    # wall-clock; while now < this, the watcher keeps trying to resync
_resync_base_inject = 0.0    # _last_inject_time at Enter; cancels the resync if a newer inject appears
_resync_log_count   = 0      # diagnostic: how many watcher ticks since last _arm_resync

def _arm_resync(window=4.0):
    """Arm a one-shot field re-sync, retried for up to `window` seconds. Cancelled
    automatically if the user starts typing a NEW message before it fires (so it can
    never wipe in-progress text)."""
    global _resync_deadline, _resync_base_inject, _resync_log_count
    _resync_base_inject = _last_inject_time
    _resync_deadline    = time.time() + window
    _resync_log_count   = 0   # diagnostic: reset per-arm log counter

def send_to_android(cmd: str) -> bool:
    """Write a newline-terminated command to the connected Android relay app.
    Returns True only if the bytes were actually handed to a live socket."""
    with _client_lock:
        conn = _client_conn
    if conn is None:
        return False
    try:
        conn.sendall((cmd + "\n").encode("utf-8"))
        return True
    except Exception as e:
        log(f"[sync] send_to_android error: {e}")
        return False


def _get_cursor_only(ctrl):
    """Return (sel_start, sel_end, text_len) char offsets from a UIA control, or None.
    Tries EM_GETSEL first (fast, cross-process safe for Win32 Edit controls),
    then falls back to the UIA TextPattern selection (rich-text / WPF / many
    framework editors that don't answer EM_GETSEL). text_len lets callers tell a
    genuine backward reposition (caret < end) from the normal at-end typing state."""
    if ctrl is None:
        return None
    # Fast path: classic Win32 Edit control.
    try:
        hwnd = ctrl.NativeWindowHandle
        if hwnd:
            EM_GETSEL = 0x00B0
            WM_GETTEXTLENGTH = 0x000E
            ret = ctypes.windll.user32.SendMessageW(
                ctypes.c_void_p(hwnd), EM_GETSEL, 0, 0)
            ret_u = ret & 0xFFFFFFFF          # treat as unsigned 32-bit
            if ret_u != 0xFFFFFFFF:           # 0xFFFF_FFFF = selection too large
                s = ret_u & 0xFFFF
                e = (ret_u >> 16) & 0xFFFF
                tlen = ctypes.windll.user32.SendMessageW(
                    ctypes.c_void_p(hwnd), WM_GETTEXTLENGTH, 0, 0) & 0x7FFFFFFF
                return (s, e, tlen)
    except Exception:
        pass
    # Fallback: UIA TextPattern selection -> char offsets from the document start.
    try:
        tp = ctrl.GetTextPattern()
        if tp is not None:
            sel = tp.GetSelection()
            if sel and len(sel) > 0:
                rng = sel[0]
                doc = tp.DocumentRange
                # endpoint ids: Start=0, End=1. Build [docStart .. rng.Start] and
                # [docStart .. rng.End]; their text lengths are the char offsets.
                a = doc.Clone(); a.MoveEndpointByRange(1, rng, 0)
                start = len(a.GetText(-1))
                b = doc.Clone(); b.MoveEndpointByRange(1, rng, 1)
                end = len(b.GetText(-1))
                total = len(doc.GetText(-1))
                return (start, end, total)
    except Exception:
        pass
    return None


def _click_watch_thread():
    """Keep the relay aligned when the user repositions the Windows caret by MOUSE /
    TOUCH click. Reading the exact caret offset back from the app was the obvious
    approach, but for Electron/Chromium apps (Discord, Slack, VS Code) UIA text
    access is both ~1 s slow AND returns offsets measured against the whole page, not
    the field — unusable. So instead of moving the relay caret we RESET the relay
    buffer on a click: the next thing typed then inserts at wherever the Windows caret
    now is, so words never jumble after you click an earlier word to fix it.

    Detection is instant and UIA-free: poll the async left-button state (~30 ms) and
    fire on button-release. Guards so it only fires on a real reposition click:
      * keyboard must be up and the foreground must NOT be the emulator;
      * it must be a CLICK, not a drag (release within a few px of the press) — this
        excludes window-handle drags and text-selection drags;
      * >0.3 s since our own last keystroke (don't fire mid-typing burst);
      * debounced to at most once per 0.4 s.
    CLEAR only resets the Android relay's local buffer; it never touches Windows text.
    """
    u = ctypes.windll.user32
    u.WindowFromPoint.restype  = ctypes.c_void_p
    u.WindowFromPoint.argtypes = [_POINT]
    u.GetAncestor.restype  = ctypes.c_void_p
    u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]

    def _cls(hwnd):
        try:
            b = ctypes.create_unicode_buffer(64)
            u.GetClassNameW(ctypes.c_void_p(hwnd), b, 64)
            return b.value
        except Exception:
            return ""

    log("[click] click-watch thread started")
    prev_down = False
    last_clear = 0.0
    while True:
        try:
            time.sleep(0.02)
            down = bool(u.GetAsyncKeyState(0x01) & 0x8000)   # VK_LBUTTON (mouse)
            if down and not prev_down:                        # press = act immediately
                now = time.time()
                emu = _find_emulator_hwnd()
                pt = _POINT(); u.GetCursorPos(ctypes.byref(pt))
                h = u.WindowFromPoint(pt)
                root = u.GetAncestor(h, 2) if h else None     # GA_ROOT
                cls = _cls(root) if root else ""
                # Skip clicks on the emulator itself or our own Tk drag handles — those
                # are keyboard/handle interactions, not a text-field reposition. Don't
                # require the keyboard to be visible: clearing an unused relay is
                # harmless and it may be momentarily hidden when you reach over to click.
                on_emu = (emu and root == emu) or cls.startswith("Tk") \
                         or cls.startswith("Qt")
                ok = (not on_emu and now - last_clear > 0.4)
                if ok:
                    send_to_android("CLEAR")
                    last_clear = now
                    log(f"[click] CLEAR on mouse click (cls={cls!r})")
            prev_down = down

            # (Touch-tap reposition CLEAR is disabled — see _touch_watch_thread note.
            #  The mouse click path above is the reliable reposition trigger.)
        except Exception as e:
            log(f"[click] watch error (continuing): {e!r}")
            time.sleep(0.3)


# ── Pen glide typing: DO NOT re-add a low-level mouse hook ────────────────
# 2026-08-25: an attempt to fix pen swipe lag by installing a WH_MOUSE_LL hook
# here (swallow the pen-tagged event, re-emit it untagged via SendInput) FROZE
# THE ENTIRE DESKTOP. Recording exactly why, because the diagnosis that led to
# it was correct and the idea will look tempting again.
#
# What is true, and still measured:
#   Windows delivers pen as synthesized legacy mouse tagged 0xFF515700 (bit 0x80
#   = pen). At the hook it is pristine: 266 Hz, 0% batched, 0% stalled. Inside
#   the guest the same stroke is ~140 Hz, 66% batched, 78% of time stalled. So
#   the EMULATOR mangles pen input, and it handles plain mouse input perfectly
#   (a synthetic 250 Hz drag arrived 201/200 points, 0% stalls).
#
# Why the hook fix is nonetheless unshippable:
#   WH_MOUSE_LL is GLOBAL and SYNCHRONOUS. Every mouse/pen/touch event in the
#   whole session is marshalled into THIS process and Windows blocks that input
#   until the callback returns. The callback is Python, so it must take the GIL
#   - and this host runs ~12 other threads, several doing UIA/COM calls that
#   hold the GIL for hundreds of milliseconds. Every such call stalled all
#   system input. Input to ELEVATED windows is exempt from a non-elevated
#   process's hook (UIPI), which is why Task Manager stayed usable and nothing
#   else did; that asymmetry is the signature of this bug, not a coincidence.
#
# Secondary faults in that attempt, for the record: no user-reachable kill
# switch, so recovery needed a hard power-off; and dropped re-emissions turned
# glides into single taps.
#
# If this is ever revisited, the hook must NOT live in this process. It needs a
# tiny native (C) helper with no GIL, no COM, and no other threads, doing
# nothing but the tag swap - or better, fix delivery on the emulator side
# instead of intercepting Windows input at all.


# ── Global touch-tap detection (Raw Input from the HID digitizer) ─────────────
# Chromium/Electron consumes touch as pointer input and emits NO mouse events, so
# the mouse click-watcher above never sees touch taps. To catch them we register a
# raw-input SINK for the touchscreen (HID usage page 0x0D / usage 0x04), parse each
# report for the contact's X/Y, map it to the screen, and — if the tap did NOT land
# on the emulator window — treat it as a Windows caret reposition and CLEAR the relay
# (same as a mouse click). Landing ON the emulator means it's a Gboard key/swipe, so
# we ignore it. All UIA-free and fast.
from ctypes import wintypes as _wt

_RID_INPUT           = 0x10000003
_RIDI_PREPARSEDDATA  = 0x20000005
_RIDEV_INPUTSINK     = 0x00000100
_RIM_TYPEHID         = 2
_WM_INPUT            = 0x00FF
_HIDP_Input          = 0
_HIDP_STATUS_SUCCESS = 0x00110000

class _RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", _wt.USHORT), ("usUsage", _wt.USHORT),
                ("dwFlags", _wt.DWORD), ("hwndTarget", _wt.HWND)]

class _RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [("dwType", _wt.DWORD), ("dwSize", _wt.DWORD),
                ("hDevice", _wt.HANDLE), ("wParam", _wt.WPARAM)]

class _HIDP_CAPS(ctypes.Structure):
    _fields_ = [("Usage", _wt.USHORT), ("UsagePage", _wt.USHORT),
                ("InputReportByteLength", _wt.USHORT),
                ("OutputReportByteLength", _wt.USHORT),
                ("FeatureReportByteLength", _wt.USHORT),
                ("Reserved", _wt.USHORT * 17),
                ("NumberLinkCollectionNodes", _wt.USHORT),
                ("NumberInputButtonCaps", _wt.USHORT),
                ("NumberInputValueCaps", _wt.USHORT),
                ("NumberInputDataIndices", _wt.USHORT),
                ("NumberOutputButtonCaps", _wt.USHORT),
                ("NumberOutputValueCaps", _wt.USHORT),
                ("NumberOutputDataIndices", _wt.USHORT),
                ("NumberFeatureButtonCaps", _wt.USHORT),
                ("NumberFeatureValueCaps", _wt.USHORT),
                ("NumberFeatureDataIndices", _wt.USHORT)]

class _HIDP_VALUE_CAPS(ctypes.Structure):
    _fields_ = [("UsagePage", _wt.USHORT), ("ReportID", ctypes.c_ubyte),
                ("IsAlias", ctypes.c_ubyte), ("BitField", _wt.USHORT),
                ("LinkCollection", _wt.USHORT), ("LinkUsage", _wt.USHORT),
                ("LinkUsagePage", _wt.USHORT), ("IsRange", ctypes.c_ubyte),
                ("IsStringRange", ctypes.c_ubyte), ("IsDesignatorRange", ctypes.c_ubyte),
                ("IsAbsolute", ctypes.c_ubyte), ("HasNull", ctypes.c_ubyte),
                ("Reserved", ctypes.c_ubyte), ("BitSize", _wt.USHORT),
                ("ReportCount", _wt.USHORT), ("Reserved2", _wt.USHORT * 5),
                ("UnitsExp", _wt.ULONG), ("Units", _wt.ULONG),
                ("LogicalMin", _wt.LONG), ("LogicalMax", _wt.LONG),
                ("PhysicalMin", _wt.LONG), ("PhysicalMax", _wt.LONG),
                # union {Range; NotRange} — 8 USHORTs either way; [0]=UsageMin/Usage
                ("Usage", _wt.USHORT), ("UsageMax", _wt.USHORT),
                ("StringMin", _wt.USHORT), ("StringMax", _wt.USHORT),
                ("DesignatorMin", _wt.USHORT), ("DesignatorMax", _wt.USHORT),
                ("DataIndexMin", _wt.USHORT), ("DataIndexMax", _wt.USHORT)]

_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, _wt.HWND, _wt.UINT,
                              _wt.WPARAM, _wt.LPARAM)

_touch_keepalive = []   # keep WNDPROC / structs alive for the process lifetime
# Device-name substrings (lowercase) to IGNORE for touch caret sync — the spacedesk
# virtual digitizer, whose raw coordinates don't correspond to the display. Only the
# real 4K touchscreen is trusted. Refined once we see the actual device names.
_TOUCH_EXCLUDE = ["spacedesk", "virtual", "ddk"]

def _touch_watch_thread():
    try:
        _touch_watch_impl()
    except Exception as e:
        import traceback
        log(f"[touch] thread crashed: {e!r}\n{traceback.format_exc()}")

def _touch_watch_impl():
    u   = ctypes.windll.user32
    hid = ctypes.windll.hid
    k32 = ctypes.windll.kernel32
    k32.GetModuleHandleW.restype = ctypes.c_void_p
    u.DefWindowProcW.restype  = ctypes.c_longlong
    u.DefWindowProcW.argtypes = [_wt.HWND, _wt.UINT, _wt.WPARAM, _wt.LPARAM]

    u.GetRawInputData.argtypes = [_wt.HANDLE, _wt.UINT, ctypes.c_void_p,
                                  ctypes.POINTER(_wt.UINT), _wt.UINT]
    u.GetRawInputDeviceInfoW.argtypes = [_wt.HANDLE, _wt.UINT, ctypes.c_void_p,
                                         ctypes.POINTER(_wt.UINT)]
    hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(_HIDP_CAPS)]
    hid.HidP_GetValueCaps.argtypes = [ctypes.c_int, ctypes.POINTER(_HIDP_VALUE_CAPS),
                                      ctypes.POINTER(_wt.USHORT), ctypes.c_void_p]
    hid.HidP_GetUsageValue.argtypes = [ctypes.c_int, _wt.USHORT, _wt.USHORT, _wt.USHORT,
                                       ctypes.POINTER(_wt.ULONG), ctypes.c_void_p,
                                       ctypes.c_char_p, _wt.ULONG]
    u.RegisterRawInputDevices.argtypes = [ctypes.c_void_p, _wt.UINT, _wt.UINT]
    u.RegisterRawInputDevices.restype  = _wt.BOOL
    u.GetMessageW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, _wt.UINT, _wt.UINT]

    u.GetRawInputDeviceInfoW.restype = ctypes.c_int
    state = {"last_clear": 0.0, "dev_cache": {}, "name_cache": {}}
    RIDI_DEVICENAME = 0x20000007

    def _dev_name(hdev):
        nm = state["name_cache"].get(hdev)
        if nm is not None:
            return nm
        nsz = _wt.UINT(0)
        u.GetRawInputDeviceInfoW(_wt.HANDLE(hdev), RIDI_DEVICENAME, None,
                                 ctypes.byref(nsz))
        nm = ""
        if nsz.value:
            nb = ctypes.create_unicode_buffer(nsz.value + 1)
            u.GetRawInputDeviceInfoW(_wt.HANDLE(hdev), RIDI_DEVICENAME, nb,
                                     ctypes.byref(nsz))
            nm = nb.value
        state["name_cache"][hdev] = nm
        return nm

    def _handle_input(lparam):
        # Parse the contact X/Y and map to the primary display, then only CLEAR when
        # the tap is NOT on the emulator (a real caret reposition). We also skip taps
        # from the spacedesk virtual digitizer, whose coordinates don't correspond to
        # the display — only the REAL 4K touchscreen is trusted (_TOUCH_EXCLUDE names).
        global _last_emu_touch
        size = _wt.UINT(0)
        u.GetRawInputData(_wt.HANDLE(lparam), _RID_INPUT, None,
                          ctypes.byref(size), ctypes.sizeof(_RAWINPUTHEADER))
        if size.value == 0:
            return
        buf = (ctypes.c_ubyte * size.value)()
        if u.GetRawInputData(_wt.HANDLE(lparam), _RID_INPUT, buf,
                             ctypes.byref(size), ctypes.sizeof(_RAWINPUTHEADER)) <= 0:
            return
        hdr = ctypes.cast(buf, ctypes.POINTER(_RAWINPUTHEADER)).contents
        if hdr.dwType != _RIM_TYPEHID:
            return   # mouse — the click watcher handles those
        hdev = hdr.hDevice
        name = _dev_name(hdev)
        lname = name.lower()
        if any(x in lname for x in _TOUCH_EXCLUDE):
            return   # nothing below has a side effect for these, so skip the parsing too

        off = ctypes.sizeof(_RAWINPUTHEADER)
        size_hid = int.from_bytes(bytes(buf[off:off+4]), "little")
        count    = int.from_bytes(bytes(buf[off+4:off+8]), "little")
        report0  = off + 8
        if size_hid == 0 or count == 0:
            return

        # A digitizer's report layout never changes, so read its preparsed data and axis
        # ranges once per device instead of on every report (a glide sends hundreds a second).
        dev = state["dev_cache"].get(hdev)
        if dev is None:
            psz = _wt.UINT(0)
            u.GetRawInputDeviceInfoW(_wt.HANDLE(hdev), _RIDI_PREPARSEDDATA, None,
                                     ctypes.byref(psz))
            if psz.value == 0:
                return
            prep = (ctypes.c_ubyte * psz.value)()
            u.GetRawInputDeviceInfoW(_wt.HANDLE(hdev), _RIDI_PREPARSEDDATA, prep,
                                     ctypes.byref(psz))
            prep_p = ctypes.cast(prep, ctypes.c_void_p)
            caps = _HIDP_CAPS()
            if hid.HidP_GetCaps(prep_p, ctypes.byref(caps)) != _HIDP_STATUS_SUCCESS:
                return
            n = _wt.USHORT(caps.NumberInputValueCaps)
            if n.value == 0:
                return
            vcaps = (_HIDP_VALUE_CAPS * n.value)()
            if hid.HidP_GetValueCaps(_HIDP_Input, vcaps, ctypes.byref(n),
                                     prep_p) != _HIDP_STATUS_SUCCESS:
                return
            xmax = ymax = 0
            for i in range(n.value):
                vc = vcaps[i]
                if vc.UsagePage == 0x01 and vc.Usage == 0x30:   xmax = vc.LogicalMax
                elif vc.UsagePage == 0x01 and vc.Usage == 0x31: ymax = vc.LogicalMax
            if xmax <= 0 or ymax <= 0:
                return
            dev = (prep, prep_p, xmax, ymax)
            state["dev_cache"][hdev] = dev
        prep, prep_p, xmax, ymax = dev

        rpt = (ctypes.c_char * size_hid).from_buffer(buf, report0)
        xval = _wt.ULONG(0); yval = _wt.ULONG(0)
        if (hid.HidP_GetUsageValue(_HIDP_Input, 0x01, 0, 0x30, ctypes.byref(xval),
                                   prep_p, rpt, size_hid) != _HIDP_STATUS_SUCCESS
            or hid.HidP_GetUsageValue(_HIDP_Input, 0x01, 0, 0x31, ctypes.byref(yval),
                                      prep_p, rpt, size_hid) != _HIDP_STATUS_SUCCESS):
            return

        sw = u.GetSystemMetrics(0); sh = u.GetSystemMetrics(1)   # primary display px
        sx = int(xval.value / xmax * sw)
        sy = int(yval.value / ymax * sh)

        now = time.time()
        emu = _find_emulator_hwnd()
        on_emu = False
        _er = None
        if emu:
            rc = _RECT(); _GetWindowRect(ctypes.c_void_p(emu), ctypes.byref(rc))
            _er = (rc.left, rc.top, rc.right, rc.bottom)
            pad = 45
            on_emu = (rc.left - pad <= sx <= rc.right + pad
                      and rc.top - pad <= sy <= rc.bottom + pad)
        if on_emu:
            _last_emu_touch = now
        # Log the decision once per distinct tap (gap since the last touch event).
        settled = now - state.get("last_log", 0) > 0.3
        if settled:
            state["last_log"] = now
            log(f"[touch] tap screen=({sx},{sy}) on_emu={on_emu} "
                f"-> {'skip (Gboard)' if on_emu else 'CLEAR (reposition)'}")
        if not on_emu and now - state["last_clear"] > 0.4:
            send_to_android("CLEAR")
            state["last_clear"] = now

    def _wndproc(hwnd, msg, wparam, lparam):
        if msg == _WM_INPUT:
            try:
                _handle_input(lparam)
            except Exception as e:
                log(f"[touch] parse error: {e!r}")
        return u.DefWindowProcW(hwnd, msg, wparam, lparam)

    proc = _WNDPROC(_wndproc)
    _touch_keepalive.append(proc)      # keep alive for process lifetime
    CLASS = "GboardIMETouchSink"
    class _WNDCLASS(ctypes.Structure):
        _fields_ = [("style", _wt.UINT), ("lpfnWndProc", _WNDPROC),
                    ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", _wt.HINSTANCE), ("hIcon", _wt.HANDLE),
                    ("hCursor", _wt.HANDLE), ("hbrBackground", _wt.HANDLE),
                    ("lpszMenuName", _wt.LPCWSTR), ("lpszClassName", _wt.LPCWSTR)]
    wc = _WNDCLASS()
    wc.lpfnWndProc = proc
    wc.hInstance = k32.GetModuleHandleW(None)
    wc.lpszClassName = CLASS
    u.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASS)]
    if not u.RegisterClassW(ctypes.byref(wc)):
        log("[touch] RegisterClassW failed; touch tap sync disabled")
        return
    # A normal (never-shown) top-level window — NOT message-only (HWND_MESSAGE),
    # which does not receive WM_INPUT. WS_OVERLAPPED, never ShowWindow'd.
    WS_OVERLAPPED = 0x00000000
    u.CreateWindowExW.restype  = _wt.HWND
    u.CreateWindowExW.argtypes = [_wt.DWORD, _wt.LPCWSTR, _wt.LPCWSTR, _wt.DWORD,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                  ctypes.c_void_p]
    hwnd = u.CreateWindowExW(0, CLASS, "GboardIMETouchSink", WS_OVERLAPPED,
                             0, 0, 0, 0, None, None, wc.hInstance, None)
    if not hwnd:
        log("[touch] CreateWindow failed; touch tap sync disabled")
        return

    # Register every digitizer usage so we catch whatever the touchscreen/pen reports
    # as: touchscreen (0x04), pen (0x02), digitizer (0x01), touchpad (0x05). The generic
    # mouse is deliberately NOT registered: its reports are ignored below, but as a sink
    # it would wake this thread (and run two GetRawInputData calls) on every mouse move.
    devs = [(0x0D, 0x04), (0x0D, 0x02), (0x0D, 0x01), (0x0D, 0x05)]
    rids = (_RAWINPUTDEVICE * len(devs))()
    for i, (pg, us) in enumerate(devs):
        rids[i] = _RAWINPUTDEVICE(pg, us, _RIDEV_INPUTSINK, hwnd)
    if not u.RegisterRawInputDevices(rids, len(devs),
                                     ctypes.sizeof(_RAWINPUTDEVICE)):
        log("[touch] RegisterRawInputDevices failed; tap sync off")
        return
    log(f"[touch] touch-tap watcher started ({len(devs)} raw-input devices)")

    msg = _wt.MSG() if hasattr(_wt, "MSG") else None
    class _MSG(ctypes.Structure):
        _fields_ = [("hwnd", _wt.HWND), ("message", _wt.UINT),
                    ("wParam", _wt.WPARAM), ("lParam", _wt.LPARAM),
                    ("time", _wt.DWORD), ("pt_x", _wt.LONG), ("pt_y", _wt.LONG)]
    m = _MSG()
    while u.GetMessageW(ctypes.byref(m), None, 0, 0) > 0:
        u.TranslateMessage(ctypes.byref(m))
        u.DispatchMessageW(ctypes.byref(m))


def _find_editable_descendant(ctrl, depth=6):
    """Recursively search ctrl's descendants for an editable Edit/Document control.
    Needed for Electron/Chromium apps (Discord, Slack, VS Code...) where UIA's
    GetFocusedControl() returns a parent GroupControl/DocumentControl/PaneControl
    instead of the actual textarea inside it, so _is_editable_focus(ctrl) is False
    even though there IS an editable field in the subtree."""
    if ctrl is None:
        return None
    try:
        if _is_editable_focus(ctrl):
            return ctrl
    except Exception:
        pass
    if depth <= 0:
        return None
    try:
        child = ctrl.GetFirstChildControl()
    except Exception:
        return None
    while child is not None:
        try:
            found = _find_editable_descendant(child, depth - 1)
            if found is not None:
                return found
            child = child.GetNextSiblingControl()
        except Exception:
            break
    return None


def _sync_field_to_android_thread():
    """Background thread: read the focused Windows field (text + cursor) and send
    SYNC to the Android relay app so Gboard's buffer matches the new field."""
    global _last_sync_key
    started = time.time()
    ctypes.windll.ole32.CoInitialize(None)
    try:
        import uiautomation as auto
        auto.SetGlobalSearchTimeout(0.5)
        fg = ctypes.windll.user32.GetForegroundWindow()
        if fg and _is_emulator_window(fg):
            return
        ctrl = auto.GetFocusedControl()
        if ctrl is not None and not _is_editable_focus(ctrl):
            # Electron/Chromium fallback: focused element may be a GroupControl that
            # WRAPS the actual textarea (some Electron apps do this, esp. after Enter).
            inner = _find_editable_descendant(ctrl)
            if inner is not None:
                log(f"[sync] using editable descendant ({inner.ControlTypeName}) of focused {ctrl.ControlTypeName}")
                ctrl = inner
        if ctrl is None or not _is_editable_focus(ctrl):
            return

        # 1. Read text — ValuePattern first (simple Edit), then TextPattern (rich text)
        text = None
        try:
            vp = ctrl.GetValuePattern()
            if vp is not None:
                text = vp.Value
        except Exception:
            pass
        if text is None:
            try:
                tp = ctrl.GetTextPattern()
                if tp is not None:
                    text = tp.DocumentRange.GetText(8000)
            except Exception:
                pass
        if text is None:
            text = ""
        # PLACEHOLDER GUARD. An EMPTY field often reports its placeholder as the
        # text: Chromium/Electron surface it through TextPattern and as the node's
        # Name/HelpText. Syncing that meant the relay buffer held e.g.
        # "Type / for commands", so Gboard treated "commands" as a real trailing
        # word and its first correction replaced the user's opening tap/swipe with
        # it. Treat text that merely echoes the placeholder as an EMPTY field.
        if text:
            native = False
            try:
                native = ctrl.ControlTypeName in _EDITABLE_CTRLS
            except Exception:
                pass
            if not native:
                # Electron/Chromium contenteditable reached through the
                # GroupControl-with-TextPattern fallback. Its text is NOT
                # trustworthy: when the field is EMPTY it reports the rendered
                # PLACEHOLDER ("Type / for commands"), which we then seeded into the
                # relay buffer - Gboard treated the trailing "commands" as a real
                # word and autocorrected the user's first tap/swipe into it. These
                # wrappers also report page-relative caret offsets. Treat them as
                # unreadable and let the shadow padding take over: the editing panel
                # stays enabled and every relayed edit is relative anyway.
                log(f"[sync] electron wrapper - text not trusted ({text.strip()[:32]!r})")
                text = ""
            else:
                # Native field: a real <input>/<textarea> can still report its
                # placeholder attribute via Name/HelpText. Ignore that too.
                probe = text.strip()
                for pid in (_UIA_NAME, _UIA_HELPTEXT):
                    try:
                        v = ctrl.GetPropertyValue(pid)
                    except Exception:
                        v = None
                    if v and str(v).strip() == probe:
                        log(f"[sync] placeholder ignored: {probe[:40]!r}")
                        text = ""
                        break
        # Cap: Android relay trims buffer at 800 chars; send last 4000 for context
        if len(text) > 4000:
            text = text[-4000:]

        # 2. Read cursor (fast path: EM_GETSEL; fallback: cursor at end)
        cur = _get_cursor_only(ctrl)
        if cur is not None:
            sel_start = max(0, min(cur[0], len(text)))
            sel_end   = max(0, min(cur[1], len(text)))
        else:
            sel_start = sel_end = len(text)   # default: cursor at end

        # Reading the field takes up to a second. A word typed meanwhile (usually the
        # first swipe right after tapping into the box) is missing from what was read,
        # and sending it would make the relay drop that word. Skip, and let the focus
        # watcher read again once typing pauses.
        # A swipe still in progress has sent nothing yet, so also look at touches on
        # the emulator: the SYNC's setText restarts Gboard's input and the half-drawn
        # word is thrown away before it ever reaches the relay.
        if _last_relay_edit >= started or _last_emu_touch >= started - 0.3:
            _last_sync_key = None
            log("[sync] skipped: typing started while the field was being read")
            return

        # 3. Send. Retry briefly so a focus change that lands during the startup
        #    connection handshake isn't silently dropped (SYNC is one-shot per field).
        text_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        msg = f"SYNC:{text_b64}:{sel_start}:{sel_end}"
        sent = False
        for _ in range(10):
            if send_to_android(msg):
                sent = True
                break
            time.sleep(0.3)
        if sent:
            log(f"[sync] SYNC sent: len={len(text)} sel={sel_start}:{sel_end}")
        else:
            log(f"[sync] SYNC dropped (no client connected): len={len(text)}")
    except Exception as e:
        log(f"[sync] _sync_field_to_android_thread error: {e}")
    finally:
        ctypes.windll.ole32.CoUninitialize()


# ── Auto show/hide: focus watcher (UI Automation) ────────────────────────────
# Editable control types we treat as "an input box" (by ControlTypeName).
_EDITABLE_CTRLS = {"EditControl", "DocumentControl", "ComboBoxControl"}

# UIA property ids for the Electron/Chromium fallback below.
_UIA_LEGACY_ROLE  = 30095   # UIA_LegacyIAccessibleRolePropertyId
_UIA_LEGACY_STATE = 30096   # UIA_LegacyIAccessibleStatePropertyId
_UIA_ARIA_ROLE    = 30101   # UIA_AriaRolePropertyId
_UIA_HAS_TEXTPATTERN = 30040   # UIA_IsTextPatternAvailablePropertyId
_UIA_NAME            = 30005   # UIA_NamePropertyId
_UIA_HELPTEXT        = 30013   # UIA_HelpTextPropertyId (placeholder for Chromium)
_MSAA_ROLE_TEXT   = 42      # ROLE_SYSTEM_TEXT (selectable/editable text)
_MSAA_STATE_READONLY = 0x40
_ARIA_TEXT_ROLES  = {"textbox", "searchbox"}

def _is_editable_focus(ctrl):
    """True if the UIA-focused control is a writable text field."""
    if ctrl is None:
        return False
    try:
        ctn = ctrl.ControlTypeName
    except Exception:
        return False
    if ctn in _EDITABLE_CTRLS:
        # Reject read-only fields (labels rendered as Edit, disabled boxes, etc.)
        try:
            if not ctrl.IsEnabled:
                return False
        except Exception:
            pass
        try:
            vp = ctrl.GetValuePattern()
            if vp is not None and vp.IsReadOnly:
                return False
        except Exception:
            pass
        return True
    # Electron/Chromium fallback: contenteditable inputs focus as a GroupControl /
    # TextControl wrapper (not Edit/Document), so the type check above misses them
    # and auto-show never fires. All checks below are CHEAP single-property reads
    # (milliseconds) — never TextPattern range reads (~1s on Electron).
    if ctn in ("GroupControl", "PaneControl", "TextControl"):
        # MSAA legacy role 42 = editable text (with the READONLY state bit clear).
        try:
            role = ctrl.GetPropertyValue(_UIA_LEGACY_ROLE)
            if role is not None and int(role) == _MSAA_ROLE_TEXT:
                state = 0
                try:
                    state = int(ctrl.GetPropertyValue(_UIA_LEGACY_STATE) or 0)
                except Exception:
                    pass
                if not (state & _MSAA_STATE_READONLY):
                    return True
        except Exception:
            pass
        # Explicit ARIA textbox role.
        try:
            aria = ctrl.GetPropertyValue(_UIA_ARIA_ROLE)
            if aria and str(aria).strip().lower() in _ARIA_TEXT_ROLES:
                return True
        except Exception:
            pass
    # Probed on this machine: some Electron contenteditables focus as a GroupControl
    # with lrole=20 aria='group' — no textbox marker at all — but it's the only
    # group wrapper that advertises TextPattern AVAILABILITY (a cheap boolean;
    # checking availability is NOT the slow part, reading ranges is). Static text
    # nodes also advertise it, so this is restricted to GroupControl.
    if ctn == "GroupControl":
        try:
            if bool(ctrl.GetPropertyValue(_UIA_HAS_TEXTPATTERN)):
                return True
        except Exception:
            pass
    return False

# Apps with NO accessibility tree (OpenGL-drawn UIs like Blender expose only a bare
# WindowControl), where field detection is impossible. While one of these is the
# foreground app, treat focus as editable so the keyboard auto-shows. Empty by
# default — always-on for a whole app proved more annoying than useful (tried with
# Blender); use Ctrl+Alt+K or the tray to summon the keyboard in such apps.
_ALWAYS_EDITABLE_EXES = set()
_pid_exe_cache = {}

_OpenProcess = ctypes.windll.kernel32.OpenProcess
_OpenProcess.restype  = ctypes.c_void_p
_OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
_QueryFullProcessImageNameW = ctypes.windll.kernel32.QueryFullProcessImageNameW
_QueryFullProcessImageNameW.restype  = ctypes.wintypes.BOOL
_QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD,
                                        ctypes.c_wchar_p, ctypes.POINTER(ctypes.wintypes.DWORD)]

def _fg_exe(fg):
    """Lowercase exe basename of the window's owning process ('' on failure)."""
    try:
        pid = ctypes.wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(fg),
                                                      ctypes.byref(pid))
        pid = pid.value
        if not pid:
            return ""
        exe = _pid_exe_cache.get(pid)
        if exe is not None:
            return exe
        exe = ""
        h = _OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if h:
            buf = ctypes.create_unicode_buffer(260)
            sz = ctypes.wintypes.DWORD(260)
            if _QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                exe = os.path.basename(buf.value).lower()
            ctypes.windll.kernel32.CloseHandle(h)
        if len(_pid_exe_cache) > 256:
            _pid_exe_cache.clear()
        _pid_exe_cache[pid] = exe
        return exe
    except Exception:
        return ""

def _sync_key(fg, ctrl):
    """Stable per-field identity used to decide when to push a fresh SYNC to Gboard.

    Deliberately EXCLUDES geometry: a multiline input box grows as you type, so its
    BoundingRectangle changes on every keystroke. If the SYNC trigger keyed on that,
    every character would look like a 'new field', re-fire SYNC, and setText() would
    wipe the half-typed buffer (the intermittent-loss bug). We key on the control's
    durable identity instead (native handle / UIA RuntimeId / type+name)."""
    if ctrl is None:
        return None
    nwh = 0
    try:
        nwh = ctrl.NativeWindowHandle or 0
    except Exception:
        pass
    rid = None
    try:
        rid = tuple(ctrl.GetRuntimeId())
    except Exception:
        pass
    ct = name = None
    try:
        ct = ctrl.ControlTypeName
    except Exception:
        pass
    try:
        name = ctrl.Name          # accessibility label/placeholder — stable per field
    except Exception:
        pass
    return (fg, ct, nwh, rid, name)

def _focus_sig(fg, ctrl):
    """A stable-per-field, distinct-across-fields signature of the focused control,
    used to suppress re-showing the keyboard on the same field right after the user
    types on the hardware keyboard."""
    if ctrl is None:
        return ("none", fg)
    rect = name = ct = None
    try:
        r = ctrl.BoundingRectangle
        rect = (r.left, r.top, r.right, r.bottom)
    except Exception:
        pass
    try:
        name = ctrl.Name
    except Exception:
        pass
    try:
        ct = ctrl.ControlTypeName
    except Exception:
        pass
    return (fg, ct, name, rect)

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

_FOCUS_IDLE_POLL = 1.0   # seconds between full focus reads while nothing is being touched

def _last_input_tick():
    """Tick count of the last keyboard, mouse, pen or touch input in the session
    (injected input counts too). A change means someone is at the PC."""
    li = _LASTINPUTINFO(ctypes.sizeof(_LASTINPUTINFO), 0)
    if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
        return li.dwTime
    return None

def _focus_watcher():
    """Poll the keyboard-focused UIA element. When an input box gains focus, raise
    the keyboard; when focus leaves to a non-editable element, auto-hide it.
    Skips the emulator's own windows so a Gboard tap never triggers a hide."""
    try:
        import uiautomation as auto
    except Exception as e:
        log(f"[auto] uiautomation unavailable: {e!r}")
        return
    global _last_sync_key, _resync_deadline, _resync_log_count
    auto.SetGlobalSearchTimeout(0.5)
    log("[auto] focus watcher started")
    last_beat     = time.time()
    suppress_sig  = None   # focus signature where physical typing hid the keyboard;
                           # don't re-raise for the SAME field until focus moves away.
    _last_sync_key = None  # stable identity of the last field we sent SYNC for
    last_cursor    = None  # (sel_start, sel_end) of last CURSOR command sent
    noned_start    = None  # when focus most recently became non-editable (re-entry detect)
    idle_state     = None  # (foreground, last input tick, time) of the last full focus read
    while True:
        # The ENTIRE body is guarded: a single uncaught exception here used to kill
        # the thread, silently disabling auto show/hide "after a while". Now it logs
        # and keeps polling no matter what.
        try:
            # Wake immediately on a physical keypress (hook sets the event), else poll.
            typed = _hide_request.wait(0.25)
            if typed:
                _hide_request.clear()
            # Heartbeat every ~60s so the log can prove the watcher is still alive.
            now = time.time()
            if now - last_beat >= 60:
                last_beat = now
                rs = _is_emu_shown(_find_emulator_hwnd())
                log(f"[auto] watcher alive (mode={_auto_mode} shown={rs} auto={_auto_shown})")
            if not _auto_mode:
                # No auto-show to negate a minimize; drop any stale request so it
                # can't suppress a random field after auto mode is re-enabled.
                _suppress_request.clear()
                continue
            # Every UIA call below is answered by the FOCUSED app's own UI thread, so a busy
            # app (a game, Unity, a big Electron window) pays for each one. Focus does not
            # change without input, a new foreground window or a request of ours, so while
            # the PC is untouched the full read is done once a second instead of every tick.
            try:
                fg = ctypes.windll.user32.GetForegroundWindow()
            except Exception:
                fg = 0
            if fg and _is_emulator_window(fg):
                continue                  # focus is on the keyboard itself: nothing to read
            tick = _last_input_tick()
            if (not typed and idle_state is not None and tick is not None
                    and fg == idle_state[0] and tick == idle_state[1]
                    and not _suppress_request.is_set() and not _resync_deadline
                    and time.monotonic() - idle_state[2] < _FOCUS_IDLE_POLL):
                continue
            try:
                ctrl = auto.GetFocusedControl()
            except Exception:
                ctrl = None
            # If focus is on the emulator itself, leave state untouched.
            try:
                fg = ctypes.windll.user32.GetForegroundWindow()
            except Exception:
                fg = 0
            idle_state = (fg, tick, time.monotonic())
            if fg and _is_emulator_window(fg):
                continue
            # The field signature costs three more UIA calls and is only compared or
            # stored while a suppression is involved, so it is read on demand.
            sig_memo = []

            def get_sig():
                if not sig_memo:
                    sig_memo.append(_focus_sig(fg, ctrl))
                return sig_memo[0]

            editable = _is_editable_focus(ctrl)
            # No-accessibility apps (Blender): treat the whole app as editable.
            if not editable and fg and _fg_exe(fg) in _ALWAYS_EDITABLE_EXES:
                editable = True
            # Minimize-button click: suppress auto-show for the field focused right
            # now (it kept focus through the click). Cleared below when focus moves,
            # so the auto show/hide MODE itself is not affected.
            if _suppress_request.is_set():
                _suppress_request.clear()
                suppress_sig = get_sig()
                log("[auto] minimize click -> auto-show suppressed for current field")
            # Trust the REAL window state, not the flag — a manual minimize/close
            # otherwise desyncs the flag and auto-show stops working entirely.
            shown = _is_emu_shown(_find_emulator_hwnd())

            if typed:
                # Physical typing: hide an auto-shown keyboard and remember THIS field
                # so we don't pop right back up while it still has focus.
                if shown and _auto_shown:
                    hide_emulator()
                    suppress_sig = get_sig()
                continue

            # Focus moved off the suppressed field → clear the suppression.
            if suppress_sig is not None and get_sig() != suppress_sig:
                suppress_sig = None

            now2 = time.time()
            since_inject = now2 - _last_inject_time
            # A new message typed since Enter cancels the pending Enter-resync,
            # so it can never clobber text the user is now building.
            if _resync_deadline and _last_inject_time > _resync_base_inject + 0.05:
                _resync_deadline = 0.0
            resync_armed = _resync_deadline and now2 < _resync_deadline

            if editable:
                if not shown and (suppress_sig is None or get_sig() != suppress_sig):
                    show_emulator(manual=False)
                # ── Android buffer sync ─────────────────────────────────────
                skey = _sync_key(fg, ctrl)

                # Re-entry: if focus had genuinely left an editable field (non-editable
                # for >0.6s — long enough to not be a transient UIA/keyboard blip) and
                # has now returned, force a fresh SYNC even if it's the SAME field. This
                # is the "clicked back into the box" case the user wants synced.
                if noned_start is not None and (now2 - noned_start) > 0.6:
                    _last_sync_key = None
                noned_start = None

                if resync_armed and since_inject > 0.4:
                    # Enter-resync: the box has settled (~0.4s past the Enter inject)
                    # and the user hasn't started a new message. Re-read the SAME field
                    # (now usually blank) and SYNC, even though its identity is unchanged.
                    _resync_deadline = 0.0
                    _last_sync_key = skey
                    last_cursor    = None
                    log(f"[resync] FIRED editable since_inject={since_inject:.2f}")
                    threading.Thread(
                        target=_sync_field_to_android_thread, daemon=True).start()
                elif resync_armed:
                    _resync_log_count += 1
                    if _resync_log_count <= 3:
                        log(f"[resync] tick editable={editable} since_inject={since_inject:.2f} skey={'same' if skey == _last_sync_key else 'NEW'}")
                elif skey is not None and skey != _last_sync_key:
                    # Genuinely a DIFFERENT field (or a forced re-entry). Only push a
                    # fresh SYNC once the relay has been quiet for >1s — otherwise a
                    # field switch right after typing (or a stray re-focus mid-glide)
                    # would setText() over the buffer the user is still building.
                    if since_inject > 1.0 and now2 - _last_emu_touch > 1.0:
                        _last_sync_key = skey
                        last_cursor    = None
                        threading.Thread(
                            target=_sync_field_to_android_thread, daemon=True).start()
                # (Click-to-reposition is handled by _click_watch_thread.)
            else:
                # Resync-armed-and-focus-non-editable. Two sub-cases:
                # (a) focused ctrl has an editable descendant (rare; Electron usually
                #     doesn't expose its textarea as Edit/Document) — sync via it.
                # (b) focused ctrl is a wrapper that UIA classifies as TextControl/
                #     GroupControl with TextPattern only (many Electron chat apps).
                #     The wrapper itself yields text="" via the normal sync path, which
                #     is correct for the chat-clear case the user wants. So just FIRE.
                if resync_armed and since_inject > 0.4 and ctrl is not None:
                    inner = _find_editable_descendant(ctrl)
                    _resync_deadline = 0.0
                    if inner is not None:
                        _last_sync_key = _sync_key(fg, inner)
                        log(f"[resync] FIRED via descendant ({inner.ControlTypeName})")
                    else:
                        # Best-effort: chat-clear case. Send CLEAR so Gboard's buffer
                        # blanks even though we can't precisely read the wrapped textarea.
                        send_to_android("CLEAR")
                        log(f"[resync] FIRED via CLEAR fallback (ctrl={ctrl.ControlTypeName})")
                    last_cursor = None
                    if inner is not None:
                        threading.Thread(
                            target=_sync_field_to_android_thread, daemon=True).start()
                # Only auto-hide a keyboard that auto raised — never a manual one.
                if shown and _auto_shown:
                    hide_emulator()
                # Mark when focus left an editable field, so a genuine return (not a
                # sub-0.6s blip) forces a re-sync above.
                if noned_start is None:
                    noned_start = time.time()
                if resync_armed:
                    _resync_log_count += 1
                    if _resync_log_count <= 3:
                        ctn = None
                        try: ctn = ctrl.ControlTypeName if ctrl else None
                        except Exception: pass
                        log(f"[resync] tick NOT editable ctrl={ctn} since_inject={since_inject:.2f}")
                # (Click-to-reposition handled by _click_watch_thread — see above.)
        except Exception as e:
            log(f"[auto] watcher loop error (continuing): {e!r}")
            time.sleep(0.5)

# ── Auto-hide on physical typing (low-level keyboard hook) ────────────────────
LLKHF_INJECTED = 0x10
WH_KEYBOARD_LL = 13
WM_KEYDOWN_   = 0x0100
WM_SYSKEYDOWN_ = 0x0104
_MOD_VKS = {0x10, 0x11, 0x12, 0x14, 0x5B, 0x5C,
            0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}  # shift/ctrl/alt/caps/win (+L/R)

class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", ctypes.wintypes.DWORD),
                ("scanCode", ctypes.wintypes.DWORD),
                ("flags", ctypes.wintypes.DWORD),
                ("time", ctypes.wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

_HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, ctypes.c_int,
                               ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM)
_hook_ref = None   # keep the CFUNCTYPE alive

# 64-bit-safe bindings — without argtypes the function pointer / handle get
# truncated to 32 bits and SetWindowsHookExW fails.
ctypes.windll.user32.SetWindowsHookExW.restype  = ctypes.c_void_p
ctypes.windll.user32.SetWindowsHookExW.argtypes = [
    ctypes.c_int, _HOOKPROC, ctypes.c_void_p, ctypes.wintypes.DWORD]
ctypes.windll.user32.CallNextHookEx.restype  = ctypes.c_longlong
ctypes.windll.user32.CallNextHookEx.argtypes = [
    ctypes.c_void_p, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM]
ctypes.windll.kernel32.GetModuleHandleW.restype  = ctypes.c_void_p
ctypes.windll.kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
_UnhookWindowsHookEx = ctypes.windll.user32.UnhookWindowsHookEx
_UnhookWindowsHookEx.restype  = ctypes.c_bool
_UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
_SetTimer = ctypes.windll.user32.SetTimer
_SetTimer.restype  = ctypes.c_void_p
_SetTimer.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p]

# The hook callback MUST be fast: Windows can drop a low-level hook whose proc is
# slow. So the proc only sets this Event; the focus watcher (which already owns all
# show/hide decisions, single-threaded) performs the actual hide on its next tick.
_hide_request = threading.Event()

def _kbd_hook_thread():
    """Hide an auto-shown keyboard the moment the user types on the PHYSICAL
    keyboard (mirrors how the Windows touch keyboard yields to hardware input).
    Injected keystrokes (our own SendInput) carry LLKHF_INJECTED and are ignored,
    and Ctrl+Alt+K is ignored so the hotkey still works."""
    global _hook_ref

    def _proc(nCode, wParam, lParam):
        try:
            if nCode == 0 and wParam in (WM_KEYDOWN_, WM_SYSKEYDOWN_):
                kb = ctypes.cast(lParam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                injected = bool(kb.flags & LLKHF_INJECTED)
                vk = kb.vkCode
                if (not injected) and vk not in _MOD_VKS:
                    # Ignore while Ctrl+Alt are held (that's the show/hide hotkey chord).
                    ga = ctypes.windll.user32.GetAsyncKeyState
                    ctrl_alt = (ga(0x11) & 0x8000) and (ga(0x12) & 0x8000)
                    if not ctrl_alt and _emulator_visible and _auto_shown:
                        _hide_request.set()   # offload — keep this proc instant
        except Exception:
            pass
        return ctypes.windll.user32.CallNextHookEx(None, nCode, wParam, lParam)

    _hook_ref = _HOOKPROC(_proc)
    hmod = ctypes.windll.kernel32.GetModuleHandleW(None)
    handle = ctypes.windll.user32.SetWindowsHookExW(WH_KEYBOARD_LL, _hook_ref, hmod, 0)
    if not handle:
        log("[auto] failed to install keyboard hook")
        return
    log("[auto] keyboard hook installed")
    # Windows can silently drop a low-level hook (e.g. after a slow proc) and posts
    # NO message when it does, so GetMessage can't detect it. A periodic timer lets
    # us reinstall a fresh hook unconditionally — cheap insurance against it dying.
    WM_TIMER = 0x0113
    _SetTimer(None, 0, 5000, None)
    msg = ctypes.wintypes.MSG()
    while ctypes.windll.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == WM_TIMER:
            _UnhookWindowsHookEx(handle)
            handle = ctypes.windll.user32.SetWindowsHookExW(WH_KEYBOARD_LL, _hook_ref, hmod, 0)
            if not handle:
                log("[auto] hook reinstall failed; retrying next tick")
        ctypes.windll.user32.TranslateMessage(ctypes.byref(msg))
        ctypes.windll.user32.DispatchMessageW(ctypes.byref(msg))

# ── Global hotkey (Ctrl+Alt+K) ───────────────────────────────────────────────
def hotkey_thread():
    ctypes.windll.user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_ALT, VK_K)
    msg = ctypes.wintypes.MSG()
    while ctypes.windll.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == WM_HOTKEY and msg.wParam == 1:
            toggle_emulator()

# ── Start-at-boot (HKCU Run key) ─────────────────────────────────────────────
# A login Run entry that launches the whole stack (emulator + relay + host) by
# running launch.ps1 hidden. Toggled from the tray; "checked" reflects whether the
# value is currently present.
_RUN_KEY  = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_NAME = "GboardIME"

def _autostart_cmd():
    # repo root = parent of this file's windows\ dir; launch.ps1 lives there.
    root   = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    launch = os.path.join(root, "launch.ps1")
    return ('powershell.exe -NoProfile -ExecutionPolicy Bypass '
            f'-WindowStyle Hidden -File "{launch}"')

def _autostart_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as k:
            val, _ = winreg.QueryValueEx(k, _RUN_NAME)
            return bool(val)
    except OSError:
        return False

def _set_autostart(enable):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0,
                        winreg.KEY_SET_VALUE) as k:
        if enable:
            winreg.SetValueEx(k, _RUN_NAME, 0, winreg.REG_SZ, _autostart_cmd())
        else:
            try:
                winreg.DeleteValue(k, _RUN_NAME)
            except FileNotFoundError:
                pass

# Keyboard sizes (height aspect-locked at width x 1.25). The four named anchors plus
# six interpolated steps between them, evenly spaced, for finer control.
_SIZES = [
    ("Small  (300)", 300, 375),
    ("327",          327, 409),
    ("353",          353, 441),
    ("Medium (380)", 380, 475),
    ("407",          407, 509),
    ("433",          433, 541),
    ("Large  (460)", 460, 575),
    ("493",          493, 616),
    ("527",          527, 659),
    ("XLarge (560)", 560, 700),
]

# ── Android screen height (hw.lcd.height) ────────────────────────────────────
# DIFFERENT KNOB FROM "Keyboard size". Keyboard size rescales the whole emulator
# WINDOW, but the emulator aspect-locks to the AVD's virtual screen, so the ratio
# of keyboard to empty relay area never changes. The only way to change that ratio
# - i.e. how tall the Android screen is, and therefore how much room the keyboard
# rows get relative to the text box - is the AVD's hw.lcd.height, and that is only
# read at COLD BOOT. So this writes config.ini and cold-restarts the emulator.
_AVD_NAME   = "GboardIME_Root"
_AVD_CONFIG = os.path.join(os.environ.get("USERPROFILE", ""), ".android", "avd",
                           _AVD_NAME + ".avd", "config.ini")
_EMULATOR_EXE = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk",
                             "emulator", "emulator.exe")
# Label -> hw.lcd.height in px. Width stays 1080; taller = more room above the
# keyboard (and a bigger absolute keyboard), shorter = a tighter keyboard-only strip.
_SCREEN_HEIGHTS = [
    ("Shortest (900)",  900),
    ("Short (1040)",   1040),
    ("Default (1180)", 1180),
    ("Tall (1320)",    1320),
    ("Taller (1460)",  1460),
    ("Tallest (1600)", 1600),
]

def _current_lcd_height():
    try:
        with open(_AVD_CONFIG, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip().startswith("hw.lcd.height="):
                    return int(line.strip().split("=", 1)[1])
    except Exception:
        pass
    return None

def _write_lcd_height(px):
    """Rewrite hw.lcd.height in the AVD config. Returns True on success."""
    try:
        with open(_AVD_CONFIG, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        out, found = [], False
        for line in lines:
            if line.strip().startswith("hw.lcd.height="):
                out.append("hw.lcd.height=" + str(px) + chr(10)); found = True
            else:
                out.append(line)
        if not found:
            out.append("hw.lcd.height=" + str(px) + chr(10))
        with open(_AVD_CONFIG, "w", encoding="utf-8", newline=chr(10)) as f:
            f.writelines(out)
        return True
    except Exception as e:
        log(f"[height] failed to write config.ini: {e}")
        return False

def _restart_emulator_for_height(px):
    """Cold-restart the emulator so the new hw.lcd.height takes effect, then put
    the relay back together (tunnel + app). Runs on a worker thread."""
    try:
        log(f"[height] applying hw.lcd.height={px} (cold restart)")
        # 0. Flush the guest page cache first. Gboard writes its learned-word
        #    dictionary rarely, and killing the VM outright drops anything still
        #    cached in the guest kernel - it never reaches userdata-qemu.img, so
        #    learned words appear to reset. Bounded so a wedged guest cannot hang
        #    the restart.
        try:
            subprocess.run([ADB_PATH, "-s", "emulator-5554", "shell", "sync"],
                           capture_output=True, timeout=8,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            log("[height] guest filesystem synced")
        except Exception as e:
            log(f"[height] sync skipped: {e}")
        # 1. stop the emulator (by process, never 'adb emu kill' - that can hang)
        for name in ("qemu-system-x86_64.exe", "emulator.exe"):
            try:
                subprocess.run(["taskkill", "/F", "/IM", name],
                               capture_output=True, timeout=10,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception as e:
                log(f"[height] taskkill {name}: {e}")
        time.sleep(3)
        # 2. relaunch cold with the SAME flags launch.ps1 uses (-writable-system is
        #    required or the system Gboard overlay reverts; -gpu host because this
        #    emulator has no hardware ANGLE mode, so host GL is what always ran).
        #    qemu.hw.mainkeys=1 suppresses the software nav bar (63px at 420dpi) - lock
        #    task already blocks home/recents so it was pure wasted height.
        args = [_EMULATOR_EXE, "-avd", _AVD_NAME,
                "-no-snapshot-load", "-no-snapshot-save", "-writable-system",
                "-no-boot-anim", "-no-metrics", "-no-audio",
                "-gpu", "host", "-memory", "2048",
                "-prop", "qemu.hw.mainkeys=1"]
        #    QT_QPA_PLATFORM=windows:nowmpointer routes pen/touch through Qt's legacy
        #    WM_MOUSE path. Qt 6.5's WM_POINTER path replays the pen's coalesced history
        #    stamped with the CURRENT time, so strokes arrive as same-instant clumps and
        #    glide typing picks wrong words. Must be set here too, or a height change
        #    would silently relaunch the emulator without the fix.
        _emu_env = dict(os.environ, QT_QPA_PLATFORM="windows:nowmpointer")
        #    CREATE_DEFAULT_ERROR_MODE: the emulator keeps Windows' normal error
        #    handling instead of inheriting the host's quiet mode.
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env=_emu_env,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                         | getattr(subprocess, "CREATE_DEFAULT_ERROR_MODE", 0))
        # 3. wait for boot, then restore the link and the relay app
        for _ in range(120):
            time.sleep(5)
            try:
                r = subprocess.run([ADB_PATH, "-s", "emulator-5554", "shell",
                                    "getprop", "sys.boot_completed"],
                                   capture_output=True, text=True, timeout=10,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if r.stdout.strip() == "1":
                    break
            except Exception:
                pass
        time.sleep(4)
        for _ in range(5):
            if setup_adb_reverse():
                break
            time.sleep(3)
        adb("shell", "am", "start", "-n", "com.gboardrelay/.MainActivity", timeout=15)
        time.sleep(2)
        _dock_emulator_bottom()
        log(f"[height] done - screen is now 1080x{px}")
    except Exception as e:
        log(f"[height] restart failed: {e}")

def _set_screen_height(px):
    if _current_lcd_height() == px:
        log(f"[height] already {px}")
        return
    if _write_lcd_height(px):
        threading.Thread(target=_restart_emulator_for_height, args=(px,),
                         daemon=True).start()

# ── System tray icon ─────────────────────────────────────────────────────────
def _make_icon_image():
    # Prefer the real app icon (assets/icon.png, repo root); fall back to the
    # old drawn "KB" square if the asset is missing.
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        p = os.path.join(root, "assets", "icon.png")
        if os.path.exists(p):
            return Image.open(p).convert("RGBA").resize((64, 64), Image.LANCZOS)
    except Exception:
        pass
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([2, 2, 62, 62], radius=12, fill="#1565C0")
    d.text((10, 18), "KB", fill="white")
    return img

# The tray's Quit and Restart run the same scripts, the same way, as the Start-menu
# shortcuts "Quit GboardIME" and "Start GboardIME": hidden powershell, -File <script>,
# working folder = the folder this host runs from (the git checkout, or
# %LOCALAPPDATA%\Programs\GboardIME for an installed copy).
def _app_root():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def _script_command(name, root=None):
    """(argv, working folder) for one of the root scripts, as the shortcuts run it."""
    root = root or _app_root()
    ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                      "WindowsPowerShell", "v1.0", "powershell.exe")
    return ([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
             "-File", os.path.join(root, name)], root)

def _run_script_detached(name):
    """Start a root script fully detached: no window, own process group, outside our job
    when Windows allows it, so it survives this process being killed (stop.ps1 kills us).
    Returns True once it was started."""
    argv, cwd = _script_command(name)
    if not os.path.isfile(argv[-1]):
        log(f"[tray] {name} not found at {argv[-1]}")
        return False
    base = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_DEFAULT_ERROR_MODE", 0))
    err = None
    for extra in (getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0), 0):
        try:
            subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True, creationflags=base | extra)
            log(f"[tray] started {name}")
            return True
        except OSError as e:
            err = e
    log(f"[tray] could not start {name}: {err}")
    return False

def _leave_via_script(icon, name):
    """Hand over to stop.ps1 or restart.ps1, which kill this process themselves. The
    tray icon is hidden at once so no ghost icon lingers, but the process is NOT ended
    here: stop.ps1 first stands the watchdog down, and a host that exited a second
    earlier would just be restarted by it. If the script could not start, fall back to
    simply exiting (the watchdog then restarts the host)."""
    if not _run_script_detached(name):
        icon.stop(); os._exit(0)
    try:
        icon.visible = False
    except Exception:
        pass
    def _backstop():
        time.sleep(45)
        os._exit(0)                 # the script never got to us; do not linger without an icon
    threading.Thread(target=_backstop, daemon=True).start()

def run_tray():
    # A tray click takes the foreground away from the text box being typed in; give it
    # back so typing (and the caret) carries on there.
    def on_toggle(icon, item):
        toggle_emulator()
        _refocus_target_soon()
    # Docking is also how you UNDO a manual drag: it forgets the remembered position,
    # so the keyboard returns to the corner now and on every future start.
    def on_dock(icon, item):
        _clear_manual_pos(); _dock_emulator_bottom(); _refocus_target_soon()
    def on_look(icon, item):
        if look is not None:
            look.open_window()
    def on_quit(icon, item):
        _gpu_set(False)         # never leave the GPU clock floor locked behind us
        _leave_via_script(icon, "stop.ps1")
    def on_restart(icon, item):
        _gpu_set(False)
        _leave_via_script(icon, "restart.ps1")

    def on_auto(icon, item):
        global _auto_mode
        _auto_mode = not _auto_mode
        print(f"[GboardHost] Auto show/hide = {_auto_mode}")
        _settings_set("auto_mode", _auto_mode)
    def auto_checked(item):     return _auto_mode

    def on_boot(icon, item):
        try:
            _set_autostart(not _autostart_enabled())
        except Exception as e:
            log(f"[tray] start-at-boot toggle failed: {e}")
    def boot_checked(item):     return _autostart_enabled()

    def size_action(w, h):
        return lambda icon, item: _set_size(w, h)
    def size_checked(w, h):
        # Compare on width only: height is aspect-derived, and a restored value
        # could differ by a pixel from the table without meaning a different size.
        return lambda item: _emulator_size[0] == w

    size_menu = pystray.Menu(*[
        pystray.MenuItem(label, size_action(w, h), checked=size_checked(w, h),
                         radio=True)
        for (label, w, h) in _SIZES
    ])

    def height_action(px):
        return lambda icon, item: _set_screen_height(px)
    def height_checked(px):
        return lambda item: _current_lcd_height() == px

    height_menu = pystray.Menu(*[
        pystray.MenuItem(label, height_action(px), checked=height_checked(px),
                         radio=True)
        for (label, px) in _SCREEN_HEIGHTS
    ])

    icon = pystray.Icon(
        "GboardIME",
        _make_icon_image(),
        "GboardIME Host (Ctrl+Alt+K = toggle keyboard)",
        menu=pystray.Menu(
            pystray.MenuItem("Toggle keyboard  [Ctrl+Alt+K]", on_toggle, default=True),
            pystray.MenuItem("Auto show/hide", on_auto, checked=auto_checked),
            pystray.MenuItem("Start at boot",  on_boot, checked=boot_checked),
            pystray.MenuItem("Dock to bottom-right",          on_dock),
            pystray.MenuItem("Keyboard size", size_menu),
            pystray.MenuItem("Extra keys...", lambda icon, item: extras and extras.open_builder(),
                             enabled=lambda item: extras is not None),
            pystray.MenuItem("Window look...", on_look,
                             enabled=lambda item: look is not None),
            pystray.MenuItem("Screen height (restarts emulator)", height_menu),
            *(updater.tray_items(pystray) if updater else ()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Restart GboardIME",              on_restart),
            pystray.MenuItem("Quit",                           on_quit),
        ),
    )
    global _tray_icon
    _tray_icon = icon
    icon.run()

_tray_icon = None

# ── Keyboard window cloaked by Windows ───────────────────────────────────────
# With more than one virtual desktop, the shell can "cloak" the emulator window: it
# stays visible and on top as far as Win32 is concerned, but DWM draws nothing, so
# the keyboard area shows whatever is behind it while the bars and extra keys still
# appear. Seen after a desktop switch; once the window has been restyled as a tool
# window the shell no longer tracks it and never uncloaks it, and another process
# cannot move it back. A restart creates a fresh window, so do that (rarely).
_CLOAK_RESTART_GAP = 15 * 60
_last_cloak_restart = 0.0

def _emu_cloaked(hwnd):
    v = ctypes.c_int(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(ctypes.c_void_p(hwnd), 14,    # DWMWA_CLOAKED
                                                   ctypes.byref(v), ctypes.sizeof(v))
    except Exception:
        return 0
    return v.value

def _cloak_watch_thread():
    global _last_cloak_restart
    strikes = 0
    while True:
        time.sleep(2)
        try:
            hwnd = _find_emulator_hwnd() if _emulator_visible else None
            if not hwnd or not ctypes.windll.user32.IsWindowVisible(hwnd):
                strikes = 0
                continue
            c = _emu_cloaked(hwnd)
            strikes = strikes + 1 if c else 0
            if strikes != 3:
                continue
            log(f"[cloak] keyboard window is cloaked by Windows (flags {c}); it shows nothing")
            if time.time() - _last_cloak_restart < _CLOAK_RESTART_GAP or _tray_icon is None:
                continue
            _last_cloak_restart = time.time()
            try:
                _tray_icon.notify("Windows hid the keyboard window (this can happen after "
                                  "switching virtual desktops). Restarting GboardIME to bring it back.",
                                  "GboardIME")
            except Exception:
                pass
            time.sleep(3)
            _gpu_set(False)
            _leave_via_script(_tray_icon, "restart.ps1")
        except Exception as e:
            log(f"[cloak] watch error: {e}")

_repos_lock = threading.Lock()
_repos_pending = threading.Event()

def _request_reposition():
    """Re-dock soon, at most one at a time, always with the newest config. The extra
    keys editor asks on every live change (dragging the key-size slider fires dozens),
    and overlapping docks could finish out of order."""
    _repos_pending.set()
    if not _repos_lock.acquire(blocking=False):
        return                                   # the running worker will pick it up

    def work():
        try:
            while _repos_pending.is_set():
                _repos_pending.clear()
                try:
                    _position_emulator()
                except Exception as e:
                    log(f"[extras] reposition failed: {e}")
        finally:
            _repos_lock.release()
        if _repos_pending.is_set():              # asked again just as we finished
            _request_reposition()
    threading.Thread(target=work, daemon=True).start()

# ── Entry point ──────────────────────────────────────────────────────────────
if __name__ == "__main__":
    # 0. Single instance. A second host is not merely wasteful: it installs a
    #    SECOND low-level mouse hook, so every pen event would be swallowed and
    #    re-emitted twice. Racing launch.ps1 against the watchdog used to leave
    #    two hosts alive, so this guard is load-bearing, not defensive polish.
    #    Named mutex (never command-line matching, which misidentifies).
    _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Global\\GboardIMEHost")
    if ctypes.windll.kernel32.GetLastError() == 183:   # ERROR_ALREADY_EXISTS
        log("[main] another host is already running - exiting")
        sys.exit(0)

    # Troubleshooting switch: GBOARDIME_OFF=extras,focus,click,touch,gpu,watchdog,local,heal starts
    # the host with those parts left out, to find which one disturbs typing.
    _OFF = {x.strip() for x in os.environ.get("GBOARDIME_OFF", "").split(",") if x.strip()}
    if _OFF:
        log(f"[main] troubleshooting: parts switched off: {sorted(_OFF)}")
    if "extras" in _OFF:
        extras = None

    # 0a. Window look (bars, transparency): settings first, extras reads its alpha.
    if look is not None:
        try:
            look.init({
                "log": log, "settings_load": _settings_load, "settings_set": _settings_set,
                "find_emulator_hwnd": _find_emulator_hwnd, "is_emu_shown": _is_emu_shown,
                "window_scale": _window_scale, "work_area": _work_area,
                "reposition": _request_reposition,
                "minimize": _minimize_from_bar, "set_manual_pos": _set_manual_pos,
                "bottom_rows_px": lambda scale: extras.bottom_offset(scale) if extras else 0,
                "touch_friendly": extras.touch_friendly if extras else None,
                "keyboard_rect": extras.keyboard_rect if extras else (lambda: None),
                "extra_windows": (lambda: list(extras._bar_hwnds)) if extras else (lambda: []),
                "icon_path": extras.ICON_PATH if extras else None,
            })
        except Exception as e:
            log(f"[look] init failed: {e}")
            look = None

    # 0b. Extra key rows: hand over the host helpers before anything starts typing.
    if extras is not None:
        try:
            extras.init({
                "log": log, "settings_load": _settings_load, "settings_set": _settings_set,
                "find_emulator_hwnd": _find_emulator_hwnd, "is_emu_shown": _is_emu_shown,
                "window_scale": _window_scale, "work_area": _work_area,
                "inject_into_target": _inject_into_target, "inject_text": inject_text,
                "make_ki": _make_ki, "send": _send,
                "KEYEVENTF_KEYUP": KEYEVENTF_KEYUP, "KEYEVENTF_EXTENDEDKEY": KEYEVENTF_EXTENDEDKEY,
                "send_to_android": send_to_android, "adb_path": ADB_PATH,
                "run_adb": run_adb,
                "reposition": _request_reposition,
                "alpha": look.alpha if look else (lambda part: 1.0),
                "emu_anchor": look.z_anchor if look else (lambda: None),
                "top_px": look.top_px if look else (lambda scale: max(22, int(round(18 * scale)))),
            })
        except Exception as e:
            log(f"[extras] init failed: {e}")
            extras = None

    # 0c. Update checker (waits a minute before its first look, never blocks the host)
    if updater is not None:
        updater.start({"log": log, "settings_load": _settings_load, "settings_set": _settings_set})

    # 1. Start TCP server
    t_srv = threading.Thread(target=server_thread, daemon=True)
    t_srv.start()
    threading.Thread(target=_keepalive_thread, daemon=True).start()
    if "heal" not in _OFF:
        threading.Thread(target=_spin_watch_thread, daemon=True).start()
    threading.Thread(target=_cloak_watch_thread, daemon=True).start()

    # 2. Set up ADB reverse (retry in background until emulator is ready)
    #    setup_adb_reverse() reports success, so this really retries now (it used to
    #    fire once and return whatever happened). If the watchdog already restored the
    #    mapping, leave it be.
    def adb_retry():
        time.sleep(3)
        try:
            if reverse_present():
                log("[adb] reverse already present")
                return
        except Exception:
            pass
        for delay in (3, 3, 5, 10, 20, 30) + (60,) * 30:
            try:
                if setup_adb_reverse():
                    return
            except Exception as e:
                log(f"[adb] reverse attempt error: {e}")
            time.sleep(delay)
    threading.Thread(target=adb_retry, daemon=True).start()

    # 3. Target window tracker
    threading.Thread(target=_target_tracker, daemon=True).start()

    # 3b. Keep re-stamping the emulator's child render window (Qt recreates it)
    if "watchdog" not in _OFF:
        threading.Thread(target=_keyboard_watchdog, daemon=True).start()

    # 3c. Auto show/hide: UIA focus watcher + physical-typing hook
    if "focus" not in _OFF:
        threading.Thread(target=_focus_watcher, daemon=True).start()
    threading.Thread(target=_kbd_hook_thread, daemon=True).start()
    # 3c-bis. Reset the relay buffer when the user repositions the Windows caret by
    # MOUSE click or a REAL-touchscreen TAP (the spacedesk virtual digitizer is
    # excluded by device name — its coords don't map to the display).
    if "click" not in _OFF:
        threading.Thread(target=_click_watch_thread, daemon=True).start()
    if "touch" not in _OFF:
        threading.Thread(target=_touch_watch_thread, daemon=True).start()

    # 3d. Custom dark-grey title bar overlay (drag + minimize) above the emulator
    threading.Thread(target=_titlebar_thread, daemon=True).start()

    # 3e. Raise the GPU clock floor only while the keyboard is on screen (no-op
    #     unless the optional NVIDIA boost tasks are installed).
    if "gpu" not in _OFF:
        threading.Thread(target=_gpu_boost_thread, daemon=True).start()

    # 3f. Machine-local add-ons: any windows/local_*.py next to this file (git-ignored,
    #     never shipped) is imported and its start(api) called, so one install can add
    #     its own diagnostics without changing the host everyone runs.
    if "local" not in _OFF:
        import glob, importlib
        for _path in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                   "local_*.py"))):
            _name = os.path.splitext(os.path.basename(_path))[0]
            try:
                importlib.import_module(_name).start({
                    "log": log, "run_adb": run_adb, "find_emulator_hwnd": _find_emulator_hwnd,
                    "get_window_pid": _get_window_pid})
                log(f"[main] local add-on started: {_name}")
            except Exception as e:
                log(f"[main] local add-on {_name} failed: {e}")

    # 4. Global hotkey listener
    t_hk = threading.Thread(target=hotkey_thread, daemon=True)
    t_hk.start()

    # 4. Dock emulator after a short delay, then start hidden so the focus watcher
    #    can raise it on demand (mirrors the Windows touch keyboard).
    def deferred_dock():
        global _emulator_visible
        time.sleep(8)
        _dock_emulator_bottom()
        if _auto_mode:
            hwnd = _find_emulator_hwnd()
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, SW_HIDE)
                _emulator_visible = False
    threading.Thread(target=deferred_dock, daemon=True).start()

    print("[GboardHost] Started. Ctrl+Alt+K toggles emulator. Right-click tray to quit.")
    run_tray()
