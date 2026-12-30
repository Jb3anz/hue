import msvcrt, queue, threading, time
import sounddevice as sd
from pocket_tts import TTSModel

model = TTSModel.load_model()
state = model.get_state_for_audio_prompt("jean")
lines = queue.Queue()
turn, stopped = 0, False

def worker():
    while True:
        n, text = lines.get()
        try:
            if n == turn and not stopped:
                audio = model.generate_audio(state, text).numpy()
                if n == turn and not stopped:
                    sd.play(audio, model.sample_rate)
                    sd.wait()
        except Exception as e:
            print("\n[voice error]", e)
        lines.task_done()

threading.Thread(target=worker, daemon=True).start()

def reset():
    global turn, stopped
    turn, stopped = turn + 1, False

def interrupted():
    global stopped
    while msvcrt.kbhit():
        msvcrt.getwch()
        stopped = True
        sd.stop()
    return stopped

def say(text):
    text = text.replace("*", "").strip()
    if not stopped and any(c.isalnum() for c in text):
        lines.put((turn, text))

def wait():
    while lines.unfinished_tasks and not interrupted():
        time.sleep(0.05)
