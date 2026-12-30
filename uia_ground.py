"""Native Windows UI Automation (UIA) grounding powered by open-source `uiautomation`.

Instead of asking a small VLM to guess (x, y) pixels off a screenshot, this queries
the real Windows 11 accessibility tree for exact bounding boxes (0 MB extra VRAM,
~20-80ms lookup) across:
  1. Windows Taskbar (Start, Search, Chrome, pinned/running apps)
  2. Active foreground window (buttons, menus, inputs, tabs)
  3. Desktop icons

Falls back seamlessly to the vision grid in gui.py for custom-drawn UIs (games/Blender).
"""
import ctypes
from ctypes import wintypes
from difflib import SequenceMatcher
import os
import re
import time

try:
    import uiautomation as auto
    HAS_UIA = True
except Exception:
    auto = None
    HAS_UIA = False

user32 = ctypes.windll.user32
user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowW.restype = wintypes.HWND
user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindow.restype = wintypes.HWND
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
_GW_ENABLEDPOPUP = 6

# Friendly aliases + common typos mapped to real Windows 11 UIA control names
_ALIASES = {
    "windows button": ("start", "windows"),
    "windows": ("start", "windows"),
    "win button": ("start", "windows"),
    "win": ("start", "windows"),
    "start button": ("start",),
    "start menu": ("start",),
    "start": ("start",),
    "winsows button": ("start", "windows"),
    "winsows": ("start", "windows"),
    "search bar": ("search", "type here to search"),
    "windows search": ("search", "type here to search"),
    "chrome": ("google chrome", "chrome"),
    "chromw": ("google chrome", "chrome"),
    "google chrome": ("google chrome", "chrome"),
    "edge": ("microsoft edge", "edge"),
    "firefox": ("mozilla firefox", "firefox"),
    "file explorer": ("file explorer", "explorer"),
    "explorer": ("file explorer", "explorer"),
    "task view": ("task view",),
    "send button": ("send",),
    "send": ("send",),
}

_STOP_WORDS = {"the", "a", "an", "my", "on", "button", "btn", "bttn", "btun", "btunn", "buton", "icon", "app", "tab", "window", "logo", "key"}
_INTERACTIVE_TYPES = {
    "ButtonControl", "ListItemControl", "MenuItemControl", "TabItemControl",
    "HyperlinkControl", "EditControl", "ComboBoxControl", "CheckBoxControl",
    "RadioButtonControl", "SplitButtonControl", "TextControl", "ImageControl",
}


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())).strip()


def _candidate_queries(target: str) -> list[str]:
    low = _norm_text(target)
    if not low:
        return []
    out = [low]
    if low in _ALIASES:
        out.extend(_ALIASES[low])
    # Also catch fuzzy "windows" / "start" button typos like "windows btunn" or "win btn"
    if any(w in ("windows", "winsows", "windws", "win", "start") for w in low.split()) and len(low.split()) <= 3:
        for a in ("start", "windows"):
            if a not in out:
                out.append(a)
    # Strip filler words like "icon" / "button" / "btn" / "btunn" ("chrome icon" -> "chrome")
    core = " ".join(w for w in low.split() if w not in _STOP_WORDS).strip()
    if core and core not in out:
        out.append(core)
        if core in _ALIASES:
            out.extend(_ALIASES[core])
    # Keep order, drop duplicates
    seen = set()
    uniq = []
    for q in out:
        if q and q not in seen:
            seen.add(q)
            uniq.append(q)
    return uniq


def _score_match(name: str, queries: list[str], ctype: str, source: str) -> float:
    n = _norm_text(name)
    if not n:
        return 0.0
    best = 0.0
    for idx, q in enumerate(queries):
        q_penalty = 0.0 if idx == 0 else 0.02
        if n == q:
            best = max(best, 1.0 - q_penalty)
        elif re.search(rf"\b{re.escape(q)}\b", n):
            # Prefer shorter names ("Start" over "Start Menu Settings...")
            len_bonus = max(0.0, 0.08 * (1.0 - min(1.0, (len(n) - len(q)) / 40.0)))
            best = max(best, 0.86 + len_bonus - q_penalty)
        elif q in n and len(q) >= 3:
            best = max(best, 0.78 - q_penalty)
        else:
            # Fuzzy typo match against full name and individual words (e.g. "winsows" / "chromw")
            ratio = SequenceMatcher(None, q, n).ratio()
            if ratio >= 0.74:
                best = max(best, 0.72 * ratio + 0.16 - q_penalty)
            for word in n.split():
                if len(word) >= 3 and len(q) >= 3:
                    wratio = SequenceMatcher(None, q, word).ratio()
                    if wratio >= 0.78:
                        best = max(best, 0.72 * wratio + 0.12 - q_penalty)
    if best <= 0.0:
        return 0.0
    # Slight preference for clickable buttons/items and taskbar matches
    if ctype in ("ButtonControl", "ListItemControl", "MenuItemControl", "TabItemControl", "HyperlinkControl", "EditControl"):
        best += 0.03
    if source == "taskbar" and ctype == "ButtonControl":
        best += 0.02
    return best


def _walk_controls(root_ctrl, source: str, max_depth: int, limit: int, deadline: float, buttons_only: bool = False):
    allowed = (
        {"ButtonControl", "TabItemControl", "MenuItemControl", "EditControl", "CheckBoxControl", "ComboBoxControl"}
        if buttons_only else _INTERACTIVE_TYPES
    )
    out = []
    stack = [(root_ctrl, 0)]
    while stack and len(out) < limit and time.time() < deadline:
        ctrl, depth = stack.pop()
        if depth > max_depth:
            continue
        try:
            children = ctrl.GetChildren()
        except Exception:
            continue
        for c in reversed(children):
            if time.time() >= deadline:
                break
            try:
                ctype = c.ControlTypeName or ""
                is_off = False
                try:
                    is_off = bool(getattr(c, "IsOffscreen", False))
                except Exception:
                    is_off = False
                # Only skip adding offscreen LEAF items — still recurse into container panes for Chromium/Edge!
                if not is_off:
                    name = (c.Name or "").strip()
                    if name and ctype in allowed:
                        r = c.BoundingRectangle
                        w = int(r.right - r.left)
                        h = int(r.bottom - r.top)
                        if w >= 6 and h >= 6 and r.right > 0 and r.bottom > 0:
                            out.append((name, ctype, source, (int(r.left), int(r.top), int(r.right), int(r.bottom))))
                if depth + 1 <= max_depth and (not is_off or source == "page"):
                    stack.append((c, depth + 1))
            except Exception:
                continue
    return out


def _screen_size() -> tuple[int, int]:
    return max(1, int(user32.GetSystemMetrics(0))), max(1, int(user32.GetSystemMetrics(1)))


def find_element(target: str, max_seconds: float = 1.2, clickable_only: bool = False) -> dict | None:
    """Return best matching live Windows UIA element with exact pixel center (x, y) or None."""
    if not HAS_UIA:
        return None
    queries = _candidate_queries(target)
    if not queries:
        return None

    deadline = time.time() + max(0.3, float(max_seconds))
    candidates = []

    with auto.UIAutomationInitializerInThread():
        # 1. Taskbars (primary + secondary monitor)
        want_start = any(q in ("start", "windows") for q in queries)
        for cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            try:
                hwnd = user32.FindWindowW(cls, None)
                if hwnd:
                    tb = auto.ControlFromHandle(hwnd)
                    # Direct Windows 11 StartButton AutomationId lookup (instant & locale-proof!)
                    if want_start:
                        sb = tb.ButtonControl(searchDepth=8, AutomationId="StartButton")
                        if sb.Exists(maxSearchSeconds=0.3):
                            r = sb.BoundingRectangle
                            if (r.right - r.left) >= 6 and (r.bottom - r.top) >= 6:
                                sw, sh = _screen_size()
                                cx = max(0, min(sw - 1, (int(r.left) + int(r.right)) // 2))
                                cy = max(0, min(sh - 1, (int(r.top) + int(r.bottom)) // 2))
                                return {
                                    "name": (sb.Name or "Start").strip(),
                                    "type": "ButtonControl",
                                    "source": "taskbar",
                                    "rect": (int(r.left), int(r.top), int(r.right), int(r.bottom)),
                                    "x": cx, "y": cy,
                                    "nx": int(round((cx / sw) * 1000)),
                                    "ny": int(round((cy / sh) * 1000)),
                                    "score": 1.05,
                                }
                    candidates.extend(_walk_controls(tb, "taskbar", max_depth=8, limit=120, deadline=deadline))
            except Exception:
                pass

        # 2. Foreground window (if it's H.U.E. itself, only inspect real buttons/controls — never chat bubbles!)
        try:
            fg = user32.GetForegroundWindow()
            if fg:
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
                is_self = (int(pid.value) == os.getpid())
                win = auto.ControlFromHandle(fg)
                candidates.extend(_walk_controls(win, "window", max_depth=6, limit=160, deadline=deadline, buttons_only=is_self))
        except Exception:
            pass

        # 3. Desktop icons (Progman -> SysListView32)
        if time.time() < deadline:
            try:
                desk = user32.FindWindowW("Progman", None)
                if desk:
                    dctrl = auto.ControlFromHandle(desk)
                    candidates.extend(_walk_controls(dctrl, "desktop", max_depth=5, limit=100, deadline=deadline))
            except Exception:
                pass

    if not candidates:
        return None

    sw, sh = _screen_size()
    best = None
    best_score = 0.62  # reject weak accidental matches
    _NON_CLICKABLE_CHROME = {"TextControl", "ImageControl", "DocumentControl", "PaneControl", "GroupControl"}
    _CLICK_TYPES_PREF = {"HyperlinkControl", "ButtonControl", "ListItemControl", "MenuItemControl", "TabItemControl", "TreeItemControl"}
    for name, ctype, source, (l, t, r, b) in candidates:
        # Reject huge container panes covering the whole screen
        if (r - l) > sw * 0.85 and (b - t) > sh * 0.85:
            continue
        # When clicking by text, never accidentally click bare address-bar/chrome text labels
        if clickable_only and source == "window" and ctype in _NON_CLICKABLE_CHROME and t < 120:
            continue
        score = _score_match(name, queries, ctype, source)
        if clickable_only and ctype in _CLICK_TYPES_PREF:
            score += 0.06
        if clickable_only and source == "page":
            score += 0.04
        if score > best_score:
            cx = max(0, min(sw - 1, (l + r) // 2))
            cy = max(0, min(sh - 1, (t + b) // 2))
            best_score = score
            best = {
                "name": name,
                "type": ctype,
                "source": source,
                "rect": (l, t, r, b),
                "x": cx,
                "y": cy,
                "nx": int(round((cx / sw) * 1000)),
                "ny": int(round((cy / sh) * 1000)),
                "score": round(score, 3),
            }
    return best


def list_taskbar_names(limit: int = 30) -> list[str]:
    """Quick helper for debugging what Windows 11 exposes on the taskbar."""
    if not HAS_UIA:
        return []
    out = []
    with auto.UIAutomationInitializerInThread():
        hwnd = user32.FindWindowW("Shell_TrayWnd", None)
        if not hwnd:
            return []
        tb = auto.ControlFromHandle(hwnd)
        for name, ctype, _, _ in _walk_controls(tb, "taskbar", max_depth=8, limit=limit * 2, deadline=time.time() + 1.0):
            if name not in out:
                out.append(name)
            if len(out) >= limit:
                break
    return out


_POPUP_DISMISS_WORDS = (
    "not now", "no thanks", "no, thanks", "maybe later", "skip", "dismiss", "cancel",
    "close", "don't", "do not", "never", "later", "remind me", "continue without",
    "decline", "reject", "got it", "stay signed out", "use without", "don't sign in",
    "ask me later", "not interested", "no, continue", "skip for now",
)

# Browser chrome / bookmark names that contain "close" or "later" but are NOT modal popup dismiss buttons!
_CHROME_FALSE_POSITIVES = (
    "close tab", "close tabs", "close other tabs", "close window", "close all", "close this view",
    "close copilot", "close sidebar", "close side bar", "close edge", "close chrome",
    "close browser", "close pane", "close devtools", "close developer", "close find",
    "close panel", "close menu", "close history", "close downloads", "close favorites",
    "close collections", "skip to main", "skip to content", "skip navigation",
)


def _looks_like_popup_button(name: str, ctype: str, source: str, rect: tuple[int, int, int, int], win_rect) -> bool:
    if source not in ("popup", "window", "page"):
        return False
    if ctype.replace("Control", "") not in ("Button", "Hyperlink", "MenuItem"):
        return False
    low = (name or "").lower().strip()
    if not low or "." in low and " " not in low:
        # Skip URL/bookmark labels like "read.me.later"
        return False
    if any(fp in low for fp in _CHROME_FALSE_POSITIVES):
        return False
    if _is_titlebar_close({"source": source, "name": name, "rect": rect}, win_rect):
        return False
    return any(re.search(rf"\b{re.escape(w)}\b", low) for w in _POPUP_DISMISS_WORDS)


# Buttons that only get the agent into trouble (browser chrome noise / PWA install nudges / tab close buttons)
_SKIP_NAMES = {"system", "view site information", "minimize", "minimise", "maximize", "maximise", "restore"}
_SKIP_SUBSTRINGS = (
    "app available", "install ", "read aloud", "add this page to favorites",
    "manage extensions", "split screen", "close tab", "close this view",
    "close copilot", "close sidebar", "close side bar",
)


# Debug diagnostic updated on every snapshot_elements() call
last_diag: dict = {}


def _is_titlebar_close(el: dict, win_rect: tuple[int, int, int, int] | None) -> bool:
    """True if this 'Close' button is a window or browser-tab X button (not a popup Close!)."""
    if el.get("source") != "window":
        return False
    if el.get("name", "").strip().lower() not in ("close", "close window", "close edge", "close chrome", "close this view"):
        return False
    if not win_rect:
        return True
    _, wt, wr, _ = win_rect
    _, t, r, _ = el["rect"]
    # Skip top tab-strip / title-bar Close buttons across the full width of browsers
    return (t < wt + 64) or ((t < wt + 80) and (r > wr - 90))


def _find_document(root_ctrl, deadline: float):
    """Find the LARGEST visible web-page DocumentControl (skips hidden Edge/Chrome helper docs!)."""
    best_doc = None
    best_area = 0
    queue = [(root_ctrl, 0)]
    while queue and time.time() < deadline:
        ctrl, depth = queue.pop(0)
        try:
            children = ctrl.GetChildren()
        except Exception:
            continue
        for child in children:
            try:
                ctype = child.ControlTypeName
                if ctype == "DocumentControl":
                    r = child.BoundingRectangle
                    w, h = int(r.right - r.left), int(r.bottom - r.top)
                    is_off = bool(getattr(child, "IsOffscreen", False))
                    if not is_off and w >= 200 and h >= 150:
                        area = w * h
                        if area > best_area:
                            best_area = area
                            best_doc = child
                if depth < 10 and (ctype in ("WindowControl", "PaneControl", "GroupControl", "TabControl", "CustomControl")):
                    queue.append((child, depth + 1))
            except Exception:
                continue
    if best_doc is not None:
        return best_doc
    # Fallback to direct UIA query if BFS ran out of depth
    try:
        doc = root_ctrl.DocumentControl(searchDepth=14)
        if doc.Exists(maxSearchSeconds=max(0.15, min(0.4, deadline - time.time()))):
            return doc
    except Exception:
        pass
    return None


def _short_type(ctype: str) -> str:
    return ctype.replace("Control", "") or "UI"


def _detect_popup_hints(elements: list[dict], win_rect: tuple[int, int, int, int] | None = None) -> list[str]:
    """Flag buttons that look like real unexpected popup/modal/consent dismiss controls."""
    hints = []
    for el in elements:
        if _looks_like_popup_button(el["name"], el["type"], el["source"], el["rect"], win_rect):
            hints.append(f"[{el['id']}] {el['name']}")
    return hints[:10]


def snapshot_elements(max_elements: int = 45, max_seconds: float = 2.0) -> tuple[list[dict], list[str]]:
    """Capture a numbered Set-of-Mark list of live interactive UI controls.

    Prioritizes owned/modal popups and foreground window controls first, then deep
    browser web-page controls, avoiding H.U.E.'s own chat bubbles.
    Returns (elements, popup_hints). Each element has:
      id (1..N), name, type, source, rect (l,t,r,b), x, y, nx, ny.
    """
    if not HAS_UIA:
        return [], []

    deadline = time.time() + max(0.4, float(max_seconds))
    raw = []
    fg = 0
    is_self = False
    win_rect = None

    try:
        with auto.UIAutomationInitializerInThread():
            # 1. Foreground window + any enabled owned popup dialog FIRST
            #    (catches modal popups like Edge "Set as default browser", cookie modals, permission prompts!)
            try:
                fg = int(user32.GetForegroundWindow() or 0)
                if fg:
                    pid = wintypes.DWORD(0)
                    user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
                    is_self = (int(pid.value) == os.getpid())
                    if not is_self:
                        # H.U.E.'s Edge/Chrome --app HUD is also "self" — never index our own bubbles.
                        try:
                            import desktop as _desk
                            _n = user32.GetWindowTextLengthW(fg)
                            _buf = ctypes.create_unicode_buffer(_n + 1)
                            user32.GetWindowTextW(fg, _buf, _n + 1)
                            if _desk.is_own_hud_window(_buf.value, _desk._foreground_exe()):
                                is_self = True
                        except Exception:
                            pass
                    rc = wintypes.RECT()
                    if user32.GetWindowRect(fg, ctypes.byref(rc)):
                        win_rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                    if not is_self:  # never offer H.U.E.'s own window as something to click
                        popup_hwnd = int(user32.GetWindow(fg, _GW_ENABLEDPOPUP) or 0)
                        if popup_hwnd and popup_hwnd != fg and user32.IsWindowVisible(popup_hwnd):
                            pctrl = auto.ControlFromHandle(popup_hwnd)
                            raw.extend(_walk_controls(pctrl, "popup", max_depth=10, limit=120, deadline=min(deadline, time.time() + 0.8)))
                        win = auto.ControlFromHandle(fg)
                        # Cap browser-chrome walk at 0.8s so the web page DocumentControl ALWAYS gets time!
                        win_deadline = min(deadline, time.time() + 0.8)
                        raw.extend(_walk_controls(win, "window", max_depth=8, limit=140, deadline=win_deadline))
            except Exception:
                pass

            # 2. Links, buttons, inputs, menus on the web page (always gets >=1.2s!)
            doc_found = False
            doc_info = {}
            try:
                if fg and not is_self:
                    page_deadline = max(deadline, time.time() + 1.2)
                    doc = _find_document(auto.ControlFromHandle(fg), page_deadline)
                    if doc is not None:
                        doc_found = True
                        try:
                            dr = doc.BoundingRectangle
                            kids = doc.GetChildren()
                            dk = len(kids)
                            doc_info = {
                                "doc_name": (doc.Name or "")[:36],
                                "doc_rect": (int(dr.left), int(dr.top), int(dr.right), int(dr.bottom)),
                                "doc_kids": dk,
                            }
                            if dk > 0:
                                k0 = kids[0]
                                kr = k0.BoundingRectangle
                                doc_info["kid0"] = (k0.ControlTypeName, (k0.Name or "")[:24], (int(kr.left), int(kr.top), int(kr.right), int(kr.bottom)), bool(getattr(k0, "IsOffscreen", False)))
                        except Exception as de:
                            doc_info = {"doc_err": str(de)[:40]}
                        # Walk via DFS first
                        raw.extend(_walk_controls(doc, "page", max_depth=30, limit=240, deadline=page_deadline))
                        # Chromium/Edge fallback: query raw UIA descendants via FindAll if DFS saw 0 page controls
                        if sum(1 for r in raw if r[2] == "page") == 0 and hasattr(auto, "uia"):
                            try:
                                uia_el = doc.Element
                                cond = auto.uia.CreateTrueCondition()
                                arr = uia_el.FindAll(auto.TreeScope.Descendants, cond)
                                added = 0
                                for i in range(min(arr.Length, 260)):
                                    if time.time() >= page_deadline or added >= 80:
                                        break
                                    sub = auto.Control.CreateControlFromElement(arr.GetElement(i))
                                    st = sub.ControlTypeName or ""
                                    if st not in _INTERACTIVE_TYPES:
                                        continue
                                    sn = (sub.Name or "").strip()
                                    if not sn:
                                        continue
                                    if getattr(sub, "IsOffscreen", False):
                                        continue
                                    sr = sub.BoundingRectangle
                                    if (sr.right - sr.left) >= 6 and (sr.bottom - sr.top) >= 6:
                                        raw.append((sn, st, "page", (int(sr.left), int(sr.top), int(sr.right), int(sr.bottom))))
                                        added += 1
                                doc_info["findall_added"] = added
                            except Exception as fe:
                                doc_info["findall_err"] = str(fe)[:40]
            except Exception:
                pass
            last_diag.clear()
            last_diag.update({
                "fg": fg,
                "is_self": is_self,
                "doc_found": doc_found,
                "raw_popup": sum(1 for r in raw if r[2] == "popup"),
                "raw_window": sum(1 for r in raw if r[2] == "window"),
                "raw_page": sum(1 for r in raw if r[2] == "page"),
                **doc_info,
            })
    except Exception:
        return [], []

    sw, sh = _screen_size()
    # Deduplicate overlapping/duplicate entries & prioritize actionable types
    priority = {
        "ButtonControl": 0, "EditControl": 1, "HyperlinkControl": 2,
        "MenuItemControl": 3, "TabItemControl": 4, "ComboBoxControl": 5,
        "CheckBoxControl": 6, "RadioButtonControl": 7, "ListItemControl": 8,
        "SplitButtonControl": 9, "TextControl": 10, "ImageControl": 11,
    }
    def _usable(r):
        l, t, rgt, btm = r[3]
        low = r[0].strip().lower()
        if low in _SKIP_NAMES or (r[2] == "window" and any(s in low for s in _SKIP_SUBSTRINGS)):
            return False
        if _is_titlebar_close({"source": r[2], "name": r[0], "rect": r[3]}, win_rect):
            return False
        return 0 <= (t + btm) // 2 < sh and 0 <= (l + rgt) // 2 < sw

    raw_popup = sorted((r for r in raw if r[2] == "popup" and _usable(r)), key=lambda r: priority.get(r[1], 12))
    raw_window = sorted((r for r in raw if r[2] == "window" and _usable(r)), key=lambda r: priority.get(r[1], 12))
    # Page items in reading order, so "first result" means the first one listed
    page_types = (
        "HyperlinkControl", "ButtonControl", "EditControl", "ComboBoxControl",
        "MenuItemControl", "TabItemControl", "CheckBoxControl", "RadioButtonControl", "ListItemControl",
    )
    raw_page = sorted((r for r in raw if r[2] == "page" and r[1] in page_types and _usable(r)),
                      key=lambda r: (r[3][1], r[3][0]))

    # Keep REAL popup/dismiss buttons guaranteed a seat (ignore browser chrome like "Close tab" / bookmarks!)
    dismiss_window = [
        r for r in raw_window
        if _looks_like_popup_button(r[0], r[1], r[2], r[3], win_rect)
    ]
    other_window = [r for r in raw_window if r not in dismiss_window]
    # Order: explicit popup dialogs -> popup-like window buttons -> web page items -> remaining window controls
    combined = (
        raw_popup[:14]
        + dismiss_window[:8]
        + raw_page[:24]
        + other_window[:max(14, max_elements)]
    )
    seen_pos = set()
    elements = []
    for name, ctype, source, (l, t, r, b) in combined:
        if len(elements) >= max_elements:
            break
        w, h = r - l, b - t
        if w > sw * 0.88 and h > sh * 0.88:
            continue
        if w < 10 or h < 10:
            continue
        cx = max(0, min(sw - 1, (l + r) // 2))
        cy = max(0, min(sh - 1, (t + b) // 2))
        pos_key = (cx // 16, cy // 16)
        if pos_key in seen_pos:
            continue
        seen_pos.add(pos_key)
        elements.append({
            "id": len(elements) + 1,
            "name": name[:48],
            "type": _short_type(ctype),
            "source": source,
            "rect": (l, t, r, b),
            "x": cx,
            "y": cy,
            "nx": int(round((cx / sw) * 1000)),
            "ny": int(round((cy / sh) * 1000)),
        })

    return elements, _detect_popup_hints(elements, win_rect=win_rect)


_SCREEN_JUNK = {
    "system", "minimize", "maximize", "restore", "close", "title bar", "window", "pane",
    "vertical scroll bar", "horizontal scroll bar", "scroll bar", "text editor", "document",
}

user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int


def _clean_screen_lines(lines, max_chars: int = 3500) -> str:
    out, seen = [], set()
    total = 0
    for ln in lines:
        s = re.sub(r"[ \t\u00a0]+", " ", re.sub(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff\ufffc]", "", str(ln or ""))).strip()
        if not s or s.lower() in _SCREEN_JUNK:
            continue
        key = s.lower()
        if key in seen:
            continue
        # skip a line that is just a prefix duplicate of the previous line (nested UIA names)
        if out and (key == out[-1].lower() or out[-1].lower().startswith(key + " ") or key.startswith(out[-1].lower() + " ")):
            if len(s) > len(out[-1]):
                total += len(s) - len(out[-1])
                out[-1] = s
            continue
        seen.add(key)
        if total + len(s) + 1 > max_chars:
            room = max(0, max_chars - total)
            if room > 20:
                out.append(s[:room])
            break
        out.append(s)
        total += len(s) + 1
    return "\n".join(out)


def read_foreground_text(max_chars: int = 3500, max_seconds: float = 0.9) -> str:
    """Read visible text of the focused window via UIA (TextPattern / ValuePattern / control names).

    Works great for Notepad, Word, browsers, WinUI apps and most Electron apps.
    Custom-drawn apps (Telegram desktop, games) may return little — fall back to OCR/vision there.
    """
    if not HAS_UIA:
        return ""
    deadline = time.time() + max(0.35, float(max_seconds))
    lines: list[str] = []
    try:
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return ""

        def _try_doc_text(ctrl, limit: int = 3500) -> str:
            try:
                tp = ctrl.GetPattern(auto.PatternId.TextPattern)
                if tp is not None:
                    txt = tp.DocumentRange.GetText(limit)
                    if txt and txt.strip():
                        return txt
            except Exception:
                pass
            return ""

        def _try_value(ctrl) -> str:
            try:
                vp = ctrl.GetPattern(auto.PatternId.ValuePattern)
                if vp is not None and vp.Value:
                    return str(vp.Value)
            except Exception:
                pass
            return ""

        with auto.UIAutomationInitializerInThread():
            root = auto.ControlFromHandle(hwnd)
            doc_text = _try_doc_text(root, max_chars)
            if not doc_text:
                # Chromium/Edge expose the page text on a descendant DocumentControl
                try:
                    fg = int(user32.GetForegroundWindow() or 0)
                    doc = _find_document(root, min(deadline + 0.4, time.time() + 0.9)) if fg else None
                    if doc is not None:
                        doc_text = _try_doc_text(doc, max_chars)
                except Exception:
                    pass
            if doc_text and len(doc_text.strip()) >= 25:
                return _clean_screen_lines(doc_text.splitlines(), max_chars=max_chars)

            # General walk: edits/values/names in reading (DFS) order
            stack = [(root, 0)]
            visited = 0
            while stack and time.time() < deadline and visited < 450:
                ctrl, depth = stack.pop()
                visited += 1
                try:
                    ct = ctrl.ControlTypeName or ""
                except Exception:
                    continue
                if depth > 0:
                    off = False
                    try:
                        off = bool(getattr(ctrl, "IsOffscreen", False))
                    except Exception:
                        off = False
                    if not off:
                        if ct in ("EditControl", "DocumentControl", "ComboBoxControl"):
                            val = _try_value(ctrl)
                            if val:
                                lines.extend(val.splitlines())
                            elif ct == "DocumentControl":
                                t = _try_doc_text(ctrl, max_chars)
                                if t:
                                    lines.extend(t.splitlines())
                        if ct in ("TextControl", "ListItemControl", "DataItemControl", "TreeItemControl",
                                  "HyperlinkControl", "MenuItemControl", "TabItemControl", "ButtonControl",
                                  "CheckBoxControl", "RadioButtonControl", "GroupControl", "PaneControl",
                                  "CustomControl", "HeaderControl", "HeaderItemControl", "ImageControl"):
                            try:
                                nm = (ctrl.Name or "").strip()
                            except Exception:
                                nm = ""
                            if nm and len(nm) >= 2 or (nm and ct in ("TextControl", "ButtonControl", "CheckBoxControl", "TabItemControl", "RadioButtonControl")):
                                lines.append(nm)
                if depth < 12:
                    try:
                        kids = ctrl.GetChildren()
                    except Exception:
                        kids = []
                    for k in reversed(kids):
                        stack.append((k, depth + 1))
    except Exception:
        return ""
    return _clean_screen_lines(lines, max_chars=max_chars)


def click_text(target: str, double: bool = False, button: str = "left", max_seconds: float = 1.4) -> str:
    """Click a real UI control by name via Windows UIA (exact pixel center, no VLM guess)."""
    import desktop
    if not HAS_UIA:
        return f"UIA unavailable — can't click_text('{target}')."
    hit = find_element(target, max_seconds=max_seconds, clickable_only=True)
    if hit is None:
        hit = find_element(target, max_seconds=max_seconds, clickable_only=False)
    if hit is None:
        return f"No clickable UIA control matching '{target}' was found. Take a screenshot and use click_screen/click_on instead."
    res = desktop.click_screen(hit["x"], hit["y"], button=button or "left", double=bool(double), normalized=False)
    return f"Clicked '{hit['name'][:40]}' ({hit['type']}/{hit['source']}) at ({hit['x']},{hit['y']}). {res}"


def format_elements_table(elements: list[dict], limit: int = 35) -> str:
    if not elements:
        return "(no UIA controls detected)"
    lines = []
    for el in elements[:limit]:
        lines.append(f"[{el['id']}] {el['type']} \"{el['name']}\" ({el['source']})")
    return "\n".join(lines)