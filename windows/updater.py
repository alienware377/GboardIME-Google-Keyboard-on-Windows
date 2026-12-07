"""Update checks for GboardIME.

Two halves in one file:

* In the host: start(api) begins a quiet background check (about a minute after start,
  then every 24 hours) and tray_items() gives the two tray entries. A check only reads the
  GitHub releases API. If a newer version is out, the update window is opened.
* The update window (python updater.py --window ...) runs as its own small process, so a
  Tk problem can never take the host down. It shows what is new, downloads Setup.exe,
  unpacks it over the install folder with --extract-only and offers a restart. It never
  takes focus: the host injects typing into whichever window was in front last, so a popup
  that grabbed the foreground would catch the next words.

The version lives in the VERSION file at the repo root (written by the release, shipped in
Setup.exe). A git checkout is never written to.

Test switches (environment): GBOARDIME_TEST_VERSION fakes the installed version,
GBOARDIME_TEST_ROOT points at another install folder, GBOARDIME_TEST_SETTINGS at another
settings file, GBOARDIME_TEST_SLOW slows the download, GBOARDIME_TEST_DUMP makes the window
list its buttons in a file, GBOARDIME_TEST_CMD names a file whose text presses a button.
"""
import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

REPO = "alienware377/GboardIME-Google-Keyboard-on-Windows"
API_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
HERE = os.path.dirname(os.path.abspath(__file__))
CHECK_DELAY = 60                 # first check this long after the host starts
CHECK_EVERY = 24 * 60 * 60

KEY_AUTO = "update_auto_check"
KEY_SKIP = "update_skip_version"

_api = {}
_proc = None                     # the update window, while it is open
_proc_lock = threading.Lock()
_shown = set()                   # versions already offered by the timer in this run


# -- logging and settings ------------------------------------------------------------

def log(msg):
    f = _api.get("log")
    if f:
        try:
            f(f"[update] {msg}")
            return
        except Exception:
            pass
    try:
        with open(os.path.join(HERE, "updater.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def _settings_path():
    p = os.environ.get("GBOARDIME_TEST_SETTINGS")
    if p:
        return p
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "GboardIME", "settings.json")


def _file_load():
    try:
        with open(_settings_path(), "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _file_set(key, value):
    # Same file and the same atomic write as the host's settings helpers, for the window
    # process which has no access to them.
    d = _file_load()
    if d.get(key) == value:
        return
    d[key] = value
    try:
        p = _settings_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".upd.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, p)
    except Exception as e:
        log(f"could not save {key}: {e}")


def get_setting(key, default=None):
    load = _api.get("settings_load")
    try:
        d = load() if load and not os.environ.get("GBOARDIME_TEST_SETTINGS") else _file_load()
    except Exception:
        d = {}
    v = d.get(key, default)
    return default if v is None else v


def set_setting(key, value):
    st = _api.get("settings_set")
    if st and not os.environ.get("GBOARDIME_TEST_SETTINGS"):
        st(key, value)
    else:
        _file_set(key, value)


def auto_enabled():
    return bool(get_setting(KEY_AUTO, True))


# -- version and install folder --------------------------------------------------------

_VER_RE = re.compile(r"^\s*[vV]?(\d+(?:\.\d+)*)(.*)$")


def version_key(text):
    """Sortable key for a version string, or None if it is not one. A leading v is
    ignored, 3.0 equals 3.0.0, and 3.1.0-beta sorts below 3.1.0."""
    m = _VER_RE.match(str(text or ""))
    if not m:
        return None
    nums = [int(x) for x in m.group(1).split(".")]
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return (tuple(nums), 0 if m.group(2).strip() else 1)


def is_newer(remote, local):
    a, b = version_key(remote), version_key(local)
    return a is not None and b is not None and a > b


def install_root():
    return os.environ.get("GBOARDIME_TEST_ROOT") or os.path.dirname(HERE)


def local_version():
    fake = os.environ.get("GBOARDIME_TEST_VERSION")
    if fake:
        return fake.strip()
    try:
        with open(os.path.join(install_root(), "VERSION"), "r", encoding="utf-8-sig") as f:
            v = f.read().strip()
        return v if version_key(v) else None
    except Exception:
        return None


def is_git_checkout(root=None):
    # A .git folder, or a .git file in a worktree.
    return os.path.exists(os.path.join(root or install_root(), ".git"))


# -- the release feed --------------------------------------------------------------------

def _request(url):
    return urllib.request.Request(url, headers={
        "User-Agent": "GboardIME-updater/" + (local_version() or "unknown"),
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    })


def release_info(data):
    """The few fields of a GitHub release the updater needs."""
    tag = str(data.get("tag_name") or "")
    asset = None
    for a in data.get("assets") or []:
        if str(a.get("name", "")).lower() == "setup.exe":
            digest = str(a.get("digest") or "")
            asset = {"name": a["name"], "size": int(a.get("size") or 0),
                     "url": a.get("browser_download_url"),
                     "sha256": digest[7:].lower() if digest.startswith("sha256:") else ""}
            break
    return {"tag": tag, "version": tag.lstrip("vV"), "name": data.get("name") or tag,
            "body": data.get("body") or "", "page": data.get("html_url") or "",
            "asset": asset}


def fetch_latest(timeout=15):
    with urllib.request.urlopen(_request(API_URL), timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    return release_info(data)


def _plain(s):
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)          # [text](url) -> text
    s = re.sub(r"[*_`]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def changelog_points(body, limit=6):
    """Short list of reasons to update from a release body: the bold lead-in of each
    bullet, one per line. Falls back to the first plain lines when there are none. The
    trailing install instructions section is never included."""
    lines = []
    for ln in str(body or "").replace("\r", "").split("\n"):
        if re.match(r"^\s*#+\s*(install|update|download)", ln, re.I):
            break
        lines.append(ln)
    points = []
    for ln in lines:
        m = re.match(r"^\s*(?:[-*+]|\d+[.)])\s+\*\*(.+?)\*\*", ln)
        if m:
            t = _plain(m.group(1)).rstrip(".:")
            if t:
                points.append(t)
    if not points:
        for ln in lines:
            if not ln.strip() or re.match(r"^\s*(#|---|===|```|\|)", ln):
                continue
            t = _plain(re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", ln))
            if not t:
                continue
            if len(t) > 110:
                t = t[:110].rsplit(" ", 1)[0].rstrip(",;:") + "..."
            points.append(t.rstrip(".") if len(t) < 100 else t)
    return points[:limit]


# -- download and install ----------------------------------------------------------------

class Cancelled(Exception):
    pass


def download_setup(info, dest_dir, progress, cancel):
    """Download the Setup.exe asset into dest_dir. progress(done, total) is called as it
    goes; cancel() returning True stops it. Checks the size, and the sha256 if GitHub
    gives one."""
    a = info["asset"]
    if not a or not a.get("url") or not a.get("size"):
        raise RuntimeError("this release has no installer attached")
    if not a["url"].lower().startswith("https://"):
        raise RuntimeError("the installer link is not https")
    os.makedirs(dest_dir, exist_ok=True)
    part = os.path.join(dest_dir, "Setup.exe.part")
    final = os.path.join(dest_dir, "Setup.exe")
    slow = float(os.environ.get("GBOARDIME_TEST_SLOW") or 0)
    sha = hashlib.sha256()
    done = 0
    with urllib.request.urlopen(_request(a["url"]), timeout=30) as r, open(part, "wb") as f:
        total = int(r.headers.get("Content-Length") or a["size"])
        while True:
            if cancel():
                raise Cancelled()
            chunk = r.read(16384 if slow else 65536)
            if not chunk:
                break
            f.write(chunk)
            sha.update(chunk)
            done += len(chunk)
            progress(done, total)
            if slow:
                time.sleep(slow)
    if done != a["size"]:
        raise RuntimeError(f"download is {done} bytes, expected {a['size']}")
    if a.get("sha256") and sha.hexdigest() != a["sha256"]:
        raise RuntimeError("download does not match the published checksum")
    os.replace(part, final)
    return final


def install_argv(setup_exe, root):
    return [setup_exe, "--extract-only", "--dir", root]


def run_install(setup_exe, root):
    """Unpack the installer over the install folder. Files in the payload are replaced;
    nothing else in the folder is removed. Settings, the emulator and its data live in
    %LOCALAPPDATA%, outside this folder."""
    flags = 0x08000000 if os.name == "nt" else 0          # CREATE_NO_WINDOW
    r = subprocess.run(install_argv(setup_exe, root), stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       creationflags=flags, timeout=300)
    out = r.stdout.decode("utf-8", "replace").strip()
    log(f"Setup.exe --extract-only exit {r.returncode}: {out[-300:]}")
    if r.returncode != 0:
        raise RuntimeError(f"the installer stopped with code {r.returncode}")


def restart_argv(root):
    """The command that restarts GboardIME the way the Start-menu shortcuts run their
    scripts: restart.ps1 if there is one, otherwise stop.ps1 then launch.ps1."""
    ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                      "WindowsPowerShell", "v1.0", "powershell.exe")
    base = [ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden"]
    restart = os.path.join(root, "restart.ps1")
    if os.path.exists(restart):
        return base + ["-File", restart]
    q = lambda p: "'" + p.replace("'", "''") + "'"
    return base + ["-Command", f"& {q(os.path.join(root, 'stop.ps1'))}; "
                               f"& {q(os.path.join(root, 'launch.ps1'))}"]


def restart_host(root):
    """Start the restart fully detached: stop.ps1 kills the host, and this process with
    it if it were a child of the same job."""
    argv = restart_argv(root)
    log("restart: " + subprocess.list2cmdline(argv))
    base = 0x08000000 | 0x00000200                       # CREATE_NO_WINDOW | NEW_PROCESS_GROUP
    for flags in (base | 0x01000000, base):              # try breaking away from any job
        try:
            subprocess.Popen(argv, creationflags=flags, cwd=root, close_fds=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
            return True
        except OSError as e:
            log(f"restart start failed ({flags:#x}): {e}")
    return False


# -- host side: timer, tray, opening the window ----------------------------------------------

def _spawn_window(info=None):
    """Open the update window unless one is already open."""
    global _proc
    with _proc_lock:
        if _proc is not None and _proc.poll() is None:
            return False
        argv = [sys.executable, "-I", os.path.join(HERE, "updater.py"), "--window"]
        if info is not None:
            fd, path = tempfile.mkstemp(prefix="gboardime-update-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(info, f)
            argv += ["--info", path]
        else:
            argv += ["--check"]
        _proc = subprocess.Popen(argv, creationflags=0x08000000, close_fds=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        return True


def check_now():
    """Tray: open the window, which does its own check and says the result either way."""
    def work():
        try:
            _spawn_window()
        except Exception as e:
            log(f"could not open the update window: {e}")
    threading.Thread(target=work, daemon=True).start()


def _auto_check():
    lv = local_version()
    if not lv:
        log("no VERSION file, not checking")
        return
    info = fetch_latest()
    if not is_newer(info["version"], lv):
        log(f"up to date ({lv}, latest {info['version']})")
        return
    if get_setting(KEY_SKIP) == info["version"]:
        log(f"{info['version']} was skipped")
        return
    if info["version"] in _shown:
        return
    _shown.add(info["version"])
    log(f"{info['version']} is out (running {lv})")
    _spawn_window(info)


def _loop():
    time.sleep(CHECK_DELAY)
    while True:
        try:
            if auto_enabled():
                _auto_check()
        except Exception as e:
            log(f"check failed: {e}")      # offline, rate limited, bad answer: just log
        time.sleep(CHECK_EVERY)


def start(api):
    """Called once by the host with its log and settings helpers."""
    try:
        _api.update(api or {})
        threading.Thread(target=_loop, daemon=True, name="updater").start()
    except Exception as e:
        log(f"not started: {e}")


def tray_items(pystray):
    def on_auto(icon, item):
        set_setting(KEY_AUTO, not auto_enabled())
    return (pystray.Menu.SEPARATOR,
            pystray.MenuItem("Check for updates", lambda icon, item: check_now()),
            pystray.MenuItem("Check for updates automatically", on_auto,
                             checked=lambda item: auto_enabled()))


# =========================================================================================
# The update window (own process)
# =========================================================================================

BG, PANEL, FG, MUTED = "#202124", "#2d2e31", "#e8eaed", "#9aa0a6"
BLUE, BTN, GREEN, RED = "#8ab4f8", "#3c4043", "#81c995", "#f28b82"


def _dpi_setup():
    """Per-monitor DPI awareness before Tk exists; returns nothing, errors ignored."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _work_area_and_scale():
    """Work area (l, t, r, b) and scale of the monitor with the foreground window."""
    import ctypes.wintypes as wt
    u = ctypes.windll.user32
    try:
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.MonitorFromWindow.restype = ctypes.c_void_p
        u.MonitorFromWindow.argtypes = [ctypes.c_void_p, wt.DWORD]
        hm = u.MonitorFromWindow(u.GetForegroundWindow(), 2)

        class MI(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT),
                        ("dwFlags", wt.DWORD)]
        mi = MI()
        mi.cbSize = ctypes.sizeof(MI)
        u.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MI)]
        u.GetMonitorInfoW(hm, ctypes.byref(mi))
        dx, dy = wt.UINT(), wt.UINT()
        ctypes.windll.shcore.GetDpiForMonitor.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                          ctypes.POINTER(wt.UINT),
                                                          ctypes.POINTER(wt.UINT)]
        ctypes.windll.shcore.GetDpiForMonitor(hm, 0, ctypes.byref(dx), ctypes.byref(dy))
        w = mi.rcWork
        return (w.left, w.top, w.right, w.bottom), max(1.0, dx.value / 96.0)
    except Exception:
        return (0, 0, 1920, 1040), 1.0


def _keyboard_rects(margin):
    """Rectangles of the visible emulator window(s), grown by margin to cover the extra
    key rows and columns that hug the keyboard."""
    import ctypes.wintypes as wt
    out = []
    try:
        u = ctypes.windll.user32
        proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def each(hwnd, _):
            if u.IsWindowVisible(hwnd):
                buf = ctypes.create_unicode_buffer(256)
                u.GetWindowTextW(hwnd, buf, 256)
                if "android emulator" in buf.value.lower():
                    r = wt.RECT()
                    u.GetWindowRect(hwnd, ctypes.byref(r))
                    out.append((r.left - margin, r.top - margin, r.right + margin,
                                r.bottom + margin))
            return True
        u.EnumWindows(proto(each), 0)
    except Exception:
        pass
    return out


def _overlap(a, b):
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def _foreground():
    try:
        u = ctypes.windll.user32
        u.GetForegroundWindow.restype = ctypes.c_void_p
        return u.GetForegroundWindow() or 0
    except Exception:
        return 0


def _hand_back(prev, mine):
    """Tk activates a window the first time it is shown, whatever its style says. If that
    happened, give the foreground straight back to the window that was being typed in."""
    try:
        u = ctypes.windll.user32
        if prev and prev != mine and _foreground() == mine:
            u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            u.SetForegroundWindow(prev)
    except Exception:
        pass


def _dark_title_bar(hwnd):
    """Dark caption to match the window (Windows 10 20H1 and later; Windows 11 colour)."""
    try:
        dwm = ctypes.windll.dwmapi
        one = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 20, ctypes.byref(one), 4)
        col = ctypes.c_int(0x00242120)                          # #202124 as BGR
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 35, ctypes.byref(col), 4)
        txt = ctypes.c_int(0x00EDEAE8)
        dwm.DwmSetWindowAttribute(ctypes.c_void_p(hwnd), 36, ctypes.byref(txt), 4)
    except Exception:
        pass


def _no_activate(win):
    """Make the window take no focus when clicked (the host types into whichever window
    was in front last, so the popup must never become that window)."""
    try:
        u = ctypes.windll.user32
        u.GetParent.restype = ctypes.c_void_p
        u.GetParent.argtypes = [ctypes.c_void_p]
        u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
        hwnd = u.GetParent(win.winfo_id()) or win.winfo_id()
        ex = u.GetWindowLongPtrW(hwnd, -20)
        u.SetWindowLongPtrW(hwnd, -20, ex | 0x08000000)          # WS_EX_NOACTIVATE
        _dark_title_bar(hwnd)
        return hwnd
    except Exception:
        return None


class Window:
    WIDTH = 470

    def __init__(self, info, check):
        import tkinter as tk
        self.prev_fg = _foreground()
        self.tk = tk
        area, self.s = _work_area_and_scale()
        self.area = area
        s = self.s
        self.info = info
        self.local = local_version()
        self.root_dir = install_root()
        self.git = is_git_checkout(self.root_dir)
        self.q = queue.Queue()
        self.cancel = False
        self.pos = None
        self.busy = False            # install running: ignore close
        self.tmp = None
        self.f_title = ("Segoe UI Semibold", -int(18 * s))
        self.f_body = ("Segoe UI", -int(13 * s))
        self.f_small = ("Segoe UI", -int(12 * s))
        self.f_btn = ("Segoe UI Semibold", -int(13 * s))

        w = self.win = tk.Tk()
        w.report_callback_exception = self.report_error
        w.withdraw()
        w.title("GboardIME update")
        w.configure(bg=BG)
        w.attributes("-topmost", True)
        ico = os.path.join(os.path.dirname(HERE), "assets", "GboardIME.ico")
        if os.path.exists(ico):
            try:
                w.iconbitmap(ico)
            except Exception:
                pass
        w.protocol("WM_DELETE_WINDOW", self.close)
        self.body = tk.Frame(w, bg=BG)
        self.body.pack(fill="both", expand=True, padx=int(22 * s), pady=int(18 * s))
        self.W = int(self.WIDTH * s)
        self.wrap = self.W - int(44 * s)
        self.auto_var = tk.BooleanVar(value=auto_enabled())

        if info is not None:
            self.show_offer()
        else:
            self.show_checking()
            threading.Thread(target=self._check_worker, daemon=True).start()
        w.update_idletasks()
        self.hwnd = _no_activate(w)
        self.place()
        w.deiconify()
        self.give_back(0)
        w.after(100, self.pump)

    # -- plumbing -------------------------------------------------------------------
    def place(self):
        self.win.update_idletasks()
        H = self.win.winfo_reqheight()
        if self.pos is None:
            l, t, r, b = self.area
            y = t + max(int((b - t) * 0.08), 0)
            m = int(24 * self.s)
            # Top centre, left or right, whichever the keyboard covers least. The keyboard
            # stays on top of everything, so a window under it would lose its buttons.
            spots = [(l + (r - l - self.W) // 2, y), (l + m, y), (r - self.W - m, y)]
            busy = _keyboard_rects(int(120 * self.s))
            self.pos = min(spots, key=lambda p: sum(
                _overlap((p[0], p[1], p[0] + self.W, p[1] + H), k) for k in busy))
        x, y = self.pos
        self.win.geometry(f"{self.W}x{H}+{x}+{y}")
        if os.environ.get("GBOARDIME_TEST_DUMP"):
            self.win.after(300, self.dump)

    def report_error(self, exc, val, tb):
        import traceback
        log("window error: " + "".join(traceback.format_exception(exc, val, tb)))

    def give_back(self, n):
        _hand_back(self.prev_fg, self.hwnd)
        if n < 30:
            self.win.after(20, lambda: self.give_back(n + 1))

    def clear(self):
        for c in self.body.winfo_children():
            c.destroy()
        self.buttons = []

    def label(self, text, font=None, fg=FG, pady=(0, 0), **kw):
        lb = self.tk.Label(self.body, text=text, font=font or self.f_body, fg=fg, bg=BG,
                           anchor="w", justify="left", wraplength=self.wrap, **kw)
        lb.pack(fill="x", pady=pady)
        return lb

    def button(self, parent, text, cmd, primary=False, disabled=False):
        s = self.s
        b = self.tk.Button(parent, text=text, command=cmd, font=self.f_btn, relief="flat",
                           bg=BLUE if primary else BTN, fg="#202124" if primary else FG,
                           activebackground="#aecbfa" if primary else "#5f6368",
                           activeforeground="#202124" if primary else "#ffffff",
                           disabledforeground="#80868b", bd=0, cursor="hand2",
                           padx=int(14 * s), pady=int(8 * s))
        if disabled:
            b.configure(state="disabled")
        self.buttons.append((text, b))
        return b

    def button_row(self, specs, pady=(16, 0)):
        row = self.tk.Frame(self.body, bg=BG)
        row.pack(fill="x", pady=(int(pady[0] * self.s), int(pady[1] * self.s)))
        for i, (text, cmd, primary) in enumerate(specs):
            self.button(row, text, cmd, primary).pack(
                side="left", padx=(0 if i == 0 else int(8 * self.s), 0))
        return row

    def auto_box(self):
        # Own check box: the native one stays tiny at 200% scaling and is hard to hit.
        s = self.s
        row = self.tk.Frame(self.body, bg=BG, cursor="hand2")
        row.pack(fill="x", pady=(int(14 * s), 0))
        mark = self.tk.Label(row, font=("Segoe UI Symbol", -int(20 * s)), bg=BG, fg=BLUE)
        mark.pack(side="left", padx=(0, int(8 * s)))
        text = self.tk.Label(row, text="Check for updates automatically", font=self.f_small,
                             bg=BG, fg=MUTED, anchor="w")
        text.pack(side="left")

        def paint():
            on = bool(self.auto_var.get())
            mark.configure(text="☑" if on else "☐", fg=BLUE if on else MUTED)

        def toggle(_e=None):
            self.auto_var.set(not self.auto_var.get())
            set_setting(KEY_AUTO, bool(self.auto_var.get()))
            paint()
        for w in (row, mark, text):
            w.bind("<Button-1>", toggle)
        paint()
        self.buttons.append(("[automatic check box]", row))

    def dump(self):
        path = os.environ.get("GBOARDIME_TEST_DUMP")
        if not path:
            return
        try:
            self.win.update_idletasks()
            out = {"hwnd": int(self.hwnd or 0), "title": self.win.title(), "buttons": []}
            for text, b in getattr(self, "buttons", []):
                try:
                    st = str(b.cget("state")) if isinstance(b, self.tk.Button) else ""
                    out["buttons"].append({"text": text, "hwnd": b.winfo_id(),
                                           "x": b.winfo_rootx(), "y": b.winfo_rooty(),
                                           "w": b.winfo_width(), "h": b.winfo_height(),
                                           "state": st, "auto": self.auto_var.get()})
                except Exception:
                    pass
            with open(path, "w", encoding="utf-8") as f:
                json.dump(out, f)
        except Exception:
            pass

    def test_command(self):
        # Test hook: a file holding a button label presses that button.
        path = os.environ.get("GBOARDIME_TEST_CMD")
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8") as f:
                want = f.read().strip()
            os.remove(path)
            for text, b in self.buttons:
                if want and want in text:
                    if isinstance(b, self.tk.Button):
                        b.invoke()
                    else:
                        b.event_generate("<Button-1>")
                    break
        except Exception as e:
            log(f"test command failed: {e}")

    def pump(self):
        self.test_command()
        try:
            while True:
                fn = self.q.get_nowait()
                fn()
        except queue.Empty:
            pass
        try:
            self.win.after(100, self.pump)
        except Exception:
            pass

    def post(self, fn):
        self.q.put(fn)

    def close(self):
        if self.busy:
            return
        self.cancel = True
        self.cleanup()
        self.win.destroy()

    def cleanup(self):
        if self.tmp:
            shutil.rmtree(self.tmp, ignore_errors=True)
            self.tmp = None

    # -- states ---------------------------------------------------------------------
    def show_checking(self):
        self.clear()
        self.label("Checking for updates...", self.f_title)
        self.label("Asking GitHub for the newest version.", self.f_small, MUTED, (6, 0))
        self.place()

    def _check_worker(self):
        try:
            info = fetch_latest()
        except Exception as e:
            log(f"manual check failed: {e}")
            self.post(lambda: self.show_message(
                "Could not check", "GboardIME could not reach GitHub. Check your internet "
                "connection and try again.", RED))
            return
        lv = self.local
        if not lv:
            self.post(lambda: self.show_message(
                "Could not check", "This copy has no version file, so it cannot tell if a "
                "newer one is out.", RED))
        elif is_newer(info["version"], lv):
            def go():
                self.info = info
                self.show_offer()
                self.place()
            self.post(go)
        else:
            self.post(lambda: self.show_message(
                "You are up to date", f"GboardIME {lv} is the newest version.", GREEN))

    def show_message(self, title, text, color=FG):
        self.clear()
        self.label(title, self.f_title, color)
        self.label(text, self.f_body, FG, (8, 0))
        self.button_row([("Close", self.close, True)])
        self.auto_box()
        self.place()

    def show_offer(self):
        info = self.info
        self.clear()
        ver = info["version"]
        self.label(f"GboardIME {ver} is ready", self.f_title)
        if self.local:
            self.label(f"You are on {self.local}. Here is what is better:", self.f_small, MUTED,
                       (int(4 * self.s), int(10 * self.s)))
        points = changelog_points(info.get("body")) or ["Fixes and improvements."]
        for p in points:
            row = self.tk.Frame(self.body, bg=BG)
            row.pack(fill="x", pady=(0, int(5 * self.s)))
            self.tk.Label(row, text="\u2022", font=self.f_body, fg=BLUE, bg=BG,
                          anchor="n").pack(side="left", padx=(int(2 * self.s), int(8 * self.s)))
            self.tk.Label(row, text=p, font=self.f_body, fg=FG, bg=BG, anchor="w",
                          justify="left", wraplength=self.wrap - int(30 * self.s)).pack(
                              side="left", fill="x", expand=True)
        later = ("Later", self.close, False)
        skip = ("Skip this version", self.skip, False)
        if self.git:
            self.label(f"This copy runs from a git checkout, so it is not updated here. "
                       f"Pull the new code in {self.root_dir} to get {ver}.", self.f_small,
                       "#fdd663", (int(10 * self.s), 0))
            self.button_row([later, skip])
        elif not info.get("asset"):
            self.label("This release has no installer attached yet. Try again later.",
                       self.f_small, "#fdd663", (int(10 * self.s), 0))
            self.button_row([later, skip])
        else:
            self.button_row([("Download and install", self.start_download, True), later, skip])
        self.auto_box()
        self.place()

    def skip(self):
        set_setting(KEY_SKIP, self.info["version"])
        log(f"skipping {self.info['version']}")
        self.close()

    def start_download(self):
        self.cancel = False
        self.clear()
        self.label(f"Downloading GboardIME {self.info['version']}", self.f_title)
        self.status = self.label("Starting...", self.f_small, MUTED, (6, 0))
        s = self.s
        self.bar = self.tk.Canvas(self.body, height=int(8 * s), bg=BTN, highlightthickness=0)
        self.bar.pack(fill="x", pady=(int(14 * s), 0))
        self.bar_fill = self.bar.create_rectangle(0, 0, 0, int(8 * s), fill=BLUE, width=0)
        self.bar_w = 1
        self.bar.bind("<Configure>", lambda e: setattr(self, "bar_w", max(1, e.width)))
        self.button_row([("Cancel", self.cancel_download, False)])
        self.place()
        self.tmp = tempfile.mkdtemp(prefix="GboardIME-update-")
        threading.Thread(target=self._download_worker, daemon=True).start()

    def cancel_download(self):
        self.cancel = True

    def set_progress(self, done, total):
        def go():
            frac = min(1.0, done / total) if total else 0
            try:
                self.bar.coords(self.bar_fill, 0, 0, int(self.bar_w * frac), int(8 * self.s))
                if total < 2 * 1048576:
                    self.status.configure(text=f"{done // 1024} of {total // 1024} KB")
                else:
                    self.status.configure(
                        text=f"{done / 1048576:.1f} of {total / 1048576:.1f} MB")
            except Exception:
                pass
        self.post(go)

    def _download_worker(self):
        try:
            exe = download_setup(self.info, self.tmp, self.set_progress, lambda: self.cancel)
        except Cancelled:
            self.post(lambda: (self.cleanup(), self.show_offer()))
            return
        except Exception as e:
            log(f"download failed: {e}")
            msg = str(e)
            self.post(lambda: self.show_error(f"The download did not work: {msg}"))
            return
        self.post(lambda: self.start_install(exe))

    def start_install(self, exe):
        self.clear()
        self.busy = True
        self.label(f"Installing GboardIME {self.info['version']}", self.f_title)
        self.label("Replacing the program files. Your settings and the keyboard emulator "
                   "stay as they are.", self.f_small, MUTED, (6, 0))
        self.place()
        threading.Thread(target=self._install_worker, args=(exe,), daemon=True).start()

    def _install_worker(self, exe):
        try:
            run_install(exe, self.root_dir)
        except Exception as e:
            log(f"install failed: {e}")
            msg = str(e)

            def fail():
                self.busy = False
                self.show_error(f"The install did not finish: {msg}")
            self.post(fail)
            return

        def ok():
            self.busy = False
            self.show_done()
        self.post(ok)

    def show_done(self):
        self.cleanup()
        installed = ""
        try:
            with open(os.path.join(self.root_dir, "VERSION"), encoding="utf-8-sig") as f:
                installed = f.read().strip()
        except Exception:
            pass
        log(f"installed {self.info['version']} (VERSION file now says {installed or 'nothing'})")
        self.clear()
        self.label(f"GboardIME {self.info['version']} is installed", self.f_title, GREEN)
        self.label("Restart GboardIME to start using it. Typing pauses for a few seconds "
                   "while it restarts.", self.f_body, FG, (8, 0))
        self.button_row([("Restart GboardIME now", self.do_restart, True),
                         ("Later", self.close, False)])
        self.place()

    def do_restart(self):
        ok = restart_host(self.root_dir)
        self.clear()
        if ok:
            self.label("Restarting GboardIME...", self.f_title)
            self.label("This window closes by itself.", self.f_small, MUTED, (6, 0))
            self.place()
            self.win.after(1500, self.win.destroy)
        else:
            self.label("Could not restart", self.f_title, RED)
            self.label("Use Quit GboardIME and then Start GboardIME from the Start menu.",
                       self.f_body, FG, (8, 0))
            self.button_row([("Close", self.close, True)])
            self.place()

    def show_error(self, text):
        self.cleanup()
        self.clear()
        self.label("Something went wrong", self.f_title, RED)
        self.label(text, self.f_body, FG, (8, 0))
        self.button_row([("Try again", self.start_download, True), ("Close", self.close, False)])
        self.place()

    def run(self):
        self.win.mainloop()


def _window_main(argv):
    mutex = None
    try:
        k = ctypes.windll.kernel32
        k.CreateMutexW.restype = ctypes.c_void_p
        mutex = k.CreateMutexW(None, False, "Local\\GboardIMEUpdateWindow")
        if k.GetLastError() == 183:                 # a window is already open
            return 0
    except Exception:
        pass
    info = None
    if "--info" in argv:
        path = argv[argv.index("--info") + 1]
        try:
            with open(path, "r", encoding="utf-8") as f:
                info = json.load(f)
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    _dpi_setup()
    try:
        Window(info, check=info is None).run()
    except Exception:
        import traceback
        log("window crashed: " + traceback.format_exc())
        return 1
    return 0


if __name__ == "__main__":
    if "--window" in sys.argv:
        sys.exit(_window_main(sys.argv))
    print("updater.py is part of GboardIME. It is started by the host.")
