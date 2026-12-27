#!/usr/bin/env python3
"""A local web page that shows the IC-705 live: ./web.py, then http://127.0.0.1:7050

One thread talks to the radio a few times a second and keeps a picture of its
state; the page gets that picture as a stream. Between polls the radio is
free, so ./ic705.py commands work while the page is open.

The page can do two things besides watch: switch the radio's spectrum scope on
(to draw it) and restore a preset. It cannot transmit.
"""

import argparse
import json
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import civ
import ic705
from civ import CivError

HERE = Path(__file__).resolve().parent
APP_FILES = {               # what makes the page installable as an app
    "/manifest.webmanifest": "application/manifest+json",
    "/sw.js": "text/javascript",
    "/icon.svg": "image/svg+xml",
    "/icon-192.png": "image/png",
    "/icon-512.png": "image/png",
}
BREAK_IN = {0: "OFF", 1: "SEMI", 2: "FULL"}
AGC = {1: "FAST", 2: "MID", 3: "SLOW"}


class Rig:
    """The poller and the state it publishes."""

    def __init__(self, cfg, port_path=None):
        self.cfg = cfg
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
        self.memories = {}
        self.job = None                # the running or last preset restore

    # -- publishing ----------------------------------------------------------

    def publish(self, **changes):
        with self.cond:
            self.state = {**self.state, **changes, "job": self.job, "t": time.time()}
            self.version += 1
            self.cond.notify_all()

    # -- the radio -----------------------------------------------------------

    def connect(self):
        path = self.port_path or self.cfg.get("port") or civ.find_port()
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
        memories = {}
        for group, ch in [(0, c) for c in range(100)] + [(100, c) for c in range(4)]:
            d = r.read(ic705.memory_addr(group, ch), timeout=0.3, retries=0)
            if d not in (None, ic705.MEMORY_BLANK):
                key = (civ.bytes_freq(d[1:6]), d[6])
                memories.setdefault(key, {"ch": f"{group:02d}/{ch:02d}" if group < 100 else "CALL",
                                          "name": d[-ic705.MEMORY_NAME:].decode("ascii", "replace").rstrip()})
        self.memories = memories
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

    def poll(self):
        r = self.radio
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
        """Leave the radio as we found it."""
        if self.radio and self.scope_on and self.radio.port.acquire(2):
            self.set_scope(False)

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

    def do_GET(self):
        if not self.local():
            return self.send(403, {"error": "local use only"})
        if self.path.split("?")[0] == "/":
            return self.send(200, (HERE / "rig.html").read_bytes(), "text/html; charset=utf-8")
        if self.path in APP_FILES:
            return self.send(200, (HERE / "pwa" / self.path[1:]).read_bytes(), APP_FILES[self.path])
        if self.path == "/api/info":
            cfg = self.rig.cfg
            return self.send(200, {"callsign": ic705.callsign(cfg), "tx_limits": cfg["tx"],
                                   "presets": self.rig.presets()})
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
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad request"})
        if self.path == "/api/scope":
            on = bool(body.get("on"))
            self.rig.jobs.put(lambda: self.rig.set_scope(on))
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
    p.add_argument("--port", type=int, default=7050)
    p.add_argument("--serial", help="serial port (default: found by USB name)")
    args = p.parse_args(argv)
    rig = Rig(cfg, args.serial)
    Handler.rig = rig
    threading.Thread(target=rig.run, daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    open_to_all = args.host in ("0.0.0.0", "")
    print(f"IC-705 rig page: http://{'127.0.0.1' if open_to_all else args.host}:{args.port}  (Ctrl-C to stop)", flush=True)
    if open_to_all:
        print(f"From your network: http://{lan_address()}:{args.port}  (no password: anyone there can load presets)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        rig.stop()


if __name__ == "__main__":
    main()
