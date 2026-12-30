"""Centralized live terminal + rotating file logger for H.U.E.

- Prints colorized, timestamped logs straight to the PowerShell terminal (stdout).
- Persists full logs & tracebacks to logs/hue.log (rotating 2 MB x 3 backups).
- Keeps a small in-memory ring buffer so the Jinja2 Web UI can display live logs.
- Provides fast nvidia-smi VRAM readout helpers for verifying model load/unload.
"""
import collections
import datetime
import logging
from logging.handlers import RotatingFileHandler
import os
import subprocess
import sys
import threading
import traceback

import hue_paths

LOGS_DIR = os.path.join(hue_paths.app_dir(), "logs")
LOG_PATH = os.path.join(LOGS_DIR, "hue.log")
os.makedirs(LOGS_DIR, exist_ok=True)

_ring: collections.deque[dict] = collections.deque(maxlen=250)
_ring_lock = threading.Lock()
_listeners: list = []
_vram_cache = {"ts": 0.0, "data": None}
_vram_lock = threading.Lock()

# Enable ANSI escape colors on Windows 10/11 consoles
_USE_COLOR = False
if sys.stdout and hasattr(sys.stdout, "isatty"):
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.windll.kernel32
            h = k32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_uint32()
            if k32.GetConsoleMode(h, ctypes.byref(mode)):
                k32.SetConsoleMode(h, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
                _USE_COLOR = True
        else:
            _USE_COLOR = bool(sys.stdout.isatty())
    except Exception:
        _USE_COLOR = False

_RESET = "\033[0m"
_COLORS = {
    "INFO": "\033[96m",    # cyan
    "OK": "\033[92m",      # green
    "WARN": "\033[93m",    # yellow
    "ERROR": "\033[91m",   # red
    "VRAM": "\033[95m",    # magenta
    "LLM": "\033[94m",     # blue
    "TOOL": "\033[36m",    # dark cyan
    "VOICE": "\033[32m",   # dark green
    "UI": "\033[90m",      # dim gray
}

_logger = logging.getLogger("hue")
_logger.setLevel(logging.DEBUG)
_logger.propagate = False
if not _logger.handlers:
    fh = RotatingFileHandler(LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    _logger.addHandler(fh)


def subscribe(fn):
    """Register a callback `fn(entry_dict)` invoked on every new log line."""
    with _ring_lock:
        if fn not in _listeners:
            _listeners.append(fn)


def unsubscribe(fn):
    with _ring_lock:
        if fn in _listeners:
            _listeners.remove(fn)


def recent(limit: int = 80) -> list[dict]:
    with _ring_lock:
        return list(_ring)[-int(limit):]


def _emit(level: str, tag: str, msg: str):
    lvl = str(level or "INFO").upper()
    tag_s = str(tag or "APP").upper()
    text = str(msg or "").rstrip()
    ts = datetime.datetime.now().strftime("%H:%M:%S")
    plain = f"{lvl:<5} | {tag_s:<6} | {text}"

    try:
        _logger.info(plain)
    except Exception:
        pass

    try:
        if _USE_COLOR:
            col = _COLORS.get(lvl, _COLORS.get(tag_s, ""))
            dim = "\033[90m"
            line = f"{dim}[{ts}]{_RESET} {col}{lvl:<5}{_RESET} {dim}|{tag_s:<6}|{_RESET} {text}\n"
        else:
            line = f"[{ts}] {plain}\n"
        stream = sys.stderr if lvl == "ERROR" else sys.stdout
        if stream is not None:
            stream.write(line)
            stream.flush()
    except Exception:
        pass

    entry = {"ts": ts, "level": lvl, "tag": tag_s, "msg": text}
    with _ring_lock:
        _ring.append(entry)
        cbs = list(_listeners)
    for cb in cbs:
        try:
            cb(entry)
        except Exception:
            pass


def info(msg: str, tag: str = "APP"):
    _emit("INFO", tag, msg)


def ok(msg: str, tag: str = "APP"):
    _emit("OK", tag, msg)


def warn(msg: str, tag: str = "APP"):
    _emit("WARN", tag, msg)


def error(msg: str, tag: str = "APP", exc: BaseException | None = None):
    _emit("ERROR", tag, msg)
    if exc is not None:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
        if tb:
            try:
                _logger.error(tb)
            except Exception:
                pass
            try:
                if sys.stderr is not None:
                    sys.stderr.write(tb + "\n")
                    sys.stderr.flush()
            except Exception:
                pass


_vram_refreshing = False


def _refresh_vram_sync() -> dict | None:
    import time
    try:
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used,memory.free,memory.total", "--format=csv,noheader,nounits"],
            timeout=2.5,
            stderr=subprocess.DEVNULL,
            creationflags=cflags,
        ).decode("utf-8", errors="ignore").strip().splitlines()
        if not out:
            return None
        parts = [p.strip() for p in out[0].split(",")]
        used, free, total = int(float(parts[0])), int(float(parts[1])), int(float(parts[2]))
        pct = round((used / total) * 100.0, 1) if total > 0 else 0.0
        data = {"used_mb": used, "free_mb": free, "total_mb": total, "pct": pct}
        with _vram_lock:
            _vram_cache["ts"] = time.time()
            _vram_cache["data"] = data
        return dict(data)
    except Exception:
        return None


def _refresh_vram_bg():
    global _vram_refreshing
    try:
        _refresh_vram_sync()
    finally:
        with _vram_lock:
            _vram_refreshing = False


def gpu_vram(max_age: float = 2.0) -> dict | None:
    """Return {'used_mb', 'free_mb', 'total_mb', 'pct'} via nvidia-smi.

    When max_age > 0 and cached data exists, refreshes asynchronously in a background
    thread so Tkinter's poll loop never blocks on nvidia-smi.
    """
    import time
    global _vram_refreshing
    now = time.time()
    with _vram_lock:
        cached = dict(_vram_cache["data"]) if _vram_cache["data"] is not None else None
        fresh = cached is not None and (now - _vram_cache["ts"]) < max_age
        if fresh:
            return cached
        if max_age > 0 and cached is not None:
            if not _vram_refreshing:
                _vram_refreshing = True
                threading.Thread(target=_refresh_vram_bg, daemon=True).start()
            return cached
    return _refresh_vram_sync()


def log_vram(context: str = ""):
    info_d = gpu_vram(max_age=0.0)
    if not info_d:
        return None
    prefix = f"{context}: " if context else ""
    _emit(
        "VRAM",
        "GPU",
        f"{prefix}{info_d['used_mb']} MiB used / {info_d['total_mb']} MiB total ({info_d['free_mb']} MiB free, {info_d['pct']}%)",
    )
    return info_d
