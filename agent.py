"""Autonomous Set-of-Mark ReAct Desktop Agent for H.U.E. (UFO2 / SoM / VLAA-GUI style).

Why this replaces fixed-step tool calling for Control mode:
- Forces a structured JSON decision EVERY step (`thought`, `action`, `args`, `speak`, `done`)
  so small local models (4b/9b) CANNOT stall by saying "I'll click..." without acting.
- Grounds every click in live numbered Windows UI Automation elements (`[1]..[N]`) stamped
  directly onto the screenshot (Set-of-Mark) instead of fragile pixel guessing.
- Automatically surfaces unexpected popups/modals (e.g. Edge "Set as default browser",
  cookie consents, profile pickers) so the agent chooses to dismiss them and keep going.
- Multi-tier stuck detection (repeated action + real screenshot pixel diff) triggers
  dynamic strategy shifts instead of freezing or looping forever.
- Constant-size single-frame context so 4b/9b stay fast inside 8 GB VRAM even at step 12.
"""
import base64
import json
import os
import re
import shutil
import time

import art_gen
import browser_ctl
import desktop
import hue_paths
import tools
import uia_ground
import vision

LOGS_DIR = os.path.join(hue_paths.app_dir(), "logs")
LAST_RUN_DIR = os.path.join(LOGS_DIR, "last_run")

_NO_CHANGE_DIFF = 1.0  # matches vision.screen_diff: below ~1.0 means effectively unchanged
_GLOBAL_HOTKEYS = {
    frozenset(("alt", "tab")),
    frozenset(("alt", "esc")),
    frozenset(("win", "d")),
    frozenset(("win", "up")),
    frozenset(("win", "down")),
    frozenset(("win", "left")),
    frozenset(("win", "right")),
}

_SYSTEM_PROMPT = """You are H.U.E.'s autonomous Windows desktop agent.
Your job is to ACT dynamically until the user's goal is truly complete on screen — never follow a rigid script, and never claim something worked unless the fresh screenshot confirms it.

Respond with ONE JSON object ONLY:
{
  "screen": "honest 1-line description of what window/page/popup is ACTUALLY on screen right now",
  "goal_met": false,
  "thought": "short reasoning: is the goal already visible? any popup/focus obstacle? what is the single best next step?",
  "action": "one action name from the list below",
  "args": { ... },
  "speak": "very short natural voice update (max 10 words, or empty string)"
}

Available actions:
- "open_app": {"app_name": "chrome|edge|firefox|paint|notepad|calc|blender|explorer|discord|spotify|steam|telegram|word|excel|vscode|https://..."}
- "focus_window": {"title": "substring like Edge, Chrome, Paint, Notepad, Telegram"}
- "click_id": {"id": 1}  (BEST! Click exact numbered UI element [id] shown in the screenshot & table)
- "double_click_id": {"id": 1}
- "right_click_id": {"id": 1}
- "click_text": {"target": "button/link/chat label text", "double": false}  (clicks a real control by name via Windows UIA — exact, no coordinate guessing; falls back with a message if not found)
- "read_text": {}  (reads the visible text of the focused window via Windows UI Automation — use FIRST for any read/say/tell/check-messages goal! It returns the real text into your RECENT_STEPS. Do NOT click message text to "select" it for reading — just call read_text, then "done" with the ACTUAL content as the summary.)
- "click_point": {"x": 500, "y": 500}  (ONLY fallback for unlabeled canvas/custom UI; 0..1000 normalized)
- "type_text": {"text": "...", "press_enter": true}  (refuses when IsHUE=True or Explorer is focused — call focus_window or open_app first!)
- "press_hotkey": {"keys": "ctrl+l|enter|esc|alt+tab|ctrl+a|backspace|..."}
- "move_mouse": {"x": 500, "y": 500}
- "drag_mouse": {"x1": 300, "y1": 400, "x2": 700, "y2": 600}
- "draw_shape": {"shape": "stick_figure|robot|circle|rect|triangle|line", "x": 500, "y": 520, "size": 180}
- "make_drawing": {"prompt": "robot|synthwave sunset|castle|cat|space rocket|cool neon art"}  (BEST for art! Saves crisp 1024x768 PNG in <1s and opens in MS Paint!)
- "browser_open": {"url": "url or search words", "browser": "chrome|edge|"}  (BEST for web! Deterministic Playwright DOM refs [e1]..[e40] in ~50ms — zero pixel guessing!)
- "browser_click": {"target": "e3 or link/button text"}
- "browser_type": {"target": "e2 or placeholder", "text": "...", "press_enter": true}
- "browser_read": {}
- "browser_snapshot": {}
- "scroll": {"amount": -5}  (negative=down, positive=up)
- "wait": {"seconds": 1}
- "done": {"summary": "honest short summary of what is now visibly true on screen"}
- "ask_user": {"question": "only if truly blocked or needs user choice/login/password/captcha"}

Decision rules (think and recover like a real user):
1. First decide "goal_met": if your "screen" observation and ACTIVE_WINDOW ALREADY satisfy the user's goal right now, set "goal_met": true AND "action": "done" immediately! Do NOT search again, do NOT click the address bar again, and do NOT click random bookmarks.
2. Otherwise check ACTIVE_WINDOW, FOCUS_ALERT, POPUP_CONTROLS, and the screenshot:
   - If the target window is closed or missing from OPEN_WINDOWS, call open_app.
   - If an unexpected dialog/modal/banner blocks you (e.g. "Set as default browser", profile picker, cookie banner, update prompt, sign-in nudge), dismiss it RIGHT NOW with a non-destructive button ("Not now", "No thanks", "Maybe later", "Skip", "Cancel", "Close", "Decline", "Got it", "Stay signed out") — NEVER click "Confirm", "Accept", "Allow", or change system defaults!
   - If focus drifted to the wrong window (like H.U.E., Explorer, or a background app), call focus_window on your target app before typing or clicking page controls.
3. CRITICAL for click_id: ALWAYS check that element [id]'s NAME in the ELEMENTS table actually matches what you want to click! NEVER guess click_id(1). If the webpage link, search result, or button you see in the screenshot is NOT listed by name in ELEMENTS, use click_point(x, y) (0..1000 normalized) directly on it using the edge ticks!
4. For browser searches: once Chrome/Edge is focused and unblocked, use press_hotkey("ctrl+l") to focus the address bar, then type_text("your query", press_enter=true). For web apps like ChatGPT, click the prompt box before typing!
5. If IsHUE=True, you cannot type/drag/draw yet — call focus_window, open_app, or alt+tab first. Terminals, Task Manager, code editors, and the Run box are off limits.
6. Never repeat a search query or action that already ran — if the result didn't finish the task, change strategy (dismiss popup, focus_window, click_point on the actual input/button, or ask_user).
7. Never call "done" just because an empty app opened when the user also asked you to search, click, or type inside it.
8. Reading goals ("read my messages", "read the screen", "what does it say", "tell me the last message"): call read_text FIRST. NEVER click message text to "select it for text-to-speech" — that opens/selects things by accident. If read_text returns little text (custom-drawn app like Telegram), read the message text straight from the screenshot. Then call done with the ACTUAL content you read in "summary" — never a vague "Done".
9. If the app you need is closed, open_app first. If a chat/message isn't visible, click_text the chat name, then read_text and summarize."""


_SYSTEM_PROMPT_COMPACT = """H.U.E. Windows desktop agent. Return ONE JSON object ONLY:
{"screen":"what's on screen","goal_met":false,"thought":"brief next step","action":"...","args":{},"speak":"<=8 words or empty"}
Actions: open_app{app_name}, focus_window{title}, click_id{id}, double_click_id{id}, right_click_id{id}, click_text{target,double}, read_text{}, click_point{x,y}(0..1000), type_text{text,press_enter}, press_hotkey{keys}, move_mouse{x,y}, drag_mouse{x1,y1,x2,y2}, draw_shape{shape,x,y,size}, make_drawing{prompt}, browser_open{url,browser}, browser_click{target}, browser_type{target,text,press_enter}, browser_read{}, browser_snapshot{}, scroll{amount}, wait{seconds}, done{summary}, ask_user{question}.
Rules:
1. If screen & ACTIVE_WINDOW already satisfy GOAL, set goal_met=true & action="done" immediately. Never search again.
2. Dismiss blocking popups/modals safely ("Not now","No thanks","Skip","Cancel","Close","Decline") — never click Confirm/Accept/Install/Allow.
3. Prefer click_id / click_text over click_point. If IsHUE=True, focus_window or open_app first before typing/dragging/drawing.
4. For browser search: focus browser -> ctrl+l -> type_text(query, press_enter=true). Never repeat failed/duplicate actions; adapt!
5. For reading goals (read messages/screen, "what does it say"): call read_text FIRST (never click message text to select it), then done with the ACTUAL content you read as summary."""


_SCHEMA = {
    "type": "object",
    "properties": {
        "screen": {"type": "string"},
        "goal_met": {"type": "boolean"},
        "thought": {"type": "string"},
        "action": {"type": "string", "enum": [
            "open_app", "focus_window", "click_id", "double_click_id", "right_click_id",
            "click_text", "read_text",
            "click_point", "type_text", "press_hotkey", "move_mouse", "drag_mouse",
            "draw_shape", "make_drawing", "browser_open", "browser_snapshot", "browser_click",
            "browser_type", "browser_read", "browser_press", "browser_close", "scroll", "wait", "done", "ask_user"]},
        "args": {"type": "object"},
        "speak": {"type": "string"},
    },
    "required": ["screen", "goal_met", "thought", "action", "args", "speak"],
}


def _parse_decision(raw: str) -> dict:
    """Parse JSON decision tolerating markdown fences or stray leading/trailing text."""
    txt = (raw or "").strip()
    if not txt:
        raise ValueError("Empty LLM response")
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Strip ```json ... ``` fences if present
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Last resort: extract outermost {...}
    m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if m:
        obj = json.loads(m.group(0))
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"Could not parse JSON object from: {txt[:120]!r}")


def _is_global_hotkey(keys: str) -> bool:
    parts = frozenset(p.strip().lower() for p in str(keys or "").replace(" ", "").split("+") if p.strip())
    return parts in _GLOBAL_HOTKEYS


def _infer_target_window(action: str, args: dict) -> str:
    a = (action or "").strip().lower()
    if a == "open_app":
        val = str(args.get("app_name") or "").strip()
        if not val.startswith(("http://", "https://")):
            return val
    elif a == "focus_window":
        return str(args.get("title") or "").strip()
    return ""


def _failure_tip(action: str, result_txt: str, target_window: str) -> str:
    low = result_txt.lower()
    hint_app = f"'{target_window}'" if target_window else "the target app"
    if "h.u.e.'s own window" in low or "no typing or shortcuts" in low:
        return f" (TIP: wrong window focused — call focus_window({hint_app}) or open_app first.)"
    if "not in current elements" in low:
        return " (TIP: element IDs changed — re-check the current ELEMENTS list or use click_point/esc.)"
    if "no open window" in low:
        return " (TIP: app isn't running — call open_app first.)"
    if "don't have" in low and action == "open_app":
        return " (TIP: try opening a https:// URL or ask_user.)"
    return ""


def _norm_action_sig(action: str, args: dict) -> tuple:
    a = (action or "").strip().lower()
    items = tuple(sorted((str(k), str(v).strip().lower()) for k, v in (args or {}).items()))
    return (a, items)


def _execute_action(action: str, args: dict, id_map: dict[int, dict]) -> tuple[str, bool]:
    """Execute one agent action. Returns (result_text, is_terminal)."""
    a = (action or "").strip().lower()
    args = args or {}

    if a == "done":
        return str(args.get("summary") or "Task complete."), True
    if a == "ask_user":
        return str(args.get("question") or "I need your input to continue."), True
    if a == "wait":
        secs = max(0.2, min(4.0, float(args.get("seconds", 1.0))))
        time.sleep(secs)
        return f"Waited {secs:.1f}s.", False
    if a == "open_app":
        res = tools.open_app(str(args.get("app_name") or ""))
        time.sleep(0.9)
        return res, False
    if a == "focus_window":
        title = str(args.get("title") or "")
        res = desktop.focus_window(title)
        if res.startswith("No open window"):  # not running yet, so start it
            res = tools.open_app(title)
            time.sleep(0.9)
        return res, False
    if a in ("click_id", "double_click_id", "right_click_id"):
        try:
            el_id = int(args.get("id", -1))
        except (TypeError, ValueError):
            return f"Invalid element id: {args.get('id')!r}", False
        el = id_map.get(el_id)
        if not el:
            return f"Element [{el_id}] not in current ELEMENTS list. Pick a valid id shown above.", False
        btn = "right" if a == "right_click_id" else "left"
        dbl = (a == "double_click_id")
        res = desktop.click_screen(el["x"], el["y"], button=btn, double=dbl, normalized=False)
        return f"[{el_id}] \"{el['name']}\": {res}", False
    if a == "click_text":
        tgt = str(args.get("target") or args.get("text") or "").strip()
        if not tgt:
            return "click_text needs {'target': 'button or control name'}.", False
        return uia_ground.click_text(tgt, double=bool(args.get("double", False)), button=str(args.get("button") or "left")), False
    if a == "read_text":
        try:
            max_chars = max(400, min(6000, int(args.get("max_chars", 3500))))
        except (TypeError, ValueError):
            max_chars = 3500
        fg_title = desktop.foreground_title()
        try:
            txt = uia_ground.read_foreground_text(max_chars=max_chars)
        except Exception as e:
            txt = ""
            return f"read_text failed ({e}). Read the visible text carefully from the screenshot instead.", False
        if txt and len(txt.strip()) >= 25:
            return f"SCREEN TEXT from '{fg_title}' (use this ACTUAL content in your done summary):\n{txt}", False
        return (
            f"read_text found little/no readable UIA text in '{fg_title}' (custom-drawn app or still loading). "
            f"Read the message/document text directly from the screenshot instead, or wait/click the chat and retry. "
            f"Do NOT click message text to 'select' it."
        ), False
    if a == "click_point":
        try:
            x = max(0.0, min(1000.0, float(args.get("x", 500))))
            y = max(0.0, min(1000.0, float(args.get("y", 500))))
        except (TypeError, ValueError):
            return f"Invalid coordinates: {args!r}", False
        btn = str(args.get("button") or "left")
        dbl = bool(args.get("double", False))
        return desktop.click_screen(x, y, button=btn, double=dbl, normalized=True), False
    if a == "type_text":
        return desktop.type_text(str(args.get("text") or ""), bool(args.get("press_enter", False))), False
    if a == "press_hotkey":
        return desktop.press_hotkey(str(args.get("keys") or "")), False
    if a == "move_mouse":
        return desktop.move_mouse(args.get("x", 500), args.get("y", 500), normalized=True), False
    if a == "drag_mouse":
        return desktop.drag_mouse(
            args.get("x1", 350), args.get("y1", 500),
            args.get("x2", 650), args.get("y2", 500),
            steps=int(args.get("steps", 18)), normalized=True,
        ), False
    if a == "draw_shape":
        return desktop.draw_shape(
            str(args.get("shape") or "robot"),
            float(args.get("x", 500)), float(args.get("y", 520)),
            float(args.get("size", 180)), normalized=True,
        ), False
    if a == "make_drawing":
        res = art_gen.generate(str(args.get("prompt") or "cool"), open_in_paint=True)
        return f"Generated '{res['theme']}' PNG ({res['file']}) and opened in MS Paint.", False
    if a == "browser_open":
        return browser_ctl.open_url(str(args.get("url") or ""), str(args.get("browser") or "")), False
    if a == "browser_snapshot":
        return browser_ctl.snapshot(), False
    if a == "browser_click":
        return browser_ctl.click(str(args.get("target") or "")), False
    if a == "browser_type":
        return browser_ctl.type_into(str(args.get("text") or ""), str(args.get("target") or ""), bool(args.get("press_enter", True))), False
    if a == "browser_press":
        return browser_ctl.press(str(args.get("key") or "Enter")), False
    if a == "browser_read":
        return browser_ctl.read_page(), False
    if a == "browser_close":
        return browser_ctl.close(), False
    if a in ("scroll", "scroll_screen"):
        return desktop.scroll_screen(int(args.get("amount", -4))), False
    return f"Unknown action '{action}'. Use one of the listed actions.", False


def run(
    goal: str,
    model: str,
    num_ctx: int,
    ollama_chat_fn,
    ollama_lock,
    is_stopped,
    emit_chip=None,
    say_fn=None,
    max_steps: int = 16,
    capture_fn=None,
    snapshot_fn=None,
    diff_fn=None,
    fg_info_fn=None,
    open_windows_fn=None,
    execute_fn=None,
    save_trace: bool = True,
) -> dict:
    """Run the autonomous Observe -> Think -> Guard -> Act -> Verify -> Recover loop.

    Returns {"status": "done"|"ask"|"stopped"|"stuck"|"error", "summary": str, "steps": int}.
    Optional hooks allow clean unit testing without moving the mouse or calling Windows APIs.
    """
    # Tight-context mode for 9b (num_ctx=2048 inside 8 GB VRAM next to CUDA voice):
    # smaller image + fewer elements keeps total tokens comfortably under 2048!
    compact_ctx = (num_ctx <= 2048)
    cap_width = 640 if compact_ctx else 960
    cap_els = 20 if compact_ctx else 45
    cap_recent = 4 if compact_ctx else 8

    _capture = capture_fn or (lambda els: vision.capture_screen_som_b64(els, max_width=cap_width))
    _snapshot = snapshot_fn or (lambda: uia_ground.snapshot_elements(max_elements=cap_els, max_seconds=2.5))
    _diff = diff_fn or vision.screen_diff
    _fg_info = fg_info_fn or desktop.foreground_info
    _open_wins = open_windows_fn or (lambda: desktop.list_open_windows(limit=8))
    _exec = execute_fn or _execute_action
    _chip = emit_chip or (lambda _t: None)
    _say = say_fn or (lambda _t: None)

    run_started = time.time()
    trace_path = ""
    meta_path = ""
    if save_trace:
        try:
            if os.path.isdir(LAST_RUN_DIR):
                shutil.rmtree(LAST_RUN_DIR, ignore_errors=True)
            os.makedirs(LAST_RUN_DIR, exist_ok=True)
            trace_path = os.path.join(LAST_RUN_DIR, "trace.jsonl")
            meta_path = os.path.join(LAST_RUN_DIR, "meta.json")
            with open(meta_path, "w", encoding="utf-8") as mf:
                json.dump({
                    "goal": goal,
                    "model": model,
                    "num_ctx": num_ctx,
                    "max_steps": max_steps,
                    "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "status": "running",
                    "summary": "",
                    "steps": 0,
                }, mf, indent=2)
        except Exception:
            trace_path = ""
            meta_path = ""

    def _log_step(rec: dict):
        if not trace_path:
            return
        try:
            with open(trace_path, "a", encoding="utf-8") as tf:
                tf.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _save_step_img(step_num: int, b64_img: str) -> str:
        if not trace_path or not b64_img:
            return ""
        try:
            fn = f"step_{step_num:02d}.jpg"
            full = os.path.join(LAST_RUN_DIR, fn)
            with open(full, "wb") as imgf:
                imgf.write(base64.b64decode(b64_img))
            return fn
        except Exception:
            return ""

    def _finish(result_dict: dict) -> dict:
        if meta_path:
            try:
                with open(meta_path, "w", encoding="utf-8") as mf:
                    json.dump({
                        "goal": goal,
                        "model": model,
                        "num_ctx": num_ctx,
                        "max_steps": max_steps,
                        "started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(run_started)),
                        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "elapsed_s": round(time.time() - run_started, 2),
                        "status": result_dict.get("status"),
                        "summary": result_dict.get("summary"),
                        "steps": result_dict.get("steps"),
                        "trace_dir": LAST_RUN_DIR,
                    }, mf, indent=2, ensure_ascii=False)
            except Exception:
                pass
        return result_dict

    history_log: list[str] = []
    recent_sigs: list[tuple] = []
    prev_fp = None
    no_change_streak = 0
    recovery_count = 0
    last_recovery_note = ""
    failures = 0
    llm_errors = 0
    capture_errors = 0
    spots: dict[str, int] = {}
    target_window = ""
    actions_taken = 0
    nudged_done = False
    read_done = False
    nudged_read = False
    _read_goal = bool(re.search(
        r"\b(?:read|say|tell\s+me|what\s+does|what\s+did|what(?:'s| is)\s+(?:on|in|the)|speak|announce|summari[sz]e|"
        r"check\s+(?:my\s+|the\s+)?(?:messages?|notifications?|chats?|emails?|inbox)|new\s+messages?|last\s+message|unread|"
        r"messages?\s+(?:say|says|from)|spell|quote|transcribe)\b",
        goal or "",
        re.IGNORECASE,
    ))

    for step in range(1, max_steps + 1):
        step_t0 = time.time()
        if is_stopped():
            return _finish({"status": "stopped", "summary": f"Stopped after {step - 1} steps.", "steps": step - 1})

        # 1. OBSERVE: resilient live Windows UIA elements + popup hints + Set-of-Mark screenshot
        uia_note = ""
        try:
            elements, popup_hints = _snapshot()
        except Exception as e:
            elements, popup_hints = [], []
            uia_note = f"UIA temporarily unavailable ({type(e).__name__}) — rely on screenshot, focus_window, hotkeys, or click_point."
            _chip(f"Step {step}: UIA hiccup ({type(e).__name__}), using vision fallback")

        id_map = {el["id"]: el for el in elements}
        try:
            som_b64, cur_fp = _capture(elements)
            capture_errors = 0
        except Exception as e:
            capture_errors += 1
            if capture_errors <= 2 and not is_stopped():
                _chip(f"Step {step}: capture glitch ({e}), retrying...")
                history_log.append(f"Step {step}: transient screen capture error ({e}) — retrying")
                _log_step({"step": step, "ts": time.strftime("%H:%M:%S"), "error": f"capture glitch: {e}"})
                time.sleep(0.35)
                continue
            return _finish({"status": "error", "summary": f"Screen capture failed: {e}", "steps": step - 1})

        step_img = _save_step_img(step, som_b64)

        # Real visual change check vs previous step
        diff_val = _diff(prev_fp, cur_fp) if prev_fp is not None else 999.0
        if prev_fp is not None:
            if diff_val < _NO_CHANGE_DIFF:
                no_change_streak += 1
            else:
                no_change_streak = 0
        prev_fp = cur_fp

        obs_fg = _fg_info()
        fg_title = str(obs_fg.get("title") or "(unknown)")
        fg_exe = str(obs_fg.get("exe") or "")
        is_hue = bool(obs_fg.get("is_hue", False))
        try:
            open_wins = [t[:36] for _, t in _open_wins()]
        except Exception:
            open_wins = []

        # Detect unexpected focus loss or popup window taking over
        focus_alerts = []
        if is_hue and target_window:
            focus_alerts.append(
                f"FOCUS LOST: H.U.E. is focused instead of '{target_window}'. "
                f"Call focus_window('{target_window}') or open_app('{target_window}') before typing/clicking."
            )
        elif target_window and fg_exe in desktop._NO_KEYS_APPS:
            focus_alerts.append(
                f"FOCUS BLOCKED: '{fg_title}' ({fg_exe}) stole focus while targeting '{target_window}'. "
                f"Dismiss it (esc) or call focus_window('{target_window}')."
            )
        elif target_window and fg_title and target_window.lower() not in fg_title.lower():
            # Could be a popup/dialog/permission prompt or a different app window
            focus_alerts.append(
                f"NOTE: Active window is '{fg_title}', not '{target_window}' (could be a popup/dialog or focus switch). "
                f"Inspect screenshot carefully: dismiss safely if it's a popup, or focus_window('{target_window}')."
            )

        # 2. STUCK / LOOP DETECTION
        recovery_alert = last_recovery_note
        last_recovery_note = ""
        if no_change_streak >= 2:
            recovery_count += 1
            extra = (
                f"The screen did NOT visually change for {no_change_streak} steps (diff={diff_val:.2f}). "
                f"Your last approach isn't working. Try a DIFFERENT strategy: dismiss any popup, "
                f"call focus_window, press 'esc' or 'ctrl+l', wait if loading, or click a different [id]."
            )
            recovery_alert = f"RECOVERY ALERT (#{recovery_count}): {extra}" + (f" | {recovery_alert}" if recovery_alert else "")
            no_change_streak = 0
        if recovery_count >= 4:
            msg = "I got stuck trying to adapt after several retries and stopped so I don't keep looping. What's blocking it?"
            _log_step({
                "step": step, "ts": time.strftime("%H:%M:%S"),
                "active_window": fg_title, "active_exe": fg_exe, "is_hue": is_hue,
                "open_windows": open_wins, "popup_controls": popup_hints,
                "diff_vs_prev": round(diff_val, 2), "recovery_alert": recovery_alert,
                "image_file": step_img, "skipped_reason": "recovery_limit", "result": msg,
            })
            return _finish({"status": "stuck", "summary": msg, "steps": step - 1})

        step_rec = {
            "step": step,
            "ts": time.strftime("%H:%M:%S"),
            "active_window": fg_title,
            "active_exe": fg_exe,
            "is_hue": is_hue,
            "open_windows": open_wins,
            "popup_controls": popup_hints,
            "uia_note": uia_note,
            "uia_diag": dict(getattr(uia_ground, "last_diag", {})),
            "elements_count": len(elements),
            "elements": [
                {"id": el["id"], "type": el["type"], "name": el["name"], "source": el["source"], "x": el["x"], "y": el["y"]}
                for el in elements[:45]
            ],
            "diff_vs_prev": round(diff_val, 2) if prev_fp is not None else None,
            "no_change_streak": no_change_streak,
            "recovery_alert": recovery_alert,
            "focus_alerts": focus_alerts,
            "image_file": step_img,
        }

        # Hint when a navigation/search goal term is already in the active window title
        goal_hint = ""
        if actions_taken >= 1 and not is_hue and fg_title:
            stop_words = {
                "open", "edge", "chrome", "firefox", "look", "find", "search", "browser",
                "window", "page", "please", "with", "that", "this", "from", "into", "about",
                "what", "show", "speak", "talk", "chat", "type", "click", "tabs", "site",
            }
            g_words = {w for w in re.findall(r"[a-z0-9]{4,}", goal.lower()) if w not in stop_words}
            title_low = fg_title.lower()
            matched_kw = sorted(w for w in g_words if w in title_low)
            if matched_kw:
                goal_hint = (
                    f"CHECK_DONE: ACTIVE_WINDOW already mentions {matched_kw}. "
                    f"If the screenshot shows the user's goal is already met, set goal_met=true and action='done' RIGHT NOW instead of searching again!\n"
                )

        diag_now = dict(getattr(uia_ground, "last_diag", {}))
        page_note = ""
        if diag_now.get("doc_found") and diag_now.get("raw_page", 0) == 0 and not is_hue:
            page_note = (
                "PAGE_HINT: Webpage links/buttons are NOT listed in ELEMENTS below (only browser toolbar/menus are). "
                "To click a link, search result, or input inside the webpage, use click_point(x, y) using the 0-1000 edge ticks!\n"
            )
        popup_block = (
            f"POPUP_CONTROLS (possible dialog/modal dismiss buttons!): {', '.join(popup_hints)}\n"
            if popup_hints else ""
        )
        focus_block = ("FOCUS_ALERT: " + " | ".join(focus_alerts) + "\n") if focus_alerts else ""
        uia_block = (uia_note + "\n") if uia_note else ""
        target_line = f"TARGET_WINDOW: '{target_window}'\n" if target_window else ""
        recent_txt = "\n".join(history_log[-cap_recent:]) if history_log else "(starting — no actions taken yet)"
        els_block = (
            uia_ground.format_elements_table(elements, limit=cap_els)
            if elements
            else "(NONE — do NOT call click_id! Use focus_window, open_app, esc, alt+tab, or click_point using screenshot coordinates.)"
        )
        user_obs = (
            f"GOAL: {goal}\n"
            f"STEP: {step}/{max_steps}\n"
            f"{target_line}"
            f"ACTIVE_WINDOW: '{fg_title}' (exe={fg_exe or 'unknown'}, IsHUE={is_hue})\n"
            f"OPEN_WINDOWS: {open_wins}\n"
            f"{goal_hint}"
            f"{focus_block}"
            f"{popup_block}"
            f"{page_note}"
            f"{uia_block}"
            f"{('ALERT: ' + recovery_alert + chr(10)) if recovery_alert else ''}"
            f"RECENT_STEPS:\n{recent_txt}\n\n"
            f"ELEMENTS (live numbered IDs matching badges on screenshot):\n"
            f"{els_block}\n\n"
            f"Decide the single best NEXT action JSON now."
        )

        # 3. THINK: single-frame structured JSON decision (compact prompt on 9b ctx=2048!)
        sys_prompt = _SYSTEM_PROMPT_COMPACT if compact_ctx else _SYSTEM_PROMPT
        try:
            with ollama_lock:
                res = ollama_chat_fn(
                    model=model,
                    format=_SCHEMA,
                    think=False,
                    keep_alive="30m",
                    options={
                        "num_ctx": num_ctx,
                        "temperature": 0.15,
                        "top_p": 0.9,
                        "repeat_penalty": 1.0,
                        "num_predict": 300 if compact_ctx else 450,
                    },
                    messages=[
                        {"role": "system", "content": sys_prompt},
                        {"role": "user", "content": user_obs, "images": [som_b64]},
                    ],
                )
            raw = (res.get("message") or {}).get("content") or "{}"
            decision = _parse_decision(raw)
            llm_errors = 0
        except Exception as e:
            llm_errors += 1
            history_log.append(f"Step {step}: JSON/LLM error ({e})")
            _chip(f"Agent step {step} parse error ({llm_errors}/3): {e}")
            step_rec.update({"error": f"LLM/JSON error: {e}", "elapsed_s": round(time.time() - step_t0, 2)})
            _log_step(step_rec)
            if llm_errors >= 3:
                return _finish({"status": "error", "summary": f"Model error repeated 3 times: {e}", "steps": step})
            continue

        if is_stopped():
            step_rec.update({"raw_model_output": raw[:800], "skipped_reason": "stopped_by_user", "elapsed_s": round(time.time() - step_t0, 2)})
            _log_step(step_rec)
            return _finish({"status": "stopped", "summary": f"Stopped after {step - 1} steps.", "steps": step - 1})

        screen_obs = str(decision.get("screen") or "").strip()
        goal_met = bool(decision.get("goal_met", False))
        thought = str(decision.get("thought") or "").strip()
        action = str(decision.get("action") or "").strip()
        args = decision.get("args") if isinstance(decision.get("args"), dict) else {}
        speak = str(decision.get("speak") or "").strip()
        act_low = action.lower()
        # Honor goal_met=True after at least one action when the model forgot to set action="done"
        if goal_met and actions_taken >= 1 and act_low not in ("done", "ask_user") and not (is_hue and bool(target_window)):
            action = "done"
            act_low = "done"
            args = {"summary": speak or screen_obs or thought or "Done — it's open on screen now."}
        step_rec.update({
            "raw_model_output": raw[:800],
            "screen": screen_obs,
            "goal_met": goal_met,
            "thought": thought,
            "action": action,
            "args": args,
            "speak": speak,
        })

        # Anti-premature-done guard: don't let the model claim completion on step 1 before acting
        # or while H.U.E. itself is still focused on a task targeting another app.
        if act_low == "done" and not nudged_done and (actions_taken == 0 or (is_hue and bool(target_window))):
            nudged_done = True
            why = (
                "you haven't taken ANY action yet"
                if actions_taken == 0
                else f"H.U.E. is still focused instead of '{target_window}'"
            )
            last_recovery_note = (
                f"WAIT — you tried to return 'done' even though {why}. "
                f"Do NOT claim it worked unless the screenshot truly proves the entire goal is complete right now."
            )
            history_log.append(f"Step {step}: held back premature done ({why})")
            _chip(f"Step {step}: verifying before finishing ({why})")
            step_rec.update({"skipped_reason": f"premature_done: {why}", "elapsed_s": round(time.time() - step_t0, 2)})
            _log_step(step_rec)
            continue

        # Anti-premature-done for reading goals: make sure read_text actually ran (or a prior read attempt)
        if act_low == "done" and _read_goal and not read_done and not nudged_read and actions_taken >= 1:
            nudged_read = True
            last_recovery_note = (
                "WAIT — this is a reading goal, but you haven't called read_text yet. "
                "Call read_text FIRST (do NOT click message text to 'select' it for speech). "
                "If the chat/message isn't visible, click_text the chat name first, then read_text. "
                "Then call done with the ACTUAL content you read in summary."
            )
            history_log.append(f"Step {step}: held back done (reading goal, read_text not run yet)")
            _chip(f"Step {step}: reading the screen text first...")
            step_rec.update({"skipped_reason": "premature_done: read_text not run", "elapsed_s": round(time.time() - step_t0, 2)})
            _log_step(step_rec)
            continue

        # Reset duplicate-action history after a big window switch (e.g. reopened Edge)
        if prev_fp is not None and diff_val > 15.0 and recent_sigs and recent_sigs[-1][0] in ("open_app", "focus_window"):
            recent_sigs.clear()

        # Repeated-action & 2-step cycle loop breaker (defeats ctrl+l <-> type_text loops & MSN animations!)
        sig = _norm_action_sig(action, args)
        same_last = bool(recent_sigs and recent_sigs[-1] == sig)
        same_streak = 0
        for s_prev in reversed(recent_sigs):
            if s_prev == sig:
                same_streak += 1
            else:
                break
        # Count how many times this exact (action, args) already ran in the last 6 steps
        recent_hits = recent_sigs[-6:].count(sig)
        is_cycle = (
            act_low == "type_text" and recent_hits >= 1
        ) or (
            act_low not in ("done", "ask_user", "wait") and recent_hits >= 2
        )
        is_stuck_repeat = (
            act_low not in ("done", "ask_user", "wait")
            and (
                (same_last and diff_val < _NO_CHANGE_DIFF)
                or (same_streak >= 2)
                or is_cycle
            )
        )
        if is_stuck_repeat:
            recovery_count += 1
            hint_extra = (
                " You ALREADY typed that text! If the page you wanted is already on screen, set goal_met=true and action='done'. Otherwise click a different element or use click_point."
                if act_low == "type_text" else ""
            )
            last_recovery_note = (
                f"You just tried {action}({args}) and repeating it won't help.{hint_extra} "
                f"Pick a COMPLETELY DIFFERENT action (e.g. dismiss popup [id], focus_window, ctrl+l, esc, wait)."
            )
            history_log.append(f"Step {step}: skipped duplicate {action}({args})")
            _chip(f"Step {step}: adapting (avoiding duplicate {action})")
            step_rec.update({"skipped_reason": "duplicate_repeat", "elapsed_s": round(time.time() - step_t0, 2)})
            _log_step(step_rec)
            if recovery_count >= 4:
                return _finish({"status": "stuck", "summary": "I kept hitting the same block and stopped so I don't loop. Give me a nudge on what's blocking it.", "steps": step})
            continue
        recent_sigs.append(sig)

        # 4. FOCUS-DRIFT / POPUP-HIJACK GUARD before clicking/typing on potentially stale UI!
        needs_stable_focus = act_low in (
            "click_id", "double_click_id", "right_click_id", "click_point", "type_text", "drag_mouse", "draw_shape",
        ) or (act_low == "press_hotkey" and not _is_global_hotkey(str(args.get("keys") or "")))
        if needs_stable_focus:
            now_fg = _fg_info()
            obs_hwnd = int(obs_fg.get("hwnd") or 0)
            now_hwnd = int(now_fg.get("hwnd") or 0)
            if obs_hwnd and now_hwnd and obs_hwnd != now_hwnd:
                now_title = str(now_fg.get("title") or "(unknown)")
                last_recovery_note = (
                    f"FOCUS CHANGED while thinking! Screen switched from '{fg_title}' to '{now_title}' "
                    f"(possible random popup or background app). Stale {action} was CANCELLED safely — "
                    f"inspect the fresh screenshot, dismiss any popup, or call focus_window."
                )
                history_log.append(f"Step {step}: cancelled {action} due to focus drift ('{fg_title}' -> '{now_title}')")
                _chip(f"Step {step}: focus changed to '{now_title[:28]}' — re-checking screen!")
                step_rec.update({"skipped_reason": f"focus_drift: {fg_title} -> {now_title}", "elapsed_s": round(time.time() - step_t0, 2)})
                _log_step(step_rec)
                continue

        if screen_obs:
            _chip(f"Step {step} sees: {screen_obs[:120]}")
        if thought:
            _chip(f"Step {step} thought: {thought[:130]}")
        if speak and act_low not in ("done", "ask_user"):
            _say(speak)

        # 5. ACT
        _chip(f"Step {step}: {action}({', '.join(f'{k}={v}' for k, v in args.items())})"[:140])
        try:
            result_txt, is_terminal = _exec(action, args, id_map)
        except Exception as e:
            result_txt, is_terminal = f"Action error ({type(e).__name__}): {e}", False
        _chip(f"Result: {result_txt[:125]}")

        inferred = _infer_target_window(action, args)
        if inferred and not result_txt.startswith(("Blocked", "I don't have", "Failed", "Couldn't")):
            target_window = inferred

        tip = _failure_tip(act_low, result_txt, target_window)
        history_log.append(f"Step {step}: {action}({args}) -> {result_txt}{tip}")

        failed = result_txt.startswith((
            "Blocked", "I don't have", "No open window", "Unknown",
            "Couldn't", "Invalid", "Element [", "Action error", "Failed",
        ))
        if act_low == "read_text" and not failed and result_txt.startswith("SCREEN TEXT"):
            read_done = True
        elif act_low == "read_text" and result_txt.startswith("read_text found little"):
            # UIA had nothing (Telegram/custom-drawn) — the model must read the screenshot; allow done next step.
            read_done = True
        step_rec.update({"result": result_txt, "failed": failed, "elapsed_s": round(time.time() - step_t0, 2)})
        _log_step(step_rec)

        if is_terminal:
            status = "ask" if act_low == "ask_user" else "done"
            summary = result_txt
            return _finish({"status": status, "summary": summary, "steps": step})

        if act_low != "wait":
            actions_taken += 1

        # Stop early ONLY after repeated consecutive failures or unmoving clicks at the exact same spot
        failures = failures + 1 if failed else 0
        if "Clicked" in result_txt and diff_val < _NO_CHANGE_DIFF:
            spot = result_txt[result_txt.index("Clicked"):]
            spots[spot] = spots.get(spot, 0) + 1
        elif diff_val >= _NO_CHANGE_DIFF:
            spots.clear()

        if failures >= 5 or any(n >= 3 for n in spots.values()):
            return _finish({"status": "stuck", "summary": f"That wasn't working, so I stopped. Last result: {result_txt[:120]}", "steps": step})

        # Give UI a moment to respond (modals closing, pages loading, focus switching)
        time.sleep(0.45)

    return _finish({
        "status": "stuck",
        "summary": f"Reached {max_steps} steps without finishing. Last state: {history_log[-1] if history_log else 'none'}",
        "steps": max_steps,
    })