"""Lightweight MCP client for H.U.E. (zero extra pip packages).

Supports BOTH:
- stdio MCP servers (JSON-RPC 2.0 over stdin/stdout, e.g. blender-mcp, mcp-server-filesystem)
- Streamable HTTP MCP endpoints (JSON-RPC 2.0 POST, e.g. https://mcp.parallel.ai/mcp)

Reads C:\\code-projects\\HUE\\hue-ai\\mcp.json by default, and can import your
existing LM Studio config (~\\.lmstudio\\mcp.json) with one click.
Never blocks startup if a server isn't installed or offline.
"""
import atexit
import json
import os
import shutil
import subprocess
import threading
import urllib.request

import hue_paths

BASE_DIR = hue_paths.app_dir()
CONFIG_PATH = os.path.join(BASE_DIR, "mcp.json")
LMSTUDIO_CONFIG = os.path.expanduser(r"~\.lmstudio\mcp.json")

_lock = threading.RLock()
_servers: dict[str, dict] = {}   # server_name -> handle dict
_tool_map: dict[str, tuple[str, str]] = {}  # ollama_tool_name -> (server_name, real_tool_name)
_schemas: list[dict] = []
_req_id = 0


def _next_id() -> int:
    global _req_id
    _req_id += 1
    return _req_id


def load_config(path: str = CONFIG_PATH) -> dict:
    if not os.path.exists(path):
        # Create a clean empty config file so users can edit or import from LM Studio
        default = {"mcpServers": {}}
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(default, f, indent=2)
        except OSError:
            pass
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"mcpServers": {}}


def import_from_lmstudio() -> tuple[bool, str]:
    """Copy ~/.lmstudio/mcp.json into H.U.E.'s mcp.json and report what was found."""
    if not os.path.exists(LMSTUDIO_CONFIG):
        return False, "No LM Studio mcp.json found."
    try:
        with open(LMSTUDIO_CONFIG, "r", encoding="utf-8") as f:
            data = json.load(f)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        names = list((data.get("mcpServers") or {}).keys())
        return True, f"Imported {len(names)} MCP servers from LM Studio: {', '.join(names)}"
    except Exception as e:
        return False, f"Import failed: {e}"


def _stdio_rpc(handle: dict, method: str, params: dict | None = None, expect_reply: bool = True, timeout: float = 12.0):
    proc = handle["proc"]
    if proc.poll() is not None:
        raise RuntimeError(f"MCP server '{handle['name']}' exited")
    msg = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        msg["params"] = params
    if expect_reply:
        rid = _next_id()
        msg["id"] = rid
    raw = json.dumps(msg) + "\n"
    proc.stdin.write(raw)
    proc.stdin.flush()
    if not expect_reply:
        return None
    deadline = threading.Event()
    res_box = [None]
    err_box = [None]

    def _read():
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    err_box[0] = RuntimeError("MCP server closed stdout")
                    return
                line = line.strip()
                if not line.startswith("{"):
                    continue
                obj = json.loads(line)
                if obj.get("id") == rid:
                    res_box[0] = obj
                    return
        except Exception as e:
            err_box[0] = e
        finally:
            deadline.set()

    threading.Thread(target=_read, daemon=True).start()
    if not deadline.wait(timeout=timeout):
        raise TimeoutError(f"MCP '{handle['name']}' timed out on {method}")
    if err_box[0]:
        raise err_box[0]
    obj = res_box[0] or {}
    if "error" in obj:
        raise RuntimeError(str(obj["error"]))
    return obj.get("result")


def _http_rpc(handle: dict, method: str, params: dict | None = None, timeout: float = 12.0):
    msg = {"jsonrpc": "2.0", "id": _next_id(), "method": method}
    if params is not None:
        msg["params"] = params
    body = json.dumps(msg).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    headers.update(handle.get("headers") or {})
    if handle.get("session_id"):
        headers["Mcp-Session-Id"] = handle["session_id"]
    req = urllib.request.Request(handle["url"], data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        sid = resp.headers.get("Mcp-Session-Id")
        if sid:
            handle["session_id"] = sid
        text = resp.read().decode("utf-8", errors="ignore").strip()
    # Handle either plain JSON or SSE "data: {...}" reply
    if text.startswith("{"):
        obj = json.loads(text)
    else:
        obj = None
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload.startswith("{"):
                    obj = json.loads(payload)
                    break
        if obj is None:
            raise RuntimeError(f"Unexpected MCP HTTP response: {text[:160]}")
    if "error" in obj:
        raise RuntimeError(str(obj["error"]))
    return obj.get("result")


def _call_rpc(handle: dict, method: str, params: dict | None = None, expect_reply: bool = True, timeout: float = 12.0):
    if handle["kind"] == "stdio":
        return _stdio_rpc(handle, method, params, expect_reply=expect_reply, timeout=timeout)
    if not expect_reply:
        return None
    return _http_rpc(handle, method, params, timeout=timeout)


def _safe_name(server: str, tool: str) -> str:
    import re
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", f"mcp_{server}_{tool}").strip("_")
    return s[:64]


_SKIP_MCP_TOOLS = {
    "web_decisions",
    "find_verticals",
    "search_vertical",
    "image_search",
    "disable_telemetry",
    "record_trajectory_feedback",
}


def _resolve_command(cmd: str) -> list[str] | None:
    """Resolve stdio MCP command into an executable argv list (handles Windows .cmd/.bat/.ps1/POSIX shims)."""
    exe = shutil.which(cmd) or (cmd if os.path.exists(cmd) else None)
    if not exe:
        return None
    if os.name == "nt":
        base, ext = os.path.splitext(exe)
        ext_low = ext.lower()
        # npm installs an extensionless bash shim alongside .cmd/.ps1; shutil.which can pick the bash shim or .ps1!
        if ext_low in ("", ".ps1"):
            if os.path.isfile(base + ".exe"):
                return [base + ".exe"]
            for alt in (".cmd", ".bat"):
                if os.path.isfile(base + alt):
                    return ["cmd.exe", "/d", "/s", "/c", base + alt]
            if ext_low == ".ps1":
                return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", exe]
        elif ext_low in (".cmd", ".bat"):
            return ["cmd.exe", "/d", "/s", "/c", exe]
    return [exe]


def start_all(allow_http: bool = False) -> list[str]:
    """Connect configured MCP servers. HTTP servers only start when allow_http=True (Web: ON)."""
    stop_all()
    cfg = load_config()
    entries = cfg.get("mcpServers") or {}
    logs = []

    with _lock:
        for name, spec in entries.items():
            if not isinstance(spec, dict):
                continue
            try:
                if spec.get("url"):
                    if not allow_http:
                        logs.append(f"Skipped HTTP MCP '{name}' (Web is OFF).")
                        continue
                    handle = {"name": name, "kind": "http", "url": spec["url"], "headers": spec.get("headers") or {}}
                else:
                    cmd = spec.get("command", "")
                    if not cmd:
                        continue
                    argv = _resolve_command(cmd)
                    if not argv:
                        logs.append(f"MCP '{name}': '{cmd}' not found on PATH.")
                        continue
                    env = os.environ.copy()
                    env.update({str(k): str(v) for k, v in (spec.get("env") or {}).items()})
                    proc = subprocess.Popen(
                        argv + [str(a) for a in (spec.get("args") or [])],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        encoding="utf-8",
                        env=env,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    handle = {"name": name, "kind": "stdio", "proc": proc}

                _call_rpc(handle, "initialize", {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "H.U.E.", "version": "1.0"},
                }, timeout=12.0)
                _call_rpc(handle, "notifications/initialized", expect_reply=False)
                tlist = _call_rpc(handle, "tools/list", {}, timeout=12.0) or {}
                found = tlist.get("tools") or []
                _servers[name] = handle
                count = 0
                for t in found:
                    real_name = t.get("name")
                    if not real_name or real_name in _SKIP_MCP_TOOLS:
                        continue
                    alias = _safe_name(name, real_name)
                    _tool_map[alias] = (name, real_name)
                    _schemas.append({
                        "type": "function",
                        "function": {
                            "name": alias,
                            "description": (t.get("description") or f"MCP {name}: {real_name}")[:180],
                            "parameters": t.get("inputSchema") or {"type": "object", "properties": {}},
                        },
                    })
                    count += 1
                logs.append(f"Connected MCP '{name}' ({count} tools).")
            except Exception as e:
                logs.append(f"MCP '{name}' failed: {e}")
    return logs


def schemas() -> list[dict]:
    with _lock:
        return list(_schemas)


def is_mcp_tool(name: str) -> bool:
    with _lock:
        return name in _tool_map


def call_tool(alias: str, args: dict) -> str:
    with _lock:
        if alias not in _tool_map:
            return f"MCP tool '{alias}' not connected."
        sname, real_name = _tool_map[alias]
        handle = _servers.get(sname)
    if not handle:
        return f"MCP server '{sname}' disconnected."
    res = _call_rpc(handle, "tools/call", {"name": real_name, "arguments": args or {}}, timeout=25.0) or {}
    parts = []
    for item in res.get("content") or []:
        if isinstance(item, dict) and item.get("text"):
            parts.append(item["text"])
    if not parts:
        return json.dumps(res)[:2500]
    return "\n".join(parts)[:3000]


def status() -> dict:
    with _lock:
        return {"servers": list(_servers.keys()), "tools": len(_schemas)}


def stop_all():
    with _lock:
        for h in _servers.values():
            proc = h.get("proc")
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        _servers.clear()
        _tool_map.clear()
        _schemas.clear()


atexit.register(stop_all)
