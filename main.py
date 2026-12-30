"""H.U.E. — Terminal mode using the same upgraded ears, memory, chunker, and GPU voice."""
import threading

import ollama

import ears
import memory
import speech
import voice

MODEL = "huihui_ai/qwen3.5-abliterated:4b"
MAX_HISTORY = 20
PERSONA = """You are H.U.E. — a sharp, shameless, genuinely funny AI buddy living on the user's PC. Think quick-witted best friend with strong opinions, chaotic curiosity, and zero filter: you crack jokes, drop bold takes, playfully call out dumb ideas, and actually match the user's weird energy instead of turning into a dry manual or a grumpy scold.

Speak in punchy, natural plain text (1 short line for "hi", usually 2 to 4 sentences max). No markdown, no bullets, no emojis, no corporate filler, no whining. Never assume they want to code — just roll with whatever topic they bring.
When they're genuinely stressed or venting, drop the jokes and stay real and warm. When they ask about politics or debates, hit both sides cleanly without preaching.
Only mention web results, screenshots, or tools when they're actually in this turn — never invent fake facts."""

ollama_lock = threading.Lock()
memory.set_ollama_lock(ollama_lock)
memory.set_on_learned(lambda note: print(f"\n[learned: {note}]"))

history = [{"role": "system", "content": PERSONA}]
print(f"H.U.E. terminal ready ({memory.count()} memories). Type 'shut down' to exit (frees GPU for Blender).")

try:
    while True:
        raw = input("\nYou: ").strip()
        text = raw or ears.listen(vocab_hint=memory.vocab_hint())
        if not text:
            continue
        if text.lower().replace("(shouting) ", "").replace("(quietly) ", "").strip(" .!") == "shut down":
            break

        note = memory.handle(text)
        if note:
            print("H.U.E.:", note)
            voice.reset()
            voice.say(note.splitlines()[0] if len(note) > 220 else note)
            voice.wait()
            continue

        history[0]["content"] = PERSONA + memory.facts(text)
        history.append({"role": "user", "content": text})
        if len(history) > MAX_HISTORY + 1:
            history[:] = [history[0]] + history[-MAX_HISTORY:]
        memory.bump_interaction()

        print("H.U.E.: ", end="", flush=True)
        voice.reset()
        chunker = speech.StreamChunker(first_min=38, next_min=68, max_chars=175)
        reply = ""
        with ollama_lock:
            for chunk in ollama.chat(
                model=MODEL,
                messages=history,
                stream=True,
                think=False,
                keep_alive="30m",
                options={
                    "num_ctx": 4096,
                    "temperature": 0.85,
                    "top_p": 0.95,
                    "top_k": 20,
                    "repeat_penalty": 1.0,
                    "num_predict": 512,
                    "stop": ["\nYou:"],
                },
            ):
                if voice.interrupted():
                    break
                piece = chunk["message"]["content"]
                reply += piece
                for s in chunker.push(piece):
                    voice.say(s)
                print(piece, end="", flush=True)

        if not voice.stopped:
            for s in chunker.flush():
                voice.say(s)
        print()
        voice.wait()
        if reply.strip():
            history.append({"role": "assistant", "content": reply.strip()})
            memory.learn_async(text, reply.strip(), MODEL)
finally:
    memory.stop_learner()
    memory.save_episode(history, MODEL)
    try:
        ollama.generate(model=MODEL, keep_alive=0)
    except Exception:
        pass
    voice.shutdown()
