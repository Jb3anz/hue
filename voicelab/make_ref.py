"""Record a clean 10-14s casual, non-narrator voice reference WAV for H.U.E.

Run from C:\\code-projects\\HUE\\voicelab:
    .\\venv\\Scripts\\python.exe make_ref.py
"""
import os
import sys
import numpy as np
import sounddevice as sd
import soundfile as sf

SR = 24000
SECS = 12
OUT = sys.argv[1] if len(sys.argv) > 1 else "male_custom.wav"

PROMPT = """
Speak like you're talking to a friend, NOT reading an audiobook!
Hit some ups and downs, quick pauses, a little energy:

  "Yo, what's good? Honestly, I almost broke the whole thing five minutes ago,
   but hey, we're still standing! Hold on, lemme check that—yeah, no,
   you definitely forgot to hit save again, didn't you? Classic."
"""


def main():
    print(PROMPT)
    while True:
        input(f"Press Enter to record {SECS}s (save target: {OUT})...")
        print("Recording... GO!")
        clip = sd.rec(SECS * SR, samplerate=SR, channels=1, dtype="float32")
        sd.wait()
        wav = clip.squeeze()

        # Trim dead air at start/end
        wav = wav - float(np.mean(wav))
        peak = float(np.max(np.abs(wav)))
        if peak < 0.02:
            print("Too quiet — check your mic and try again.")
            continue
        loud = np.flatnonzero(np.abs(wav) > max(0.01, peak * 0.04))
        if len(loud):
            wav = wav[max(0, loud[0] - int(SR * 0.08)):min(len(wav), loud[-1] + int(SR * 0.12))]

        dur = len(wav) / SR
        if dur < 6.0:
            print(f"Only {dur:.1f}s of speech captured — aim for 9-12s. Try again!")
            continue

        # Normalize peak cleanly to ~0.75
        wav = wav * (0.75 / float(np.max(np.abs(wav))))
        rms = float(np.sqrt(np.mean(wav ** 2)))
        print(f"Captured {dur:.1f}s | peak={np.max(np.abs(wav)):.2f} | rms={rms:.3f}")

        print("Playing preview...")
        sd.play(wav, SR)
        sd.wait()

        choice = input("Keep it? [y] save, [r] redo, [q] quit: ").strip().lower()
        if choice == "y":
            if os.path.exists(OUT):
                backup = OUT + ".bak"
                sf.write(backup, *sf.read(OUT))
                print(f"Backed up previous {OUT} -> {backup}")
            sf.write(OUT, wav, SR, subtype="PCM_16")
            print(f"Saved {OUT}! In H.U.E. GUI open 'Voice' and pick {OUT}.")
            break
        if choice == "q":
            break


if __name__ == "__main__":
    main()
