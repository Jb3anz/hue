import sounddevice as sd
from pocket_tts import TTSModel

model = TTSModel.load_model()
for v in ["marius", "javert", "jean", "cosette"]:
    print(v)
    state = model.get_state_for_audio_prompt(v)
    audio = model.generate_audio(state, "Oh, you're back. I was enjoying the quiet.")
    sd.play(audio.numpy(), model.sample_rate)
    sd.wait()
