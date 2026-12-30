"""Smart persistent SQLite + FTS5 memory engine for H.U.E.

Features:
- Categorized memories (identity, preference, project, habit, correction, fact, boundary, bit)
- `status` column: active / pending (smart memory gate decides)
- Trust tiers: boundary >= 0.70 active, stable >= 0.85 active, bit >= 0.92 active,
  else >= 0.60 pending (boundary >= 0.50 pending), below dropped
- FTS5 keyword recall + core profile recall + usage tracking (importance / recency)
- Safe automatic migration from legacy `facts` table + `status` column migration
- Non-blocking background learner (LLM memory gate) that extracts takeaways with confidence
- Pending review queue: pending_rows / pending_count / approve / reject / keep
- Rolling session episode summaries so H.U.E. remembers past conversations
- Dynamic vocabulary hint export for faster-whisper hotwords / initial_prompt
"""
import json
import os
import queue
import re
import sqlite3
import threading
import time

import hue_paths
import llm_backend
import ollama

DB_PATH = os.path.join(hue_paths.app_dir(), "memory.db")
VALID_CATEGORIES = ("identity", "preference", "project", "habit", "correction", "fact", "boundary", "bit")

# ---- Smart memory trust tiers ----
# (min confidence for ACTIVE) per category; anything below active-threshold but at/above
# pending-threshold becomes PENDING (user must approve); below pending-threshold is dropped.
_ACTIVE_THRESH = {"boundary": 0.70, "bit": 0.92}          # boundary & bit are strict
_PENDING_THRESH = {"boundary": 0.50, "bit": 0.60}         # minimum to even hold for review
_DEFAULT_ACTIVE = 0.85                                     # "stable" memories
_DEFAULT_PENDING = 0.60

# Sensitive terms that may ONLY be stored via a `boundary` memory (never as normal fact).
_SENSITIVE_TERMS = re.compile(
    r"\b(?:password|passwd|pin|ssn|social security|credit card|bank account|"
    r"address|phone number|email|2fa|two.?factor|authenticator|secret key|"
    r"api key|token|credentials|login|username)\b",
    re.IGNORECASE,
)

_db_lock = threading.RLock()
_learn_queue = queue.Queue()
_worker_started = False
_stopping = threading.Event()
_ollama_lock = None  # optional shared threading.Lock injected by GUI/main
_on_learned = None   # optional callback fn(summary_str)
_num_ctx_fn = None   # optional callable returning active model's num_ctx
auto_learn_enabled = False  # Explicit-only by default so typos never pollute memory.db
_smart_memory = True          # Smart memory gate ON by default (persisted)
_smart_memory_path = os.path.join(hue_paths.app_dir(), "smart_memory.state")

db = None


def set_ollama_lock(lock):
    global _ollama_lock
    _ollama_lock = lock


def set_num_ctx_provider(fn):
    global _num_ctx_fn
    _num_ctx_fn = fn


def _active_ctx() -> int:
    if _num_ctx_fn:
        try:
            return int(_num_ctx_fn())
        except Exception:
            pass
    return 4096


def set_on_learned(cb):
    global _on_learned
    _on_learned = cb


def set_smart_memory(on: bool):
    global _smart_memory
    _smart_memory = bool(on)
    try:
        with open(_smart_memory_path, "w", encoding="utf-8") as f:
            f.write("1" if _smart_memory else "0")
    except Exception:
        pass


def smart_memory_enabled() -> bool:
    return _smart_memory


def _load_smart_memory_state():
    global _smart_memory
    try:
        with open(_smart_memory_path, "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v in ("0", "false", "off", "no"):
                _smart_memory = False
            elif v in ("1", "true", "on", "yes"):
                _smart_memory = True
    except Exception:
        pass


_load_smart_memory_state()


def _now() -> float:
    return time.time()


def _status_for(category: str, confidence: float) -> str:
    """Decide active vs pending based on trust tier."""
    conf = max(0.0, min(1.0, float(confidence or 0.0)))
    cat = (category or "fact").strip().lower()
    active_th = _ACTIVE_THRESH.get(cat, _DEFAULT_ACTIVE)
    pending_th = _PENDING_THRESH.get(cat, _DEFAULT_PENDING)
    if conf >= active_th:
        return "active"
    if conf >= pending_th:
        return "pending"
    return "drop"


def _init_db(path: str = DB_PATH):
    global db
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL DEFAULT 'fact',
            content TEXT NOT NULL,
            importance INTEGER NOT NULL DEFAULT 3,
            confidence REAL NOT NULL DEFAULT 0.85,
            status TEXT NOT NULL DEFAULT 'active',
            source TEXT NOT NULL DEFAULT 'auto',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            last_used_at REAL,
            use_count INTEGER NOT NULL DEFAULT 0
        )
    """)
    # Migration: add `status` column to legacy databases that lack it.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    if "status" not in cols:
        conn.execute("ALTER TABLE memories ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")
    conn.execute("""
        CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts
        USING fts5(content, category, content='memories', content_rowid='id')
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
            INSERT INTO memories_fts(rowid, content, category)
            VALUES (new.id, new.content, new.category);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
            INSERT INTO memories_fts(memories_fts, rowid, content, category)
            VALUES ('delete', old.id, old.content, old.category);
        END
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
            INSERT INTO memories_fts(memories_fts, rowid, content, category)
            VALUES ('delete', old.id, old.content, old.category);
            INSERT INTO memories_fts(rowid, content, category)
            VALUES (new.id, new.content, new.category);
        END
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS episodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            summary TEXT NOT NULL,
            mood TEXT NOT NULL DEFAULT 'casual',
            created_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stats (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)
    # One-time migration from legacy `facts` table — mark done so deleting all
    # memories never resurrects old legacy rows on restart!
    migrated = conn.execute("SELECT value FROM stats WHERE key='legacy_migrated'").fetchone()
    if not migrated:
        has_legacy = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='facts'"
        ).fetchone()
        if has_legacy:
            existing_new = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            if existing_new == 0:
                now = _now()
                for _, fact in conn.execute("SELECT id, fact FROM facts ORDER BY id"):
                    f = (fact or "").strip()
                    if f:
                        conn.execute(
                            "INSERT INTO memories (category, content, importance, confidence, status, source, created_at, updated_at) "
                            "VALUES (?, ?, ?, ?, 'active', 'legacy', ?, ?)",
                            ("fact", f, 3, 0.75, now, now),
                        )
        conn.execute("INSERT OR REPLACE INTO stats (key, value) VALUES ('legacy_migrated', '1')")
    conn.commit()
    db = conn


_init_db()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9\s]", "", s.lower()).strip()


def _similar(a: str, b: str) -> bool:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return True
    wa, wb = set(na.split()), set(nb.split())
    if not wa or not wb:
        return False
    overlap = len(wa & wb) / min(len(wa), len(wb))
    return overlap >= 0.8 and len(wa & wb) >= 2


def _sensitive_only_boundary(content: str, category: str) -> bool:
    """True if content contains sensitive terms but category is not `boundary`."""
    if category == "boundary":
        return False
    return bool(_SENSITIVE_TERMS.search(content or ""))


def rows(category: str = None, search: str = None, include_pending: bool = False) -> list[tuple]:
    """Return list of (id, category, content, importance, use_count, source).

    By default only `status='active'` rows are returned. Set include_pending=True
    to also surface pending-review memories.
    """
    with _db_lock:
        where = []
        params = []
        if not include_pending:
            where.append("status = 'active'")
        if category and category in VALID_CATEGORIES:
            where.append("category = ?")
            params.append(category)
        sql = "SELECT id, category, content, importance, use_count, source FROM memories"
        if search and search.strip():
            tokens = re.findall(r"[A-Za-z0-9_]+", search)
            if tokens:
                q = " OR ".join(f'"{t}"*' for t in tokens[:8])
                try:
                    return db.execute(
                        f"SELECT m.id, m.category, m.content, m.importance, m.use_count, m.source "
                        f"FROM memories_fts f JOIN memories m ON m.id = f.rowid "
                        f"WHERE {' AND '.join(where)} AND memories_fts MATCH ? "
                        f"ORDER BY bm25(memories_fts), m.importance DESC LIMIT 50",
                        tuple(params + [q]),
                    ).fetchall()
                except sqlite3.OperationalError:
                    where.append("content LIKE ?")
                    params.append(f"%{search.strip()}%")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY importance DESC, updated_at DESC"
        try:
            return db.execute(sql, tuple(params)).fetchall()
        except sqlite3.OperationalError:
            return []


def count(include_pending: bool = False) -> int:
    with _db_lock:
        where = "" if include_pending else "WHERE status = 'active'"
        return int(db.execute(f"SELECT COUNT(*) FROM memories {where}").fetchone()[0])


def pending_rows() -> list[tuple]:
    """Return pending-review memories: (id, category, content, importance, confidence, source, created_at)."""
    with _db_lock:
        return db.execute(
            "SELECT id, category, content, importance, confidence, source, created_at "
            "FROM memories WHERE status = 'pending' ORDER BY importance DESC, created_at DESC"
        ).fetchall()


def pending_count() -> int:
    with _db_lock:
        return int(db.execute("SELECT COUNT(*) FROM memories WHERE status = 'pending'").fetchone()[0])


def approve(mem_id: int) -> bool:
    """Approve a pending memory -> active."""
    with _db_lock:
        cur = db.execute("UPDATE memories SET status='active', updated_at=? WHERE id=? AND status='pending'", (_now(), int(mem_id)))
        db.commit()
        return cur.rowcount > 0


def reject(mem_id: int) -> bool:
    """Reject (delete) a pending memory."""
    return delete(int(mem_id))


def keep(mem_id: int) -> bool:
    """Alias for approve (keeps a pending memory as active)."""
    return approve(mem_id)


def add(content: str, category: str = "fact", importance: int = 3, source: str = "auto",
        confidence: float = 0.85, replaces_id=None, status: str = None) -> tuple[str, int]:
    """Insert or update a memory with deduplication. Returns (action, id).

    If `status` is not given, it is derived from the trust tier (`_status_for`).
    """
    content = re.sub(r"\s+", " ", (content or "").strip())
    if not content or len(content) < 3:
        return ("skip", -1)
    if category not in VALID_CATEGORIES:
        category = "fact"
    importance = max(1, min(5, int(importance)))
    conf = max(0.0, min(1.0, float(confidence or 0.85)))
    # Sensitive terms may ONLY live in `boundary`.
    if _sensitive_only_boundary(content, category):
        return ("blocked", -1)
    derived_status = _status_for(category, conf) if status is None else status
    if derived_status == "drop":
        return ("drop", -1)
    now = _now()

    with _db_lock:
        if replaces_id is not None:
            try:
                rid = int(replaces_id)
                cur = db.execute(
                    "UPDATE memories SET category=?, content=?, importance=?, confidence=?, status=?, updated_at=?, source=? WHERE id=?",
                    (category, content, importance, conf, derived_status, now, source, rid),
                )
                if cur.rowcount:
                    db.commit()
                    return ("updated", rid)
            except (TypeError, ValueError):
                pass

        # Deduplicate against existing entries
        existing = db.execute("SELECT id, content, importance, category FROM memories").fetchall()
        for eid, ec, eimp, ecat in existing:
            if _similar(content, ec):
                if source in ("explicit", "correction") or len(content) >= len(ec) or importance > eimp:
                    db.execute(
                        "UPDATE memories SET category=?, content=?, importance=?, confidence=?, status=?, updated_at=?, source=? WHERE id=?",
                        (category if ecat == "fact" or source != "auto" else ecat,
                         content, max(eimp, importance), conf, derived_status, now, source, eid),
                    )
                    db.commit()
                    return ("updated", eid)
                return ("dup", eid)

        cur = db.execute(
            "INSERT INTO memories (category, content, importance, confidence, status, source, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (category, content, importance, conf, derived_status, source, now, now),
        )
        db.commit()
        return ("added", int(cur.lastrowid))


def delete(mem_id: int) -> bool:
    with _db_lock:
        cur = db.execute("DELETE FROM memories WHERE id = ?", (int(mem_id),))
        db.commit()
        return cur.rowcount > 0


def delete_matching(query: str) -> int:
    hits = rows(search=query, include_pending=True)
    if not hits:
        return 0
    with _db_lock:
        for h in hits:
            db.execute("DELETE FROM memories WHERE id = ?", (h[0],))
        db.commit()
    return len(hits)


def bump_interaction() -> int:
    with _db_lock:
        row = db.execute("SELECT value FROM stats WHERE key='turns'").fetchone()
        n = int(row[0]) + 1 if row else 1
        db.execute("INSERT OR REPLACE INTO stats (key, value) VALUES ('turns', ?)", (str(n),))
        db.commit()
        return n


def recall(query: str = "", core_limit: int = 10, rel_limit: int = 6) -> list[tuple]:
    """Return active core profile memories + FTS5 matches relevant to `query` (pending excluded)."""
    chosen = {}
    with _db_lock:
        core = db.execute(
            "SELECT id, category, content, importance FROM memories "
            "WHERE status='active' "
            "ORDER BY (CASE category WHEN 'correction' THEN 3 WHEN 'identity' THEN 2 WHEN 'preference' THEN 1 ELSE 0 END) DESC, "
            "importance DESC, updated_at DESC LIMIT ?",
            (core_limit,),
        ).fetchall()
        for r in core:
            chosen[r[0]] = r

    if query and query.strip():
        hits = rows(search=query, include_pending=False)[:rel_limit]
        for h in hits:
            chosen[h[0]] = (h[0], h[1], h[2], h[3])

    now = _now()
    if chosen:
        with _db_lock:
            for mid in chosen:
                db.execute(
                    "UPDATE memories SET last_used_at=?, use_count=use_count+1 WHERE id=?",
                    (now, mid),
                )
            db.commit()
    return list(chosen.values())


def recent_episodes(limit: int = 2) -> list[str]:
    with _db_lock:
        rs = db.execute(
            "SELECT summary FROM episodes ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [r[0] for r in reversed(rs)]


def episodes_rows() -> list[tuple]:
    with _db_lock:
        return db.execute(
            "SELECT id, mood, summary FROM episodes ORDER BY id DESC"
        ).fetchall()


def episode_count() -> int:
    with _db_lock:
        return int(db.execute("SELECT COUNT(*) FROM episodes").fetchone()[0])


def delete_episode(ep_id: int) -> bool:
    with _db_lock:
        cur = db.execute("DELETE FROM episodes WHERE id = ?", (int(ep_id),))
        db.commit()
        return cur.rowcount > 0


def clear_all_memories() -> tuple[int, int]:
    """Wipe BOTH saved memories and session notes cleanly (active + pending)."""
    with _db_lock:
        m = db.execute("DELETE FROM memories").rowcount
        e = db.execute("DELETE FROM episodes").rowcount
        db.execute("INSERT OR REPLACE INTO stats (key, value) VALUES ('legacy_migrated', '1')")
        db.commit()
        return m, e


def clear_episodes() -> int:
    with _db_lock:
        cur = db.execute("DELETE FROM episodes")
        db.commit()
        return cur.rowcount


_GREETING_ONLY = re.compile(
    r"^(?:hi+|hey+|hello+|yo+|sup|wa+s+u+p+|what'?s up|yo\s+wa+s+u+p+|good (?:morning|afternoon|evening)|howdy)[\s!.,?]*$",
    re.IGNORECASE,
)


def _boundary_block(query: str) -> str:
    """Hard-rule boundary memories first so they always constrain behavior."""
    with _db_lock:
        b = db.execute(
            "SELECT content FROM memories WHERE category='boundary' AND status='active' "
            "ORDER BY importance DESC, updated_at DESC LIMIT 12"
        ).fetchall()
    if not b:
        return ""
    return "HARD RULES (never violate): " + "; ".join(r[0] for r in b)


def _top_bits(limit: int = 2) -> str:
    with _db_lock:
        bits = db.execute(
            "SELECT content FROM memories WHERE category='bit' AND status='active' "
            "ORDER BY importance DESC, updated_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    if not bits:
        return ""
    return "Optional context (never force): " + "; ".join(r[0] for r in bits)


def facts(query: str = "") -> str:
    """Build compact memory block injected into H.U.E.'s system prompt.

    - Boundaries are injected FIRST as hard rules on EVERY non-greeting turn.
    - Normal memories are FILTERED OUT when they touch a boundary topic (boundary wins).
    - Greeting path injects boundaries + up to 2 bits ('optional, never force').
    - Session summaries injected only when the user references earlier chats.
    """
    clean_q = (query or "").replace("(shouting) ", "").replace("(quietly) ", "").strip()
    parts = []

    if _GREETING_ONLY.match(clean_q):
        # Greeting: boundaries + up to 2 bits only, optional never force.
        b = _boundary_block("")
        if b:
            parts.append(b)
        bits = _top_bits(2)
        if bits:
            parts.append(bits)
        return ("\n\n" + "\n".join(parts)) if parts else ""

    # Non-greeting: boundaries first as hard rules.
    b = _boundary_block(clean_q)
    if b:
        parts.append(b)

    # Gather normal (non-boundary) active memories relevant to the query.
    items = recall(clean_q)
    # Boundary topics mentioned in active boundaries -> filter out normal memories on those topics.
    boundary_topics = []
    with _db_lock:
        boundary_topics = [r[0] for r in db.execute(
            "SELECT content FROM memories WHERE category='boundary' AND status='active' LIMIT 12"
        ).fetchall()]

    corrections = []
    others = []
    for mid, cat, c, imp in items:
        if cat == "correction":
            corrections.append(c)
            continue
        # Skip normal memories whose content overlaps a boundary topic (boundary wins).
        skip = False
        clow = c.lower()
        for bt in boundary_topics:
            bwords = set(re.findall(r"[a-z0-9]{4,}", bt.lower()))
            cwords = set(re.findall(r"[a-z0-9]{4,}", clow))
            if bwords and bwords & cwords:
                skip = True
                break
        if skip:
            continue
        others.append((cat, c))

    if corrections:
        parts.append("Quiet style rules the user asked for: " + "; ".join(corrections))
    if others:
        formatted = "; ".join(f"[{cat}] {c}" for cat, c in others[:10])
        parts.append("Background notes about the user (do NOT mention unless directly relevant): " + formatted)

    # Inject past-session summaries ONLY when user references earlier chats
    if re.search(r"\b(last time|earlier|yesterday|before|previous|we worked|we talked|remember when|last project|last session)\b", clean_q, re.I):
        eps = recent_episodes(2)
        if eps:
            parts.append("Previous session notes: " + " | ".join(eps))

    return ("\n\n" + "\n".join(parts)) if parts else ""


def vocab_hint() -> str:
    """Build dynamic domain vocabulary string for Whisper transcription."""
    base = ["H.U.E.", "Blender", "Python", "Ollama", "Chatterbox", "RTX 5060", "PowerShell", "SQLite"]
    extra = []
    with _db_lock:
        rs = db.execute(
            "SELECT content FROM memories WHERE category IN ('project', 'fact', 'identity', 'boundary') "
            "AND status='active' "
            "ORDER BY importance DESC, updated_at DESC LIMIT 20"
        ).fetchall()
    seen = {w.lower() for w in base}
    for (text,) in rs:
        for tok in re.findall(r"\b[A-Za-z][A-Za-z0-9_.\-]{2,}\b", text):
            low = tok.lower()
            if low in seen:
                continue
            if any(ch.isupper() or ch.isdigit() or ch in "_.-" for ch in tok):
                extra.append(tok)
                seen.add(low)
            if len(extra) >= 14:
                break
        if len(extra) >= 14:
            break
    return ", ".join(base + extra)


# ---- LLM memory gate (replaces the old fixed LEARN_RULES) ----
LEARN_RULES = """You are H.U.E.'s smart memory gate. Extract durable personal facts from the user's message.
Return JSON only: {"add": [{"category":"identity|preference|project|habit|correction|fact|boundary|bit","content":"short fact","importance":1-5,"confidence":0.0-1.0}], "remove":[]}

Rules:
- Most messages contain NO durable facts. If unsure, return {"add":[],"remove":[]}.
- Only save concrete facts clearly stated by the user (e.g. "I use Blender", "Call me Alex", "Stop sounding formal").
- `boundary` = hard rules/limits the user never wants violated (e.g. "never sound formal", "don't mention work"). Use sparingly.
- `bit` = tiny optional preference (e.g. "I like short replies"). Low priority.
- Never save banter, opinions, jokes, insults, hypotheticals, questions, passwords, health/trauma, or money.
- Never save PII/secrets (passwords, keys, addresses) unless category is `boundary` and it's a rule about NOT asking/sharing.
- confidence: how sure you are this is a durable fact the user wants remembered (0.0-1.0).
- content: short, first-person, plain. No meta-commentary.
"""


_META_HALLUCINATION = re.compile(
    r"\b(?:explicitly states|never said any of that|prior assumption|confirming a correction|"
    r"no lasting fact|nothing worth saving|this message|does not contain|n/a|"
    r"i am the local llm|bullshitting|has web access|web access tool|"
    r"i am talking about|something you are interested in|add a feature)\b",
    re.IGNORECASE,
)


def _is_bad_memory(content: str) -> bool:
    if not content or len(content.strip()) < 4:
        return True
    if _META_HALLUCINATION.search(content):
        return True
    return False


def _looks_like_noise(text: str) -> bool:
    t = re.sub(r"[^a-z\s']", "", text.lower()).strip()
    words = t.split()
    if len(words) < 3:
        return True
    if len(words) <= 6 and re.search(r"\b(fuck|shit|bitch|asshole|stfu|shut up|idiot|stupid|hate you|kys|lol|lmao|bruh)\b", t):
        return True
    if t.startswith(("hi", "hey", "hello", "yo", "sup", "bye", "ok", "okay", "yeah", "nah", "what ", "why ", "how ", "who ")):
        if len(words) <= 5:
            return True
    return False


def _markdown_heavy(text: str) -> bool:
    return bool(re.search(r"#{2,}|\|.*\||```|^\s*[-*+]\s+", text, re.MULTILINE))


def _learn_now(user_text: str, assistant_text: str, model: str, recent: str = None):
    if _stopping.is_set() or not user_text or len(user_text.strip()) < 8:
        return
    clean_user = user_text.replace("(shouting) ", "").replace("(quietly) ", "").strip()
    if _looks_like_noise(clean_user):
        return
    # Paste / long-message guard: don't auto-learn huge dumped text.
    if len(clean_user) > 600 or _markdown_heavy(clean_user):
        return

    saved_rows = rows(include_pending=True)
    saved_txt = "\n".join(f"{i} [{cat}]: {c} [{st}]" for i, cat, c, _, _, st in saved_rows[:35])

    recent_ctx = ""
    if recent:
        recent_ctx = "\nRECENT CONTEXT:\n" + recent

    lock = _ollama_lock
    try:
        if lock:
            if not lock.acquire(timeout=15):
                return
        try:
            res = llm_backend.chat(
                model=model,
                format="json",
                think=False,
                keep_alive="30m",
                options={"temperature": 0, "num_ctx": _active_ctx()},
                messages=[
                    {"role": "system", "content": LEARN_RULES},
                    {
                        "role": "user",
                        "content": (
                            f"Saved memories (id [category]: content [status]):\n{saved_txt or '(none)'}"
                            f"{recent_ctx}\n\n"
                            f"NEW user message to extract from:\n{clean_user}"
                        ),
                    },
                ],
            )
        finally:
            if lock:
                lock.release()

        data = json.loads(res["message"]["content"])
        changes = []

        for rid in data.get("remove") or []:
            try:
                if delete(int(rid)):
                    changes.append(f"-#{int(rid)}")
            except (TypeError, ValueError):
                pass

        for item in (data.get("add") or [])[:4]:
            if not isinstance(item, dict):
                continue
            content = str(item.get("content") or "").strip()
            if _is_bad_memory(content) or content.lower() in ("null", "none"):
                continue
            cat = str(item.get("category") or "fact").lower()
            imp = item.get("importance", 3)
            conf = item.get("confidence", 0.8)
            rep = item.get("replaces")
            action, mid = add(content, category=cat, importance=imp, confidence=conf,
                              replaces_id=rep, source="auto")
            if action in ("added", "updated"):
                changes.append(f"[{cat}] {content}")
            elif action == "blocked":
                changes.append(f"[blocked-sensitive] {content}")

        if changes and _on_learned:
            try:
                _on_learned("; ".join(changes))
            except Exception:
                pass
    except Exception as e:
        print("[memory learner]", e)


def _learn_worker():
    while True:
        item = _learn_queue.get()
        if item is None:
            _learn_queue.task_done()
            break
        # Support both old 3-tuple and new 4-tuple (with recent) messages.
        if len(item) == 4:
            user_text, assistant_text, model, recent = item
        else:
            user_text, assistant_text, model = item
            recent = None
        try:
            _learn_now(user_text, assistant_text, model, recent=recent)
        finally:
            _learn_queue.task_done()


def _ensure_worker():
    global _worker_started
    if not _worker_started:
        _worker_started = True
        threading.Thread(target=_learn_worker, daemon=True).start()


def learn_async(user_text: str, assistant_text: str, model: str, recent: str = None):
    """Queue a non-blocking background memory extraction pass (only when auto_learn_enabled=True).

    Note: skips mid-chat calls on single-slot llamacpp: (`35b`, `-np 1`) so background
    extraction doesn't evict the active 4K-8K token KV cache and add 15s prefill lag!
    """
    if not auto_learn_enabled:
        return
    if llm_backend.is_llamacpp(model):
        return
    if _stopping.is_set():
        return
    _ensure_worker()
    _learn_queue.put((user_text, assistant_text, model, recent))


def stop_learner():
    """Drain pending background learning so shutdown never reloads Ollama."""
    _stopping.set()
    while True:
        try:
            _learn_queue.get_nowait()
            _learn_queue.task_done()
        except queue.Empty:
            break
    if _ollama_lock:
        if _ollama_lock.acquire(timeout=5):
            _ollama_lock.release()


def auto(text: str, model: str):
    """Backwards-compatible sync wrapper for terminal/scripts."""
    _learn_now(text, "", model)


def save_episode(history: list[dict], model: str):
    """Save a crisp 1-2 sentence summary of the session before shutdown."""
    dialog = [m for m in history if m.get("role") in ("user", "assistant")]
    if len(dialog) < 4:
        return
    transcript = "\n".join(
        f"{'User' if m['role']=='user' else 'H.U.E.'}: {m['content'][:220]}"
        for m in dialog[-12:]
    )
    lock = _ollama_lock
    try:
        if lock and not lock.acquire(timeout=4):
            return
        try:
            res = llm_backend.chat(
                model=model,
                format="json",
                think=False,
                keep_alive="5m",
                options={"temperature": 0.2, "num_ctx": _active_ctx()},
                messages=[
                    {
                        "role": "system",
                        "content": 'Summarize what the user and H.U.E. worked on in 1 short sentence (max 25 words) and mood word. JSON only: {"summary": "...", "mood": "..."}',
                    },
                    {"role": "user", "content": transcript},
                ],
            )
        finally:
            if lock:
                lock.release()
        data = json.loads(res["message"]["content"])
        summary = str(data.get("summary") or "").strip()
        mood = str(data.get("mood") or "casual").strip()[:20]
        if summary:
            with _db_lock:
                db.execute(
                    "INSERT INTO episodes (summary, mood, created_at) VALUES (?, ?, ?)",
                    (summary, mood, _now()),
                )
                # Keep only the latest 30 episodes
                db.execute(
                    "DELETE FROM episodes WHERE id NOT IN (SELECT id FROM episodes ORDER BY id DESC LIMIT 30)"
                )
                db.commit()
    except Exception as e:
        print("[episode error]", e)


def handle(text: str):
    """Handle explicit memory voice/text commands. Returns reply string or None.

    New commands: pending (list pending), keep <id> / approve <id> (activate), reject <id> (delete).
    """
    raw = text.replace("(shouting) ", "").replace("(quietly) ", "").strip()
    t = raw.strip(" .!?")
    low = t.lower()

    if low in ("list memories", "what do you remember", "show memories", "show memory"):
        all_rows = rows()
        if not all_rows:
            return "Nothing saved yet. Tell me something worth keeping."
        lines = [f"{i}. [{cat}] {c}" for i, cat, c, _, _, _ in all_rows[:25]]
        extra = f"\n...and {len(all_rows) - 25} more." if len(all_rows) > 25 else ""
        return "Here's what I've got:\n" + "\n".join(lines) + extra

    if low in ("pending", "list pending", "show pending", "pending memories"):
        pr = pending_rows()
        if not pr:
            return "No pending memories waiting for your approval."
        lines = [f"#{i} [{cat}] ({conf:.2f}) {c}" for i, cat, c, imp, conf, src, _ in pr[:25]]
        return "Pending memories (say 'keep <id>' to approve, 'reject <id>' to drop):\n" + "\n".join(lines)

    m = re.match(r"^(?:keep|approve)\b(?:\s+memory|\s+number|\s+#)?\s*(\d+)$", low, re.I)
    if m:
        if approve(int(m.group(1))):
            return f"Kept memory #{m.group(1)} as active."
        return "No pending memory with that number."

    m = re.match(r"^reject\b(?:\s+memory|\s+number|\s+#)?\s*(\d+)$", low, re.I)
    if m:
        if reject(int(m.group(1))):
            return f"Rejected memory #{m.group(1)}."
        return "No pending memory with that number."

    m = re.match(r"what do you (?:know|remember) about\s+(.+)", low, re.I)
    if m:
        topic = m.group(1).strip()
        hits = rows(search=topic)
        if not hits:
            return f"Blank slate on {topic}."
        return "About " + topic + ": " + "; ".join(f"{c}" for _, _, c, _, _, _ in hits[:6])

    # Explicit "remember ..."
    m = re.match(r"(?:remember|don'?t forget|note)\b[\s,:]*(?:that )?(.+)", t, re.I)
    if not m and not re.match(r"(?:do|did|can|what|why|how)\b", t, re.I):
        m = re.search(r"\bremember (?:that )?((?:i|my|we)\b.+)", t, re.I)
    if m:
        fact = m.group(1).strip()
        cat = "correction" if re.search(r"\b(don'?t|never|always|stop|talk|sound|speak|call me)\b", fact, re.I) else "fact"
        action, mid = add(fact, category=cat, importance=5 if cat == "correction" else 4, source="explicit")
        return f"Got it, locked that in (#{mid})." if action != "dup" else f"Already had that one (#{mid})."

    # Explicit "forget <id>"
    m = re.match(r"forget\b(?:\s+memory|\s+number|\s+#)?\s*(\d+)$", low, re.I)
    if m:
        return "Wiped." if delete(int(m.group(1))) else "No memory with that number."

    # Explicit "forget about <topic>"
    m = re.match(r"forget(?:\s+about)?\s+(.+)", low, re.I)
    if m and len(m.group(1).strip()) >= 3:
        n = delete_matching(m.group(1).strip())
        return f"Cleared {n} memories about that." if n else "Didn't find anything matching that."

    return None
