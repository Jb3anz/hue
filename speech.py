"""Shared streaming text chunker + speech sanitizer for H.U.E.

Merges tiny sentences so Chatterbox Nano runs near RTF ~0.60 instead of ~0.97,
keeps prosody steadier across sentences, and never splits on abbreviations like
H.U.E., Mr., Dr., e.g., 3.14, or ellipses.
"""
import re

# Abbreviations where a trailing period does NOT end a sentence
_ABBREV = re.compile(
    r"(?:\b(?:mr|mrs|ms|dr|prof|sr|jr|st|vs|etc|e\.g|i\.e|a\.m|p\.m|no|fig|approx|inc|ltd)|"
    r"\b(?:[a-z]\.){2,}[a-z]?)$",
    re.IGNORECASE,
)

_URL = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_KEEP_TAGS = {"[laugh]", "[chuckle]", "[sigh]", "[gasp]", "[cough]"}
_OTHER_BRACKET = re.compile(r"\[[^\]]+\]")
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*(?:[-*+•]|\d{1,2}[.)])\s+")
_HR = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_TABLE_SEP = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{0,}:?\s*\|?\s*$")


def _lines_to_prose(text: str) -> str:
    """Turn markdown headings / bullets / tables / rules into spoken sentences with natural pauses."""
    out = []
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        s = line.strip()
        if not s:
            out.append("")
            continue
        if _HR.match(s) or _TABLE_SEP.match(s):
            continue
        hm = _HEADING.match(line)
        if hm:
            h = hm.group(1).strip().strip("#").strip()
            if h:
                if not h.endswith((".", "!", "?", ":", ";", ",")):
                    h += "."
                out.append(h)
            continue
        if s.startswith("|") and s.endswith("|") and s.count("|") >= 2:
            cells = [c.strip() for c in s.strip("|").split("|") if c.strip() and not re.fullmatch(r":?-{2,}:?", c.strip())]
            if cells:
                row = ", ".join(cells)
                out.append(row if row.endswith((".", "!", "?")) else row + ".")
            continue
        bm = _BULLET.match(line)
        if bm:
            item = line[bm.end():].strip()
            if item:
                if not item.endswith((".", "!", "?", ":", ";", ",")):
                    item += "."
                out.append(item)
            continue
        out.append(s)
    return "\n".join(out)


def clean_for_speech(text: str) -> str:
    """Turn LLM text into smooth, natural spoken text while keeping Nano tags."""
    if not text:
        return ""
    text = _CODE_BLOCK.sub(" code block ", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub("link", text)
    # Markdown structure -> clean spoken sentences (headings/bullets/tables become pauses, not symbols)
    text = _lines_to_prose(text)
    text = text.replace("|", ", ")

    # Protect supported paralinguistic tags before stripping brackets/markdown
    saved = {}
    for i, tag in enumerate(_KEEP_TAGS):
        token = f"\x00HUETAG{i}\x00"
        text = re.sub(re.escape(tag), token, text, flags=re.IGNORECASE)
        saved[token] = tag
    text = _OTHER_BRACKET.sub("", text)

    # Strip markdown formatting & awkward symbols
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = text.replace("*", "").replace("#", "")
    text = text.replace("—", ", ").replace("–", ", ").replace("…", ", ")
    text = text.replace("...", ", ")
    text = text.replace(";", ",")
    text = text.replace("H.U.E.", "Hue").replace("H.U.E", "Hue")
    text = re.sub(r"\s+", " ", text).strip()

    for token, tag in saved.items():
        text = text.replace(token, tag)

    return text.strip()


def split_for_speech(text: str, max_chars: int = 220) -> list[str]:
    """Clean long text and split it into <= max_chars spoken chunks WITHOUT dropping any words.

    Used for read-aloud of full research reports / documents / messages (no LLM, no token cap).
    """
    cleaned = clean_for_speech(text)
    if not cleaned:
        return []
    max_chars = max(60, int(max_chars))
    if len(cleaned) <= max_chars:
        return [cleaned]

    chunks: list[str] = []
    buf = cleaned
    while len(buf) > max_chars:
        cut = _find_split(buf, max(20, max_chars // 3), max_chars)
        if cut == -1:
            cut = -1
            for sep in (", ", ": ", " - ", " "):
                idx = buf.rfind(sep, 0, max_chars + 1)
                if idx > 0:
                    cut = idx + len(sep)
                    break
            if cut <= 0:
                cut = max_chars
        chunk = buf[:cut].strip()
        if chunk:
            chunks.append(chunk)
        buf = buf[cut:].lstrip()
    tail = buf.strip()
    if tail:
        if chunks and len(tail) < 25 and len(chunks[-1]) + len(tail) + 1 <= int(max_chars * 1.25):
            chunks[-1] = chunks[-1] + " " + tail
        else:
            chunks.append(tail)
    return chunks


def _is_real_boundary(text: str, pos: int) -> bool:
    """Return True if punctuation at `pos` (. ! ?) truly ends a sentence."""
    ch = text[pos]
    # Ignore decimals like 3.14 or ellipses
    if ch == ".":
        if pos > 0 and pos + 1 < len(text) and text[pos - 1].isdigit() and text[pos + 1].isdigit():
            return False
        if pos + 1 < len(text) and text[pos + 1] == ".":
            return False
        if pos > 0 and text[pos - 1] == ".":
            return False
        before = text[:pos].rstrip()
        # Check trailing abbreviation before the dot
        if _ABBREV.search(before + "."):
            return False
        # Single-letter initial like "J." or "A."
        m = re.search(r"\b([A-Za-z])$", before)
        if m and m.group(1) not in ("I", "a"):
            return False
    return True


def _find_split(buf: str, min_chars: int, max_chars: int) -> int:
    """Find best cut index in `buf`, or -1 if we should wait for more text."""
    n = len(buf)
    if n < min_chars:
        return -1

    # Prefer the latest sentence boundary inside [min_chars, max_chars]
    best = -1
    for i, ch in enumerate(buf):
        if i >= max_chars:
            break
        if ch in ".!?" and i + 1 < n and buf[i + 1].isspace():
            if _is_real_boundary(buf, i) and i + 1 >= min_chars:
                best = i + 1
    if best != -1:
        return best

    # If a sentence runs very long, split cleanly at a natural clause break
    if n >= max_chars:
        for sep in (", ", ": ", " - "):
            idx = buf.rfind(sep, min_chars // 2, max_chars)
            if idx != -1:
                return idx + len(sep)
        idx = buf.rfind(" ", min_chars // 2, max_chars)
        if idx != -1:
            return idx + 1
    return -1


class StreamChunker:
    """Accumulates streamed LLM tokens into fluent TTS chunks.

    - First chunk flushes early (~38 chars) for snappy time-to-first-audio.
    - Following chunks merge up to ~65-165 chars so Chatterbox runs faster
      than real time (~RTF 0.60) with steady, connected prosody.
    """

    def __init__(self, first_min: int = 38, next_min: int = 68, max_chars: int = 175):
        self.first_min = first_min
        self.next_min = next_min
        self.max_chars = max_chars
        self.buf = ""
        self.emitted = 0

    def push(self, piece: str) -> list[str]:
        self.buf += piece
        out = []
        while True:
            min_c = self.first_min if self.emitted == 0 else self.next_min
            cut = _find_split(self.buf, min_c, self.max_chars)
            if cut == -1:
                break
            chunk = self.buf[:cut].strip()
            self.buf = self.buf[cut:].lstrip()
            if chunk:
                out.append(chunk)
                self.emitted += 1
        return out

    def flush(self) -> list[str]:
        chunk = self.buf.strip()
        self.buf = ""
        if chunk:
            self.emitted += 1
            return [chunk]
        return []
