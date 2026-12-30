import json
import os
import sys
import warnings

os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TQDM_DISABLE", "1")
warnings.filterwarnings("ignore", category=FutureWarning)

import numpy as np
import soundfile as sf
import torch
from chatterbox.tts_turbo import ChatterboxTurboTTS

# Keep the IPC pipe clean: route noisy library prints (e.g. "S3 Token -> Mel Inference...") to stderr
_proto = sys.stdout
sys.stdout = sys.stderr

DEFAULT_VOICE = "male.wav"
PARAMS = {
    "temperature": 0.72,
    "top_p": 0.88,
    "top_k": 120,
    "repetition_penalty": 1.18,
}


def clean_audio(wav: np.ndarray, sr: int) -> np.ndarray:
    wav = np.asarray(wav, dtype=np.float32).squeeze()
    if wav.ndim != 1 or len(wav) == 0:
        return np.zeros(0, dtype=np.float32)

    # Remove DC offset
    wav = wav - float(np.mean(wav))

    # Gentle silence trim: ~25ms lead, ~70ms trail at 24 kHz
    peak = float(np.max(np.abs(wav)))
    thresh = max(0.008, peak * 0.025)
    loud = np.flatnonzero(np.abs(wav) > thresh)
    if len(loud):
        lead = int(sr * 0.025)
        trail = int(sr * 0.070)
        wav = wav[max(0, loud[0] - lead):min(len(wav), loud[-1] + trail)]

    # Gentle RMS leveling so short/long sentences match volume without clipping
    rms = float(np.sqrt(np.mean(wav ** 2))) if len(wav) else 0.0
    if rms > 1e-4:
        gain = min(0.085 / rms, 0.90 / max(float(np.max(np.abs(wav))), 1e-5))
        gain = max(0.4, min(gain, 2.5))
        wav = wav * gain

    # Soft 8ms linear fade in/out to avoid clicks between streamed chunks
    fade = min(int(sr * 0.008), len(wav) // 4)
    if fade > 1:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        wav[:fade] *= ramp
        wav[-fade:] *= ramp[::-1]

    return np.clip(wav, -0.98, 0.98)


def load_voice(model, wav_name: str) -> str:
    path = wav_name if os.path.isabs(wav_name) else os.path.abspath(wav_name)
    if not os.path.exists(path):
        raise FileNotFoundError(f"Reference WAV not found: {path}")
    info = sf.info(path)
    if info.duration <= 5.0:
        raise ValueError(f"Reference WAV must be > 5s (got {info.duration:.2f}s)")
    model.prepare_conditionals(path)
    return os.path.basename(path)


def _send(msg: str):
    _proto.write(msg + "\n")
    _proto.flush()


def main():
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = ChatterboxTurboTTS.from_pretrained(device=device, nano=True)
    active_voice = load_voice(model, DEFAULT_VOICE)

    # Warm up CUDA kernels so the very first real reply has no extra lag
    if device == "cuda":
        _ = model.generate(
            "Hey.",
            temperature=PARAMS["temperature"],
            top_p=PARAMS["top_p"],
            top_k=PARAMS["top_k"],
            repetition_penalty=PARAMS["repetition_penalty"],
        )
        torch.cuda.synchronize()

    _send("READY " + json.dumps({
        "sr": int(model.sr),
        "voice": active_voice,
        "device": device,
        "params": PARAMS,
    }))

    n = 0
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            payload = json.loads(raw)

            # Control commands
            if isinstance(payload, dict) and "cmd" in payload:
                cmd = payload["cmd"]
                if cmd == "ping":
                    _send("OK " + json.dumps({"pong": True, "voice": active_voice, "params": PARAMS}))
                elif cmd == "set_params":
                    for k, lo, hi in [
                        ("temperature", 0.25, 1.15),
                        ("top_p", 0.50, 1.00),
                        ("top_k", 20, 1000),
                        ("repetition_penalty", 1.0, 1.5),
                    ]:
                        if k in payload and payload[k] is not None:
                            val = float(payload[k])
                            val = max(lo, min(hi, val))
                            PARAMS[k] = int(round(val)) if k == "top_k" else round(val, 3)
                    _send("OK " + json.dumps({"params": PARAMS}))
                elif cmd == "set_voice":
                    wav_name = str(payload.get("wav", DEFAULT_VOICE)).strip()
                    active_voice = load_voice(model, wav_name)
                    _send("OK " + json.dumps({"voice": active_voice}))
                elif cmd == "quit":
                    break
                else:
                    _send(f"FAIL unknown cmd: {cmd}")
                continue

            # Synthesis request (plain string or {"text": ..., ...})
            if isinstance(payload, dict):
                text = str(payload.get("text", "")).strip()
                temp = float(payload.get("temperature", PARAMS["temperature"]))
                top_p = float(payload.get("top_p", PARAMS["top_p"]))
                top_k = int(payload.get("top_k", PARAMS["top_k"]))
                rep = float(payload.get("repetition_penalty", PARAMS["repetition_penalty"]))
            else:
                text = str(payload).strip()
                temp = PARAMS["temperature"]
                top_p = PARAMS["top_p"]
                top_k = PARAMS["top_k"]
                rep = PARAMS["repetition_penalty"]

            if not text:
                _send("FAIL empty text")
                continue

            wav = model.generate(
                text,
                temperature=temp,
                top_p=top_p,
                top_k=top_k,
                repetition_penalty=rep,
            ).squeeze().numpy()

            wav = clean_audio(wav, model.sr)
            if len(wav) == 0:
                _send("FAIL silent output")
                continue

            n = (n + 1) % 20
            fname = f"say{n}.wav"
            sf.write(fname, wav, model.sr, subtype="PCM_16")
            _send(f"DONE {fname}")

        except Exception as e:
            _send(f"FAIL {e}")

    # Release GPU memory cleanly on exit (so Blender gets full VRAM)
    del model
    if torch.cuda.is_available():
        torch.cuda.empty_cache()


if __name__ == "__main__":
    main()
