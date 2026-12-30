import sounddevice as sd
from kokoro_onnx import Kokoro

kokoro = Kokoro("kokoro-v1.0.onnx", "voices-v1.0.bin")
for v in ["bm_fable", "bm_lewis", "bm_daniel", "bf_emma", "bf_isabella",
          "am_michael", "am_onyx", "am_fenrir", "af_heart", "af_bella"]:
    print(v)
    lang = "en-gb" if v[0] == "b" else "en-us"
    audio, rate = kokoro.create("Systems online. You're late, as usual.",
                                voice=v, lang=lang)
    sd.play(audio, rate)
    sd.wait()
