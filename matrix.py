#!/usr/bin/env python3
"""A Matrix bot that bridges a chat room to CW on the radio.

What the radio hears is decoded (by code-smore, or any program that prints the
text it copies) and posted to the room. `!tx TEXT` from an operator is sent as
CW with the harness's guarded transmit: `ic705.py cw TEXT --tx`, so the power
cap, time limit, SWR stop and watchdog all apply.

Nothing is transmitted unless an operator says `!tx TEXT`, and not even then
unless `transmit = true` in matrix.toml. Ordinary messages in the room are left
alone (they are for the people there, or an agent). The room must not be
encrypted. Settings are in matrix.toml (see matrix.example.toml).
"""
import argparse
import html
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
    "quiet_seconds": 3.0,   # the signal counts as over after this long without it
    "settle_seconds": 8.0,  # then wait this long for the decoder, which runs behind, to finish
    "decoder_lag": 5.0,     # copy that arrives this long after our own sending ended is still ours
    "radio_notices": True,  # say in the room when the radio is switched off, unplugged, or back
    "cw_only": True,        # copy only while the radio is in CW or CW-R: voices decode as nonsense
    "signal_gate": True,    # only post copy that came while there was a signal over the noise
    "gate_db": 6.0,         # how far over the noise counts as a signal
    "gate_seconds": 8.0,    # copy counts if a signal was heard this recently (the decoder lags)
    "hint_minutes": 10,     # how long the assistant's hint can still be sent with !ok
    "agent": {},            # [agent]: an assistant on an OpenAI-compatible API (see agent.py)
}
HELP = """\
I copy the CW the radio hears into this room. Commands (from operators; I do not answer anyone else):
!tx TEXT   send TEXT as CW (operators only, and only if transmit = true in matrix.toml)
!ok        send the assistant's latest hint as it is (operators only; same rules as !tx)
!sidetone TEXT   sound TEXT on the radio without transmitting (operators only; works with transmit off)
!stop      stop sending now
!status    the radio's frequency, mode and meter
!help      this
Anything that does not start with one of these is left alone by the bridge.
If an assistant is set up ([agent] in matrix.toml) it answers an operator who
addresses it by its @ name, and offers a hint when CW has been received."""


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

    def say(self, room_id, text, notice=False, html=None, edit=None):
        """Post a message, or with `edit` (a message's id) replace that message. Returns the id."""
        self.txn += 1
        content = {"msgtype": "m.notice" if notice else "m.text", "body": text}
        if html:
            content.update(format="org.matrix.custom.html", formatted_body=html)
        if edit:
            content = {**content, "body": "* " + text, "m.new_content": dict(content),
                       "m.relates_to": {"rel_type": "m.replace", "event_id": edit}}
        return self.call("PUT", f"/rooms/{urllib.parse.quote(room_id, safe='')}/send/m.room.message/"
                                f"ic705-{os.getpid()}-{int(time.time())}-{self.txn}", content).get("event_id")

    def sync(self, since, room_id, timeout_ms=25000):
        """Returns (next token, [(sender, text, [user IDs it mentions]), ...]) for new text messages in the room."""
        only = {"room": {"rooms": [room_id], "timeline": {"types": ["m.room.message"], "limit": 0 if since is None else 50},
                         "state": {"types": []}, "ephemeral": {"types": []}, "account_data": {"types": []}},
                "presence": {"types": []}, "account_data": {"types": []}}
        query = {"filter": json.dumps(only), "timeout": 0 if since is None else timeout_ms}
        if since:
            query["since"] = since
        reply = self.call("GET", "/sync", wait=timeout_ms / 1000 + 20, **query)
        events = reply.get("rooms", {}).get("join", {}).get(room_id, {}).get("timeline", {}).get("events", [])
        messages = []
        for e in events:
            c = e.get("content", {})
            if e.get("type") != "m.room.message" or c.get("msgtype") != "m.text" or not isinstance(c.get("body"), str):
                continue
            if (c.get("m.relates_to") or {}).get("rel_type") == "m.replace":
                continue                    # an edit of an earlier message, which was acted on when it was new
            mentions = (c.get("m.mentions") or {}).get("user_ids") or []
            mentions = [m for m in mentions if isinstance(m, str)] if isinstance(mentions, list) else []
            mentions += re.findall(r"matrix\.to/#/(@[^\"'<>\s?]+)", urllib.parse.unquote(str(c.get("formatted_body") or "")))
            messages.append((e["sender"], c["body"], mentions))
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
        self.ours = ("rx", -1e9)        # ("tx" or "sidetone", when it ended): the last sending of our own
        self.outbox = queue.Queue()     # text to key, one transmission at a time
        self.copied = queue.Queue()     # lines from the decoder
        self.procs = []
        self.states = {}                # what the room was last told about the decoder and the radio
        self.tuned_cache = (-1e9, None)
        self.last_signal = -1e9         # when the audio last had a signal in it
        self.listening = False          # the signal detector is running
        self.paused = None              # the radio's mode, while it is not CW and so nothing is copied
        self.resumed = -1e9             # when copying last started again
        self.stopping = threading.Event()
        self.agent = None               # the assistant, if [agent] is filled in
        self.asks = queue.Queue()       # for it: ("chat", who, text) and ("cw", where, text)
        self.hint = None                # (text, when): its latest suggestion, which an operator's !ok sends
        import agent
        if {**agent.DEFAULTS, **cfg.get("agent", {})}["base_url"]:
            import ic705
            self.agent = agent.Agent(cfg["agent"], ic705.load_config().get("callsign", ""),
                                     self.run_ic705("--help")[1], self.say)
            if not self.agent.ready:
                sys.exit("matrix.toml: [agent] has a base_url but no model.")

    # -- the room ---------------------------------------------------------

    def say(self, text, notice=True, html=None):
        print(text, flush=True)         # the service's log shows what the room was told
        try:
            self.matrix.say(self.room, text, notice, html)
        except MatrixError as e:
            print(f"Could not post to the room: {e}", file=sys.stderr)

    def run_ic705(self, *args, timeout=60):
        p = subprocess.run([*self.ic705, *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()

    def addressed(self, text, mentions=()):
        """Is this message to the bot? It is if it mentions the bot (as chat programs mark it), or
        has the bot's ID or @name in it."""
        name = self.me.split(":")[0].lstrip("@")
        return (self.me in mentions or self.me.lower() in text.lower()
                or re.search(rf"(?<![\w@])@{re.escape(name)}(?![\w.-])", text, re.I) is not None)

    def on_message(self, sender, text, mentions=()):
        """Only messages that start with one of the bridge's ! commands concern it. Everything
        else is conversation, for the people in the room and any agent listening there."""
        if sender == self.me or sender not in self.cfg["operators"]:
            return                      # the bot answers its operators and nobody else, not even with a refusal
        text = text.strip()
        if not text.startswith("!"):
            # The assistant hears only an operator, and only when addressed: the room is for people.
            # Nothing else said there is passed to it (or to the model's API).
            if (self.agent and text and sender in self.cfg["operators"]
                    and (self.addressed(text, mentions) or not self.agent.cfg["mention"])):
                self.asks.put(("chat", sender, text))
            return
        word, _, rest = text[1:].partition(" ")
        word, rest = word.lower(), rest.strip()
        operator = sender in self.cfg["operators"]
        if word == "help":
            self.say(HELP)
        elif word == "status":
            self.say(self.run_ic705("status")[1] + f"\n!tx is {'allowed' if self.transmit else 'switched off in matrix.toml'}"
                     + (f"\nNot copying CW: the radio is in {self.paused}." if self.paused else ""))
        elif word == "stop":
            if operator:
                self.stop_sending()
                self.say("Stopped.")
            else:
                self.say("Only an operator can do that.")
        elif word == "tx":
            if not self.transmit:
                self.say("NOT sent. Transmitting from this room is switched off (transmit = false in matrix.toml).")
            elif not operator:
                self.say(f"NOT sent. {sender} is not an operator here.")
            elif not rest:
                self.say("!tx TEXT sends TEXT as CW.")
            else:
                self.outbox.put(("--tx", rest))
                if self.agent:
                    self.agent.note(f"The operator sent this on the air with !tx: `{rest}`")
        elif word == "ok":
            # The operator approves the assistant's suggestion. It is their transmission, by the same
            # rules as !tx, and one !ok sends one hint once.
            hint, self.hint = self.hint, None
            if not self.transmit:
                self.say("NOT sent. Transmitting from this room is switched off (transmit = false in matrix.toml).")
            elif not operator:
                self.say(f"NOT sent. {sender} is not an operator here.")
                self.hint = hint
            elif not hint or time.monotonic() - hint[1] > 60 * self.cfg["hint_minutes"]:
                self.say("NOT sent. There is no hint waiting (it is used up, out of date, or something new was received).")
            elif "<" in hint[0] or ">" in hint[0]:
                self.say(f"NOT sent. The hint has a blank to fill in: `{hint[0]}`. Send it yourself with !tx.")
            else:
                self.say(f"Sending the hint: `{hint[0]}`")
                self.outbox.put(("--tx", hint[0]))
                self.agent.note(f"The operator approved the hint with !ok, and it was sent on the air: `{hint[0]}`")
        elif word == "sidetone":
            if not operator:
                self.say("Only an operator can do that.")
            elif not rest:
                self.say("!sidetone TEXT sounds TEXT on the radio without transmitting.")
            else:
                self.outbox.put(("--sidetone", rest))

    def assistant(self):
        """Answer operators, and offer a hint when CW has been received."""
        while not self.stopping.is_set():
            try:
                kind, who, text = self.asks.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if kind == "chat":
                    reply = self.agent.turn(f"{who} (an operator) says in the room: {text}", shell=True)
                    reply = reply or "(The assistant had nothing to say to that.)"
                else:
                    told = f"Received CW{who}: `{text}`"
                    if not self.agent.cfg["hints"]:
                        self.agent.note(told)
                        continue
                    while not self.asks.empty() and self.asks.queue[0][0] == "cw":     # only the latest needs a hint
                        self.agent.note(told)
                        kind, who, text = self.asks.get()
                        told = f"Received CW{who}: `{text}`"
                    reply = self.agent.turn(told + "\nGive the operator a hint, or say " + "NONE.", shell=False)
            except Exception as e:      # the assistant is an extra: the bridge goes on without it
                reply = f"The assistant could not answer: {e}" if kind == "chat" else None
                print(f"assistant: {e}", file=sys.stderr, flush=True)
            if reply:
                found = re.search(r"Hint:\s*`([^`]+)`", reply)
                self.hint = (" ".join(found.group(1).split()), time.monotonic()) if found else self.hint
                if found and self.transmit:
                    reply += "\n!ok sends it as it is."
                self.say(reply)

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
                how, text = self.outbox.get(timeout=0.5)
            except queue.Empty:
                continue
            cmd = [*self.ic705, "cw", text, how]
            if self.cfg["wpm"]:
                cmd += ["--wpm", str(self.cfg["wpm"])]
            self.ours = ("tx" if how == "--tx" else "sidetone", float("inf"))    # what is heard now is our own sending
            self.sending = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            out = self.sending.communicate()[0].strip()
            code, self.sending = self.sending.returncode, None
            self.ours = (self.ours[0], time.monotonic())
            self.say((("Sent. " if how == "--tx" else "Sounded, not transmitted. ") if code == 0 else "NOT sent. ") + out)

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
        cmd = shlex.split(self.cfg["decoder"])
        program = shutil.which(cmd[0], path=env["PATH"])
        if not program:
            return f"{cmd[0]} is not installed"
        feed = None
        if self.cfg["decoder_stdin"]:
            feed = subprocess.Popen([*self.ic705, "stream", "--wav"], stdout=subprocess.PIPE)
        dec = subprocess.Popen([program, *cmd[1:]], stdin=feed.stdout if feed else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, text=True, bufsize=1, errors="replace", env=env)
        self.procs = [p for p in (feed, dec) if p]
        if feed:
            feed.stdout.close()
        for line in dec.stdout:
            if self.paused or time.monotonic() - self.resumed < self.cfg["decoder_lag"]:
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
            why = self.run_decoder()
            if self.stopping.is_set():
                break
            if time.monotonic() - started > 60:
                self.states.pop("decoder", None)        # it had been working: this stop is news
            self.note("decoder", why, f"Not copying: {why}. I will keep trying.")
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
            except (SystemExit, OSError):
                pass                        # the radio's sound card is not there
            finally:
                self.listening = False
                if proc:
                    proc.terminate()
                    proc.wait()
                    proc.stdout.close()
            self.stopping.wait(10)

    def note(self, what, state, text, quiet_first=False):
        """Say something in the room when a state changes, not every time it is checked."""
        before = self.states.get(what)
        self.states[what] = state
        if state != before and not (quiet_first and before is None):
            self.say(text)

    def power(self):
        """Tell the room when the radio is switched off or unplugged, and when it is back."""
        import ic705
        args, cfg = argparse.Namespace(port=None), ic705.load_config()
        words = {"on": "The radio is on.", "off": "The radio has been switched off.",
                 "unplugged": "The radio is unplugged."}
        while not self.stopping.is_set():
            state = ic705.radio_power(args, cfg)
            if state in words:              # "busy" and "no access" say nothing about on or off
                self.note("power", state, words[state], quiet_first=state == "on")
            self.stopping.wait(10)

    def whose(self, now):
        """Whose signal is the copy that arrives now: "rx", or our own "tx" or "sidetone"? The decoder
        runs a few seconds behind the audio, so our own sending is still arriving for `decoder_lag`
        seconds after it ended; anything later was sent by someone else."""
        return self.ours[0] if now < self.ours[1] + self.cfg["decoder_lag"] else "rx"

    def poster(self):
        """Post what the decoder copies. With the signal detector running, a message appears when a
        signal starts ("Receiving CW ..."), is filled in as the copy arrives, and is finished when
        the signal stops ("Received CW ..."): one transmission, one message. Our own sending gets
        its own message ("Sent CW ..."), finished when our copy is in, so that a reply that
        follows starts a new one. Without the detector, the copy is posted once the decoder goes quiet."""
        lines, last = [], 0.0
        kind = "rx"                     # whose signal this message is
        event = shown = None            # the message being filled in, and the text it shows
        since = None                    # when the present signal started

        def finish():
            nonlocal lines, event, shown
            text = "".join(lines)
            self.say_copy(kind, text, edit=event)
            if self.agent and text.strip():
                where = f" ({self.tuned()})" if self.tuned() else ""
                if kind == "rx":
                    self.hint = None            # a hint answers what was last received, and nothing later
                    self.asks.put(("cw", where, text))
                else:
                    self.agent.note(f"Heard from our own radio ({'sent on the air' if kind == 'tx' else 'sidetone only, not transmitted'}){where}: `{text}`")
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
                lines.append(piece)
                last = now
            signal_on = self.listening and now - self.last_signal < self.cfg["quiet_seconds"]
            since = (since or now) if signal_on else None
            # The decoder prints its copy in pieces cut wherever it paused, mostly inside words, so the
            # pieces are joined as they are. (A cut that falls between two words loses the space.)
            text = "".join(lines)
            if self.listening and event is None and (lines or (since and now - since >= 2)):
                event = self.say_copy(kind, text, more=True)       # a click or a blip does not get a message
                shown = (kind, text)
            elif event and (kind, text) != shown:
                self.say_copy(kind, text, more=True, edit=event)
                shown = (kind, text)
            if not (lines or event) or (signal_on and len(text) <= 400):
                continue
            settle = self.cfg["settle_seconds"] if self.listening else self.cfg["quiet_seconds"]
            if (now - last >= settle and now - self.last_signal >= settle) or len(text) > 400:
                finish()

    LABELS = {      # while it is going on, and when it is over
        "rx": ("Receiving CW{where}", "Received CW{where}"),
        "tx": ("Sending CW{where}", "Sent CW{where}"),
        "sidetone": ("Sidetone{where}, not transmitted", "Sidetone{where}, not transmitted"),
    }

    def say_copy(self, kind, text, more=False, edit=None):
        """Copied CW, labelled so it cannot be taken for anything else said in the room, and so
        that our own sending is not taken for a station heard:
        Received CW (144.060): `CQ CQ CQ TEST`  /  Sent CW (144.060): `TEST`
        Returns the message's id, for editing it later."""
        text = text.replace("`", "'")
        label = self.LABELS[kind][0 if more else 1].format(where=f" ({self.tuned()})" if self.tuned() else "")
        if text:
            plain = f"{label}: `{text}`" + (" …" if more else "")
            rich = f"{label}: <code>{html.escape(text)}</code>" + (" …" if more else "")
        elif more:
            plain = rich = f"{label} …"
        elif kind == "rx":
            plain = rich = f"A signal{' on ' + self.tuned() if self.tuned() else ''}, nothing copied."
        else:
            plain = rich = f"{label}: nothing copied."
        print(plain, flush=True)
        try:
            return self.matrix.say(self.room, plain, False, rich, edit)
        except MatrixError as e:
            print(f"Could not post to the room: {e}", file=sys.stderr)
            return None

    def watch_transmit(self):
        """While a signal is heard, ask the radio whether it is transmitting: if it is, the signal
        is our own (keyed at the radio, by its keyer memories, or by another program)."""
        import civ
        import ic705
        args, cfg = argparse.Namespace(port=None), ic705.load_config()
        while not self.stopping.wait(0.7):
            if self.sending or time.monotonic() - self.last_signal > 2:
                continue                # our own !tx is known already, and has the radio
            path = ic705.port_path(args, cfg)
            try:
                port = civ.Port(path, lock_timeout=0.5)
            except (OSError, civ.CivError, TypeError):
                continue
            try:
                if civ.Radio(port, cfg.get("address", civ.RADIO_ADDR)).transmitting():
                    self.ours = ("tx", time.monotonic() + 1)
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
        """Keep check_mode's answer fresh, and tell the room when copying pauses or goes on: only
        once two checks agree, so that turning through the modes does not fill the room."""
        before = None
        while not self.stopping.is_set():
            known = bool(self.sending) or self.check_mode()     # while sending, it is in CW
            copying = not self.paused
            if known and copying == before and self.cfg["radio_notices"]:
                self.note("mode", copying, "The radio is in CW: copying again." if copying else
                          f"The radio is in {self.paused}: not copying until it is in CW.", quiet_first=copying)
            before = copying if known else before
            self.stopping.wait(2 if known else 5)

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
        self.tuned()                    # so the first copy can say where the radio is tuned
        jobs = [self.sender, self.poster] + ([self.decoder] if self.cfg["decoder"] else [])
        if self.cfg["decoder"] and self.cfg["signal_gate"]:
            jobs += [self.listen, self.watch_transmit]
        if self.cfg["decoder"] and self.cfg["cw_only"]:
            self.check_mode()           # before the decoder starts
            jobs.append(self.watch_mode)
        if self.cfg.get("radio_notices", True):
            jobs.append(self.power)
        if self.agent:
            jobs.append(self.assistant)
            print(f"assistant: {self.agent.cfg['model']} at {self.agent.cfg['base_url']}", flush=True)
        for job in jobs:
            threading.Thread(target=job, daemon=True).start()
        self.say("CW bridge is up. " + ("Operators can send with !tx TEXT." if self.transmit else "Transmit is off.")
                 + (" Copying what the radio hears." if self.cfg["decoder"] else " No decoder is set, so nothing is copied.")
                 + " !help for commands.")
        since, wait = None, 1
        try:
            while not self.stopping.is_set():
                try:
                    first = since is None
                    since, messages = self.matrix.sync(since, self.room)
                    wait = 1
                    for sender, text, mentions in ([] if first else messages):    # nothing from before the bot started
                        self.on_message(sender, text, mentions)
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
