"""Unified local offline LLM backend for H.U.E. (Ollama + CUDA 12 llama-server MoE).

Drop-in replacement for `ollama.chat(...)`:
- Models without the `"llamacpp:"` prefix route directly to `ollama.chat(...)` untouched.
- `"llamacpp:qwen35-35b-a3b"` auto-launches LM Studio's local CUDA 12 `llama-server.exe`
  on 127.0.0.1:11435 with MoE expert offload (`--cpu-moe -np 1 --image-min-tokens 768` +
  GPU `mmproj`, ~2.8 GB VRAM, ~2.8 GB RAM, ~4s boot, ~5-8s vision turns on RTX 5060 8 GB)
  leaving ~5 GB VRAM free for Chatterbox Nano CUDA voice (~2.2 GB).
- Strictly 100% offline localhost; cleanly stops the server on model switch or exit so
  Blender gets the full RTX 5060 8 GB back.
"""
import atexit
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

import ollama

import hue_log
import hue_paths

MODEL_35B = "llamacpp:qwen35-35b-a3b"
_DEFAULT_GGUF_DIR = hue_paths.find_dir(os.path.join("models", "qwen35-35b-a3b"), "HUE_GGUF_DIR")
_HOST = "127.0.0.1"
_PORT = int(os.environ.get("HUE_LLAMA_PORT", "11435"))
_BASE_URL = f"http://{_HOST}:{_PORT}"
_OLLAMA_URL = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
if not _OLLAMA_URL.startswith(("http://", "https://")):
    _OLLAMA_URL = "http://" + _OLLAMA_URL

_srv_lock = threading.Lock()
_proc: subprocess.Popen | None = None
_log_handle = None
_ready = False
_last_err = ""
_LOG_DIR = os.path.join(hue_paths.app_dir(), "logs")
_LOG_PATH = os.path.join(_LOG_DIR, "llama_server.log")
_LLAMA_PID_PATH = os.path.join(_LOG_DIR, "llama_server.pid")

_ollama_lock = threading.Lock()
_ollama_proc: subprocess.Popen | None = None
_ollama_log_handle = None
_OLLAMA_LOG_PATH = os.path.join(_LOG_DIR, "ollama_server.log")
_OLLAMA_PID_PATH = os.path.join(_LOG_DIR, "ollama_server.pid")


def _write_pid(path: str, pid: int):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(int(pid)))
    except Exception:
        pass


def _clear_pid(path: str):
    try:
        if os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass


def _kill_pid_if_matches(pid: int, expected_exe: str, required_arg: str = "") -> bool:
    """Safely terminate an orphaned H.U.E.-launched process only if name/cmdline match."""
    try:
        import psutil
        proc = psutil.Process(int(pid))
        name = (proc.name() or "").lower()
        if expected_exe.lower() not in name:
            return False
        if required_arg:
            cmd = " ".join(proc.cmdline() or []).lower()
            if required_arg.lower() not in cmd:
                return False
        hue_log.info(f"Cleaning up orphaned {name} (PID {pid})...", tag="LLM")
        proc.terminate()
        try:
            proc.wait(timeout=3.5)
        except psutil.TimeoutExpired:
            hue_log.warn(f"Orphaned {name} (PID {pid}) did not exit — force killing.", tag="LLM")
            proc.kill()
            proc.wait(timeout=2.0)
        return True
    except Exception:
        return False


def _cleanup_orphan_llama() -> bool:
    """Kill any leftover H.U.E. llama-server (from PID file or listening on _PORT)."""
    killed = False
    if os.path.isfile(_LLAMA_PID_PATH):
        try:
            pid = int(open(_LLAMA_PID_PATH, encoding="utf-8").read().strip())
            if _kill_pid_if_matches(pid, "llama-server", f"--port {_PORT}"):
                killed = True
        except Exception:
            pass
        _clear_pid(_LLAMA_PID_PATH)
    # Fallback: if a previous run died before saving PID, catch H.U.E.'s llama-server on _PORT
    try:
        import psutil
        for conn in psutil.net_connections(kind="tcp"):
            if conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == _PORT and conn.pid:
                if _kill_pid_if_matches(conn.pid, "llama-server", f"--port {_PORT}"):
                    killed = True
    except Exception:
        pass
    return killed


def _cleanup_orphan_ollama() -> bool:
    """Kill an orphaned H.U.E.-started ollama.exe serve tracked via PID file (never user's tray app)."""
    killed = False
    if os.path.isfile(_OLLAMA_PID_PATH):
        try:
            pid = int(open(_OLLAMA_PID_PATH, encoding="utf-8").read().strip())
            if _kill_pid_if_matches(pid, "ollama.exe", "serve"):
                killed = True
        except Exception:
            pass
        _clear_pid(_OLLAMA_PID_PATH)
    return killed


def _find_ollama_exe() -> str | None:
    """Locate ollama.exe even when its install folder isn't on PATH."""
    override = os.environ.get("HUE_OLLAMA_EXE", "").strip()
    if override and os.path.isfile(override):
        return override
    found = shutil.which("ollama")
    if found:
        return found
    for cand in (
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Ollama", "ollama.exe"),
        os.path.join(os.environ.get("ProgramFiles", ""), "Ollama", "ollama.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", ""), "Ollama", "ollama.exe"),
    ):
        if cand and os.path.isfile(cand):
            return cand
    return None


def available_ollama() -> bool:
    return bool(_find_ollama_exe() or ollama_ok(0.3))


def ensure_ollama(timeout_s: float = 30.0, on_progress=None) -> None:
    """Auto-start local `ollama.exe serve` if 127.0.0.1:11434 isn't listening yet."""
    global _ollama_proc, _ollama_log_handle

    def _prog(pct: int, msg: str):
        if on_progress:
            try:
                on_progress(int(pct), msg)
            except Exception:
                pass

    with _ollama_lock:
        if ollama_ok(0.6):
            _prog(100, "Ollama ready")
            return
        exe = _find_ollama_exe()
        if not exe:
            raise RuntimeError("Couldn't find ollama.exe (install Ollama or set HUE_OLLAMA_EXE).")
        _stop_ollama_unlocked()

        env = os.environ.copy()
        env.setdefault("OLLAMA_HOST", _OLLAMA_URL)
        # Skip Intel iGPU Vulkan probe on laptops so RTX CUDA comes up faster & avoids tray-app timeouts
        env.setdefault("OLLAMA_VULKAN", "0")
        env.setdefault("OLLAMA_NO_CLOUD", "1")

        os.makedirs(os.path.dirname(_OLLAMA_LOG_PATH), exist_ok=True)
        _ollama_log_handle = open(_OLLAMA_LOG_PATH, "w", encoding="utf-8", errors="ignore")
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        hue_log.info(f"Auto-starting Ollama server ({exe}) on {_OLLAMA_URL}...", tag="LLM")
        _prog(15, "Starting local Ollama server...")
        t0 = time.time()
        _ollama_proc = subprocess.Popen(
            [exe, "serve"],
            env=env,
            stdout=_ollama_log_handle,
            stderr=subprocess.STDOUT,
            creationflags=cflags,
        )
        _write_pid(_OLLAMA_PID_PATH, _ollama_proc.pid)

        deadline = t0 + max(8.0, float(timeout_s))
        last_stage = ""
        while time.time() < deadline:
            if _ollama_proc.poll() is not None:
                tail = ""
                try:
                    _ollama_log_handle.flush()
                    with open(_OLLAMA_LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
                        tail = " | ".join(ln.strip() for ln in f.readlines()[-5:] if ln.strip())
                except Exception:
                    pass
                rc = _ollama_proc.returncode
                _stop_ollama_unlocked()
                msg = f"ollama serve exited ({rc}): {tail[:240]}"
                hue_log.error(msg, tag="LLM")
                raise RuntimeError(msg)
            stage, pct = "Starting Ollama server...", 25
            try:
                with open(_OLLAMA_LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
                    txt = f.read()
                if "inference compute" in txt or "vram-based default context" in txt:
                    stage, pct = "CUDA GPU ready, checking API...", 85
                elif "discovering available GPUs" in txt:
                    stage, pct = "Discovering RTX GPU (Ollama)...", 55
                elif "Listening on" in txt:
                    stage, pct = "Ollama listening on :11434...", 40
            except Exception:
                pass
            if stage != last_stage:
                last_stage = stage
                hue_log.info(f"[{pct}%] {stage}", tag="LLM")
                _prog(pct, stage)
            if ollama_ok(0.8):
                elapsed = time.time() - t0
                _prog(100, f"Ollama ready ({elapsed:.1f}s)")
                hue_log.ok(f"Ollama server ready in {elapsed:.1f}s ({_OLLAMA_URL})", tag="LLM")
                return
            time.sleep(0.35)

        _stop_ollama_unlocked()
        msg = f"Ollama server timed out after {timeout_s:.0f}s (check {_OLLAMA_LOG_PATH})."
        hue_log.error(msg, tag="LLM")
        raise RuntimeError(msg)


def _stop_ollama_unlocked():
    global _ollama_proc, _ollama_log_handle
    p = _ollama_proc
    _ollama_proc = None
    had = False
    if p is not None:
        had = True
        try:
            if p.poll() is None:
                hue_log.info(f"Stopping H.U.E.-managed Ollama server (PID {p.pid})...", tag="LLM")
                p.terminate()
                try:
                    p.wait(timeout=3.5)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=2.0)
        except Exception as e:
            hue_log.warn(f"Error stopping Ollama server: {e}", tag="LLM")
    if _ollama_log_handle is not None:
        try:
            _ollama_log_handle.close()
        except Exception:
            pass
        _ollama_log_handle = None
    if not had:
        had = _cleanup_orphan_ollama()
    else:
        _clear_pid(_OLLAMA_PID_PATH)
    if had:
        hue_log.ok("Ollama server stopped.", tag="LLM")


def stop_ollama():
    with _ollama_lock:
        _stop_ollama_unlocked()


def is_llamacpp(model: str) -> bool:
    return str(model or "").startswith("llamacpp:")


def short_name(model: str) -> str:
    m = str(model or "")
    if m == MODEL_35B:
        return "35b"
    if m.startswith("llamacpp:"):
        return m.split(":", 1)[1][:12]
    return m.split(":")[-1]


def ollama_ok(timeout: float = 0.6) -> bool:
    """Fast localhost check to see if the Ollama service is listening."""
    try:
        with urllib.request.urlopen(f"{_OLLAMA_URL}/api/tags", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def llamacpp_ok(timeout: float = 0.6) -> bool:
    return _health_ok(timeout=timeout)


def _friendly_ollama_error(model: str, exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "10061" in low or "connection refused" in low or "actively refused" in low or "failed to connect" in low:
        hint = " Switch Brain to 35b (local CUDA MoE) or start Ollama first." if available_35b() else " Start Ollama first."
        return f"Ollama isn't running on {_OLLAMA_URL} (connection refused for '{short_name(model)}').{hint}"
    return msg


def backend_status(active_model: str = "") -> dict:
    return {
        "active_model": active_model,
        "active_short": short_name(active_model) if active_model else "",
        "ollama_up": ollama_ok(0.5),
        "ollama_available": available_ollama(),
        "ollama_url": _OLLAMA_URL,
        "llamacpp_up": llamacpp_ok(0.5),
        "llamacpp_available": available_35b(),
        "llamacpp_url": _BASE_URL,
        "vram": hue_log.gpu_vram(max_age=1.0),
    }


def _find_llama_server() -> tuple[str | None, str | None]:
    """Return (llama-server.exe path, cuda vendor dll dir or None)."""
    override = os.environ.get("HUE_LLAMA_SERVER", "").strip()
    if override and os.path.isfile(override):
        return override, os.environ.get("HUE_LLAMA_VENDOR") or None

    # Check bundled / sibling llama-server.exe and PATH before LM Studio
    for cand in (
        os.path.join(hue_paths.app_dir(), "llama-server.exe"),
        os.path.join(hue_paths.app_dir(), "llama-server", "llama-server.exe"),
        shutil.which("llama-server.exe") or shutil.which("llama-server") or "",
    ):
        if cand and os.path.isfile(cand):
            return os.path.abspath(cand), None

    lm_root = os.path.join(os.path.expanduser("~"), ".lmstudio", "extensions", "backends")
    if os.path.isdir(lm_root):
        def _ver_key(p: str):
            nums = [int(x) for x in re.findall(r"\d+", os.path.basename(p))]
            return tuple(nums)

        cands = sorted(
            glob.glob(os.path.join(lm_root, "llama.cpp-win-x86_64-nvidia-cuda12-*", "llama-server.exe")),
            key=lambda p: _ver_key(os.path.dirname(p)),
            reverse=True,
        )
        if not cands:
            cands = sorted(
                glob.glob(os.path.join(lm_root, "llama.cpp-win-x86_64-nvidia-cuda-*", "llama-server.exe")),
                key=lambda p: _ver_key(os.path.dirname(p)),
                reverse=True,
            )
        if cands:
            vendor_dirs = sorted(
                glob.glob(os.path.join(lm_root, "vendor", "win-llama-cuda12-vendor-*")),
                reverse=True,
            )
            if not vendor_dirs:
                vendor_dirs = sorted(
                    glob.glob(os.path.join(lm_root, "vendor", "win-llama-cuda-vendor-*")),
                    reverse=True,
                )
            return cands[0], (vendor_dirs[0] if vendor_dirs else None)
    return None, None


def _find_gguf_pair() -> tuple[str | None, str | None]:
    """Return (main_model_gguf, mmproj_gguf_or_None)."""
    candidates = []
    env_dir = os.environ.get("HUE_GGUF_DIR", "").strip()
    if env_dir:
        candidates.append(env_dir)
    candidates.append(hue_paths.find_dir(os.path.join("models", "qwen35-35b-a3b"), "HUE_GGUF_DIR"))
    models_root = hue_paths.find_dir("models", "HUE_MODELS_DIR")
    if os.path.isdir(models_root):
        candidates.append(models_root)
        try:
            for sub in sorted(os.listdir(models_root)):
                sp = os.path.join(models_root, sub)
                if os.path.isdir(sp):
                    candidates.append(sp)
        except OSError:
            pass
    seen = set()
    for folder in candidates:
        folder = os.path.abspath(folder)
        if folder in seen or not os.path.isdir(folder):
            continue
        seen.add(folder)
        ggufs = sorted(glob.glob(os.path.join(folder, "*.gguf")))
        if not ggufs:
            continue
        mmproj = None
        mains = []
        for g in ggufs:
            low = os.path.basename(g).lower()
            if "mmproj" in low:
                if mmproj is None or "f16" in low or "q8" in low:
                    mmproj = g
            else:
                mains.append(g)
        if mains:
            preferred = [m for m in mains if "iq3_m" in os.path.basename(m).lower()]
            return (preferred[0] if preferred else mains[0]), mmproj
    return None, None


def available_35b() -> bool:
    srv, _ = _find_llama_server()
    model, _ = _find_gguf_pair()
    return bool(srv and model)


def _health_ok(timeout: float = 1.2) -> bool:
    try:
        with urllib.request.urlopen(f"{_BASE_URL}/health", timeout=timeout) as r:
            if r.status != 200:
                return False
            data = json.loads(r.read().decode("utf-8", errors="ignore") or "{}")
            return data.get("status") == "ok"
    except Exception:
        return False


def _parse_boot_progress(log_path: str) -> tuple[int, str]:
    """Read llama_server.log milestones to drive a real loading progress bar."""
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
    except Exception:
        return 18, "Starting CUDA 12 llama-server..."
    if "listening on" in txt or "model loaded" in txt:
        return 96, "Finalizing HTTP health check..."
    if "initializing, n_slots" in txt:
        return 88, "Initializing KV cache & slots..."
    if "loaded multimodal model" in txt:
        return 74, "Vision projector loaded on GPU..."
    if "llama threadpool init" in txt:
        return 58, "Loading vision projector (mmproj)..."
    if "load_model: loading model" in txt:
        return 38, "Loading 35B-A3B MoE weights (GPU + RAM)..."
    return 22, "Starting CUDA 12 llama-server..."


def ensure_server(timeout_s: float = 60.0, on_progress=None) -> None:
    """Start local llama-server.exe if not already healthy."""
    global _proc, _log_handle, _ready, _last_err

    def _prog(pct: int, msg: str):
        if on_progress:
            try:
                on_progress(int(pct), msg)
            except Exception:
                pass

    with _srv_lock:
        if _proc is not None and _proc.poll() is None and _ready and _health_ok(0.8):
            _prog(100, "35B MoE server ready")
            return
        if _proc is None and _health_ok(0.8):
            _ready = True
            _prog(100, "35B MoE server ready")
            return

        _stop_unlocked()
        _prog(8, "Locating llama-server & GGUF files...")
        srv, vendor = _find_llama_server()
        model_path, mmproj_path = _find_gguf_pair()
        if not srv:
            _last_err = "Couldn't find llama-server.exe (set HUE_LLAMA_SERVER or install CUDA 12 llama.cpp)."
            hue_log.error(_last_err, tag="LLM")
            raise RuntimeError(_last_err)
        if not model_path:
            _last_err = f"Couldn't find GGUF model in {_DEFAULT_GGUF_DIR}."
            hue_log.error(_last_err, tag="LLM")
            raise RuntimeError(_last_err)

        env = os.environ.copy()
        if vendor and os.path.isdir(vendor):
            env["PATH"] = vendor + os.pathsep + env.get("PATH", "")

        n_cpu_moe = os.environ.get("HUE_LLAMA_N_CPU_MOE", "").strip()
        ctx_size = os.environ.get("HUE_LLAMA_CTX", "8192").strip()
        img_min = os.environ.get("HUE_LLAMA_IMG_MIN", "768").strip()
        args = [
            srv,
            "-m", model_path,
            "-ngl", "99",
            "-np", "1",
            "-c", ctx_size,
            "-fa", "on",
            "-ctk", "q8_0",
            "-ctv", "q8_0",
            "-t", "8",
            "-tb", "16",
            "--host", _HOST,
            "--port", str(_PORT),
            "--jinja",
            "--no-webui",
            "--reasoning-budget", "0",
        ]
        if os.environ.get("HUE_LLAMA_NO_MMAP", "0") == "1":
            args.extend(["--load-mode", "none"])
        if n_cpu_moe.isdigit():
            args.extend(["--n-cpu-moe", n_cpu_moe])
        else:
            args.append("--cpu-moe")

        if mmproj_path:
            args.extend(["--mmproj", mmproj_path])
            if img_min.isdigit():
                args.extend(["--image-min-tokens", img_min])
            # GPU mmproj is ~2.8 GB total VRAM (~5 GB still free for CUDA voice!) and ~3x faster + dead-center grounding.
            # Set HUE_LLAMA_VISION_CPU=1 only if you want zero VRAM used by vision.
            if os.environ.get("HUE_LLAMA_VISION_CPU", "0") == "1":
                args.append("--no-mmproj-offload")

        hue_log.log_vram("before 35b load")
        hue_log.info(
            f"Launching llama-server ({os.path.basename(model_path)}, ctx={ctx_size}, "
            f"vision={'cpu' if os.environ.get('HUE_LLAMA_VISION_CPU', '0') == '1' else 'gpu'}) on {_BASE_URL}",
            tag="LLM",
        )
        _prog(18, "Launching CUDA 12 llama-server...")

        os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
        _log_handle = open(_LOG_PATH, "w", encoding="utf-8", errors="ignore")
        cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        t0 = time.time()
        _proc = subprocess.Popen(
            args,
            env=env,
            cwd=os.path.dirname(srv),
            stdout=_log_handle,
            stderr=subprocess.STDOUT,
            creationflags=cflags,
        )
        _write_pid(_LLAMA_PID_PATH, _proc.pid)

        last_stage = ""
        deadline = t0 + max(10.0, float(timeout_s))
        while time.time() < deadline:
            if _proc.poll() is not None:
                _ready = False
                tail = ""
                try:
                    _log_handle.flush()
                    with open(_LOG_PATH, "r", encoding="utf-8", errors="ignore") as f:
                        tail = " | ".join(ln.strip() for ln in f.readlines()[-6:] if ln.strip())
                except Exception:
                    pass
                _last_err = f"llama-server exited ({_proc.returncode}): {tail[:260]}"
                hue_log.error(_last_err, tag="LLM")
                _stop_unlocked()
                raise RuntimeError(_last_err)
            pct, stage = _parse_boot_progress(_LOG_PATH)
            if stage != last_stage:
                last_stage = stage
                hue_log.info(f"[{pct}%] {stage}", tag="LLM")
                _prog(pct, stage)
            if _health_ok(1.0):
                _ready = True
                _last_err = ""
                elapsed = time.time() - t0
                _prog(100, f"35B MoE ready ({elapsed:.1f}s)")
                hue_log.ok(f"35B-A3B llama-server ready in {elapsed:.1f}s ({_BASE_URL})", tag="LLM")
                hue_log.log_vram("after 35b load")
                return
            time.sleep(0.35)

        _stop_unlocked()
        _last_err = f"llama-server timed out after {timeout_s:.0f}s (check {_LOG_PATH})."
        hue_log.error(_last_err, tag="LLM")
        raise RuntimeError(_last_err)


def _stop_unlocked():
    global _proc, _log_handle, _ready
    _ready = False
    p = _proc
    _proc = None
    had_proc = False
    if p is not None:
        had_proc = True
        try:
            if p.poll() is None:
                hue_log.info(f"Stopping llama-server (PID {p.pid})...", tag="LLM")
                p.terminate()
                try:
                    p.wait(timeout=3.5)
                except subprocess.TimeoutExpired:
                    hue_log.warn(f"llama-server PID {p.pid} did not terminate cleanly — force killing.", tag="LLM")
                    p.kill()
                    p.wait(timeout=2.0)
        except Exception as e:
            hue_log.warn(f"Error stopping llama-server: {e}", tag="LLM")
    if _log_handle is not None:
        try:
            _log_handle.close()
        except Exception:
            pass
        _log_handle = None
    if not had_proc:
        had_proc = _cleanup_orphan_llama()
    else:
        _clear_pid(_LLAMA_PID_PATH)
    if had_proc:
        time.sleep(0.25)
        hue_log.ok("llama-server stopped.", tag="LLM")
        hue_log.log_vram("after 35b unload")


def stop_server():
    with _srv_lock:
        _stop_unlocked()


def stop_all():
    stop_server()
    stop_ollama()


def unload(model: str):
    """Release VRAM/RAM for whichever backend owns `model`."""
    if is_llamacpp(model):
        stop_server()
        return
    if not ollama_ok(0.5):
        hue_log.info(f"Skipping Ollama unload for '{short_name(model)}' (Ollama not running).", tag="LLM")
        return
    try:
        hue_log.info(f"Unloading Ollama model '{model}' (keep_alive=0)...", tag="LLM")
        ollama.generate(model=model, keep_alive=0)
        time.sleep(0.3)
        hue_log.ok(f"Unloaded Ollama model '{short_name(model)}'.", tag="LLM")
        hue_log.log_vram(f"after {short_name(model)} unload")
    except Exception as e:
        hue_log.warn(f"Ollama unload warning for '{short_name(model)}': {e}", tag="LLM")


atexit.register(stop_all)


def _to_openai_messages(messages: list[dict]) -> list[dict]:
    """Translate Ollama message dicts (images, tool_calls, tool results) to OpenAI schema."""
    out = []
    pending_call_ids: list[str] = []
    call_counter = 0

    for msg in messages or []:
        role = msg.get("role", "user")
        content = msg.get("content") or ""
        images = msg.get("images") or []

        if role == "assistant" and msg.get("tool_calls"):
            oai_tcs = []
            pending_call_ids = []
            for tc in msg["tool_calls"]:
                call_counter += 1
                cid = tc.get("id") or f"call_{call_counter}"
                fn = tc.get("function") or {}
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    args_str = raw_args
                else:
                    args_str = json.dumps(raw_args or {}, ensure_ascii=False)
                oai_tcs.append({
                    "id": cid,
                    "type": "function",
                    "function": {"name": str(fn.get("name") or ""), "arguments": args_str},
                })
                pending_call_ids.append(cid)
            out.append({"role": "assistant", "content": content or "", "tool_calls": oai_tcs})
            continue

        if role == "tool":
            cid = msg.get("tool_call_id") or (pending_call_ids.pop(0) if pending_call_ids else f"call_{call_counter}")
            out.append({"role": "tool", "tool_call_id": cid, "content": str(content)})
            continue

        if images:
            parts = [{"type": "text", "text": str(content)}]
            for b64 in images:
                if isinstance(b64, bytes):
                    import base64
                    b64 = base64.b64encode(b64).decode("ascii")
                url = b64 if str(b64).startswith("data:") else f"data:image/jpeg;base64,{b64}"
                parts.append({"type": "image_url", "image_url": {"url": url}})
            out.append({"role": role, "content": parts})
        else:
            out.append({"role": role, "content": str(content)})
    return out


def _parse_oai_tool_calls(raw_tcs: list[dict]) -> list[dict]:
    parsed = []
    for tc in raw_tcs or []:
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            args_dict = raw_args
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                args_dict = json.loads(raw_args)
                if not isinstance(args_dict, dict):
                    args_dict = {}
            except Exception:
                args_dict = {}
        else:
            args_dict = {}
        parsed.append({
            "id": tc.get("id") or "",
            "function": {"name": str(fn.get("name") or ""), "arguments": args_dict},
        })
    return parsed


def _build_payload(model: str, messages: list[dict], stream: bool, fmt, tools, think, options: dict) -> dict:
    opts = options or {}
    payload: dict = {
        "model": model.split(":", 1)[1] if ":" in model else model,
        "messages": _to_openai_messages(messages),
        "stream": bool(stream),
    }
    if think is False:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    if "temperature" in opts:
        payload["temperature"] = float(opts["temperature"])
    if "top_p" in opts:
        payload["top_p"] = float(opts["top_p"])
    if "top_k" in opts:
        payload["top_k"] = int(opts["top_k"])
    if "repeat_penalty" in opts:
        payload["repeat_penalty"] = float(opts["repeat_penalty"])
    if "num_predict" in opts:
        payload["max_tokens"] = int(opts["num_predict"])
    if opts.get("stop"):
        payload["stop"] = opts["stop"]

    if fmt == "json":
        payload["response_format"] = {"type": "json_object"}
    elif isinstance(fmt, dict):
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "hue_response", "schema": fmt},
        }
    if tools:
        payload["tools"] = tools
    return payload


_XML_TOOL_BLOCK = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL | re.IGNORECASE)
_XML_FN = re.compile(r"<function\s*=\s*([A-Za-z0-9_.\-]+)\s*>(.*?)</function>", re.DOTALL | re.IGNORECASE)
_XML_PARAM = re.compile(r"<parameter\s*=\s*([A-Za-z0-9_.\-]+)\s*>(.*?)</parameter>", re.DOTALL | re.IGNORECASE)


def _extract_xml_tool_calls(text: str) -> tuple[str, list[dict]]:
    """Rescue Qwen3.5 raw <tool_call><function=...> XML leaked as plain text."""
    calls = []

    def _sub(m):
        block = m.group(1) or ""
        fm = _XML_FN.search(block)
        if not fm:
            return ""
        name = fm.group(1).strip()
        body = fm.group(2) or ""
        args = {}
        for pm in _XML_PARAM.finditer(body):
            k = pm.group(1).strip()
            v = (pm.group(2) or "").strip()
            try:
                args[k] = json.loads(v)
            except Exception:
                args[k] = v
        calls.append({"id": f"xml_{len(calls)+1}", "function": {"name": name, "arguments": args}})
        return ""

    cleaned = _XML_TOOL_BLOCK.sub(_sub, text or "")
    # Also strip any dangling unclosed <tool_call>... tail
    cleaned = re.sub(r"<tool_call>.*$", "", cleaned, flags=re.DOTALL | re.IGNORECASE).strip()
    return cleaned, calls


def _stream_sse(req: urllib.request.Request):
    tc_buf: dict[int, dict] = {}
    hold_buf = ""
    in_xml = False
    xml_buf = ""
    try:
        cm = urllib.request.urlopen(req, timeout=180)
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:400]
        except Exception:
            pass
        msg = f"llama-server HTTP {e.code}: {err_body or e.reason}"
        hue_log.error(msg, tag="LLM")
        raise RuntimeError(msg) from e
    with cm as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="ignore").strip()
            if not line or not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except Exception:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            piece = delta.get("content") or ""
            if delta.get("tool_calls"):
                for tc in delta["tool_calls"]:
                    idx = int(tc.get("index", 0))
                    slot = tc_buf.setdefault(idx, {"id": "", "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        slot["function"]["arguments"] += fn["arguments"]
            if piece:
                if in_xml:
                    xml_buf += piece
                    if "</tool_call>" in xml_buf:
                        _, rescued = _extract_xml_tool_calls(xml_buf)
                        if rescued:
                            yield {"message": {"content": "", "tool_calls": rescued}}
                        xml_buf = ""
                        in_xml = False
                    continue
                hold_buf += piece
                if "<tool_call>" in hold_buf:
                    before, rest = hold_buf.split("<tool_call>", 1)
                    if before:
                        yield {"message": {"content": before}}
                    in_xml = True
                    xml_buf = "<tool_call>" + rest
                    hold_buf = ""
                    if "</tool_call>" in xml_buf:
                        _, rescued = _extract_xml_tool_calls(xml_buf)
                        if rescued:
                            yield {"message": {"content": "", "tool_calls": rescued}}
                        xml_buf = ""
                        in_xml = False
                    continue
                # Hold back partial "<tool_call>" prefix at chunk edge
                low = hold_buf.lower()
                if "<" in low:
                    idx = low.rfind("<")
                    tail = low[idx:]
                    if "<tool_call>".startswith(tail):
                        safe = hold_buf[:idx]
                        hold_buf = hold_buf[idx:]
                        if safe:
                            yield {"message": {"content": safe}}
                        continue
                yield {"message": {"content": hold_buf}}
                hold_buf = ""
        if hold_buf:
            cleaned, rescued = _extract_xml_tool_calls(hold_buf)
            if cleaned:
                yield {"message": {"content": cleaned}}
            if rescued:
                yield {"message": {"content": "", "tool_calls": rescued}}
        if xml_buf:
            _, rescued = _extract_xml_tool_calls(xml_buf)
            if rescued:
                yield {"message": {"content": "", "tool_calls": rescued}}
        if tc_buf:
            ordered = [tc_buf[k] for k in sorted(tc_buf)]
            yield {"message": {"content": "", "tool_calls": _parse_oai_tool_calls(ordered)}}


def chat(
    model: str,
    messages: list[dict],
    stream: bool = False,
    format=None,
    tools=None,
    think=None,
    keep_alive=None,
    options: dict | None = None,
    **_extra,
):
    """Drop-in replacement for `ollama.chat(...)` supporting both Ollama and local llama-server."""
    t0 = time.time()
    n_imgs = sum(len(m.get("images") or []) for m in (messages or []))
    if not is_llamacpp(model):
        if not ollama_ok(0.5) and _find_ollama_exe():
            ensure_ollama()
        kwargs = dict(model=model, messages=messages, stream=stream)
        if format is not None:
            kwargs["format"] = format
        if tools is not None:
            kwargs["tools"] = tools
        if think is not None:
            kwargs["think"] = think
        if keep_alive is not None:
            kwargs["keep_alive"] = keep_alive
        if options is not None:
            kwargs["options"] = options
        hue_log.info(
            f"Ollama chat -> {short_name(model)} (stream={stream}, msgs={len(messages or [])}, imgs={n_imgs})",
            tag="LLM",
        )
        try:
            res = ollama.chat(**kwargs)
            if not stream:
                hue_log.ok(f"Ollama {short_name(model)} done in {time.time() - t0:.2f}s", tag="LLM")
            return res
        except Exception as e:
            friendly = _friendly_ollama_error(model, e)
            hue_log.error(friendly, tag="LLM", exc=None if "10061" in str(e) else e)
            raise RuntimeError(friendly) from e

    ensure_server()
    payload = _build_payload(model, messages, stream, format, tools, think, options or {})
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    hue_log.info(
        f"llama-server chat -> 35b (stream={stream}, msgs={len(messages or [])}, imgs={n_imgs}, tools={len(tools or [])})",
        tag="LLM",
    )
    req = urllib.request.Request(
        f"{_BASE_URL}/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if stream:
        return _stream_sse(req)

    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
        except Exception:
            pass
        msg = f"llama-server HTTP {e.code}: {err_body}"
        hue_log.error(msg, tag="LLM")
        raise RuntimeError(msg) from e
    except Exception as e:
        hue_log.error(f"llama-server request failed: {e}", tag="LLM", exc=e)
        raise

    timings = data.get("timings") or {}
    pps = timings.get("prompt_per_second")
    tps = timings.get("predicted_per_second")
    perf = f" | {pps:.1f} tok/s in, {tps:.1f} tok/s out" if (pps and tps) else ""
    hue_log.ok(f"35b done in {time.time() - t0:.2f}s{perf}", tag="LLM")

    msg = (data.get("choices") or [{}])[0].get("message") or {}
    out_msg = {"role": "assistant", "content": msg.get("content") or ""}
    if msg.get("tool_calls"):
        out_msg["tool_calls"] = _parse_oai_tool_calls(msg["tool_calls"])
    return {"message": out_msg, "timings": data.get("timings")}
