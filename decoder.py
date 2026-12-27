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
        self.ours = ("rx", -1e9)        # ("tx" or "sidetone", when it ended): the last sending of our own
        self.ours_heard = False         # its signal was in the audio, so there is copy of it to come
        self.ours_copied = False        # some of that copy has arrived
        self.sendings = {}              # what `ic705.py cw` sent, not yet in a finished message: {started: {how, text, complete, seen}}
        self.taken = 0                  # when the newest that is in a finished message started
        self.tuned_cache = (-1e9, None)
        self.last_signal = -1e9         # when the audio last had a signal in it
        self.listening = False          # the signal detector is running
        self.paused = None              # the radio's mode, while it is not CW and so nothing is copied
        self.paused_said = None         # the same, once it has lasted a moment
        self.resumed = -1e9             # when copying last started again
        self.trouble = None             # why the decoder does not run
        self.running_since = None
        self.copy_id, self.last_id = None, 0    # the message being written, and the newest one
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
        feed = None
        if self.cfg["stdin"]:
            feed = subprocess.Popen([*self.ic705, "stream", "--wav"], stdout=subprocess.PIPE)
        dec = subprocess.Popen([program, *cmd[1:]], stdin=feed.stdout if feed else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, text=True, bufsize=1, errors="replace", env=env)
        self.procs = [p for p in (feed, dec) if p]
        if feed:
            feed.stdout.close()
        for line in dec.stdout:
            if self.paused or time.monotonic() - self.resumed < self.cfg["lag"]:
                continue                # not CW, or (the decoder runs behind) heard before it was CW again
            if self.cfg["signal_gate"] and time.monotonic() - self.last_signal > self.cfg["gate_seconds"]:
                print(f"dropped, no signal: {clean_copy(line)}", flush=True)     # a decoder makes letters out of noise
                continue
            self.copied.put(line)
        code = dec.wait()
        if feed:
            feed.terminate()
        return f"the decoder stopped (exit {code})"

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
                detector = ic705.SignalDetector(self.cfg["gate_db"])
                while not self.stopping.is_set():
                    chunk = proc.stdout.read(ic705.BLOCK * 2)
                    if len(chunk) < ic705.BLOCK * 2:
                        break
                    self.listening = True
                    if detector.feed(chunk)[0] and not self.paused:     # (paused, it still learns the noise)
                        self.last_signal = time.monotonic()
                        if self.last_signal < self.ours[1]:
                            self.ours_heard = True
            except (SystemExit, OSError):
                pass                        # the radio's sound card is not there
            finally:
                self.listening = False
                if proc:
                    proc.terminate()
                    proc.wait()
                    proc.stdout.close()
            self.stopping.wait(10)

    def whose(self, now):
        """Whose signal is the copy that arrives now: "rx", or our own "tx" or "sidetone"? The decoder
        runs a few seconds behind the audio, so our own sending is still arriving for `lag` seconds
        after it ended. A short one can take longer. So, for as long as copy counts at all
        (`gate_seconds`), it is also ours while there has been no other signal since, or while none
        of ours has arrived: the decoder copies in order. Anything else was sent by someone else."""
        how, ended = self.ours
        if now < ended + self.cfg["lag"]:
            return how
        if self.ours_heard and now < ended + self.cfg["gate_seconds"] and (self.last_signal < ended or not self.ours_copied):
            return how
        return "rx"

    def we_send(self, how):
        """The radio is sending now: "tx" or "sidetone"."""
        now = time.monotonic()
        if how != self.ours[0] or now > self.ours[1] + 2:       # a new sending, not more of the last one
            self.ours_heard = self.ours_copied = False
        self.ours = (how, now + 1)

    def writer(self):
        """Write down what the decoder copies. With the signal detector running, a message appears when a
        signal starts (kind "rx", not done), is filled in as the copy arrives, and is finished when
        the signal stops (done): one transmission, one message. Our own sending gets
        its own message ("tx" or "sidetone"), finished when our copy is in, so that a reply that
        follows starts a new one. Without the detector, the copy is written once the decoder goes quiet."""
        lines, last = [], 0.0
        kind = "rx"                     # whose signal this message is
        event = shown = None            # the message being filled in, and the text it shows
        since = None                    # when the present signal started

        def finish(whole=True):
            nonlocal lines, event, shown
            text = "".join(lines)
            self.log(kind, text, done=True, sent=self.really_sent(kind) if whole else None)
            if kind != "rx" and self.sendings:
                self.taken = max(self.sendings)
                self.sendings.clear()
            lines, event, shown = [], None, None

        while not self.stopping.is_set():
            try:
                piece = clean_copy(self.copied.get(timeout=0.25))
            except queue.Empty:
                piece = ""
            now = time.monotonic()
            whose = self.whose(now)
            if whose != kind:
                if lines or (event and kind != "rx"):
                    finish()                    # what follows is someone else's: it gets its own message
                kind = whose                    # (a message with nothing in it yet just changes its label)
            if piece:
                self.ours_copied = self.ours_copied or whose != "rx"
                lines.append(piece)
                last = now
            signal_on = self.listening and now - self.last_signal < self.cfg["quiet_seconds"]
            since = (since or now) if signal_on else None
            # The decoder prints its copy in pieces cut wherever it paused, mostly inside words, so the
            # pieces are joined as they are. (A cut that falls between two words loses the space.)
            text = "".join(lines)
            if self.listening and event is None and (lines or (since and now - since >= 2)):
                event = self.log(kind, text)       # a click or a blip does not get a message
                shown = (kind, text)
            elif event and (kind, text) != shown:
                self.log(kind, text)
                shown = (kind, text)
            if not (lines or event) or (signal_on and len(text) <= 400):
                continue
            settle = self.cfg["settle_seconds"] if self.listening else self.cfg["quiet_seconds"]
            if (now - last >= settle and now - self.last_signal >= settle) or len(text) > 400:
                finish(whole=len(text) <= 400)

    def note_sending(self):
        """Take in what `ic705.py cw` tells about its sending."""
        s, now = copylog.last_sending(), time.monotonic()
        if not s or s["started"] <= self.taken or s["until"] < time.time() - 5:
            return                      # nothing new
        for started in [k for k, v in self.sendings.items() if now - v["seen"] > 60]:
            del self.sendings[started]  # it was never heard, so no message took it
        self.sendings[s["started"]] = {"how": s["how"], "text": s.get("text", ""), "complete": s.get("complete", False), "seen": now}

    def really_sent(self, kind):
        """The text we sent in the message being finished, or None if that is not known for certain:
        it was keyed at the radio, or stopped before the end."""
        sent = [v for _, v in sorted(self.sendings.items())]
        if kind == "rx" or not sent or not all(v["how"] == kind and v["complete"] and v["text"] for v in sent):
            return None
        return " ".join(v["text"] for v in sent)

    def log(self, kind, text, done=False, sent=None):
        """The message being copied, as it stands, to the copy log. Returns its id."""
        if self.copy_id is None:
            self.copy_id = max(int(time.time() * 1000), self.last_id + 1)
        self.last_id = this = self.copy_id
        more = {}
        if sent:
            wrong = copylog.misses(sent, text)
            more = {"sent": sent} if wrong is None else {"sent": sent, "wrong": wrong}
        copylog.add(id=this, t=time.time(), kind=kind, freq=self.tuned(), text=text, done=done, **more)
        if done:
            self.copy_id = None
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
            how = copylog.sending_now()
            if how:                     # `ic705.py cw`, by hand or from the rig page: it says so, and has the radio
                self.we_send(how)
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
