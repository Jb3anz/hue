"""Centralized path resolution for both source runs and PyInstaller frozen EXEs."""
import os
import sys


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> str:
    """Writable app root: folder containing HUE.exe when frozen, or hue-ai/ from source."""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def bundle_dir() -> str:
    """Read-only bundled resources root (templates/, static/)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return os.path.abspath(meipass)
    return app_dir()


def find_dir(rel_path: str, env_var: str = "", fallback: str = "", must_have: str = "") -> str:
    """Locate an external folder (e.g. 'voicelab', 'models/qwen35-35b-a3b').

    Checks env override first, then walks up from app_dir() and cwd so
    `dist/HUE/HUE.exe` automatically finds sibling folders in the project root.
    When `must_have` is set, only matches directories containing that relative path.
    """
    def _matches(p: str) -> bool:
        return os.path.isdir(p) and (not must_have or os.path.exists(os.path.join(p, must_have)))

    if env_var:
        override = os.environ.get(env_var, "").strip()
        if override and _matches(override):
            return os.path.abspath(override)

    seen: set[str] = set()
    for start in (app_dir(), os.getcwd()):
        cur = os.path.abspath(start)
        for _ in range(5):
            if cur not in seen:
                seen.add(cur)
                cand = os.path.join(cur, rel_path)
                if _matches(cand):
                    return os.path.abspath(cand)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

    if fallback:
        return os.path.abspath(fallback)
    return os.path.abspath(os.path.join(app_dir(), rel_path))
