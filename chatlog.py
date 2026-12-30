"""Persistent chat transcript storage in SQLite for H.U.E.

Stores full chat messages (`user`, `assistant`, `chip`) in chat_history.db so
reopening H.U.E. shows your actual last conversation bubbles instead of a blank
window. Zero extra dependencies.
"""
import os
import sqlite3
import threading
import time

import hue_paths

DB_PATH = os.path.join(hue_paths.app_dir(), "chat_history.db")
_lock = threading.RLock()


def _connect():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role TEXT NOT NULL,
            text TEXT NOT NULL,
            ts TEXT NOT NULL,
            created_at REAL NOT NULL
        )
    """)
    conn.commit()
    return conn


_db = _connect()


def add(role: str, text: str, ts: str):
    if not text or not text.strip():
        return
    with _lock:
        _db.execute(
            "INSERT INTO messages (role, text, ts, created_at) VALUES (?, ?, ?, ?)",
            (role, text.strip(), ts, time.time()),
        )
        # Keep latest 400 rows so the DB stays tiny forever
        _db.execute(
            "DELETE FROM messages WHERE id NOT IN (SELECT id FROM messages ORDER BY id DESC LIMIT 400)"
        )
        _db.commit()


def recent(limit: int = 30) -> list[dict]:
    with _lock:
        rows = _db.execute(
            "SELECT role, text, ts FROM messages ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [{"role": r[0], "text": r[1], "ts": r[2]} for r in reversed(rows)]


def clear():
    with _lock:
        _db.execute("DELETE FROM messages")
        _db.commit()
