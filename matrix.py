#!/usr/bin/env python3
"""A Matrix bot that bridges a chat room to CW on the radio.

What the radio hears is copied by decoder.py, a program of its own, into the copy
log; the bridge posts that to the room. `!tx TEXT` from an operator is sent as
CW with the harness's guarded transmit: `ic705.py cw TEXT --tx`, so the power
cap, time limit, SWR stop and watchdog all apply.

Nothing is transmitted unless an operator says `!tx TEXT`, and not even then
unless `transmit = true` in [matrix] of ic705.toml. Ordinary messages in the room are left
alone (they are for the people there, or an agent). The room must not be
encrypted. Settings are in [matrix] of ic705.toml.
"""
import argparse
import html
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import copylog
import procedure

HERE = Path(__file__).resolve().parent
IC705 = str(HERE / "ic705.py")
DEFAULTS = {
    "transmit": False,      # operators' messages key the radio
    "operators": [],        # Matrix IDs that may transmit
    "wpm": 0,               # 0: the radio's own key speed
    "radio_notices": True,  # say in the room when the radio is switched off, unplugged, or back
    "hint_minutes": 10,     # how long the assistant's hint can still be sent with !ok
    "agent": {},            # [matrix.agent]: an assistant on an OpenAI-compatible API (see agent.py)
}
HELP = """\
I copy the CW the radio hears into this room. Commands (from operators; I do not answer anyone else):
!tx TEXT   send TEXT as CW (operators only, and only if transmit = true in [matrix])
!ok        send the assistant's latest hint as it is (operators only; same rules as !tx)
!sidetone TEXT   sound TEXT on the radio without transmitting (operators only; works with transmit off)
!stop      stop sending now
K or BK is added to TEXT that does not hand over; end it with _ if more is to come.
!status    the radio's frequency, mode and meter
!help      this
Anything that does not start with one of these is left alone by the bridge.
If an assistant is set up ([matrix.agent] in ic705.toml) it answers an operator who
addresses it by its @ name, and offers a hint when CW has been received."""


class MatrixError(Exception):
    pass


def load_config():
    import ic705
    cfg = {**DEFAULTS, **ic705.load_config().get("matrix", {})}
    for key in ("homeserver", "access_token", "room"):
        if not cfg.get(key):
            sys.exit(f"ic705.toml: `{key}` is missing from [matrix]. See ic705.example.toml.")
    if cfg["transmit"] and not cfg["operators"]:
        sys.exit("ic705.toml: transmit is on in [matrix] but `operators` is empty.")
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


class Bridge:
    def __init__(self, cfg, matrix=None, ic705=None):
        self.cfg = cfg
        self.matrix = matrix or Matrix(cfg["homeserver"], cfg["access_token"])
        self.ic705 = ic705 or [IC705]
        self.transmit = bool(cfg["transmit"])
        self.me = self.room = None
        self.sending = None             # the running `ic705.py cw` process
        self.outbox = queue.Queue()     # text to key, one transmission at a time
        self.states = {}                # what the room was last told about the decoder and the radio
        self.stopping = threading.Event()
        self.listening = threading.Event()      # set once it hears the room (which is not told of every start)
        self.agent = None               # the assistant, if [agent] is filled in
        self.asks = queue.Queue()       # for it: ("chat", who, text) and ("cw", where, text)
        self.meanings = queue.Queue()   # received CW to say in English: (its entry, the message to add it to)
        self.hint = None                # (text, when): its latest suggestion, which an operator's !ok sends
        import agent
        if {**agent.DEFAULTS, **cfg.get("agent", {})}["base_url"]:
            import ic705
            self.agent = agent.Agent(cfg["agent"], ic705.load_config().get("callsign", ""),
                                     self.run_ic705("--help")[1], self.say)
            if not self.agent.ready:
                sys.exit("ic705.toml: [matrix.agent] has a base_url but no model.")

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
            self.say(self.run_ic705("status")[1] + f"\n!tx is {'allowed' if self.transmit else 'switched off in ic705.toml'}"
                     + ("" if copylog.status()["ok"] else "\n" + copylog.status()["text"]))
        elif word == "stop":
            if operator:
                self.stop_sending()
                self.say("Stopped.")
            else:
                self.say("Only an operator can do that.")
        elif word == "tx":
            if not self.transmit:
                self.say("NOT sent. Transmitting from this room is switched off (transmit = false in [matrix] of ic705.toml).")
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
                self.say("NOT sent. Transmitting from this room is switched off (transmit = false in [matrix] of ic705.toml).")
            elif not operator:
                self.say(f"NOT sent. {sender} is not an operator here.")
                self.hint = hint
            elif not hint or time.monotonic() - hint[1] > 60 * self.cfg["hint_minutes"]:
                self.say("NOT sent. There is no hint waiting (it is used up, out of date, or something new was received).")
            elif procedure.blanks(hint[0]):
                self.say(f"NOT sent. The hint has a blank to fill in: `{hint[0]}`. Send it yourself with !tx.")
            else:
                self.say(f"Sending the hint: `{hint[2]}`")
                self.outbox.put(("--tx", hint[0]))
                self.agent.note(f"The operator approved the hint with !ok, and it was sent on the air: `{hint[2]}`")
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
                    self.states["hints"] = None
            except Exception as e:      # the assistant is an extra: the bridge goes on without it
                reply = f"The assistant could not answer: {e}" if kind == "chat" else None
                print(f"assistant: {e}", file=sys.stderr, flush=True)
                if kind == "cw":
                    self.note("hints", str(e), f"The assistant could not give a hint: {e}")
            if reply:
                found = re.search(r"Hint:\s*`([^`]+)`", reply)
                if found:       # show it as it will be sent, prosigns and ending included: that is what !ok approves
                    import ic705
                    hint = " ".join(found.group(1).split())
                    will = ic705.check_cw(hint, ic705.load_config())
                    self.hint = (hint, time.monotonic(), will["text"])
                    reply = reply[:found.start(1)] + will["text"] + reply[found.end(1):]
                    if will["warning"]:
                        reply += f"\nNote: {will['warning']}"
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
            self.sending = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            out = self.sending.communicate()[0].strip()
            code, self.sending = self.sending.returncode, None
            self.say((("Sent. " if how == "--tx" else "Sounded, not transmitted. ") if code == 0 else "NOT sent. ") + out)

    def note(self, what, state, text, quiet_first=False):
        """Say something in the room when a state changes, not every time it is checked."""
        before = self.states.get(what)
        self.states[what] = state
        if state != before and not (quiet_first and before is None):
            self.say(text)

    def keep_running(self, job, again=60):
        """Run one of the bridge's jobs. If it fails the room hears of it, once for each error, and it is tried again."""
        while not self.stopping.is_set():
            try:
                return job()
            except Exception as e:
                traceback.print_exc()
                error = f"{type(e).__name__}: {e}"
                self.note(job.__name__, error, f"Error in the bridge ({job.__name__}): {error}")
                self.stopping.wait(again)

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

    # -- what the decoder copied -------------------------------------------

    def relay(self):
        """Post the copy log as it grows. One transmission is one message: it appears when a signal
        starts ("Receiving CW ..."), is filled in as the copy arrives, and is finished when the
        signal stops ("Received CW ..."). Our own sending is "Sent CW ..."."""
        old = {e["id"] for e in copylog.read(empty=True)}       # from before we started: not news
        posted, seen = {}, None                                 # id -> (the message to edit, what it shows)
        while not self.stopping.wait(0.25):
            try:
                stat = copylog.path().stat()
            except OSError:
                continue
            if (stat.st_mtime_ns, stat.st_size) == seen:
                continue
            seen = (stat.st_mtime_ns, stat.st_size)
            for e in copylog.read(empty=True):
                event, shown = posted.get(e["id"], (None, None))
                now = (e["kind"], e["text"], e["done"])
                text = e.get("sent") or e["text"]       # (of our own sending, what was really sent)
                if e["id"] in old or now == shown:
                    continue
                new = self.say_copy(e["kind"], text, e.get("freq"), more=not e["done"], edit=event,
                                    copied=e["text"] if "wrong" in e else None)
                event = event or new                # (every edit is of the first message, not of the last edit)
                posted[e["id"]] = (event, now)
                if e["done"] and e["kind"] == "rx" and event and self.agent and self.agent.cfg["english"] and text.strip():
                    self.meanings.put((e, event))
                if e["done"] and self.agent and text.strip():
                    where = f" ({e['freq']})" if e.get("freq") else ""
                    if e["kind"] == "rx":
                        self.hint = None            # a hint answers what was last received, and nothing later
                        self.asks.put(("cw", where, e["text"]))
                    else:
                        self.agent.note(f"Heard from our own radio ({'sent on the air' if e['kind'] == 'tx' else 'sidetone only, not transmitted'}){where}: `{text}`")

    def interpreter(self):
        """Add to received CW what it means in plain English, the same as the rig page shows."""
        import english
        import ic705
        while not self.stopping.is_set():
            try:
                e, event = self.meanings.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                said = english.meaning(e["id"], self.agent.cfg, ic705.callsign(ic705.load_config()))
            except Exception as err:    # an extra: the copy itself is already in the room
                print(f"No English for the copy: {err}", file=sys.stderr, flush=True)
                continue
            if said:
                self.say_copy(e["kind"], e["text"], e.get("freq"), edit=event, english=said)

    def watch_decoder(self):
        """Say it when copying stops, pauses, and goes on again."""
        self.stopping.wait(1)
        started = time.monotonic()
        while not self.stopping.is_set():
            s = copylog.status()
            if s["what"] == "gone" and time.monotonic() - started < 30:
                pass                                # it may be only now starting, as we are
            elif s["what"] != "mode" and self.states.get("copying") != "mode" or self.cfg["radio_notices"]:
                self.note("copying", s["what"], "The radio is in CW: copying again." if s["ok"] and self.states.get("copying") == "mode"
                          else "Copying again." if s["ok"] else s["text"], quiet_first=s["ok"])
            self.stopping.wait(1)

    LABELS = {      # while it is going on, and when it is over
        "rx": ("Receiving CW{where}", "Received CW{where}"),
        "tx": ("Sending CW{where}", "Sent CW{where}"),
        "sidetone": ("Sidetone{where}, not transmitted", "Sidetone{where}, not transmitted"),
    }

    def say_copy(self, kind, text, freq=None, more=False, edit=None, copied=None, english=None):
        """Copied CW, labelled so it cannot be taken for anything else said in the room, and so
        that our own sending is not taken for a station heard:
        Received CW (144.060): `CQ CQ CQ TEST`  /  Sent CW (144.060): `TEST`
        `copied` is what the decoder made of our own sending, if that is not what was sent;
        `english` is what received CW means, for a line of its own.
        Returns the message's id, for editing it later."""
        text = text.replace("`", "'")
        label = self.LABELS[kind][0 if more else 1].format(where=f" ({freq})" if freq else "")
        if text:
            plain = f"{label}: `{text}`" + (" …" if more else "")
            rich = f"{label}: <code>{html.escape(text)}</code>" + (" …" if more else "")
        elif more:
            plain = rich = f"{label} …"
        elif kind == "rx":
            plain = rich = f"A signal{' on ' + freq if freq else ''}, nothing copied."
        else:
            plain = rich = f"{label}: nothing copied."
        if copied is not None:
            copied = copied.replace("`", "'")
            plain += f" (decoded as `{copied}`)" if copied else " (nothing was decoded)"
            rich += f" (decoded as <code>{html.escape(copied)}</code>)" if copied else " (nothing was decoded)"
        if english:
            plain += f"\nIn English: {english}"
            rich += f"<br><em>In English: {html.escape(english)}</em>"
        print(plain, flush=True)
        try:
            return self.matrix.say(self.room, plain, False, rich, edit)
        except MatrixError as e:
            print(f"Could not post to the room: {e}", file=sys.stderr)
            return None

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
        jobs = [self.sender, self.relay, self.watch_decoder]
        if self.cfg.get("radio_notices", True):
            jobs.append(self.power)
        if self.agent:
            jobs += [self.assistant, self.interpreter]
            print(f"assistant: {self.agent.cfg['model']} at {self.agent.cfg['base_url']}", flush=True)
        for job in jobs:
            threading.Thread(target=self.keep_running, args=(job,), daemon=True).start()
        error = copylog.failure()       # a start is not news in the room, but why the last run died is
        if error:
            self.say(f"The harness restarted after an error: {error}. Its log says more.")
        since, wait = None, 1
        try:
            while not self.stopping.is_set():
                try:
                    first = since is None
                    since, messages = self.matrix.sync(since, self.room)
                    wait = 1
                    self.listening.set()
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
        p = self.sending
        self.stop_sending()
        if p:
            try:
                p.wait(10)              # it unkeys the radio and puts the power back
            except subprocess.TimeoutExpired:
                pass                    # its own watchdog unkeys the radio


def main(argv=None):
    argparse.ArgumentParser(description=__doc__.split("\n\n")[0]).parse_args(argv)
    bridge = Bridge(load_config())
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        bridge.run()
    except KeyboardInterrupt:
        pass
    except MatrixError as e:
        sys.exit(f"Matrix: {e}")


if __name__ == "__main__":
    main()
