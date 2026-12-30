"""Background event watchers for H.U.E. — "when X happens, do Y, then report back".

Triggers: interval, daily_time, app_open, app_close, window_focus, file_new,
file_change, cpu_above, ram_above, battery_below, idle_above.
Watchers persist in watchers.json next to this file and survive restarts.

The watcher thread only DETECTS events and calls `on_fire(watcher, info)`.
gui.py queues the firing onto its `jobs` queue so actions + the report run
serialized on the brain thread (no half-finished state while another task runs).
"""
import ctypes
import glob
import json
import os
import re
import threading
import time

import psutil

import hue_paths

PATH = os.path.join(hue_paths.app_dir(), "watchers.json")

TRIGGER_TYPES = (
    "interval", "daily_time", "app_open", "app_close", "window_focus",
    "file_new", "file_change", "cpu_above", "ram_above", "battery_below", "idle_above",
)
_ALIASES = {
    "every": "interval", "timer": "interval", "repeat": "interval",
    "at": "daily_time", "time": "daily_time", "daily": "daily_time", "schedule": "daily_time",
    "app_opens": "app_open", "app_starts": "app_open", "app_launch": "app_open",
    "app_closes": "app_close", "app_exits": "app_close",
    "focus": "window_focus", "window": "window_focus",
    "new_file": "file_new", "file_created": "file_new", "download": "file_new",
    "file_changed": "file_change", "file_modified": "file_change",
    "cpu": "cpu_above", "ram": "ram_above", "memory_above": "ram_above",
    "battery": "battery_below", "low_battery": "battery_below", "idle": "idle_above",
}
_APP_EXES = {
    "telegram": ("telegram.exe",), "word": ("winword.exe",), "excel": ("excel.exe",),
    "powerpoint": ("powerpnt.exe",), "chrome": ("chrome.exe",), "edge": ("msedge.exe",),
    "firefox": ("firefox.exe",), "spotify": ("spotify.exe",), "discord": ("discord.exe",),
    "notepad": ("notepad.exe",), "blender": ("blender.exe",), "steam": ("steam.exe",),
    "vscode": ("code.exe",), "vs code": ("code.exe",), "paint": ("mspaint.exe",),
    "explorer": ("explorer.exe",), "file explorer": ("explorer.exe",), "calc": ("calculatorapp.exe", "calculator.exe"),
    "calculator": ("calculatorapp.exe", "calculator.exe"), "obs": ("obs64.exe",),
}
_FRIENDLY = {
    "downloads": os.path.join(os.path.expanduser("~"), "Downloads"),
    "documents": os.path.join(os.path.expanduser("~"), "Documents"),
    "docs": os.path.join(os.path.expanduser("~"), "Documents"),
    "desktop": os.path.join(os.path.expanduser("~"), "Desktop"),
    "pictures": os.path.join(os.path.expanduser("~"), "Pictures"),
}

_lock = threading.RLock()
_watchers: list[dict] = []
_next_id = 1
_loaded = False
_started = False
_stop = threading.Event()
_thread = None
_on_fire = None
_state: dict[int, dict] = {}
_last_cpu = 0.0


# ---------------------------------------------------------------- persistence

def _resolve_dir(value: str) -> str:
    raw = str(value or "").strip().strip('"').strip("'")
    low = raw.lower().replace("\\", "/")
    for name, base in _FRIENDLY.items():
        if low == name:
            return os.path.abspath(base)
        if low.startswith(name + "/"):
            return os.path.abspath(os.path.join(base, raw[len(name) + 1:]))
    raw = os.path.expandvars(os.path.expanduser(raw))
    return os.path.abspath(raw) if raw else ""


def _load():
    global _watchers, _next_id, _loaded
    if _loaded:
        return
    _loaded = True
    try:
        if os.path.isfile(PATH):
            with open(PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                _watchers = [w for w in data if isinstance(w, dict) and w.get("id")]
            _next_id = max([int(w.get("id", 0)) for w in _watchers] + [0]) + 1
    except Exception as e:
        print("[watchers] load failed:", e)
        _watchers = []


def _save():
    try:
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_watchers, f, indent=2, ensure_ascii=False)
        os.replace(tmp, PATH)
    except Exception as e:
        print("[watchers] save failed:", e)


# ---------------------------------------------------------------- parsing helpers

def _parse_seconds(value) -> float | None:
    s = str(value or "").strip().lower()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return float(s)
    total = 0.0
    found = False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b", s):
        found = True
        n = float(num)
        if unit.startswith("h"):
            total += n * 3600
        elif unit.startswith("m"):
            total += n * 60
        else:
            total += n
    return total if found else None


def _parse_clock(value) -> str | None:
    s = str(value or "").strip().lower()
    m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        return None
    hh = int(m.group(1))
    mm = int(m.group(2) or 0)
    ampm = m.group(3)
    if ampm == "pm" and hh < 12:
        hh += 12
    if ampm == "am" and hh == 12:
        hh = 0
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return f"{hh:02d}:{mm:02d}"


def _app_running(value: str) -> bool:
    q = (value or "").strip().lower()
    if not q:
        return False
    try:
        import desktop
        for _hwnd, title in desktop.list_open_windows(limit=60):
            if q in title.lower():
                return True
    except Exception:
        pass
    exes = _APP_EXES.get(q) or ((q if q.endswith(".exe") else q + ".exe"),)
    try:
        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").strip().lower()
            if name in exes or (name and q in name):
                return True
    except Exception:
        pass
    return False


def _foreground_title() -> str:
    try:
        import desktop
        return desktop.foreground_title()
    except Exception:
        return ""


def _idle_seconds() -> float:
    try:
        class _LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(lii)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        now = ctypes.windll.kernel32.GetTickCount()
        return max(0.0, (now - lii.dwTime) / 1000.0)
    except Exception:
        return 0.0


def describe_trigger(trig: dict) -> str:
    t = trig.get("type", "?")
    v = trig.get("value", "")
    if t == "interval":
        s = float(v or 0)
        nice = f"{int(s // 3600)}h" if s >= 3600 else (f"{int(s // 60)}m" if s >= 60 else f"{int(s)}s")
        if s >= 60 and s % 60:
            nice += f" {int(s % 60)}s"
        return f"every {nice}"
    if t == "daily_time":
        return f"every day at {v}"
    if t == "app_open":
        return f"when '{v}' opens"
    if t == "app_close":
        return f"when '{v}' closes"
    if t == "window_focus":
        return f"when a window titled '*{v}*' is focused"
    if t == "file_new":
        return f"when a new file appears in {v}"
    if t == "file_change":
        return f"when {v} changes"
    if t == "cpu_above":
        return f"when CPU > {v}%" + (f" for {trig.get('for_s')}s" if trig.get("for_s") else "")
    if t == "ram_above":
        return f"when RAM > {v}%" + (f" for {trig.get('for_s')}s" if trig.get("for_s") else "")
    if t == "battery_below":
        return f"when battery < {v}% (on battery)"
    if t == "idle_above":
        return f"when idle for {v}s"
    return f"{t} {v}".strip()


def describe_watcher(w: dict) -> str:
    act = w.get("action") or {}
    parts = []
    if act.get("tool"):
        args = act.get("args") or {}
        arg_txt = ", ".join(f"{k}={v}" for k, v in args.items())
        parts.append(f"{act['tool']}({arg_txt})")
    if act.get("agent_goal"):
        parts.append(f"agent: {act['agent_goal']}")
    if act.get("say"):
        parts.append(f"say \"{act['say']}\"")
    report = " → report back" if w.get("report", True) else ""
    rep = "" if w.get("repeat", True) else " (once)"
    return f"#{w['id']} [{describe_trigger(w.get('trigger', {}))}] → {'; '.join(parts) or 'notify'}{report}{rep}"


# ---------------------------------------------------------------- CRUD

def add(trigger_type: str, trigger_value="", tool: str = "", args: dict | None = None,
        say: str = "", agent_goal: str = "", label: str = "", repeat: bool = True,
        cooldown_s: int = 0, report: bool = True) -> tuple[bool, str]:
    global _next_id
    _load()
    tt = (trigger_type or "").strip().lower().replace(" ", "_")
    tt = _ALIASES.get(tt, tt)
    if tt not in TRIGGER_TYPES:
        return False, f"Unknown trigger type '{trigger_type}'. Use one of: {', '.join(TRIGGER_TYPES)}."
    raw_val = "" if trigger_value is None else str(trigger_value).strip()
    trig = {"type": tt, "value": raw_val}
    if tt == "interval":
        secs = _parse_seconds(raw_val)
        if secs is None or secs < 5:
            return False, "Interval needs seconds (at least 5), e.g. '600' or '10 min'."
        trig["value"] = secs
    elif tt == "daily_time":
        clock = _parse_clock(raw_val)
        if not clock:
            return False, "Time needs HH:MM (24h, e.g. '17:30') or '5:30pm'."
        trig["value"] = clock
    elif tt in ("app_open", "app_close", "window_focus"):
        if not raw_val:
            return False, f"{tt} needs an app or window name."
        trig["value"] = raw_val
    elif tt == "file_new":
        if not raw_val:
            raw_val = "downloads"
        p = _resolve_dir(raw_val)
        if not os.path.isdir(p):
            return False, f"Folder not found: {p}"
        trig["value"] = p
    elif tt == "file_change":
        p = _resolve_dir(raw_val)
        if not p:
            return False, "file_change needs a file path."
        trig["value"] = p
    elif tt in ("cpu_above", "ram_above", "battery_below"):
        m = re.search(r"(\d+(?:\.\d+)?)", raw_val)
        if not m:
            return False, f"{tt} needs a percent number, e.g. 90."
        pct = max(1.0, min(100.0, float(m.group(1))))
        trig["value"] = pct
        fm = re.search(r"for\s+(\d+(?:\.\d+)?)\s*(s|sec|seconds|m|min|minutes)", raw_val)
        if fm:
            fs = float(fm.group(1)) * (60.0 if fm.group(2).startswith("m") else 1.0)
            trig["for_s"] = fs
    elif tt == "idle_above":
        secs = _parse_seconds(raw_val)
        if secs is None or secs < 5:
            return False, "Idle trigger needs seconds (e.g. '300' = 5 minutes)."
        trig["value"] = secs

    args = args if isinstance(args, dict) else {}
    agent_goal = (agent_goal or "").strip()
    if not tool and not agent_goal and not (say or "").strip():
        return False, "Tell me what to do when it fires (a tool call, an agent goal, or something to say)."
    try:
        cooldown = max(0, int(cooldown_s or 0))
    except (TypeError, ValueError):
        cooldown = 0
    if cooldown == 0 and tt in ("app_open", "app_close", "window_focus", "file_new", "file_change", "idle_above", "battery_below"):
        cooldown = 5
    action = {"tool": (tool or "").strip(), "args": args, "say": (say or "").strip(),
              "agent_goal": agent_goal, "label": (label or "").strip()}
    with _lock:
        wid = _next_id
        rec = {
            "id": wid, "label": action["label"] or describe_trigger(trig), "enabled": True,
            "repeat": bool(repeat), "cooldown_s": cooldown, "report": bool(report),
            "trigger": trig, "action": action, "created_at": time.time(), "last_fired_at": 0.0,
        }
        _watchers.append(rec)
        _next_id += 1
        _save()
        _state.pop(wid, None)
    return True, f"Watcher #{wid} saved: {describe_watcher(rec)}."


def remove(wid) -> tuple[bool, str]:
    _load()
    try:
        wid = int(wid)
    except (TypeError, ValueError):
        return False, "Invalid watcher id."
    with _lock:
        for i, w in enumerate(_watchers):
            if int(w.get("id", -1)) == wid:
                removed = _watchers.pop(i)
                _save()
                _state.pop(wid, None)
                return True, f"Removed watcher #{wid} ({removed.get('label') or describe_trigger(removed.get('trigger', {}))})."
    return False, f"No watcher #{wid}. Say 'list watchers' to see active ones."


def set_enabled(wid, enabled: bool) -> bool:
    _load()
    with _lock:
        for w in _watchers:
            if int(w.get("id", -1)) == int(wid):
                w["enabled"] = bool(enabled)
                w["repeat"] = True if enabled else w.get("repeat", True)
                _save()
                return True
    return False


def list_watchers() -> str:
    _load()
    with _lock:
        if not _watchers:
            return "No watchers set up. Try: 'when Telegram opens, set volume to 30 and tell me'."
        lines = []
        for w in _watchers:
            status = "ON" if w.get("enabled", True) else "OFF"
            lines.append(f"{describe_watcher(w)} [{status}]")
        return "Active watchers:\n" + "\n".join(lines)


def rows() -> list[dict]:
    _load()
    with _lock:
        return [dict(w) for w in _watchers]


def count() -> int:
    _load()
    with _lock:
        return sum(1 for w in _watchers if w.get("enabled", True))


# ---------------------------------------------------------------- evaluation

def _check_trigger(w: dict, now: float, st: dict):
    """Return a short trigger description string if the watcher should fire, else None."""
    trig = w.get("trigger") or {}
    t = trig.get("type")
    v = trig.get("value")
    if t == "interval":
        secs = float(v or 60)
        if "next_at" not in st:
            st["next_at"] = now + secs
            return None
        if now >= st["next_at"]:
            st["next_at"] = now + secs
            return f"interval of {int(secs)}s elapsed"
        return None
    if t == "daily_time":
        try:
            hh, mm = [int(x) for x in str(v).split(":")]
        except Exception:
            return None
        lt = time.localtime(now)
        today = time.strftime("%Y-%m-%d", lt)
        due = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec >= hh * 3600 + mm * 60
        if due and st.get("last_date") != today:
            st["last_date"] = today
            return f"scheduled time {v} reached"
        return None
    if t in ("app_open", "app_close"):
        running = _app_running(str(v))
        prev = st.get("prev")
        st["prev"] = running
        if prev is None:
            return None
        if t == "app_open" and running and not prev:
            return f"'{v}' opened"
        if t == "app_close" and prev and not running:
            return f"'{v}' closed"
        return None
    if t == "window_focus":
        title = _foreground_title()
        match = str(v).lower() in title.lower()
        prev = st.get("prev")
        st["prev"] = match
        if prev is None:
            return None
        if match and not prev:
            return f"window '{title[:60]}' focused"
        return None
    if t == "file_new":
        folder = str(v)
        try:
            names = set(os.listdir(folder)) if os.path.isdir(folder) else set()
        except Exception:
            names = set()
        prev = st.get("snap")
        st["snap"] = names
        if prev is None:
            return None
        new = [n for n in sorted(names - prev) if not n.startswith("~$") and not n.lower().endswith((".tmp", ".crdownload", ".part"))]
        if new:
            return f"new file{'s' if len(new) > 1 else ''} in {folder}: {', '.join(new[:4])}" + (" ..." if len(new) > 4 else "")
        return None
    if t == "file_change":
        path = str(v)
        try:
            mt = os.path.getmtime(path) if os.path.exists(path) else None
        except Exception:
            mt = None
        prev = st.get("mtime")
        st["mtime"] = mt
        if prev is None or mt is None:
            return None
        if mt > prev + 0.5:
            return f"{os.path.basename(path)} changed"
        return None
    if t in ("cpu_above", "ram_above"):
        global _last_cpu
        try:
            if t == "cpu_above":
                _last_cpu = psutil.cpu_percent(interval=None)
                val = _last_cpu
                label = "CPU"
            else:
                val = psutil.virtual_memory().percent
                label = "RAM"
        except Exception:
            return None
        if val >= float(v):
            start = st.get("streak_start")
            if start is None:
                st["streak_start"] = now
                start = now
            if now - start >= float(trig.get("for_s") or 0):
                st["streak_start"] = None
                return f"{label} at {val:.0f}% (threshold {v}%)"
        else:
            st["streak_start"] = None
        return None
    if t == "battery_below":
        try:
            bat = psutil.sensors_battery()
        except Exception:
            bat = None
        if bat is None:
            return None
        low = (not bat.power_plugged) and float(bat.percent) <= float(v)
        prev = st.get("prev")
        st["prev"] = low
        if prev is None:
            return None
        if low and not prev:
            return f"battery at {bat.percent:.0f}% and unplugged"
        return None
    if t == "idle_above":
        idle = _idle_seconds()
        over = idle >= float(v)
        prev = st.get("prev")
        st["prev"] = over
        if prev is None:
            return None
        if over and not prev:
            return f"idle for {int(idle)}s"
        return None
    return None


def _loop():
    global _last_cpu
    try:
        _last_cpu = psutil.cpu_percent(interval=None)
    except Exception:
        pass
    while not _stop.is_set():
        t0 = time.time()
        due: list[tuple[dict, str]] = []
        try:
            with _lock:
                for w in _watchers:
                    if not w.get("enabled", True):
                        continue
                    wid = int(w["id"])
                    st = _state.setdefault(wid, {})
                    info = _check_trigger(w, t0, st)
                    if not info:
                        continue
                    cooldown = float(w.get("cooldown_s") or 0)
                    if cooldown and (t0 - float(w.get("last_fired_at") or 0)) < cooldown:
                        continue
                    w["last_fired_at"] = t0
                    if not w.get("repeat", True):
                        w["enabled"] = False
                        _save()
                    due.append((json.loads(json.dumps(w)), info))
        except Exception as e:
            print("[watchers] loop error:", e)
        for w, info in due:
            cb = _on_fire
            if cb:
                try:
                    cb(w, info)
                except Exception as e:
                    print("[watchers] on_fire error:", e)
        _stop.wait(1.2)


def start(on_fire):
    """Start the watcher loop once. on_fire(watcher_dict, trigger_info) is called from this thread."""
    global _started, _thread, _on_fire
    _load()
    _on_fire = on_fire
    if _started:
        return
    _started = True
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True, name="hue-watchers")
    _thread.start()


def stop():
    global _started
    _started = False
    _stop.set()
