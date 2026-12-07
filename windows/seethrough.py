"""See-through keyboard.

The emulator window cannot really be made transparent: Windows accepts a layered alpha
for it but the picture does not change, and its render surface (a child window) refuses
the layered style outright. So the look is faked: a click-through overlay lies exactly over
the emulator and shows a live copy of whatever is BENEATH the keyboard, blended with alpha.
With the overlay at 40% the keys show through at 60%.

The copy comes from the Magnification API: a "Magnifier" child window of a layered host
window, pointed at the emulator's screen rectangle at 1x, with a filter list that leaves
the emulator, this overlay and our own bars and key windows out of what it renders. If the
exclude list did not work the overlay would copy the keyboard itself, so nothing is shown
unless MagSetWindowFilterList accepts the list.

Everything here runs in the host's Tk thread (the magnifier child needs a message loop,
which Tk's mainloop provides). The overlay never takes focus and passes every click and
touch through to the emulator below.
"""
import ctypes
import ctypes.wintypes as wt
import time

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)

u32 = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    mag = ctypes.WinDLL("magnification", use_last_error=True)
except OSError:
    mag = None

CLASS_NAME = "TkGboardSeeThrough"       # the host treats Tk* windows as its own (click watcher)
WS_POPUP, WS_CHILD, WS_VISIBLE, WS_CLIPCHILDREN = 0x80000000, 0x40000000, 0x10000000, 0x02000000
WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW = 0x8, 0x20, 0x80
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x80000, 0x08000000
LWA_ALPHA = 0x2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x10, 0x40
SWP_HIDEWINDOW, SWP_NOZORDER = 0x80, 0x4
HWND_TOP = ctypes.c_void_p(0)
GW_HWNDPREV = 3
MW_FILTERMODE_EXCLUDE = 0
WM_NCHITTEST, WM_MOUSEACTIVATE, WM_ERASEBKGND = 0x84, 0x21, 0x14
HTTRANSPARENT, MA_NOACTIVATE = -1, 3

u32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
u32.DefWindowProcW.restype = LRESULT
u32.CreateWindowExW.restype = ctypes.c_void_p
u32.CreateWindowExW.argtypes = [wt.DWORD, ctypes.c_wchar_p, ctypes.c_wchar_p, wt.DWORD] + [ctypes.c_int] * 4 + \
                               [ctypes.c_void_p] * 4
u32.DestroyWindow.argtypes = [ctypes.c_void_p]
u32.SetLayeredWindowAttributes.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_ubyte, wt.DWORD]
u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + [ctypes.c_int] * 4 + [ctypes.c_uint]
u32.GetWindow.restype = ctypes.c_void_p
u32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
u32.IsWindow.argtypes = [ctypes.c_void_p]
u32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
u32.InvalidateRect.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
u32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.RECT)]
k32.GetModuleHandleW.restype = ctypes.c_void_p
if mag is not None:
    mag.MagInitialize.restype = wt.BOOL
    mag.MagUninitialize.restype = wt.BOOL
    mag.MagSetWindowSource.argtypes = [ctypes.c_void_p, wt.RECT]
    mag.MagSetWindowSource.restype = wt.BOOL
    mag.MagSetWindowFilterList.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    mag.MagSetWindowFilterList.restype = wt.BOOL

API = {"log": lambda msg: None}


def log(msg):
    try:
        API["log"](f"[seethrough] {msg}")
    except Exception:
        pass


class _WNDCLASS(ctypes.Structure):
    _fields_ = [("style", ctypes.c_uint), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p),
                ("hCursor", ctypes.c_void_p), ("hbrBackground", ctypes.c_void_p),
                ("lpszMenuName", ctypes.c_wchar_p), ("lpszClassName", ctypes.c_wchar_p)]


def _host_proc(h, msg, wp, lp):
    if msg == WM_NCHITTEST:
        return HTTRANSPARENT           # clicks and touches fall through to the emulator
    if msg == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    if msg == WM_ERASEBKGND:
        return 1
    return u32.DefWindowProcW(h, msg, wp, lp)


_proc = WNDPROC(_host_proc)            # kept alive for the life of the module
_state = {"class": False, "mag_ok": None}


def available():
    """True once the Magnification API has initialised. Cached."""
    if _state["mag_ok"] is None:
        ok = False
        if mag is not None:
            try:
                ok = bool(mag.MagInitialize())
            except Exception as e:
                log(f"MagInitialize: {e}")
        _state["mag_ok"] = ok
        log("magnification API " + ("ready" if ok else "not available"))
    return _state["mag_ok"]


def _register():
    if _state["class"]:
        return True
    wc = _WNDCLASS()
    wc.lpfnWndProc = _proc
    wc.hInstance = k32.GetModuleHandleW(None)
    wc.lpszClassName = CLASS_NAME
    if not u32.RegisterClassW(ctypes.byref(wc)) and ctypes.get_last_error() != 1410:   # already registered
        log(f"RegisterClass failed ({ctypes.get_last_error()})")
        return False
    _state["class"] = True
    return True


class SeeThrough:
    """The overlay over the emulator. One instance; show() makes or moves it, destroy() frees it."""

    def __init__(self, exclude):
        self.exclude = exclude              # callable: windows to leave out of the copy (besides us)
        self.host = 0
        self.mag = 0
        self.rect = None                    # (x, y, w, h) on screen
        self.alpha = None
        self.filter = None
        self.failed = False                 # exclude list refused: stay off
        self.reason = ""

    # -- lifecycle --
    def _create(self, x, y, w, h):
        if not available() or not _register():
            self.failed, self.reason = True, "Magnification API not available"
            return False
        ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
        self.host = u32.CreateWindowExW(ex, CLASS_NAME, "", WS_POPUP | WS_CLIPCHILDREN, x, y, w, h,
                                        None, None, k32.GetModuleHandleW(None), None)
        if not self.host:
            self.failed, self.reason = True, f"CreateWindow failed ({ctypes.get_last_error()})"
            log(self.reason)
            return False
        u32.SetLayeredWindowAttributes(self.host, 0, 128, LWA_ALPHA)
        self.mag = u32.CreateWindowExW(0, "Magnifier", "gbmag", WS_CHILD | WS_VISIBLE, 0, 0, w, h,
                                       self.host, None, k32.GetModuleHandleW(None), None)
        if not self.mag:
            u32.DestroyWindow(self.host)
            self.host = 0
            self.failed, self.reason = True, f"Magnifier child failed ({ctypes.get_last_error()})"
            log(self.reason)
            return False
        self.rect, self.alpha, self.filter = (x, y, w, h), None, None
        return True

    def destroy(self):
        if self.host:
            u32.DestroyWindow(self.host)      # takes the magnifier child with it
        self.host = self.mag = 0
        self.rect = self.alpha = self.filter = None

    def alive(self):
        return bool(self.host) and bool(u32.IsWindow(self.host))

    # -- per tick --
    def _set_filter(self):
        wins = [self.host] + [h for h in (self.exclude() or []) if h and u32.IsWindow(h)]
        key = tuple(sorted(set(wins)))
        if key == self.filter:
            return True
        arr = (ctypes.c_void_p * len(key))(*key)
        ok = bool(mag.MagSetWindowFilterList(self.mag, MW_FILTERMODE_EXCLUDE, len(key), arr))
        if not ok:
            # Without the filter the copy would include the keyboard itself: never show that.
            self.failed, self.reason = True, f"MagSetWindowFilterList refused ({ctypes.get_last_error()})"
            log(self.reason)
            return False
        self.filter = key
        return True

    def show(self, emu, wr, visible):
        """Place the overlay exactly over the emulator rectangle wr, directly above the
        emulator window, with 'visible' = how much of the keyboard should still show (0..1).
        Returns False if the overlay could not be made."""
        if self.failed:
            return False
        x, y, w, h = wr.left, wr.top, wr.right - wr.left, wr.bottom - wr.top
        if w < 8 or h < 8:
            return False
        if not self.alive():
            self.host = self.mag = 0
            if not self._create(x, y, w, h):
                return False
            first = True
        else:
            first = False
        moved = self.rect != (x, y, w, h)
        if moved:
            u32.SetWindowPos(self.host, None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
            u32.SetWindowPos(self.mag, None, 0, 0, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
            self.rect = (x, y, w, h)
        a = max(0, min(255, int(round((1.0 - visible) * 255))))
        if a != self.alpha:
            u32.SetLayeredWindowAttributes(self.host, 0, a, LWA_ALPHA)
            self.alpha = a
        # Sit directly above the emulator, below whatever is above it now (the extra key
        # windows). The emulator is never re-stacked from here; the host does that now and then
        # and this puts the overlay back on the next tick. hwndInsertAfter puts a window BEHIND
        # the one named, so insert after the window that is above the emulator.
        if first or not self._just_above(emu):
            above = u32.GetWindow(emu, GW_HWNDPREV)
            after = ctypes.c_void_p(above) if above else HWND_TOP
            u32.SetWindowPos(self.host, after, 0, 0, 0, 0,
                             SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW)
        if not self._set_filter():
            self.destroy()
            return False
        if first:
            self.refresh()
        return True

    def _just_above(self, emu):
        """Is the overlay the next window above the emulator? Windows the emulator owns (its
        input method windows) always stay right above it, so those do not count as in between."""
        pid = wt.DWORD()
        u32.GetWindowThreadProcessId(emu, ctypes.byref(pid))
        h = u32.GetWindow(emu, GW_HWNDPREV)
        for _ in range(8):
            if not h:
                return False
            if h == self.host:
                return True
            p2 = wt.DWORD()
            u32.GetWindowThreadProcessId(h, ctypes.byref(p2))
            if p2.value != pid.value:
                return False
            h = u32.GetWindow(h, GW_HWNDPREV)
        return False

    def refresh(self):
        """Re-read the screen under the keyboard (called at the chosen refresh rate)."""
        if not self.alive() or not self.rect:
            return
        x, y, w, h = self.rect
        src = wt.RECT(x, y, x + w, y + h)
        mag.MagSetWindowSource(self.mag, src)
        u32.InvalidateRect(self.mag, None, False)
