"""Deterministic everyday PC skills for H.U.E. (fast, 0 VRAM, no screen guessing).

Covers the "normal person with a PC" tasks:
- System: exact volume / mute / brightness, lock / sleep / shutdown (confirmed)
- Apps & windows: open any installed app (known shortcuts + Start Menu), close app,
  focus / minimize / maximize / close windows
- Files: list / read / write / append / mkdir / copy / move / rename / delete (Recycle Bin)
- Documents: draft + write into Microsoft Word (COM) or Notepad / plain .docx fallback
- Clipboard + screen text helpers used by tools.py / gui.py

Every function returns a short human-readable result string (or a dict where noted)
so the chat model can report back honestly with evidence (path, word count, volume %).
"""
import ctypes
import glob
import os
import re
import shutil
import subprocess
import time
import zipfile

import psutil

import desktop

# Drafting callback injected by gui.py: fn(topic, words, kind) -> str
_draft_fn = None


def set_drafter(fn):
    global _draft_fn
    _draft_fn = fn


# ---------------------------------------------------------------- paths

_HOME = os.path.expanduser("~")
_FRIENDLY_DIRS = {
    "desktop": os.path.join(_HOME, "Desktop"),
    "documents": os.path.join(_HOME, "Documents"),
    "docs": os.path.join(_HOME, "Documents"),
    "downloads": os.path.join(_HOME, "Downloads"),
    "pictures": os.path.join(_HOME, "Pictures"),
    "music": os.path.join(_HOME, "Music"),
    "videos": os.path.join(_HOME, "Videos"),
    "home": _HOME,
}
_BLOCKED_WRITE_ROOTS = tuple(
    os.path.normcase(os.path.abspath(p))
    for p in (
        os.environ.get("SystemRoot", r"C:\Windows"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    )
)


def resolve_path(path: str) -> str:
    """Expand ~, %VARS%, and friendly folder names (downloads, documents/foo.txt...)."""
    raw = str(path or "").strip().strip('"').strip("'")
    if not raw:
        return ""
    low = raw.lower().replace("\\", "/")
    # "downloads" or "downloads/report.pdf" or "my documents/..."
    low = re.sub(r"^my\s+", "", low)
    for name, base in _FRIENDLY_DIRS.items():
        if low == name:
            return os.path.abspath(base)
        if low.startswith(name + "/"):
            raw = os.path.join(base, raw[len(name) + 1:])
            break
    raw = os.path.expandvars(os.path.expanduser(raw))
    return os.path.abspath(raw)


def _write_blocked(path: str) -> bool:
    full = os.path.normcase(os.path.abspath(path))
    return any(full == root or full.startswith(root + os.sep) for root in _BLOCKED_WRITE_ROOTS if root)


def _fmt_size(n: int) -> str:
    try:
        n = int(n)
    except Exception:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n} B"


# ---------------------------------------------------------------- volume / audio

def _endpoint_volume():
    try:
        import comtypes
        comtypes.CoInitialize()
    except Exception:
        pass
    from pycaw.pycaw import AudioUtilities
    dev = AudioUtilities.GetSpeakers()
    return dev.EndpointVolume


def get_volume() -> str:
    try:
        vol = _endpoint_volume()
        pct = int(round(float(vol.GetMasterVolumeLevelScalar()) * 100))
        muted = bool(vol.GetMute())
        return f"Volume is {pct}%" + (" (muted)." if muted else ".")
    except Exception as e:
        return f"Couldn't read system volume: {e}"


def set_volume(percent, unmute: bool = True) -> str:
    """Set master volume to an exact percent (0-100)."""
    try:
        pct = max(0, min(100, int(round(float(percent)))))
    except (TypeError, ValueError):
        return "Invalid volume percent — give a number from 0 to 100."
    try:
        vol = _endpoint_volume()
        vol.SetMasterVolumeLevelScalar(pct / 100.0, None)
        if unmute and pct > 0:
            try:
                vol.SetMute(0, None)
            except Exception:
                pass
        now = int(round(float(vol.GetMasterVolumeLevelScalar()) * 100))
        muted = bool(vol.GetMute())
        return f"Volume set to {now}%" + (" (still muted)." if muted else ".") + (" Verified." if now == pct else f" (wanted {pct}%).")
    except Exception as e:
        # Fallback: nudge with volume keys from current reading
        return f"Couldn't set exact volume ({e}). Try media_control volume_up/volume_down."


def change_volume(delta: int, unmute: bool = True) -> str:
    try:
        vol = _endpoint_volume()
        cur = int(round(float(vol.GetMasterVolumeLevelScalar()) * 100))
    except Exception as e:
        return f"Couldn't read system volume: {e}"
    return set_volume(cur + int(delta), unmute=unmute)


def set_mute(on: bool = True) -> str:
    try:
        vol = _endpoint_volume()
        vol.SetMute(1 if on else 0, None)
        muted = bool(vol.GetMute())
        pct = int(round(float(vol.GetMasterVolumeLevelScalar()) * 100))
        return ("Muted" if muted else f"Unmuted (volume {pct}%)") + "."
    except Exception as e:
        return f"Couldn't change mute state: {e}"


def set_brightness(percent) -> str:
    try:
        pct = max(0, min(100, int(round(float(percent)))))
    except (TypeError, ValueError):
        return "Invalid brightness percent — give a number from 0 to 100."
    ps = (
        "$ErrorActionPreference='Stop';"
        "$m=Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods;"
        f"$m | Invoke-CimMethod -MethodName WmiSetBrightness -Arguments @{{Timeout=1;Brightness={pct}}} | Out-Null;"
        "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness).CurrentBrightness"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", ps],
            text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).strip().splitlines()
        now = out[-1].strip() if out else ""
        return f"Brightness set to {now or pct}%."
    except Exception as e:
        return f"Couldn't change screen brightness on this display ({str(e)[:80]}). External monitors usually need their own buttons."


# ---------------------------------------------------------------- power

def power_action(action: str, confirm: bool = False) -> str:
    act = (action or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "lock": "lock", "lock_pc": "lock", "lock_screen": "lock", "lock_computer": "lock",
        "sleep": "sleep", "sleep_pc": "sleep", "hibernate": "hibernate",
        "shutdown": "shutdown", "shut_down": "shutdown", "power_off": "shutdown", "turn_off": "shutdown",
        "restart": "restart", "reboot": "restart",
        "signout": "signout", "logoff": "signout", "log_off": "signout",
    }
    act = aliases.get(act, act)
    if act == "lock":
        try:
            ctypes.windll.user32.LockWorkStation()
            return "Locked the PC."
        except Exception as e:
            return f"Couldn't lock the PC: {e}"
    if act in ("sleep", "hibernate"):
        try:
            # SetSuspendState(Hibernate=0/1, Force=False, DisableWake=False)
            ok = ctypes.windll.powrprof.SetSuspendState(1 if act == "hibernate" else 0, 0, 0)
            return f"Put the PC to {act}." if ok else f"Couldn't {act} the PC (blocked by power settings)."
        except Exception as e:
            return f"Couldn't {act} the PC: {e}"
    if act in ("shutdown", "restart", "signout"):
        if not confirm:
            return f"Confirmation needed: ask the user to confirm the {act}, then call power_action(action='{act}', confirm=true)."
        flags = {"shutdown": "/s", "restart": "/r", "signout": "/l"}[act]
        try:
            subprocess.Popen(["shutdown", flags, "/t", "3"], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            return f"{act.capitalize()} scheduled in 3 seconds. Run 'shutdown /a' to cancel."
        except Exception as e:
            return f"Couldn't {act}: {e}"
    return f"Unknown power action '{action}'. Use lock, sleep, hibernate, shutdown, restart, or signout."


# ---------------------------------------------------------------- apps & windows

_START_MENU_DIRS = (
    os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs"),
    os.path.join(os.environ.get("ProgramData", ""), r"Microsoft\Windows\Start Menu\Programs"),
)
_SHORTCUT_DIRS = _START_MENU_DIRS + (
    os.path.join(_HOME, "Desktop"),
    os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"), "Desktop"),
)


def _start_menu_shortcuts() -> list[tuple[str, str]]:
    found = []
    for root_dir in _SHORTCUT_DIRS:
        if not root_dir or not os.path.isdir(root_dir):
            continue
        is_desktop = os.path.basename(root_dir).lower() == "desktop"
        for dirpath, dirs, files in os.walk(root_dir):
            if is_desktop:
                dirs[:] = []  # top-level Desktop shortcuts only
            for fn in files:
                if fn.lower().endswith((".lnk", ".url", ".appref-ms")):
                    found.append((os.path.splitext(fn)[0].strip().lower(), os.path.join(dirpath, fn)))
    return found


def _steam_games() -> list[tuple[str, str]]:
    """Return [(game_name, 'steam://rungameid/<id>'), ...] from standard Steam manifests."""
    steam_roots = [
        r"C:\Program Files (x86)\Steam",
        r"C:\Program Files\Steam",
    ]
    lib_dirs = []
    for sr in steam_roots:
        sa = os.path.join(sr, "steamapps")
        if os.path.isdir(sa):
            lib_dirs.append(sa)
        vdf = os.path.join(sa, "libraryfolders.vdf")
        if os.path.isfile(vdf):
            try:
                txt = open(vdf, "r", encoding="utf-8", errors="ignore").read()
                for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
                    p = os.path.join(m.group(1).replace("\\\\", "\\"), "steamapps")
                    if os.path.isdir(p) and p not in lib_dirs:
                        lib_dirs.append(p)
            except Exception:
                pass
    games = []
    seen = set()
    for ld in lib_dirs:
        for acf in glob.glob(os.path.join(ld, "appmanifest_*.acf")):
            try:
                txt = open(acf, "r", encoding="utf-8", errors="ignore").read()
                mid = re.search(r'"appid"\s+"(\d+)"', txt)
                mname = re.search(r'"name"\s+"([^"]+)"', txt)
                if not mid or not mname:
                    continue
                aid, gname = mid.group(1), mname.group(1).strip()
                if aid in seen or "redistributable" in gname.lower() or "steamworks" in gname.lower():
                    continue
                seen.add(aid)
                games.append((gname, f"steam://rungameid/{aid}"))
            except Exception:
                continue
    return sorted(games, key=lambda x: x[0].lower())


def list_installed_games(limit: int = 30) -> str:
    """List installed Steam games + desktop game-like shortcuts."""
    steam = _steam_games()
    lines = [f"- {name} (Steam)" for name, _ in steam[:limit]]
    if not lines:
        return "No Steam games found in standard Steam folders. You can still launch any Desktop or Start Menu shortcut by name with open_app."
    return "Installed Steam games:\n" + "\n".join(lines)


def open_installed_app(name: str) -> str | None:
    """Resolve Start Menu/Desktop shortcuts or installed Steam games and launch them."""
    q = (name or "").strip().lower()
    if not q or len(q) < 2:
        return None
    words = [w for w in re.split(r"\s+", q) if w]
    candidates = list(_start_menu_shortcuts()) + [(g.lower(), uri) for g, uri in _steam_games()]
    if not candidates:
        return None

    def _score(label: str) -> int:
        lab = label.lower().replace(" - shortcut", "").strip()
        if lab == q:
            return 100
        if lab.startswith(q) or q.startswith(lab):
            return 80
        if all(w in lab for w in words):
            return 60
        first = lab.split()[0] if lab.split() else ""
        if first and first == words[0]:
            return 40
        return 0

    ranked = sorted(((_score(lbl), lbl, path) for lbl, path in candidates), reverse=True)
    if not ranked or ranked[0][0] <= 0:
        return None
    _sc, label, path = ranked[0]
    try:
        os.startfile(path)
        return label.title()
    except Exception:
        return None


_BLOCKED_PS = re.compile(
    r"\b(?:format-volume|clear-disk|initialize-disk|diskpart|bcdedit|cipher\s+/w|stop-computer|restart-computer|"
    r"reg\s+delete|remove-item\b.{0,80}(?:c:\\$|c:\\windows|c:\\program\s+files|\*)|"
    r"rm\s+-rf\s+(?:/|c:)|del\s+/s\s+/q\s+c:\\|shutdown\s+/s|shutdown\s+/r)\b",
    re.IGNORECASE,
)


def run_powershell(command: str, reason: str = "", confirm_fn=None, timeout_s: int = 30) -> str:
    """Run a user-approved PowerShell command on localhost (never silent, blocks catastrophic ops)."""
    cmd = (command or "").strip()
    if not cmd:
        return "Empty command."
    if _BLOCKED_PS.search(cmd):
        return "Blocked: that command looks destructive (disk format, system folder delete, registry wipe, or reboot)."
    if confirm_fn is None:
        return "Blocked: no user confirmation dialog is wired up — refusing to run shell command silently."
    try:
        approved = bool(confirm_fn(cmd, (reason or "General PC task").strip()[:200]))
    except Exception as e:
        return f"Confirmation failed ({e}) — command not run."
    if not approved:
        return "User cancelled — command was NOT executed."
    try:
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
            capture_output=True,
            text=True,
            timeout=max(3, min(120, int(timeout_s))),
            creationflags=cflags,
        )
        out = (res.stdout or "").strip()
        err = (res.stderr or "").strip()
        parts = [f"Exit code: {res.returncode}"]
        if out:
            parts.append("STDOUT:\n" + out[:2400])
        if err:
            parts.append("STDERR:\n" + err[:1000])
        if not out and not err:
            parts.append("(no output)")
        return "\n".join(parts)
    except subprocess.TimeoutExpired:
        return f"Command timed out after {timeout_s}s."
    except Exception as e:
        return f"PowerShell error: {e}"


def _window_matches(substr: str) -> list[tuple[int, str]]:
    q = (substr or "").strip().lower()
    if not q:
        return []
    return [(hwnd, title) for hwnd, title in desktop.list_open_windows(limit=60) if q in title.lower()]


def window_control(action: str, title: str = "") -> str:
    """focus / maximize / minimize / restore / close a window matched by title substring."""
    act = (action or "").strip().lower()
    if act in ("focus", "switch", "activate"):
        return desktop.focus_window(title)
    if act not in ("maximize", "minimise", "minimize", "restore", "close"):
        return "Unknown window action. Use focus, maximize, minimize, restore, or close."
    matches = _window_matches(title)
    if not matches:
        return f"No open window matching '{title}'."
    hwnd, wtitle = matches[0]
    user32 = ctypes.windll.user32
    try:
        if act == "maximize":
            user32.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
            return f"Maximized '{wtitle}'."
        if act in ("minimise", "minimize"):
            user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
            return f"Minimized '{wtitle}'."
        if act == "restore":
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            return f"Restored '{wtitle}'."
        if act == "close":
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            time.sleep(0.3)
            return f"Closed '{wtitle}'."
    except Exception as e:
        return f"Couldn't {act} '{wtitle}': {e}"
    return "No action taken."


_PROTECTED_PROCS = {
    "system", "system idle process", "registry", "smss.exe", "csrss.exe", "wininit.exe",
    "services.exe", "lsass.exe", "winlogon.exe", "explorer.exe", "dwm.exe", "svchost.exe",
    "fontdrvhost.exe", "ctfmon.exe", "taskhostw.exe", "sihost.exe", "startmenuexperiencehost.exe",
    "searchhost.exe", "shellexperiencehost.exe", "textinputhost.exe", "applicationframehost.exe",
    "runtimebroker.exe", "python.exe", "pythonw.exe",
}


def close_app(app_name: str) -> str:
    q = (app_name or "").strip().lower()
    if not q:
        return "No app name provided."
    if q.endswith(".exe"):
        q = q[:-4]
    own = os.getpid()
    killed = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            name = (proc.info.get("name") or "").strip()
            low = name.lower()
            low_noext = low[:-4] if low.endswith(".exe") else low
            if proc.info["pid"] == own or low in _PROTECTED_PROCS:
                continue
            if low_noext == q or q == low_noext or (len(q) >= 4 and q in low_noext):
                proc.terminate()
                killed.append(name)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
        except Exception:
            continue
    if not killed:
        return f"No running app matched '{app_name}'."
    uniq = sorted(set(killed))
    return f"Closed {', '.join(uniq)} ({len(killed)} process{'es' if len(killed) != 1 else ''})."


# ---------------------------------------------------------------- files

def _unique_path(path: str) -> str:
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    for i in range(2, 1000):
        cand = f"{base}_{i}{ext}"
        if not os.path.exists(cand):
            return cand
    return path


def _resolve_save_path(path: str, default_dir: str, default_name: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        return os.path.join(default_dir, default_name)
    full = resolve_path(raw)
    if os.path.isdir(full) or raw.endswith(("/", "\\")):
        return os.path.join(full, default_name)
    return full


def file_op(action: str, path: str, dest: str = "", content: str = "", confirm: bool = False) -> str:
    """Filesystem helper: list/read/write/append/mkdir/copy/move/rename/delete/search."""
    act = (action or "").strip().lower()
    aliases = {
        "ls": "list", "dir": "list", "show": "list", "open_folder": "list",
        "cat": "read", "view": "read", "show_file": "read",
        "save": "write", "create": "write", "new": "write",
        "folder": "mkdir", "make_folder": "mkdir", "create_folder": "mkdir", "new_folder": "mkdir",
        "mv": "move", "rename": "rename", "cp": "copy",
        "rm": "delete", "remove": "delete", "trash": "delete",
        "find": "search", "find_files": "search",
    }
    act = aliases.get(act, act)
    full = resolve_path(path)

    if act == "search":
        base_dir = full if full and os.path.isdir(full) else _HOME
        terms = [t for t in re.split(r"\s+", (dest or "").strip().lower()) if t]
        if not terms:
            # path holds a filename pattern/q: search common folders
            terms = [t for t in re.split(r"\s+", (path or "").strip().lower()) if t]
            base_dir = _HOME
        if not terms:
            return "Tell me what filename to search for."
        skip_dirs = {"appdata", "node_modules", ".git", "venv", "__pycache__", "windows", "$recycle.bin", "program files", "program files (x86)"}
        hits = []
        import fnmatch
        for dirpath, dirs, files in os.walk(base_dir):
            dirs[:] = [d for d in dirs if d.lower() not in skip_dirs and not d.startswith(".")]
            depth = dirpath[len(base_dir):].count(os.sep)
            if depth > 5:
                dirs[:] = []
            for fn in files:
                low = fn.lower()
                if all((fnmatch.fnmatch(low, t) if ("*" in t or "?" in t) else (t in low)) for t in terms):
                    hits.append(os.path.join(dirpath, fn))
                    if len(hits) >= 15:
                        break
            if len(hits) >= 15:
                break
        if not hits:
            return f"No files matching '{' '.join(terms)}' under {base_dir}."
        return "Found:\n" + "\n".join(f"- {h}" for h in hits)

    if not full:
        return "No path provided."

    if act == "list":
        if not os.path.exists(full):
            return f"Path not found: {full}"
        if os.path.isfile(full):
            return f"{full} ({_fmt_size(os.path.getsize(full))})"
        entries = sorted(os.listdir(full))
        if not entries:
            return f"{full} is empty."
        lines = []
        for e in entries[:40]:
            p = os.path.join(full, e)
            if os.path.isdir(p):
                lines.append(f"[dir]  {e}/")
            else:
                try:
                    lines.append(f"[file] {e} ({_fmt_size(os.path.getsize(p))})")
                except OSError:
                    lines.append(f"[file] {e}")
        extra = f"\n...and {len(entries) - 40} more." if len(entries) > 40 else ""
        return f"Contents of {full} ({len(entries)} items):\n" + "\n".join(lines) + extra

    if act == "read":
        if not os.path.isfile(full):
            return f"File not found: {full}"
        if os.path.getsize(full) > 2_000_000:
            return f"{full} is too large to read here ({_fmt_size(os.path.getsize(full))})."
        try:
            with open(full, "r", encoding="utf-8", errors="replace") as f:
                txt = f.read(4000)
            return f"{os.path.basename(full)}:\n{txt}" + ("\n...(truncated)" if os.path.getsize(full) > 4000 else "")
        except Exception as e:
            return f"Couldn't read {full}: {e}"

    if act in ("write", "append"):
        if _write_blocked(full):
            return f"Blocked: won't modify system folders ({full})."
        try:
            os.makedirs(os.path.dirname(full) or ".", exist_ok=True)
            if act == "write" and os.path.exists(full) and not confirm:
                return f"{full} already exists. Ask to overwrite (confirm=true) or choose another filename."
            mode = "a" if act == "append" else "w"
            with open(full, mode, encoding="utf-8") as f:
                if mode == "a" and os.path.getsize(full) > 0:
                    f.write("\n")
                f.write(str(content or ""))
            words = len(re.findall(r"\S+", str(content or "")))
            return f"{'Appended to' if act == 'append' else 'Saved'} {full} ({words} words, {_fmt_size(os.path.getsize(full))})."
        except Exception as e:
            return f"Couldn't write {full}: {e}"

    if act == "mkdir":
        if _write_blocked(full):
            return f"Blocked: won't create folders in system locations ({full})."
        try:
            os.makedirs(full, exist_ok=True)
            return f"Folder ready: {full}"
        except Exception as e:
            return f"Couldn't create folder {full}: {e}"

    if act in ("copy", "move", "rename"):
        if not os.path.exists(full):
            return f"Source not found: {full}"
        dst = resolve_path(dest)
        if not dst:
            return f"Tell me the destination for '{os.path.basename(full)}'."
        if os.path.isdir(dst) and act != "rename":
            dst = os.path.join(dst, os.path.basename(full))
        if _write_blocked(dst):
            return f"Blocked: won't modify system folders ({dst})."
        try:
            os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
            if act == "copy":
                if os.path.isdir(full):
                    shutil.copytree(full, _unique_path(dst))
                else:
                    shutil.copy2(full, _unique_path(dst))
                return f"Copied {full} -> {dst}."
            if act == "rename":
                if os.path.exists(dst):
                    return f"Destination already exists: {dst}"
                os.rename(full, dst)
                return f"Renamed to {dst}."
            if os.path.exists(dst) and not confirm:
                return f"{dst} already exists. Ask to overwrite (confirm=true)."
            shutil.move(full, dst)
            return f"Moved {full} -> {dst}."
        except Exception as e:
            return f"Couldn't {act} {full}: {e}"

    if act == "delete":
        if _write_blocked(full):
            return f"Blocked: won't delete inside system folders ({full})."
        if not os.path.exists(full):
            return f"Not found: {full}"
        if not confirm:
            return f"Confirmation needed: ask the user to confirm deleting '{full}', then call file_op(action='delete', path='{full}', confirm=true)."
        try:
            from send2trash import send2trash
            send2trash(os.path.normpath(full))
            return f"Moved to Recycle Bin: {full}"
        except Exception as e:
            return f"Couldn't delete {full}: {e}"

    return "Unknown file action. Use list, read, write, append, mkdir, copy, move, rename, delete, or search."


# ---------------------------------------------------------------- Word / documents

def _count_words(text: str) -> int:
    return len(re.findall(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*", text or ""))


def _slug(title: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (title or "document").strip()).strip("_")[:48]
    return s or "document"


def _docs_dir() -> str:
    d = os.path.join(_HOME, "Documents", "HUE")
    os.makedirs(d, exist_ok=True)
    return d


def _write_docx_fallback(text: str, path: str) -> None:
    """Minimal valid .docx writer (fallback if Word COM is unavailable)."""
    from xml.sax.saxutils import escape
    paras = "".join(
        f"<w:p><w:r><w:t xml:space=\"preserve\">{escape(line)}</w:t></w:r></w:p>"
        for line in (text or "").splitlines() or [""]
    )
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{paras}</w:body></w:document>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("word/document.xml", doc_xml)


def word_write(text: str, title: str = "HUE Document", save_path: str = "", open_visible: bool = True) -> str:
    """Create a real Microsoft Word document with `text` and leave it open on screen."""
    text = (text or "").strip()
    if not text:
        return "Nothing to write."
    if not save_path:
        save_path = _unique_path(os.path.join(_docs_dir(), f"{_slug(title)}.docx"))
    else:
        save_path = _resolve_save_path(save_path, _docs_dir(), f"{_slug(title)}.docx")
        if not save_path.lower().endswith((".docx", ".doc", ".rtf", ".txt")):
            save_path += ".docx"
        if os.path.exists(save_path) and not save_path.lower().endswith(".docx"):
            save_path = _unique_path(save_path)
    try:
        os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)
    except Exception:
        pass
    py_words = _count_words(text)
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = bool(open_visible)
            word.DisplayAlerts = 0
            doc = word.Documents.Add()
            try:
                doc.Content.Text = text
            except Exception:
                word.Selection.TypeText(text)
            try:
                doc.ComputeStatistics(0)  # wdStatisticWords
                wc = int(doc.ComputeStatistics(0))
            except Exception:
                wc = py_words
            doc.SaveAs2(os.path.abspath(save_path))
            try:
                doc.Activate()
            except Exception:
                pass
            return f"Opened Microsoft Word and wrote \"{title}\" — saved to {os.path.abspath(save_path)} ({wc} words)."
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass
    except Exception as e:
        # Fallback: write a valid .docx without Word, then open it
        try:
            target = save_path if save_path.lower().endswith(".docx") else save_path + ".docx"
            if os.path.exists(target):
                target = _unique_path(target)
            _write_docx_fallback(text, target)
            if open_visible:
                os.startfile(target)
            return f"Word COM wasn't available ({str(e)[:70]}), so I saved a .docx at {target} ({py_words} words) and opened it."
        except Exception as e2:
            return f"Couldn't create the Word document: {e2}"


def notepad_write(text: str, title: str = "HUE Note", save_path: str = "", open_visible: bool = True) -> str:
    text = (text or "").strip()
    if not text:
        return "Nothing to write."
    if not save_path:
        save_path = _unique_path(os.path.join(_docs_dir(), f"{_slug(title)}.txt"))
    else:
        save_path = _resolve_save_path(save_path, _docs_dir(), f"{_slug(title)}.txt")
        if not save_path.lower().endswith(".txt"):
            save_path += ".txt"
    try:
        os.makedirs(os.path.dirname(save_path) or ".", exist_ok=True)
        with open(save_path, "w", encoding="utf-8") as f:
            f.write(text)
        if open_visible:
            subprocess.Popen(["notepad.exe", os.path.abspath(save_path)])
        return f"Wrote \"{title}\" to {os.path.abspath(save_path)} ({_count_words(text)} words)" + (" and opened it in Notepad." if open_visible else ".")
    except Exception as e:
        return f"Couldn't write the note: {e}"


def write_document(topic: str, words: int = 50, kind: str = "essay", app: str = "word",
                   title: str = "", content: str = "", save_path: str = "", save: bool = True) -> str:
    """Draft constrained text (or use given content) and write it into Word / Notepad."""
    try:
        target_words = max(5, min(2000, int(words)))
    except (TypeError, ValueError):
        target_words = 50
    topic = (topic or "").strip()
    kind = (kind or "essay").strip().lower()
    app_l = (app or "word").strip().lower()

    text = (content or "").strip()
    if not text:
        if not topic:
            return "Tell me what topic to write about."
        if not _draft_fn:
            return "No text drafter is wired up right now — give me the exact text to write instead."
        prompt = (
            f"Write a {kind} about: {topic}\n"
            f"HARD LIMIT: {target_words} words (aim for {target_words} words, within +/- 3 words). "
            f"Plain prose only, no title, no markdown, no bullet points, no commentary."
        )
        last = ""
        best = ""
        best_diff = 10 ** 9
        for attempt in range(3):
            try:
                cand = str(_draft_fn(prompt, target_words) or "").strip()
            except Exception as e:
                return f"Couldn't draft the {kind}: {e}"
            cand = re.sub(r"\s+", " ", cand).strip().strip('"')
            n = _count_words(cand)
            diff = abs(n - target_words)
            if diff < best_diff:
                best, best_diff = cand, diff
            last = cand
            if diff <= max(2, int(target_words * 0.06)):
                break
            prompt += f"\nThe previous draft had {n} words, not {target_words}. Rewrite it to be exactly about {target_words} words."
        text = best or last
        if not text:
            return "The drafter returned nothing."
        if target_words >= 20 and abs(_count_words(text) - target_words) > max(5, int(target_words * 0.2)):
            # Last resort: trim/pad to the requested count with simple word slicing is worse than honesty — just report actual.

            pass
    wc = _count_words(text)
    if not title:
        title = f"{kind.title()} - {topic or 'Document'}"[:70]
    if not save:
        save_path = ""
    if app_l in ("notepad", "note", "txt", "text"):
        return notepad_write(text, title=title, save_path=save_path)
    return word_write(text, title=title, save_path=save_path)


# ---------------------------------------------------------------- startup helpers

def open_known_or_start_menu(name: str) -> str | None:
    """Try Start Menu shortcut resolution for any installed app."""
    label = open_installed_app(name)
    if label:
        return f"Opened {label}." if not label.lower().endswith("opened") else label
    return None
