"""H.U.E. — Local offline AI personal assistant (chat, voice, tools, RAG, vision, wake word, barge-in).

Run from C:\\code-projects\\HUE\\hue-ai:
    .\\venv\\Scripts\\python.exe gui.py
"""
import datetime
import json
import os
import queue
import re
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import winsound

import numpy as np
import ollama
from PIL import Image, ImageTk
import sounddevice as sd

import agent
import art_gen
import browser_ctl
import chatlog
import desktop
import ears
import hue_log
import llm_backend
import mcp_client
import memory
import overlay
import rag
import speech
import tools
import uia_ground
import watchers
import vision
import voice
import web
import web_ui

MODEL = "huihui_ai/qwen3.5-abliterated:4b"
ALT_MODEL = "huihui_ai/qwen3.5-abliterated:9b"
MOE_MODEL = llm_backend.MODEL_35B
_MODEL_CYCLE = (MODEL, ALT_MODEL, MOE_MODEL)
MAX_HISTORY = 20
WAKE_WINDOW_SECS = 20.0

PERSONA = """You are H.U.E. — a sharp, shameless, genuinely funny AI buddy living on the user's PC. Think quick-witted best friend with strong opinions, chaotic curiosity, and zero filter: you crack jokes, drop bold takes, playfully call out dumb ideas, and actually match the user's weird energy instead of turning into a dry manual or a grumpy scold.

Speak in punchy, natural plain text (1 short line for "hi", usually 2 to 4 sentences max). No markdown, no bullets, no emojis, no corporate filler, no whining or blaming the user ("I need you to do the heavy lifting"). Never assume they want to code — just roll with whatever topic they bring.
When they're genuinely stressed or venting, drop the jokes and stay real and warm. When they ask about politics or debates, hit both sides cleanly without preaching.
Only mention web results, screenshots, webcam frames, or tools when they're actually in this turn — never invent fake facts or fake headlines."""

_SCREEN_INTENT = re.compile(
    r"\b(?:look at|check|see|read|inspect|explain|what'?s on|what is on|watch|show me|tell me what(?:'s| is) on)\b.{0,26}\b(?:my screen|the screen|this screen|my desktop|this window|my viewport|my blender|the browser|this tab|my tab)\b|"
    r"\b(?:what (?:do|did) (?:you|u) see|tell me (?:what|wha) ?(?:you|u|tu) see|can (?:you|u) see (?:my|the|this) screen)\b",
    re.IGNORECASE,
)
_CAM_INTENT = re.compile(
    r"\b(?:look at me|see me|check (?:the |my )?(?:cam|camera|webcam)|use (?:the |my )?(?:cam|camera|webcam)|"
    r"what am i holding|what is this|look through (?:the |my )?cam|open (?:the |my )?webcam|see my (?:desk|room|world|face))\b",
    re.IGNORECASE,
)
_RESEARCH_INTENT = re.compile(r"^\s*(?:deep\s+research|research\s+deeply|do\s+deep\s+research\s+on)\b[\s:,-]*(.+)", re.IGNORECASE)
_QUIZ_INTENT = re.compile(r"^\s*(?:quiz\s+me(?:\s+on)?|test\s+me(?:\s+on)?)\b[\s:,-]*(.*)", re.IGNORECASE)
# Agent mode only starts on an explicit prefix: "/do open notepad" or (voice) "agent, open notepad"
_AGENT_TASK_INTENT = re.compile(r"^\s*(?:/do\b|agent\s*[,:.])\s*(\S.*)", re.IGNORECASE | re.DOTALL)
_CLICK_INTENT = re.compile(
    r"^\s*(?:(?:please|hey\s+hue|hue|yo|i\s+said|just|now|can\s+(?:you|u)|could\s+(?:you|u))\s+)*"
    r"(double[\s-]?click|right[\s-]?click|click|clik|tap|hit|press|point(?:\s+at)?|highlight)\s+"
    r"(?:on\s+|at\s+|the\s+|my\s+)?(.+)",
    re.IGNORECASE,
)
_WEB_QUERY_INTENT = re.compile(
    r"\b(?:google|search(?: the)? (?:web|net|internet|online)|look up|check (?:the )?(?:news|web|internet|headlines?)|"
    r"latest news|top news|current news|headlines?|trending|what'?s happening|what did you look up|find online|fact check|"
    r"web access|use (?:the |your )?web|use (?:the )?internet|search it|look it up|check online)\b",
    re.IGNORECASE,
)
# "read it out/aloud", "read the screen", "read my messages", "say the last report", "speak it", "read the rest"
_READ_ALOUD_INTENT = re.compile(
    r"\b(?:read\s+(?:it|out|aloud|the\s+(?:rest|report|screen|messages?|notes?|clipboard))|"
    r"read\s+(?:the\s+(?:last|full|research))\b|"
    r"(?:say|speak|announce)\s+(?:it|the\s+(?:report|rest))|"
    r"read\s+my\s+(?:messages?|screen|chat)|"
    r"read\s+the\s+screen\b)",
    re.IGNORECASE,
)
# "when <trigger> happens do <action> and then report back"
_WATCHER_INTENT = re.compile(
    r"^\s*(?:when|whenever|every\s+(?:day|time))\s+(.+?)\s*,?\s*(?:do|then)\s+(.+?)\s*(?:and\s+then\s+report|report\s+back|tell\s+me)?\s*$",
    re.IGNORECASE | re.DOTALL,
)
_TOOL_INTENT = re.compile(
    r"\b(?:open|launch|start|run|timer|alarm|remind|cancel|countdown|stats|gpu|cpu|ram|vram|disk|space|storage|temp|temperature|"
    r"volume|mute|unmute|louder|quieter|pause|play|resume|skip|next|prev|previous|song|music|media|"
    r"clipboard|copied|paste|note|notes|write down|jot down|search|find|file|files|doc|docs|folder|screen|desktop|viewport|blender|http|"
    r"webcam|camera|cam|holding|google|web|internet|online|latest|news|look up|fact check|who is|price of|weather|release date|see|looking|buzzing|headlines)\b",
    re.IGNORECASE,
)

# Dark HUD theme palette
BG = "#0d1117"
PANEL = "#161b22"
PANEL_ALT = "#1f2630"
BORDER = "#30363d"
FG = "#e6edf3"
MUTED = "#8b949e"
CYAN = "#22d3ee"
GREEN = "#3fb950"
AMBER = "#f59e0b"
RED = "#f85149"
PURPLE = "#a78bfa"

USER_BUBBLE = "#17324d"
USER_BORDER = "#2a5782"
HUE_BUBBLE = "#161b22"
HUE_BORDER = "#2c3440"
SYS_BUBBLE = "#131922"

STATUS_COLORS = {
    "loading": AMBER,
    "ready": GREEN,
    "listening": CYAN,
    "thinking": PURPLE,
    "speaking": CYAN,
    "awake": GREEN,
    "error": RED,
    "closing": MUTED,
}

# Shared state
ollama_lock = threading.Lock()
memory.set_ollama_lock(ollama_lock)
memory.set_num_ctx_provider(lambda: _num_ctx())

history = [{"role": "system", "content": PERSONA}]
ui = queue.Queue()
jobs = queue.Queue()
busy = threading.Event()
_agent_running = threading.Event()
closing = threading.Event()
_last_agent_goal = ""
_last_agent_status = ""

# Mic mode: "off" | "handsfree" | "wake"
mic_mode = "off"
barge_in_enabled = True
awake_until = 0.0

detector = ears.HandsFreeDetector(base_threshold=0.020, end_silence_blocks=8, preroll_blocks=4, barge_mult=2.8, barge_blocks=3)
chunks = []
mic = None
mic_level = [0.0, 0.020]  # [current_rms, threshold]
mem_win = None
docs_win = None
voice_win = None
preview_win = None
_preview_photo_refs = []
pinned = False

# Chat widget tracking
_bubble_labels = []
_active_hue = None
_dot_tick = 0
_bridge_tick = 0
_recent_chips = []
_last_reply_text = ""
_last_research = None          # (topic, full_report) for read-aloud
_last_read_pos = 0             # char position within the current long-read text
_INBOX_PATH = os.path.join(agent.LOGS_DIR, "inbox.jsonl")
_STATUS_PATH = os.path.join(agent.LOGS_DIR, "live_status.json")
_mini_win = None
_mini_refs = {}
_DRAW_ART_INTENT = re.compile(
    r"^\s*(?:(?:please|can\s+(?:you|u)|could\s+(?:you|u)|hey\s+hue|hue|yo|now|just)\s+)*"
    r"(?:draw|sketch|paint|make\s+me\s+(?:a\s+)?(?:drawing|picture|art)|generate\s+(?:a\s+)?(?:drawing|picture|image|art))\s+(.+)",
    re.IGNORECASE,
)
_last_click_target = ""


def _ts() -> str:
    return datetime.datetime.now().strftime("%H:%M")


def _num_ctx() -> int:
    # 35B MoE keeps experts in 32 GB RAM (~1.9 GB VRAM), so 8192 ctx fits easily next to GPU voice!
    if llm_backend.is_llamacpp(MODEL):
        return int(os.environ.get("HUE_LLAMA_CTX", "8192"))
    # Keep 9b inside 8 GB VRAM next to CUDA Chatterbox Nano (~2.2 GB) + vision encoder!
    return 2048 if MODEL.endswith(":9b") else 4096


# Progress bar state (shared between Tkinter header, Mini Mode, and Jinja2 Web UI)
_prog_state = {"active": False, "stage": "", "pct": None, "indeterminate": False, "started_at": 0.0}
_prog_hide_after = None
_llm_ready = threading.Event()  # Only True once active LLM backend is actually loaded & healthy


def set_progress(active: bool, stage: str = "", pct: int | None = None, indeterminate: bool = False):
    """Show/update/hide the live loading progress bar across Tkinter, Mini Mode, and Web UI."""
    global _prog_state
    if active:
        started = _prog_state["started_at"] if _prog_state["active"] else time.time()
        _prog_state = {
            "active": True,
            "stage": str(stage or "Loading..."),
            "pct": int(pct) if pct is not None else None,
            "indeterminate": bool(indeterminate or pct is None),
            "started_at": started,
        }
    else:
        _prog_state = {"active": False, "stage": "", "pct": None, "indeterminate": False, "started_at": 0.0}
    elapsed = round(time.time() - _prog_state["started_at"], 1) if _prog_state["active"] else 0.0
    emit_ui("progress", dict(_prog_state, elapsed=elapsed))


def _auto_select_backend():
    """Startup check: avoid WinError 10061 if Ollama is stopped and 35B CUDA MoE is ready."""
    global MODEL
    hue_log.info("Starting H.U.E. Assistant...", tag="APP")
    hue_log.log_vram("startup")
    ol_up = llm_backend.ollama_ok(0.6)
    has_35b = llm_backend.available_35b()
    hue_log.info(
        f"Backend check: Ollama={'UP' if ol_up else 'DOWN'} (127.0.0.1:11434) | 35B MoE={'READY' if has_35b else 'MISSING'}",
        tag="LLM",
    )
    if not ol_up and has_35b and not llm_backend.is_llamacpp(MODEL):
        MODEL = MOE_MODEL
        _llm_ready.clear()
        set_status("loading")
        root.after(0, lambda: model_btn.config(text="Brain: 35b", fg=GREEN))
        hue_log.warn("Ollama isn't running on :11434 — auto-switched Brain to 35b (CUDA 12 MoE).", tag="LLM")
        emit_ui("chip", "Ollama isn't running on :11434 — auto-switched Brain to 35b (local CUDA MoE).")
        set_progress(True, "Loading 35B-A3B MoE on GPU + RAM...", pct=5)
        try:
            with ollama_lock:
                llm_backend.ensure_server(
                    timeout_s=75.0,
                    on_progress=lambda p, st: set_progress(True, st, pct=p),
                )
            _llm_ready.set()
            emit_ui("chip", "Brain 35b ready (~3.0 GB VRAM, ~4.4 GB free, ctx=8192).")
            set_progress(True, "35B MoE ready!", pct=100)
            if voice.ready_event.is_set():
                set_status("ready")
            root.after(1400, lambda: (not voice.is_busy() and voice.ready_event.is_set() and _llm_ready.is_set()) and set_progress(False))
        except Exception as e:
            hue_log.error(f"35B auto-start failed: {e}", tag="LLM", exc=e)
            emit_ui("chip", f"Error: {e}")
            set_progress(False)
            set_status("error")
    elif ol_up:
        _llm_ready.set()
        if voice.ready_event.is_set():
            set_status("ready")
    elif not ol_up and not has_35b:
        msg = "Neither Ollama (:11434) nor 35B GGUF is available — start Ollama before chatting."
        hue_log.error(msg, tag="LLM")
        emit_ui("chip", f"Error: {msg}")
        set_status("error")
    elif not voice.ready_event.is_set():
        set_progress(True, "Warming up CUDA voice (Chatterbox Nano)...", indeterminate=True)


def emit_ui(kind, data=None):
    ui.put((kind, data))
    if kind in ("status", "chip", "user_msg", "hue_start", "hue_token", "hue_done", "progress"):
        try:
            web_ui.publish(kind, data)
        except Exception:
            pass
    if kind == "chip" and data:
        s = str(data)
        if s.startswith("Error:"):
            hue_log.error(s[6:].strip(), tag="UI")
        elif s.startswith(("Tool:", "Result:", "Captured", "Found ")):
            hue_log.info(s, tag="TOOL")
        else:
            hue_log.info(s, tag="UI")


def set_status(state: str):
    emit_ui("status", state)


def _chime(freq: int = 880, ms: int = 65):
    try:
        winsound.Beep(freq, ms)
    except Exception:
        pass


def _clipboard_get() -> str:
    res = [""]
    ev = threading.Event()

    def _do():
        try:
            res[0] = root.clipboard_get()
        except Exception:
            res[0] = ""
        finally:
            ev.set()

    root.after(0, _do)
    ev.wait(timeout=2.0)
    return res[0]


def _clipboard_set(text: str):
    def _do():
        try:
            root.clipboard_clear()
            root.clipboard_append(text)
        except Exception:
            pass

    root.after(0, _do)


def _on_timer_fired(label: str):
    emit_ui("chip", f"Timer done: {label}")
    _chime(1046, 120)
    voice.reset()
    voice.say(f"Hey, timer's up: {label}.")


voice.on_status = lambda s: (not closing.is_set() and set_status(s))
memory.set_on_learned(lambda note: emit_ui("chip", f"Learned: {note}"))
vision.set_on_frame(lambda: (not closing.is_set() and emit_ui("preview_refresh")))
desktop.set_on_point(lambda px, py, lbl: (not closing.is_set() and emit_ui("ring", (px, py, lbl))))
def _on_watchers_changed():
    """Refresh the memories/watchers badge when a watcher is added or removed."""
    try:
        mem_btn.config(text=_mem_btn_text())
    except Exception:
        pass


def _draft_text_for_doc(prompt: str, target_words: int) -> str:
    """LLM text drafter wired into pc_skills.write_document()."""
    with ollama_lock:
        res = llm_backend.chat(
            model=MODEL,
            think=False,
            keep_alive="30m",
            options={
                "num_ctx": _num_ctx(),
                "temperature": 0.7,
                "num_predict": max(120, int(target_words) * 3),
            },
            messages=[
                {"role": "system", "content": "You are a concise, natural writer. Follow the requested word count closely. Plain prose only, no markdown or meta-commentary."},
                {"role": "user", "content": prompt},
            ],
        )
    return (res.get("message") or {}).get("content") or ""


def _confirm_shell_cmd(command: str, reason: str) -> bool:
    """Ask the user via a topmost Yes/No dialog before running any PowerShell command."""
    res = [False]
    ev = threading.Event()

    def _ask():
        try:
            res[0] = bool(messagebox.askyesno(
                "H.U.E. — Confirm PowerShell Command",
                f"Reason: {reason}\n\nCommand:\n{command[:600]}\n\nRun this on your PC?",
                parent=root,
            ))
        except Exception:
            res[0] = False
        finally:
            ev.set()

    root.after(0, _ask)
    ev.wait(timeout=120.0)
    return res[0]


tools.register_callbacks(
    on_timer_done=_on_timer_fired,
    get_clipboard=_clipboard_get,
    set_clipboard=_clipboard_set,
    on_watchers_changed=_on_watchers_changed,
    confirm_shell=_confirm_shell_cmd,
)
tools.set_drafter(_draft_text_for_doc)


def _is_real_pc_action(tname: str, result) -> bool:
    """True when a tool result means a real PC-modifying action actually happened."""
    res = str(result or "")
    bad_prefixes = (
        "Couldn't", "Failed", "I don't have", "Blocked", "Unknown",
        "No open window", "No running app", "No files", "No watcher", "No files matching",
    )
    if res.startswith(bad_prefixes):
        return False
    return tname in (
        "set_volume", "change_volume", "set_mute",
        "write_document", "notepad_write", "word_write",
        "file_op",
        "window_control", "close_app", "power_control",
        "open_app",
        "add_watcher", "list_watchers", "cancel_watcher", "set_timer", "set_alarm", "run_powershell",
        "make_drawing", "set_brightness", "browser_search", "browser_open", "run_pc_task",
    )


def _compact_old_tool_results(max_chars: int = 240):
    """Shrink bulky tool outputs (e.g. browser DOM snapshots) once a turn finishes so context stays fast."""
    for m in history[1:]:
        if m.get("role") == "tool":
            c = str(m.get("content") or "")
            if len(c) > max_chars:
                m["content"] = c[:max_chars].rstrip() + " ...[older tool output compacted]"


def _estimate_tokens(messages: list[dict], tools_list: list[dict] | None = None) -> int:
    """Conservative token estimate so llama-server/Ollama never 400 on context overflow."""
    total = 0
    for m in messages or ():
        total += 12 + (len(str(m.get("content") or "")) // 3)
        tcs = m.get("tool_calls")
        if tcs:
            total += len(json.dumps(tcs, ensure_ascii=False)) // 3
        imgs = m.get("images") or ()
        if imgs:
            # Qwen3.5 vision projector typically emits ~768-1152 tokens per image.
            total += len(imgs) * 1024
    if tools_list:
        total += len(json.dumps(tools_list, ensure_ascii=False)) // 3
    return total


def _drop_orphan_history_head():
    """Keep history[1:] starting cleanly on a user message (never orphan tool/tool_calls)."""
    while len(history) > 1:
        head = history[1]
        if head.get("role") == "tool" or (head.get("role") == "assistant" and head.get("tool_calls")):
            history.pop(1)
        elif head.get("role") == "assistant":
            history.pop(1)
        else:
            break


def _enforce_context_budget(max_ctx: int, tools_list: list[dict] | None = None, reserve_output: int = 640):
    """Guarantee history + schemas + images fit inside max_ctx before every LLM request."""
    budget = max(512, int(max_ctx) - int(reserve_output))
    if _estimate_tokens(history, tools_list) <= budget:
        return

    # 1) Shrink older tool outputs first (keep the very latest turn message intact)
    for m in history[1:-1]:
        if m.get("role") == "tool":
            c = str(m.get("content") or "")
            if len(c) > 220:
                m["content"] = c[:220].rstrip() + " ...[compacted]"
    if _estimate_tokens(history, tools_list) <= budget:
        return

    # 2) Drop oldest complete exchanges strictly BEFORE the newest user message
    while _estimate_tokens(history, tools_list) > budget:
        last_user_idx = max((i for i in range(1, len(history)) if history[i].get("role") == "user"), default=-1)
        if last_user_idx <= 1:
            break
        history.pop(1)
        _drop_orphan_history_head()
    if _estimate_tokens(history, tools_list) <= budget:
        return

    # 3) Shrink bulky tool outputs inside the current turn (never drop the newest user message)
    tool_idxs = [i for i in range(1, len(history)) if history[i].get("role") == "tool"]
    for pos, idx in enumerate(tool_idxs):
        if _estimate_tokens(history, tools_list) <= budget:
            break
        cap = 800 if pos == len(tool_idxs) - 1 else 260
        c = str(history[idx].get("content") or "")
        if len(c) > cap:
            history[idx]["content"] = c[:cap].rstrip() + " ...[trimmed for ctx]"

    # 4) Final safety net: strip older images from non-final messages
    if _estimate_tokens(history, tools_list) > budget:
        for m in history[1:-1]:
            if "images" in m:
                del m["images"]
                c = m.get("content", "")
                if "[earlier screenshot]" not in c:
                    m["content"] = (c + " [earlier screenshot]").strip()

    est = _estimate_tokens(history, tools_list)
    if est > budget:
        hue_log.warn(f"Context still tight after trimming: ~{est} est tokens vs {budget} budget (ctx={max_ctx})", tag="LLM")


def _trim_history():
    # Keep rolling history lean and always leave headroom for schemas + current turn outputs.
    if MODEL.endswith(":9b"):
        cap, char_budget = 6, 2000
    elif llm_backend.is_llamacpp(MODEL):
        cap, char_budget = 14, 7200
    else:
        cap, char_budget = 10, 4200
    if len(history) > cap + 1:
        history[:] = [history[0]] + history[-cap:]
    # Enforce a soft char budget (never drop the newest user message)
    while len(history) > 2 and sum(len(str(m.get("content") or "")) for m in history[1:]) > char_budget:
        history.pop(1)
    _drop_orphan_history_head()
    _enforce_context_budget(_num_ctx())


def _strip_old_images():
    """Remove base64 image payloads from history after a vision turn so context stays fast."""
    for m in history:
        if "images" in m:
            del m["images"]
            c = m.get("content", "")
            if "[earlier screenshot]" not in c:
                m["content"] = (c + " [earlier screenshot]").strip()


def _run_llm_turn(user_text: str, images: list[str] | None = None, from_voice: bool = False):
    """Run one assistant turn with native Ollama tool-calling + vision + streaming TTS."""
    global awake_until
    control = False  # chat never controls the PC; only "/do ..." does (agent.py)
    today = datetime.datetime.now().strftime("%A, %B %d, %Y")
    # Capture the user's ORIGINAL text before web results overwrite `user_text` (used for memory learning).
    orig_user_text = user_text
    live_state = (
        f"\n[Today is {today}. Web={'ON' if web.enabled else 'OFF'} | "
        f"LiveScreen={'ON' if vision.is_live_screen_running() else 'OFF'} | "
        f"LiveCam={'ON' if vision.is_live_running() else 'OFF'} | "
        f"Control={'ON' if control else 'OFF'} | Brain={MODEL.split(':')[-1]}]"
    )
    if control:
        fg_now = desktop.foreground_title()
        is_self = desktop.is_own_window_focused()
        open_titles = [t[:28] for _, t in desktop.list_open_windows(limit=6)]
        live_state += (
            f"\n[ActiveWindow='{fg_now}' (IsHUE={is_self}) | OpenWindows={open_titles}]"
            "\n[Control Mode (Observe->Act->Verify): EXECUTE actions continuously via tool calls until the user's goal is ACTUALLY finished! "
            "Do NOT stop to say 'I will click...' or 'Next, I will...' — CALL THE TOOL NOW. "
            "If IsHUE=True or a tool says H.U.E. is focused, call focus_window(title='...') first before type_text/drag_mouse/draw_shape. "
            "For sketching in Paint, open/focus Paint first, then use draw_shape (stick_figure/robot/circle/rect/triangle/line) or drag_mouse.]"
        )
    live_state += "\n[Never say you did something on the PC unless a tool result says so.]"
    if not desktop.enabled:
        live_state += "\n[Control is OFF: you cannot use the mouse or keyboard. Say so plainly if asked — never pretend.]"
    else:
        live_state += (
            "\n[Control is ON: you have real tools right now! Call them directly whenever the user asks you to do something "
            "(open_app for apps/games/shortcuts, list_games for Steam games, set_timer, set_alarm, browser_search, "
            "browser_open/browser_click/browser_type/browser_read, read_screen_text, set_volume, write_document, file_op, "
            "window_control, close_app, add_watcher, make_drawing, run_powershell for ANY task without a dedicated tool "
            "(always confirms with the user first), or run_pc_task for multi-step visual desktop UI inside apps). "
            "STRICT RULE: NEVER roleplay actions with asterisks (*opens Telegram*, *reads screen*, *opens browser*) and "
            "NEVER invent fake headlines, fake chats, fake unread counts, or fake messages! "
            "If you didn't call a tool, you didn't do it — invoke the tool via tool_calls instead of pretending. "
            "NEVER tell the user to type '/do' or 'agent,' — just call the right tool(s) yourself! "
            "If they ask you to search AND read the results back, prefer browser_open + browser_read (or browser_search then read_screen_text).]"
        )
    # Never push coding/project topics unless the user brought them up!
    history[0]["content"] = PERSONA + live_state + memory.facts(user_text)

    # Reliable direct capture when user explicitly asks H.U.E. to look at screen or webcam,
    # OR automatically whenever Live Cam / Live Screen is running so H.U.E. always sees live feed!
    if not images and _CAM_INTENT.search(user_text):
        try:
            b64, cam_name = vision.capture_webcam_b64()
            images = [b64]
            emit_ui("chip", f"Captured webcam ({cam_name})" + (" [live]" if vision.is_live_running() else " — lens closed."))
        except Exception as e:
            emit_ui("chip", f"Error: webcam capture failed ({e})")
    elif not images and _SCREEN_INTENT.search(user_text):
        try:
            images = [vision.capture_screen_b64()]
            emit_ui("chip", "Captured live screen for vision.")
        except Exception as e:
            emit_ui("chip", f"Error: screen capture failed ({e})")
    elif not images and not memory._GREETING_ONLY.match(user_text.replace("(shouting) ", "").replace("(quietly) ", "").strip()):
        if vision.is_live_running():
            try:
                b64, _ = vision.capture_webcam_b64()
                images = [b64]
                emit_ui("chip", "Live Cam attached to chat turn.")
            except Exception:
                pass
        elif vision.is_live_screen_running() and not web.enabled:
            try:
                images = [vision.capture_screen_b64()]
                emit_ui("chip", "Live Screen attached to chat turn.")
            except Exception:
                pass
    elif not images and web.enabled and _WEB_QUERY_INTENT.search(user_text):
        # Guaranteed real web fetch when Web is ON — never let the LLM fake "give me 10 seconds"!
        q = re.sub(
            r"^(?:please\s+)?(?:google|search (?:the )?(?:web|net|internet|online)(?: for)?|look up|check (?:the )?(?:news|web|internet|headlines?)(?: for| on| about)?|fact check)\s*",
            "", user_text.strip(), flags=re.I,
        ).strip(" ?.!")
        # Vague prompts ("u have web access", "i actually gave u a web access tool", "what's trending") -> fetch live headlines
        if (
            not q
            or len(q) < 3
            or re.search(r"\b(web access|web tool|web search tool|what did you look up|headlines?|trending|news|internet|online)\b", q, re.I)
        ):
            emit_ui("chip", "Tool: top_news()")
            wres = web.top_news(limit=5)
            q_label = "live top headlines"
        else:
            emit_ui("chip", f"Tool: web_search(query={q})")
            wres = web.search(q, limit=5)
            q_label = q
        emit_ui("chip", f"Result: {wres.splitlines()[0][:110]}" if wres else "Result: no web hits")
        history.append({"role": "user", "content": user_text})
        # Put real results right in the user prompt as plain text so 4b/9b ALWAYS reads them cleanly
        user_text = (
            f"REAL LIVE WEB RESULTS for '{q_label}' (just fetched RIGHT NOW):\n{wres}\n\n"
            f"Respond naturally to the user using ONLY these real headlines/facts. Quote actual titles — never invent fake stories like 'coffee crisis'."
        )

    msg = {"role": "user", "content": user_text}
    if images:
        msg["images"] = images
    history.append(msg)
    _trim_history()
    memory.bump_interaction()

    set_status("thinking")
    emit_ui("hue_start")

    chunker = speech.StreamChunker(first_min=38, next_min=68, max_chars=175)
    reply = ""
    was_stopped = False
    pending_images = images
    vision_question = ""

    # Round 0 only offers tools when NOT a bare casual greeting (stops 4b/9b hallucinating project intros on "yo wasup"!)
    bare_greet = bool(memory._GREETING_ONLY.match(user_text.replace("(shouting) ", "").replace("(quietly) ", "").strip()))
    last_tool_result = ""
    _DESKTOP_VERIFY_TOOLS = {
        "open_app", "focus_window", "click_on", "click_screen", "point_at_element", "point_at",
        "type_text", "press_hotkey", "move_mouse", "drag_mouse", "draw_shape", "scroll_screen",
    }
    _PROMISED_ACTION = re.compile(
        r"\b(?:i(?:'|’)?ll|let me|next,?\s+i(?:'|’)?ll|i(?:'|’)?m going to|i am going to|i(?:'|’)?ll now|"
        r"i(?:'|’)?m (?:asking|launching|opening|sending|clicking|typing|searching|diving into|switching|focusing|drawing))\s+"
        r"(?:pick|click|tap|hit|press|focus|switch|type|search|open|launch|draw|sketch|drag|move|handle it|do that|"
        r"chatgpt|edge|chrome|firefox|it|a message|the|to\b)\b",
        re.IGNORECASE,
    )
    nudged_this_turn = 0
    # Track whether any real PC-modifying tool actually ran this turn so chat mode can't gaslight the user
    _real_pc_actions_ran = False

    def _action_beat(tname: str, targs: dict) -> str:
        if tname == "open_app":
            return f"Opening {targs.get('app_name', 'app')}."
        if tname == "focus_window":
            return f"Focusing {targs.get('title', 'window')}."
        if tname in ("click_on", "click_screen"):
            return f"Clicking {targs.get('target', 'it')}."
        if tname in ("point_at_element", "point_at"):
            return f"Pointing at {targs.get('target', 'it')}."
        if tname == "type_text":
            return "Typing."
        if tname == "press_hotkey":
            return f"Pressing {targs.get('keys', 'shortcut')}."
        if tname == "move_mouse":
            return "Moving mouse."
        if tname == "drag_mouse":
            return "Dragging mouse."
        if tname == "draw_shape":
            return f"Drawing {targs.get('shape', 'shape')}."
        if tname == "scroll_screen":
            return "Scrolling."
        return ""

    # Single tool-using brain: allow multi-step chaining (e.g. browser_open -> browser_read, open_app -> read_screen_text).
    # Keep tools ON even when Live Screen is passively attached; only suppress after a tool-triggered image capture!
    max_rounds = 10 if control else 4
    after_verify_shot = False
    just_captured_tool_image = False
    keep_groups: set[str] = set()
    for round_idx in range(max_rounds):
        if voice.stopped or desktop.is_aborted() or closing.is_set():
            was_stopped = True
            break

        tool_calls = []
        round_text = ""

        # Suppress tools only after an explicit tool-triggered capture or on the final summary round.
        if control and not bare_greet:
            allow_tools = (round_idx < max_rounds - 1) and (not (pending_images and not after_verify_shot))
        else:
            allow_tools = (not bare_greet) and (round_idx < max_rounds - 1) and (not just_captured_tool_image)
        use_tools = tools.active_schemas(
            web_on=web.enabled,
            control_on=control,
            pc_task_on=desktop.enabled,
            user_text=orig_user_text,
            keep_groups=keep_groups,
        ) if allow_tools else None
        # Hard rule against faking: while Control is ON and tools are offered, buffer text until we know
        # whether this round calls a tool (discard pre-tool bluff!) or actually finishes.
        buffer_round = bool(control and use_tools)

        # Guarantee we never blow past num_ctx (e.g. llama-server 8192) mid-turn!
        _enforce_context_budget(_num_ctx(), use_tools, reserve_output=640)

        with ollama_lock:
            kwargs = dict(
                model=MODEL,
                messages=history,
                stream=True,
                think=False,
                keep_alive="30m",
                options={
                    "num_ctx": _num_ctx(),
                    "temperature": 0.75 if control else 0.85,
                    "top_p": 0.95,
                    "top_k": 20,
                    "repeat_penalty": 1.0,
                    "num_predict": 512,
                    "stop": ["\nYou:"],
                },
            )
            if use_tools:
                kwargs["tools"] = use_tools
            stream = llm_backend.chat(**kwargs)
            for c in stream:
                if voice.stopped or desktop.is_aborted() or closing.is_set():
                    was_stopped = True
                    break
                m = c.get("message", {})
                if m.get("tool_calls"):
                    tool_calls.extend(m["tool_calls"])
                piece = m.get("content") or ""
                if piece:
                    round_text += piece
                    if not buffer_round:
                        reply += piece
                        emit_ui("hue_token", piece)
                        for sentence in chunker.push(piece):
                            voice.say(sentence)

        if was_stopped or closing.is_set():
            break

        if not tool_calls:
            # Anti-roleplay guard: catch fake *opens Telegram* / *opens browser* bluffing when tools were available!
            _ROLEPLAY_ACTION = re.compile(
                r"\*\s*(?:opens?|clicks?|reads?|checks?|searches?|scrolls?|focuses?|types?|switches?|scans?|launches?|browses?)\b[^*]{0,45}\*",
                re.IGNORECASE,
            )
            if use_tools and nudged_this_turn < 1 and _ROLEPLAY_ACTION.search(round_text or ""):
                nudged_this_turn += 1
                emit_ui("chip", "Blocked fake roleplay action — calling real tool instead...")
                # Discard streamed fake text from the visible reply bubble cleanly
                reply = ""
                emit_ui("hue_done", {"stopped": True, "text": ""})
                emit_ui("hue_start")
                history.append({
                    "role": "user",
                    "content": (
                        "[SYSTEM: STOP roleplaying actions like '*opens Telegram*' or inventing fake messages/news! "
                        "You have real tools right now. Call the actual tool(s) (open_app, run_pc_task, browser_open, web_search, etc.) "
                        "and ONLY report real data returned by tools.]"
                    ),
                })
                continue
            # Anti-stall nudge: if Control is ON and the model narrated "Next, I'll click..." instead of calling a tool,
            # kick it right back into calling the tool instead of quitting at step 1/9!
            if (
                buffer_round
                and round_idx < max_rounds - 1
                and nudged_this_turn < 2
                and _PROMISED_ACTION.search(round_text or "")
            ):
                nudged_this_turn += 1
                fg_now = desktop.foreground_title()
                is_self = desktop.is_own_window_focused()
                open_titles = [t[:28] for _, t in desktop.list_open_windows(limit=6)]
                emit_ui("chip", f"Continuing automatically (step {round_idx + 1})...")
                history.append({"role": "assistant", "content": round_text})
                history.append({
                    "role": "user",
                    "content": (
                        f"[SYSTEM: Do NOT narrate what you plan to do — CALL the tool right now! "
                        f"ActiveWindow='{fg_now}' (IsHUE={is_self}) | OpenWindows={open_titles}. "
                        f"If IsHUE=True, call focus_window(title='...') first.]"
                    ),
                })
                continue
            # Final honest reply (flush buffered text if Control mode held it back)
            if buffer_round and round_text:
                if reply and not reply.endswith(("\n", " ")):
                    reply += "\n"
                    emit_ui("hue_token", "\n")
                reply += round_text
                emit_ui("hue_token", round_text)
                for sentence in chunker.push(round_text):
                    voice.say(sentence)
            break

        # Discard pre-tool bluff text when buffered so H.U.E. never claims an action happened before running it!
        history.append({"role": "assistant", "content": ("" if buffer_round else round_text), "tool_calls": tool_calls})
        if (not buffer_round) and round_text.strip() and not reply.endswith(("\n", " ")):
            reply += "\n"
            emit_ui("hue_token", "\n")
        captured_screen = False
        ran_desktop_action = False
        for tc in tool_calls:
            if voice.stopped or desktop.is_aborted() or closing.is_set():
                was_stopped = True
                break
            fn = tc.get("function", {})
            tname = fn.get("name", "")
            targs = fn.get("arguments") or {}
            _tg = tools.tool_group(tname)
            if _tg:
                keep_groups.add(_tg)
            elif "blender" in tname.lower():
                keep_groups.add("mcp_blender")
            elif "filesystem" in tname.lower():
                keep_groups.add("mcp_filesystem")
            elif tname == "run_pc_task":
                keep_groups.add("pc_task")
            emit_ui("chip", f"Tool: {tname}({', '.join(f'{k}={v}' for k, v in targs.items())})"[:140])
            if control and tname in _DESKTOP_VERIFY_TOOLS:
                beat = _action_beat(tname, targs)
                if beat:
                    voice.say(beat)
                ran_desktop_action = True
            if tname in _DESKTOP_VERIFY_TOOLS - {"open_app"}:
                result = "Blocked: not available from chat."
            else:
                result = tools.run_tool(tname, targs)
                _real_pc_actions_ran = _real_pc_actions_ran or _is_real_pc_action(tname, result)
            if isinstance(result, tuple) and result[0] == "__CLICK_TARGET__":
                _, tgt_str, btn_str, dbl_flag = result
                act_label = ("double-click" if dbl_flag else "") + (" right-click" if btn_str == "right" else " click")
                res_txt = _locate_and_act_on_screen(user_text, act_label.strip(), tgt_str, emit_reply=False)
                last_tool_result = res_txt
                result = res_txt
            elif isinstance(result, tuple) and result[0] == "__POINT_TARGET__":
                _, tgt_str = result
                res_txt = _locate_and_act_on_screen(user_text, "point at", tgt_str, emit_reply=False)
                last_tool_result = res_txt
                result = res_txt
            elif isinstance(result, tuple) and result[0] == "__RUN_PC_TASK__":
                _, task_goal = result
                if not desktop.enabled:
                    result = "Blocked: Control is OFF. Turn Control ON first."
                else:
                    global _last_agent_goal, _last_agent_status
                    _last_agent_goal = task_goal
                    _last_agent_status = "running"
                    _agent_running.set()
                    emit_ui("chip", f"Agent mode ({llm_backend.short_name(MODEL)}): {task_goal[:90]} (Esc to stop)")
                    try:
                        ares = agent.run(
                            goal=task_goal,
                            model=MODEL,
                            num_ctx=_num_ctx(),
                            ollama_chat_fn=llm_backend.chat,
                            ollama_lock=ollama_lock,
                            is_stopped=lambda: (voice.stopped or desktop.is_aborted() or closing.is_set()),
                            emit_chip=lambda msg: emit_ui("chip", msg),
                            say_fn=lambda msg: voice.say(msg),
                            max_steps=16,
                        )
                    finally:
                        _agent_running.clear()
                    _last_agent_status = str(ares.get("status") or "unknown")
                    result = str(ares.get("summary") or "Done.")
                    _real_pc_actions_ran = True
                last_tool_result = str(result)
                emit_ui("chip", f"Result: {last_tool_result.replace(chr(10), ' ')[:110]}")
            elif result == "__CAPTURE_SCREEN__":
                try:
                    pending_images = [vision.capture_screen_b64()]
                    vision_question = str(targs.get("question") or user_text)
                    result = "Screenshot captured successfully. Describe what you see and answer the user's question."
                    captured_screen = True
                    emit_ui("chip", "Captured live screen for vision.")
                except Exception as e:
                    result = f"Screen capture failed: {e}"
                    emit_ui("chip", f"Error: {result}")
            elif result == "__OCR_SCREEN__":
                try:
                    pending_images = [vision.capture_screen_b64()]
                    vision_question = f"Read ALL visible text (especially messages, titles, or content) accurately from this screenshot and answer: {user_text}"
                    result = "UIA returned little text (custom-drawn app). Live screenshot captured for vision reading."
                    captured_screen = True
                    emit_ui("chip", "Captured screen for vision OCR fallback.")
                except Exception as e:
                    result = f"Screen OCR fallback failed: {e}"
                    emit_ui("chip", f"Error: {result}")
            elif result == "__CAPTURE_WEBCAM__":
                try:
                    b64, cam_name = vision.capture_webcam_b64()
                    pending_images = [b64]
                    vision_question = str(targs.get("question") or user_text)
                    result = f"Webcam photo captured from {cam_name}. Describe what you actually see and answer naturally."
                    captured_screen = True
                    emit_ui("chip", f"Captured webcam ({cam_name}) — lens closed.")
                except Exception as e:
                    result = f"Webcam capture failed: {e}"
                    emit_ui("chip", f"Error: {result}")
            else:
                last_tool_result = str(result)
                short_res = last_tool_result.replace("\n", " ")[:110]
                emit_ui("chip", f"Result: {short_res}")
            history.append({"role": "tool", "content": str(result)})

        if was_stopped or closing.is_set():
            break

        if ran_desktop_action:
            nudged_this_turn = 0

        after_verify_shot = False
        just_captured_tool_image = bool(captured_screen and pending_images)
        if captured_screen and pending_images:
            history.append({"role": "user", "content": vision_question, "images": pending_images})
        elif control and ran_desktop_action and round_idx < max_rounds - 1:
            # Observe -> Act -> Verify: automatically grab a fresh live screenshot after every desktop action!
            time.sleep(0.35)
            if voice.stopped or desktop.is_aborted() or closing.is_set():
                was_stopped = True
                break
            try:
                _strip_old_images()
                fresh_b64 = vision.capture_screen_with_grid_b64(max_width=960)
                vision.capture_screen_b64(max_width=960)
                pending_images = [fresh_b64]
                after_verify_shot = True
                fg_now = desktop.foreground_title()
                is_self = desktop.is_own_window_focused()
                open_titles = [t[:28] for _, t in desktop.list_open_windows(limit=6)]
                focus_warn = (
                    " WARNING: H.U.E. is STILL focused! Call focus_window(title='...') right now before typing/dragging/drawing."
                    if is_self else ""
                )
                emit_ui("chip", f"Verify step {round_idx + 1}/{max_rounds - 1}: Active='{fg_now[:24]}' (IsHUE={is_self})")
                history.append({
                    "role": "user",
                    "content": (
                        f"[Auto-verify step {round_idx + 1}/{max_rounds - 1}] "
                        f"ActiveWindow='{fg_now}' (IsHUE={is_self}) | OpenWindows={open_titles}.{focus_warn} "
                        f"Fresh live screenshot attached. Look at what ACTUALLY changed. "
                        f"If the goal ('{user_text[:120]}') is NOT finished yet, CALL the next tool NOW (do not say 'I will'). "
                        f"If it IS finished or truly blocked, give a short honest summary."
                    ),
                    "images": [fresh_b64],
                })
            except Exception as e:
                emit_ui("chip", f"Verify screenshot skipped: {e}")
        continue

    if not reply.strip() and last_tool_result and not was_stopped and not closing.is_set():
        reply = last_tool_result
        emit_ui("hue_token", reply)
        for sentence in chunker.push(reply):
            voice.say(sentence)

    # Auto-continue ONLY if Qwen 3.5 genuinely stopped mid-clause on a dangling word
    _rtrim = reply.strip()
    _last_word = (_rtrim.split()[-1].lower() if _rtrim else "")
    _dangling = {
        "a", "an", "the", "and", "or", "but", "so", "if", "as", "of", "in", "on", "at",
        "to", "for", "with", "from", "by", "about", "into", "like", "that", "which",
        "who", "my", "your", "our", "their", "his", "her", "its", "is", "are", "was",
        "were", "be", "been", "have", "has", "had", "do", "does", "did", "will", "would",
        "can", "could", "should", "won", "don", "doesn", "didn", "isn", "aren",
        "just", "very", "really", "actually", "because", "while", "when", "then", "than",
    }
    if (
        not was_stopped
        and not closing.is_set()
        and len(_rtrim) >= 20
        and not _rtrim.endswith((".", "!", "?", '"', "'", ")", "”", "’", ":", "…"))
        and (_last_word in _dangling or _rtrim.endswith(("—", "–", "-", ",")))
    ):
        try:
            with ollama_lock:
                _enforce_context_budget(_num_ctx(), None, reserve_output=256)
                cont_msgs = list(history) + [{"role": "assistant", "content": reply}]
                c_stream = llm_backend.chat(
                    model=MODEL,
                    messages=cont_msgs,
                    stream=True,
                    think=False,
                    keep_alive="30m",
                    options={
                        "num_ctx": _num_ctx(),
                        "temperature": 0.75,
                        "top_p": 0.95,
                        "top_k": 20,
                        "repeat_penalty": 1.0,
                        "num_predict": 160,
                        "stop": ["\nYou:"],
                    },
                )
                for c in c_stream:
                    if voice.stopped or closing.is_set():
                        was_stopped = True
                        break
                    piece = (c.get("message") or {}).get("content") or ""
                    if piece:
                        reply += piece
                        emit_ui("hue_token", piece)
                        for sentence in chunker.push(piece):
                            voice.say(sentence)
        except Exception as e:
            hue_log.warn(f"Auto-continue skipped: {e}", tag="LLM")

    if not was_stopped and not closing.is_set():
        for sentence in chunker.flush():
            voice.say(sentence)
        emit_ui("hue_done", {"stopped": False, "text": reply.strip()})
        if (
            not control
            and not _real_pc_actions_ran
            and _PROMISED_ACTION.search(reply or "")
        ):
            emit_ui("chip", "Note: that reply was chat-only — nothing was executed on your PC. Use '/do <task>' to run the desktop agent.")
        if reply.strip():
            history.append({"role": "assistant", "content": reply.strip()})
            if not images:  # skip background memory extraction on raw image asks
                _recent = "\n".join(
                    f"{m['role']}: {str(m.get('content',''))[:160]}"
                    for m in history[-6:] if m.get("role") in ("user", "assistant")
                )
                memory.learn_async(orig_user_text, reply.strip(), MODEL, recent=_recent)
    else:
        emit_ui("hue_done", {"stopped": True, "text": reply.strip()})
        if reply.strip():
            history.append({"role": "assistant", "content": reply.strip()})

    if from_voice and mic_mode == "wake":
        awake_until = time.time() + WAKE_WINDOW_SECS

    # Free base64 image payloads and compact bulky tool outputs so future turns stay fast & never hit 8192 ctx
    _strip_old_images()
    _compact_old_tool_results()
    _trim_history()


_VAGUE_TARGETS = {"it", "that", "this", "there", "here", "one", "them", "thing"}
_COMPLAINT_TAIL = re.compile(r"\b(?:u|you)\s+(?:didn'?t|ddint|did not|never|forgot|missed)\b.*$", re.IGNORECASE)


def _clean_click_target(raw: str) -> str:
    """Clean conversational junk from a click target and resolve pronouns like 'it'."""
    t = _COMPLAINT_TAIL.sub("", raw or "").strip(" .,!?\"'")
    t_core = re.sub(r"^(?:the|a|an|my|this|that)\s+", "", t, flags=re.IGNORECASE).strip().lower()
    if not t or t.lower() in _VAGUE_TARGETS or t_core in _VAGUE_TARGETS:
        return _last_click_target
    if t.lower().startswith(("it ", "that ", "this ")):
        return _last_click_target
    # Avoid scanning the screen for a full complaint sentence
    if len(t.split()) > 6:
        return ""
    return t


def _locate_and_act_on_screen(user_text: str, action: str, target: str, emit_reply: bool = True) -> str:
    """Vision-guided Mini-Skydive: grabs live screen with 0..1000 grid, locates target, then clicks/points."""
    global _last_click_target
    target = _clean_click_target(target)
    if not target:
        msg = "Tell me the exact button or icon name on screen to click (e.g. 'click on Chrome' or 'point at Send')."
        if emit_reply:
            emit_ui("hue_start"); emit_ui("hue_token", msg); emit_ui("hue_done", {"stopped": False, "text": msg})
            voice.say(msg)
        return msg

    _last_click_target = target
    act = action.lower()

    # Step 1: Fast, pixel-exact native Windows UI Automation (0 MB VRAM, ~20-80ms!)
    hit = None
    try:
        hit = uia_ground.find_element(target, max_seconds=1.1)
    except Exception:
        hit = None

    if hit is not None:
        px, py = hit["x"], hit["y"]
        label = hit["name"][:24]
        src_tag = f"UIA/{hit['source']}"
        emit_ui("chip", f"Found '{hit['name']}' via {src_tag} at ({px}, {py}) [score {hit['score']}]")
        if "point" in act or act == "highlight":
            res_txt = desktop.point_at(px, py, label=label, normalized=False)
            emit_ui("chip", f"Tool: point_at(px={px}, py={py}, label={label}) [{src_tag}]")
        else:
            btn = "right" if "right" in act else "left"
            dbl = "double" in act
            res_txt = desktop.click_screen(px, py, button=btn, double=dbl, normalized=False)
            emit_ui("chip", f"Tool: click_screen(px={px}, py={py}, button={btn}, double={dbl}) [{src_tag}]")
        emit_ui("chip", f"Result: {res_txt}")
        reply = f"Found {label} via Windows UIA ({hit['source']}) at ({px}, {py}). {res_txt}"
        if emit_reply:
            emit_ui("hue_start")
            emit_ui("hue_token", reply)
            emit_ui("hue_done", {"stopped": False, "text": reply})
            voice.say(reply)
            history.append({"role": "user", "content": user_text})
            history.append({"role": "assistant", "content": reply})
            _trim_history()
        return reply

    # Step 2: Vision grid fallback for custom-drawn UIs (games, Blender canvas, etc.)
    emit_ui("chip", f"Not in Windows UIA tree — scanning screen grid for '{target}'...")
    try:
        grid_b64 = vision.capture_screen_with_grid_b64(max_width=960)
        vision.capture_screen_b64(max_width=960)  # keep Preview window fresh
    except Exception as e:
        err = f"Error: screen capture failed ({e})"
        emit_ui("chip", err)
        return err

    prompt = (
        f"This screenshot has a 0-1000 coordinate grid (x: 0 left to 1000 right, y: 0 top to 1000 bottom). "
        f"Labels appear on ALL four edges (top, bottom, left, right). "
        f"Find the exact center of the UI element or icon for: '{target}'. "
        f"Note: the Windows taskbar is near y=960-990 at the very bottom if looking for a taskbar icon or Start button. "
        f"Return JSON ONLY: {{\"found\": true/false, \"x\": 0-1000, \"y\": 0-1000, \"label\": \"short name\", \"reason\": \"brief\"}}."
    )
    try:
        with ollama_lock:
            res = llm_backend.chat(
                model=MODEL,
                format="json",
                think=False,
                keep_alive="30m",
                options={"num_ctx": _num_ctx(), "temperature": 0.1},
                messages=[{"role": "user", "content": prompt, "images": [grid_b64]}],
            )
        data = json.loads(res["message"]["content"])
    except Exception as e:
        err = f"Error: vision locate failed ({e})"
        emit_ui("chip", err)
        return err

    if not data.get("found"):
        msg = f"I looked at your screen and couldn't clearly spot '{target}'."
        if emit_reply:
            emit_ui("hue_start"); emit_ui("hue_token", msg); emit_ui("hue_done", {"stopped": False, "text": msg})
            voice.say(msg)
        return msg

    try:
        x = max(0.0, min(1000.0, float(data.get("x", 500))))
        y = max(0.0, min(1000.0, float(data.get("y", 500))))
    except (TypeError, ValueError):
        err = f"Error: invalid coordinates returned ({data!r})"
        emit_ui("chip", err)
        return err
    label = str(data.get("label") or target)[:24]
    act = action.lower()

    if "point" in act or act == "highlight":
        res_txt = desktop.point_at(x, y, label=label)
        emit_ui("chip", f"Tool: point_at(x={int(x)}, y={int(y)}, label={label})")
    else:
        btn = "right" if "right" in act else "left"
        dbl = "double" in act
        res_txt = desktop.click_screen(x, y, button=btn, double=dbl)
        emit_ui("chip", f"Tool: click_screen(x={int(x)}, y={int(y)}, button={btn}, double={dbl})")

    emit_ui("chip", f"Result: {res_txt}")
    reply = f"Spotted {label} at ({int(x)}, {int(y)}). {res_txt}"
    if emit_reply:
        emit_ui("hue_start")
        emit_ui("hue_token", reply)
        emit_ui("hue_done", {"stopped": False, "text": reply})
        voice.say(reply)
        history.append({"role": "user", "content": user_text})
        history.append({"role": "assistant", "content": reply})
        _trim_history()
    return reply


def _say_reply(user_text: str, reply: str):
    emit_ui("hue_start")
    emit_ui("hue_token", reply)
    emit_ui("hue_done", {"stopped": False, "text": reply})
    voice.say(reply)
    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": reply})
    _trim_history()


_ROUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": ["chat", "open_app", "web_search", "pc_task"]},
        "browser": {"type": "string", "enum": ["", "edge", "chrome", "firefox"]},
        "goal": {"type": "string"},
    },
    "required": ["kind", "goal", "browser"],
}

_ROUTE_PROMPT = """Sort the user's LATEST message. Reply with JSON only.
DEFAULT TO "chat" unless the user is asking you to perform an action on the PC right now!
Treat casual lead-ins like "hmm lets test ...", "can you ...", "go ahead and ...", "try ..." before an actual command as real action requests!
kind "web_search": they want to open a browser and search the web (e.g. "open up firefox and search for best things to do on new years eve", "google cats in chrome") and NOTHING else after. Put the named browser ("firefox"/"chrome"/"edge") in `browser`, and ONLY the search words in `goal`.
kind "open_app": they ONLY want an app opened, nothing else after. `goal` is just the app name.
kind "pc_task": explicit multi-step requests that need mouse/keyboard/browser interaction: open an app and do something inside it (other than a plain search), navigate to a URL, click, type, ask a website something, OR short explicit commands ("do it", "try again", "keep going", "well do it").
kind "chat": observations, feedback, comments about how you did ("it seems you have a hard time...", "looks like I will fix that", "nice job", "that was slow"), talking, questions, opinions, timers, notes, PC stats, volume, looking at the screen.
goal: for pc_task, the full task with every detail from the conversation/last_task — NEVER drop the app or browser name, never "it" or "that". For open_app, just the app name. For web_search, just the search query. For chat, empty."""


# Chat-first: only trigger PC control when the message explicitly commands an action.
_COMMENTARY_NOT_COMMAND = re.compile(
    r"^\s*(?:it\s+seems|seems\s+like|looks\s+like|i\s+think|i\s+feel\s+like|i\s+will\s+fix|i'?ll\s+fix|"
    r"i'?m\s+going\s+to\s+fix|you\s+(?:have|had)\s+a\s+hard\s+time|u\s+(?:have|had)\s+a\s+hard\s+time|"
    r"this\s+is\s+|that\s+was\s+|nice\s+|good\s+job|yo\s+wtf|wtf\s+|why\s+|how\s+come|what\s+is\s+|what'?s\s+)\b",
    re.IGNORECASE,
)
_ASKS_FOR_ACTION = re.compile(
    r"\b(?:open|launch|start|close|exit|shut|quit|click|clik|tap|press|hit|type|write|search|look\w* ?up|google|find|"
    r"go(?: to)?|play|put on|draw|sketch|paint|scroll|select|switch|focus|drag|move|pick|choose|send|make|add|new tab|"
    r"ask|tell|reply|answer|submit|enter|run|check|fix|solve|continue|finish|resume|keep going|"
    r"do it|try again|retry|again|agin|tagin|redo|do that|do tha|no mistake\w*|one more time|same thing|"
    r"fill|paste|copy|download|upload|install|create|save|delete|refresh|reload|"
    r"navigate|visit|browse|zoom|read|show|watch|pause|skip|dismiss|accept|decline|minimize|maximize|restore|"
    r"handle|grab|message|post|comment|like|subscribe|follow|log ?in|sign ?in|sign ?up)\b",
    re.IGNORECASE,
)
# Only veto pure cancel/stop commands or meta "why did you..." questions without an action request
_SAYS_NOT_TO = re.compile(
    r"^\s*(?:stop|wait|cancel|abort|never ?mind|hold on|chill|nah|no thanks)\b[.!?, ]*$|"
    r"\b(?:don'?t|do not)\s+(?:touch|do|click|open|type|control|run|press)\b|"
    r"^\s*why\s+(?:did|are|do|didn'?t|aren'?t|won'?t)\b(?!.*\b(?:do it|try again|retry|open|click|ask|go)\b)",
    re.IGNORECASE,
)
_FOLLOWUP_ACTION = re.compile(
    r"^\s*(?:(?:well|ok|okay|then|now|just|please)\s+)*"
    r"(?:do it|do that|do tha|try again|retry|again|agin|tagin|redo|no mistake\w*|one more time|"
    r"keep going|continue|go ahead|handle it|finish it)\s*[.!?]*$",
    re.IGNORECASE,
)


_DIRECT_BROWSER_SEARCH = re.compile(
    r"\b(?:open(?:\s+up)?|launch|use|go\s+to)\s+(firefox|chrome|edge|msedge)\b.*?\b(?:and\s+)?(?:search(?:\s+for)?|google|look\s+up)\s+(.+?)\s*[.!?]*$",
    re.IGNORECASE,
)


def _route(text: str, last_goal: str = "") -> tuple[str, str, str]:
    """Chat-first forced-format router: commentary stays chat; explicit commands act immediately."""
    has_followup = bool(last_goal and _FOLLOWUP_ACTION.search(text))
    if not has_followup and (_COMMENTARY_NOT_COMMAND.search(text) or _SAYS_NOT_TO.search(text) or not _ASKS_FOR_ACTION.search(text)):
        return "chat", "", ""
    # Fast deterministic path for obvious browser searches (0ms, no 4b mislabel!)
    m_bs = _DIRECT_BROWSER_SEARCH.search(text)
    if m_bs:
        b = m_bs.group(1).lower().replace("msedge", "edge")
        q = re.sub(r"^(?:the\s+web\s+for|online\s+for|for)\s+", "", m_bs.group(2).strip(), flags=re.I).strip(" \"'?.!")
        if q:
            return "web_search", q, b
    recent = "\n".join(
        f"{m['role']}: {str(m.get('content', ''))[:200]}"
        for m in history[1:][-6:] if m.get("role") in ("user", "assistant")
    )
    last_block = f"\nLAST_AGENT_TASK: {last_goal} (status: {_last_agent_status or 'unknown'})" if last_goal else ""
    try:
        with ollama_lock:
            res = llm_backend.chat(
                model=MODEL,
                format=_ROUTE_SCHEMA,
                think=False,
                keep_alive="30m",
                options={"num_ctx": _num_ctx(), "temperature": 0, "num_predict": 220},
                messages=[
                    {"role": "system", "content": _ROUTE_PROMPT},
                    {"role": "user", "content": f"Conversation so far:\n{recent}{last_block}\n\nLATEST message: {text}"},
                ],
            )
        data = json.loads(res["message"]["content"])
        kind, goal, browser = data.get("kind"), " ".join(str(data.get("goal") or "").split()), str(data.get("browser") or "")
    except Exception as e:
        emit_ui("chip", f"Couldn't sort that message ({e}), treating it as chat.")
        return "chat", "", ""
    # Guard against small models filling browser+goal while forgetting to switch kind from "chat"
    if kind == "chat" and browser and goal:
        kind = "web_search"
    if kind not in ("open_app", "web_search", "pc_task") or not goal:
        return "chat", "", ""
    return kind, goal, browser


def _run_agent(goal: str, user_text: str, from_voice: bool):
    global awake_until, _last_agent_goal, _last_agent_status
    _last_agent_goal = goal
    _last_agent_status = "running"
    _agent_running.set()
    set_status("thinking")
    emit_ui("chip", f"Agent mode ({llm_backend.short_name(MODEL)}): {goal[:90]} (Esc to stop)")
    try:
        res = agent.run(
            goal=goal,
            model=MODEL,
            num_ctx=_num_ctx(),
            ollama_chat_fn=llm_backend.chat,
            ollama_lock=ollama_lock,
            is_stopped=lambda: (voice.stopped or desktop.is_aborted() or closing.is_set()),
            emit_chip=lambda msg: emit_ui("chip", msg),
            say_fn=lambda msg: voice.say(msg),
            max_steps=16,
        )
    finally:
        _agent_running.clear()
    _last_agent_status = str(res.get("status") or "unknown")
    summary = res.get("summary") or "Done."
    emit_ui("hue_start")
    emit_ui("hue_token", summary)
    emit_ui("hue_done", {"stopped": res.get("status") == "stopped", "text": summary})
    if res.get("status") != "stopped":
        _sc = speech.StreamChunker(first_min=38, next_min=68, max_chars=175)
        for _sent in _sc.push(summary):
            voice.say(_sent)
        for _sent in _sc.flush():
            voice.say(_sent)
    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": summary})
    _trim_history()
    if from_voice and mic_mode == "wake":
        awake_until = time.time() + WAKE_WINDOW_SECS
    if not voice.is_busy():
        set_status("ready" if voice.ready_event.is_set() else "loading")


def brain():
    global awake_until
    while not closing.is_set():
        busy.clear()
        item = jobs.get()
        if item is None:
            return
        busy.set()
        try:
            images = None
            from_voice = False
            if isinstance(item, dict) and item.get("_watcher_agent"):
                # Desktop-agent goal queued by a watcher — run on the brain thread.
                _run_agent(item["goal"], item.get("info", ""), from_voice=False)
                if not voice.is_busy():
                    set_status("ready" if voice.ready_event.is_set() else "loading")
                continue
            if isinstance(item, tuple) and item[0] == "vision":
                text, images = item[1], item[2]
            elif not isinstance(item, str):
                from_voice = True
                set_status("thinking")
                text, meta = ears.transcribe(
                    item,
                    vocab_hint=memory.vocab_hint(),
                    noise_floor=detector.noise_floor,
                )
                if not text:
                    set_status("ready" if voice.ready_event.is_set() else "loading")
                    continue

                # Wake-word gating (bypassed during active 20s conversation window)
                if mic_mode == "wake":
                    matched, rest = ears.extract_wake_command(text)
                    in_window = time.time() < awake_until
                    if matched:
                        _chime(880, 65)
                        awake_until = time.time() + WAKE_WINDOW_SECS
                        if not rest:
                            emit_ui("chip", "Wake word heard — listening for 20s.")
                            voice.reset()
                            voice.say("Yeah?")
                            set_status("awake")
                            continue
                        text = rest
                    elif not in_window:
                        # Ignore background speech not addressed to H.U.E.
                        set_status("ready" if voice.ready_event.is_set() else "loading")
                        continue
            else:
                text = item.strip()
                if not text:
                    continue

            emit_ui("user_msg", text + ("  [image]" if images else ""))

            # Natural voice/text trigger for Deep Research
            rm = _RESEARCH_INTENT.match(text.replace("(shouting) ", "").replace("(quietly) ", ""))
            if rm and not images:
                _run_deep_research_job(rm.group(1).strip())
                continue

            # Natural voice/text trigger for Docs/RAG Quiz Mode
            qm = _QUIZ_INTENT.match(text.replace("(shouting) ", "").replace("(quietly) ", ""))
            if qm and not images:
                topic = qm.group(1).strip()
                hits = rag.search(topic, limit=4) if topic else []
                if hits:
                    ctx = "\n\n".join(f"[{h['file']}] {h['excerpt']}" for h in hits)
                    text = (
                        f"Quiz me on '{topic}' using ONLY these notes/files below. "
                        f"Ask me 1 sharp question right now (wait for my answer before giving the solution):\n\n{ctx}"
                    )
                else:
                    text = (
                        f"Quiz me on '{topic or 'what we discussed'}'. Ask me 1 sharp question right now "
                        f"and wait for my answer before grading it."
                    )

            stripped = text.lower().replace("(shouting) ", "").replace("(quietly) ", "").strip(" .!")
            if stripped == "shut down":
                emit_ui("close")
                return

            desktop.clear_abort()  # Clear any abort flag from previous Send/Esc stop!
            voice.reset()
            note = memory.handle(text)
            if note:
                emit_ui("hue_start")
                emit_ui("hue_token", note)
                emit_ui("hue_done", {"stopped": False, "text": note})
                voice.say(note.splitlines()[0] if len(note) > 220 else note)
                emit_ui("mem_count")
                if from_voice and mic_mode == "wake":
                    awake_until = time.time() + WAKE_WINDOW_SECS
                continue

            clean_txt = text.replace("(shouting) ", "").replace("(quietly) ", "").strip()

            # "/do ..." or "agent, ..." runs straight away, no question asked
            am = _AGENT_TASK_INTENT.match(clean_txt)
            if am and not images:
                if desktop.enabled:
                    _run_agent(am.group(1).strip(), text, from_voice)
                else:
                    _say_reply(text, "Control is off. Turn it on and send that again.")
                continue

            # Fast crisp Pillow art generator (<1s -> opens straight in MS Paint!)
            dm = _DRAW_ART_INTENT.match(clean_txt)
            if dm and not images and "drag" not in clean_txt.lower():
                art_prompt = dm.group(1).strip()
                res = art_gen.generate(art_prompt, open_in_paint=True)
                msg = f"Generated a crisp {res['theme']} drawing ({res['file']}, {res['size'][0]}x{res['size'][1]})" + (
                    " and opened it in Paint." if res["opened"] else f" at {res['path']}."
                )
                emit_ui("chip", f"Tool: make_drawing({art_prompt}) -> {res['file']}")
                _say_reply(text, msg)
                continue

            # Model-aware crutches: keep structured pre-routers for smaller 4b/9b models so they stay reliable.
            # On 35b, skip ALL fragile regex pre-routers and let the single tool-using brain decide naturally!
            if not llm_backend.is_llamacpp(MODEL):
                _opens_app_first = bool(re.match(r"^\s*(?:please\s+|hey\s+hue\s+|yo\s+)?(?:open|launch|start|switch\s+to|focus|go\s+to)\b", clean_txt, re.I))
                if _READ_ALOUD_INTENT.search(clean_txt) and not _opens_app_first and not images:
                    _handle_read_aloud(text, clean_txt)
                    continue
                if _WATCHER_INTENT.search(clean_txt) and not images:
                    _handle_watcher_intent(text, clean_txt)
                    continue
                if desktop.enabled and not images and not memory._GREETING_ONLY.match(clean_txt):
                    set_status("thinking")
                    kind, goal, browser = _route(clean_txt, last_goal=_last_agent_goal)
                    if voice.stopped or desktop.is_aborted() or closing.is_set():
                        continue
                    if kind == "open_app":
                        emit_ui("chip", f"Tool: open_app(app_name={goal})")
                        _say_reply(text, str(tools.run_tool("open_app", {"app_name": goal})))
                        continue
                    if kind == "web_search":
                        emit_ui("chip", f"Tool: browser_search({goal}, {browser or 'default'})")
                        _say_reply(text, tools.browser_search(goal, browser))
                        continue
                    if kind == "pc_task":
                        _run_agent(goal, text, from_voice)
                        continue

            # Instant non-clicking cyan ring preview for "point at ..." / "highlight ..."
            if desktop.enabled and not images:
                cm = _CLICK_INTENT.match(clean_txt)
                if cm and ("point" in cm.group(1).lower() or cm.group(1).lower() == "highlight"):
                    _locate_and_act_on_screen(text, cm.group(1).lower(), cm.group(2).strip(), emit_reply=True)
                    continue

            _run_llm_turn(text, images=images, from_voice=from_voice)

            if not voice.is_busy():
                set_status("ready" if voice.ready_event.is_set() else "loading")
        except Exception as e:
            hue_log.error(f"Brain turn failed: {e}", tag="APP", exc=None if "Ollama isn't running" in str(e) else e)
            emit_ui("hue_done", {"stopped": True, "text": ""})
            emit_ui("chip", f"Error: {e}")
            set_status("error")


def _speak_long(text: str, label: str = ""):
    """Speak the FULL text in <=220-char chunks without dropping words (read-aloud).
    Mic barge-in is ignored while long_form is on; Esc / Stop still cuts playback."""
    if not text:
        return
    voice.set_long_form(True)
    try:
        chunks = speech.split_for_speech(text, max_chars=220)
        if not chunks:
            chunks = [text]
        for chunk in chunks:
            if voice.stopped:
                break
            voice.say(chunk)
            voice.wait()  # blocks the brain thread, not the Tk GUI; honors stop()
    finally:
        voice.set_long_form(False)


def _handle_read_aloud(text: str, clean_txt: str):
    """Read research report / last reply / screen / clipboard aloud in full."""
    global _last_read_pos, _last_research
    low = clean_txt.lower()
    content = ""
    source = "my last reply"

    if "screen" in low or "messages" in low:
        try:
            content = uia_ground.read_foreground_text(max_chars=6000) or ""
        except Exception:
            content = ""
        source = "the screen"
    elif "rest" in low and _last_research:
        topic, report = _last_research
        content = report[_last_read_pos:]
        source = f"the rest of the research on '{topic}'"
    elif _last_research:
        topic, report = _last_research
        content = report
        source = f"the research report on '{topic}'"
        _last_read_pos = 0
    else:
        content = _last_reply_text or ""
        source = "my last reply"

    if not content or len(content.strip()) < 10:
        try:
            cb = _clipboard_get()
        except Exception:
            cb = ""
        if cb and len(cb.strip()) >= 10:
            content = cb
            source = "the clipboard"

    if not content or len(content.strip()) < 10:
        msg = "I don't have anything to read aloud right now. Run a deep research, ask me to read the screen, or paste something first."
        _say_reply(text, msg)
        return

    _say_reply(text, f"Reading {source} aloud now.")
    _speak_long(content)
    emit_ui("chip", f"Read aloud done: {source} ({len(content)} chars)")


def _parse_watcher_trigger(trigger_part: str) -> dict | None:
    t = trigger_part.strip().lower()
    if any(w in t for w in ("opens", "started", "launched", "starts")):
        name = re.sub(r"\b(?:opens|started|launched|starts|app)\b", "", t).strip()
        return {"trigger_type": "app_open", "trigger_value": name}
    if "closes" in t or "exits" in t:
        name = re.sub(r"\b(?:closes|exits|app)\b", "", t).strip()
        return {"trigger_type": "app_close", "trigger_value": name}
    if "focus" in t or "window" in t:
        name = re.sub(r"\b(?:focus|window|is focused)\b", "", t).strip()
        return {"trigger_type": "window_focus", "trigger_value": name}
    m = re.search(r"every\s+(.+)", t)
    if m:
        return {"trigger_type": "interval", "trigger_value": m.group(1).strip()}
    mt = re.search(r"(?:at|time)\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)", t)
    if mt:
        return {"trigger_type": "daily_time", "trigger_value": mt.group(1).strip()}
    mf = re.search(r"(?:file|download)\s*(?:in|at)?\s*(\w+)", t)
    if mf:
        return {"trigger_type": "file_new", "trigger_value": mf.group(1).strip()}
    mc = re.search(r"cpu\s*(?:>|above|over)\s*(\d+)", t)
    if mc:
        return {"trigger_type": "cpu_above", "trigger_value": mc.group(1) + "%"}
    mr = re.search(r"ram\s*(?:>|above|over)\s*(\d+)", t)
    if mr:
        return {"trigger_type": "ram_above", "trigger_value": mr.group(1) + "%"}
    mb = re.search(r"battery\s*(?:<|below|under)\s*(\d+)", t)
    if mb:
        return {"trigger_type": "battery_below", "trigger_value": mb.group(1) + "%"}
    mi = re.search(r"idle\s*(?:for)?\s*(\d+)\s*(?:sec|seconds|s)", t)
    if mi:
        return {"trigger_type": "idle_above", "trigger_value": mi.group(1) + " seconds"}
    return None


def _parse_watcher_action(action_part: str) -> dict:
    a = action_part.strip()
    low = a.lower()
    out = {"tool": "", "args": {}, "say": "", "agent_goal": ""}
    if "set volume" in low or "volume to" in low:
        out["tool"] = "set_volume"
        mv = re.search(r"(\d+)\s*%?", a)
        if mv:
            out["args"]["percent"] = max(0, min(100, int(mv.group(1))))
    elif re.search(r"\b(?:open|launch|start)\b", low) and "app" not in low:
        out["tool"] = "open_app"
        app = re.sub(r"^.*?\b(?:open|launch|start)\s+(?:the\s+)?", "", a, flags=re.I)
        app = re.sub(r"\s+(?:and\s+(?:tell|notify|report|say).*)$", "", app, flags=re.I).strip(" .,!?")
        out["args"]["app_name"] = app or a
    elif "write" in low and ("document" in low or "essay" in low or "word" in low or "note" in low):
        out["tool"] = "write_document"
        mw = re.search(r"(\d+)\s*[- ]?words?\b", low)
        out["args"]["words"] = int(mw.group(1)) if mw else 50
        topic = re.sub(r"^.*?\bwrite\s+(?:a\s+|an\s+)?(?:\d+\s*[- ]?words?\s+)?(?:essay|document|story|note|letter|paragraph|report)?\s*(?:on|about|in word about)?\s*", "", a, flags=re.I).strip(" .,!?")
        out["args"]["topic"] = topic or a
        out["args"]["app"] = "notepad" if ("notepad" in low and "word" not in low) else "word"
    elif "tell me" in low or "say" in low or "report" in low:
        out["say"] = a
    else:
        out["agent_goal"] = a
    return out


def _handle_watcher_intent(text: str, clean_txt: str):
    """'when <trigger> happens do <action> and then report back' -> add_watcher + speak confirmation."""
    m = _WATCHER_INTENT.search(clean_txt)
    if not m:
        _say_reply(text, "I couldn't parse that watcher. Try: 'when Telegram opens set volume to 30 and tell me'.")
        return
    trigger_part = m.group(1).strip()
    action_part = m.group(2).strip()
    trig = _parse_watcher_trigger(trigger_part)
    if not trig:
        _say_reply(text, "I couldn't figure out the trigger. Try 'when Telegram opens', 'every 10 min', 'at 5:30pm', 'CPU > 90', 'battery < 30', or 'idle for 300 seconds'.")
        return
    act = _parse_watcher_action(action_part)
    res = tools.run_tool(
        "add_watcher",
        {
            "trigger_type": trig["trigger_type"],
            "trigger_value": trig["trigger_value"],
            "tool": act["tool"],
            "tool_args": act["args"],
            "say": act["say"],
            "agent_goal": act["agent_goal"],
            "label": trigger_part,
            "repeat": True,
        },
    )
    _say_reply(text, res)


def _on_watcher_fire(w: dict, info: str):
    """Runs on the watcher daemon thread. Execute action + report back (thread-safe: emit_ui/voice.say)."""
    action = w.get("action") or {}
    tool = (action.get("tool") or "").strip()
    say = (action.get("say") or "").strip()
    agent_goal = (action.get("agent_goal") or "").strip()
    wid = w.get("id")
    label = w.get("label") or ""

    if tool:
        try:
            res = tools.run_tool(tool, action.get("args") or {})
            emit_ui("chip", f"Watcher #{wid} ({label}) fired: {info} -> {res}")
            if say:
                voice.say(say)
            else:
                voice.say(f"Watcher #{wid} fired: {info}. {res}")
        except Exception as e:
            emit_ui("chip", f"Watcher #{wid} tool error: {e}")
            if say:
                voice.say(say)
    elif say:
        voice.say(say)

    # Agent goals need the brain thread — queue a dict job.
    if agent_goal:
        jobs.put({
            "_watcher_agent": True,
            "goal": agent_goal,
            "info": info,
            "watcher": w,
        })


def stop_action():
    desktop.abort()
    voice.stop()


def send_action(_=None):
    text = entry.get("1.0", "end").strip()
    if text:
        entry.delete("1.0", "end")
        # Don't abort an in-flight desktop agent — queue the message instead so it runs after.
        if not _agent_running.is_set():
            stop_action()
        jobs.put(text)
    return "break"


def _on_entry_key(event):
    if event.state & 0x0001:  # Shift+Return inserts newline
        return None
    return send_action()


def _run_deep_research_job(topic: str):
    set_status("thinking")
    emit_ui("hue_start")
    try:
        res = web.deep_research(
            topic,
            model=MODEL,
            ollama_lock=ollama_lock,
            on_progress=lambda msg: emit_ui("chip", f"Research: {msg}"),
        )
        emit_ui("hue_done", {"stopped": False, "text": res["report"]})
        emit_ui("chip", f"Saved {res['file']} ({res['sources']} sources, indexed in Docs/RAG).")
        voice.reset()
        _last_research = (topic, res["report"])
        _last_read_pos = 0
        _last_reply_text = res["report"]
        history.append({"role": "assistant", "content": res["report"]})
        _trim_history()
        # Read the full research report aloud (no TLDR-only cap).
        _speak_long(res["report"])
    except Exception as e:
        emit_ui("hue_done", {"stopped": True, "text": ""})
        emit_ui("chip", f"Error: {e}")
    finally:
        if not voice.is_busy():
            set_status("ready" if voice.ready_event.is_set() else "loading")


def research_action(_=None):
    topic = entry.get("1.0", "end").strip()
    if not topic:
        emit_ui("chip", "Type a topic in the chat box first, then click Research (Ctrl+R).")
        return
    entry.delete("1.0", "end")
    stop_action()
    jobs.put(f"deep research {topic}")


def cam_action(_=None):
    """Snap a single frame from the webcam (lens closes immediately) and send to Qwen 3.5 vision."""
    prompt = entry.get("1.0", "end").strip()
    if prompt:
        entry.delete("1.0", "end")
    else:
        prompt = "Look through my webcam and tell me what you actually see in my room or what I'm holding."
    stop_action()
    emit_ui("chip", "Snapping webcam frame...")

    def _cap():
        try:
            b64, cam_name = vision.capture_webcam_b64()
            emit_ui("chip", f"Captured webcam ({cam_name}) — lens closed.")
            jobs.put(("vision", prompt, [b64]))
        except Exception as e:
            emit_ui("chip", f"Error: webcam capture failed ({e})")

    threading.Thread(target=_cap, daemon=True).start()


def screen_action(_=None):
    """Capture primary desktop screenshot and ask H.U.E. to inspect it via Qwen 3.5 vision."""
    prompt = entry.get("1.0", "end").strip()
    if prompt:
        entry.delete("1.0", "end")
    else:
        prompt = "Look at my screen and briefly tell me what you see or help with whatever stands out."
    stop_action()
    emit_ui("chip", "Capturing screen...")

    def _cap():
        try:
            b64 = vision.capture_screen_b64()
            jobs.put(("vision", prompt, [b64]))
        except Exception as e:
            emit_ui("chip", f"Error: screen capture failed ({e})")

    threading.Thread(target=_cap, daemon=True).start()


def talk_action(_=None):
    global mic
    if mic is None:
        stop_action()
        chunks.clear()
        mic = sd.InputStream(
            samplerate=ears.SR,
            channels=1,
            dtype="float32",
            callback=lambda d, *_: chunks.append(d.copy()),
        )
        mic.start()
        talk_btn.config(text="Done", bg=RED, fg="#fff")
        if _mini_refs.get("talk") and _mini_refs["talk"].winfo_exists():
            _mini_refs["talk"].config(text="Done", bg=RED, fg="#fff")
        set_status("listening")
    else:
        mic.stop()
        mic.close()
        mic = None
        talk_btn.config(text="Talk", bg=PANEL_ALT, fg=FG)
        if _mini_refs.get("talk") and _mini_refs["talk"].winfo_exists():
            _mini_refs["talk"].config(text="Talk", bg=PANEL_ALT, fg=FG)
        if chunks:
            jobs.put(np.concatenate(chunks).flatten())
            chunks.clear()


def cycle_mic_mode(_=None):
    global mic_mode, awake_until
    detector.reset()
    awake_until = 0.0
    if mic_mode == "off":
        mic_mode = "handsfree"
        hf_btn.config(text="Hands-free", bg=GREEN, fg="#0d1117")
        emit_ui("chip", "Hands-free ON (talk anytime; barge-in active).")
    elif mic_mode == "handsfree":
        mic_mode = "wake"
        hf_btn.config(text="Wake: Hey Hue", bg=CYAN, fg="#0d1117")
        emit_ui("chip", 'Wake word ON — say "Hey Hue" to talk.')
    else:
        mic_mode = "off"
        hf_btn.config(text="Mic: OFF", bg=PANEL_ALT, fg=MUTED)


def toggle_pin(_=None):
    global pinned
    pinned = not pinned
    root.attributes("-topmost", pinned)
    try:
        import ctypes
        hwnd = ctypes.windll.user32.FindWindowW(None, "H.U.E. — Local HUD")
        if hwnd:
            HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
            SWP_NOMOVE, SWP_NOSIZE = 0x0002, 0x0001
            ctypes.windll.user32.SetWindowPos(
                hwnd, HWND_TOPMOST if pinned else HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE
            )
    except Exception:
        pass
    if pinned:
        pin_btn.config(text="Pinned", bg=CYAN, fg=BG)
    else:
        pin_btn.config(text="Pin", bg=PANEL_ALT, fg=MUTED)


def toggle_control():
    new_state = not desktop.enabled
    desktop.set_enabled(new_state)
    if new_state:
        ctrl_btn.config(text="Control: ON", bg=AMBER, fg="#0d1117")
        # Auto-start live screen feed when Control flips ON (Mini-Skydive style!)
        if not vision.is_live_screen_running():
            vision.start_live_screen(fps=3.0, max_width=960)
        emit_ui("chip", "Mini-Skydive ON — Control + Live Screen active. Press Esc or push mouse to top-left to abort.")
    else:
        desktop.abort()
        ctrl_btn.config(text="Control: OFF", bg=PANEL_ALT, fg=MUTED)
        emit_ui("chip", "Desktop control OFF (view-only).")


def toggle_web():
    if web.enabled:
        web.set_enabled(False)
        web_btn.config(text="Web: OFF", bg=PANEL_ALT, fg=MUTED)
        emit_ui("chip", "Web search OFF — strictly offline.")
        threading.Thread(target=lambda: mcp_client.start_all(allow_http=False), daemon=True).start()
        return

    def _check():
        if web.is_online():
            web.set_enabled(True)
            root.after(0, lambda: web_btn.config(text="Web: ON", bg=GREEN, fg="#0d1117"))
            emit_ui("chip", f"Web search ON ({web.status_label()}).")
            logs = mcp_client.start_all(allow_http=True)
            for ln in logs:
                if ln.startswith("Connected MCP"):
                    emit_ui("chip", ln)
        else:
            web.set_enabled(False)
            root.after(0, lambda: web_btn.config(text="Web: OFF", bg=PANEL_ALT, fg=MUTED))
            emit_ui("chip", "You're offline — Web search stays OFF.")

    threading.Thread(target=_check, daemon=True).start()


def toggle_model():
    global MODEL
    old = MODEL
    cycle = list(_MODEL_CYCLE) if llm_backend.available_35b() else list(_MODEL_CYCLE[:2])
    idx = cycle.index(MODEL) if MODEL in cycle else 0
    new = cycle[(idx + 1) % len(cycle)]
    MODEL = new
    short = llm_backend.short_name(new)
    color = GREEN if short == "35b" else (CYAN if short == "9b" else MUTED)
    model_btn.config(text=f"Brain: {short}", fg=color)
    _llm_ready.clear()
    set_status("loading")
    hue_log.info(f"Switching brain: {llm_backend.short_name(old)} -> {short}", tag="LLM")
    emit_ui("chip", f"Switching brain to {short} (unloading {llm_backend.short_name(old)})...")
    set_progress(True, f"Unloading {llm_backend.short_name(old)}...", pct=5, indeterminate=True)

    def _swap():
        try:
            if not llm_backend.is_llamacpp(new) and not llm_backend.available_ollama():
                set_progress(False)
                msg = f"Can't switch to {short}: couldn't find ollama.exe or running Ollama server."
                hue_log.warn(msg, tag="LLM")
                emit_ui("chip", f"Error: {msg}")
                _push_web_state()
                return
            with ollama_lock:
                llm_backend.unload(old)
                if llm_backend.is_llamacpp(new):
                    emit_ui("chip", "Starting local CUDA 12 llama-server for 35B-A3B IQ3_M...")
                    llm_backend.ensure_server(
                        timeout_s=75.0,
                        on_progress=lambda p, st: set_progress(True, st, pct=p),
                    )
                    note = " MoE GPU+RAM (~2.8 GB VRAM, ~5 GB free, ctx=8192)."
                else:
                    if not llm_backend.ollama_ok(0.6):
                        emit_ui("chip", f"Auto-starting local Ollama server for {short}...")
                        llm_backend.ensure_ollama(
                            timeout_s=35.0,
                            on_progress=lambda p, st: set_progress(True, st, pct=p),
                        )
                    note = " Tight VRAM next to GPU voice (num_ctx=2048)." if short == "9b" else " num_ctx=4096."
            _llm_ready.set()
            set_progress(True, f"Brain {short} ready!", pct=100)
            if voice.ready_event.is_set():
                set_status("ready")
            root.after(1200, lambda: _prog_state.get("pct") == 100 and set_progress(False))
            emit_ui("chip", f"Brain set to {short}.{note}")
            _push_web_state()
        except Exception as e:
            set_progress(False)
            hue_log.error(f"Model switch failed: {e}", tag="LLM", exc=e)
            emit_ui("chip", f"Error: {e}")

    threading.Thread(target=_swap, daemon=True).start()


def _copy_text(text: str):
    if not text:
        return
    try:
        root.clipboard_clear()
        root.clipboard_append(text)
    except Exception:
        pass


def _replay_text(text: str):
    if not text:
        return
    voice.stop()
    voice.reset()
    chunker = speech.StreamChunker(first_min=38, next_min=68, max_chars=175)
    for s in chunker.push(text):
        voice.say(s)
    for s in chunker.flush():
        voice.say(s)


def _wrap_width() -> int:
    w = chat_canvas.winfo_width()
    if w < 200:
        w = 720
    return max(200, int(w * 0.72))


def _near_bottom() -> bool:
    try:
        _, bottom = chat_canvas.yview()
        return bottom >= 0.94
    except Exception:
        return True


def _scroll_bottom(force: bool = False):
    if force or _near_bottom():
        chat_canvas.update_idletasks()
        chat_canvas.yview_moveto(1.0)


def _add_chip(text: str, color: str = MUTED):
    stick = _near_bottom()
    row = tk.Frame(chat_inner, bg=BG)
    row.pack(fill="x", padx=12, pady=3)
    lbl = tk.Label(
        row, text=text, bg=SYS_BUBBLE, fg=color,
        font=("Consolas", 8), padx=10, pady=3,
        highlightbackground=BORDER, highlightthickness=1,
        wraplength=max(220, int(max(400, chat_canvas.winfo_width()) * 0.85)),
        justify="center",
    )
    lbl.pack(anchor="center")
    _bubble_labels.append((lbl, "chip"))
    _scroll_bottom(force=stick)


def _add_user_bubble(raw_text: str, ts: str | None = None, persist: bool = True):
    stamp = ts or _ts()
    if persist:
        chatlog.add("user", raw_text, stamp)
    tone = None
    display = raw_text
    if display.startswith("(shouting) "):
        tone = ("LOUD", RED)
        display = display[len("(shouting) "):]
    elif display.startswith("(quietly) "):
        tone = ("QUIET", PURPLE)
        display = display[len("(quietly) "):]

    row = tk.Frame(chat_inner, bg=BG)
    row.pack(fill="x", padx=14, pady=(8, 4))

    card = tk.Frame(
        row, bg=USER_BUBBLE, padx=12, pady=8,
        highlightbackground=USER_BORDER, highlightthickness=1,
    )
    card.pack(side="right", anchor="e")

    hdr = tk.Frame(card, bg=USER_BUBBLE)
    hdr.pack(fill="x", pady=(0, 3))
    tk.Label(hdr, text="You", bg=USER_BUBBLE, fg=CYAN, font=("Segoe UI", 8, "bold")).pack(side="left")
    if tone:
        tk.Label(hdr, text=f" · {tone[0]}", bg=USER_BUBBLE, fg=tone[1], font=("Consolas", 7, "bold")).pack(side="left")
    tk.Label(hdr, text=f"  {stamp}", bg=USER_BUBBLE, fg=MUTED, font=("Segoe UI", 8)).pack(side="right")

    lbl = tk.Label(
        card, text=display, bg=USER_BUBBLE, fg=FG,
        font=("Segoe UI", 10), justify="left", anchor="w",
        wraplength=_wrap_width(),
    )
    lbl.pack(anchor="w")
    _bubble_labels.append((lbl, "msg"))
    _scroll_bottom(force=True)


def _start_hue_bubble():
    global _active_hue
    row = tk.Frame(chat_inner, bg=BG)
    row.pack(fill="x", padx=14, pady=(8, 4))

    card = tk.Frame(
        row, bg=HUE_BUBBLE, padx=12, pady=8,
        highlightbackground=HUE_BORDER, highlightthickness=1,
    )
    card.pack(side="left", anchor="w")

    hdr = tk.Frame(card, bg=HUE_BUBBLE)
    hdr.pack(fill="x", pady=(0, 3))
    tk.Label(hdr, text="H.U.E.", bg=HUE_BUBBLE, fg=CYAN, font=("Segoe UI", 8, "bold")).pack(side="left")
    tk.Label(hdr, text=f"  {_ts()}", bg=HUE_BUBBLE, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")

    actions = tk.Frame(hdr, bg=HUE_BUBBLE)
    actions.pack(side="right", padx=(14, 0))

    lbl = tk.Label(
        card, text="Thinking...", bg=HUE_BUBBLE, fg=MUTED,
        font=("Segoe UI", 10), justify="left", anchor="w",
        wraplength=_wrap_width(),
    )
    lbl.pack(anchor="w")
    _bubble_labels.append((lbl, "msg"))
    _active_hue = {"card": card, "label": lbl, "text": "", "actions": actions, "thinking": True}
    _scroll_bottom(force=True)


def _append_hue_text(piece: str):
    global _active_hue
    if _active_hue is None:
        _start_hue_bubble()
    stick = _near_bottom()
    if _active_hue["thinking"]:
        _active_hue["thinking"] = False
        _active_hue["label"].config(fg=FG)
    _active_hue["text"] += piece
    _active_hue["label"].config(text=_active_hue["text"])
    if stick:
        _scroll_bottom(force=True)


def _add_saved_hue_bubble(final_text: str, stamp: str):
    row = tk.Frame(chat_inner, bg=BG)
    row.pack(fill="x", padx=14, pady=(8, 4))
    card = tk.Frame(
        row, bg=HUE_BUBBLE, padx=12, pady=8,
        highlightbackground=HUE_BORDER, highlightthickness=1,
    )
    card.pack(side="left", anchor="w")
    hdr = tk.Frame(card, bg=HUE_BUBBLE)
    hdr.pack(fill="x", pady=(0, 3))
    tk.Label(hdr, text="H.U.E.", bg=HUE_BUBBLE, fg=CYAN, font=("Segoe UI", 8, "bold")).pack(side="left")
    tk.Label(hdr, text=f"  {stamp}", bg=HUE_BUBBLE, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")
    lbl = tk.Label(
        card, text=final_text, bg=HUE_BUBBLE, fg=FG,
        font=("Segoe UI", 10), justify="left", anchor="w",
        wraplength=_wrap_width(),
    )
    lbl.pack(anchor="w")
    _bubble_labels.append((lbl, "msg"))


def _finish_hue_bubble(info: dict):
    global _active_hue
    if _active_hue is None:
        return
    bubble = _active_hue
    _active_hue = None

    final_text = (info.get("text") or bubble["text"]).strip()
    was_stopped = bool(info.get("stopped"))

    if not final_text:
        bubble["card"].master.destroy()
        return

    bubble["label"].config(fg=FG, text=final_text + ("  [stopped]" if was_stopped else ""))
    chatlog.add("assistant", final_text, _ts())

    def _mk_action(label, cmd):
        b = tk.Label(
            bubble["actions"], text=label, bg=HUE_BUBBLE, fg=MUTED,
            font=("Segoe UI", 8), cursor="hand2", padx=4,
        )
        b.pack(side="left")
        b.bind("<Button-1>", lambda _e: cmd())
        b.bind("<Enter>", lambda _e: b.config(fg=CYAN))
        b.bind("<Leave>", lambda _e: b.config(fg=MUTED))
        return b

    copy_btn = _mk_action(
        "Copy",
        lambda t=final_text: (
            _copy_text(t),
            copy_btn.config(text="Copied"),
            root.after(1000, lambda: copy_btn.winfo_exists() and copy_btn.config(text="Copy")),
        ),
    )
    _mk_action("Replay", lambda t=final_text: _replay_text(t))
    _mk_action("Read aloud", lambda t=final_text: _speak_long(t))
    _scroll_bottom(force=False)


def clear_chat(_=None):
    global _active_hue
    history[:] = [history[0]]
    chatlog.clear()
    _active_hue = None
    _bubble_labels.clear()
    for w in chat_inner.winfo_children():
        w.destroy()
    _add_chip("Chat & saved transcript cleared — memories, notes, and timers kept intact.")
    try:
        web_ui.publish("clear")
    except Exception:
        pass


def hear_loop():
    with sd.InputStream(samplerate=ears.SR, channels=1, dtype="float32") as stream:
        while not closing.is_set():
            try:
                block = stream.read(ears.BLOCK)[0].flatten()
            except Exception:
                continue
            rms = float(np.sqrt(np.mean(block ** 2))) if len(block) else 0.0
            mic_level[0] = rms
            mic_level[1] = detector.barge_threshold() if voice.is_busy() and barge_in_enabled else detector.threshold()

            if mic_mode == "off" or mic is not None:
                if detector.talking:
                    detector.reset()
                continue

            # Natural barge-in: interrupt H.U.E. mid-sentence, WITHOUT letting TTS echo/noise kill an active agent run!
            if _agent_running.is_set():
                continue
            if voice.is_busy():
                if barge_in_enabled and detector.feed_barge_in(block):
                    stop_action()
                    emit_ui("chip", "Barge-in — interrupted, listening...")
                    set_status("listening")
                continue

            if busy.is_set():
                continue

            audio, _, _ = detector.feed(block)
            if detector.talking and not busy.is_set():
                set_status("listening")
            if audio is not None:
                busy.set()
                jobs.put(audio)


def open_vision_preview(auto: bool = False):
    """Pop-out window showing the EXACT Raw vs Glare-Fixed frame H.U.E. receives."""
    global preview_win
    if preview_win is not None and preview_win.winfo_exists():
        if not auto:
            preview_win.lift()
        _refresh_preview_window()
        return

    preview_win = tk.Toplevel(root)
    preview_win.title("H.U.E. Vision Preview (What H.U.E. Sees)")
    preview_win.geometry("760x480")
    preview_win.configure(bg=BG)

    info_lbl = tk.Label(preview_win, text="No frame captured yet.", bg=PANEL, fg=CYAN, font=("Consolas", 9), anchor="w", padx=12, pady=7)
    info_lbl.pack(fill="x")

    img_row = tk.Frame(preview_win, bg=BG, padx=10, pady=8)
    img_row.pack(fill="both", expand=True)

    left_card = tk.Frame(img_row, bg=PANEL, padx=6, pady=6, highlightbackground=BORDER, highlightthickness=1)
    left_card.pack(side="left", fill="both", expand=True, padx=(0, 5))
    tk.Label(left_card, text="RAW", bg=PANEL, fg=MUTED, font=("Consolas", 8, "bold")).pack(anchor="w")
    raw_lbl = tk.Label(left_card, bg=PANEL, fg=MUTED, text="(empty)")
    raw_lbl.pack(fill="both", expand=True)

    right_card = tk.Frame(img_row, bg=PANEL, padx=6, pady=6, highlightbackground=CYAN, highlightthickness=1)
    right_card.pack(side="left", fill="both", expand=True, padx=(5, 0))
    tk.Label(right_card, text="SENT TO H.U.E. (GLARE-FIXED)", bg=PANEL, fg=CYAN, font=("Consolas", 8, "bold")).pack(anchor="w")
    fix_lbl = tk.Label(right_card, bg=PANEL, fg=MUTED, text="(empty)")
    fix_lbl.pack(fill="both", expand=True)

    ctrl = tk.Frame(preview_win, bg=PANEL, padx=10, pady=8, highlightbackground=BORDER, highlightthickness=1)
    ctrl.pack(fill="x")

    glare_var = tk.BooleanVar(value=vision.glare_fix_enabled)
    exp_var = tk.DoubleVar(value=vision.exposure_bias)

    def sync_opts(*_):
        vision.glare_fix_enabled = bool(glare_var.get())
        vision.exposure_bias = round(float(exp_var.get()), 2)

    tk.Checkbutton(
        ctrl, text="Anti-Glare Fix (OpenCV CLAHE)", variable=glare_var, command=sync_opts,
        bg=PANEL, fg=FG, selectcolor=BG, activebackground=PANEL, activeforeground=FG, font=("Segoe UI", 9),
    ).pack(side="left")

    tk.Label(ctrl, text="  Exposure:", bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(side="left")
    tk.Scale(
        ctrl, variable=exp_var, from_=-3.0, to=2.0, resolution=0.5, orient="horizontal",
        length=110, bg=PANEL, fg=FG, troughcolor=BG, highlightthickness=0, command=sync_opts,
    ).pack(side="left", padx=4)

    def test_snap():
        info_lbl.config(text="Snapping test webcam frame...")
        def _go():
            try:
                vision.capture_webcam_b64()
            except Exception as e:
                emit_ui("chip", f"Error: webcam capture failed ({e})")
        threading.Thread(target=_go, daemon=True).start()

    live_btn = tk.Button(ctrl, text="Live Cam", relief="flat", padx=8, pady=3, font=("Segoe UI", 8, "bold"), bg=GREEN if vision.is_live_running() else PANEL_ALT, fg="#0d1117" if vision.is_live_running() else MUTED)
    scr_live_btn = tk.Button(ctrl, text="Live Screen", relief="flat", padx=8, pady=3, font=("Segoe UI", 8, "bold"), bg=PURPLE if vision.is_live_screen_running() else PANEL_ALT, fg="#0d1117" if vision.is_live_screen_running() else MUTED)

    def _sync_live_btns():
        cam_on = vision.is_live_running()
        scr_on = vision.is_live_screen_running()
        live_btn.config(text="Cam: LIVE" if cam_on else "Live Cam", bg=GREEN if cam_on else PANEL_ALT, fg="#0d1117" if cam_on else MUTED)
        scr_live_btn.config(text="Screen: LIVE" if scr_on else "Live Screen", bg=PURPLE if scr_on else PANEL_ALT, fg="#0d1117" if scr_on else MUTED)

    def toggle_live_cam():
        if vision.is_live_running():
            vision.stop_live_webcam()
        else:
            vision.start_live_webcam(fps=12.0, max_width=800)
        _sync_live_btns()

    def toggle_live_screen():
        if vision.is_live_screen_running():
            vision.stop_live_screen()
        else:
            vision.start_live_screen(fps=4.0, max_width=960)
        _sync_live_btns()

    live_btn.config(command=toggle_live_cam)
    scr_live_btn.config(command=toggle_live_screen)

    def on_preview_close():
        vision.stop_live_webcam()
        if not desktop.enabled:
            vision.stop_live_screen()
        preview_win.destroy()

    preview_win.protocol("WM_DELETE_WINDOW", on_preview_close)

    tk.Button(ctrl, text="Snap Cam", command=test_snap, bg=CYAN, fg=BG, relief="flat", padx=8, pady=3, font=("Segoe UI", 8, "bold")).pack(side="right", padx=(3, 0))
    live_btn.pack(side="right", padx=3)
    scr_live_btn.pack(side="right", padx=3)

    preview_win._widgets = (info_lbl, raw_lbl, fix_lbl)
    _refresh_preview_window()


def _refresh_preview_window():
    global _preview_photo_refs
    if preview_win is None or not preview_win.winfo_exists():
        return
    import io
    raw_b, fix_b, meta = vision.get_last_frames()
    info_lbl, raw_lbl, fix_lbl = preview_win._widgets
    if not raw_b and not fix_b:
        info_lbl.config(text="No frame captured yet — click Test Snap or Cam.")
        return

    desc = f"{meta.get('source', '?')} [{meta.get('backend', meta.get('kind', ''))}] @ {meta.get('ts', '')}"
    if "blown_before_pct" in meta:
        desc += f"  |  Glare >242: {meta['blown_before_pct']}% → {meta['blown_after_pct']}%  |  Avg light: {meta['mean_before']} → {meta['mean_after']}"
    elif meta.get("glare_fix") is False:
        desc += "  |  Anti-Glare OFF (raw)"
    info_lbl.config(text=desc)

    refs = []
    for data_bytes, lbl in ((raw_b, raw_lbl), (fix_b, fix_lbl)):
        if not data_bytes:
            continue
        im = Image.open(io.BytesIO(data_bytes))
        im.thumbnail((355, 330))
        tk_img = ImageTk.PhotoImage(im)
        lbl.config(image=tk_img, text="")
        refs.append(tk_img)
    _preview_photo_refs = refs


def _mem_btn_text() -> str:
    m = memory.count()
    e = memory.episode_count()
    p = memory.pending_count()
    w = watchers.count()
    extra = []
    if p:
        extra.append(f"{p}?")
    if w:
        extra.append(f"{w}W")
    base = f"Memories ({m}+{e})" if e else f"Memories ({m})"
    return f"{base} · {' '.join(extra)}" if extra else base


def open_memories():
    global mem_win
    if mem_win is not None and mem_win.winfo_exists():
        mem_win.lift()
        return

    mem_win = tk.Toplevel(root)
    mem_win.title("H.U.E. Memory Bank (Facts + Session Notes)")
    mem_win.geometry("680x540")
    mem_win.configure(bg=BG)

    top = tk.Frame(mem_win, bg=PANEL, padx=10, pady=8)
    top.pack(fill="x")
    tk.Label(top, text="Search:", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
    search_var = tk.StringVar()
    tk.Entry(top, textvariable=search_var, bg=BG, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI", 10)).pack(side="left", fill="x", expand=True, padx=6)

    tk.Label(mem_win, text="Saved Facts & Preferences:", bg=BG, fg=CYAN, font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(6, 0))
    lst = tk.Listbox(
        mem_win, bg=PANEL, fg=FG, selectbackground=CYAN, selectforeground=BG,
        font=("Consolas", 10), bd=0, highlightthickness=1, highlightbackground=BORDER,
    )
    lst.pack(fill="both", expand=True, padx=10, pady=(2, 6))

    tk.Label(mem_win, text="Session Notes (hidden memory injected only when referencing past chats):", bg=BG, fg=AMBER, font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10)
    ep_lst = tk.Listbox(
        mem_win, height=5, bg=PANEL, fg=FG, selectbackground=AMBER, selectforeground=BG,
        font=("Consolas", 9), bd=0, highlightthickness=1, highlightbackground=BORDER,
    )
    ep_lst.pack(fill="x", padx=10, pady=(2, 6))

    tk.Label(mem_win, text="Pending Review (smart memory gate — not yet active):", bg=BG, fg=AMBER, font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(8, 0))
    pen_lst = tk.Listbox(
        mem_win, height=4, bg=PANEL, fg=FG, selectbackground=CYAN, selectforeground=BG,
        font=("Consolas", 9), bd=0, highlightthickness=1, highlightbackground=BORDER,
    )
    pen_lst.pack(fill="x", padx=10, pady=(2, 6))

    id_map = []
    ep_map = []
    pen_map = []

    def refresh(*_):
        lst.delete(0, "end")
        id_map.clear()
        q = search_var.get().strip()
        for mid, cat, content, imp, uses, src in memory.rows(search=q if q else None):
            id_map.append(mid)
            lst.insert("end", f"#{mid:<3} [{cat:<10}] ★{imp}  {content}   (used {uses}x)")

        ep_lst.delete(0, "end")
        ep_map.clear()
        for eid, mood, summary in memory.episodes_rows():
            ep_map.append(eid)
            ep_lst.insert("end", f"E#{eid:<2} [{mood}] {summary}")

        pen_lst.delete(0, "end")
        pen_map.clear()
        for mid, cat, content, imp, conf, src, created in memory.pending_rows():
            pen_map.append(mid)
            pen_lst.insert("end", f"#{mid:<3} [{cat:<10}] ({conf:.2f}) {content}")

        mem_btn.config(text=_mem_btn_text())

    search_var.trace_add("write", refresh)

    add_bar = tk.Frame(mem_win, bg=BG, padx=10, pady=4)
    add_bar.pack(fill="x")
    cat_var = tk.StringVar(value="preference")
    ttk.Combobox(add_bar, textvariable=cat_var, values=list(memory.VALID_CATEGORIES), width=11, state="readonly").pack(side="left", padx=(0, 6))
    new_entry = tk.Entry(add_bar, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI", 10))
    new_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

    def do_add(_=None):
        txt = new_entry.get().strip()
        if not txt:
            return
        memory.add(txt, category=cat_var.get(), importance=4, source="explicit")
        new_entry.delete(0, "end")
        refresh()

    def do_del():
        sel = lst.curselection()
        ep_sel = ep_lst.curselection()
        pen_sel = pen_lst.curselection()
        for idx in reversed(sel):
            memory.delete(id_map[idx])
        for idx in reversed(ep_sel):
            memory.delete_episode(ep_map[idx])
        for idx in reversed(pen_sel):
            memory.delete(pen_map[idx])
        refresh()

    def do_approve():
        sel = pen_lst.curselection()
        for idx in reversed(sel):
            memory.approve(pen_map[idx])
        refresh()

    def do_reject():
        sel = pen_lst.curselection()
        for idx in reversed(sel):
            memory.reject(pen_map[idx])
        refresh()

    def do_clear_eps():
        n = memory.clear_episodes()
        emit_ui("chip", f"Cleared {n} saved session notes.")
        refresh()

    def do_wipe_all():
        m, e = memory.clear_all_memories()
        chatlog.clear()
        emit_ui("chip", f"Wiped {m} facts, {e} session notes, and saved chat transcript.")
        refresh()

    auto_btn = tk.Button(
        top,
        text="Auto-learn: ON" if memory.auto_learn_enabled else "Auto-learn: OFF",
        bg=GREEN if memory.auto_learn_enabled else PANEL_ALT,
        fg="#0d1117" if memory.auto_learn_enabled else MUTED,
        relief="flat", padx=8, font=("Segoe UI", 8, "bold"),
    )

    def toggle_auto():
        memory.auto_learn_enabled = not memory.auto_learn_enabled
        auto_btn.config(
            text="Auto-learn: ON" if memory.auto_learn_enabled else "Auto-learn: OFF",
            bg=GREEN if memory.auto_learn_enabled else PANEL_ALT,
            fg="#0d1117" if memory.auto_learn_enabled else MUTED,
        )

    auto_btn.config(command=toggle_auto)

    smart_btn = tk.Button(
        top,
        text="Smart memory: ON" if memory.smart_memory_enabled() else "Smart memory: OFF",
        bg=GREEN if memory.smart_memory_enabled() else PANEL_ALT,
        fg="#0d1117" if memory.smart_memory_enabled() else MUTED,
        relief="flat", padx=8, font=("Segoe UI", 8, "bold"),
    )

    def toggle_smart():
        memory.set_smart_memory(not memory.smart_memory_enabled())
        smart_btn.config(
            text="Smart memory: ON" if memory.smart_memory_enabled() else "Smart memory: OFF",
            bg=GREEN if memory.smart_memory_enabled() else PANEL_ALT,
            fg="#0d1117" if memory.smart_memory_enabled() else MUTED,
        )

    smart_btn.config(command=toggle_smart)

    new_entry.bind("<Return>", do_add)
    tk.Button(add_bar, text="Add", command=do_add, bg=CYAN, fg=BG, relief="flat", padx=10, font=("Segoe UI", 9, "bold")).pack(side="left", padx=2)
    tk.Button(add_bar, text="Delete Selected", command=do_del, bg=RED, fg="#fff", relief="flat", padx=10, font=("Segoe UI", 9)).pack(side="left", padx=2)
    tk.Button(add_bar, text="Approve #", command=do_approve, bg=GREEN, fg=BG, relief="flat", padx=8, font=("Segoe UI", 9, "bold")).pack(side="left", padx=2)
    tk.Button(add_bar, text="Reject #", command=do_reject, bg=RED, fg="#fff", relief="flat", padx=8, font=("Segoe UI", 9, "bold")).pack(side="left", padx=2)
    tk.Button(top, text="Wipe All", command=do_wipe_all, bg=RED, fg="#fff", relief="flat", padx=8, font=("Segoe UI", 8, "bold")).pack(side="right", padx=(4, 0))
    tk.Button(top, text="Clear Session Notes", command=do_clear_eps, bg=PANEL_ALT, fg=AMBER, relief="flat", padx=8, font=("Segoe UI", 8)).pack(side="right", padx=(4, 0))
    smart_btn.pack(side="right", padx=(4, 0))
    auto_btn.pack(side="right", padx=(4, 0))
    tk.Button(top, text="Refresh", command=refresh, bg=PANEL_ALT, fg=FG, relief="flat", padx=8, font=("Segoe UI", 9)).pack(side="right")
    refresh()


def open_docs():
    global docs_win
    if docs_win is not None and docs_win.winfo_exists():
        docs_win.lift()
        return

    docs_win = tk.Toplevel(root)
    docs_win.title("H.U.E. Local Docs / RAG Index")
    docs_win.geometry("640x480")
    docs_win.configure(bg=BG)

    info_lbl = tk.Label(docs_win, text="", bg=PANEL, fg=CYAN, font=("Consolas", 9), anchor="w", padx=12, pady=8)
    info_lbl.pack(fill="x")

    lst = tk.Listbox(
        docs_win, height=6, bg=PANEL, fg=FG, selectbackground=CYAN, selectforeground=BG,
        font=("Consolas", 9), bd=0, highlightthickness=1, highlightbackground=BORDER,
    )
    lst.pack(fill="x", padx=10, pady=(8, 4))

    btn_row = tk.Frame(docs_win, bg=BG, padx=10)
    btn_row.pack(fill="x")

    def refresh_sources():
        lst.delete(0, "end")
        for s in rag.list_sources():
            lst.insert("end", s)
        st = rag.stats()
        info_lbl.config(text=f"Indexed: {st['sources']} folders  |  {st['files']} files  |  {st['chunks']} chunks (SQLite FTS5, 0 VRAM)")

    def add_dir():
        folder = filedialog.askdirectory(title="Pick a folder to index (notes, scripts, docs)")
        if not folder:
            return
        info_lbl.config(text=f"Indexing {folder}...")

        def _go():
            ok, msg = rag.add_folder(folder)
            docs_win.after(0, refresh_sources)
            emit_ui("chip", msg if ok else f"Error: {msg}")

        threading.Thread(target=_go, daemon=True).start()

    def rem_dir():
        sel = lst.curselection()
        if not sel:
            return
        rag.remove_folder(lst.get(sel[0]))
        refresh_sources()

    def reindex():
        info_lbl.config(text="Re-indexing...")

        def _go():
            st = rag.index_all()
            docs_win.after(0, refresh_sources)
            emit_ui("chip", f"RAG re-indexed: {st['updated']} updated, {st['total_files']} files.")

        threading.Thread(target=_go, daemon=True).start()

    tk.Button(btn_row, text="Add Folder", command=add_dir, bg=CYAN, fg=BG, relief="flat", padx=10, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 4))
    tk.Button(btn_row, text="Remove", command=rem_dir, bg=RED, fg="#fff", relief="flat", padx=10, font=("Segoe UI", 9)).pack(side="left", padx=4)
    tk.Button(btn_row, text="Re-index", command=reindex, bg=PANEL_ALT, fg=FG, relief="flat", padx=10, font=("Segoe UI", 9)).pack(side="left", padx=4)

    tk.Label(docs_win, text="Test search:", bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w", padx=10, pady=(12, 2))
    srow = tk.Frame(docs_win, bg=BG, padx=10)
    srow.pack(fill="x")
    s_var = tk.StringVar()
    s_entry = tk.Entry(srow, textvariable=s_var, bg=PANEL, fg=FG, insertbackground=FG, relief="flat", font=("Segoe UI", 10))
    s_entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

    out_box = tk.Text(docs_win, bg=PANEL, fg=FG, font=("Consolas", 9), wrap="word", bd=0, padx=8, pady=8)
    out_box.pack(fill="both", expand=True, padx=10, pady=8)

    def do_search(_=None):
        hits = rag.search(s_var.get().strip(), limit=5)
        out_box.delete("1.0", "end")
        if not hits:
            out_box.insert("end", "No matches.\n")
            return
        for h in hits:
            out_box.insert("end", f"=== {h['file']} (chunk {h['chunk']}) ===\n{h['excerpt']}\n\n")

    def open_notes_dir():
        os.makedirs(rag.NOTES_DIR, exist_ok=True)
        os.startfile(rag.NOTES_DIR)

    def import_mcp():
        ok, msg = mcp_client.import_from_lmstudio()
        emit_ui("chip", msg if ok else f"Error: {msg}")
        if ok:
            threading.Thread(
                target=lambda: [emit_ui("chip", ln) for ln in mcp_client.start_all(allow_http=web.enabled)],
                daemon=True,
            ).start()

    s_entry.bind("<Return>", do_search)
    tk.Button(srow, text="Search", command=do_search, bg=PANEL_ALT, fg=FG, relief="flat", padx=10).pack(side="left", padx=(0, 4))
    tk.Button(srow, text="Import LM Studio MCP", command=import_mcp, bg=PANEL_ALT, fg=PURPLE, relief="flat", padx=8).pack(side="left", padx=(0, 4))
    tk.Button(srow, text="Open Notes", command=open_notes_dir, bg=PANEL_ALT, fg=AMBER, relief="flat", padx=8).pack(side="left")
    refresh_sources()


def open_voice():
    global voice_win
    if voice_win is not None and voice_win.winfo_exists():
        voice_win.lift()
        return

    voice_win = tk.Toplevel(root)
    voice_win.title("H.U.E. Voice Lab")
    voice_win.geometry("470x500")
    voice_win.configure(bg=BG)

    body = tk.Frame(voice_win, bg=BG, padx=14, pady=12)
    body.pack(fill="both", expand=True)

    status_lbl = tk.Label(body, text="", bg=BG, fg=CYAN, font=("Segoe UI", 9))
    status_lbl.pack(anchor="w", pady=(0, 6))

    presets_row = tk.Frame(body, bg=BG)
    presets_row.pack(fill="x", pady=(0, 8))
    tk.Label(presets_row, text="Presets:", bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(side="left", padx=(0, 6))

    temp_var = tk.DoubleVar(value=voice.params.get("temperature", 0.72))
    top_p_var = tk.DoubleVar(value=voice.params.get("top_p", 0.88))
    top_k_var = tk.IntVar(value=int(voice.params.get("top_k", 120)))
    hf_var = tk.DoubleVar(value=detector.base_threshold)
    barge_var = tk.BooleanVar(value=barge_in_enabled)
    barge_mult_var = tk.DoubleVar(value=detector.barge_mult)

    def apply_params(msg="Applied."):
        global barge_in_enabled
        detector.base_threshold = round(float(hf_var.get()), 4)
        detector.barge_mult = round(float(barge_mult_var.get()), 2)
        barge_in_enabled = bool(barge_var.get())

        def _run():
            try:
                p = voice.set_params(
                    temperature=float(temp_var.get()),
                    top_p=float(top_p_var.get()),
                    top_k=int(top_k_var.get()),
                )
                status_lbl.after(0, lambda: status_lbl.config(text=f"{msg}  temp={p['temperature']} top_p={p['top_p']} top_k={p['top_k']}"))
            except Exception as e:
                status_lbl.after(0, lambda: status_lbl.config(text=f"Error: {e}"))

        threading.Thread(target=_run, daemon=True).start()

    def set_preset(name, t, p, k):
        temp_var.set(t); top_p_var.set(p); top_k_var.set(k)
        apply_params(f"Preset: {name}")

    for label, t, p, k in [
        ("Casual Buddy", 0.72, 0.88, 120),
        ("Hyped", 0.84, 0.90, 180),
        ("Dry / Steady", 0.60, 0.82, 80),
    ]:
        tk.Button(
            presets_row, text=label, bg=PANEL_ALT, fg=FG, relief="flat", padx=8, pady=3,
            font=("Segoe UI", 9), command=lambda l=label, t=t, p=p, k=k: set_preset(l, t, p, k),
        ).pack(side="left", padx=3)

    def slider(lbl, var, frm, to, res):
        tk.Label(body, text=lbl, bg=BG, fg=FG, font=("Segoe UI", 9)).pack(anchor="w", pady=(5, 0))
        tk.Scale(
            body, variable=var, from_=frm, to=to, resolution=res, orient="horizontal",
            bg=BG, fg=FG, troughcolor=PANEL, highlightthickness=0, activebackground=CYAN,
        ).pack(fill="x")

    slider("Expressiveness (temperature — higher = less narrator)", temp_var, 0.40, 1.05, 0.02)
    slider("Steadiness (top_p — lower = tighter voice lock)", top_p_var, 0.65, 1.00, 0.01)
    slider("Focus (top_k — lower = fewer off-voice jumps)", top_k_var, 30, 500, 10)
    slider("Hands-free mic threshold", hf_var, 0.008, 0.080, 0.002)
    slider("Barge-in sensitivity multiplier (higher = less false cut-off)", barge_mult_var, 1.8, 5.0, 0.2)

    tk.Checkbutton(
        body, text="Allow barge-in (talk over H.U.E. to interrupt)", variable=barge_var,
        bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG, font=("Segoe UI", 9),
    ).pack(anchor="w", pady=(4, 2))

    vrow = tk.Frame(body, bg=BG)
    vrow.pack(fill="x", pady=(8, 4))
    tk.Label(vrow, text="Reference WAV:", bg=BG, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")
    voices = voice.list_voices() or [voice.active_voice]
    v_var = tk.StringVar(value=voice.active_voice if voice.active_voice in voices else voices[0])
    ttk.Combobox(vrow, textvariable=v_var, values=voices, width=20, state="readonly").pack(side="left", padx=6)

    def load_sel_voice():
        target = v_var.get()
        status_lbl.config(text=f"Loading {target}...")

        def _run():
            try:
                active = voice.set_voice(target)
                status_lbl.after(0, lambda: status_lbl.config(text=f"Active voice: {active}"))
                root.after(0, lambda: voice_lbl.config(text=f"Voice: {active} ({voice.device_name})"))
            except Exception as e:
                status_lbl.after(0, lambda: status_lbl.config(text=f"Error: {e}"))

        threading.Thread(target=_run, daemon=True).start()

    def launch_recorder():
        py = os.path.join(voice.LAB, "venv", "Scripts", "python.exe")
        rec = os.path.join(voice.LAB, "make_ref.py")
        subprocess.Popen([py, rec, "male_casual.wav"], cwd=voice.LAB, creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
        status_lbl.config(text="Opened recorder! After saving, reopen Voice Lab and Load male_casual.wav.")

    tk.Button(vrow, text="Load", command=load_sel_voice, bg=PANEL_ALT, fg=FG, relief="flat", padx=8).pack(side="left")

    btn_row = tk.Frame(body, bg=BG)
    btn_row.pack(fill="x", pady=(10, 0))
    tk.Button(btn_row, text="Apply Sliders", command=apply_params, bg=CYAN, fg=BG, relief="flat", padx=12, pady=4, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 6))
    tk.Button(
        btn_row, text="Test Voice", bg=PANEL_ALT, fg=FG, relief="flat", padx=12, pady=4,
        command=lambda: (voice.reset(), voice.say("Yo, you're back! [chuckle] Honestly, I almost didn't recognize you without a crash log open.")),
    ).pack(side="left", padx=(0, 6))
    tk.Button(btn_row, text="Record Sample", command=launch_recorder, bg=PANEL_ALT, fg=AMBER, relief="flat", padx=10, pady=4).pack(side="left")


def close_app():
    if closing.is_set():
        return
    closing.set()
    hue_log.info("Shutting down H.U.E. — releasing GPU models & voice server...", tag="APP")
    set_status("closing")
    try:
        web_ui.stop()
        mcp_client.stop_all()
        browser_ctl.close()
        vision.stop_all_live()
        desktop.abort()
        tools.cancel_all_timers()
        watchers.stop()
        voice.stop()
        if mic is not None:
            mic.stop()
            mic.close()
    except Exception as e:
        hue_log.warn(f"Cleanup warning: {e}", tag="APP")
    try:
        root.destroy()
    except Exception:
        pass
    try:
        memory.stop_learner()
        memory.save_episode(history, MODEL)
    except Exception:
        pass
    try:
        if llm_backend.ollama_ok(0.5):
            for m in ("huihui_ai/qwen3.5-abliterated:4b", "huihui_ai/qwen3.5-abliterated:9b"):
                llm_backend.unload(m)
        llm_backend.stop_all()
    except Exception as e:
        hue_log.warn(f"Unload warning on exit: {e}", tag="LLM")
    voice.shutdown()
    hue_log.log_vram("after full shutdown")
    hue_log.ok("H.U.E. closed cleanly.", tag="APP")


def draw_meter():
    w = max(80, meter.winfo_width())
    h = 6
    meter.delete("all")
    meter.create_rectangle(0, 0, w, h, fill=PANEL_ALT, outline="")
    rms, thresh = mic_level[0], mic_level[1]
    scale = 0.14
    lvl_x = min(w, int((rms / scale) * w))
    thr_x = min(w - 1, int((thresh / scale) * w))
    color = RED if rms > ears.LOUD else (GREEN if rms > thresh else CYAN)
    if lvl_x > 0:
        meter.create_rectangle(0, 0, lvl_x, h, fill=color, outline="")
    meter.create_line(thr_x, 0, thr_x, h, fill=AMBER, width=2)


def _on_canvas_configure(event):
    chat_canvas.itemconfig(_inner_id, width=event.width)
    wrap = max(200, int(event.width * 0.72))
    chip_wrap = max(220, int(event.width * 0.85))
    alive = []
    for lbl, kind in _bubble_labels:
        if lbl.winfo_exists():
            lbl.config(wraplength=chip_wrap if kind == "chip" else wrap)
            alive.append((lbl, kind))
    _bubble_labels[:] = alive


def _on_inner_configure(_event):
    chat_canvas.configure(scrollregion=chat_canvas.bbox("all"))


def _on_mousewheel(event):
    if event.widget.winfo_toplevel() is not root:
        return
    if event.widget is entry:
        return
    chat_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")


def _poll_live_bridge():
    """Local file-drop bridge (logs/inbox.jsonl + logs/live_status.json) for interactive testing.

    SAFETY: Never enables desktop Control remotely — the user stays 100% in charge of Control: OFF/ON.
    """
    try:
        os.makedirs(agent.LOGS_DIR, exist_ok=True)
        # Process queued prompts/stop from ctl.py
        if os.path.isfile(_INBOX_PATH):
            with open(_INBOX_PATH, "r", encoding="utf-8") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            if lines:
                open(_INBOX_PATH, "w", encoding="utf-8").close()
                for ln in lines:
                    try:
                        cmd = json.loads(ln)
                    except Exception:
                        continue
                    ctype = str(cmd.get("cmd") or "send").lower()
                    if ctype == "stop":
                        stop_action()
                        emit_ui("chip", "Bridge: stopped active task.")
                    elif ctype == "send":
                        msg = str(cmd.get("text") or "").strip()
                        if msg:
                            stop_action()
                            emit_ui("chip", f"Bridge prompt: {msg[:80]}")
                            jobs.put(msg)
        # Write live status snapshot atomically
        tmp = _STATUS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as sf:
            json.dump({
                "pid": os.getpid(),
                "updated_at": time.time(),
                "updated_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "control_on": bool(desktop.enabled),
                "web_on": bool(web.enabled),
                "model": MODEL,
                "mic_mode": mic_mode,
                "busy": bool(busy.is_set()),
                "agent_running": bool(_agent_running.is_set()),
                "last_agent_goal": _last_agent_goal,
                "last_agent_status": _last_agent_status,
                "last_reply": _last_reply_text[:600],
                "recent_chips": _recent_chips[-16:],
            }, sf, indent=2, ensure_ascii=False)
        os.replace(tmp, _STATUS_PATH)
    except Exception:
        pass


def toggle_mini_mode(_=None):
    """Toggle sleek floating topmost Mini HUD pill (440x112) so H.U.E. never blocks the screen!"""
    global _mini_win, _mini_refs
    if _mini_win is not None and _mini_win.winfo_exists():
        _mini_win.destroy()
        _mini_win = None
        _mini_refs = {}
        root.deiconify()
        root.lift()
        entry.focus_set()
        return

    root.withdraw()
    mw = tk.Toplevel(root)
    mw.title("H.U.E. Mini")
    sw = mw.winfo_screenwidth()
    mw.geometry(f"440x122+{max(20, sw - 468)}+26")
    mw.attributes("-topmost", True)
    mw.overrideredirect(True)
    mw.configure(bg=BORDER)
    _mini_win = mw

    frame = tk.Frame(mw, bg=PANEL, padx=10, pady=8)
    frame.pack(fill="both", expand=True, padx=1, pady=1)

    drag_state = [0, 0]
    def _drag_start(e):
        drag_state[0], drag_state[1] = e.x_root - mw.winfo_x(), e.y_root - mw.winfo_y()
    def _drag_move(e):
        mw.geometry(f"+{e.x_root - drag_state[0]}+{e.y_root - drag_state[1]}")

    top = tk.Frame(frame, bg=PANEL)
    top.pack(fill="x")
    top.bind("<Button-1>", _drag_start)
    top.bind("<B1-Motion>", _drag_move)

    dot = tk.Label(top, text="● H.U.E.", bg=PANEL, fg=GREEN, font=("Consolas", 9, "bold"))
    dot.pack(side="left")
    dot.bind("<Button-1>", _drag_start)
    dot.bind("<B1-Motion>", _drag_move)

    tk.Button(top, text="Full", command=toggle_mini_mode, bg=PANEL_ALT, fg=CYAN, relief="flat", padx=7, pady=1, font=("Segoe UI", 8, "bold")).pack(side="right", padx=(3, 0))
    ctrl_mini = tk.Button(
        top,
        text="Ctrl ON" if desktop.enabled else "Ctrl OFF",
        bg=AMBER if desktop.enabled else PANEL_ALT,
        fg="#0d1117" if desktop.enabled else MUTED,
        relief="flat", padx=6, pady=1, font=("Segoe UI", 8, "bold"),
        command=lambda: (toggle_control(), ctrl_mini.config(
            text="Ctrl ON" if desktop.enabled else "Ctrl OFF",
            bg=AMBER if desktop.enabled else PANEL_ALT,
            fg="#0d1117" if desktop.enabled else MUTED,
        )),
    )
    ctrl_mini.pack(side="right", padx=2)
    tk.Button(top, text="Stop", command=stop_action, bg=PANEL_ALT, fg=RED, relief="flat", padx=6, pady=1, font=("Segoe UI", 8)).pack(side="right", padx=2)

    reply_lbl = tk.Label(
        frame, text=(_last_reply_text or "Ready — drag bar to move.").replace("\n", " ")[:68],
        bg=PANEL, fg=MUTED, font=("Segoe UI", 8), anchor="w",
    )
    reply_lbl.pack(fill="x", pady=(4, 4))

    row = tk.Frame(frame, bg=PANEL)
    row.pack(fill="x")
    m_entry = tk.Entry(row, bg=BG, fg=FG, insertbackground=CYAN, relief="flat", font=("Segoe UI", 9),
                       highlightthickness=1, highlightbackground=BORDER, highlightcolor=CYAN)
    m_entry.pack(side="left", fill="x", expand=True, padx=(0, 5), ipady=3)

    def _m_send(_=None):
        txt = m_entry.get().strip()
        if txt:
            m_entry.delete(0, "end")
            stop_action()
            jobs.put(txt)
        return "break"

    m_entry.bind("<Return>", _m_send)
    tk.Button(row, text="Send", command=_m_send, bg=CYAN, fg=BG, relief="flat", padx=9, pady=2, font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 3))
    talk_mini = tk.Button(
        row,
        text="Done" if mic is not None else "Talk",
        command=talk_action,
        bg=RED if mic is not None else PANEL_ALT,
        fg="#fff" if mic is not None else FG,
        relief="flat", padx=7, pady=2, font=("Segoe UI", 8, "bold"),
    )
    talk_mini.pack(side="left")

    mini_prog_lbl = tk.Label(frame, text=_prog_state.get("stage", ""), bg=PANEL, fg=AMBER, font=("Consolas", 7), anchor="w")
    mini_prog = ttk.Progressbar(frame, mode="determinate", maximum=100, style="Hue.Horizontal.TProgressbar")
    _mini_refs = {"dot": dot, "reply": reply_lbl, "ctrl": ctrl_mini, "talk": talk_mini, "prog": mini_prog, "prog_lbl": mini_prog_lbl}
    if _prog_state.get("active"):
        mini_prog_lbl.pack(fill="x", pady=(2, 1), before=row)
        mini_prog.pack(fill="x", pady=(0, 4), before=row)
        if _prog_state.get("indeterminate") or _prog_state.get("pct") is None:
            mini_prog.config(mode="indeterminate")
            mini_prog.start(14)
        else:
            mini_prog.config(mode="determinate", value=int(_prog_state["pct"]))
    m_entry.focus_set()


def _get_web_state() -> dict:
    try:
        og_vis = bool(root.winfo_viewable())
    except Exception:
        og_vis = True
    return {
        "status": status_pill.cget("text").replace("●", "").strip().lower(),
        "voice_label": voice_lbl.cget("text"),
        "control_on": bool(desktop.enabled),
        "web_on": bool(web.enabled),
        "pinned": bool(pinned),
        "og_visible": og_vis,
        "mic_mode": mic_mode,
        "talking": mic is not None,
        "memories_label": _mem_btn_text(),
        "brain_short": llm_backend.short_name(MODEL),
        "vram": hue_log.gpu_vram(max_age=2.0),
        "meter": {"rms": round(float(mic_level[0]), 4), "thresh": round(float(mic_level[1]), 4)},
    }


def _push_web_state():
    try:
        web_ui.publish("state", _get_web_state())
    except Exception:
        pass


_voice_ready_logged = False


def poll():
    global _dot_tick, _bridge_tick, _last_reply_text, _voice_ready_logged
    if closing.is_set():
        return
    token_buf = []
    while not ui.empty():
        kind, data = ui.get()
        if kind == "close":
            return close_app()
        if kind == "status":
            # Never show READY while the active LLM backend is still loading into GPU/RAM!
            effective = data
            if data == "ready" and not _llm_ready.is_set():
                effective = "loading"
            col = STATUS_COLORS.get(effective, MUTED)
            status_pill.config(text=f"● {effective.upper()}", fg=col)
            if _mini_refs.get("dot") and _mini_refs["dot"].winfo_exists():
                _mini_refs["dot"].config(text=f"● H.U.E. · {effective.upper()}", fg=col)
            if data == "ready" and voice.ready_event.is_set():
                voice_lbl.config(text=f"Voice: {voice.active_voice} ({voice.device_name})")
                if not _voice_ready_logged:
                    _voice_ready_logged = True
                    hue_log.ok(f"Voice ready: {voice.active_voice} ({voice.device_name})", tag="VOICE")
                    hue_log.log_vram("after voice load")
                if _prog_state.get("active") and "voice" in _prog_state.get("stage", "").lower():
                    set_progress(False)
            _push_web_state()
        elif kind == "progress":
            if data and data.get("active"):
                if not prog_frame.winfo_ismapped():
                    prog_frame.pack(side="top", fill="x", after=header)
                stage = str(data.get("stage") or "Loading...")
                elapsed = data.get("elapsed", 0.0)
                prog_stage_lbl.config(text=stage)
                if data.get("indeterminate") or data.get("pct") is None:
                    prog_pct_lbl.config(text=f"{elapsed:.1f}s" if elapsed else "...")
                    if str(prog_bar.cget("mode")) != "indeterminate":
                        prog_bar.stop()
                        prog_bar.config(mode="indeterminate")
                    prog_bar.start(12)
                else:
                    pct = max(0, min(100, int(data["pct"])))
                    prog_bar.stop()
                    prog_bar.config(mode="determinate", value=pct)
                    prog_pct_lbl.config(text=f"{pct}% · {elapsed:.1f}s" if elapsed else f"{pct}%")
                mp = _mini_refs.get("prog")
                mpl = _mini_refs.get("prog_lbl")
                if mpl and mpl.winfo_exists():
                    mpl.config(text=stage[:54])
                    if not mpl.winfo_ismapped():
                        mpl.pack(fill="x", pady=(2, 1))
                if mp and mp.winfo_exists():
                    if not mp.winfo_ismapped():
                        mp.pack(fill="x", pady=(0, 3))
                    if data.get("indeterminate") or data.get("pct") is None:
                        mp.config(mode="indeterminate")
                        mp.start(14)
                    else:
                        mp.stop()
                        mp.config(mode="determinate", value=max(0, min(100, int(data["pct"]))))
            else:
                prog_bar.stop()
                if prog_frame.winfo_ismapped():
                    prog_frame.pack_forget()
                mp = _mini_refs.get("prog")
                mpl = _mini_refs.get("prog_lbl")
                if mpl and mpl.winfo_exists() and mpl.winfo_ismapped():
                    mpl.pack_forget()
                if mp and mp.winfo_exists() and mp.winfo_ismapped():
                    mp.stop()
                    mp.pack_forget()
        elif kind == "user_msg":
            _add_user_bubble(data)
        elif kind == "hue_start":
            if token_buf:
                _append_hue_text("".join(token_buf))
                token_buf.clear()
            _start_hue_bubble()
        elif kind == "hue_token":
            token_buf.append(data)
        elif kind == "hue_done":
            if token_buf:
                _append_hue_text("".join(token_buf))
                token_buf.clear()
            if isinstance(data, dict) and data.get("text"):
                _last_reply_text = str(data.get("text"))
                if _mini_refs.get("reply") and _mini_refs["reply"].winfo_exists():
                    _mini_refs["reply"].config(text=_last_reply_text.replace("\n", " ")[:68], fg=FG)
            _finish_hue_bubble(data)
        elif kind == "chip":
            _recent_chips.append(f"[{time.strftime('%H:%M:%S')}] {data}")
            if len(_recent_chips) > 40:
                del _recent_chips[:-40]
            col = AMBER if data.startswith(("Learned:", "Timer done:", "Barge-in")) else (
                RED if data.startswith("Error:") else (
                    CYAN if data.startswith(("Tool:", "Captured")) else MUTED
                )
            )
            _add_chip(data, color=col)
            mem_btn.config(text=_mem_btn_text())
        elif kind == "mem_count":
            mem_btn.config(text=_mem_btn_text())
        elif kind == "preview_refresh":
            if preview_win is not None and preview_win.winfo_exists():
                _refresh_preview_window()
            else:
                open_vision_preview(auto=True)
        elif kind == "ring":
            px, py, lbl = data
            try:
                overlay.show_ring(root, px, py, lbl)
            except Exception:
                pass

    if token_buf:
        _append_hue_text("".join(token_buf))

    if _active_hue is not None and _active_hue["thinking"]:
        _dot_tick = (_dot_tick + 1) % 36
        dots = "." * ((_dot_tick // 9) % 4)
        _active_hue["label"].config(text=f"Thinking{dots}")

    # Show countdown while wake conversation window is open
    if mic_mode == "wake" and time.time() < awake_until and not busy.is_set() and not voice.is_busy():
        left = int(awake_until - time.time()) + 1
        status_pill.config(text=f"● AWAKE {left}s", fg=GREEN)

    _bridge_tick = (_bridge_tick + 1) % 10
    if _bridge_tick == 0:
        _poll_live_bridge()
        _push_web_state()
    elif _bridge_tick % 3 == 0:
        try:
            web_ui.publish("meter", {"rms": round(float(mic_level[0]), 4), "thresh": round(float(mic_level[1]), 4)})
        except Exception:
            pass
    if _prog_state.get("active") and _prog_state.get("started_at"):
        # Keep elapsed timer ticking smoothly while loading
        el = time.time() - _prog_state["started_at"]
        if _prog_state.get("indeterminate"):
            prog_pct_lbl.config(text=f"{el:.1f}s")
        elif _prog_state.get("pct") is not None:
            prog_pct_lbl.config(text=f"{_prog_state['pct']}% · {el:.1f}s")

    draw_meter()
    root.after(33, poll)


# --- Build HUD chat window ---
root = tk.Tk()
root.title("H.U.E. Assistant")
root.geometry("880x700")
root.minsize(460, 480)
root.configure(bg=BG)

# Header bar
header = tk.Frame(root, bg=PANEL, padx=12, pady=8, highlightbackground=BORDER, highlightthickness=1)
header.pack(side="top", fill="x")

tk.Label(header, text="H.U.E.", bg=PANEL, fg=CYAN, font=("Segoe UI", 13, "bold")).pack(side="left")
status_pill = tk.Label(header, text="● LOADING", bg=PANEL, fg=AMBER, font=("Consolas", 8, "bold"), padx=10)
status_pill.pack(side="left")
voice_lbl = tk.Label(header, text="Voice: warming up GPU...", bg=PANEL, fg=MUTED, font=("Segoe UI", 8))
voice_lbl.pack(side="left", padx=4)

pin_btn = tk.Button(header, text="Pin", command=toggle_pin, bg=PANEL_ALT, fg=MUTED, relief="flat", padx=8, pady=2, font=("Segoe UI", 8))
pin_btn.pack(side="right", padx=(3, 0))
tk.Button(header, text="HUD", command=web_ui.open_app_window, bg=PANEL_ALT, fg=PURPLE, relief="flat", padx=7, pady=2, font=("Segoe UI", 8, "bold")).pack(side="right", padx=2)
tk.Button(header, text="Mini", command=toggle_mini_mode, bg=PANEL_ALT, fg=CYAN, relief="flat", padx=7, pady=2, font=("Segoe UI", 8, "bold")).pack(side="right", padx=2)
tk.Button(header, text="Clear", command=clear_chat, bg=PANEL_ALT, fg=MUTED, relief="flat", padx=8, pady=2, font=("Segoe UI", 8)).pack(side="right", padx=2)
model_btn = tk.Button(header, text="Brain: 4b", command=toggle_model, bg=PANEL_ALT, fg=MUTED, relief="flat", padx=8, pady=2, font=("Segoe UI", 8, "bold"))
model_btn.pack(side="right", padx=2)
web_btn = tk.Button(header, text="Web: OFF", command=toggle_web, bg=PANEL_ALT, fg=MUTED, relief="flat", padx=7, pady=2, font=("Segoe UI", 8, "bold"))
web_btn.pack(side="right", padx=2)
ctrl_btn = tk.Button(header, text="Control: OFF", command=toggle_control, bg=PANEL_ALT, fg=MUTED, relief="flat", padx=7, pady=2, font=("Segoe UI", 8, "bold"))
ctrl_btn.pack(side="right", padx=2)
tk.Button(header, text="Voice", command=open_voice, bg=PANEL_ALT, fg=FG, relief="flat", padx=8, pady=2, font=("Segoe UI", 8)).pack(side="right", padx=2)
tk.Button(header, text="View", command=open_vision_preview, bg=PANEL_ALT, fg=GREEN, relief="flat", padx=8, pady=2, font=("Segoe UI", 8)).pack(side="right", padx=2)
tk.Button(header, text="Docs", command=open_docs, bg=PANEL_ALT, fg=CYAN, relief="flat", padx=8, pady=2, font=("Segoe UI", 8)).pack(side="right", padx=2)
mem_btn = tk.Button(header, text=_mem_btn_text(), command=open_memories, bg=PANEL_ALT, fg="#c4b5fd", relief="flat", padx=8, pady=2, font=("Segoe UI", 9, "bold"))
mem_btn.pack(side="right", padx=2)

# Sleek dark loading progress bar (hidden when idle)
_ttk_style = ttk.Style()
try:
    _ttk_style.theme_use("clam")
except Exception:
    pass
_ttk_style.configure(
    "Hue.Horizontal.TProgressbar",
    troughcolor="#1b2330",
    background=CYAN,
    bordercolor="#1b2330",
    lightcolor=CYAN,
    darkcolor=PURPLE,
    thickness=7,
)
prog_frame = tk.Frame(root, bg="#101722", padx=12, pady=5, highlightbackground=BORDER, highlightthickness=1)
prog_top = tk.Frame(prog_frame, bg="#101722")
prog_top.pack(fill="x", pady=(0, 3))
prog_stage_lbl = tk.Label(prog_top, text="Loading...", bg="#101722", fg=AMBER, font=("Consolas", 8, "bold"))
prog_stage_lbl.pack(side="left")
prog_pct_lbl = tk.Label(prog_top, text="", bg="#101722", fg=CYAN, font=("Consolas", 8))
prog_pct_lbl.pack(side="right")
prog_bar = ttk.Progressbar(prog_frame, mode="determinate", maximum=100, style="Hue.Horizontal.TProgressbar")
prog_bar.pack(fill="x")

# Scrollable chat canvas
chat_wrap = tk.Frame(root, bg=BG)
chat_wrap.pack(fill="both", expand=True)

chat_canvas = tk.Canvas(chat_wrap, bg=BG, bd=0, highlightthickness=0)
scrollbar = ttk.Scrollbar(chat_wrap, orient="vertical", command=chat_canvas.yview)
chat_canvas.configure(yscrollcommand=scrollbar.set)
scrollbar.pack(side="right", fill="y")
chat_canvas.pack(side="left", fill="both", expand=True)

chat_inner = tk.Frame(chat_canvas, bg=BG)
_inner_id = chat_canvas.create_window((0, 0), window=chat_inner, anchor="nw")
chat_canvas.bind("<Configure>", _on_canvas_configure)
chat_inner.bind("<Configure>", _on_inner_configure)
root.bind_all("<MouseWheel>", _on_mousewheel)

# Bottom dock
dock = tk.Frame(root, bg=PANEL, padx=10, pady=8, highlightbackground=BORDER, highlightthickness=1)
dock.pack(side="bottom", fill="x")

meter = tk.Canvas(dock, height=6, bg=PANEL_ALT, highlightthickness=0)
meter.pack(side="top", fill="x", pady=(0, 7))

input_row = tk.Frame(dock, bg=PANEL)
input_row.pack(fill="x")

entry = tk.Text(
    input_row, height=2, bg=BG, fg=FG, insertbackground=CYAN, relief="flat",
    font=("Segoe UI", 10), wrap="word", padx=8, pady=6,
    highlightthickness=1, highlightbackground=BORDER, highlightcolor=CYAN,
)
entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
entry.bind("<Return>", _on_entry_key)

btn_col = tk.Frame(input_row, bg=PANEL)
btn_col.pack(side="right", fill="y")

top_btns = tk.Frame(btn_col, bg=PANEL)
top_btns.pack(fill="x", pady=(0, 3))
tk.Button(top_btns, text="Send", command=send_action, bg=CYAN, fg=BG, relief="flat", padx=11, pady=3, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 3))
talk_btn = tk.Button(top_btns, text="Talk", width=5, command=talk_action, bg=PANEL_ALT, fg=FG, relief="flat", pady=3, font=("Segoe UI", 9))
talk_btn.pack(side="left", padx=(0, 3))
tk.Button(top_btns, text="Screen", command=screen_action, bg=PANEL_ALT, fg=PURPLE, relief="flat", padx=7, pady=3, font=("Segoe UI", 8)).pack(side="left", padx=(0, 3))
tk.Button(top_btns, text="Cam", command=cam_action, bg=PANEL_ALT, fg=GREEN, relief="flat", padx=7, pady=3, font=("Segoe UI", 8)).pack(side="left")

bot_btns = tk.Frame(btn_col, bg=PANEL)
bot_btns.pack(fill="x")
tk.Button(bot_btns, text="Stop", command=stop_action, bg=PANEL_ALT, fg=RED, relief="flat", padx=8, pady=2, font=("Segoe UI", 8)).pack(side="left", padx=(0, 3))
tk.Button(bot_btns, text="Research", command=research_action, bg=PANEL_ALT, fg=AMBER, relief="flat", padx=8, pady=2, font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 3))
hf_btn = tk.Button(bot_btns, text="Mic: OFF", command=cycle_mic_mode, bg=PANEL_ALT, fg=MUTED, relief="flat", padx=8, pady=2, font=("Segoe UI", 8))
hf_btn.pack(side="left")

# Hotkeys
root.bind("<Escape>", lambda _: stop_action())
root.bind("<Control-m>", talk_action)
root.bind("<Control-h>", cycle_mic_mode)
root.bind("<Control-l>", clear_chat)
root.bind("<Control-p>", toggle_pin)
root.bind("<Control-Shift-M>", toggle_mini_mode)
root.bind("<Control-Shift-m>", toggle_mini_mode)
root.bind("<Control-s>", screen_action)
root.bind("<Control-w>", cam_action)
root.bind("<Control-r>", research_action)
root.protocol("WM_DELETE_WINDOW", close_app)

# Auto-index local notes folder and connect any local stdio MCP servers quietly on launch
threading.Thread(target=rag.index_all, daemon=True).start()
threading.Thread(target=lambda: mcp_client.start_all(allow_http=False), daemon=True).start()

# Welcome chips + restore recent chat bubbles so H.U.E. picks up right where you left off
_add_chip(f"H.U.E. online  ·  {memory.count()} memories  ·  Tools + RAG + Screen + Cam + Research + Quiz")
prev_msgs = chatlog.recent(18)
if prev_msgs:
    _add_chip(f"Restored {len(prev_msgs)} messages from your last session", color=CYAN)
    for pm in prev_msgs:
        if pm["role"] == "user":
            _add_user_bubble(pm["text"], ts=pm["ts"], persist=False)
            history.append({"role": "user", "content": pm["text"]})
        elif pm["role"] == "assistant":
            _add_saved_hue_bubble(pm["text"], pm["ts"])
            history.append({"role": "assistant", "content": pm["text"]})
    _trim_history()
else:
    last_eps = memory.recent_episodes(1)
    if last_eps:
        _add_chip(f"Last session: {last_eps[0]}", color=CYAN)

if voice.ready_event.is_set():
    set_status("ready")
    voice_lbl.config(text=f"Voice: {voice.active_voice} ({voice.device_name})")

# Bind Jinja2 Web UI (http://127.0.0.1:11436) to H.U.E. live state & actions
def _toggle_og_window():
    if root.winfo_viewable():
        root.withdraw()
    else:
        root.deiconify()
        root.lift()
    _push_web_state()


def _web_toggle(target: str):
    if target == "control":
        root.after(0, lambda: (toggle_control(), _push_web_state()))
    elif target == "web":
        root.after(0, lambda: (toggle_web(), _push_web_state()))
    elif target == "brain":
        root.after(0, lambda: (toggle_model(), _push_web_state()))
    elif target == "talk":
        root.after(0, lambda: (talk_action(), _push_web_state()))
    elif target == "mic":
        root.after(0, lambda: (cycle_mic_mode(), _push_web_state()))
    elif target == "mini":
        root.after(0, lambda: (toggle_mini_mode(), _push_web_state()))
    elif target == "pin":
        root.after(0, lambda: (toggle_pin(), _push_web_state()))
    elif target == "og":
        root.after(0, _toggle_og_window)


def _web_open(panel: str):
    if panel == "memories":
        root.after(0, lambda: (open_memories(), mem_win.lift() if mem_win else None, mem_win.attributes("-topmost", True) if mem_win else None, mem_win.after(120, lambda: mem_win.attributes("-topmost", False)) if mem_win else None))
    elif panel == "docs":
        root.after(0, lambda: (open_docs(), docs_win.lift() if docs_win else None, docs_win.attributes("-topmost", True) if docs_win else None, docs_win.after(120, lambda: docs_win.attributes("-topmost", False)) if docs_win else None))
    elif panel == "view":
        root.after(0, lambda: (open_vision_preview(), preview_win.lift() if preview_win else None, preview_win.attributes("-topmost", True) if preview_win else None, preview_win.after(120, lambda: preview_win.attributes("-topmost", False)) if preview_win else None))
    elif panel == "voice":
        root.after(0, lambda: (open_voice(), voice_win.lift() if voice_win else None, voice_win.attributes("-topmost", True) if voice_win else None, voice_win.after(120, lambda: voice_win.attributes("-topmost", False)) if voice_win else None))


web_ui.bind_hooks(
    get_state=_get_web_state,
    get_messages=lambda: chatlog.recent(40),
    get_memories_count=memory.count,
    on_send=lambda txt: (jobs.put(txt) if _agent_running.is_set() else (stop_action(), jobs.put(txt))),
    on_stop=stop_action,
    on_clear=lambda: root.after(0, clear_chat),
    on_toggle=_web_toggle,
    on_open=_web_open,
    on_screen=lambda txt: (
        stop_action(),
        threading.Thread(
            target=lambda: jobs.put((
                "vision",
                txt.strip() or "Look at my screen and briefly tell me what you see or help with whatever stands out.",
                [vision.capture_screen_b64()],
            )),
            daemon=True,
        ).start(),
    ),
    on_cam=lambda txt: (
        stop_action(),
        threading.Thread(
            target=lambda: jobs.put((
                "vision",
                txt.strip() or "Look through my webcam and tell me what you actually see in my room or what I'm holding.",
                [vision.capture_webcam_b64()[0]],
            )),
            daemon=True,
        ).start(),
    ),
    on_replay=_replay_text,
    on_read=lambda txt: _speak_long(txt),
)
web_ui.start()
if "--web-ui" in os.sys.argv[1:]:
    root.withdraw()  # Single clean window: show only the Jinja2 HUD (click OG inside HUD to bring Tkinter back)
    root.after(350, web_ui.open_app_window)

threading.Thread(target=_auto_select_backend, daemon=True).start()
watchers.start(_on_watcher_fire)
threading.Thread(target=brain, daemon=True).start()
threading.Thread(target=hear_loop, daemon=True).start()
if "--control-on" in os.sys.argv[1:]:
    root.after(200, lambda: (not desktop.enabled) and toggle_control())
poll()
entry.focus_set()
root.mainloop()