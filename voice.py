"""Non-blocking TTS client talking to ..\\voicelab\\server.py (Chatterbox Nano GPU).

Features:
- Async startup so GUI opens instantly while CUDA model loads & warms up
- Persistent sounddevice OutputStream (no open/close pops or gaps between chunks)
- Fast stop()/interrupt (<40ms) with clean queue draining
- Live parameter & reference voice switching
- Guaranteed clean shutdown on exit so Blender gets full VRAM back
"""
import atexit
import json
import msvcrt
import os
import queue
import re
import subprocess
import threading
import time

import numpy as np
import sounddevice as sd
import soundfile as sf

import hue_paths
import speech

LAB = hue_paths.find_dir(
    "voicelab",
    "HUE_VOICELAB_DIR",
    must_have=os.path.join("venv", "Scripts", "python.exe"),
)
_VOICELAB_PY = os.path.join(LAB, "venv", "Scripts", "python.exe")
_VOICELAB_SRV = os.path.join(LAB, "server.py")
_log = None
server = None
_env = os.environ.copy()
_env.setdefault("HF_HUB_OFFLINE", "1")
_env.setdefault("TQDM_DISABLE", "1")

if os.path.isfile(_VOICELAB_PY) and os.path.isfile(_VOICELAB_SRV):
    _log = open(os.path.join(LAB, "voice_log.txt"), "w", encoding="utf-8")
    server = subprocess.Popen(
        [_VOICELAB_PY, "server.py"],
        cwd=LAB,
        env=_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        stderr=_log,
    )

# Public state
ready_event = threading.Event()
speaking_event = threading.Event()
error_msg = ""
sample_rate = 24000
active_voice = "male.wav"
params = {
    "temperature": 0.72,
    "top_p": 0.88,
    "top_k": 120,
    "repetition_penalty": 1.18,
}
device_name = "loading"

# Optional UI hook: fn(state_str) where state_str in {"loading", "ready", "speaking", "error"}
on_status = None

lines = queue.Queue()
ready = queue.Queue(maxsize=6)
turn = 0
stopped = False
# True while reading a long report/document aloud: mic barge-in is ignored (Esc / Stop still cuts it)
long_form = False

_ipc_lock = threading.Lock()
_state_lock = threading.Lock()
_stream_lock = threading.Lock()
_stream = None
_closed = False
_inflight = 0


def _emit(state: str):
    cb = on_status
    if cb:
        try:
            cb(state)
        except Exception:
            pass


def _open_stream(sr: int):
    global _stream
    with _stream_lock:
        if _stream is not None:
            try:
                _stream.stop()
                _stream.close()
            except Exception:
                pass
        _stream = sd.OutputStream(
            samplerate=sr,
            channels=1,
            dtype="float32",
            blocksize=1024,
            latency="low",
        )
        _stream.start()


def _wait_ready():
    global sample_rate, active_voice, params, device_name, error_msg
    if server is None:
        device_name = "disabled"
        error_msg = f"voicelab not found (looked in {LAB}) — running without TTS"
        ready_event.set()
        _emit("error")
        return
    _emit("loading")
    try:
        while not _closed:
            line = server.stdout.readline()
            if not line:
                error_msg = "Voice helper exited before ready (check voicelab/voice_log.txt)"
                _emit("error")
                return
            if line.startswith("READY "):
                info = json.loads(line[6:])
                sample_rate = int(info.get("sr", 24000))
                active_voice = str(info.get("voice", active_voice))
                device_name = str(info.get("device", "cuda"))
                params.update(info.get("params", {}))
                try:
                    _open_stream(sample_rate)
                except Exception as e:
                    error_msg = f"Audio output error: {e}"
                ready_event.set()
                _emit("ready")
                return
    except Exception as e:
        error_msg = str(e)
        _emit("error")


def _send_cmd(payload: dict, timeout: float = 15.0) -> dict:
    if server is None:
        raise RuntimeError(error_msg or "Voice engine unavailable (voicelab not found)")
    if not ready_event.wait(timeout=timeout):
        raise RuntimeError("Voice engine is still loading")
    if server.poll() is not None:
        raise RuntimeError("Voice helper stopped, see voicelab/voice_log.txt")
    with _ipc_lock:
        server.stdin.write(json.dumps(payload) + "\n")
        server.stdin.flush()
        while True:
            out = server.stdout.readline()
            if out.startswith("OK "):
                return json.loads(out[3:])
            if not out or out.startswith("FAIL"):
                raise RuntimeError(out.strip() or "Voice helper stopped, see voicelab/voice_log.txt")


def set_params(temperature=None, top_p=None, top_k=None, repetition_penalty=None) -> dict:
    req = {"cmd": "set_params"}
    if temperature is not None:
        req["temperature"] = temperature
    if top_p is not None:
        req["top_p"] = top_p
    if top_k is not None:
        req["top_k"] = top_k
    if repetition_penalty is not None:
        req["repetition_penalty"] = repetition_penalty
    res = _send_cmd(req)
    params.update(res.get("params", {}))
    return dict(params)


def set_voice(wav_name: str) -> str:
    global active_voice
    res = _send_cmd({"cmd": "set_voice", "wav": wav_name}, timeout=45.0)
    active_voice = str(res.get("voice", wav_name))
    return active_voice


def list_voices() -> list[str]:
    """Return usable (>5s) reference WAV files in voicelab, excluding generated say*.wav."""
    found = []
    try:
        for name in sorted(os.listdir(LAB)):
            low = name.lower()
            if not low.endswith(".wav"):
                continue
            if re.match(r"^say\d*\.wav$", low) or low.startswith("ref"):
                continue
            path = os.path.join(LAB, name)
            try:
                if sf.info(path).duration > 5.0:
                    found.append(name)
            except Exception:
                pass
    except Exception:
        pass
    return found


def make(text: str):
    if _closed:
        return None
    if not ready_event.wait(timeout=90.0):
        raise RuntimeError(error_msg or "Voice engine timed out loading")
    if server.poll() is not None:
        raise RuntimeError("Voice helper stopped, see voicelab/voice_log.txt")
    with _ipc_lock:
        server.stdin.write(json.dumps({"text": text}) + "\n")
        server.stdin.flush()
        while True:
            out = server.stdout.readline()
            if out.startswith("DONE"):
                wav, sr = sf.read(os.path.join(LAB, out.split()[1]), dtype="float32")
                return wav, sr
            if not out or out.startswith("FAIL"):
                raise RuntimeError(out.strip() or "Voice helper stopped, see voicelab/voice_log.txt")


def _play_chunk(wav: np.ndarray, sr: int, my_turn: int, pause_s: float = 0.055):
    """Stream chunk through persistent OutputStream in small slices for instant stop."""
    global _stream
    if wav.ndim > 1:
        wav = wav.mean(axis=1)
    wav = np.asarray(wav, dtype=np.float32)

    with _stream_lock:
        if _stream is None or _stream.samplerate != sr:
            _stream = sd.OutputStream(
                samplerate=sr, channels=1, dtype="float32", blocksize=1024, latency="low"
            )
            _stream.start()
        stream = _stream

    # Write in ~40ms slices so Esc / Stop cuts off immediately
    step = max(512, int(sr * 0.04))
    pos = 0
    total = len(wav)
    while pos < total:
        if _closed or stopped or my_turn != turn:
            return
        block = wav[pos:pos + step]
        pos += step
        if block.ndim == 1:
            block = block.reshape(-1, 1)
        try:
            stream.write(block)
        except Exception:
            # Recover stream if audio device changed/restarted
            _open_stream(sr)
            with _stream_lock:
                stream = _stream
            stream.write(block)

    # Brief natural breath pause after the chunk (keeps device warm, avoids hard slam)
    if pause_s > 0 and not (_closed or stopped or my_turn != turn):
        tail = np.zeros((int(sr * pause_s), 1), dtype=np.float32)
        try:
            stream.write(tail)
        except Exception:
            pass


def _split_failed(text: str) -> tuple[str, str]:
    """Split text roughly in half at a sentence/comma/space boundary for a synthesis retry."""
    mid = len(text) // 2
    lo, hi = max(1, mid - 60), min(len(text) - 1, mid + 60)
    cut = -1
    for pat in (". ", "! ", "? ", "; ", ", ", " "):
        idx = text.rfind(pat, lo, hi + 1)
        if idx > 0:
            cut = idx + len(pat)
            break
    if cut <= 0 or cut >= len(text) - 1:
        cut = mid
    return text[:cut].strip(), text[cut:].strip()


def _synthesize(text: str, n: int, depth: int = 0) -> list[tuple[str, tuple]]:
    """Synthesize one chunk. Retries once, then splits in half so a bad clip never leaves a silent gap."""
    if _closed or n != turn or stopped or not text.strip():
        return []
    try:
        clip = make(text)
        if clip is not None:
            return [(text, clip)]
    except Exception as e:
        print("\n[voice error]", e)
    if _closed or n != turn or stopped:
        return []
    # Retry the same text once (transient CUDA/IPC hiccups are common on long reads)
    time.sleep(0.12)
    if _closed or n != turn or stopped:
        return []
    try:
        clip = make(text)
        if clip is not None:
            return [(text, clip)]
    except Exception as e2:
        print("\n[voice retry error]", e2)
    if depth >= 4:
        return []
    words = text.split()
    if len(text) < 24 or len(words) < 4:
        return []
    a, b = _split_failed(text)
    out: list[tuple[str, tuple]] = []
    if a:
        out.extend(_synthesize(a, n, depth + 1))
    if b and not _closed and n == turn and not stopped:
        out.extend(_synthesize(b, n, depth + 1))
    return out


def _worker():
    while not _closed:
        n, text = lines.get()
        clips = []
        try:
            if not _closed and n == turn and not stopped:
                clips = _synthesize(text, n)
        except Exception as e:
            print("\n[voice error]", e)
        ready.put((n, text, clips))


def _player():
    global _inflight
    while not _closed:
        n, text, clips = ready.get()
        try:
            if clips and not _closed and n == turn and not stopped:
                speaking_event.set()
                _emit("speaking")
                for i, (sub_text, (wav, sr)) in enumerate(clips):
                    if _closed or n != turn or stopped:
                        break
                    speaking_event.set()
                    last = (i == len(clips) - 1)
                    if last:
                        pause = 0.09 if sub_text.rstrip().endswith(("?", "!")) else 0.055
                    else:
                        pause = 0.03
                    _play_chunk(wav, sr, n, pause_s=pause)
        except Exception as e:
            print("\n[voice error]", e)
        finally:
            lines.task_done()
            with _state_lock:
                _inflight = max(0, _inflight - 1)
                still_busy = _inflight > 0
            if not still_busy:
                speaking_event.clear()
                if ready_event.is_set() and not _closed:
                    _emit("ready")


def is_busy() -> bool:
    with _state_lock:
        return _inflight > 0 or speaking_event.is_set()


def set_long_form(on: bool):
    """Ignore mic barge-in while reading long content aloud (Esc / Stop still cuts playback)."""
    global long_form
    long_form = bool(on)


def stop():
    """Immediately stop playback and discard pending queued chunks."""
    global turn, stopped, _inflight, long_form
    long_form = False
    with _state_lock:
        turn += 1
        stopped = True
        dropped = 0
        while True:
            try:
                lines.get_nowait()
                lines.task_done()
                dropped += 1
            except queue.Empty:
                break
        while True:
            try:
                ready.get_nowait()
                lines.task_done()
                dropped += 1
            except queue.Empty:
                break
        _inflight = max(0, _inflight - dropped)
    speaking_event.clear()
    if ready_event.is_set() and not _closed:
        _emit("ready")


def reset():
    global turn, stopped
    with _state_lock:
        turn += 1
        stopped = False


def interrupted() -> bool:
    global stopped
    while msvcrt.kbhit():
        msvcrt.getwch()
        stop()
    return stopped


def say(text: str):
    global _inflight
    cleaned = speech.clean_for_speech(text)
    if not cleaned or stopped or _closed:
        return
    if not any(c.isalnum() for c in cleaned):
        return
    with _state_lock:
        _inflight += 1
        my_turn = turn
    lines.put((my_turn, cleaned))


def wait():
    while (is_busy() or lines.unfinished_tasks > 0) and not interrupted():
        time.sleep(0.04)


def shutdown():
    global _closed, stopped, _stream
    if _closed:
        return
    _closed = True
    stopped = True
    speaking_event.clear()
    with _stream_lock:
        if _stream is not None:
            try:
                _stream.stop()
                _stream.close()
            except Exception:
                pass
            _stream = None
    if server is not None:
        try:
            if server.stdin and not server.stdin.closed:
                try:
                    server.stdin.write(json.dumps({"cmd": "quit"}) + "\n")
                    server.stdin.flush()
                except Exception:
                    pass
                server.stdin.close()
        except Exception:
            pass
        try:
            if server.poll() is None:
                server.wait(timeout=4)
        except subprocess.TimeoutExpired:
            server.terminate()
            try:
                server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                server.kill()
    if _log is not None:
        try:
            _log.close()
        except Exception:
            pass


atexit.register(shutdown)

threading.Thread(target=_wait_ready, daemon=True).start()
threading.Thread(target=_worker, daemon=True).start()
threading.Thread(target=_player, daemon=True).start()
