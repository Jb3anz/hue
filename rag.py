"""Offline local SQLite FTS5 RAG (file & note search) for H.U.E.

Zero VRAM, zero external dependencies, instant BM25 search across local notes,
code, and project folders. Skips venv/.git/__pycache__/node_modules/binaries.
"""
import os
import re
import sqlite3
import threading
import time

import hue_paths

BASE_DIR = hue_paths.app_dir()
DB_PATH = os.path.join(BASE_DIR, "rag.db")
NOTES_DIR = os.path.join(BASE_DIR, "notes")

ALLOWED_EXTS = {
    ".md", ".txt", ".py", ".js", ".ts", ".json", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".csv", ".log", ".html", ".css", ".ps1",
    ".bat", ".sh", ".rst", ".sql",
}
SKIP_DIRS = {
    "venv", ".venv", "__pycache__", ".git", "node_modules", "dist", "build",
    ".cache", "backup", "backup-2026-12-25", "pretrained_models_nano_bpe",
    "chatterbox_output_nano_bpe", "preprocess_nano_bpe", "FileBasedDataset",
    "MyTTSDataset", "site-packages",
}
MAX_FILE_BYTES = 1_500_000
CHUNK_SIZE = 900
CHUNK_OVERLAP = 120

_lock = threading.RLock()
os.makedirs(NOTES_DIR, exist_ok=True)


def _connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sources (
            path TEXT PRIMARY KEY,
            added_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            mtime REAL NOT NULL,
            size INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
        USING fts5(path UNINDEXED, chunk_idx UNINDEXED, text, tokenize='porter unicode61')
    """)
    conn.execute(
        "INSERT OR IGNORE INTO sources (path, added_at) VALUES (?, ?)",
        (os.path.abspath(NOTES_DIR), time.time()),
    )
    conn.commit()
    return conn


_db = _connect()


def list_sources() -> list[str]:
    with _lock:
        return [r[0] for r in _db.execute("SELECT path FROM sources ORDER BY added_at").fetchall()]


def add_folder(path: str) -> tuple[bool, str]:
    full = os.path.abspath(os.path.expanduser(path.strip().strip('"')))
    if not os.path.isdir(full):
        return False, f"Folder not found: {full}"
    with _lock:
        _db.execute("INSERT OR IGNORE INTO sources (path, added_at) VALUES (?, ?)", (full, time.time()))
        _db.commit()
    stats = index_all()
    return True, f"Added {full} (indexed {stats['updated']} files, {stats['total_chunks']} chunks)."


def remove_folder(path: str) -> bool:
    full = os.path.abspath(path)
    with _lock:
        cur = _db.execute("DELETE FROM sources WHERE path = ?", (full,))
        prefix = full.rstrip("\\/") + os.sep
        for (fp,) in _db.execute("SELECT path FROM files").fetchall():
            if fp == full or fp.startswith(prefix):
                _db.execute("DELETE FROM chunks_fts WHERE path = ?", (fp,))
                _db.execute("DELETE FROM files WHERE path = ?", (fp,))
        _db.commit()
        return cur.rowcount > 0


def is_allowed_path(path: str) -> bool:
    full = os.path.abspath(path)
    for root in list_sources():
        rp = os.path.abspath(root).rstrip("\\/")
        if full == rp or full.startswith(rp + os.sep):
            return True
    return False


def _chunk_text(text: str) -> list[str]:
    text = text.replace("\r\n", "\n").strip()
    if not text:
        return []
    chunks = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + CHUNK_SIZE)
        if end < n:
            # Prefer clean line/sentence cut
            br = text.rfind("\n", start + CHUNK_SIZE // 2, end)
            if br == -1:
                br = text.rfind(" ", start + CHUNK_SIZE // 2, end)
            if br != -1:
                end = br
        piece = text[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return chunks


def index_all() -> dict:
    """Incrementally index all registered folders (fast mtime check)."""
    seen = set()
    updated = 0
    removed = 0

    for root in list_sources():
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d for d in dirnames
                if d not in SKIP_DIRS and not d.startswith(".") and not d.lower().startswith("backup")
            ]
            for fn in filenames:
                ext = os.path.splitext(fn)[1].lower()
                if ext not in ALLOWED_EXTS:
                    continue
                fp = os.path.abspath(os.path.join(dirpath, fn))
                try:
                    st = os.stat(fp)
                except OSError:
                    continue
                if st.st_size == 0 or st.st_size > MAX_FILE_BYTES:
                    continue
                seen.add(fp)
                with _lock:
                    row = _db.execute("SELECT mtime, size FROM files WHERE path = ?", (fp,)).fetchone()
                if row and abs(row[0] - st.st_mtime) < 0.01 and row[1] == st.st_size:
                    continue
                try:
                    with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                        content = f.read()
                except OSError:
                    continue
                chunks = _chunk_text(content)
                with _lock:
                    _db.execute("DELETE FROM chunks_fts WHERE path = ?", (fp,))
                    for i, ch in enumerate(chunks):
                        _db.execute(
                            "INSERT INTO chunks_fts (path, chunk_idx, text) VALUES (?, ?, ?)",
                            (fp, i, ch),
                        )
                    _db.execute(
                        "INSERT OR REPLACE INTO files (path, mtime, size) VALUES (?, ?, ?)",
                        (fp, st.st_mtime, st.st_size),
                    )
                    _db.commit()
                updated += 1

    with _lock:
        for (fp,) in _db.execute("SELECT path FROM files").fetchall():
            if fp not in seen:
                _db.execute("DELETE FROM chunks_fts WHERE path = ?", (fp,))
                _db.execute("DELETE FROM files WHERE path = ?", (fp,))
                removed += 1
        _db.commit()
        total_files = _db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        total_chunks = _db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]

    return {
        "updated": updated,
        "removed": removed,
        "total_files": int(total_files),
        "total_chunks": int(total_chunks),
    }


def index_file(fp: str):
    fp = os.path.abspath(fp)
    if not os.path.isfile(fp):
        return
    try:
        st = os.stat(fp)
        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
            chunks = _chunk_text(f.read())
    except OSError:
        return
    with _lock:
        _db.execute("DELETE FROM chunks_fts WHERE path = ?", (fp,))
        for i, ch in enumerate(chunks):
            _db.execute(
                "INSERT INTO chunks_fts (path, chunk_idx, text) VALUES (?, ?, ?)",
                (fp, i, ch),
            )
        _db.execute(
            "INSERT OR REPLACE INTO files (path, mtime, size) VALUES (?, ?, ?)",
            (fp, st.st_mtime, st.st_size),
        )
        _db.commit()


def stats() -> dict:
    with _lock:
        files = _db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        chunks = _db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
        sources = _db.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
    return {"sources": int(sources), "files": int(files), "chunks": int(chunks)}


def search(query: str, limit: int = 5) -> list[dict]:
    """Return top BM25 matches across all indexed notes and project files."""
    tokens = [t for t in re.findall(r"[A-Za-z0-9_]+", query or "") if len(t) >= 2]
    if not tokens:
        return []
    fts_q = " OR ".join(f'"{t}"*' for t in tokens[:10])
    with _lock:
        try:
            rows = _db.execute(
                "SELECT path, chunk_idx, text, bm25(chunks_fts) AS score "
                "FROM chunks_fts WHERE chunks_fts MATCH ? "
                "ORDER BY score LIMIT ?",
                (fts_q, int(limit)),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    return [
        {
            "path": r[0],
            "file": os.path.basename(r[0]),
            "chunk": int(r[1]),
            "excerpt": r[2][:700],
        }
        for r in rows
    ]
