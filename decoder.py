#!/usr/bin/env python3
"""Copies the CW the radio hears into the copy log (copylog.py).

It runs a decoder (code-smore, or any program that prints the text it copies),
keeps only what came while there was a signal and the radio was in CW, tells
our own sending from a station heard, and writes it to `copy.jsonl` in the
recordings folder. The rig page shows that log and the Matrix bridge posts it;
each works without the other. This program only listens: it never transmits.

Settings are in [decoder] of ic705.toml.
"""
import argparse
import collections
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import copylog

IC705 = str(Path(__file__).resolve().parent / "ic705.py")
DEFAULTS = {
    "command": "code-smore receive --device pipewire --wpm 20 --tone 600 --threshold 0.03 --text",
                            # prints the text it copies, one line at a time ("" for none)
    "stdin": False,         # feed it the radio's audio (`ic705.py stream --wav`) on standard input
    "quiet_seconds": 3.0,   # the signal counts as over after this long without it
    "settle_seconds": 8.0,  # then wait this long for the decoder, which runs behind, to finish
    "lag": 5.0,             # copy that arrives this long after our own sending ended is still ours
    "cw_only": True,        # copy only while the radio is in CW or CW-R: voices decode as nonsense
    "signal_gate": True,    # keep only copy that came while there was a signal over the noise
    "gate_db": 6.0,         # how far over the noise counts as a signal
    "gate_tone": 0.5,       # and how much of the sound must be at one pitch, as CW is and static is not (0: any sound counts)
    "gate_seconds": 8.0,    # copy counts if a signal was heard this recently (the decoder lags)
}


def clean_copy(line):
    """A line from the decoder as text for the room: code-smore prints `[time] > TEXT`."""
    line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
    m = re.match(r"^\[[^\]]*\]\s*>\s?(.*)$", line)
    return (m.group(1) if m else line).strip()


class Decoder:
    def __init__(self, cfg, ic705=None):
        self.cfg = {**DEFAULTS, **cfg}
        self.ic705 = ic705 or [IC705]
        self.copied = queue.Queue()     # lines from the decoder
        self.procs = []
        self.settled = self.guess = ""  # what the decoder has settled on in this run, and all of it with its latest guess
        self.guess_heard = []           # when each character of that guess was heard
        self.spans = []                 # our own sendings: ["tx" or "sidetone", when it began, when it ended]
        self.ours_heard = False         # its signal was in the audio, so there is copy of it to come
        self.ours_copied = False        # some of that copy has arrived
        self.sendings = {}              # what `ic705.py cw` sent, not yet in a finished message: {started: {how, text, complete, seen, going, over}}
        self.taken = 0                  # when the newest that is in a finished message started
        self.tuned_cache = (-1e9, None)
        self.last_signal = -1e9         # when the audio last had a signal in it
        self.signal_began = -1e9        # when that signal began: after a second without one
        self.signals = collections.deque(maxlen=600)    # when there was one, to half a second
        self.listening = False          # the signal detector is running
        self.paused = None              # the radio's mode, while it is not CW and so nothing is copied
        self.paused_said = None         # the same, once it has lasted a moment
        self.resumed = -1e9             # when copying last started again
        self.trouble = None             # why the decoder does not run
        self.running_since = None
        self.last_id = 0                # the newest message
        self.stopping = threading.Event()

    def run_ic705(self, *args, timeout=60):
        p = subprocess.run([*self.ic705, *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()

    # -- receive ----------------------------------------------------------

    def decoder_env(self):
        """The decoder's environment: PipeWire pointed at the radio (so a decoder that opens the ALSA
        device "pipewire" hears the radio, not the default microphone), and the user's own bin
        directories on PATH, which a systemd service does not have."""
        env = dict(os.environ)
        home = os.path.expanduser("~")
        env["PATH"] = os.pathsep.join([env.get("PATH", ""), f"{home}/bin", f"{home}/.local/bin", f"{home}/.cargo/bin"])
        try:
            import audio
            import ic705
            env.setdefault("PIPEWIRE_NODE", audio.node("source", ic705.load_config()))
        except (SystemExit, OSError):
            return None                 # the radio's sound card is not there
        return env

    def run_decoder(self):
        """One run of the decoder, to its end. Returns why it could not start, or its exit code."""
        env = self.decoder_env()
        if env is None:
            return "the radio's audio is not there"
        cmd = shlex.split(self.cfg["command"])
        program = shutil.which(cmd[0], path=env["PATH"])
        if not program:
            return f"{cmd[0]} is not installed"
        if os.path.basename(program) == "code-smore" and "receive" in cmd and "--json" not in cmd:
            cmd = [a for a in cmd if a != "--text"] + ["--json"]       # says when each character was heard
        feed = None
        if self.cfg["stdin"]:
            feed = subprocess.Popen([*self.ic705, "stream", "--wav"], stdout=subprocess.PIPE)
        dec = subprocess.Popen([program, *cmd[1:]], stdin=feed.stdout if feed else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, text=True, bufsize=1, errors="replace", env=env)
        self.procs = [p for p in (feed, dec) if p]
        if feed:
            feed.stdout.close()
        self.settled, self.guess, self.guess_heard = "", "", []
        self.copied.put({"tail": []})
        for line in dec.stdout:
            pieces, tail = self.pieces(line), self.tail(line)
            if tail is not None:
                self.copied.put({"pieces": pieces if self.counts(pieces) else [], "tail": tail})
            elif self.counts(pieces):
                self.copied.put(pieces)
        code = dec.wait()
        if feed:
            feed.terminate()
        return f"the decoder stopped (exit {code})"

    def counts(self, pieces):
        """Is this copy to be kept?"""
        if not pieces:
            return False
        heard = pieces[0][1]
        if self.paused or (time.monotonic() - self.resumed < self.cfg["lag"] if heard is None else heard < self.resumed):
            return False                # not CW, or (the decoder runs behind) heard before it was CW again
        if self.cfg["signal_gate"] and not self.signal_near(heard):
            print(f"dropped, no signal: {''.join(text for text, _ in pieces)}", flush=True)     # a decoder makes letters out of noise
            return False
        return True

    def tail(self, line):
        """The decoder's guess at what it has not settled on yet, as [(character, about when it was heard)].
        code-smore settles its copy in steps of a few seconds, and in between prints a "preview" twice a
        second: everything so far, with a guess at the newest characters, which may still change.
        None if this line does not change it."""
        try:
            said = json.loads(line) if line.startswith("{") else {}
            if "preview" in said:
                self.guess = str(said["preview"])
            elif said.get("committed"):
                self.settled += said["committed"]
            else:
                return None
        except (ValueError, KeyError, TypeError):
            return None
        if not self.guess:
            return None                 # it prints no previews
        now, n = time.monotonic(), len(self.settled)
        self.guess_heard = self.guess_heard[:len(self.guess)]
        self.guess_heard += [now - 0.7] * (len(self.guess) - len(self.guess_heard))
        if self.paused or not self.guess.startswith(self.settled):
            return []
        signals = [self.last_signal, *self.signals]
        return [(ch, at) for ch, at in zip(self.guess[n:], self.guess_heard[n:]) if at >= self.resumed
                and (not self.cfg["signal_gate"] or any(abs(t - at) <= 1.5 for t in signals))]

    def pieces(self, line):
        """What a line from the decoder copies: [(text, when it was heard, or None if it does not say)]."""
        if not isinstance(line, str):
            return line
        if line.startswith("{"):
            try:
                said, now = json.loads(line), time.monotonic()
                if "tokens" in said:
                    return [(str(text), now - (said["now"] - at)) for text, at in said["tokens"]]
                return [(said["committed"], None)] if said.get("committed") else []
            except (ValueError, KeyError, TypeError):
                return []
        text = clean_copy(line)
        return [(text, None)] if text else []

    def signal_near(self, heard):
        """Was there a signal when this was heard (or, if it does not say when, lately)?"""
        gate = self.cfg["gate_seconds"]
        if heard is None:
            return time.monotonic() - self.last_signal <= gate
        return abs(self.last_signal - heard) <= gate or any(abs(t - heard) <= gate for t in list(self.signals))

    def decoder(self):
        """Keep the decoder running: when it stops (the radio unplugged, a crash), start it again."""
        while not self.stopping.is_set():
            started = time.monotonic()
            self.running_since = started
            why = self.run_decoder()
            self.running_since = None
            if self.stopping.is_set():
                break
            self.trouble = why
            self.stopping.wait(5 if time.monotonic() - started > 30 else 20)

    def listen(self):
        """Watch the radio's audio for a signal over the noise, for the gate on what the decoder copies."""
        import ic705
        while not self.stopping.is_set():
            proc = None
            try:
                proc = ic705.audio_source(ic705.load_config())
                detector = ic705.SignalDetector(self.cfg["gate_db"], self.cfg["gate_tone"])
                while not self.stopping.is_set():
                    chunk = proc.stdout.read(ic705.BLOCK * 2)
                    if len(chunk) < ic705.BLOCK * 2:
                        break
                    self.listening = True
                    if detector.feed(chunk)[0] and not self.paused:     # (paused, it still learns the noise)
                        now = time.monotonic()
                        if now - self.last_signal > 1:
                            self.signal_began = now
                        self.last_signal = now
                        if not self.signals or now - self.signals[-1] >= 0.5:
                            self.signals.append(now)
                        if self.spans and now < self.spans[-1][2]:
                            self.ours_heard = True
            except (SystemExit, OSError):
                pass                        # the radio's sound card is not there
            except Exception as e:          # without this thread all copy would be dropped: start it again
                print(f"The signal detector failed ({type(e).__name__}: {e}); starting it again.", file=sys.stderr, flush=True)
            finally:
                self.listening = False
                if proc:
                    proc.terminate()
                    proc.wait()
                    proc.stdout.close()
            self.stopping.wait(10)

    # -- whose signal it is -------------------------------------------------
    #
    # Our own sendings are kept with when they began and ended. They cut time into overs: ours number
    # i is 2i+1, and what others send after it 2i+2 (0 is before the first). code-smore says when each
    # character was keyed, so its copy goes to the over it was heard in, however late it arrives. A
    # decoder that prints only text leaves us to judge by when the copy arrives (`whose`).

    def over_at(self, when):
        """The over that something heard at this time belongs to."""
        for i in range(len(self.spans) - 1, -1, -1):
            _, began, ended = self.spans[i]
            if when > ended:
                return 2 * i + 2
            if when >= began - 0.3:
                return 2 * i + 1
        return 0

    def over_kind(self, over):
        return self.spans[over // 2][0] if over % 2 else "rx"

    def over_began(self, over):
        if over % 2:
            return self.spans[over // 2][1]
        return self.spans[over // 2 - 1][2] if over else -1e9

    def over_ended(self, over):
        """When it ended; None if it is the latest and may go on."""
        if over % 2:
            return self.spans[over // 2][2]
        return self.spans[over // 2][1] if over // 2 < len(self.spans) else None

    def whose(self, now):
        """Whose signal is the copy that arrives now, from a decoder that does not say when it was heard:
        "rx", or our own "tx" or "sidetone"? The decoder
        runs a few seconds behind the audio, so our own sending is still arriving for `lag` seconds
        after it ended. A short one can take longer. So, for as long as copy counts at all
        (`gate_seconds`), it is also ours while there has been no other signal since, or while none
        of ours has arrived: the decoder copies in order. Anything else was sent by someone else."""
        if not self.spans:
            return "rx"
        how, _, ended = self.spans[-1]
        if now < ended + self.cfg["lag"]:
            return how
        if self.ours_heard and now < ended + self.cfg["gate_seconds"] and (self.last_signal < ended or not self.ours_copied):
            return how
        return "rx"

    def we_send(self, how, began=None, ended=None):
        """The radio is sending now: "tx" or "sidetone". `began` and `ended` if they are known; otherwise it
        began with the signal that is heard now, and goes on for another second unless we hear otherwise."""
        now = time.monotonic()
        last = self.spans[-1] if self.spans else None
        if last and last[0] == how and (now <= last[2] + 2 if began is None else began <= last[2] + 2):
            last[2] = max(ended or now + 1, last[1])        # more of the last one
            return
        self.ours_heard = self.ours_copied = False
        if began is None:
            began = self.signal_began if now - self.last_signal < 2 else now
        if last:
            last[2] = min(last[2], began)
        self.spans.append([how, began, max(ended or now + 1, began)])

    def writer(self):
        """Write down what the decoder copies. With the signal detector running, a message appears when a
        signal starts (kind "rx", not done), is filled in as the copy arrives, and is finished when
        the signal stops (done): one transmission, one message. Our own sending gets
        its own message ("tx" or "sidetone"), and what follows it another, which can be open side by
        side while the decoder catches up. Without the detector, the copy is written once the decoder goes quiet."""
        messages = {}                   # over -> its message being filled in
        tail = []                       # the decoder's guess at the newest characters (see `tail`)

        def message(over):
            if over not in messages:
                messages[over] = {"id": None, "text": "", "shown": None, "last": time.monotonic()}
            return messages[over]

        def show(over, m):
            """Put it in the log if it changed."""
            guess = "".join(ch for ch, heard in tail if self.over_at(heard) == over).rstrip()
            now = (self.over_kind(over), m["text"].strip(), guess if m["text"].strip() else guess.lstrip())
            if now != m["shown"]:
                spaced = now[2] and m["text"][-1:].isspace() and now[1]
                m["id"], m["shown"] = self.log(*now[:2], this=m["id"], tail=" " * bool(spaced) + now[2]), now

        def finish(over, whole=True):
            m = messages.pop(over)
            if m["id"] is not None or m["text"].strip():
                self.log(self.over_kind(over), m["text"].strip(), done=True, this=m["id"],
                         sent=self.really_sent(over) if whole else None)
            if over % 2:
                gone = [k for k, v in self.sendings.items() if v["over"] <= over]
                self.taken = max([self.taken, *gone])
                for k in gone:
                    del self.sendings[k]

        since = None                    # when the present signal started
        while not self.stopping.is_set():
            try:
                copy = self.copied.get(timeout=0.25)
                if isinstance(copy, dict):
                    copy, tail = copy.get("pieces", []), copy["tail"]
                pieces = self.pieces(copy)
            except queue.Empty:
                pieces = []
            now = time.monotonic()
            for text, heard in pieces:
                if heard is None:
                    whose = self.whose(now)
                    over = 2 * len(self.spans) - (whose != "rx")
                    self.ours_copied = self.ours_copied or whose != "rx"
                else:
                    over = self.over_at(heard)
                if not text.strip() and over not in messages:
                    continue
                for earlier in sorted(o for o in messages if o < over):
                    finish(earlier)             # the decoder copies in order: no more of it will come
                # The decoder prints its copy in pieces cut wherever it paused, mostly inside words, so the
                # pieces are joined as they are. (A cut that falls between two words loses the space,
                # if the decoder does not print it.)
                m = message(over)
                m["text"] += text
                m["last"] = now
            live = self.over_at(now)
            heard_now = self.listening and now - self.last_signal < self.cfg["quiet_seconds"]
            signal_on = heard_now and self.last_signal > self.over_began(live)       # (not the end of the over before)
            since = max(since or now, self.over_began(live)) if signal_on else None
            if signal_on and live not in messages and now - since >= 2:       # a click or a blip does not get a message
                before = messages.get(live - 1)
                if live % 2 and before and not before["text"] and self.signal_began >= self.over_began(live) - 1:
                    messages[live] = messages.pop(live - 1)     # it was ours all along: just change its label
                message(live)
            settle = self.cfg["settle_seconds"] if self.listening else self.cfg["quiet_seconds"]
            for over, m in sorted(messages.items()):
                if self.listening:
                    show(over, m)
                if len(m["text"]) > 400:
                    finish(over, whole=False)
                elif over != live:              # over: only the decoder may still have some of it
                    if now - max(m["last"], self.over_ended(over) or 0) >= settle * 1.25:
                        finish(over)
                elif not signal_on and now - m["last"] >= settle and now - self.last_signal >= settle:
                    finish(over)

    def note_sending(self):
        """Take in what `ic705.py cw` tells about its sending."""
        s, now = copylog.last_sending(), time.monotonic()
        if not s or s["started"] <= self.taken or s["until"] < time.time() - 5:
            return                      # nothing new
        for started in [k for k, v in self.sendings.items() if now - v["seen"] > 60]:
            del self.sendings[started]  # it was never heard, so no message took it
        known = self.sendings.get(s["started"])
        going = s["until"] > time.time()
        if not known or known["going"]:
            clock = now - time.time()
            self.we_send(s["how"], s["started"] + clock, None if going else s["until"] + clock)
        self.sendings[s["started"]] = {"how": s["how"], "text": s.get("text", ""), "complete": s.get("complete", False), "seen": now,
                                       "going": going, "over": known["over"] if known else 2 * len(self.spans) - 1}

    def really_sent(self, over):
        """The text we sent in the message being finished, or None if that is not known for certain:
        it was keyed at the radio, or stopped before the end."""
        sent = [v for _, v in sorted(self.sendings.items()) if v["over"] == over]
        if not over % 2 or not sent or not all(v["complete"] and v["text"] for v in sent):
            return None
        return " ".join(v["text"] for v in sent)

    def log(self, kind, text, done=False, sent=None, this=None, tail=""):
        """A message being copied, as it stands, to the copy log. Returns its id: `this`, or a new one."""
        if this is None:
            this = self.last_id = max(int(time.time() * 1000), self.last_id + 1)
        more = {"tail": tail} if tail else {}
        if sent:
            wrong = copylog.misses(sent, text)
            more = {"sent": sent} if wrong is None else {"sent": sent, "wrong": wrong}
        copylog.add(id=this, t=time.time(), kind=kind, freq=self.tuned(), text=text, done=done, **more)
        if done:
            print(f"{kind} {self.tuned() or ''}: {text or '(a signal, nothing copied)'}" + (f" (sent: {sent})" if "wrong" in more else ""), flush=True)
        return this

    def watch_transmit(self):
        """While a signal is heard, ask the radio whether it is transmitting: if it is, the signal
        is our own (keyed at the radio, by its keyer memories, or by another program)."""
        import civ
        import ic705
        args, cfg = argparse.Namespace(port=None), ic705.load_config()
        while not self.stopping.wait(0.7):
            self.note_sending()
            if copylog.sending_now():   # `ic705.py cw`, by hand or from the rig page: it says so, and has the radio
                continue
            if time.monotonic() - self.last_signal > 2:
                continue
            path = ic705.port_path(args, cfg)
            try:
                port = civ.Port(path, lock_timeout=0.5)
            except (OSError, civ.CivError, TypeError):
                continue
            try:
                if civ.Radio(port, cfg.get("address", civ.RADIO_ADDR)).transmitting():
                    self.we_send("tx")
            except civ.CivError:
                pass
            finally:
                port.close()

    def check_mode(self):
        """Pause copying while the radio is in another mode than CW. False if the radio could not be
        asked (off, unplugged, or busy): then what was known last still holds."""
        import civ
        import ic705
        args, cfg = argparse.Namespace(port=None), ic705.load_config()
        try:
            port = civ.Port(ic705.port_path(args, cfg), lock_timeout=0.5)
        except (OSError, civ.CivError, TypeError):
            return False
        try:
            mode = civ.Radio(port, cfg.get("address", civ.RADIO_ADDR)).mode()[0]
        except (OSError, civ.CivError):
            return False
        finally:
            port.close()
        paused = None if mode in ("CW", "CW-R") else mode
        if self.paused and not paused:
            self.resumed = time.monotonic()
        self.paused = paused
        return True

    def watch_mode(self):
        """Keep check_mode's answer fresh. A change is reported only once two checks agree, so that
        turning through the modes is not news."""
        before = None
        while not self.stopping.is_set():
            known = bool(copylog.sending_now()) or self.check_mode()        # while we send, it is in CW
            if known and self.paused == before:
                self.paused_said = self.paused
            before = self.paused if known else before
            self.stopping.wait(2 if known else 5)

    def report(self):
        """Keep the status in the recordings folder true, for the rig page and the Matrix bridge."""
        said, at = None, 0.0
        while not self.stopping.is_set():
            if self.trouble and self.running_since and time.monotonic() - self.running_since > 30:
                self.trouble = None             # it has stayed up: all is well again
            if not self.cfg["command"]:
                now = ("off", False, "No decoder is set, so nothing is copied.")
            elif self.trouble:
                now = ("decoder", False, f"Not copying: {self.trouble}. I will keep trying.")
            elif self.paused_said:
                now = ("mode", False, f"The radio is in {self.paused_said}: not copying until it is in CW.")
            else:
                now = ("ok", True, "Copying CW.")
            if now != said or time.monotonic() - at > 10:
                if now != said:
                    print(now[2], flush=True)
                said, at = now, time.monotonic()
                copylog.tell(*now)
            self.stopping.wait(0.5)

    def tuned(self):
        """Where the radio is tuned, in MHz, as "144.060"; asked at most every 15 seconds."""
        at, value = self.tuned_cache
        if time.monotonic() - at > 15:
            code, out = self.run_ic705("freq", timeout=15)
            m = re.match(r"([0-9]+\.[0-9]+) MHz", out) if code == 0 else None
            if m:               # to the kHz, and finer only when the radio is tuned finer
                value = m.group(1).rstrip("0")
                value += "0" * max(0, 3 - len(value.split(".")[1]))
            self.tuned_cache = (time.monotonic(), value if m else value)
        return self.tuned_cache[1]

    # -- running ----------------------------------------------------------

    def run(self):
        copylog.folder().mkdir(parents=True, exist_ok=True)
        jobs = [self.report]
        if self.cfg["command"]:
            self.tuned()                # so the first copy can say where the radio is tuned
            jobs += [self.writer, self.decoder]
            if self.cfg["signal_gate"]:
                jobs += [self.listen, self.watch_transmit]
            if self.cfg["cw_only"]:
                self.check_mode()       # before the decoder starts
                self.paused_said = self.paused
                jobs.append(self.watch_mode)
        for job in jobs:
            threading.Thread(target=job, daemon=True).start()
        self.stopping.wait()

    def stop(self):
        self.stopping.set()
        for p in self.procs:
            p.terminate()


def main(argv=None):
    argparse.ArgumentParser(description=__doc__.split("\n\n")[0]).parse_args(argv)
    import ic705
    decoder = Decoder(ic705.load_config().get("decoder", {}))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        decoder.run()
    except KeyboardInterrupt:
        pass
    finally:
        decoder.stop()


if __name__ == "__main__":
    main()
