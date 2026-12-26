#!/usr/bin/env python3
"""A Matrix bot that bridges a chat room to CW on the radio.

What the radio hears is decoded (by code-smore, or any program that prints the
text it copies) and posted to the room. What an operator types in the room is
sent as CW with the harness's guarded transmit: `ic705.py cw TEXT --tx`, so the
power cap, time limit, SWR stop and watchdog all apply.

Only the Matrix IDs listed as `operators` can make the radio transmit, and only
when `transmit = true`. Everyone else in the room can read. The room must not
be encrypted. Settings are in matrix.toml (see matrix.example.toml).
"""
import argparse
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
IC705 = str(HERE / "ic705.py")
DEFAULTS = {
    "transmit": False,      # operators' messages key the radio
    "operators": [],        # Matrix IDs that may transmit
    "wpm": 0,               # 0: the radio's own key speed
    "decoder": "",          # command that prints the text it copies, one line at a time
    "decoder_stdin": False,  # feed the decoder the radio's audio (`ic705.py stream --wav`) on standard input
    "quiet_seconds": 3.0,   # post copied text after this long with nothing new
}
HELP = """\
Type a message and I send it as CW. Commands:
!status   the radio's frequency, mode and meter
!stop     stop sending now
!tx on | off   allow or stop transmitting from this room (until I am restarted)
!help     this"""


class MatrixError(Exception):
    pass


def load_config(path=None):
    path = Path(path or os.environ.get("IC705_MATRIX") or HERE / "matrix.toml")
    if not path.exists():
        sys.exit(f"{path} not found. Copy matrix.example.toml to matrix.toml and fill it in.")
    cfg = {**DEFAULTS, **tomllib.loads(path.read_text())}
    for key in ("homeserver", "access_token", "room"):
        if not cfg.get(key):
            sys.exit(f"{path}: `{key}` is missing.")
    if cfg["transmit"] and not cfg["operators"]:
        sys.exit(f"{path}: transmit is on but `operators` is empty.")
    return cfg


class Matrix:
    """The few calls of the Matrix client-server API the bot needs."""

    def __init__(self, homeserver, token):
        self.base = homeserver.rstrip("/") + "/_matrix/client/v3"
        self.token = token
        self.txn = 0

    def call(self, method, path, body=None, wait=30, **query):
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        req = urllib.request.Request(
            url, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=wait) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read()).get("error", "")
            except ValueError:
                detail = ""
            raise MatrixError(f"{e.code} {detail or e.reason}") from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise MatrixError(str(getattr(e, "reason", e))) from None

    def whoami(self):
        return self.call("GET", "/account/whoami")["user_id"]

    def room_id(self, room):
        if room.startswith("#"):
            return self.call("GET", "/directory/room/" + urllib.parse.quote(room, safe=""))["room_id"]
        return room

    def join(self, room_id):
        self.call("POST", "/join/" + urllib.parse.quote(room_id, safe=""), {})

    def encrypted(self, room_id):
        try:
            self.call("GET", f"/rooms/{urllib.parse.quote(room_id, safe='')}/state/m.room.encryption")
            return True
        except MatrixError:
            return False

    def say(self, room_id, text, notice=False):
        self.txn += 1
        self.call("PUT", f"/rooms/{urllib.parse.quote(room_id, safe='')}/send/m.room.message/"
                         f"ic705-{os.getpid()}-{int(time.time())}-{self.txn}",
                  {"msgtype": "m.notice" if notice else "m.text", "body": text})

    def sync(self, since, room_id, timeout_ms=25000):
        """Returns (next token, [(sender, text), ...]) for new text messages in the room."""
        only = {"room": {"rooms": [room_id], "timeline": {"types": ["m.room.message"], "limit": 0 if since is None else 50},
                         "state": {"types": []}, "ephemeral": {"types": []}, "account_data": {"types": []}},
                "presence": {"types": []}, "account_data": {"types": []}}
        query = {"filter": json.dumps(only), "timeout": 0 if since is None else timeout_ms}
        if since:
            query["since"] = since
        reply = self.call("GET", "/sync", wait=timeout_ms / 1000 + 20, **query)
        events = reply.get("rooms", {}).get("join", {}).get(room_id, {}).get("timeline", {}).get("events", [])
        messages = [(e["sender"], e["content"]["body"]) for e in events
                    if e.get("type") == "m.room.message" and e.get("content", {}).get("msgtype") == "m.text"
                    and isinstance(e["content"].get("body"), str)]
        return reply["next_batch"], messages


def clean_copy(line):
    """A line from the decoder as text for the room: code-smore prints `[time] > TEXT`."""
    line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line).strip()
    m = re.match(r"^\[[^\]]*\]\s*>\s?(.*)$", line)
    return (m.group(1) if m else line).strip()


class Bridge:
    def __init__(self, cfg, matrix=None, ic705=None):
        self.cfg = cfg
        self.matrix = matrix or Matrix(cfg["homeserver"], cfg["access_token"])
        self.ic705 = ic705 or [IC705]
        self.transmit = bool(cfg["transmit"])
        self.me = self.room = None
        self.sending = None             # the running `ic705.py cw` process
        self.sent_until = 0             # ignore the decoder until then: it hears our own sidetone
        self.outbox = queue.Queue()     # text to key, one transmission at a time
        self.copied = queue.Queue()     # lines from the decoder
        self.procs = []
        self.stopping = threading.Event()

    # -- the room ---------------------------------------------------------

    def say(self, text, notice=True):
        try:
            self.matrix.say(self.room, text, notice)
        except MatrixError as e:
            print(f"Could not post to the room: {e}", file=sys.stderr)

    def run_ic705(self, *args, timeout=60):
        p = subprocess.run([*self.ic705, *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()

    def on_message(self, sender, text):
        if sender == self.me:
            return
        text = text.strip()
        operator = sender in self.cfg["operators"]
        if text.startswith("!"):
            word, _, rest = text[1:].partition(" ")
            word = word.lower()
            if word == "help":
                self.say(HELP)
            elif word == "status":
                self.say(self.run_ic705("status")[1] + f"\ntransmit from this room: {'on' if self.transmit else 'off'}")
            elif not operator:
                self.say("Only an operator can do that.")
            elif word == "stop":
                self.stop_sending()
                self.say("Stopped.")
            elif word == "tx" and rest.strip().lower() in ("on", "off"):
                self.transmit = rest.strip().lower() == "on"
                self.say(f"Transmit from this room is {'on' if self.transmit else 'off'}.")
            else:
                self.say(HELP)
        elif not operator:
            self.say(f"{sender} is not an operator here, so that was not sent.")
        elif not self.transmit:
            self.say("Transmit is off, so that was not sent. (!tx on, or transmit = true in matrix.toml)")
        else:
            self.outbox.put(text)

    # -- transmit ---------------------------------------------------------

    def stop_sending(self):
        while not self.outbox.empty():
            self.outbox.get_nowait()
        p = self.sending
        if p and p.poll() is None:
            p.send_signal(signal.SIGINT)        # ic705.py unkeys and restores power on the way out

    def sender(self):
        while not self.stopping.is_set():
            try:
                text = self.outbox.get(timeout=0.5)
            except queue.Empty:
                continue
            cmd = [*self.ic705, "cw", text, "--tx"]
            if self.cfg["wpm"]:
                cmd += ["--wpm", str(self.cfg["wpm"])]
            self.sent_until = float("inf")
            self.sending = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            out = self.sending.communicate()[0].strip()
            code, self.sending = self.sending.returncode, None
            self.sent_until = time.monotonic() + 1.5
            self.say(("Sent. " if code == 0 else "NOT sent. ") + out)

    # -- receive ----------------------------------------------------------

    def start_decoder(self):
        if not self.cfg["decoder"]:
            return
        feed = None
        if self.cfg["decoder_stdin"]:
            feed = subprocess.Popen([*self.ic705, "stream", "--wav"], stdout=subprocess.PIPE)
            self.procs.append(feed)
        env = dict(os.environ)
        try:        # a decoder that opens the ALSA device "pipewire" then gets the radio, not the default microphone
            import audio
            import ic705
            env.setdefault("PIPEWIRE_NODE", audio.node("source", ic705.load_config()))
        except (SystemExit, OSError):
            pass
        dec = subprocess.Popen(shlex.split(self.cfg["decoder"]), stdin=feed.stdout if feed else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, text=True, bufsize=1, errors="replace", env=env)
        self.procs.append(dec)
        if feed:
            feed.stdout.close()

        def read():
            for line in dec.stdout:
                if time.monotonic() >= self.sent_until:
                    self.copied.put(line)
            if not self.stopping.is_set():
                self.say(f"The decoder stopped (exit {dec.wait()}). Nothing more will be copied until I am restarted.")
        threading.Thread(target=read, daemon=True).start()

    def poster(self):
        """Gather what the decoder copies and post it when it goes quiet."""
        lines, last = [], 0
        while not self.stopping.is_set():
            try:
                text = clean_copy(self.copied.get(timeout=0.25))
                if text:
                    lines.append(text)
                    last = time.monotonic()
            except queue.Empty:
                pass
            if lines and (time.monotonic() - last >= self.cfg["quiet_seconds"] or sum(map(len, lines)) > 400):
                self.say(" ".join(lines), notice=False)
                lines = []

    # -- running ----------------------------------------------------------

    def connect(self):
        self.me = self.matrix.whoami()
        self.room = self.matrix.room_id(self.cfg["room"])
        self.matrix.join(self.room)
        if self.matrix.encrypted(self.room):
            sys.exit(f"{self.cfg['room']} is encrypted, which this bot cannot read. Use a room with encryption off.")

    def run(self):
        self.connect()
        print(f"{self.me} in {self.room}; transmit {'on' if self.transmit else 'off'}; "
              f"operators: {', '.join(self.cfg['operators']) or 'none'}", flush=True)
        self.start_decoder()
        for job in (self.sender, self.poster):
            threading.Thread(target=job, daemon=True).start()
        self.say("CW bridge is up. " + ("Operators' messages are sent as CW." if self.transmit else "Transmit is off.")
                 + (" Copying what the radio hears." if self.cfg["decoder"] else " No decoder is set, so nothing is copied.")
                 + " !help for commands.")
        since, wait = None, 1
        try:
            while not self.stopping.is_set():
                try:
                    first = since is None
                    since, messages = self.matrix.sync(since, self.room)
                    wait = 1
                    for sender, text in ([] if first else messages):    # nothing from before the bot started
                        self.on_message(sender, text)
                except MatrixError as e:
                    print(f"Matrix: {e}; trying again in {wait} s", file=sys.stderr)
                    self.stopping.wait(wait)
                    wait = min(60, wait * 2)
        finally:
            self.stop()

    def stop(self):
        self.stopping.set()
        self.stop_sending()
        for p in self.procs:
            p.terminate()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", help="default: matrix.toml beside this program")
    args = ap.parse_args(argv)
    bridge = Bridge(load_config(args.config))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        bridge.run()
    except KeyboardInterrupt:
        pass
    except MatrixError as e:
        sys.exit(f"Matrix: {e}")


if __name__ == "__main__":
    main()
