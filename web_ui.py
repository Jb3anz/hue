"""Local offline Jinja2 + FastAPI chat UI server for H.U.E. (127.0.0.1:11436).

Serves templates/chat.html + static/app.{css,js} with live SSE streaming of
chat tokens, tool chips, loading progress bar, GPU VRAM stats, and live logs.
Uses already-installed FastAPI + Jinja2 + Uvicorn — zero extra installs.
"""
import asyncio
import json
import os
import queue
import shutil
import subprocess
import threading
import webbrowser

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import uvicorn

import hue_log
import hue_paths

_BASE_DIR = hue_paths.bundle_dir()
_PORT = int(os.environ.get("HUE_WEBUI_PORT", "11436"))
_HOST = "127.0.0.1"
URL = f"http://{_HOST}:{_PORT}"

_templates = Jinja2Templates(directory=os.path.join(_BASE_DIR, "templates"))
_app = FastAPI(title="H.U.E. Web UI", docs_url=None, redoc_url=None)
_app.mount("/static", StaticFiles(directory=os.path.join(_BASE_DIR, "static")), name="static")

_hooks: dict = {}
_subs_lock = threading.Lock()
_subs: list[queue.Queue] = []
_server_started = False
_uvicorn_server = None


def bind_hooks(
    *,
    get_state,
    get_messages,
    get_memories_count,
    on_send,
    on_stop,
    on_clear,
    on_toggle,
    on_open,
    on_screen,
    on_cam,
    on_replay,
    on_read=None,
):
    _hooks.update(
        get_state=get_state,
        get_messages=get_messages,
        get_memories_count=get_memories_count,
        on_send=on_send,
        on_stop=on_stop,
        on_clear=on_clear,
        on_toggle=on_toggle,
        on_open=on_open,
        on_screen=on_screen,
        on_cam=on_cam,
        on_replay=on_replay,
        on_read=on_read,
    )


def publish(event_type: str, data=None):
    """Push a live event to all connected Jinja2 Web UI browser tabs."""
    payload = json.dumps({"type": event_type, "data": data}, ensure_ascii=False)
    with _subs_lock:
        dead = []
        for q in _subs:
            try:
                q.put_nowait(payload)
            except queue.Full:
                dead.append(q)
        for q in dead:
            if q in _subs:
                _subs.remove(q)


def _on_log(entry: dict):
    publish("log", entry)


@_app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    st = _hooks["get_state"]() if "get_state" in _hooks else {}
    msgs = _hooks["get_messages"]() if "get_messages" in _hooks else []
    mem_cnt = _hooks["get_memories_count"]() if "get_memories_count" in _hooks else 0
    return _templates.TemplateResponse(
        request=request,
        name="chat.html",
        context={
            "title": "H.U.E. — Local HUD",
            "port": _PORT,
            "initial_status": st.get("status", "loading"),
            "voice_label": st.get("voice_label", "Voice: loading..."),
            "control_on": bool(st.get("control_on", False)),
            "web_on": bool(st.get("web_on", False)),
            "pinned": bool(st.get("pinned", False)),
            "mic_mode": st.get("mic_mode", "off"),
            "talking": bool(st.get("talking", False)),
            "brain_short": st.get("brain_short", "4b"),
            "vram": st.get("vram"),
            "memories_count": mem_cnt,
            "memories_label": st.get("memories_label", f"Memories ({mem_cnt})"),
            "messages": msgs,
            "logs": hue_log.recent(80),
        },
    )


@_app.get("/api/status")
async def api_status():
    st = _hooks["get_state"]() if "get_state" in _hooks else {}
    return JSONResponse(st)


@_app.get("/api/events")
async def api_events():
    q: queue.Queue = queue.Queue(maxsize=300)
    with _subs_lock:
        _subs.append(q)

    async def _gen():
        try:
            # Send initial state snapshot right away
            if "get_state" in _hooks:
                init_p = json.dumps({"type": "state", "data": _hooks["get_state"]()}, ensure_ascii=False)
                yield f"data: {init_p}\n\n"
            while True:
                try:
                    item = q.get_nowait()
                    yield f"data: {item}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
                    await asyncio.sleep(0.08)
        finally:
            with _subs_lock:
                if q in _subs:
                    _subs.remove(q)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
    )


@_app.post("/api/send")
async def api_send(request: Request):
    data = await request.json()
    text = str(data.get("text") or "").strip()
    if text and "on_send" in _hooks:
        _hooks["on_send"](text)
    return {"ok": True}


@_app.post("/api/stop")
async def api_stop():
    if "on_stop" in _hooks:
        _hooks["on_stop"]()
    return {"ok": True}


@_app.post("/api/clear")
async def api_clear():
    if "on_clear" in _hooks:
        _hooks["on_clear"]()
    return {"ok": True}


@_app.post("/api/toggle")
async def api_toggle(request: Request):
    data = await request.json()
    target = str(data.get("target") or "")
    if target and "on_toggle" in _hooks:
        _hooks["on_toggle"](target)
    return {"ok": True}


@_app.post("/api/open")
async def api_open(request: Request):
    data = await request.json()
    panel = str(data.get("panel") or "")
    if panel and "on_open" in _hooks:
        _hooks["on_open"](panel)
    return {"ok": True}


@_app.post("/api/screen")
async def api_screen(request: Request):
    data = await request.json()
    text = str(data.get("text") or "")
    if "on_screen" in _hooks:
        _hooks["on_screen"](text)
    return {"ok": True}


@_app.post("/api/cam")
async def api_cam(request: Request):
    data = await request.json()
    text = str(data.get("text") or "")
    if "on_cam" in _hooks:
        _hooks["on_cam"](text)
    return {"ok": True}


@_app.post("/api/replay")
async def api_replay(request: Request):
    data = await request.json()
    text = str(data.get("text") or "")
    if text and "on_replay" in _hooks:
        _hooks["on_replay"](text)
    return {"ok": True}


@_app.post("/api/read")
async def api_read(request: Request):
    data = await request.json()
    text = str(data.get("text") or "")
    if text and "on_read" in _hooks and _hooks["on_read"]:
        _hooks["on_read"](text)
    return {"ok": True}


def start() -> str:
    """Start the local Jinja2 FastAPI server once in a daemon thread."""
    global _server_started, _uvicorn_server
    if _server_started:
        return URL
    _server_started = True
    hue_log.subscribe(_on_log)

    cfg = uvicorn.Config(_app, host=_HOST, port=_PORT, log_level="warning", access_log=False)
    _uvicorn_server = uvicorn.Server(cfg)

    def _run():
        try:
            hue_log.ok(f"Jinja2 Chat UI serving at {URL}", tag="UI")
            _uvicorn_server.run()
        except Exception as e:
            hue_log.error(f"Jinja2 Chat UI failed: {e}", tag="UI", exc=e)

    threading.Thread(target=_run, daemon=True).start()
    return URL


def stop():
    hue_log.unsubscribe(_on_log)
    if _uvicorn_server is not None:
        _uvicorn_server.should_exit = True


def open_app_window():
    """Open the Jinja2 HUD in sleek Chrome/Edge --app mode (no browser tabs/chrome)."""
    start()
    candidates = [
        shutil.which("msedge"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("chrome"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    ]
    for exe in candidates:
        if exe and os.path.isfile(exe):
            try:
                subprocess.Popen([exe, f"--app={URL}", "--window-size=980,760"])
                hue_log.info(f"Opened Jinja2 Chat UI app window ({os.path.basename(exe)})", tag="UI")
                return
            except Exception:
                pass
    webbrowser.open(URL)
    hue_log.info(f"Opened Jinja2 Chat UI in default browser: {URL}", tag="UI")
