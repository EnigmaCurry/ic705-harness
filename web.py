#!/usr/bin/env python3
"""A local web page that shows the IC-705 live: ./web.py, then http://127.0.0.1:7050

One thread talks to the radio a few times a second and keeps a picture of its
state; the page gets that picture as a stream. Between polls the radio is
free, so ./ic705.py commands work while the page is open.

Besides watching, the page can tune, change the mode and the receive settings
named in SETTABLE below, switch the radio's spectrum scope on, and restore a
preset. It changes no setting while the radio is transmitting.

With --transmit (or `transmit = true` under [web] in ic705.toml) it can also
send CW, and set what is in SETTABLE_TX. It sends only by running
`ic705.py cw TEXT --tx`, so the [tx] limits, the SWR stop and the watchdog all
apply; it has no way of its own to key the radio.
"""

import argparse
import errno
import json
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agent
import civ
import copylog
import english
import ic705
import qso
from civ import CivError

HERE = Path(__file__).resolve().parent
APP_FILES = {               # what makes the page installable as an app
    "/manifest.webmanifest": "application/manifest+json",
    "/sw.js": "text/javascript",
    "/icon.svg": "image/svg+xml",
    "/icon-192.png": "image/png",
    "/icon-512.png": "image/png",
}
# What the page may set, and to what.
SETTABLE = {
    "level": {n: range(256) for n in ("af", "rf", "sql", "nr-level", "nb-level", "pbt-inner", "pbt-outer", "cw-pitch",
                                      "key-speed", "bk-delay", "monitor-level")},
    "func": {"preamp": range(3), "agc": range(1, 4), "nb": range(2), "nr": range(2), "auto-notch": range(2),
             "manual-notch": range(2), "monitor": range(2), "dial-lock": range(2)},
    "radio": {"freq": range(30_000, 470_000_001), "mode": tuple(civ.MODE_CODES), "filter": range(1, 4), "data": range(2),
              "att": (0x00, 0x20)},
}
# The same, but only with --transmit: these decide whether or how strongly the radio transmits.
SETTABLE_TX = {
    "level": {n: range(256) for n in ("power", "mic", "comp-level")},
    "func": {"comp": range(2), "vox": range(2), "break-in": range(3)},
}
BREAK_IN = {0: "OFF", 1: "SEMI", 2: "FULL"}
AGC = {1: "FAST", 2: "MID", 3: "SLOW"}


class Rig:
    """The poller and the state it publishes."""

    def __init__(self, cfg, port_path=None, transmit=None):
        self.cfg = cfg
        self.transmit = bool(cfg.get("web", {}).get("transmit") if transmit is None else transmit)
        self.sending = None            # the running or last CW the page sent
        self.sender = None             # its `ic705.py cw` process, while it runs
        self.port_path = port_path
        self.state = {"link": "starting", "job": None}
        self.version = 0
        self.cond = threading.Condition()
        self.jobs = queue.Queue()      # things the page asked for, done by the poller thread
        self.radio = None
        self.slow_at = self.slower_at = 0.0
        self.slow = {}
        self.scope_on = False          # we switched the scope stream on
        self.scope_was = None          # the radio's own scope setting before we did
        self.scope_parse = {}
        self.sweep = None
        self.sweep_n = 0
        self.memories = {}             # (Hz, mode): {ch, name}, to name what the radio is tuned to
        self.channels = []             # the memory channels in use, for the page to choose from
        self.job = None                # the running or last preset restore
        self.wishes = {}               # (kind, name) -> (value, when): settings the page asked for
        self.model = cfg.get("matrix", {}).get("agent", {})        # the Matrix assistant's: it also puts copy into English
        self.english_wanted, self.english_failed = [], {}          # message ids; and why there is none
        self.english_busy = False
        self.refused = None            # the last one the radio would not take, for the page to say

    # -- publishing ----------------------------------------------------------

    def publish(self, **changes):
        with self.cond:
            self.state = {**self.state, **changes, "job": self.job, "refused": self.refused, "sending": self.sending, "t": time.time()}
            self.version += 1
            self.cond.notify_all()

    # -- the radio -----------------------------------------------------------

    def connect(self):
        path = self.port_path or os.environ.get("IC705_PORT") or self.cfg.get("port") or civ.find_port()
        if not path:
            raise CivError("no IC-705 serial port")
        port = civ.Port(path, lock_timeout=0.2)
        self.radio = civ.Radio(port, self.cfg.get("address", civ.RADIO_ADDR))
        self.slow_at = self.slower_at = 0.0

    def disconnect(self):
        if self.radio:
            try:
                self.radio.port.close()
            except OSError:
                pass
        self.radio = None

    def read_fast(self):
        r = self.radio
        s = {"freq_hz": r.freq()}
        s["mode"], s["filter"], s["data"] = r.mode()
        s["tx"] = r.transmitting()
        names = ("po", "swr", "alc") if s["tx"] else ("s",)
        s["meters"] = {n: r.meter(n) for n in names}
        sql = r.read([0x15, 0x01], timeout=0.3, retries=0)
        s["sql_open"] = bool(sql and sql[0])
        return s

    def read_slow(self):
        r = self.radio
        s = {"levels": {}, "funcs": {}}
        for name in civ.LEVELS:
            value = r.read([0x14, civ.LEVELS[name]], timeout=0.3, retries=0)
            if value is not None:
                s["levels"][name] = civ.unbcd(value)
        for name in civ.FUNCS:
            value = r.read([0x16, civ.FUNCS[name]], timeout=0.3, retries=0)
            if value is not None:
                s["funcs"][name] = value[0]
        one = lambda payload: (r.read(payload, timeout=0.3, retries=0) or b"\x00")[0]
        s["att"] = one([0x11])
        s["split"] = one([0x0F]) == 1
        s["ovf"] = bool(one([0x1A, 0x09]))
        s["battery"] = bool(one([0x1A, 0x0B]))
        s["scope_screen"] = bool(one([0x27, 0x10]))
        s["supply"] = {n: r.meter(n) for n in ("vd", "id")}
        s["volts"] = round(civ.interp(civ.METER_SCALES["vd"][1], s["supply"]["vd"]), 1)
        s["amps"] = round(civ.interp(civ.METER_SCALES["id"][1], s["supply"]["id"]), 2)
        s["menu"] = {}
        for n in (*ic705.KEYING_ITEMS, "0043"):
            value = r.read(bytes.fromhex("1a05" + n), timeout=0.3, retries=0)
            if value is not None:
                name = civ.menu_items().get(n, {}).get("name", n).split(" > ")[-1]
                s["menu"][name] = civ.menu_meaning(n, value.hex()) or value.hex()
        try:
            date, hhmm, off = (r.ask(bytes.fromhex(k)).hex() for k in
                               (ic705.CLOCK_DATE, ic705.CLOCK_TIME, ic705.CLOCK_OFFSET))
            s["clock"] = f"{date[:4]}-{date[4:6]}-{date[6:]} {hhmm[:2]}:{hhmm[2:]}"
        except CivError:
            s["clock"] = None
        return s

    def read_slower(self):
        """Things that rarely change: keyer memories, memory channel names."""
        r = self.radio
        keyer = []
        for n in range(1, 9):
            text = r.read([0x1A, 0x02, n], timeout=0.3, retries=0)
            keyer.append(text.decode("ascii", "replace").rstrip() if text else "")
        memories, channels = {}, []
        for group, ch in [(0, c) for c in range(100)] + [(100, c) for c in range(4)]:
            d = r.read(ic705.memory_addr(group, ch), timeout=0.3, retries=0)
            if d not in (None, ic705.MEMORY_BLANK):
                m = ic705.memory_data(group, ch, d)
                channels.append({"id": f"{group}/{ch}", "ch": f"{group:02d}/{ch:02d}" if group < 100 else "CALL", **m})
                memories.setdefault((m["freq_hz"], d[6]), {"ch": channels[-1]["ch"], "name": m["name"]})
        self.memories, self.channels = memories, channels
        return {"keyer": keyer}

    def read_scope(self, seconds):
        """Collect scope frames for a moment; keep the newest whole sweep."""
        r = self.radio
        sweeps = []
        frames = [f for f in r.unsolicited if f.data[:2] == b"\x27\x00"]
        r.unsolicited.clear()
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            f = r.recv(0.03)
            if f is not None and f.data[:2] == b"\x27\x00":
                frames.append(f)
        for f in frames:
            try:
                ic705.parse_scope(sweeps, self.scope_parse, f.data[2:])
            except (IndexError, KeyError, ValueError):
                self.scope_parse = {}
        if sweeps:
            (lo, hi), points = sweeps[-1]
            self.sweep_n += 1
            self.sweep = {"lo": lo, "hi": hi, "points": points, "n": self.sweep_n}

    def set_scope(self, on):
        r = self.radio
        if on and not self.scope_on:
            self.scope_was = r.read([0x27, 0x10])
            r.ask([0x27, 0x10, 0x01])
            r.ask([0x27, 0x11, 0x01])
            self.scope_on = True
        elif not on and self.scope_on:
            r.read([0x27, 0x11, 0x00])
            if self.scope_was == b"\x00":
                r.read([0x27, 0x10, 0x00])
            self.scope_on, self.sweep = False, None

    def wish(self, kind, name, value):
        """Ask for a setting. Only the newest value of each is kept, so a knob
        being turned never leaves a queue behind it."""
        with self.cond:
            self.wishes[kind, name] = (value, time.monotonic())

    def refuse(self, text):
        self.refused = {"n": (self.refused or {"n": 0})["n"] + 1, "text": text}

    def grant_wishes(self):
        with self.cond:
            wishes, self.wishes = self.wishes, {}
        # one the radio could not be asked for at the time is out of date
        wishes = {k: value for k, (value, at) in wishes.items() if time.monotonic() - at < 3}
        r = self.radio
        if wishes and r.transmitting():
            self.refuse("The radio is transmitting: nothing was changed.")
            return
        for (kind, name), value in wishes.items():
            try:
                if kind == "level":
                    r.set_level(name, value)
                    self.slow = {**self.slow, "levels": {**self.slow.get("levels", {}), name: r.level(name)}}
                    continue
                if kind == "func":
                    r.set_func(name, value)
                elif name == "freq":
                    r.set_freq(value)
                    continue
                elif name == "memory":
                    if value == "vfo":
                        r.ask([0x07])
                    else:
                        ic705.select_memory(r, *(int(x) for x in value.split("/")))
                elif name == "att":
                    r.ask([0x11, value])
                elif name == "mode":
                    r.set_mode(value)
                elif name == "filter":
                    r.set_mode(None, filt=value)
                elif name == "data":
                    r.set_mode(None, data=bool(value))
                self.slow_at = 0.0          # one of these can change others: read them all again
            except civ.Rejected:
                what = f"{value / 1e6:.5f} MHz" if name == "freq" else str(value) if name == "mode" else "that channel" if name == "memory" else name
                self.refuse(f"The radio refused {what}" + ("." if name == "freq" else " (perhaps not in this mode or band)."))

    def poll(self):
        r = self.radio
        self.grant_wishes()
        fast = self.read_fast()
        now = time.monotonic()
        if now >= self.slow_at:
            self.slow = {**self.slow, **self.read_slow()}
            self.slow_at = now + 2
            if self.scope_on and not self.slow["scope_screen"]:
                self.scope_on, self.sweep = False, None     # something else closed the scope
        if now >= self.slower_at:
            self.slow = {**self.slow, **self.read_slower()}
            self.slower_at = now + 30
        while True:
            try:
                self.jobs.get_nowait()()
            except queue.Empty:
                break
        if self.scope_on:
            self.read_scope(0.12)
        memory = self.memories.get((fast["freq_hz"], civ.MODE_CODES.get(fast["mode"])))
        return {**self.slow, **fast, "memory": memory, "scope": {"on": self.scope_on, "sweep": self.sweep}}

    def run(self):
        while True:
            try:
                if self.radio is None:
                    self.connect()                      # comes back holding the lock
                elif not self.radio.port.acquire(0.05):
                    self.publish(link="busy")           # an ./ic705.py command has the radio
                    time.sleep(0.1)
                    continue
                try:
                    self.radio.radio_id()
                except CivError:
                    self.publish(link="off")            # plugged in, but switched off or asleep
                    self.radio.port.release()
                    time.sleep(1)
                    continue
                state = self.poll()
                self.radio.port.release()
                self.publish(link="online", **state)
                time.sleep(0.03 if self.scope_on else 0.15)
            except PermissionError:
                self.disconnect()
                self.publish(link="no permission")
                time.sleep(3)
            except (CivError, OSError) as e:
                self.disconnect()
                self.publish(link="unplugged" if "no IC-705" in str(e) else "busy")
                time.sleep(1)

    def stop(self):
        """Leave the radio as we found it, and not transmitting."""
        sender = self.sender
        if sender and sender.poll() is None:
            self.stop_sending()
            try:
                sender.wait(10)
            except subprocess.TimeoutExpired:
                pass                    # its own watchdog unkeys the radio
        if self.radio and self.scope_on and self.radio.port.acquire(2):
            self.set_scope(False)

    # -- the copy log --------------------------------------------------------

    def watch_copy(self):
        """Tell the page when there is new copy, or English for it; it then asks for /api/copy."""
        meanings = None
        while True:
            try:
                now = english.path().stat().st_mtime_ns
            except OSError:
                now = None
            if now != meanings:         # (the Matrix bridge may have asked)
                meanings = now
                self.publish(english_n=time.time())
            try:
                n = int(copylog.path().stat().st_mtime * 1000)
            except OSError:
                n = 0
            status = copylog.status()
            trouble = "" if status["ok"] else status["text"]
            if (n, trouble) != (self.state.get("copy_n"), self.state.get("decoder")):
                self.publish(copy_n=n, decoder=trouble)
            time.sleep(0.3)

    # -- the copy in English -------------------------------------------------

    @property
    def can_english(self):
        return english.ready(self.model)

    def copy(self):
        """The copy log for the page, with the English there is. `english` is "" if the model
        could make nothing of it, and `english_state` says "wait" or why there is none."""
        log, meanings = copylog.read(100), english.known()
        with self.cond:
            for e in log:
                known = meanings.get(e["id"])
                if e["kind"] != "rx" or not e["done"]:
                    continue
                if known and known["text"] == e["text"]:
                    e["english"] = known["english"]
                elif e["id"] in self.english_wanted:
                    e["english_state"] = "wait"
                elif e["id"] in self.english_failed:
                    e["english_state"] = self.english_failed[e["id"]]
        return log

    def want_english(self, ids):
        """The page names messages it shows. The model is asked about one at a time, the newest first,
        and once: english.py keeps its answers."""
        meanings = english.known()
        have = {e["id"]: e for e in copylog.read(100) if e["kind"] == "rx" and e["done"] and e.get("text", "").strip()}
        with self.cond:
            new = [i for i in have if i in ids and i not in self.english_wanted
                   and meanings.get(i, {}).get("text") != have[i]["text"]]
            for i in new:
                self.english_failed.pop(i, None)
            self.english_wanted = sorted({*self.english_wanted, *new})
            start = bool(self.english_wanted) and not self.english_busy
            self.english_busy = self.english_busy or start
        if start:
            threading.Thread(target=self.ask_english, daemon=True).start()
        if new:
            self.publish(english_n=time.time())

    def ask_english(self):
        while True:
            with self.cond:
                if not self.english_wanted:
                    self.english_busy = False
                    return
                this = self.english_wanted[-1]
            failed = None
            try:
                english.meaning(this, self.model, ic705.callsign(self.cfg))
            except Exception as e:      # an extra: the page goes on without it
                failed = str(e)[:200] or "it failed"
                print(f"No English for the copy: {failed}", file=sys.stderr, flush=True)
            with self.cond:
                self.english_wanted.remove(this)
                if failed:
                    self.english_failed[this] = failed
            self.publish(english_n=time.time())

    # -- sending CW ----------------------------------------------------------

    def send_cw(self, text, how):
        """Run `ic705.py cw TEXT --tx` (or --sidetone) as its own process, one
        at a time. It holds the radio until it is done."""
        with self.cond:
            if self.sending and self.sending["running"]:
                return False
            n = (self.sending or {"n": 0})["n"] + 1
            self.sending = {"n": n, "text": text, "shown": ic705.check_cw(text, self.cfg)["text"], "how": how, "running": True, "ok": None, "output": ""}
        env = {**os.environ, **({"IC705_PORT": self.port_path} if self.port_path else {})}

        def work():
            try:
                # a session of its own: Ctrl-C here must not interrupt it while it unkeys the radio
                self.sender = subprocess.Popen([sys.executable, str(HERE / "ic705.py"), "cw", f"--{how}", "--", text], env=env,
                                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
                if self.sending.get("stop"):
                    self.stop_sending()
                out = self.sender.communicate()[0].strip()
                code = self.sender.returncode
            except OSError as e:
                out, code = str(e), 1
            self.sending = {**self.sending, "running": False, "ok": code == 0, "code": code, "output": out[-2000:]}
            self.slow_at = 0.0
            self.publish()
        self.publish()
        threading.Thread(target=work, daemon=True).start()
        return True

    def stop_sending(self):
        if self.sending and self.sending["running"]:
            self.sending["stop"] = True         # in case its process is only now being started
            if self.sender and self.sender.poll() is None:
                self.sender.send_signal(signal.SIGINT)      # ic705.py unkeys and restores power on the way out

    # -- presets -------------------------------------------------------------

    def presets(self):
        out = []
        for path in sorted(ic705.presets_dir().glob("*.json")):
            try:
                p = json.loads(path.read_text())
            except ValueError:
                continue
            out.append({"name": p["name"], "saved": p["saved"], "summary": p["summary"], "note": p["note"],
                        "memories": len(p.get("memories", {}))})
        return out

    def restore(self, name):
        """Run `ic705.py preset restore NAME` as its own process; the poller
        simply finds the radio busy until it is done."""
        if self.job and self.job["running"]:
            return False
        self.job = {"name": name, "running": True, "ok": None, "output": ""}
        self.publish()

        def work():
            done = subprocess.run([sys.executable, str(HERE / "ic705.py"), "preset", "restore", name],
                                  capture_output=True, text=True)
            self.job = {"name": name, "running": False, "ok": done.returncode == 0,
                        "output": (done.stdout + done.stderr).strip()[-4000:]}
            self.slow_at = self.slower_at = 0.0
            self.publish()
        threading.Thread(target=work, daemon=True).start()
        return True


def no_tx_process(client, server):
    """Does this connection come from a program that is kept from transmitting
    (IC705_NO_TX=1), such as the Matrix room's assistant? True if the process at
    the other end, or one it was started by, has that set. False if it does not,
    or is not on this machine or not ours to look at."""
    want = [socket.inet_aton(ip)[::-1].hex().upper() + f":{port:04X}" for ip, port in (client, server)]
    try:
        with open("/proc/net/tcp") as f:
            inode = next((p[9] for p in map(str.split, f) if p[1:3] == want), None)
    except OSError:
        return False
    if inode in (None, "0"):
        return False
    link = f"socket:[{inode}]"
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if not any(os.readlink(fd) == link for fd in (proc / "fd").iterdir()):
                continue
        except OSError:
            continue                # gone, or not ours
        pid = int(proc.name)
        while pid > 1:
            try:
                if any(v.startswith(b"IC705_NO_TX=") and v != b"IC705_NO_TX="
                       for v in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")):
                    return True
                pid = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
            except (OSError, ValueError):
                break
    return False


NOTES_LOCK = threading.Lock()


def read_notes():
    """The Notes page of the reference: notes.txt in the recordings folder."""
    path = copylog.folder() / "notes.txt"
    try:
        return {"text": path.read_text(encoding="utf-8", errors="replace"), "version": str(path.stat().st_mtime_ns)}
    except OSError:
        return {"text": "", "version": "0"}


def write_notes(text, version):
    """Replace the notes, if they are still the ones that were edited. Returns the HTTP status and the answer."""
    with NOTES_LOCK:
        now = read_notes()["version"]
        if version != now:
            return 409, {"error": "the notes were changed elsewhere", "version": now}
        try:
            copylog.replace(copylog.folder() / "notes.txt", text)
        except OSError as e:
            return 500, {"error": f"could not write the notes: {e.strerror}"}
        return 200, {"ok": True, **read_notes()}


class Handler(BaseHTTPRequestHandler):
    rig = None

    def log_message(self, *args):
        pass

    def local(self):
        """Only a page we served may talk to us: another web site open in the
        same browser must not be able to drive the radio. Such a site can point
        its own name at us, but the browser then sends that name; so we answer
        only to this machine, to the very address the request came in on, and
        to the names in ic705.toml ([web] names)."""
        host = self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]").lower()
        return (host in ("127.0.0.1", "localhost", "::1") or host == self.connection.getsockname()[0]
                or host in [n.lower() for n in self.rig.cfg.get("web", {}).get("names", [])])

    def send(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_audio(self, path):
        """A WAV file, or the part of it the browser asks for: it needs that to move about in it."""
        try:
            f = open(path, "rb")
        except (OSError, TypeError):
            return self.send(404, {"error": "there is no audio"})
        with f:
            size = os.fstat(f.fileno()).st_size
            first, last, code = 0, size - 1, 200
            asked = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
            if asked and any(asked.groups()):
                a, b = asked.groups()
                first, last = (int(a), min(int(b or last), last)) if a else (max(0, size - int(b)), last)
                code = 206
                if first > last:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(code)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(last - first + 1))
            self.send_header("Accept-Ranges", "bytes")
            if code == 206:
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            self.end_headers()
            f.seek(first)
            left = last - first + 1
            try:
                while left > 0 and (data := f.read(min(left, 65536))):
                    self.wfile.write(data)
                    left -= len(data)
            except OSError:
                pass                    # the browser has heard enough

    def do_GET(self):
        if not self.local():
            return self.send(403, {"error": "local use only"})
        if self.path.split("?")[0] == "/":
            return self.send(200, (HERE / "rig.html").read_bytes(), "text/html; charset=utf-8")
        if self.path.split("?")[0] == "/qso":
            return self.send(200, (HERE / "qso.html").read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/qso":
            return self.send(200, {"model": bool(qso.model_of(self.rig.cfg)),
                                   "contacts": [qso.shown(q, messages=False) for q in qso.everything()]})
        if m := re.fullmatch(rf"/api/qso/({qso.ID})(/audio\.wav)?", self.path):
            if m.group(2):
                return self.send_audio(qso.audio_path(m.group(1)))
            q = qso.load(m.group(1))
            return self.send(200, qso.shown(q)) if q else self.send(404, {"error": "no such contact"})
        if self.path in APP_FILES:
            return self.send(200, (HERE / "pwa" / self.path[1:]).read_bytes(), APP_FILES[self.path])
        if self.path == "/api/info":
            cfg = self.rig.cfg
            return self.send(200, {"callsign": ic705.callsign(cfg), "tx_limits": cfg["tx"], "transmit": self.rig.transmit, "english": self.rig.can_english,
                                   "presets": self.rig.presets()})
        if self.path == "/api/channels":
            return self.send(200, self.rig.channels)
        if self.path == "/api/reference":
            return self.send(200, (HERE / "reference.json").read_bytes())
        if self.path == "/api/prefixes":
            return self.send(200, (HERE / "prefixes.json").read_bytes())
        if self.path == "/api/notes":
            return self.send(200, read_notes())
        if self.path == "/api/copy":
            return self.send(200, self.rig.copy())
        if self.path == "/api/state":
            return self.send(200, self.rig.state)
        if self.path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            seen = -1
            try:
                while True:
                    with self.rig.cond:
                        self.rig.cond.wait_for(lambda: self.rig.version != seen, timeout=10)
                        seen, state = self.rig.version, self.rig.state
                    self.wfile.write(b"data: " + json.dumps(state).encode() + b"\n\n")
                    self.wfile.flush()
            except OSError:
                return
        self.send(404, {"error": "not found"})

    def do_POST(self):
        # The X-Rig header cannot be sent by a plain form or link on another
        # site, and the browser will not let a script there add it.
        if not self.local() or self.headers.get("X-Rig") != "1":
            return self.send(403, {"error": "local use only"})
        if no_tx_process(self.client_address, self.connection.getsockname()):
            return self.send(403, {"error": "not for a program that may not transmit (IC705_NO_TX)"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad request"})
        if self.path == "/api/scope":
            on = bool(body.get("on"))
            self.rig.jobs.put(lambda: self.rig.set_scope(on))
            return self.send(200, {"ok": True})
        if self.path == "/api/english":
            ids = body.get("ids") if isinstance(body, dict) else None
            if not isinstance(ids, list) or len(ids) > 10 or not all(type(i) is int for i in ids):
                return self.send(400, {"error": "not a list of messages"})
            if not self.rig.can_english:
                return self.send(403, {"error": "no model is set up ([matrix.agent] in ic705.toml)"})
            self.rig.want_english(ids)
            return self.send(200, {"ok": True})
        if self.path == "/api/notes":
            text, version = (body.get(k) if isinstance(body, dict) else None for k in ("text", "version"))
            if not isinstance(text, str) or len(text) > 100_000:
                return self.send(400, {"error": "not a text, or too long"})
            return self.send(*write_notes(text, version))
        if m := re.fullmatch(rf"/api/qso/({qso.ID})/(edit|describe|delete)", self.path):
            this, what = m.groups()
            if not qso.load(this):
                return self.send(404, {"error": "no such contact"})
            try:
                if what == "delete":
                    qso.delete(this)
                    return self.send(200, {"ok": True})
                if what == "describe":
                    model = qso.model_of(self.rig.cfg)
                    if not model:
                        return self.send(403, {"error": "no model is set up ([matrix.agent] in ic705.toml)"})
                    q = qso.describe(this, model)
                else:
                    if not isinstance(body, dict) or not body or not all(
                            k in qso.FIELDS and isinstance(v, str) and len(v) <= qso.FIELDS[k] for k, v in body.items()):
                        return self.send(400, {"error": "not something it can have, or too long"})
                    q = qso.edit(this, body)
            except agent.AgentError as e:
                return self.send(502, {"error": str(e)})
            except OSError as e:
                return self.send(500, {"error": f"could not write it: {e.strerror}"})
            return self.send(200, qso.shown(q)) if q else self.send(404, {"error": "no such contact"})
        if self.path == "/api/set":
            kind, name, value = (body.get(k) if isinstance(body, dict) else None for k in ("kind", "name", "value"))
            allowed = None
            if isinstance(kind, str) and isinstance(name, str):
                allowed = SETTABLE.get(kind, {}).get(name)
                if allowed is None and self.rig.transmit:
                    allowed = SETTABLE_TX.get(kind, {}).get(name)
            if (kind, name) == ("radio", "memory"):
                allowed = ("vfo", *(c["id"] for c in self.rig.channels))
            if allowed is None:
                return self.send(403, {"error": "the page cannot change that"})
            if type(value) not in (int, str) or value not in allowed:
                return self.send(400, {"error": "not a value it can have"})
            if self.rig.state["link"] not in ("online", "busy"):
                return self.send(409, {"error": "the radio is not there"})
            self.rig.wish(kind, name, value)
            return self.send(200, {"ok": True})
        if self.path == "/api/cw/check":        # sends nothing
            text = body.get("text") if isinstance(body, dict) else None
            if not isinstance(text, str) or len(text) > 300:
                return self.send(400, {"error": "not a text, or too long"})
            return self.send(200, ic705.check_cw(text, self.rig.cfg))
        if self.path == "/api/cw":
            text, how = (body.get(k) if isinstance(body, dict) else None for k in ("text", "how"))
            if not self.rig.transmit:
                return self.send(403, {"error": "transmitting from the page is switched off (web.py --transmit)"})
            if how not in ("tx", "sidetone") or not isinstance(text, str) or not text.strip() or len(text) > 300:
                return self.send(400, {"error": "nothing to send, or too long"})
            if self.rig.state["link"] != "online":
                return self.send(409, {"error": "the radio is busy or not there"})
            if not self.rig.send_cw(" ".join(text.split()), how):
                return self.send(409, {"error": "still sending"})
            return self.send(200, {"ok": True})
        if self.path == "/api/cw/stop":
            self.rig.stop_sending()
            return self.send(200, {"ok": True})
        if self.path == "/api/preset/restore":
            name = str(body.get("name", ""))
            if not re.fullmatch(r"[\w.-]+", name) or not ic705.preset_path(name).exists():
                return self.send(404, {"error": "no such preset"})
            if not self.rig.restore(name):
                return self.send(409, {"error": "a restore is already running"})
            return self.send(200, {"ok": True})
        self.send(404, {"error": "not found"})


def lan_address():
    """This machine's address on its network (nothing is sent to find it)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            return "this machine's address"


def main(argv=None):
    cfg = ic705.load_config()
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--host", default=cfg.get("web", {}).get("host", "127.0.0.1"),
                   help="address to listen on; 0.0.0.0 opens the page to your network (default: host in [web] of ic705.toml, or this machine only)")
    p.add_argument("--port", type=int, default=cfg.get("web", {}).get("port", 7050))
    p.add_argument("--serial", help="serial port (default: found by USB name)")
    p.add_argument("--transmit", action="store_true", default=bool(cfg.get("web", {}).get("transmit")),
                   help="let the page send CW and change transmit settings (default: transmit in [web] of ic705.toml, or not)")
    args = p.parse_args(argv)
    rig = Rig(cfg, args.serial, args.transmit)
    Handler.rig = rig
    threading.Thread(target=rig.run, daemon=True).start()
    threading.Thread(target=rig.watch_copy, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))       # leaves by the `finally` below
    while True:
        try:
            server = ThreadingHTTPServer((args.host, args.port), Handler)
            break
        except OSError as e:
            if e.errno != errno.EADDRNOTAVAIL:
                raise
            print(f"{args.host} is not an address of this machine yet; trying again in 10 s", flush=True)     # a VPN still starting
            time.sleep(10)
    server.daemon_threads = True
    open_to_all = args.host in ("0.0.0.0", "")
    print(f"IC-705 rig page: http://{'127.0.0.1' if open_to_all else args.host}:{args.port}  (Ctrl-C to stop)", flush=True)
    if open_to_all:
        print(f"From your network: http://{lan_address()}:{args.port}  (no password: anyone there can operate the radio)", flush=True)
    if args.transmit:
        print("The page can transmit: whoever opens it can send CW under your call sign.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)       # once is enough: let it put the radio back in receive
        rig.stop()


if __name__ == "__main__":
    # Started in the background by a shell script, a program is told to ignore SIGINT. It is
    # what stops a transmission here, so it must work however we were started.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    main()
