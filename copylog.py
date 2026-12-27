"""What the CW decoder copied, and whether we are sending: small files in the
recordings folder, so that programs which do not otherwise know of each other
(the decoder, the rig page, the Matrix bridge, `ic705.py cw`) can tell.

copy.jsonl    one JSON object a line, written by decoder.py, read by the rig page
              (web.py) and the Matrix bridge (matrix.py). A
              message being copied is written again, whole, as it grows: the
              last line with its `id` is the one that counts.
decoder.json  what the decoder is doing, written by decoder.py every few seconds
sending.json  written by `ic705.py cw` while it sends, and when it is done: what it sends
identified.json  written by `ic705.py cw` when it has sent our call sign on the air: when

Nothing is written if there is no recordings folder, and a failure to write
never stops what the caller was doing.
"""
import difflib
import json
import os
import re
import time
from pathlib import Path

KEEP = 200              # messages kept when the file is trimmed
TRIM_AT = 500_000       # bytes


def folder():
    return Path(os.environ.get("IC705_RECORDINGS") or Path(__file__).resolve().parent / "recordings")


def path():
    return folder() / "copy.jsonl"


def replace(target, text):
    """Write the whole file so that a reader sees the old one or the new one."""
    temp = target.with_name(f".{target.name}.{os.getpid()}")
    temp.write_text(text)
    temp.replace(target)


def add(**entry):
    if not folder().is_dir():
        return
    try:
        with open(path(), "a") as f:
            f.write(json.dumps(entry) + "\n")
            size = f.tell()
        if size > TRIM_AT:
            replace(path(), "".join(json.dumps(e) + "\n" for e in read(KEEP)))
    except OSError:
        pass


def read(limit=KEEP, empty=False):
    """The newest messages, oldest first: {id, t, kind, freq, text, done}. With
    `empty`, also the signals of which nothing was copied. One of our own that
    `ic705.py cw` sent has, once done, also `sent`: what was really sent; and if
    the copy differs, `wrong`: which characters of `sent` were not copied."""
    try:
        lines = path().read_text(errors="replace").splitlines()
    except OSError:
        return []
    found = {}
    for line in lines:
        try:
            entry = json.loads(line)
            found[entry["id"]] = entry
        except (ValueError, KeyError, TypeError):
            continue                # a line only half written
    return [e for e in found.values() if empty or e.get("text") or e.get("sent") or not e.get("done")][-limit:]


def tell(what, ok, text):
    """The decoder's status: "ok", or why nothing is copied ("mode", "decoder", "off")."""
    if not folder().is_dir():
        return
    try:
        replace(folder() / "decoder.json", json.dumps({"t": time.time(), "what": what, "ok": ok, "text": text}) + "\n")
    except OSError:
        pass


def status():
    """What the decoder last told, or "gone" if it has not for a while."""
    try:
        s = json.loads((folder() / "decoder.json").read_text())
        if time.time() - s["t"] < 30:
            return {"what": s["what"], "ok": s["ok"], "text": s["text"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {"what": "gone", "ok": False, "text": "The decoder (decoder.py) is not running, so nothing is copied."}


def failed(text):
    """serve.py is stopping because of this error; the Matrix bridge tells the room after the restart."""
    try:
        replace(folder() / "failed.json", json.dumps({"t": time.time(), "text": text}) + "\n")
    except OSError:
        pass


def failure():
    """The error the last run stopped with, once; None if there was none. The same one again within
    an hour is not news: a part that cannot start fails every few seconds."""
    try:
        f = json.loads((folder() / "failed.json").read_text())
        text, t, told = f["text"], f["t"], f.get("told", False)
        if told or time.time() - t > 600:
            return None
        replace(folder() / "failed.json", json.dumps({**f, "told": True}) + "\n")
        try:
            before = json.loads((folder() / "failed-told.json").read_text())
            if before["text"] == text and time.time() - before["t"] < 3600:
                return None
        except (OSError, ValueError, KeyError, TypeError):
            pass
        replace(folder() / "failed-told.json", json.dumps({"t": time.time(), "text": text}) + "\n")
        return text
    except (OSError, ValueError, KeyError, TypeError):
        return None


def misses(sent, text):
    """Which characters of what was sent are not in the copy of it, as positions in `sent`;
    None if the copy is right. Spaces do not count: the decoder loses and adds them. Nor do
    prosigns such as <BK>: the decoder has no sign for them, and writes something else."""
    plain = lambda s: s.upper().replace("<BT>", "=").replace("<AR>", "+")
    heard = "".join(plain(text).split())
    if re.fullmatch("".join(".{0,5}" if p.startswith("<") else re.escape(p)
                            for p in re.findall(r"<[A-Z]+>|\S", sent.upper())), heard):
        return None
    skip = {i for m in re.finditer(r"<[A-Z]+>", sent) for i in range(*m.span())}
    at = [i for i, ch in enumerate(sent) if not ch.isspace() and i not in skip]
    a, b = [sent[i].upper() for i in at], [ch for ch in plain(text) if not ch.isspace()]
    if a == b:
        return None
    good = {m.a + k for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks() for k in range(m.size)}
    return [i for n, i in enumerate(at) if n not in good]


def sending(how, seconds, text="", started=None, complete=False):
    """We send this text now ("tx" or "sidetone"), for at most this long; 0 seconds: we are done,
    and `complete` says whether all of it was sent. Returns when it started, which names it."""
    started = started or time.time()
    if not folder().is_dir():
        return started
    try:
        replace(folder() / "sending.json", json.dumps({"how": how, "until": time.time() + seconds, "text": text,
                                                       "started": started, "complete": complete}) + "\n")
    except OSError:
        pass
    return started


def identified(now=False):
    """When `ic705.py cw` last sent our call sign on the air, or 0; with `now`, note that it just did."""
    target = folder() / "identified.json"
    try:
        if now and folder().is_dir():
            replace(target, json.dumps({"t": time.time()}) + "\n")
        return float(json.loads(target.read_text())["t"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def last_sending():
    """What `sending` last told, {how, until, text, started, complete}, or None."""
    try:
        s = json.loads((folder() / "sending.json").read_text())
        return s if s["how"] and s["started"] and s["until"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def sending_now():
    """"tx" or "sidetone" while `ic705.py cw` sends, otherwise None."""
    try:
        now = json.loads((folder() / "sending.json").read_text())
        return now["how"] if time.time() < now["until"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None
