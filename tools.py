"""Offline local tool-calling engine for H.U.E. (native Ollama tools).

Zero extra pip dependencies:
- Open apps (auto-locates Blender, Explorer, Notepad, Calc, VS Code, Terminal, etc.)
- Real background timers & reminders (speaks aloud when they fire!)
- Live PC stats (CPU %, RAM, GPU name/VRAM/util/temp via nvidia-smi, disk free)
- Media & volume control (Windows virtual key events)
- Clipboard read/write
- Local markdown notes (auto-indexed by rag.py)
- Local RAG file search & safe read inside indexed folders
- Live screen vision trigger (look_at_screen)
"""
import ctypes
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time

import art_gen
import browser_ctl
import desktop
import mcp_client
import pc_skills
import rag
import uia_ground
import watchers
import web

# Windows virtual-key codes for media & volume control
_VK = {
    "mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "next": 0xB0,
    "prev": 0xB1,
    "stop": 0xB2,
    "play_pause": 0xB3,
}

# Callbacks injected by gui.py / main.py
_on_timer_done = None     # fn(label: str)
_get_clipboard = None     # fn() -> str
_set_clipboard = None     # fn(text: str)
_on_watchers_changed = None  # fn()
_confirm_shell = None         # fn(command, reason) -> bool

_timers = {}
_timer_lock = threading.Lock()
_next_timer_id = 1
_prev_cpu = None


def register_callbacks(on_timer_done=None, get_clipboard=None, set_clipboard=None, on_watchers_changed=None, confirm_shell=None):
    global _on_timer_done, _get_clipboard, _set_clipboard, _on_watchers_changed, _confirm_shell
    if on_timer_done:
        _on_timer_done = on_timer_done
    if get_clipboard:
        _get_clipboard = get_clipboard
    if set_clipboard:
        _set_clipboard = set_clipboard
    if on_watchers_changed:
        _on_watchers_changed = on_watchers_changed
    if confirm_shell:
        _confirm_shell = confirm_shell


def set_drafter(fn):
    """Inject the LLM text drafter used by write_document (wired in gui.py)."""
    pc_skills.set_drafter(fn)


def _find_blender() -> str | None:
    on_path = shutil.which("blender")
    if on_path:
        return on_path
    candidates = sorted(
        glob.glob(r"C:\Program Files\Blender Foundation\Blender *\blender.exe"),
        reverse=True,
    )
    return candidates[0] if candidates else None


def _find_app_path(exe_name: str, extra_paths: tuple[str, ...] = ()) -> str | None:
    on_path = shutil.which(exe_name)
    if on_path:
        return on_path
    # Check Windows 11 Store app execution aliases (mspaint.exe, wt.exe, notepad.exe, etc.)
    win_apps = os.path.expandvars(rf"%LOCALAPPDATA%\Microsoft\WindowsApps\{exe_name}")
    if os.path.exists(win_apps):
        return win_apps
    for p in extra_paths:
        expanded = os.path.expandvars(p)
        if os.path.isfile(expanded):
            return expanded
    # Check Windows App Paths registry (handles Chrome, Edge, Firefox, Discord, etc.)
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}") as k:
                    val, _ = winreg.QueryValueEx(k, None)
                    if val and os.path.isfile(val.strip('"')):
                        return val.strip('"')
            except OSError:
                continue
    except Exception:
        pass
    return None


def browser_search(query: str, browser: str = "") -> str:
    """Open a search results page in the named browser (or the default one). No clicking needed."""
    from urllib.parse import quote_plus
    query = (query or "").strip()
    if not query:
        return "Nothing to search for."
    url = "https://www.google.com/search?q=" + quote_plus(query)
    want = (browser or "").lower()
    for key, exe_name, folder, label in (
        ("edge", "msedge.exe", r"Microsoft\Edge\Application", "Edge"),
        ("chrome", "chrome.exe", r"Google\Chrome\Application", "Chrome"),
        ("firefox", "firefox.exe", "Mozilla Firefox", "Firefox"),
    ):
        if key not in want:
            continue
        exe = _find_app_path(exe_name, tuple(
            rf"%{root}%\{folder}\{exe_name}" for root in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")))
        if not exe:
            return f"Couldn't find {label} installed on this PC."
        subprocess.Popen([exe, url])
        return f"Searched for {query} in {label}."
    os.startfile(url)
    return f"Searched for {query} in your default browser."


def open_app(app_name: str) -> str:
    name = (app_name or "").strip().lower()
    if not name:
        return "No app name provided."

    flags = getattr(subprocess, "DETACHED_PROCESS", 0)
    if "blender" in name:
        exe = _find_blender()
        if not exe:
            return "Couldn't find blender.exe installed."
        subprocess.Popen([exe], creationflags=flags)
        return f"Opened Blender ({os.path.basename(os.path.dirname(exe))})."

    exe_apps = {
        ("chrome", "google chrome", "browser"): (
            "chrome.exe",
            (
                r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
                r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
            ),
            "Chrome",
        ),
        ("edge", "microsoft edge"): (
            "msedge.exe",
            (
                r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
                r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
            ),
            "Edge",
        ),
        ("firefox", "mozilla"): (
            "firefox.exe",
            (
                r"%ProgramFiles%\Mozilla Firefox\firefox.exe",
                r"%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe",
            ),
            "Firefox",
        ),
        ("discord",): ("Discord.exe", (r"%LOCALAPPDATA%\Discord\Update.exe",), "Discord"),
        ("spotify",): ("Spotify.exe", (r"%APPDATA%\Spotify\Spotify.exe",), "Spotify"),
        ("steam",): ("steam.exe", (r"%ProgramFiles(x86)%\Steam\steam.exe",), "Steam"),
        ("telegram",): (
            "Telegram.exe",
            (
                r"%APPDATA%\Telegram Desktop\Telegram.exe",
                r"%LOCALAPPDATA%\Telegram Desktop\Telegram.exe",
                r"%ProgramFiles%\Telegram Desktop\Telegram.exe",
                r"%ProgramFiles(x86)%\Telegram Desktop\Telegram.exe",
            ),
            "Telegram",
        ),
        ("word", "microsoft word", "winword"): (
            "WINWORD.EXE",
            (
                r"%ProgramFiles%\Microsoft Office\root\Office16\WINWORD.EXE",
                r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\WINWORD.EXE",
                r"%ProgramFiles%\Microsoft Office\Office16\WINWORD.EXE",
            ),
            "Word",
        ),
        ("excel", "microsoft excel"): (
            "EXCEL.EXE",
            (
                r"%ProgramFiles%\Microsoft Office\root\Office16\EXCEL.EXE",
                r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\EXCEL.EXE",
            ),
            "Excel",
        ),
        ("powerpoint", "microsoft powerpoint"): (
            "POWERPNT.EXE",
            (
                r"%ProgramFiles%\Microsoft Office\root\Office16\POWERPNT.EXE",
                r"%ProgramFiles(x86)%\Microsoft Office\root\Office16\POWERPNT.EXE",
            ),
            "PowerPoint",
        ),
        ("vs code", "vscode", "visual studio code"): (
            "Code.exe",
            (
                r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe",
                r"%ProgramFiles%\Microsoft VS Code\Code.exe",
            ),
            "VS Code",
        ),
    }
    for aliases, (exe_name, paths, label) in exe_apps.items():
        if any(a in name for a in aliases):
            exe = _find_app_path(exe_name, paths)
            if exe:
                try:
                    if label == "Discord" and exe.lower().endswith("update.exe"):
                        cmd = [exe, "--processStart", "Discord.exe"]
                    elif label in ("Chrome", "Edge"):
                        # Official Chromium flag so Windows UIA exposes webpage buttons, inputs, and text
                        cmd = [exe, "--force-renderer-accessibility"]
                    else:
                        cmd = [exe]
                    subprocess.Popen(cmd, creationflags=flags)
                    return f"Opened {label}."
                except Exception as e:
                    return f"Failed to open {label}: {e}"
            return f"Couldn't find {label} installed on this PC."

    paint_exe = _find_app_path("mspaint.exe")
    notepad_exe = _find_app_path("notepad.exe") or "notepad.exe"
    calc_exe = _find_app_path("calc.exe") or "calc.exe"
    mapping = {
        "notepad": [notepad_exe],
        "calc": [calc_exe],
        "calculator": [calc_exe],
        "explorer": ["explorer.exe"],
        "files": ["explorer.exe"],
        "ms paint": [paint_exe] if paint_exe else None,
        "mspaint": [paint_exe] if paint_exe else None,
        "paint": [paint_exe] if paint_exe else None,
        "notes": ["explorer.exe", rag.NOTES_DIR],
    }

    for key, cmd in mapping.items():
        if key in name:
            if cmd is None:
                return f"{key} isn't installed or on PATH."
            try:
                subprocess.Popen(cmd, creationflags=flags)
                return f"Opened {key}."
            except OSError:
                # Fallback for Windows 11 Store execution aliases
                try:
                    os.startfile(cmd[0])
                    return f"Opened {key}."
                except Exception as e:
                    return f"Failed to open {key}: {e}"
            except Exception as e:
                return f"Failed to open {key}: {e}"

    settings_pages = {
        "settings": "ms-settings:", "windows settings": "ms-settings:",
        "bluetooth": "ms-settings:bluetooth", "wifi": "ms-settings:network-wifi",
        "wi-fi": "ms-settings:network-wifi", "display": "ms-settings:display",
        "sound": "ms-settings:sound", "volume": "ms-settings:sound",
        "power": "ms-settings:powersleep", "battery": "ms-settings:batterysaver",
        "storage": "ms-settings:storagesense", "apps": "ms-settings:appsfeatures",
        "updates": "ms-settings:windowsupdate", "windows update": "ms-settings:windowsupdate",
        "network": "ms-settings:network", "about": "ms-settings:about",
        "personalization": "ms-settings:personalization", "background": "ms-settings:personalization-background",
    }
    if name in settings_pages:
        target = settings_pages[name]
        os.startfile(target)
        return f"Opened Windows Settings ({target})."
    if name.startswith("ms-settings:"):
        os.startfile(name)
        return "Opened Windows Settings."

    if name.startswith(("http://", "https://")):
        os.startfile(name)
        return f"Opened {name} in your browser."

    # Last resort: resolve any installed app from the Start Menu shortcuts
    try:
        label = pc_skills.open_installed_app(name)
        if label:
            return f"Opened {label}."
    except Exception:
        pass

    return f"I don't have '{app_name}' configured in my safe launcher."


def set_timer(seconds: int, label: str = "Timer") -> str:
    global _next_timer_id
    try:
        secs = int(float(seconds))
    except (TypeError, ValueError):
        return "Invalid timer duration."
    if secs < 1 or secs > 86400:
        return "Timer must be between 1 second and 24 hours."
    label = (label or "Timer").strip()[:80]

    with _timer_lock:
        tid = _next_timer_id
        _next_timer_id += 1
        ends_at = time.time() + secs

        def _fire():
            with _timer_lock:
                _timers.pop(tid, None)
            if _on_timer_done:
                try:
                    _on_timer_done(label)
                except Exception:
                    pass

        t = threading.Timer(secs, _fire)
        t.daemon = True
        _timers[tid] = {"id": tid, "label": label, "ends_at": ends_at, "timer": t}
        t.start()

    if secs >= 60:
        m, s = divmod(secs, 60)
        nice = f"{m}m {s}s" if s else f"{m}m"
    else:
        nice = f"{secs}s"
    return f"Timer #{tid} set for {nice}: {label}."


def set_alarm(clock_time: str, label: str = "Alarm") -> str:
    """Set an exact one-shot alarm for a clock time like '4:30pm', '07:15', or '18:00'."""
    import datetime as _dt
    s = str(clock_time or "").strip().lower()
    m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        return "Give a valid clock time like '7:30am', '16:30', or '5pm'."
    hh = int(m.group(1))
    mm = int(m.group(2) or 0)
    ampm = m.group(3)
    if ampm == "pm" and hh < 12:
        hh += 12
    elif ampm == "am" and hh == 12:
        hh = 0
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return f"Invalid alarm time: '{clock_time}'."
    now = _dt.datetime.now()
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += _dt.timedelta(days=1)
    secs = max(1, int((target - now).total_seconds()))
    nice_time = target.strftime("%I:%M %p").lstrip("0")
    day_note = "tomorrow" if target.date() > now.date() else "today"
    res = set_timer(secs, f"Alarm {nice_time}: {(label or 'Alarm').strip()}")
    return f"Alarm set for {nice_time} ({day_note}). {res}"


def list_timers() -> str:
    with _timer_lock:
        if not _timers:
            return "No active timers."
        now = time.time()
        items = []
        for tid, info in sorted(_timers.items()):
            left = max(0, int(info["ends_at"] - now))
            m, s = divmod(left, 60)
            items.append(f"#{tid}: {info['label']} ({m}m {s}s left)")
        return "; ".join(items)


def cancel_timer(timer_id: int) -> str:
    try:
        tid = int(timer_id)
    except (TypeError, ValueError):
        return "Invalid timer id."
    with _timer_lock:
        info = _timers.pop(tid, None)
    if not info:
        return f"No timer #{tid} found."
    info["timer"].cancel()
    return f"Cancelled timer #{tid} ({info['label']})."


def cancel_all_timers():
    with _timer_lock:
        for info in _timers.values():
            info["timer"].cancel()
        _timers.clear()


def _cpu_percent() -> float | None:
    """Measure Windows CPU % via GetSystemTimes delta (zero extra packages)."""
    global _prev_cpu

    class FILETIME(ctypes.Structure):
        _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]

    def _val(ft):
        return (ft.hi << 32) | ft.lo

    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        return None
    cur = (_val(idle), _val(kernel), _val(user))
    if _prev_cpu is None:
        _prev_cpu = cur
        time.sleep(0.12)
        ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
        cur = (_val(idle), _val(kernel), _val(user))
    d_idle = cur[0] - _prev_cpu[0]
    d_total = (cur[1] - _prev_cpu[1]) + (cur[2] - _prev_cpu[2])
    _prev_cpu = cur
    if d_total <= 0:
        return 0.0
    return max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))


def _ram_stats() -> str:
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    ms = MEMORYSTATUSEX()
    ms.dwLength = ctypes.sizeof(ms)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
    total_gb = ms.ullTotalPhys / (1024 ** 3)
    used_gb = (ms.ullTotalPhys - ms.ullAvailPhys) / (1024 ** 3)
    return f"RAM {used_gb:.1f}/{total_gb:.1f} GB ({ms.dwMemoryLoad}%)"


def get_pc_stats() -> str:
    parts = []
    cpu = _cpu_percent()
    if cpu is not None:
        parts.append(f"CPU {cpu:.0f}%")
    parts.append(_ram_stats())

    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            text=True,
            timeout=4,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip()
        if out:
            gname, mu, mt, util, temp = [x.strip() for x in out.split(",")[:5]]
            parts.append(f"GPU {gname}: {util}% load, {temp}C, VRAM {mu}/{mt} MiB")
    except Exception:
        parts.append("GPU stats unavailable")

    try:
        du = shutil.disk_usage("C:\\")
        parts.append(f"Disk C: {du.free / (1024 ** 3):.0f} GB free / {du.total / (1024 ** 3):.0f} GB")
    except Exception:
        pass

    return " | ".join(parts)


def media_control(action: str, steps: int = 3) -> str:
    act = (action or "").strip().lower().replace("-", "_").replace(" ", "_")
    if act not in _VK:
        return f"Unknown media action '{action}'. Use: {', '.join(_VK)}."
    code = _VK[act]
    count = max(1, min(15, int(steps))) if act in ("volume_up", "volume_down") else 1
    for _ in range(count):
        ctypes.windll.user32.keybd_event(code, 0, 0, 0)
        ctypes.windll.user32.keybd_event(code, 0, 2, 0)  # KEYEVENTF_KEYUP
    return f"Media action done: {act}" + (f" x{count}" if count > 1 else "") + "."


def read_clipboard() -> str:
    if _get_clipboard:
        try:
            txt = _get_clipboard()
            if txt:
                return txt[:2000]
        except Exception:
            pass
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return out.strip()[:2000] or "(clipboard is empty)"
    except Exception as e:
        return f"Couldn't read clipboard: {e}"


def write_clipboard(text: str) -> str:
    txt = str(text or "")
    if _set_clipboard:
        try:
            _set_clipboard(txt)
            return "Copied to clipboard."
        except Exception:
            pass
    return "Clipboard write unavailable."


def _note_path(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_\- ]+", "", (title or "note").strip()).strip().replace(" ", "_")
    if not slug:
        slug = "note"
    return os.path.join(rag.NOTES_DIR, f"{slug}.md")


def save_note(title: str, content: str, append: bool = False) -> str:
    os.makedirs(rag.NOTES_DIR, exist_ok=True)
    path = _note_path(title)
    mode = "a" if append and os.path.exists(path) else "w"
    prefix = "\n\n" if mode == "a" else f"# {title.strip()}\n\n"
    with open(path, mode, encoding="utf-8") as f:
        f.write(prefix + (content or "").strip() + "\n")
    rag.index_file(path)
    return f"{'Appended to' if mode == 'a' else 'Saved'} note '{os.path.basename(path)}'."


def read_note(title: str) -> str:
    path = _note_path(title)
    if not os.path.exists(path):
        # Fallback: search by filename substring
        low = (title or "").lower()
        for fn in os.listdir(rag.NOTES_DIR):
            if low in fn.lower():
                path = os.path.join(rag.NOTES_DIR, fn)
                break
    if not os.path.exists(path):
        return f"No note matching '{title}'."
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()[:2500]


def list_notes() -> str:
    os.makedirs(rag.NOTES_DIR, exist_ok=True)
    files = sorted(f for f in os.listdir(rag.NOTES_DIR) if os.path.isfile(os.path.join(rag.NOTES_DIR, f)))
    return "Notes: " + ", ".join(files) if files else "No notes saved yet."


def search_files(query: str) -> str:
    hits = rag.search(query, limit=5)
    if not hits:
        return f"No matches in indexed files/notes for '{query}'."
    lines = [f"[{h['file']}] {h['excerpt']}" for h in hits]
    return "\n---\n".join(lines)


def read_file_snippet(path: str, start_line: int = 1, max_lines: int = 60) -> str:
    full = os.path.abspath(path or "")
    if not rag.is_allowed_path(full):
        return "Blocked: that file isn't inside an indexed folder (add its folder in Docs)."
    if not os.path.isfile(full):
        return f"File not found: {full}"
    try:
        s = max(1, int(start_line))
        n = max(1, min(200, int(max_lines)))
        with open(full, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()[s - 1:s - 1 + n]
        return "".join(f"{s + i}: {ln}" for i, ln in enumerate(lines))[:3000]
    except Exception as e:
        return f"Failed to read file: {e}"


TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "open_app",
        "description": "Open any installed app, Desktop/Start Menu shortcut, URL, Windows Settings page (e.g. 'bluetooth', 'wifi', 'display'), or Steam game by its EXACT game name (e.g. 'Counter-Strike 2', 'Aimlabs' — NEVER pass 'Steam' when launching a specific game).",
        "parameters": {"type": "object", "properties": {"app_name": {"type": "string"}}, "required": ["app_name"]},
    }},
    {"type": "function", "function": {
        "name": "list_games",
        "description": "List installed Steam games on this PC so you can pick and launch one with open_app.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "set_timer",
        "description": "Start a countdown timer/reminder in seconds.",
        "parameters": {"type": "object", "properties": {"seconds": {"type": "integer"}, "label": {"type": "string"}}, "required": ["seconds"]},
    }},
    {"type": "function", "function": {
        "name": "set_alarm",
        "description": "Set a real alarm with chime & voice for a clock time (e.g. '7:30am', '16:45', '5pm').",
        "parameters": {"type": "object", "properties": {"clock_time": {"type": "string"}, "label": {"type": "string"}}, "required": ["clock_time"]},
    }},
    {"type": "function", "function": {
        "name": "list_timers",
        "description": "List running timers.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "cancel_timer",
        "description": "Cancel timer by id.",
        "parameters": {"type": "object", "properties": {"timer_id": {"type": "integer"}}, "required": ["timer_id"]},
    }},
    {"type": "function", "function": {
        "name": "get_pc_stats",
        "description": "Get live CPU, RAM, GPU VRAM/load/temp, and disk free.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "media_control",
        "description": "Control media/volume.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["play_pause", "next", "prev", "stop", "mute", "volume_up", "volume_down"]},
            "steps": {"type": "integer"},
        }, "required": ["action"]},
    }},
    {"type": "function", "function": {
        "name": "read_clipboard",
        "description": "Read clipboard text.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "save_note",
        "description": "Save/append local markdown note.",
        "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "content": {"type": "string"}, "append": {"type": "boolean"}}, "required": ["title", "content"]},
    }},
    {"type": "function", "function": {
        "name": "read_note",
        "description": "Read local note by title.",
        "parameters": {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]},
    }},
    {"type": "function", "function": {
        "name": "list_notes",
        "description": "List saved notes.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "search_files",
        "description": "Search indexed local notes/docs/code.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    }},
    {"type": "function", "function": {
        "name": "look_at_screen",
        "description": "Screenshot primary screen to inspect it.",
        "parameters": {"type": "object", "properties": {"question": {"type": "string"}}},
    }},
    {"type": "function", "function": {
        "name": "look_at_webcam",
        "description": "Take a webcam snapshot to see the user or physical objects around them.",
        "parameters": {"type": "object", "properties": {"question": {"type": "string"}}},
    }},
    {"type": "function", "function": {
        "name": "make_drawing",
        "description": "Generate an offline vector PNG and open in MS Paint. ONLY supports: robot, synthwave/sunset, castle, cat, space/rocket, or abstract/geometric. Never call for other subjects (like animals/people).",
        "parameters": {"type": "object", "properties": {
            "prompt": {"type": "string"},
            "open_in_paint": {"type": "boolean"},
        }, "required": ["prompt"]},
    }},
    {"type": "function", "function": {
        "name": "browser_search",
        "description": "Open Google search results for a query in a chosen desktop browser (firefox, chrome, edge, or default). Use when the user asks to open a browser and search for something.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string"},
            "browser": {"type": "string", "enum": ["", "firefox", "chrome", "edge"]},
        }, "required": ["query"]},
    }},
    {"type": "function", "function": {
        "name": "browser_open",
        "description": "Open a URL or search query in H.U.E.'s Playwright-controlled Chrome/Edge browser and return numbered DOM element refs ([e1], [e2]...) + page text in ~50ms. Zero pixel guessing!",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "URL (e.g. '192.168.1.1', 'chatgpt.com') or search words"},
            "browser": {"type": "string", "enum": ["", "chrome", "edge"]},
        }, "required": ["url"]},
    }},
    {"type": "function", "function": {
        "name": "browser_snapshot",
        "description": "Read the current Playwright browser tab's URL, title, numbered DOM refs ([e1]..[e40]), and visible text.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "browser_click",
        "description": "Click a DOM element in Playwright browser by ref (e.g. 'e3') or visible text. Instant and exact!",
        "parameters": {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    }},
    {"type": "function", "function": {
        "name": "browser_type",
        "description": "Type text into an input/textbox in Playwright browser by ref (e.g. 'e2') or placeholder, optionally pressing Enter.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"},
            "target": {"type": "string"},
            "press_enter": {"type": "boolean"},
        }, "required": ["text"]},
    }},
    {"type": "function", "function": {
        "name": "browser_read",
        "description": "Extract clean visible text from the current Playwright browser page (great for reading articles or AI replies).",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "set_volume",
        "description": "Set/change system volume. Give percent (0-100), or delta (+10/-10), or mute (true/false).",
        "parameters": {"type": "object", "properties": {
            "percent": {"type": "number"}, "delta": {"type": "number"}, "mute": {"type": "boolean"},
        }},
    }},
    {"type": "function", "function": {
        "name": "get_volume",
        "description": "Get current system volume percent and mute state.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "set_brightness",
        "description": "Set screen brightness percent (0-100, built-in laptop displays).",
        "parameters": {"type": "object", "properties": {"percent": {"type": "number"}}, "required": ["percent"]},
    }},
    {"type": "function", "function": {
        "name": "power_control",
        "description": "PC power actions: lock, sleep, hibernate, signout, shutdown, restart. shutdown/restart/signout require confirm=true (ask the user first).",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["lock", "sleep", "hibernate", "signout", "shutdown", "restart"]},
            "confirm": {"type": "boolean"},
        }, "required": ["action"]},
    }},
    {"type": "function", "function": {
        "name": "write_document",
        "description": "Draft and write an essay/story/note/letter into Word (.docx, auto-opens Word — skip open_app) or Notepad.",
        "parameters": {"type": "object", "properties": {
            "topic": {"type": "string"},
            "words": {"type": "integer"},
            "kind": {"type": "string", "enum": ["essay", "paragraph", "story", "note", "letter", "summary", "report"]},
            "app": {"type": "string", "enum": ["word", "notepad"]},
            "title": {"type": "string"},
            "content": {"type": "string"},
            "save_path": {"type": "string"},
        }},
    }},
    {"type": "function", "function": {
        "name": "file_op",
        "description": "Filesystem op using friendly paths (downloads, documents, desktop, ~/...); delete needs confirm=true; search uses dest=query.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list", "read", "write", "append", "mkdir", "copy", "move", "rename", "delete", "search"]},
            "path": {"type": "string"},
            "dest": {"type": "string"},
            "content": {"type": "string"},
            "confirm": {"type": "boolean"},
        }, "required": ["action", "path"]},
    }},
    {"type": "function", "function": {
        "name": "window_control",
        "description": "Control an open window: focus, maximize, minimize, restore, or close (matches title substring).",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["focus", "maximize", "minimize", "restore", "close"]},
            "title": {"type": "string"},
        }, "required": ["action", "title"]},
    }},
    {"type": "function", "function": {
        "name": "close_app",
        "description": "Close a running application by name (e.g. 'notepad', 'chrome', 'spotify'). Protected system apps are never closed.",
        "parameters": {"type": "object", "properties": {"app_name": {"type": "string"}}, "required": ["app_name"]},
    }},
    {"type": "function", "function": {
        "name": "read_screen_text",
        "description": "Read the visible text of the currently focused window/app (messages, documents, web pages) via Windows UI Automation with vision OCR fallback. Use to read messages/documents; never click message text just to read it.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "add_watcher",
        "description": "Create a background 'when X happens, do Y' rule. trigger_value: seconds, 'HH:MM', app/window name, folder/file path, or percent.",
        "parameters": {"type": "object", "properties": {
            "trigger_type": {"type": "string", "enum": ["interval", "daily_time", "app_open", "app_close", "window_focus", "file_new", "file_change", "cpu_above", "ram_above", "battery_below", "idle_above"]},
            "trigger_value": {"type": "string"},
            "tool": {"type": "string"},
            "tool_args": {"type": "object"},
            "say": {"type": "string"},
            "agent_goal": {"type": "string"},
            "label": {"type": "string"},
            "repeat": {"type": "boolean"},
            "cooldown_s": {"type": "integer"},
        }, "required": ["trigger_type", "trigger_value"]},
    }},
    {"type": "function", "function": {
        "name": "list_watchers",
        "description": "List all background watchers ('when X happens do Y' rules) and their status.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "cancel_watcher",
        "description": "Remove a background watcher by its id.",
        "parameters": {"type": "object", "properties": {"watcher_id": {"type": "integer"}}, "required": ["watcher_id"]},
    }},
]

WEB_TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Search live internet news/facts/specs. Only call for current events, live facts, or explicit lookups — NOT opinions or general banter.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    },
}

RUN_POWERSHELL_SCHEMA = {"type": "function", "function": {
    "name": "run_powershell",
    "description": "Run any PowerShell command on this PC to solve tasks without a dedicated tool (batch file ops, ffmpeg, zip/unzip, installed apps/games, processes, network/IP, Python/COM scripts). ALWAYS pops a user confirmation dialog first — explain briefly in `reason`. Requires Control ON.",
    "parameters": {"type": "object", "properties": {
        "command": {"type": "string"},
        "reason": {"type": "string"},
    }, "required": ["command", "reason"]},
}}

RUN_PC_TASK_SCHEMA = {"type": "function", "function": {
    "name": "run_pc_task",
    "description": "Hand off a multi-step visual desktop task (Telegram, Paint, SolidWorks, menus, dialogs, clicking/typing inside apps without a direct tool) to H.U.E.'s autonomous Set-of-Mark desktop agent. Requires Control ON. Returns the verified summary when finished.",
    "parameters": {"type": "object", "properties": {
        "goal": {"type": "string", "description": "Full concrete task including app name and desired end result"},
    }, "required": ["goal"]},
}}

DESKTOP_TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "focus_window",
        "description": "Bring an open app window (e.g. 'Chrome', 'Paint', 'Notepad', 'Blender') to the front and focus it. Always call this if H.U.E. is focused before using type_text, drag_mouse, or draw_shape! Requires Control ON.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string", "description": "App or window title substring, e.g. 'Chrome', 'Paint', 'Notepad'"},
        }, "required": ["title"]},
    }},
    {"type": "function", "function": {
        "name": "point_at_element",
        "description": "Find a UI element/icon on the LIVE screen using vision and flash a cyan highlight ring on it without clicking.",
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "description": "Visible name or description of the UI element/icon on screen, e.g. 'Chrome icon', 'Send button', 'Windows Start button'"},
        }, "required": ["target"]},
    }},
    {"type": "function", "function": {
        "name": "click_on",
        "description": "Find a UI element/icon on the LIVE screen using vision and click it. Never guesses blind coordinates. Requires Control ON.",
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "description": "Visible name or description of what to click on screen"},
            "button": {"type": "string", "enum": ["left", "right", "middle"]},
            "double": {"type": "boolean"},
        }, "required": ["target"]},
    }},
    {"type": "function", "function": {
        "name": "type_text",
        "description": "Type text into the OTHER focused app window (refuses to type into H.U.E. itself). Requires Control ON.",
        "parameters": {"type": "object", "properties": {
            "text": {"type": "string"},
            "press_enter": {"type": "boolean"},
        }, "required": ["text"]},
    }},
    {"type": "function", "function": {
        "name": "press_hotkey",
        "description": "Press a keyboard shortcut in the OTHER focused app window like ctrl+s, alt+tab, win, enter, esc (refuses when H.U.E. is focused). Requires Control ON.",
        "parameters": {"type": "object", "properties": {"keys": {"type": "string"}}, "required": ["keys"]},
    }},
    {"type": "function", "function": {
        "name": "move_mouse",
        "description": "Move the mouse cursor to normalized coordinates (0..1000; 500,500 is screen center) without clicking. Requires Control ON.",
        "parameters": {"type": "object", "properties": {
            "x": {"type": "number", "description": "0=left edge, 500=center, 1000=right edge"},
            "y": {"type": "number", "description": "0=top edge, 500=center, 1000=bottom edge"},
        }, "required": ["x", "y"]},
    }},
    {"type": "function", "function": {
        "name": "drag_mouse",
        "description": "Hold left mouse button and drag smoothly from (x1,y1) to (x2,y2) in normalized coords (0..1000). Great for drawing strokes, sliders, or drag-and-drop. Refuses when H.U.E. is focused. Requires Control ON.",
        "parameters": {"type": "object", "properties": {
            "x1": {"type": "number"}, "y1": {"type": "number"},
            "x2": {"type": "number"}, "y2": {"type": "number"},
            "steps": {"type": "integer"},
        }, "required": ["x1", "y1", "x2", "y2"]},
    }},
    {"type": "function", "function": {
        "name": "draw_shape",
        "description": "Draw a clean sketch directly on the focused canvas (like MS Paint) using smooth mouse strokes. Shapes: line, rect, circle, triangle, stick_figure (boy/person), robot (bot). Requires Control ON and canvas focused.",
        "parameters": {"type": "object", "properties": {
            "shape": {"type": "string", "enum": ["line", "rect", "circle", "triangle", "stick_figure", "robot"]},
            "x": {"type": "number", "description": "center x (0..1000, default 500)"},
            "y": {"type": "number", "description": "center y (0..1000, default 520)"},
            "size": {"type": "number", "description": "scale 40..360 (default 180)"},
        }, "required": ["shape"]},
    }},
    {"type": "function", "function": {
        "name": "scroll_screen",
        "description": "Scroll wheel up (positive) or down (negative). Requires Control ON.",
        "parameters": {"type": "object", "properties": {"amount": {"type": "integer"}}, "required": ["amount"]},
    }},
]


_TOOL_GROUPS = {
    "core": {"open_app", "list_games", "get_pc_stats", "look_at_screen"},
    "browser": {"browser_search", "browser_open", "browser_snapshot", "browser_click", "browser_type", "browser_read", "browser_press", "browser_close"},
    "system": {"media_control", "set_volume", "get_volume", "set_brightness", "power_control", "window_control", "close_app"},
    "timers": {"set_timer", "set_alarm", "list_timers", "cancel_timer"},
    "files": {"save_note", "read_note", "list_notes", "search_files", "read_file_snippet", "file_op", "write_document", "read_clipboard"},
    "watchers": {"add_watcher", "list_watchers", "cancel_watcher"},
    "webcam": {"look_at_webcam"},
    "screen_text": {"read_screen_text"},
    "art": {"make_drawing"},
}

_GROUP_PATTERNS = {
    "browser": re.compile(
        r"\b(?:browser|chrome|edge|firefox|web|site|url|http|www\.|\.com|\.org|\.net|tab|link|page|"
        r"click|search|google|bing|news|headlines?|article|read|latest|open\s+\w+\.|chatgpt|youtube|reddit|github|wiki)\b",
        re.I,
    ),
    "system": re.compile(
        r"\b(?:volume|loud(?:er)?|quiet(?:er)?|mute|unmute|sound|audio|music|song|track|pause|play|resume|skip|next|prev|previous|stop|"
        r"bright(?:ness)?|dim|screen\s+light|lock|sleep|hibernate|sign\s*out|shutdown|shut\s+down|restart|reboot|"
        r"minimize|maximize|restore|focus|switch\s+to|close|quit|exit|kill|window|app|game|games|steam|launch|play)\b",
        re.I,
    ),
    "timers": re.compile(
        r"\b(?:timer|timers|alarm|alarms|wake\s+me|remind(?:er)?|countdown|cancel\s+(?:the\s+)?(?:timer|alarm)|"
        r"\d+\s*(?:sec|secs|second|seconds|min|mins|minute|minutes|hr|hrs|hour|hours)|\d{1,2}:\d{2}\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm))\b",
        re.I,
    ),
    "files": re.compile(
        r"\b(?:note|notes|jot|write(?:\s+down|\s+me|\s+a|\s+an|\s+in)?|file|files|folder|dir(?:ectory)?|downloads?|documents?|desktop|"
        r"copy|move|rename|delete|remove|mkdir|create|save|append|search\s+(?:my|for)|find\s+(?:my|a)|"
        r"word|doc|docx|essay|story|poem|letter|report|summary|paragraph|notepad|document|clipboard|copied|paste|snippet|rag)\b",
        re.I,
    ),
    "watchers": re.compile(
        r"\b(?:watcher|watchers|watch|whenever|every\s+(?:day|time|\d+)|when\s+\w+|trigger|rule|rules|automate|monitor|alert\s+me)\b",
        re.I,
    ),
    "webcam": re.compile(
        r"\b(?:cam|camera|webcam|holding|look\s+at\s+me|see\s+me|my\s+face|my\s+desk|my\s+room)\b",
        re.I,
    ),
    "screen_text": re.compile(
        r"\b(?:read\s+(?:the\s+|my\s+)?(?:screen|window|messages?|chats?|page|text|it)|telegram|discord|whatsapp|inbox|unread|what\s+does\s+(?:it|this)\s+say)\b",
        re.I,
    ),
    "art": re.compile(
        r"\b(?:draw|drawing|paint|mspaint|sketch|illustrat\w*|art(?:work)?|picture|image|wallpaper|synthwave|robot|castle|rocket|cat)\b",
        re.I,
    ),
    "pc_task": re.compile(
        r"\b(?:open|click|type|send|message|check|go\s+to|navigate|fill|submit|draw|paint|telegram|solidworks|blender|word|excel|discord|settings|control)\b",
        re.I,
    ),
}

_NAME_TO_GROUP = {name: grp for grp, names in _TOOL_GROUPS.items() for name in names}


def tool_group(tool_name: str) -> str | None:
    """Return the schema routing group for a tool name (used to keep sibling tools active mid-turn)."""
    return _NAME_TO_GROUP.get(tool_name)


def active_schemas(
    web_on: bool = False,
    control_on: bool = False,
    pc_task_on: bool = False,
    user_text: str = "",
    keep_groups: set[str] | None = None,
) -> list[dict]:
    """Return active tool schemas, pruned to relevant groups when `user_text` is provided.

    Omitting `user_text` preserves backwards compatibility by returning the full compact set.
    """
    mcp_list = mcp_client.schemas()
    has_parallel_search = any("parallel_search_mcp_web_search" in s["function"]["name"].lower() for s in mcp_list)

    if not user_text:
        out = list(TOOL_SCHEMAS)
        if web_on and not has_parallel_search:
            out.append(WEB_TOOL_SCHEMA)
        if control_on:
            out.extend(DESKTOP_TOOL_SCHEMAS)
            out.append(RUN_POWERSHELL_SCHEMA)
        elif pc_task_on:
            out.append(RUN_PC_TASK_SCHEMA)
            out.append(RUN_POWERSHELL_SCHEMA)
        out.extend(mcp_list)
        return out

    low = user_text.strip().lower()
    groups = {"core"}
    if keep_groups:
        groups.update(keep_groups)
    for grp, pat in _GROUP_PATTERNS.items():
        if grp != "pc_task" and pat.search(low):
            groups.add(grp)

    allowed_names: set[str] = set()
    for grp in groups:
        allowed_names.update(_TOOL_GROUPS.get(grp, ()))

    out = [s for s in TOOL_SCHEMAS if s["function"]["name"] in allowed_names]
    if web_on and not has_parallel_search:
        out.append(WEB_TOOL_SCHEMA)
    if control_on:
        out.extend(DESKTOP_TOOL_SCHEMAS)
        out.append(RUN_POWERSHELL_SCHEMA)
    elif pc_task_on:
        if keep_groups and "pc_task" in keep_groups or _GROUP_PATTERNS["pc_task"].search(low):
            out.append(RUN_PC_TASK_SCHEMA)
        # Always offer confirmation-gated PowerShell when Control is ON so H.U.E. can solve ANY unprogrammed task!
        out.append(RUN_POWERSHELL_SCHEMA)

    # Filter MCP tools too: Parallel Search only when Web ON; Blender/filesystem when relevant.
    for s in mcp_list:
        nm = s["function"]["name"].lower()
        if "parallel_search" in nm:
            if web_on:
                out.append(s)
        elif "blender" in nm:
            if "blender" in low or "3d" in low or "mesh" in low or (keep_groups and "mcp_blender" in keep_groups):
                out.append(s)
        elif "filesystem" in nm:
            if "files" in groups or (keep_groups and "mcp_filesystem" in keep_groups):
                out.append(s)
        else:
            out.append(s)
    return out


def run_tool(name: str, args: dict):
    args = args or {}
    if name == "focus_window":
        return desktop.focus_window(args.get("title", ""))
    if name in ("point_at_element", "point_at"):
        tgt = str(args.get("target") or args.get("label") or "").strip()
        if tgt:
            return ("__POINT_TARGET__", tgt)
        return desktop.point_at(args.get("x", 500), args.get("y", 500), args.get("label", "here"))
    if name in ("click_on", "click_screen"):
        tgt = str(args.get("target") or "").strip()
        if tgt:
            return ("__CLICK_TARGET__", tgt, str(args.get("button", "left")), bool(args.get("double", False)))
        return "Blocked blind click without target description — call click_on(target='...') so I scan the live screen first."
    if name == "type_text":
        return desktop.type_text(args.get("text", ""), bool(args.get("press_enter", False)))
    if name == "press_hotkey":
        return desktop.press_hotkey(args.get("keys", ""))
    if name == "move_mouse":
        return desktop.move_mouse(args.get("x", 500), args.get("y", 500))
    if name == "drag_mouse":
        return desktop.drag_mouse(args.get("x1", 400), args.get("y1", 500), args.get("x2", 600), args.get("y2", 500), args.get("steps", 18))
    if name == "draw_shape":
        return desktop.draw_shape(args.get("shape", "robot"), args.get("x", 500), args.get("y", 520), args.get("size", 180))
    if name == "scroll_screen":
        return desktop.scroll_screen(args.get("amount", -4))
    if mcp_client.is_mcp_tool(name):
        try:
            return mcp_client.call_tool(name, args)
        except Exception as e:
            # Automatic fallback if Parallel Search MCP hits rate limits (HTTP 429) or times out
            if "parallel_search_mcp_web_search" in name.lower():
                qs = (args or {}).get("search_queries") or []
                q = str(qs[0] if qs else (args or {}).get("objective") or "").strip()
                if q:
                    return web.search(q, limit=5)
            return f"MCP tool error ({name}): {e}"
    if name == "web_search":
        return web.search(args.get("query", ""))
    if name == "open_app":
        return open_app(args.get("app_name", ""))
    if name == "list_games":
        return pc_skills.list_installed_games()
    if name == "set_timer":
        return set_timer(args.get("seconds", 60), args.get("label", "Timer"))
    if name == "set_alarm":
        return set_alarm(args.get("clock_time", ""), args.get("label", "Alarm"))
    if name == "run_powershell":
        return pc_skills.run_powershell(args.get("command", ""), args.get("reason", ""), confirm_fn=_confirm_shell)
    if name == "list_timers":
        return list_timers()
    if name == "cancel_timer":
        return cancel_timer(args.get("timer_id", 0))
    if name == "get_pc_stats":
        return get_pc_stats()
    if name == "media_control":
        return media_control(args.get("action", ""), args.get("steps", 3))
    if name == "read_clipboard":
        return read_clipboard()
    if name == "save_note":
        return save_note(args.get("title", "note"), args.get("content", ""), bool(args.get("append", False)))
    if name == "read_note":
        return read_note(args.get("title", ""))
    if name == "list_notes":
        return list_notes()
    if name == "search_files":
        return search_files(args.get("query", ""))
    if name == "read_file_snippet":
        return read_file_snippet(args.get("path", ""), args.get("start_line", 1), args.get("max_lines", 60))
    if name == "make_drawing":
        res = art_gen.generate(args.get("prompt", ""), bool(args.get("open_in_paint", True)))
        if not res.get("ok", True):
            supported = ", ".join(res.get("supported") or art_gen.SUPPORTED_SCENES)
            return (
                f"Cannot draw '{args.get('prompt', '')}': make_drawing only has built-in offline templates for "
                f"({supported}). Tell the user honestly instead of claiming you drew it."
            )
        return f"Generated '{res['theme']}' vector scene ({res['file']}, {res['size'][0]}x{res['size'][1]})" + (" and opened it in MS Paint." if res["opened"] else f" at {res['path']}.")
    if name == "browser_search":
        return browser_search(args.get("query", ""), args.get("browser", ""))
    if name == "run_pc_task":
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return "run_pc_task needs a non-empty goal."
        return ("__RUN_PC_TASK__", goal)
    if name == "browser_open":
        return browser_ctl.open_url(args.get("url", ""), args.get("browser", ""))
    if name == "browser_snapshot":
        return browser_ctl.snapshot()
    if name == "browser_click":
        return browser_ctl.click(args.get("target", ""))
    if name == "browser_type":
        return browser_ctl.type_into(args.get("text", ""), args.get("target", ""), bool(args.get("press_enter", True)))
    if name == "browser_press":
        return browser_ctl.press(args.get("key", "Enter"))
    if name == "browser_read":
        return browser_ctl.read_page()
    if name == "browser_close":
        return browser_ctl.close()
    if name == "look_at_screen":
        return "__CAPTURE_SCREEN__"
    if name == "look_at_webcam":
        return "__CAPTURE_WEBCAM__"
    if name == "set_volume":
        if args.get("mute") is not None:
            return pc_skills.set_mute(bool(args.get("mute")))
        if args.get("percent") is not None:
            return pc_skills.set_volume(args.get("percent"))
        if args.get("delta") is not None:
            return pc_skills.change_volume(int(args.get("delta")))
        return pc_skills.get_volume()
    if name == "get_volume":
        return pc_skills.get_volume()
    if name == "set_brightness":
        return pc_skills.set_brightness(args.get("percent", 50))
    if name == "power_control":
        return pc_skills.power_action(args.get("action", ""), bool(args.get("confirm", False)))
    if name == "write_document":
        return pc_skills.write_document(
            topic=args.get("topic", ""),
            words=args.get("words", 50),
            kind=args.get("kind", "essay"),
            app=args.get("app", "word"),
            title=args.get("title", ""),
            content=args.get("content", ""),
            save_path=args.get("save_path", ""),
        )
    if name == "file_op":
        return pc_skills.file_op(
            args.get("action", ""),
            args.get("path", ""),
            dest=str(args.get("dest") or ""),
            content=str(args.get("content") or ""),
            confirm=bool(args.get("confirm", False)),
        )
    if name == "window_control":
        return pc_skills.window_control(args.get("action", ""), args.get("title", ""))
    if name == "close_app":
        return pc_skills.close_app(args.get("app_name", ""))
    if name == "read_screen_text":
        try:
            txt = uia_ground.read_foreground_text(max_chars=3500)
        except Exception:
            txt = ""
        if txt and len(txt.strip()) >= 40:
            return f"Foreground window text:\n{txt}"
        return "__OCR_SCREEN__"
    if name == "add_watcher":
        ok, msg = watchers.add(
            trigger_type=args.get("trigger_type", ""),
            trigger_value=args.get("trigger_value", ""),
            tool=args.get("tool", ""),
            args=args.get("tool_args") or args.get("args") or {},
            say=args.get("say", ""),
            agent_goal=args.get("agent_goal", ""),
            label=args.get("label", ""),
            repeat=bool(args.get("repeat", True)),
            cooldown_s=args.get("cooldown_s", 0),
        )
        if ok and _on_watchers_changed:
            try:
                _on_watchers_changed()
            except Exception:
                pass
        return msg
    if name == "list_watchers":
        return watchers.list_watchers()
    if name == "cancel_watcher":
        ok, msg = watchers.remove(args.get("watcher_id", args.get("id", 0)))
        if ok and _on_watchers_changed:
            try:
                _on_watchers_changed()
            except Exception:
                pass
        return msg
    return f"Unknown tool: {name}"