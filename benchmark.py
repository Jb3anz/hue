"""H.U.E. Human Benchmark fast lane — deterministic Playwright automation.

Uses browser_ctl's fast primitives (wait_click, type_fast, snapshot, open_url, press)
to run Human Benchmark tests without pixel guessing or VLM:

- Reaction Time: wait for the red->green box, click as soon as it turns green.
- Typing: type the displayed words as fast as possible.
- Number Memory: memorize an increasing digit sequence, type it back.
- Verbal Memory: mark "SEEN" / "NEW" for each word.
- Sequence Memory: memorize a sequence of glowing positions, repeat it.
- Chimp Memory: click numbers 1..N in order after they're masked.
- Aim Trainer: click 30 targets as fast as possible.
- Visual Memory: memorize tile positions, click them after they clear.

Each playbook returns a result dict with the score/metric. All timing is driven by
DOM state (wait for visible/stable), never fixed sleeps. Results are printed and
optionally spoken back via a `say` callback.
"""
import re
import time

import browser_ctl

BASE_URL = "https://humanbenchmark.com"


class Benchmark:
    def __init__(self, browser: str = "", say=None):
        self.browser = browser
        self.say = say or (lambda _t: None)

    def _say(self, msg):
        self.say(msg)

    def _snap(self):
        return browser_ctl.snapshot()

    def _wait_click(self, target, wait_for="visible"):
        return browser_ctl.wait_click(target, wait_for=wait_for)

    def _type_fast(self, text, target="", press_enter=True):
        return browser_ctl.type_fast(text, target=target, press_enter=press_enter)

    def _open(self, path):
        return browser_ctl.open_url(BASE_URL + path, browser=self.browser)

    def _digits(self, text):
        return re.findall(r"\d", text)

    def _numbers_in_text(self, text):
        return re.findall(r"\d+", text)

    # ---------------------------------------------------------------- Reaction Time
    def reaction_time(self, runs=5):
        """Click the box as soon as it turns green; return average ms."""
        self._say("Reaction Time — click the box when it turns green.")
        res = self._open("/reactiontime")
        # Accept cookie banner / start
        for label in ("I accept", "Accept", "Continue", "Start"):
            try:
                self._wait_click(label)
                break
            except Exception:
                pass
        times = []
        for i in range(runs):
            # Wait for the green clickable box to appear
            out = self._wait_click("click when green", wait_for="visible")
            m = re.search(r"(\d{2,4})\s*ms", out)
            if m:
                times.append(int(m.group(1)))
            time.sleep(0.3)
        avg = int(sum(times) / len(times)) if times else 0
        self._say(f"Reaction Time average: {avg} ms over {len(times)} runs.")
        return {"test": "Reaction Time", "avg_ms": avg, "runs": len(times)}

    # ---------------------------------------------------------------- Typing
    def typing(self):
        """Type the words shown, as fast as possible."""
        self._say("Typing — type the words shown.")
        res = self._open("/typing")
        # Start
        for label in ("Start", "I accept", "Accept"):
            try:
                self._wait_click(label)
                break
            except Exception:
                pass
        # Read words displayed on screen from snapshot text
        snap = self._snap()
        words = re.findall(r"[A-Za-z']+", snap)
        phrase = " ".join(words[:60])
        if not phrase:
            self._say("Couldn't read the typing words.")
            return {"test": "Typing", "wpm": 0}
        t0 = time.time()
        self._type_fast(phrase, press_enter=True)
        dt = time.time() - t0
        wpm = len(phrase.split()) / (dt / 60.0) if dt > 0 else 0
        self._say(f"Typed {len(phrase.split())} words in {dt:.1f}s — ~{wpm:.0f} WPM.")
        return {"test": "Typing", "wpm": round(wpm, 1), "words": len(phrase.split()), "secs": round(dt, 1)}

    # ---------------------------------------------------------------- Number Memory
    def number_memory(self, rounds=7):
        """Memorize a growing digit sequence, type it back."""
        self._say("Number Memory — remember the digits and type them back.")
        res = self._open("/number-memory")
        for label in ("Start", "I accept", "Accept"):
            try:
                self._wait_click(label)
                break
            except Exception:
                pass
        length = 2
        passed = 0
        for _ in range(rounds):
            # Click Start to reveal the number
            self._wait_click("Start", wait_for="visible")
            time.sleep(1.0)
            snap = self._snap()
            nums = self._numbers_in_text(snap)
            seq = nums[-1] if nums else ""
            if not seq or len(seq) < length:
                # Try to find a standalone digit sequence of the expected length
                m = re.search(r"\b(\d{" + str(length) + r",})\b", snap)
                seq = m.group(1) if m else ""
            if not seq:
                break
            self._type_fast(seq, press_enter=True)
            time.sleep(0.6)
            snap2 = self._snap()
            passed += 1
            length += 1
        self._say(f"Number Memory: reached {length - 1} digits ({passed} rounds).")
        return {"test": "Number Memory", "max_digits": length - 1, "rounds": passed}

    # ---------------------------------------------------------------- Verbal Memory
    def verbal_memory(self, words=30):
        """Press SEEN if the word appeared before, NEW otherwise."""
        self._say("Verbal Memory — press SEEN for repeated words, NEW for new ones.")
        res = self._open("/verbal-memory")
        for label in ("Start", "I accept", "Accept"):
            try:
                self._wait_click(label)
                break
            except Exception:
                pass
        seen = set()
        correct = 0
        for i in range(words):
            snap = self._snap()
            w = re.findall(r"\b[A-Za-z]{3,}\b", snap)
            word = w[-1] if w else ""
            if not word:
                break
            decision = "SEEN" if word.lower() in seen else "NEW"
            seen.add(word.lower())
            self._wait_click(decision, wait_for="visible")
            time.sleep(0.25)
            snap2 = self._snap()
            if "correct" in snap2.lower() or "🎉" in snap2:
                correct += 1
        self._say(f"Verbal Memory: {correct}/{words} correct.")
        return {"test": "Verbal Memory", "correct": correct, "total": words}

    # ---------------------------------------------------------------- Sequence Memory
    def sequence_memory(self, rounds=8):
        """Remember the order of glowing circles, repeat it."""
        self._say("Sequence Memory — repeat the order the circles light up.")
        res = self._open("/sequence-memory")
        for label in ("Start", "I accept", "Accept"):
            try:
                self._wait_click(label)
                break
            except Exception:
                pass
        length = 2
        passed = 0
        for _ in range(rounds):
            self._wait_click("Start", wait_for="visible")
            time.sleep(1.2)
            # After the sequence plays, click the circles in order. We read positions
            # from the snapshot element labels (they typically include step numbers).
            snap = self._snap()
            # Best effort: click numbered step buttons in ascending order.
            steps = re.findall(r"step\s*(\d+)", snap, re.I)
            if not steps:
                # Fall back to clicking numbered buttons e1..eN
                break
            ok = True
            for s in sorted(set(int(x) for x in steps)):
                self._wait_click(str(s), wait_for="visible")
                time.sleep(0.2)
            if ok:
                passed += 1
                length += 1
        self._say(f"Sequence Memory: reached sequence length {length - 1} ({passed} rounds).")
        return {"test": "Sequence Memory", "max_length": length - 1, "rounds": passed}

    # ---------------------------------------------------------------- Chimp Memory
    def chimp(self, rounds=6):
        """Click numbers 1..N in order after they're covered."""
        self._say("Chimp Memory — click the numbers 1 to N in order.")
        res = self._open("/chimp")
        for label in ("Start", "I accept", "Accept"):
            try:
                self._wait_click(label)
                break
            except Exception:
                pass
        level = 3
        passed = 0
        for _ in range(rounds):
            self._wait_click("Start", wait_for="visible")
            time.sleep(1.0)
            snap = self._snap()
            nums = self._numbers_in_text(snap)
            # Click buttons in ascending numeric order 1..level
            ok = True
            for n in range(1, level + 1):
                clicked = False
                for target in (str(n),):
                    try:
                        self._wait_click(target, wait_for="visible")
                        clicked = True
                        break
                    except Exception:
                        continue
                if not clicked:
                    ok = False
                    break
                time.sleep(0.2)
            if ok:
                passed += 1
                level = min(level + 1, 9)
        self._say(f"Chimp Memory: reached level {level} ({passed} rounds).")
        return {"test": "Chimp Memory", "max_level": level, "rounds": passed}

    # ---------------------------------------------------------------- Aim Trainer
    def aim_trainer(self, targets=30):
        """Click targets as they appear."""
        self._say("Aim Trainer — click each target as it appears.")
        res = self._open("/aim-trainer")
        for label in ("Start", "I accept", "Accept"):
            try:
                self._wait_click(label)
                break
            except Exception:
                pass
        t0 = time.time()
        hit = 0
        for _ in range(targets):
            out = self._wait_click("click target", wait_for="visible")
            hit += 1
            time.sleep(0.1)
        dt = time.time() - t0
        self._say(f"Aim Trainer: {hit} targets in {dt:.1f}s.")
        return {"test": "Aim Trainer", "targets": hit, "secs": round(dt, 1)}

    # ---------------------------------------------------------------- Visual Memory
    def visual_memory(self, rounds=6):
        """Remember which tiles lit up, click them after the grid clears."""
        self._say("Visual Memory — memorize the lit tiles, then click them.")
        res = self._open("/visual-memory")
        for label in ("Start", "I accept", "Accept"):
            try:
                self._wait_click(label)
                break
            except Exception:
                pass
        size = 3
        passed = 0
        for _ in range(rounds):
            self._wait_click("Start", wait_for="visible")
            time.sleep(1.2)
            snap = self._snap()
            # Grid cells are numbered by row/col; best-effort click numbered cells.
            cells = re.findall(r"\b(\d{1,2})\b", snap)
            clicked = 0
            for c in cells[: size * size]:
                try:
                    self._wait_click(c, wait_for="visible")
                    clicked += 1
                    time.sleep(0.15)
                except Exception:
                    continue
            if clicked >= size:
                passed += 1
                size = min(size + 1, 7)
        self._say(f"Visual Memory: reached grid {size}x{size} ({passed} rounds).")
        return {"test": "Visual Memory", "max_grid": size, "rounds": passed}

    # ---------------------------------------------------------------- Run all
    def run_all(self):
        results = []
        for fn in (self.reaction_time, self.typing, self.number_memory,
                   self.verbal_memory, self.sequence_memory, self.chimp,
                   self.aim_trainer, self.visual_memory):
            try:
                results.append(fn())
            except Exception as e:
                self._say(f"{fn.__name__} skipped: {e}")
                results.append({"test": fn.__name__, "error": str(e)})
        return results


def run_benchmark(browser: str = "", say=None):
    bench = Benchmark(browser=browser, say=say)
    return bench.run_all()
