"""Safe local desktop control tools for H.U.E. ("Mini-Skydive" mode).

Pure Python stdlib (ctypes Win32 SendInput / SetCursorPos) — zero extra pip packages.
Safety guarantees:
- Strictly OFF by default (`enabled = False`), controlled by GUI header `Control: OFF/ON`
- Accepts either normalized 0..1000 coordinates (easy for VLMs!) or screen pixels
- Blocks dangerous system shortcuts (ctrl+alt+del, win+l)
- Emergency abort: moving mouse to top-left corner (<=4, <=4) or calling abort()
- Calls optional `on_point(px, py, label)` callback to flash the cyan highlight ring
"""
import ctypes
from ctypes import wintypes
import math
import os
import re
import threading
import time

# Bidi overrides / zero-width marks that Telegram & web apps sprinkle into window titles
# (they made "Telegram" look focused when it wasn't) — stripped before matching.
_INVISIBLE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u00ad\u180e]")
_HUD_TITLE_MARKERS = ("h.u.e. — local hud", "h.u.e. - local hud", "h.u.e. local hud")
_HUD_EXES = ("msedge.exe", "chrome.exe")


def strip_invisible(text: str) -> str:
    """Remove bidi/zero-width characters and collapse whitespace."""
    return re.sub(r"\s+", " ", _INVISIBLE_RE.sub("", str(text or ""))).strip()

user32 = ctypes.windll.user32
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
try:
    _dwmapi = ctypes.windll.dwmapi
    _dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
except Exception:
    _dwmapi = None
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_DWMWA_CLOAKED = 14
try:
    user32.SetProcessDPIAware()
except Exception:
    pass

enabled = False
_abort = threading.Event()
_on_point = None  # optional fn(px, py, label)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]


_VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "space": 0x20,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E,
    "esc": 0x1B, "escape": 0x1B,
    "ctrl": 0x11, "control": 0x11,
    "alt": 0x12, "shift": 0x10,
    "win": 0x5B, "super": 0x5B, "meta": 0x5B,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pgup": 0x21, "pgdn": 0x22,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{str(d): ord(str(d)) for d in range(10)},
}

# No code execution: enforced here, where keys are actually sent, whatever the model asks for
_ALIASES = {"control": "ctrl", "super": "win", "meta": "win", "escape": "esc", "delete": "del", "return": "enter"}
_SAFE_WIN = {frozenset(("win", k)) for k in ("d", "up", "down", "left", "right")}
_BLOCKED_COMBOS = {
    frozenset(("ctrl", "alt", "del")), frozenset(("ctrl", "shift", "esc")), frozenset(("f12",)),
    frozenset(("ctrl", "shift", "i")), frozenset(("ctrl", "shift", "j")), frozenset(("ctrl", "shift", "k")),
}
# Never send keys into these
_NO_KEYS_APPS = {
    "cmd.exe", "powershell.exe", "pwsh.exe", "powershell_ise.exe", "windowsterminal.exe", "wt.exe",
    "conhost.exe", "openconsole.exe", "bash.exe", "wsl.exe", "mintty.exe", "code.exe", "taskmgr.exe",
    # Code editors, so it can never type into your source files
    "notepad++.exe", "sublime_text.exe", "cursor.exe", "devenv.exe", "pycharm64.exe", "idea64.exe",
    "regedit.exe", "mmc.exe",
    # Run box, Start menu and Explorer address bar can all launch commands
    "explorer.exe", "searchhost.exe", "searchapp.exe", "startmenuexperiencehost.exe",
}


def _combo_blocked(parts) -> bool:
    keys = frozenset(_ALIASES.get(p, p) for p in parts)
    return keys in _BLOCKED_COMBOS or ("win" in keys and keys not in _SAFE_WIN)


def _foreground_exe() -> str:
    """File name of the focused window's program, or "" if it can't be read."""
    try:
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        handle = k32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(520)
            size = wintypes.DWORD(520)
            ok = k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size))
            return os.path.basename(buf.value.replace("\\", "/")).lower() if ok else ""
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return ""


def _keys_refused() -> str | None:
    exe = _foreground_exe()
    if not exe or exe in _NO_KEYS_APPS:
        title = foreground_title()
        return f"Blocked: no typing or shortcuts in '{title}' ({exe or 'unknown program'}). Use open_app or focus_window to switch back."
    return None


def set_enabled(state: bool):
    global enabled
    enabled = bool(state)
    if state:
        _abort.clear()


def abort():
    _abort.set()


def clear_abort():
    _abort.clear()


def is_aborted() -> bool:
    return _abort.is_set()


def set_on_point(cb):
    global _on_point
    _on_point = cb


def screen_size() -> tuple[int, int]:
    return max(1, int(user32.GetSystemMetrics(0))), max(1, int(user32.GetSystemMetrics(1)))


def cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _is_hud_title(title: str) -> bool:
    low = strip_invisible(title).lower()
    return any(m in low for m in _HUD_TITLE_MARKERS)


def is_own_hud_window(title: str = "", exe: str = "") -> bool:
    """True when the window is H.U.E.'s own browser --app HUD (not a real browser page)."""
    if not title and not exe:
        try:
            title = foreground_title()
            exe = _foreground_exe()
        except Exception:
            pass
    low_exe = (exe or "").strip().lower()
    return _is_hud_title(title) and (not low_exe or low_exe in _HUD_EXES or low_exe in ("python.exe", "pythonw.exe"))


def is_own_window_focused() -> bool:
    """Return True if H.U.E.'s own process (or its Edge/Chrome --app HUD) owns the foreground window."""
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return False
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) == os.getpid():
            return True
        # Browser --app HUD runs in msedge/chrome.exe: same title, different PID.
        title = foreground_title()
        if _is_hud_title(title):
            exe = _foreground_exe()
            if exe in _HUD_EXES:
                return True
        return False
    except Exception:
        return False


def foreground_title() -> str:
    """Return the cleaned title of the currently focused Windows window."""
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "(none)"
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return "(untitled)"
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        return strip_invisible(buf.value) or "(untitled)"
    except Exception:
        return "(unknown)"


def _is_window_cloaked(hwnd) -> bool:
    """True for hidden/cloaked Windows 11 UWP phantom windows."""
    if not _dwmapi:
        return False
    try:
        cloaked = wintypes.DWORD(0)
        hr = _dwmapi.DwmGetWindowAttribute(hwnd, _DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        return hr == 0 and bool(cloaked.value)
    except Exception:
        return False


def foreground_info() -> dict:
    """Snapshot the currently focused foreground window in one call."""
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return {"hwnd": 0, "title": "(none)", "exe": "", "is_hue": False}
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        is_hue = (int(pid.value) == os.getpid())
        n = user32.GetWindowTextLengthW(hwnd)
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = strip_invisible(buf.value) or "(untitled)"
        else:
            title = "(untitled)"
        exe = _foreground_exe()
        if not is_hue and _is_hud_title(title) and exe in _HUD_EXES:
            is_hue = True
        return {
            "hwnd": int(hwnd),
            "title": title,
            "exe": exe,
            "is_hue": is_hue,
        }
    except Exception:
        return {"hwnd": 0, "title": "(unknown)", "exe": "", "is_hue": False}


def list_open_windows(limit: int = 12) -> list[tuple[int, str]]:
    """Return [(hwnd, title)] for real visible top-level windows (excluding H.U.E., cloaked, and tool windows)."""
    found = []
    own_pid = os.getpid()

    def _cb(hwnd, _lp):
        if len(found) >= limit * 3:
            return False
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            if _is_window_cloaked(hwnd):
                return True
            ex_style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
            if ex_style & _WS_EX_TOOLWINDOW:
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == own_pid:
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            if not user32.IsIconic(hwnd):
                rc = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    if (rc.right - rc.left) < 80 or (rc.bottom - rc.top) < 50:
                        return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            title = strip_invisible(buf.value)
            if title and title not in ("Program Manager", "Settings", "Windows Input Experience"):
                if _is_hud_title(title):
                    # H.U.E.'s own Edge/Chrome --app HUD is not a "user" window.
                    return True
                found.append((int(hwnd), title))
        except Exception:
            pass
        return True

    cb = _WNDENUMPROC(_cb)
    try:
        user32.EnumWindows(cb, 0)
    except Exception:
        pass
    return found[:limit]


def _force_foreground(hwnd: int) -> bool:
    """Bring hwnd to foreground reliably using AttachThreadInput (avoids stray Alt menu activation)."""
    k32 = ctypes.windll.kernel32
    cur_tid = k32.GetCurrentThreadId()
    fg_hwnd = user32.GetForegroundWindow()
    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    target_tid = user32.GetWindowThreadProcessId(hwnd, None)
    attached_fg = False
    attached_tgt = False
    try:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            attached_tgt = bool(user32.AttachThreadInput(target_tid, cur_tid, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    except Exception:
        pass
    finally:
        if attached_fg:
            try:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
            except Exception:
                pass
        if attached_tgt:
            try:
                user32.AttachThreadInput(target_tid, cur_tid, False)
            except Exception:
                pass
    time.sleep(0.28)
    now_hwnd = int(user32.GetForegroundWindow() or 0)
    if now_hwnd == hwnd:
        return True
    # Last-resort Windows unlock only if AttachThreadInput didn't switch focus (and release Alt immediately)
    _send_key_vk(_VK["alt"], up=False)
    _send_key_vk(_VK["alt"], up=True)
    time.sleep(0.03)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.28)
    return int(user32.GetForegroundWindow() or 0) == hwnd


def focus_window(title_query: str) -> str:
    """Bring an open window matching title_query to the foreground so type_text/draw_shape target it."""
    err = _check_safe(block_self_input=False)
    if err:
        return err
    q = (title_query or "").strip().lower()
    if not q:
        return "No window title provided."
    wins = list_open_windows(limit=30)
    if not wins:
        return "No other open windows found."
    # Rank matches: exact -> endswith (e.g. "- Microsoft Edge") -> substring -> word match
    scored = []
    q_words = [w for w in q.split() if len(w) >= 3]
    for hwnd, title in wins:
        tl = title.lower()
        if tl == q:
            score = 4
        elif tl.endswith(f"- {q}") or tl.endswith(f"— {q}") or tl.endswith(f" {q}"):
            score = 3
        elif q in tl:
            score = 2
        elif q_words and any(w in tl for w in q_words):
            score = 1
        else:
            continue
        scored.append((score, -len(title), hwnd, title))
    if not scored:
        names = ", ".join(t[:32] for _, t in wins[:6])
        return f"No open window matching '{title_query}'. Open: {names}"
    scored.sort(reverse=True)
    _, _, hwnd, title = scored[0]
    _force_foreground(hwnd)
    info = foreground_info()
    ok = (not info["is_hue"]) and (info["hwnd"] == hwnd or q in info["title"].lower())
    if ok:
        return f"Focused window: '{info['title']}'."
    return f"Tried focusing '{title}', active window is now '{info['title']}' ({info['exe'] or 'unknown'})."


def _check_safe(block_self_input: bool = False) -> str | None:
    if not enabled:
        return "Desktop control is OFF. Flip 'Control: OFF' -> 'Control: ON' in the header first."
    if _abort.is_set():
        _abort.clear()
        return "Desktop action aborted."
    cx, cy = cursor_pos()
    if cx <= 4 and cy <= 4:
        return "Failsafe triggered (mouse in top-left corner). Action cancelled."
    if block_self_input and is_own_window_focused():
        return "Blocked: H.U.E.'s own window is focused — refusing to type or send hotkeys into myself. Focus the target window first or use open_app."
    return None


def resolve_coords(x: float, y: float, normalized: bool = True) -> tuple[int, int]:
    """Convert normalized (0..1000) or raw pixels into clamped screen coordinates."""
    sw, sh = screen_size()
    if normalized:
        px = int(round((float(x) / 1000.0) * sw))
        py = int(round((float(y) / 1000.0) * sh))
    else:
        px = int(round(float(x)))
        py = int(round(float(y)))
    return max(0, min(sw - 1, px)), max(0, min(sh - 1, py))


def _notify_point(px: int, py: int, label: str = ""):
    if _on_point:
        try:
            _on_point(px, py, label)
        except Exception:
            pass


def _send_mouse(flags: int, data: int = 0, dx: int = 0, dy: int = 0):
    inp = _INPUT(type=INPUT_MOUSE)
    inp.u.mi = _MOUSEINPUT(dx=int(dx), dy=int(dy), mouseData=data, dwFlags=flags, time=0, dwExtraInfo=0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _move_cursor_input(px: int, py: int):
    """Move cursor via real Win32 SendInput ABSOLUTE events (works in Win11 Paint/WinUI3/WPF/games!)."""
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = max(1, int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)) or screen_size()[0])
    vh = max(1, int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)) or screen_size()[1])
    nx = int(round(((int(px) - vx) * 65535.0) / max(1, vw - 1)))
    ny = int(round(((int(py) - vy) * 65535.0) / max(1, vh - 1)))
    nx = max(0, min(65535, nx))
    ny = max(0, min(65535, ny))
    _send_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, dx=nx, dy=ny)


def _send_key_vk(vk: int, up: bool = False):
    inp = _INPUT(type=INPUT_KEYBOARD)
    inp.u.ki = _KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP if up else 0, time=0, dwExtraInfo=0)
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _send_unicode_char(ch: str):
    """Send a Unicode character as UTF-16 code units (handles surrogate pairs safely)."""
    data = ch.encode("utf-16-le")
    for i in range(0, len(data), 2):
        code = int.from_bytes(data[i:i + 2], "little")
        for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
            inp = _INPUT(type=INPUT_KEYBOARD)
            inp.u.ki = _KEYBDINPUT(wVk=0, wScan=code, dwFlags=flags, time=0, dwExtraInfo=0)
            user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def point_at(x: float, y: float, label: str = "look here", normalized: bool = True) -> str:
    """Flash the cyan highlight ring on screen without clicking (works even if Control is OFF!)."""
    px, py = resolve_coords(x, y, normalized=normalized)
    _notify_point(px, py, (label or "here")[:32])
    return f"Pointed at ({px}, {py}) [{label}]."


def move_mouse(x: float, y: float, normalized: bool = True) -> str:
    err = _check_safe()
    if err:
        return err
    px, py = resolve_coords(x, y, normalized=normalized)
    _notify_point(px, py, "move")
    _move_cursor_input(px, py)
    return f"Moved cursor to ({px}, {py})."


def click_screen(x: float, y: float, button: str = "left", double: bool = False, normalized: bool = True) -> str:
    err = _check_safe()
    if err:
        return err
    px, py = resolve_coords(x, y, normalized=normalized)
    btn = (button or "left").strip().lower()
    _notify_point(px, py, f"{'double-' if double else ''}{btn} click")
    _move_cursor_input(px, py)
    time.sleep(0.08)

    if btn == "right":
        down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif btn == "middle":
        down, up = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    clicks = 2 if double else 1
    for _ in range(clicks):
        if _abort.is_set():
            _abort.clear()
            return "Click aborted."
        _send_mouse(down)
        time.sleep(0.025)
        _send_mouse(up)
        if clicks == 2:
            time.sleep(0.06)
    return f"Clicked {btn}{' x2' if double else ''} at ({px}, {py})."


def type_text(text: str, press_enter: bool = False) -> str:
    err = _check_safe(block_self_input=True) or _keys_refused()
    if not err and str(text or "").strip().lower().startswith(("javascript:", "data:")):
        err = "Blocked: that would run code in the browser."
    if err:
        return err
    s = str(text or "")
    if not s:
        return "Nothing to type."
    if len(s) > 400:
        s = s[:400]
    for ch in s:
        if _abort.is_set():
            _abort.clear()
            return "Typing aborted."
        if ch == "\n":
            _send_key_vk(_VK["enter"], up=False)
            _send_key_vk(_VK["enter"], up=True)
        else:
            _send_unicode_char(ch)
        time.sleep(0.008)
    if press_enter:
        time.sleep(0.08)
        _send_key_vk(_VK["enter"], up=False)
        time.sleep(0.025)
        _send_key_vk(_VK["enter"], up=True)
    return f"Typed {len(s)} characters" + (" and pressed Enter." if press_enter else ".")


def press_hotkey(keys: str) -> str:
    parts = [p.strip().lower() for p in str(keys or "").replace(" ", "").split("+") if p.strip()]
    if not parts:
        return "No keys provided."
    parts = [_ALIASES.get(p, p) for p in parts]
    if _combo_blocked(parts):
        return f"Blocked unsafe system shortcut: {keys}"
    # Global OS navigation combos (win, win+s, win+d, alt+tab, ctrl+shift+esc) SHOULD work even when H.U.E. is focused!
    pset = frozenset(parts)
    is_global_os = (
        any(k in pset for k in ("win", "super", "meta"))
        or pset in (frozenset(("alt", "tab")), frozenset(("alt", "esc")), frozenset(("ctrl", "shift", "esc")))
    )
    err = _check_safe(block_self_input=not is_global_os)
    if not err and frozenset(parts) not in (frozenset(("alt", "tab")), frozenset(("alt", "f4")), frozenset(("esc",))):
        err = _keys_refused()
    if err:
        return err
    vks = []
    for p in parts:
        if p not in _VK:
            return f"Unknown key '{p}' in '{keys}'."
        vks.append(_VK[p])
    pressed = []
    try:
        for vk in vks:
            _send_key_vk(vk, up=False)
            pressed.append(vk)
            time.sleep(0.02)
    finally:
        # Always release pressed keys in reverse order so modifiers never get stuck down
        for vk in reversed(pressed):
            try:
                _send_key_vk(vk, up=True)
                time.sleep(0.015)
            except Exception:
                pass
    # Give Windows a beat to open Start/Search or switch foreground window before a follow-up type_text
    if is_global_os:
        time.sleep(0.45)
    return f"Pressed hotkey: {'+'.join(parts)}."


def scroll_screen(amount: int = -4) -> str:
    err = _check_safe()
    if err:
        return err
    # Positive = up, negative = down (120 per wheel notch)
    notches = max(-20, min(20, int(amount)))
    _send_mouse(MOUSEEVENTF_WHEEL, data=(notches * 120) & 0xFFFFFFFF)
    return f"Scrolled {'up' if notches > 0 else 'down'} {abs(notches)} notches."


def _drag_pixels(x1: int, y1: int, x2: int, y2: int, steps: int = 24, step_sleep: float = 0.010) -> bool:
    """Smooth left-button drag using real SendInput ABSOLUTE move events (works in Win11 Paint!)."""
    sw, sh = screen_size()
    x1 = max(0, min(sw - 1, int(x1)))
    y1 = max(0, min(sh - 1, int(y1)))
    x2 = max(0, min(sw - 1, int(x2)))
    y2 = max(0, min(sh - 1, int(y2)))
    n = max(4, min(100, int(steps)))
    _move_cursor_input(x1, y1)
    time.sleep(0.06)
    _send_mouse(MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.06)
    aborted = False
    try:
        for i in range(1, n + 1):
            if _abort.is_set():
                aborted = True
                break
            cx, cy = cursor_pos()
            if cx <= 4 and cy <= 4:
                aborted = True
                break
            t = i / n
            px = int(round(x1 + (x2 - x1) * t))
            py = int(round(y1 + (y2 - y1) * t))
            _move_cursor_input(px, py)
            if step_sleep > 0:
                time.sleep(step_sleep)
        time.sleep(0.04)
    finally:
        # Always release left button so mouse is never stuck down!
        _send_mouse(MOUSEEVENTF_LEFTUP)
    time.sleep(0.03)
    return not aborted


def _draw_polyline_px(points: list[tuple[int, int]], step_sleep: float = 0.008) -> bool:
    """Smooth single-stroke polyline draw via real SendInput moves (works in Win11 Paint!)."""
    if len(points) < 2:
        return True
    sw, sh = screen_size()
    pts = [(max(0, min(sw - 1, int(px))), max(0, min(sh - 1, int(py)))) for px, py in points]
    _move_cursor_input(pts[0][0], pts[0][1])
    time.sleep(0.06)
    _send_mouse(MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.06)
    aborted = False
    try:
        for px, py in pts[1:]:
            if _abort.is_set():
                aborted = True
                break
            cx, cy = cursor_pos()
            if cx <= 4 and cy <= 4:
                aborted = True
                break
            _move_cursor_input(px, py)
            if step_sleep > 0:
                time.sleep(step_sleep)
        time.sleep(0.04)
    finally:
        _send_mouse(MOUSEEVENTF_LEFTUP)
    time.sleep(0.03)
    return not aborted


def drag_mouse(x1: float, y1: float, x2: float, y2: float, steps: int = 18, normalized: bool = True) -> str:
    """Hold left mouse button and drag smoothly from (x1, y1) to (x2, y2)."""
    err = _check_safe(block_self_input=True)
    if err:
        return err
    p1 = resolve_coords(x1, y1, normalized=normalized)
    p2 = resolve_coords(x2, y2, normalized=normalized)
    _notify_point(p1[0], p1[1], "drag")
    ok = _drag_pixels(p1[0], p1[1], p2[0], p2[1], steps=steps)
    if not ok:
        return "Drag aborted."
    return f"Dragged from ({p1[0]}, {p1[1]}) to ({p2[0]}, {p2[1]})."


def _circle_pts(cx: int, cy: int, rx: int, ry: int, segs: int = 28) -> list[tuple[int, int]]:
    return [
        (int(round(cx + rx * math.cos(2 * math.pi * i / segs))),
         int(round(cy + ry * math.sin(2 * math.pi * i / segs))))
        for i in range(segs + 1)
    ]


def draw_shape(shape: str, x: float = 500, y: float = 520, size: float = 160, normalized: bool = True) -> str:
    """Draw a clean geometric shape or sketch inside the focused canvas (e.g. MS Paint).

    Shapes: line, rect/box, circle, triangle, stick_figure/boy, robot/bot.
    """
    err = _check_safe(block_self_input=True)
    if err:
        return err
    s = (shape or "").strip().lower().replace("-", "_").replace(" ", "_")
    sw, sh = screen_size()
    cx, cy = resolve_coords(x, y, normalized=normalized)
    half = max(25, int(round((max(30.0, min(400.0, float(size))) / 1000.0) * min(sw, sh))))
    _notify_point(cx, cy, f"draw {s}")

    strokes: list[list[tuple[int, int]]] = []
    if s in ("line", "h_line", "hline"):
        strokes.append([(cx - half, cy), (cx + half, cy)])
    elif s in ("v_line", "vline"):
        strokes.append([(cx, cy - half), (cx, cy + half)])
    elif s in ("rect", "rectangle", "box", "square"):
        strokes.append([
            (cx - half, cy - half),
            (cx + half, cy - half),
            (cx + half, cy + half),
            (cx - half, cy + half),
            (cx - half, cy - half),
        ])
    elif s in ("circle", "oval", "ring"):
        strokes.append(_circle_pts(cx, cy, half, half, segs=30))
    elif s == "triangle":
        strokes.append([(cx, cy - half), (cx + half, cy + half), (cx - half, cy + half), (cx, cy - half)])
    elif s in ("stick_figure", "stickfigure", "boy", "person", "human", "man"):
        hr = int(half * 0.28)
        head_y = cy - int(half * 0.72)
        neck_y = head_y + hr
        hip_y = cy + int(half * 0.25)
        arm_y = neck_y + int(half * 0.22)
        # Head, torso, arms, legs, eyes + smile
        strokes.extend([
            _circle_pts(cx, head_y, hr, hr, segs=24),
            [(cx, neck_y), (cx, hip_y)],
            [(cx - int(half * 0.52), arm_y + int(half * 0.14)), (cx, arm_y), (cx + int(half * 0.52), arm_y + int(half * 0.14))],
            [(cx - int(half * 0.42), cy + half), (cx, hip_y), (cx + int(half * 0.42), cy + half)],
            _circle_pts(cx - int(hr * 0.35), head_y - int(hr * 0.18), max(3, hr // 7), max(3, hr // 7), segs=10),
            _circle_pts(cx + int(hr * 0.35), head_y - int(hr * 0.18), max(3, hr // 7), max(3, hr // 7), segs=10),
            [(cx - int(hr * 0.38), head_y + int(hr * 0.28)), (cx, head_y + int(hr * 0.45)), (cx + int(hr * 0.38), head_y + int(hr * 0.28))],
        ])
    elif s in ("robot", "bot", "mech"):
        hw = int(half * 0.44)
        hh = int(half * 0.34)
        hy = cy - int(half * 0.58)
        bw = int(half * 0.56)
        bt = hy + hh + int(half * 0.08)
        bb = cy + int(half * 0.45)
        # Antenna, head box, eyes, mouth, torso box, arms, legs
        strokes.extend([
            [(cx, hy - hh), (cx, hy - hh - int(half * 0.24))],
            _circle_pts(cx, hy - hh - int(half * 0.29), max(5, int(half * 0.07)), max(5, int(half * 0.07)), segs=12),
            [(cx - hw, hy - hh), (cx + hw, hy - hh), (cx + hw, hy + hh), (cx - hw, hy + hh), (cx - hw, hy - hh)],
            _circle_pts(cx - int(hw * 0.42), hy - int(hh * 0.18), max(5, int(hw * 0.16)), max(5, int(hw * 0.16)), segs=12),
            _circle_pts(cx + int(hw * 0.42), hy - int(hh * 0.18), max(5, int(hw * 0.16)), max(5, int(hw * 0.16)), segs=12),
            [(cx - int(hw * 0.48), hy + int(hh * 0.42)), (cx + int(hw * 0.48), hy + int(hh * 0.42))],
            [(cx - bw, bt), (cx + bw, bt), (cx + bw, bb), (cx - bw, bb), (cx - bw, bt)],
            [(cx - bw, bt + int(half * 0.18)), (cx - bw - int(half * 0.34), bt + int(half * 0.42))],
            [(cx + bw, bt + int(half * 0.18)), (cx + bw + int(half * 0.34), bt + int(half * 0.42))],
            [(cx - int(bw * 0.45), bb), (cx - int(bw * 0.45), cy + half)],
            [(cx + int(bw * 0.45), bb), (cx + int(bw * 0.45), cy + half)],
        ])
    else:
        return f"Unknown shape '{shape}'. Use: line, rect, circle, triangle, stick_figure, robot."

    drawn = 0
    for pts in strokes:
        if not _draw_polyline_px(pts, step_sleep=0.005):
            return f"Drawing '{s}' aborted after {drawn}/{len(strokes)} strokes."
        drawn += 1
    return f"Drew '{s}' ({drawn} strokes) centered at ({cx}, {cy})."