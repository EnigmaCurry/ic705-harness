"""Operating procedure for the CW we send: how a message ends, which words are
prosigns, and when to identify. `ic705.py cw` applies it, so it holds for
everything that sends (the command line, the rig page, the Matrix bridge).

A message that does not hand over gets an ending: K after our own call sign,
BK after anything else. `_` at the end means more is to come: nothing is added.
BK, KN and SK, as words, are sent as prosigns: one character, no gap between
the letters. So is AR at the very end; before that it is letters, as in Arkansas. Any prosign can be written <LIKE THIS>: <AR>, <AS>, <BT>, <HH>.
"""
import re
import time

import copylog

PROSIGNS = {"<BK>": "-...-.-", "<KN>": "-.--.", "<SK>": "...-.-", "<AS>": ".-...", "<HH>": "........"}
SAME = {"<AR>": "+", "<BT>": "="}           # prosigns that are also a character of the keyer's
# Written as plain words they are prosigns too. Not AS, a word, and AR only at the very end: before that it is Arkansas.
WORDS = {"BK": "<BK>", "KN": "<KN>", "SK": "<SK>"}
# What a message can end with and need nothing more. (Neither does one that ends with a question mark.)
ENDINGS = {"K", "CL", "+", "R~", "73", "TU", "EE", "QRL", "QRZ", "<BK>", "<KN>", "<SK>", "<AS>"}
IDENTIFY = 600                              # seconds: the call sign at least this often


def has_call(text, call):
    """Is our call sign in it, alone or as in W1AW/P?"""
    return bool(call) and any(call in (word, *word.split("/")) for word in text.split())


def prepare(text, call="", auto_end=True):
    """The text as it will be sent, with prosigns as <BK>, and the ending that was added to it or None."""
    text = " ".join(text.upper().split())
    more = text.endswith("_")
    words = [SAME.get(w) or WORDS.get(w, w) for w in text.removesuffix("_").split()]
    if words and not more and words[-1] == "AR":
        words[-1] = SAME["<AR>"]
    if not words or more or not auto_end:
        return " ".join(words), None
    last = words[-1]
    if last in ENDINGS or last.endswith("?") or words[-2:] in (["E", "E"], ["R", "R"]):
        return " ".join(words), None
    added = "K" if has_call(last, call) else "<BK>"
    return " ".join([*words, added]), added


def blanks(text):
    """The words in <angle brackets> that are not prosigns: something to fill in."""
    return [b for b in re.findall(r"<[^<>]*>|[<>]", text) if b.upper() not in PROSIGNS and b.upper() not in SAME]


def last_identified(call):
    """When we last sent our call sign on the air, or 0. From what `ic705.py cw` noted,
    and from the copy of our own signal, which also has what was sent with a key."""
    heard = [e.get("t", 0) for e in copylog.read()
             if e.get("kind") == "tx" and call in (e.get("sent") or e.get("text", "")).replace(" ", "")]
    return max([copylog.identified(), *heard])


def warning(text, call):
    """What to tell the operator about identifying, or None. `text` is as `prepare` returns it."""
    if not call or has_call(text, call) or text == "QRL?":
        return None
    if "<SK>" in text.split():
        return f"This ends the contact without your call sign ({call})."
    if time.time() - last_identified(call) > IDENTIFY:
        return f"Your call sign ({call}) has not been sent in the last {IDENTIFY // 60} minutes."
    return None
