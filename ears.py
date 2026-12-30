"""Upgraded faster-whisper ears for H.U.E.

Features:
- Stays on CPU int8 (0 VRAM) so Chatterbox Nano + Qwen 4B own the 8 GB RTX 5060
- Dynamic vocabulary hotwords/initial_prompt pulled from memory.py
- Hallucination filtering (drops phantom YouTube phrases & low-confidence noise)
- Adaptive noise-floor HandsFreeDetector with rolling 0.4s pre-roll so first words
  never get clipped
- Vocal energy cues: (shouting) and (quietly)
"""
import collections
import os
import re

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel

SR = 16000
BLOCK = 1600  # 100ms frames at 16 kHz
LOUD = 0.12
QUIET = 0.022

_THREADS = max(2, min(8, (os.cpu_count() or 4) // 2))
model = WhisperModel("small", device="cpu", compute_type="int8", cpu_threads=_THREADS)

_PHANTOMS = {
    "thank you",
    "thank you.",
    "thanks for watching",
    "thanks for watching.",
    "subscribe",
    "bye",
    "you",
    "oh",
    "okay",
    "hm",
    "hmm",
}
_BRACKET_NOISE = re.compile(r"^\s*\[.*\]\s*$|\s*\(.*music.*\)\s*", re.IGNORECASE)


def _clean_audio(audio: np.ndarray) -> np.ndarray:
    audio = np.asarray(audio, dtype=np.float32).flatten()
    if len(audio) == 0:
        return audio
    audio = audio - float(np.mean(audio))
    # Gentle lift if mic is very quiet (avoid boosting pure hiss)
    peak = float(np.max(np.abs(audio)))
    if 0.015 < peak < 0.25:
        audio = audio * min(3.0, 0.55 / peak)
    return np.clip(audio, -1.0, 1.0)


def transcribe(audio: np.ndarray, vocab_hint: str = "", noise_floor: float = 0.008) -> tuple[str, dict]:
    """Transcribe 16 kHz mono float32 audio. Returns (tagged_text, meta)."""
    raw = np.asarray(audio, dtype=np.float32).flatten()
    if len(raw) < int(SR * 0.25):
        return "", {"rms": 0.0, "tone": "empty"}

    # Compute loudness metrics on raw audio BEFORE gain normalization
    blocks = [raw[i:i + BLOCK] for i in range(0, len(raw) - BLOCK + 1, BLOCK)] or [raw]
    levels = [float(np.sqrt(np.mean(b ** 2))) for b in blocks]
    p90 = float(np.percentile(levels, 90))

    normed = _clean_audio(raw)
    kwargs = dict(
        language="en",
        beam_size=1,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 380, "speech_pad_ms": 200},
        condition_on_previous_text=False,
        no_speech_threshold=0.65,
    )
    if vocab_hint:
        kwargs["initial_prompt"] = vocab_hint

    parts, _ = model.transcribe(normed, **kwargs)
    kept = []
    for p in parts:
        seg = p.text.strip()
        if not seg:
            continue
        if getattr(p, "no_speech_prob", 0.0) > 0.78:
            continue
        if _BRACKET_NOISE.fullmatch(seg):
            continue
        kept.append(seg)

    text = " ".join(kept).strip()
    if not text:
        return "", {"rms": p90, "tone": "silence"}

    # Filter common short Whisper phantom hallucinations on quiet noise
    if text.lower().strip(" .!?,") in _PHANTOMS and p90 < max(0.025, noise_floor * 2.5):
        return "", {"rms": p90, "tone": "phantom"}

    if p90 > max(LOUD, noise_floor * 7.5):
        tone = "shouting"
        tagged = f"(shouting) {text}"
    elif p90 < min(QUIET, max(0.012, noise_floor * 2.8)) and len(text.split()) >= 2:
        tone = "quietly"
        tagged = f"(quietly) {text}"
    else:
        tone = "normal"
        tagged = text

    return tagged, {"rms": p90, "tone": tone, "text": text, "duration": len(raw) / SR}


_WAKE_RE = re.compile(
    r"^(?:\((?:shouting|quietly)\)\s*)?"
    r"(?:hey|hi|yo|ok(?:ay)?|alright)?[\s,]*\b(?:h\.?\s*u\.?\s*e\.?|hue|hugh|hew)\b[\s,!.:?]*",
    re.IGNORECASE,
)


def extract_wake_command(text: str) -> tuple[bool, str]:
    """Check if utterance addresses H.U.E. Returns (matched, remainder_command)."""
    if not text:
        return False, ""
    # Preserve optional tone tag when stripping wake phrase
    tone = ""
    raw = text.strip()
    if raw.startswith("(shouting) "):
        tone = "(shouting) "
        raw_no_tone = raw[len("(shouting) "):]
    elif raw.startswith("(quietly) "):
        tone = "(quietly) "
        raw_no_tone = raw[len("(quietly) "):]
    else:
        raw_no_tone = raw

    m = _WAKE_RE.match(raw_no_tone)
    if not m:
        return False, ""
    # Avoid matching bare "hue" buried in a random sentence without greeting prefix
    matched_str = m.group(0).lower()
    has_prefix = any(p in matched_str for p in ("hey", "hi", "yo", "ok", "okay", "alright"))
    if not has_prefix and not re.match(r"^(?:h\.?\s*u\.?\s*e\.?|hue|hugh|hew)\b", raw_no_tone, re.I):
        return False, ""
    rest = raw_no_tone[m.end():].strip()
    return True, (tone + rest if rest else "")


class HandsFreeDetector:
    """Adaptive voice activity segmenter with rolling pre-roll & barge-in detection."""

    def __init__(self, base_threshold: float = 0.020, end_silence_blocks: int = 8,
                 preroll_blocks: int = 4, max_blocks: int = 200,
                 barge_mult: float = 2.8, barge_blocks: int = 3):
        self.base_threshold = base_threshold
        self.end_silence_blocks = end_silence_blocks  # 0.8s default
        self.max_blocks = max_blocks                  # 20s hard cap
        self.barge_mult = barge_mult
        self.barge_blocks = barge_blocks
        self.preroll = collections.deque(maxlen=preroll_blocks)
        self.noise_floor = 0.006
        self.buf = []
        self.quiet = 0
        self.talking = False
        self.barge_hits = 0

    def reset(self):
        self.buf.clear()
        self.preroll.clear()
        self.quiet = 0
        self.talking = False
        self.barge_hits = 0

    def threshold(self) -> float:
        return max(self.base_threshold, self.noise_floor * 3.0)

    def barge_threshold(self) -> float:
        return max(0.065, self.threshold() * self.barge_mult)

    def feed_barge_in(self, block: np.ndarray) -> bool:
        """Monitor mic while H.U.E. is speaking. Returns True when user talks over it."""
        d = np.asarray(block, dtype=np.float32).flatten()
        rms = float(np.sqrt(np.mean(d ** 2))) if len(d) else 0.0
        self.preroll.append(d)
        if rms > self.barge_threshold():
            self.barge_hits += 1
            if self.barge_hits >= self.barge_blocks:
                self.barge_hits = 0
                self.talking = True
                self.quiet = 0
                self.buf = list(self.preroll)
                return True
        else:
            self.barge_hits = 0
        return False

    def feed(self, block: np.ndarray):
        """Feed one 100ms float32 block. Returns (utterance_or_None, rms, thresh)."""
        d = np.asarray(block, dtype=np.float32).flatten()
        rms = float(np.sqrt(np.mean(d ** 2))) if len(d) else 0.0
        thresh = self.threshold()
        loud = rms > thresh

        if not self.talking:
            # Slowly track ambient room/fan noise floor while idle
            if rms < thresh * 0.9:
                self.noise_floor = self.noise_floor * 0.96 + rms * 0.04
            self.preroll.append(d)
            if loud:
                self.talking = True
                self.quiet = 0
                self.buf = list(self.preroll)
            return None, rms, thresh

        self.buf.append(d)
        if loud:
            self.quiet = 0
        else:
            self.quiet += 1

        if self.quiet >= self.end_silence_blocks or len(self.buf) >= self.max_blocks:
            audio = np.concatenate(self.buf)
            self.buf.clear()
            self.preroll.clear()
            self.talking = False
            self.quiet = 0
            return audio, rms, thresh

        return None, rms, thresh


def listen(vocab_hint: str = "") -> str:
    """Push-to-talk terminal recorder."""
    chunks = []
    with sd.InputStream(
        samplerate=SR, channels=1, dtype="float32",
        callback=lambda data, *_: chunks.append(data.copy()),
    ):
        input("Listening... press Enter when done ")
    if not chunks:
        return ""
    audio = np.concatenate(chunks).flatten()
    text, meta = transcribe(audio, vocab_hint=vocab_hint)
    if text:
        print(f"Heard: {text}   [rms {meta['rms']:.3f} | {meta['tone']}]")
    return text
