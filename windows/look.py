"""Window look: transparency, bar thickness and bar styles.

What lives here:
  * The "look" settings (saved under "look" in the host's settings.json) and helpers
    that turn them into real numbers: alpha per part, bar heights, emulator alpha.
  * The two edge bars (top and bottom) drawn around the emulator window. Each one can
    be a full width bar, a small centred tab, or off.
  * The "Window look" settings window opened from the tray menu.

Transparency: the effective alpha of a part is the "whole window" value times the
part's own value, never below MIN_PCT, so the keyboard cannot be made invisible. The
Tk overlays use Tk's own -alpha. The emulator is another process's Qt window, so it
gets WS_EX_LAYERED + SetLayeredWindowAttributes on its top-level window; that style
is re-applied wherever the host re-styles the window (see apply_emulator_alpha).

Everything that creates a Tk window runs in the host's single Tk thread. Other threads
talk to it through _cmdq. The host hands its helpers to init(); this module never
imports gboard_host (it runs as __main__, so importing it would start a second host).
"""
import ctypes
import ctypes.wintypes as wt
import os
import queue
import threading
import time

try:
    import seethrough
except Exception:                          # the bars and sliders work without it
    seethrough = None

API = {}                                   # filled by init()

MIN_PCT = 20                               # lowest allowed transparency setting, in percent
MIN_H, MAX_H = 14, 48                      # bar thickness range, logical px (100% scaling)
MIN_PX = 20                                # a bar never gets thinner than this many real px
# The emulator window itself cannot be made transparent: Windows accepts a layered alpha for
# it but the picture does not change, and its render child refuses the layered style. The
# keyboard slider therefore fakes it with seethrough.py (a click-through overlay that shows a
# live copy of what is behind the keyboard). EMULATOR_LAYERED keeps the layered-alpha attempt
# available for experiments; off, the emulator window is only ever returned to opaque (which
# also undoes an alpha an earlier build left behind).
EMULATOR_LAYERED = False
SEE_THROUGH = True
MIN_FPS, MAX_FPS = 1, 20
STYLES = ("full", "tab", "off")
STYLE_NAMES = {"full": "Full bar", "tab": "Tab", "off": "Off"}
DEFAULTS = {"all": 100, "bars": 100, "emu": 100, "keys": 100, "fps": 5,
            "top_h": 18, "bot_h": 24, "top": "full", "bottom": "full"}

# The same dark greys the bars have always used, and the settings window's own palette.
BAR_BG, BAR_BG_HOT, BAR_FG, BAR_DIM, BAR_RED = "#2b2b2b", "#3a3a3a", "#d0d0d0", "#6a6a6a", "#c0392b"
WIN_BG, WIN_FG, WIN_GREY, WIN_BTN = "#202124", "#e8eaed", "#9aa0a6", "#3c4043"
ACCENT, ACCENT_HOT, AMBER = "#8ab4f8", "#aecbfa", "#fdd663"

# A PRIVATE user32 handle: the host sets argtypes on the shared windll functions with its
# own structure classes, which breaks calls made with ours (same reason extras.py has one).
u32 = ctypes.WinDLL("user32", use_last_error=True)
gdi = ctypes.WinDLL("gdi32")
GWL_EXSTYLE = -20
WS_EX_LAYERED, WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x80000, 0x8, 0x80, 0x08000000
WS_EX_APPWINDOW = 0x40000
LWA_ALPHA = 0x2
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x1, 0x2, 0x4, 0x10
HWND_TOPMOST = ctypes.c_void_p(-1)
RDW_INVALIDATE, RDW_ERASE, RDW_ALLCHILDREN, RDW_FRAME = 0x1, 0x4, 0x80, 0x400

try:
    _GetWL, _SetWL = u32.GetWindowLongPtrW, u32.SetWindowLongPtrW
except AttributeError:
    _GetWL, _SetWL = u32.GetWindowLongW, u32.SetWindowLongW
_GetWL.restype, _GetWL.argtypes = ctypes.c_ssize_t, [ctypes.c_void_p, ctypes.c_int]
_SetWL.restype, _SetWL.argtypes = ctypes.c_ssize_t, [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
u32.SetLayeredWindowAttributes.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.c_ubyte, wt.DWORD]
u32.GetLayeredWindowAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD),
                                           ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(wt.DWORD)]
u32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p] + [ctypes.c_int] * 4 + [ctypes.c_uint]
u32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.RECT)]
u32.GetAncestor.restype = ctypes.c_void_p
u32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
u32.GetParent.restype = ctypes.c_void_p
u32.GetParent.argtypes = [ctypes.c_void_p]
u32.SetWindowRgn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_bool]
u32.RedrawWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
u32.IsWindow.argtypes = [ctypes.c_void_p]
u32.IsWindowVisible.argtypes = [ctypes.c_void_p]
u32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
gdi.CreateRoundRectRgn.restype = ctypes.c_void_p
gdi.CreateRoundRectRgn.argtypes = [ctypes.c_int] * 6
gdi.DeleteObject.argtypes = [ctypes.c_void_p]

_last_log = {}


def log(msg, every=0.0):
    """Log through the host. every > 0 limits a repeating message to once per interval."""
    if every:
        now = time.time()
        if now - _last_log.get(msg, 0.0) < every:
            return
        _last_log[msg] = now
    try:
        API["log"](f"[look] {msg}")
    except Exception:
        pass


# ── Settings ─────────────────────────────────────────────────────────────────
def _clean(c):
    """Validate a loaded config. A damaged settings file must never break the keyboard."""
    out = dict(DEFAULTS)
    if not isinstance(c, dict):
        return out
    for k in ("all", "bars", "emu", "keys"):
        try:
            out[k] = max(MIN_PCT, min(100, int(round(float(c.get(k, out[k]))))))
        except Exception:
            pass
    try:
        out["fps"] = max(MIN_FPS, min(MAX_FPS, int(round(float(c.get("fps", out["fps"]))))))
    except Exception:
        pass
    for k in ("top_h", "bot_h"):
        try:
            out[k] = max(MIN_H, min(MAX_H, int(round(float(c.get(k, out[k]))))))
        except Exception:
            pass
    for k in ("top", "bottom"):
        if c.get(k) in STYLES:
            out[k] = c[k]
    return out


class _Look:
    """Copy-on-write config shared between the Tk thread and the dock thread."""

    def __init__(self):
        self._cfg = dict(DEFAULTS)
        self._lock = threading.Lock()
        self.version = 0

    def load(self):
        try:
            self._cfg = _clean(API["settings_load"]().get("look"))
        except Exception as e:
            log(f"config load failed: {e}")
            self._cfg = dict(DEFAULTS)

    def get(self):
        return self._cfg

    def publish(self, cfg, save=False):
        new = _clean(cfg)
        with self._lock:
            old, self._cfg = self._cfg, new
            self.version += 1
        if save:
            self.save()
        # Heights and styles change how much room the keyboard needs, so re-dock it.
        if any(old[k] != new[k] for k in ("top_h", "bot_h", "top", "bottom")):
            try:
                API["reposition"]()
            except Exception:
                pass

    def save(self):
        try:
            API["settings_set"]("look", dict(self._cfg))
        except Exception as e:
            log(f"config save failed: {e}")


LOOK = _Look()


def update(save=False, **kw):
    cfg = dict(LOOK.get())
    cfg.update(kw)
    LOOK.publish(cfg, save)


def alpha(part):
    """Effective opacity (0..1) of 'emu', 'bars' or 'keys': whole window x the part,
    never below MIN_PCT so nothing can disappear completely."""
    c = LOOK.get()
    a = c["all"] / 100.0 * c[part] / 100.0
    return round(max(MIN_PCT / 100.0, min(1.0, a)), 2)


def _px(logical, scale):
    return max(MIN_PX, int(round(logical * (scale or 1.0))))


def top_px(scale):
    """Real height the top bar takes above the emulator (0 when it is off)."""
    c = LOOK.get()
    return 0 if c["top"] == "off" else _px(c["top_h"], scale)


def bottom_px(scale):
    """Real height the bottom bar takes under the emulator and its bottom rows."""
    c = LOOK.get()
    return 0 if c["bottom"] == "off" else _px(c["bot_h"], scale)


def tab_width(h):
    """Width of a tab: a grip area and a minimize button side by side."""
    return int(round(h * 4.3))


def button_width(h):
    return int(round(h * 1.8))


# ── Emulator transparency ────────────────────────────────────────────────────
_emu_state = {"ok": None, "failed": set()}   # ok: None unknown, True works, False refused


def emulator_alpha_ok():
    """None until tried, then True or False (SetLayeredWindowAttributes refused)."""
    return _emu_state["ok"]


def apply_emulator_alpha(hwnd):
    """Make the emulator window as see-through as the settings say. Cheap and idempotent,
    so every place that re-styles the window (and the host's once-a-second watchdog)
    calls it: the layered style is only written when it is missing and the alpha only
    when it differs. At 100% the style is taken off again so an opaque keyboard costs
    nothing extra."""
    if not hwnd:
        return
    try:
        want = int(round(alpha("emu") * 255)) if EMULATOR_LAYERED else 255
        ex = _GetWL(hwnd, GWL_EXSTYLE)
        layered = bool(ex & WS_EX_LAYERED)
        cur_a, cur_f = ctypes.c_ubyte(255), wt.DWORD(0)
        if layered:
            u32.GetLayeredWindowAttributes(hwnd, None, ctypes.byref(cur_a), ctypes.byref(cur_f))
            if not cur_f.value & LWA_ALPHA:
                cur_a.value = 255
        if want >= 255:
            # Opaque again. Also undoes an alpha left behind by an earlier host run.
            if layered and cur_a.value < 255:
                _SetWL(hwnd, GWL_EXSTYLE, ex & ~WS_EX_LAYERED)
                u32.RedrawWindow(hwnd, None, None, RDW_ERASE | RDW_INVALIDATE | RDW_FRAME | RDW_ALLCHILDREN)
                log("emulator opaque again")
            return
        if hwnd in _emu_state["failed"]:
            return                          # this window refused once; do not try every second
        if not layered:
            _SetWL(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED)
        if not layered or cur_a.value != want:
            if u32.SetLayeredWindowAttributes(hwnd, 0, want, LWA_ALPHA):
                if _emu_state["ok"] is not True:
                    log(f"emulator alpha set to {want}/255")
                _emu_state["ok"] = True
            else:
                err = ctypes.get_last_error()
                if not layered:
                    # A layered window draws nothing until its attributes are set, so a
                    # refused call must not leave the style behind: that would blank the keyboard.
                    _SetWL(hwnd, GWL_EXSTYLE, ex)
                _emu_state["failed"].add(hwnd)
                _emu_state["ok"] = False
                log(f"SetLayeredWindowAttributes refused (error {err}); emulator stays opaque")
    except Exception as e:
        log(f"emulator alpha: {e}", every=60)


def z_anchor():
    """The see-through overlay, when it is up: the host puts the emulator directly UNDER it
    whenever it re-asserts the emulator's stacking, so the keyboard never pops above its own
    overlay. None when there is no overlay. Safe to call from any thread."""
    try:
        c = CONTROLLER
        if c and c.see is not None and c.see.alive() and u32.IsWindowVisible(ctypes.c_void_p(c.see.host)):
            return c.see.host
    except Exception:
        pass
    return None


def set_tk_alpha(win, a, cache):
    """Set a Tk toplevel's opacity if it changed. 'cache' is a dict that remembers the last
    value, so calling this on every layout pass costs nothing."""
    if cache.get("a") != a:
        try:
            win.attributes("-alpha", a)
            cache["a"] = a
            # Tk rewrites the extended style when -alpha changes and drops the
            # tool-window and no-activate bits (a taskbar button appears).
            _stamp(win)
        except Exception as e:
            log(f"tk alpha: {e}", every=60)


# ── Tk helpers ───────────────────────────────────────────────────────────────
def _toplevel_hwnd(tkwin):
    """The real top-level window behind a Tk Toplevel (see extras._toplevel_hwnd: right
    after deiconify() the inner window still sits in a hidden temporary parent)."""
    try:
        tkwin.update_idletasks()
    except Exception:
        pass
    h = tkwin.winfo_id()
    return u32.GetAncestor(ctypes.c_void_p(h), 2) or u32.GetParent(h) or h     # GA_ROOT


def _stamp(tkwin):
    """Never take focus, stay topmost, no taskbar button. ORs onto the current style, so a
    layered style from -alpha survives."""
    target = _toplevel_hwnd(tkwin)
    ex = _GetWL(target, GWL_EXSTYLE)
    _SetWL(target, GWL_EXSTYLE, (ex | WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW)
           & ~WS_EX_APPWINDOW)
    return target


def _is_at(hwnd, x, y, w, h):
    if not hwnd:
        return True
    r = wt.RECT()
    if not u32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(r)):
        return True
    return (r.left, r.top, r.right - r.left, r.bottom - r.top) == (x, y, w, h)


def _icon_font(root):
    """Segoe MDL2 Assets has a real minimize glyph; fall back to a plain minus."""
    try:
        import tkinter.font as tkfont
        if "Segoe MDL2 Assets" in tkfont.families(root):
            return "Segoe MDL2 Assets", "\uE921"
    except Exception:
        pass
    return "Segoe UI", "-"


# ── The two edge bars ────────────────────────────────────────────────────────
class _Overlay:
    """One bar glued to the top or bottom edge of the emulator: a full width bar (grip or
    "Gboard" label plus a minimize button), a small centred tab with the grip and the
    button side by side, or nothing. Dragging the bar or tab moves the keyboard."""

    def __init__(self, ctl, edge):
        tk = ctl.tk
        self.ctl, self.edge = ctl, edge
        self.cfg_style = "top" if edge == "top" else "bottom"
        self.cfg_h = "top_h" if edge == "top" else "bot_h"
        self.win = tk.Toplevel(ctl.root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=BAR_BG)
        self.win.withdraw()
        self.body = tk.Frame(self.win, bg=BAR_BG, bd=0, highlightthickness=0)
        self.body.pack(fill="both", expand=True)
        fam, glyph = _icon_font(ctl.root)
        self.icon_font = fam
        self.grip = tk.Label(self.body, text="\u2022\u2022\u2022", bg=BAR_BG, fg=BAR_DIM, bd=0)
        self.title = tk.Label(self.body, text="\u2328 Gboard", bg=BAR_BG, fg=BAR_FG, bd=0, anchor="w")
        self.btn = tk.Label(self.body, text=glyph, bg=BAR_BG, fg=BAR_FG, bd=0)
        self.hwnd = 0
        self.shown = False
        self.geom = None
        self.layout_key = None
        self.rgn_key = None
        self.alpha_cache = {}
        self.drag = {"cx": 0, "cy": 0, "ex": 0, "ey": 0, "hwnd": 0}
        self._inside = False
        for w in (self.body, self.grip, self.title):
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", self._drag_end)
        self.body.bind("<Enter>", lambda e: self._hot(True))
        self.body.bind("<Leave>", lambda e: self._hot(False))
        self.btn.bind("<Enter>", lambda e: self.btn.configure(bg=BAR_RED, fg="#ffffff"))
        self.btn.bind("<Leave>", lambda e: self.btn.configure(bg=BAR_BG_HOT if self._inside else BAR_BG,
                                                               fg=BAR_FG))
        self.btn.bind("<ButtonPress-1>", self._minimize)

    # -- look --
    def _hot(self, on):
        self._inside = on
        bg = BAR_BG_HOT if on else BAR_BG
        for w in (self.win, self.body, self.grip, self.title):
            w.configure(bg=bg)
        self.btn.configure(bg=bg)

    def _minimize(self, _):
        try:
            API["minimize"]()
        except Exception as e:
            log(f"minimize failed: {e}")
        return "break"

    def _arrange(self, style, w, h):
        key = (style, w, h)
        if key == self.layout_key:
            return
        self.layout_key = key
        px = lambda f: -max(7, int(h * f))
        self.grip.configure(font=("Segoe UI", px(0.55)))
        self.title.configure(font=("Segoe UI", px(0.46)), padx=int(h * 0.3))
        self.btn.configure(font=(self.icon_font, px(0.42)))
        for wdg in (self.grip, self.title, self.btn):
            wdg.place_forget()
        bw = button_width(h)
        self.btn.place(x=w - bw, y=0, width=bw, height=h)
        if style == "tab":
            self.grip.place(x=0, y=0, width=w - bw, height=h)
        elif self.edge == "top":
            self.grip.place(x=0, y=0, width=w, height=h)         # centred; the button sits on top
        else:
            self.title.place(x=0, y=0, width=w - bw, height=h)

    def _round(self, style, w, h, scale):
        """Rounded outer corners: both for a tab, the bottom ones for the full bottom bar.
        The region starts a radius beyond the edge that meets the emulator, so that edge
        stays square and flush."""
        r = max(8, int(round(11 * (scale or 1.0))))
        if style == "tab":
            r = min(r, h // 2)
        key = (self.edge, style, w, h, r)
        if key == self.rgn_key or not self.hwnd:
            return
        self.rgn_key = key
        if style == "full" and self.edge == "top":
            u32.SetWindowRgn(ctypes.c_void_p(self.hwnd), None, True)
            return
        if self.edge == "bottom":
            rgn = gdi.CreateRoundRectRgn(0, -r, w + 1, h + 1, r * 2, r * 2)
        else:
            rgn = gdi.CreateRoundRectRgn(0, 0, w + 1, h + r + 1, r * 2, r * 2)
        if rgn and not u32.SetWindowRgn(ctypes.c_void_p(self.hwnd), ctypes.c_void_p(rgn), True):
            gdi.DeleteObject(ctypes.c_void_p(rgn))           # Windows only owns it on success

    # -- placement --
    def want(self, wr, scale):
        """(x, y, w, h) for the emulator rectangle wr, or None when the bar is off."""
        c = LOOK.get()
        style = c[self.cfg_style]
        if style == "off":
            return None
        h = top_px(scale) if self.edge == "top" else bottom_px(scale)
        ew = wr.right - wr.left
        w = ew if style == "full" else min(ew, tab_width(h))
        x = wr.left + (ew - w) // 2
        if self.edge == "top":
            y = wr.top - h
        else:
            try:
                rows = int(API["bottom_rows_px"](scale))
            except Exception:
                rows = 0
            y = wr.bottom + rows
        return x, y, w, h

    def place(self, wr, scale):
        g = self.want(wr, scale)
        if g is None:
            self.hide()
            return
        style = LOOK.get()[self.cfg_style]
        x, y, w, h = g
        set_tk_alpha(self.win, alpha("bars"), self.alpha_cache)
        self._arrange(style, w, h)
        if g != self.geom:
            self.win.geometry(f"{w}x{h}+{x}+{y}")
            # Tk applies a move when idle; a SetWindowPos in between would make it drop
            # the move (see extras._move_now), so flush right away.
            self.win.update_idletasks()
            self.geom = g
        elif self.shown and not _is_at(self.hwnd, *g):
            self.win.geometry(f"{w}x{h}+{x}+{y}")
            self.win.update_idletasks()
        if not self.shown:
            self.win.deiconify()
            self.shown = True
            self.rgn_key = None
            if not self.hwnd:
                self.hwnd = _stamp(self.win)
                tf = API.get("touch_friendly")
                if tf:
                    tf(self.win)             # a finger drag must arrive as a drag, not a pan
        self._round(style, w, h, scale)
        if self.hwnd:
            u32.SetWindowPos(ctypes.c_void_p(self.hwnd), HWND_TOPMOST, 0, 0, 0, 0,
                             SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

    def hide(self):
        if self.shown:
            self.win.withdraw()
            self.shown = False
            self.geom = None

    # -- dragging the keyboard by this bar --
    def _drag_start(self, _):
        h = self.ctl.emu()
        if not h:
            return
        wr = wt.RECT()
        u32.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(wr))
        pt = wt.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        self.drag.update(cx=pt.x, cy=pt.y, ex=wr.left, ey=wr.top, hwnd=h)

    def _drag_move(self, _):
        h = self.drag["hwnd"]
        if not h:
            return
        pt = wt.POINT()
        u32.GetCursorPos(ctypes.byref(pt))
        nx = self.drag["ex"] + pt.x - self.drag["cx"]
        ny = self.drag["ey"] + pt.y - self.drag["cy"]
        # Position only. It is already on top, and re-raising it on every motion event
        # covered the extra key rows sitting over it.
        u32.SetWindowPos(ctypes.c_void_p(h), None, nx, ny, 0, 0,
                         SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        wr = wt.RECT()
        u32.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(wr))
        self.ctl.place_bars(wr, self.ctl.scale)       # both bars follow without a tick of lag

    def _drag_end(self, _):
        # Saved on release: motion events fire dozens of times per drag.
        h, self.drag["hwnd"] = self.drag["hwnd"], 0
        if not h:
            return
        wr = wt.RECT()
        if u32.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(wr)):
            try:
                API["set_manual_pos"](wr.left, wr.top)
            except Exception as e:
                log(f"remember position failed: {e}")


class _Controller:
    """Owns the two bars and the settings window; runs in the host's Tk thread."""

    def __init__(self, root):
        import tkinter as tk
        self.tk, self.root = tk, root
        self.scale = 2.0
        self.hwnd, self.hwnd_at = None, 0.0
        self.win = None
        self.top = _Overlay(self, "top")
        self.bottom = _Overlay(self, "bottom")
        self.shown = None
        self.see = seethrough.SeeThrough(self._exclude) if (seethrough and SEE_THROUGH) else None
        root.after(200, self.sync)
        root.after(300, self._refresh_see)

    # -- see-through keyboard (seethrough.py) --
    def _exclude(self):
        """Windows of ours that sit above the keyboard: they must not end up in the copy."""
        wins = [self.hwnd, self.top.hwnd, self.bottom.hwnd]
        try:
            wins += list(API["extra_windows"]())
        except Exception:
            pass
        return [w for w in wins if w]

    def _follow_see(self, wr):
        """Keep the overlay on the keyboard: made when the keyboard is part transparent,
        gone (and free) when it is solid or hidden."""
        if self.see is None:
            return
        v = alpha("emu")
        if v >= 0.995 or not self.hwnd:
            self.see.destroy()
            self.see.failed, self.see.reason = False, ""
            return
        self.see.show(self.hwnd, wr, v)

    def _refresh_see(self):
        """Redraw the copy at the chosen rate (the overlay itself never repaints on its own).
        The next one is scheduled from the start of this one, so the redraw's own time does
        not pull the real rate below the setting."""
        t0 = time.time()
        up = False
        try:
            up = self.see is not None and self.see.alive()
            if up:
                self.see.refresh()
        except Exception as e:
            log(f"see-through refresh: {e}", every=30)
        interval = 1.0 / LOOK.get()["fps"] if up else 0.25      # nothing to redraw: barely wake
        self.root.after(max(1, int((interval - (time.time() - t0)) * 1000)), self._refresh_see)

    def emu(self):
        now = time.time()
        if not self.hwnd or now - self.hwnd_at > 1.0 or not u32.IsWindow(ctypes.c_void_p(self.hwnd)):
            self.hwnd = API["find_emulator_hwnd"]()
            self.hwnd_at = now
        return self.hwnd

    def place_bars(self, wr, scale):
        self.top.place(wr, scale)
        self.bottom.place(wr, scale)
        self._follow_see(wr)

    def sync(self):
        visible = False
        try:
            self._drain()
            h = self.emu()
            visible = bool(h and API["is_emu_shown"](h))
            if visible:
                self.scale = API["window_scale"](h) or self.scale
                wr = wt.RECT()
                u32.GetWindowRect(ctypes.c_void_p(h), ctypes.byref(wr))
                apply_emulator_alpha(h)
                self.place_bars(wr, self.scale)
                self.shown = True
            elif self.shown is not False:
                self.top.hide()
                self.bottom.hide()
                if self.see is not None:
                    self.see.destroy()
                self.shown = False
        except Exception as e:
            log(f"sync error: {e}", every=30)
        self.root.after(120 if visible else 200, self.sync)

    def _drain(self):
        while True:
            try:
                cmd = _cmdq.get_nowait()
            except queue.Empty:
                return
            if cmd == "window":
                self.open_window()

    def open_window(self, **kw):
        try:
            if self.win and self.win.alive():
                self.win.focus()
                return self.win
            self.win = LookWindow(self, **kw)
            return self.win
        except Exception as e:
            import traceback
            log(f"settings window failed: {e}\n{traceback.format_exc()}")


# ── Settings window ──────────────────────────────────────────────────────────
class _Slider:
    """A touch-sized slider on a canvas (the stock Tk scale is thin and ignores colours)."""

    def __init__(self, parent, s, lo, hi, value, command, released, width=1):
        import tkinter as tk
        self.lo, self.hi, self.value, self.s = lo, hi, value, s
        self.command, self.released = command, released
        self.enabled = True
        self.h = int(30 * s)
        self.c = tk.Canvas(parent, height=self.h, bg=WIN_BG, highlightthickness=0, bd=0)
        self.c.bind("<Configure>", lambda e: self.draw())
        self.c.bind("<ButtonPress-1>", self._press)
        self.c.bind("<B1-Motion>", self._press)
        self.c.bind("<ButtonRelease-1>", self._release)

    def _x_of(self, v):
        r = int(12 * self.s)
        w = max(2 * r + 2, self.c.winfo_width())
        return r + (w - 2 * r) * (v - self.lo) / float(self.hi - self.lo)

    def draw(self):
        c = self.c
        c.delete("all")
        r, mid = int(12 * self.s), self.h // 2
        t = max(2, int(3 * self.s))
        w = max(2 * r + 2, c.winfo_width())
        x = self._x_of(self.value)
        track, fill, knob = ((WIN_BTN, ACCENT, ACCENT) if self.enabled
                             else ("#2d2e31", "#4a4d52", "#5f6368"))
        c.create_line(r, mid, w - r, mid, width=2 * t, fill=track, capstyle="round")
        c.create_line(r, mid, x, mid, width=2 * t, fill=fill, capstyle="round")
        c.create_oval(x - r, mid - r, x + r, mid + r, fill=knob, outline="")

    def set(self, v, notify=False):
        v = max(self.lo, min(self.hi, int(round(v))))
        changed = v != self.value
        self.value = v
        self.draw()
        if notify and changed:
            self.command(v)

    def set_enabled(self, on):
        self.enabled = bool(on)
        self.draw()

    def _press(self, ev):
        if not self.enabled:
            return
        r = int(12 * self.s)
        w = max(2 * r + 2, self.c.winfo_width())
        f = (ev.x - r) / float(max(1, w - 2 * r))
        self.set(self.lo + f * (self.hi - self.lo), notify=True)

    def _release(self, _):
        if self.enabled:
            self.released()


class LookWindow:
    def __init__(self, ctl, focus=True):
        import tkinter as tk
        self.ctl, self.tk = ctl, tk
        self.s = s = max(1.0, ctl.scale)
        self.save_job = None
        self.sliders, self.segs, self.value_labels = {}, {}, {}
        self.font = ("Segoe UI", -int(14 * s))
        self.font_b = ("Segoe UI Semibold", -int(14 * s))
        self.font_h = ("Segoe UI Semibold", -int(18 * s))
        self.font_small = ("Segoe UI", -int(12 * s))
        w = self.win = tk.Toplevel(ctl.root)
        w.title("GboardIME - Window look")
        w.configure(bg=WIN_BG)
        ico = API.get("icon_path")
        if ico:
            try:
                w.iconbitmap(ico)
            except Exception:
                pass
        w.protocol("WM_DELETE_WINDOW", self.close)
        self._build()
        self.refresh()
        w.update_idletasks()
        W = int(520 * s)
        H = max(w.winfo_reqheight(), int(300 * s))
        x, y = self._spot(W, H)
        w.geometry(f"{W}x{H}+{x}+{y}")
        tf = API.get("touch_friendly")
        if tf:
            tf(w)                           # finger drags on the sliders must arrive as drags
        if focus:
            w.lift()
            w.focus_force()

    def _spot(self, W, H):
        """Beside the keyboard when there is room (it is always on top), else centred."""
        try:
            wl, wt_, wr, wb = API["work_area"]()
        except Exception:
            wl, wt_, wr, wb = 0, 0, 1920, 1040
        H = min(H, int((wb - wt_) * 0.95))
        x, y = wl + (wr - wl - W) // 2, wt_ + (wb - wt_ - H) // 2
        try:
            busy = API["keyboard_rect"]()
        except Exception:
            busy = None
        if busy:
            bl, br = max(wl, min(busy[0], wr)), min(wr, max(busy[2], wl))
            left, right = bl - wl, wr - br
            room, side = max((left, "l"), (right, "r"))
            if room >= W + int(8 * self.s):
                x = wl + (left - W) // 2 if side == "l" else br + (right - W) // 2
        return x, y

    # -- widgets --
    def px(self, v):
        return int(v * self.s)

    def _label(self, parent, text, font=None, fg=WIN_FG, **kw):
        return self.tk.Label(parent, text=text, bg=parent["bg"], fg=fg, font=font or self.font,
                             anchor="w", justify="left", **kw)

    def _button(self, parent, text, cmd, primary=False):
        return self.tk.Button(parent, text=text, command=cmd,
                              font=self.font_b if primary else self.font,
                              bg=ACCENT if primary else WIN_BTN, fg="#202124" if primary else WIN_FG,
                              activebackground=ACCENT_HOT if primary else "#5f6368",
                              activeforeground="#202124" if primary else "#ffffff",
                              relief="flat", padx=self.px(14), pady=self.px(6), cursor="hand2")

    def _slider_row(self, parent, key, text, lo, hi, fmt):
        tk = self.tk
        row = tk.Frame(parent, bg=WIN_BG)
        row.pack(fill="x", pady=(self.px(3), 0))
        head = tk.Frame(row, bg=WIN_BG)
        head.pack(fill="x")
        self._label(head, text).pack(side="left")
        val = self._label(head, "", self.font_b, fg=ACCENT)
        val.pack(side="right")
        sl = _Slider(row, self.s, lo, hi, lo, lambda v, k=key: self._on_slider(k, v),
                     self._flush_soon)
        sl.c.pack(fill="x")
        self.sliders[key] = sl
        self.value_labels[key] = (val, fmt)
        return row

    def _seg_row(self, parent, key):
        tk = self.tk
        f = tk.Frame(parent, bg=WIN_BG)
        f.pack(fill="x", pady=(self.px(4), 0))
        btns = {}
        for i, st in enumerate(STYLES):
            b = tk.Label(f, text=STYLE_NAMES[st], font=self.font_b, cursor="hand2",
                         pady=self.px(8), bg=WIN_BTN, fg=WIN_FG)
            b.pack(side="left", fill="x", expand=True, padx=(0 if i == 0 else self.px(4), 0))
            b.bind("<Button-1>", lambda e, k=key, v=st: self._on_style(k, v))
            btns[st] = b
        self.segs[key] = btns

    def _build(self):
        tk, w = self.tk, self.win
        pad = self.px(18)
        f = tk.Frame(w, bg=WIN_BG)
        f.pack(fill="both", expand=True, padx=pad, pady=pad)
        self._label(f, "Window look", self.font_h).pack(fill="x")
        self._label(f, "Changes apply as you move them.", self.font_small,
                    fg=WIN_GREY).pack(fill="x")

        self._label(f, "Transparency", self.font_b, fg=WIN_GREY).pack(fill="x", pady=(self.px(14), 0))
        pct = lambda v: f"{v}%"
        whole = ("Whole window (keyboard, extra keys, bars)" if SEE_THROUGH
                 else "Whole window (bars and extra keys)")
        self._slider_row(f, "all", whole, MIN_PCT, 100, pct)
        self._slider_row(f, "bars", "Bars only", MIN_PCT, 100, pct)
        if SEE_THROUGH:
            self._slider_row(f, "emu", "Keyboard only", MIN_PCT, 100, pct)
        keys_row = self._slider_row(f, "keys", "Extra keys only", MIN_PCT, 100, pct)
        if SEE_THROUGH:
            self._slider_row(f, "fps", "See-through refresh rate", MIN_FPS, MAX_FPS,
                             lambda v: f"{v} fps")
            self.fps_note = self._label(
                f, "The keyboard can't really be transparent, so GboardIME copies what's behind "
                   "it and lays it over the keys. Higher refresh looks smoother but uses more CPU "
                   "and GPU, since it redraws that copy more often.", self.font_small,
                fg=WIN_GREY, wraplength=self.px(470))
            self.fps_note.pack(fill="x", pady=(self.px(4), 0))
            keys_row = self.fps_note
        self.emu_note = self._label(f, "", self.font_small, fg=AMBER, wraplength=self.px(470))
        self.emu_after = keys_row
        rule = (f"Each part shows at whole window x its own value, never below {MIN_PCT}%."
                if SEE_THROUGH else
                f"Each part shows at whole window x its own value, never below {MIN_PCT}%. "
                "The keyboard itself always stays solid.")
        self.rule_note = self._label(f, rule, self.font_small, fg=WIN_GREY,
                                     wraplength=self.px(470))
        self.rule_note.pack(fill="x", pady=(self.px(4), 0))

        self._label(f, "Bars", self.font_b, fg=WIN_GREY).pack(fill="x", pady=(self.px(16), 0))
        self._label(f, "Top bar").pack(fill="x", pady=(self.px(4), 0))
        self._seg_row(f, "top")
        self._slider_row(f, "top_h", "Thickness", MIN_H, MAX_H, lambda v: f"{v}")
        self._label(f, "Bottom bar").pack(fill="x", pady=(self.px(12), 0))
        self._seg_row(f, "bottom")
        self._slider_row(f, "bot_h", "Thickness", MIN_H, MAX_H, lambda v: f"{v}")
        self.bars_note = self._label(f, "Full bar: the whole edge. Tab: a small handle in the "
                                        "middle; the rest of the edge stays click-through. "
                                        "Off: no bar.", self.font_small, fg=WIN_GREY,
                                     wraplength=self.px(470))
        self.bars_note.pack(fill="x", pady=(self.px(8), 0))
        self.hint = self._label(f, "", self.font_small, fg=AMBER, wraplength=self.px(470))
        self.hint_after = self.bars_note

        bf = tk.Frame(f, bg=WIN_BG)
        bf.pack(fill="x", pady=(self.px(14), 0))
        self._button(bf, "Close", self.close, primary=True).pack(side="right")
        self._button(bf, "Reset to defaults", self.reset).pack(side="right", padx=(0, self.px(8)))

    # -- state <-> widgets --
    def refresh(self):
        c = LOOK.get()
        for k, sl in self.sliders.items():
            sl.set(c[k])
            self._show_value(k, c[k])
        for k, btns in self.segs.items():
            for st, b in btns.items():
                on = c[k] == st
                b.configure(bg=ACCENT if on else WIN_BTN, fg="#202124" if on else WIN_FG)
        self.sliders["top_h"].set_enabled(c["top"] != "off")
        self.sliders["bot_h"].set_enabled(c["bottom"] != "off")
        self._note(self.hint, self.hint_after, (
            "Both bars are off, so the keyboard cannot be dragged or minimized from itself. "
            "Use the tray icon or Ctrl+Alt+K to show or hide it, and 'Dock to bottom-right' "
            "in the tray menu to bring it back to the corner."
            if c["top"] == "off" and c["bottom"] == "off" else ""))
        self._refresh_emu()

    def _refresh_emu(self):
        """Say so in the window if Windows refused to make the keyboard transparent."""
        if not self.alive() or not SEE_THROUGH:
            return
        see = self.ctl.see
        bad = see is not None and see.failed
        self._note(self.emu_note, self.emu_after, (
            f"See-through is not available here ({see.reason}), so the keyboard stays solid. "
            "The other sliders still work." if bad else ""))
        self.sliders["emu"].set_enabled(not bad)
        self.sliders["fps"].set_enabled(not bad and alpha("emu") < 0.995)

    def _note(self, label, after, text):
        """Show a message line right after 'after', or take it out of the layout when empty
        (an empty label would still reserve a blank line)."""
        label.configure(text=text)
        shown = bool(label.winfo_manager())
        if text and not shown:
            label.pack(fill="x", pady=(self.px(4), 0), after=after)
        elif not text and shown:
            label.pack_forget()

    def _show_value(self, key, v):
        lab, fmt = self.value_labels[key]
        lab.configure(text=fmt(v))

    def _on_slider(self, key, v):
        self._show_value(key, v)
        update(**{key: v})
        self._flush_soon(delay=600)
        if SEE_THROUGH and key in ("all", "emu"):
            self.win.after(450, self._refresh_emu)     # by then the keyboard window has answered

    def _on_style(self, key, st):
        update(**{key: st})
        self.refresh()
        self._flush_soon(delay=100)

    def _flush_soon(self, delay=150):
        if self.save_job:
            try:
                self.win.after_cancel(self.save_job)
            except Exception:
                pass
        self.save_job = self.win.after(delay, self._flush)

    def _flush(self):
        self.save_job = None
        LOOK.save()

    def reset(self):
        LOOK.publish(dict(DEFAULTS), save=True)
        self.refresh()

    # -- window --
    def alive(self):
        try:
            return bool(self.win.winfo_exists())
        except Exception:
            return False

    def focus(self):
        self.win.deiconify()
        self.win.lift()
        self.win.focus_force()

    def close(self):
        if self.save_job:
            try:
                self.win.after_cancel(self.save_job)
            except Exception:
                pass
        LOOK.save()
        try:
            self.win.destroy()
        except Exception:
            pass


# ── Entry points ─────────────────────────────────────────────────────────────
_cmdq = queue.Queue()
CONTROLLER = None


def open_window():
    """Thread-safe: called from the tray menu thread."""
    _cmdq.put("window")


def attach(root):
    """Called from the host's Tk thread once its root exists. The root itself stays
    hidden; the bars are toplevels of it."""
    global CONTROLLER
    CONTROLLER = _Controller(root)
    log("bars ready")
    return CONTROLLER


def init(api):
    """Called once at host start-up with the host's helpers."""
    API.update(api)
    LOOK.load()
    if seethrough is not None:
        seethrough.API["log"] = API.get("log", lambda m: None)
