"""One contact of the archive (qso.py) as a page to give to a friend: a single
HTML file with the recording in it, as Opus, and the conversation, which appears
letter by letter as it is heard. It needs nothing from the harness or the net.

`ic705.py qso export ID` makes it. When each letter was sent is read from the
recording itself: the keying is measured, read as Morse, and laid beside the
transcript. What cannot be read (a weak signal) is timed by the length of its Morse.
ffmpeg makes the Opus.
"""
import array
import difflib
import html
import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import wave
from pathlib import Path

import procedure
import qso

HERE = Path(__file__).resolve().parent
RATE = qso.RATE
STEP = RATE // 100                  # the loudness is measured every hundredth of a second
BRACKETS = re.compile(r"<(AR|AS|BK|BT|HH|KN|SK)>")


class ShareError(Exception):
    pass


def morse():
    import ic705
    return {**ic705.MORSE, **{sign.strip("<>"): code for sign, code in procedure.PROSIGNS.items()}, "AR": ".-.-.", "BT": "-...-"}


# -- when each letter was sent ---------------------------------------------------

def samples_of(path):
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
            raise ShareError("its audio is not as the archive makes it")
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
        return a


def keying(samples):
    """When the key was down: [(from, to)] in hundredths of a second."""
    loud = [sum(map(abs, samples[i:i + STEP])) / STEP for i in range(0, len(samples) - STEP + 1, STEP)]
    loud = [sum(x) / 3 for x in zip(loud, loud[1:] + [0], loud[2:] + [0, 0])]
    if not loud:
        return []
    floor = sorted(loud)[len(loud) // 5] or 1
    runs, began, limit = [], None, 0
    for i, x in enumerate(loud + [0]):
        if i % 100 == 0:                    # the two sides are not equally loud
            near = sorted(loud[max(0, i - 200):i + 300]) or [0]
            limit = max(near[int(len(near) * 0.95)] * 0.35, floor * 3)
        if x > limit and began is None:
            began = i
        elif x <= limit and began is not None:
            if i - began >= 2:
                runs.append((began, i))
            began = None
    return runs


def letters(runs):
    """The Morse in it: [(letter or None, when it began)]. A prosign counts as its letters."""
    import ic705
    names = {**{code: sign.strip("<>") for sign, code in procedure.PROSIGNS.items()}, **{code: ch for ch, code in ic705.MORSE.items()}}
    found, code, began = [], "", 0
    for n, (a, b) in enumerate(runs):
        near = sorted(y - x for x, y in runs[max(0, n - 15):n + 16] if abs(x - a) < 1500)
        short, long = near[len(near) // 10], near[-1 - len(near) // 10]
        dot = short if long > 1.8 * short or short < 14 else short / 3
        began = began if code else a
        code += "." if b - a < 2 * dot else "-"
        gap = runs[n + 1][0] - b if n + 1 < len(runs) else 1e9
        if gap > 2 * dot:
            name = names.get(code)
            found += [(ch, (began + (b - began) * i / len(name)) / 100) for i, ch in enumerate(name)] if name else [(None, began / 100)]
            code = ""
    return found


def lengths(text):
    """How long each character of a text takes, in dots, with the gap after it. `text` is as it is transcribed."""
    codes, out, at = morse(), [], 0
    units = lambda code: sum(3 if x == "-" else 1 for x in code) + len(code) - 1 + 3
    for part in BRACKETS.finditer(text):
        out += [units(codes.get(ch, "")) if ch in codes else 4 for ch in text[at:part.start()]]
        out += [units(codes[part.group(1)]) / 2] * 2
        at = part.end()
    out += [units(codes[ch]) if ch in codes else 0 if ch == "~" else 4 for ch in text[at:]]
    return out


def timed(messages, heard, seconds):
    """For each message, when each of its characters began (prosigns without their brackets) and, last, when it ended."""
    texts = [BRACKETS.sub(r"\1", m["text"]) for m in messages]
    dots = [lengths(m["text"]) for m in messages]
    starts = []                             # where the archive says it began; it is not exact
    for m in messages:
        starts.append(max(m["at"] if m["at"] is not None else 0, starts[-1] if starts else 0))
    known, used = [], 0                     # for each message {character: when}, from the recording
    for n, text in enumerate(texts):
        until = starts[n + 1] + 8 if n + 1 < len(starts) else seconds
        near = [i for i in range(used, len(heard)) if starts[n] - 8 <= heard[i][1] <= until]
        at = [i for i, ch in enumerate(text) if not ch.isspace()]
        match = difflib.SequenceMatcher(None, [text[i].upper() for i in at], [heard[i][0] for i in near], autojunk=False)
        blocks = [m for m in match.get_matching_blocks() if m.size and m.size >= min(3, len(at))]
        # a few letters at either end, much further off than their place in the text, are from another message
        when = lambda b, k: heard[near[b.b + k]][1]
        late = lambda x, y: when(y, 0) - when(x, x.size - 1) > 2 + 3 * 0.08 * sum(dots[n][at[x.a + x.size - 1]:at[y.a]])
        while len(blocks) > 1 and blocks[-1].size < 5 and late(blocks[-2], blocks[-1]):
            blocks.pop()
        while len(blocks) > 1 and blocks[0].size < 5 and late(blocks[0], blocks[1]):
            blocks.pop(0)
        found = {at[b.a + k]: when(b, k) for b in blocks for k in range(b.size)}
        used = near[blocks[-1].b + blocks[-1].size - 1] + 1 if blocks else used
        known.append(found)
    paces = []
    for found, d in zip(known, dots):
        a, b = (min(found), max(found)) if found else (0, 0)
        paces.append((found[b] - found[a]) / sum(d[a:b]) if b - a >= 3 else None)
    usual = statistics.median([p for p in paces if p] or [1.2 / 18])
    out, before = [], 0.0
    for n, (text, d, found) in enumerate(zip(texts, dots, known)):
        pace = paces[n] or usual
        after = next((min(k.values()) for k in known[n + 1:] if k), seconds)
        marks = dict(found)
        if marks:
            first, last = min(marks), max(marks)
            marks[0] = marks.get(0, max(before, marks[first] - pace * sum(d[:first])))
        else:
            last = 0
            marks[0] = min(max(before, starts[n]), after)
        marks[len(text)] = max(marks[last], min(after, marks[last] + pace * sum(d[last:])))
        when, points = [], sorted(marks.items())
        for (a, ta), (b, tb) in zip(points, points[1:]):
            total, so_far = sum(d[a:b]) or 1, 0
            for i in range(a, b):
                when.append(round(ta + (tb - ta) * so_far / total, 2))
                so_far += d[i]
        before = marks[len(text)]
        out.append([*when, round(before, 2)])
    return out


# -- the page ----------------------------------------------------------------------

def without_echo(messages):
    """The messages as they were sent: {kind, text, id, at}. Of ours, what was really sent. The decoder used to give the end of our own
    sending, or all of it, to the station that answered: where a message begins with ours before it, and
    ours was not copied, that is left out."""
    out, ours = [], None
    for m in messages:
        text = qso.words(m).upper()
        if m["kind"] == "rx" and ours:
            at = [i for i, ch in enumerate(text) if not ch.isspace()]
            squashed, sent = "".join(text[i] for i in at), re.sub(r"[\s<>]", "", ours)
            like = lambda n: difflib.SequenceMatcher(None, squashed[:n], sent, autojunk=False).ratio()
            best = max(range(max(1, len(sent) - 3), len(sent) + 2), key=like)
            if like(best) >= 0.8:
                text = text[at[best]:].strip() if best < len(at) else ""
        ours = None
        if m["kind"] == "tx" and m.get("sent") and len(m.get("wrong") or []) * 2 > len(m["sent"].replace(" ", "")):
            ours = m["sent"].upper()
        if text:
            out.append({"kind": m["kind"], "text": text, "id": m["id"], "at": m.get("at")})
    return out


def opus(samples):
    """The recording as Opus in WebM, made loud enough: the radio's audio is quiet."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ShareError("ffmpeg is needed to make the Opus audio, and it is not installed here (it is not in the container either: "
                         "run this from the checkout)")
    peaks = sorted(max(map(abs, samples[i:i + STEP])) for i in range(0, len(samples) - STEP + 1, STEP)) or [1]
    gain = min(30.0, 16000 / max(1, peaks[int(len(peaks) * 0.99)]))
    loud = array.array("h", [max(-32768, min(32767, int(s * gain))) for s in samples])
    # not the caller's library path: one made for other programs keeps ffmpeg from starting
    env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "audio.webm")
        p = subprocess.run([ffmpeg, "-v", "error", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "-", "-map_metadata", "-1",
                            "-c:a", "libopus", "-b:a", "16k", target], input=loud.tobytes(), capture_output=True, env=env)
        if p.returncode:
            raise ShareError("ffmpeg could not make the Opus audio: " + p.stderr.decode(errors="replace").strip()[-300:])
        return Path(target).read_bytes()


def codes():
    """The parts of reference.json that say what prosigns and Q codes mean."""
    blocks = []

    def walk(page):
        blocks.extend({k: b[k] for k in ("title", "columns", "rows") if k in b} for b in page.get("blocks", [])
                      if b.get("title") == "Prosigns" or (b.get("columns") or [""])[0] == "Code")
        for p in page.get("pages", []):
            walk(p)
    walk(json.loads((HERE / "reference.json").read_text()))
    return {"blocks": blocks}


def page(q):
    """The whole page for this contact, and {seconds, audio_bytes, messages, timed}: `timed` is how much of the text was found in the recording."""
    import base64
    path = qso.audio_path(q["id"])
    if not path:
        raise ShareError("no audio was recorded of it")
    samples = samples_of(path)
    seconds, heard, messages = len(samples) / RATE, letters(keying(samples)), without_echo(q["messages"])
    times = timed(messages, heard, seconds)
    about = qso.shown(q, messages=False)
    sound = opus(samples)
    data = {**{k: about[k] for k in ("title", "summary", "call", "name", "qth", "rst_sent", "rst_received", "rig", "my_call", "freq", "mode", "start", "end")},
            "written": about["described"] and "summary" not in about["edited"], "codes": codes(), "morse": morse(),
            "messages": [{"kind": m["kind"], "text": m["text"], "id": m["id"], "times": t} for m, t in zip(messages, times)]}
    safe = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("\u2028", " ").replace("\u2029", " ")
    # the parts are put in by one pass, so that nothing in them is taken for a place to fill
    parts = {"title": html.escape(data["title"]), "data": safe, "audio": base64.b64encode(sound).decode()}
    text = re.sub(r"\{\{(title|data|audio)\}\}", lambda m: parts[m.group(1)], qso.page("share.html"))
    count = lambda t: sum(not ch.isspace() for ch in t)
    read = sum(b.size for b in difflib.SequenceMatcher(None, "".join(re.sub(r"[\s<>]", "", m["text"]) for m in messages),
                                                       "".join(ch or "\0" for ch, _ in heard), autojunk=False).get_matching_blocks())
    return text, {"seconds": round(seconds, 1), "audio_bytes": len(sound), "messages": len(messages),
                  "timed": round(read / max(1, sum(count(m["text"]) for m in messages)), 2)}


def export(q, target=None):
    """Write the page: to `target`, or into the contact's folder. Returns what there is to say of it."""
    text, about = page(q)
    target = Path(target) if target else qso.folder() / q["id"] / "share.html"
    try:
        target.write_text(text, encoding="utf-8")
    except OSError as e:
        raise ShareError(f"could not write {target}: {e.strerror}") from None
    return {"id": q["id"], "file": str(target.resolve()), "bytes": target.stat().st_size, **about}
