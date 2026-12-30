"""Interactive CLI & Flight-Recorder inspector for a running H.U.E. gui.py.

Examples (run from C:\\code-projects\\HUE\\hue-ai):
    .\\venv\\Scripts\\python.exe ctl.py status
    .\\venv\\Scripts\\python.exe ctl.py send "open edge and search for chatgpt"
    .\\venv\\Scripts\\python.exe ctl.py wait 90
    .\\venv\\Scripts\\python.exe ctl.py stop
    .\\venv\\Scripts\\python.exe ctl.py trace
    .\\venv\\Scripts\\python.exe ctl.py trace --full

Safety: ctl.py can ONLY send prompts or stop — it can never flip Control: ON remotely.
"""
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
LOGS_DIR = os.path.join(BASE, "logs")
LAST_RUN_DIR = os.path.join(LOGS_DIR, "last_run")
INBOX = os.path.join(LOGS_DIR, "inbox.jsonl")
STATUS = os.path.join(LOGS_DIR, "live_status.json")


def _read_status() -> dict | None:
    if not os.path.isfile(STATUS):
        return None
    try:
        with open(STATUS, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _cmd_status():
    st = _read_status()
    if not st:
        print("No live_status.json yet — is gui.py running (relaunched with bridge)?")
        return
    age = time.time() - float(st.get("updated_at") or 0)
    alive = age < 3.0
    print(f"ALIVE={alive} (age {age:.1f}s) PID={st.get('pid')} MODEL={st.get('model')}")
    print(f"CONTROL_ON={st.get('control_on')} WEB_ON={st.get('web_on')} MIC={st.get('mic_mode')}")
    print(f"BUSY={st.get('busy')} AGENT_RUNNING={st.get('agent_running')} LAST_STATUS={st.get('last_agent_status')}")
    print(f"LAST_GOAL={st.get('last_agent_goal')!r}")
    print(f"LAST_REPLY={st.get('last_reply')!r}")
    chips = st.get("recent_chips") or []
    if chips:
        print("RECENT_CHIPS:")
        for c in chips[-10:]:
            print("  " + c)


def _cmd_send(text: str):
    os.makedirs(LOGS_DIR, exist_ok=True)
    with open(INBOX, "a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": "send", "text": text, "ts": time.time()}, ensure_ascii=False) + "\n")
    print(f"QUEUED: {text!r}")


def _cmd_stop():
    os.makedirs(LOGS_DIR, exist_ok=True)
    with open(INBOX, "a", encoding="utf-8") as f:
        f.write(json.dumps({"cmd": "stop", "ts": time.time()}) + "\n")
    print("QUEUED: stop")


def _cmd_wait(timeout_s: float = 90.0):
    t0 = time.time()
    saw_busy = False
    while time.time() - t0 < timeout_s:
        st = _read_status()
        if st:
            if st.get("busy") or st.get("agent_running"):
                saw_busy = True
            elif saw_busy or (time.time() - t0 > 3.0 and not st.get("busy")):
                _cmd_status()
                return
        time.sleep(0.5)
    print(f"WAIT_TIMEOUT ({timeout_s:.0f}s)")
    _cmd_status()


def _cmd_trace(full: bool = False):
    meta_path = os.path.join(LAST_RUN_DIR, "meta.json")
    trace_path = os.path.join(LAST_RUN_DIR, "trace.jsonl")
    if not os.path.isfile(meta_path) and not os.path.isfile(trace_path):
        print(f"No trace found in {LAST_RUN_DIR} yet. Run an agent task first!")
        return
    if os.path.isfile(meta_path):
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        print("=== LAST AGENT RUN ===")
        print(f"Goal:    {meta.get('goal')}")
        print(f"Model:   {meta.get('model')} (ctx={meta.get('num_ctx')})")
        print(f"Status:  {meta.get('status')} in {meta.get('steps')}/{meta.get('max_steps')} steps ({meta.get('elapsed_s', '?')}s)")
        print(f"Summary: {meta.get('summary')}")
        print(f"Dir:     {LAST_RUN_DIR}")
    if not os.path.isfile(trace_path):
        return
    print("\n=== STEPS ===")
    with open(trace_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            s = rec.get("step")
            img = rec.get("image_file", "")
            act = rec.get("action") or "-"
            args = rec.get("args") or {}
            diff = rec.get("diff_vs_prev")
            skip = rec.get("skipped_reason")
            res = rec.get("result") or rec.get("error") or ""
            print(f"[Step {s:02d} {rec.get('ts', '')}] {rec.get('elapsed_s', '?')}s | win={rec.get('active_window', '')!r} (hue={rec.get('is_hue')}) | diff={diff} | els={rec.get('elements_count', 0)} | img={img}")
            if rec.get("uia_diag"):
                print(f"   UIA:     {rec['uia_diag']}")
            if rec.get("popup_controls"):
                print(f"   POPUPS:  {rec['popup_controls']}")
            if rec.get("focus_alerts"):
                print(f"   FOCUS:   {rec['focus_alerts']}")
            if rec.get("recovery_alert"):
                print(f"   ALERT:   {rec['recovery_alert']}")
            if rec.get("screen"):
                print(f"   SCREEN:  {rec['screen']}")
            if rec.get("thought"):
                print(f"   THOUGHT: {rec['thought']}")
            print(f"   ACTION:  {act}({json.dumps(args, ensure_ascii=False)})" + (f" [SKIPPED: {skip}]" if skip else ""))
            if res:
                print(f"   RESULT:  {res}")
            if full and rec.get("elements"):
                print(f"   ELS:     {[(e['id'], e['type'], e['name']) for e in rec['elements'][:25]]}")


def main():
    args = sys.argv[1:]
    if not args or args[0] == "status":
        _cmd_status()
    elif args[0] == "send" and len(args) >= 2:
        _cmd_send(" ".join(args[1:]))
    elif args[0] == "stop":
        _cmd_stop()
    elif args[0] == "wait":
        secs = float(args[1]) if len(args) >= 2 else 90.0
        _cmd_wait(secs)
    elif args[0] == "trace":
        _cmd_trace(full=("--full" in args[1:]))
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
