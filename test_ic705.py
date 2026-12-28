"""Tests against a pretend radio on a pseudo-terminal. No hardware needed.

    python3 -m unittest
"""

import contextlib
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

import civ
import copylog
import decoder
import ic705
import matrix
import procedure
import qso
import share
import web


class FakeRadio(threading.Thread):
    """Answers CI-V the way the IC-705 does, including echoing what it is sent."""

    def __init__(self):
        super().__init__(daemon=True)
        self.master, self.slave = os.openpty()   # slave kept open so the pty stays alive
        self.path = os.ttyname(self.slave)
        self.on = True
        self.transmitting = False
        self.keyed = []          # text given to the keyer
        self.tx_log = []         # (event, power level at the time)
        self.store = {           # command prefix -> value, read and written alike
            "03": civ.freq_bytes(7030000), "04": b"\x03\x01",
            "2500": civ.freq_bytes(7030000), "2501": civ.freq_bytes(14074000),
            "2600": b"\x03\x00\x01", "2601": b"\x01\x01\x02",
            "0f": b"\x00", "11": b"\x00", "1a06": b"\x00\x00",
            "140a": civ.bcd(255, 2), "140c": civ.bcd(85, 2), "1401": civ.bcd(40, 2),
            "1402": civ.bcd(255, 2), "1403": civ.bcd(0, 2),
            "1407": civ.bcd(128, 2), "1408": civ.bcd(128, 2), "1a03": b"\x09",
            "1602": b"\x00", "1612": b"\x02", "1622": b"\x00", "1640": b"\x00", "1647": b"\x00",
            "1502": civ.bcd(60, 2), "1511": civ.bcd(100, 2), "1512": civ.bcd(10, 2),
            "1513": civ.bcd(5, 2), "1514": civ.bcd(0, 2), "1515": civ.bcd(190, 2), "1516": civ.bcd(30, 2),
            "2710": b"\x01",
            "1a0201": b"CQ CQ DE N0CALL N0CALL K".ljust(70), "1a0202": b"QRL?".ljust(70), "1a0203": b" " * 70,
            "1a050001": b"\x01", "1a050002": b"\x00\x50", "1a050003": b"\x00",
            "1a050004": bytes.fromhex("20200101"),   # the calendar, not set
            "1a050005": bytes.fromhex("0022"),       # the time of day
        }
        self.ticking = "1a050003"  # a setting that changes by itself, like a clock
        self.start()

    def run(self):
        buf = b""
        while True:
            try:
                buf += os.read(self.master, 4096)
            except OSError:
                return
            frames, buf = civ.split_frames(buf)
            for f in frames:
                if not self.on:           # asleep: deaf to all but "power on"
                    self.on = f.data == b"\x18\x01"
                    continue
                if f.data == b"\x18\x00":
                    self.on = False
                os.write(self.master, civ.frame(f.data, f.dst, f.src))  # echo back
                for reply in self.answer(f.data):
                    os.write(self.master, civ.frame(reply, civ.CTRL_ADDR, civ.RADIO_ADDR))

    def answer(self, p):
        ok, ng = [bytes([civ.OK])], [bytes([civ.NG])]
        h = p.hex()
        if h == "1800":
            return ok
        if h == "1900":
            return [p + b"\xa4"]
        if h == "1c00":
            return [p + bytes([self.transmitting])]
        if h.startswith("1c00"):
            self.transmitting = bool(p[2])
            self.tx_log.append(("ptt", p[2], civ.unbcd(self.store["140a"])))
            return ok
        if p[0] == 0x17:
            if p[1:] == b"\xff":
                self.transmitting = False
            else:
                self.keyed.append(p[1:].decode())
                self.transmitting = self.store["1647"] != b"\x00"
                self.tx_log.append(("cw", p[1:].decode(), civ.unbcd(self.store["140a"])))
            return ok
        if p[0] == 0x05:
            self.store["03"] = self.store["2500"] = p[1:]
            return ok
        if p[0] == 0x06:
            self.store["04"] = p[1:]
            return ok
        if h.startswith("1a00") and len(h) == 12:
            return [p + self.store.get(h, b"\xff")]
        if h.startswith("1a00"):
            if p[6:] == b"\xff":
                self.store.pop(h[:12], None)     # cleared
            else:
                self.store[h[:12]] = p[6:]
            return ok
        if p[0] in (0x07, 0x08):
            self.selected = h
            return ok
        if h == "271101":
            sweep = [bytes.fromhex("2700" "00" "01" "02" "01") + civ.freq_bytes(7000000)
                     + civ.freq_bytes(7100000) + b"\x00",
                     bytes.fromhex("2700" "00" "02" "02") + bytes([10] * 20 + [120] + [10] * 20)]
            return ok + sweep * 3
        if h == "271100":
            return ok
        for n in range(len(h), 0, -2):
            key = h[:n]
            if key in self.store:
                if key == h:
                    if key == self.ticking:
                        self.store[key] = bytes([(self.store[key][0] + 1) % 100])
                    return [p + self.store[key]]
                if key.startswith("15"):
                    return ng
                if key == "1a03" and self.store[key] != p[n // 2:]:   # a new filter width centres the PBT
                    self.store["1407"] = self.store["1408"] = civ.bcd(128, 2)
                self.store[key] = p[n // 2:]
                return ok
        return ng


class Harness(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRadio()
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["IC705_PORT"] = self.fake.path
        os.environ["IC705_PRESETS"] = self.tmp.name
        os.environ["IC705_CONFIG"] = os.path.join(self.tmp.name, "none.toml")
        os.environ["IC705_RECORDINGS"] = self.tmp.name

    def tearDown(self):
        os.close(self.fake.slave)
        os.close(self.fake.master)
        self.tmp.cleanup()

    def run_cli(self, *argv):
        """Return (output, exit message or None)."""
        out, err = io.StringIO(), None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                ic705.main(list(argv))
            except SystemExit as e:
                err = e.code
        return out.getvalue(), err

    def test_frames(self):
        self.assertEqual(civ.freq_bytes(145500000).hex(), "0000504501")
        self.assertEqual(civ.bytes_freq(bytes.fromhex("0000504501")), 145500000)
        frames, rest = civ.split_frames(bytes.fromhex("fefee0a4fbfd" "fefe00a400"))
        self.assertEqual(frames, [civ.Frame(0xE0, 0xA4, b"\xfb")])
        self.assertEqual(rest.hex(), "fefe00a400")

    def test_parse_freq(self):
        for text, hz in (("14074000", 14074000), ("7030k", 7030000), ("14.074M", 14074000), ("7.03", 7030000)):
            self.assertEqual(ic705.parse_freq(text), hz)

    def test_freq_and_mode(self):
        self.assertEqual(self.run_cli("freq")[0].strip(), "7.030000 MHz")
        self.assertEqual(self.run_cli("freq", "14.060M")[0].strip(), "14.060000 MHz")
        self.assertEqual(self.run_cli("mode", "usb", "--filter", "2", "--data")[0].strip(), "USB-D filter 2")

    def test_status_and_set(self):
        out, err = self.run_cli("status", "--json")
        self.assertIsNone(err)
        self.assertEqual(json.loads(out)["freq_hz"], 7030000)
        self.assertIn("20 wpm", self.run_cli("set", "key-speed", "20wpm")[0])
        self.assertIn("50%", self.run_cli("set", "af", "50%")[0])
        self.assertIn("S4", self.run_cli("meter", "s")[0])

    def run_json(self, *argv):
        """Return (the JSON object, exit status)."""
        out, status = self.run_cli(*argv, "--json")
        return json.loads(out), status or 0

    def test_json_results(self):
        self.assertEqual(self.run_json("freq", "14.060M"), ({"freq_hz": 14060000}, 0))
        self.assertEqual(json.loads(self.run_cli("--json", "freq")[0]), {"freq_hz": 14060000})   # before it, too
        self.assertEqual(self.run_json("mode")[0], {"mode": "CW", "filter": 1, "data": False})
        self.assertEqual(self.run_json("set", "af", "50%")[0]["af"],
                         {"value": 50, "unit": "%", "raw": 128, "text": "50% (raw 128)"})
        self.assertIs(self.run_json("get", "split")[0]["split"]["value"], False)
        self.assertIsNone(self.run_json("get", "comp")[0].get("comp"))
        self.assertEqual(self.run_json("status")[0]["readings"]["af"]["value"], 50)
        self.assertEqual(self.run_json("meter", "s")[0]["s"]["value"], "S4")
        self.assertEqual(len(self.run_json("meter", "s", "--watch", "0.1", "--interval", "0.1")[0]["samples"][0]), 2)
        self.assertEqual(self.run_json("raw", "19", "00")[0], {"reply": "a4"})
        self.assertEqual(self.run_json("keyer", "2")[0], {"M2": "QRL?"})
        self.assertEqual(self.run_json("memory", "write", "5", "BKG")[0]["name"], "BKG")
        self.assertEqual([c["channel"] for c in self.run_json("memory", "list")[0]["channels"]], [5])
        self.assertIn("levels", self.run_json("params")[0])
        self.assertEqual(self.run_json("scope", "--seconds", "0.5")[0]["peaks"], [{"freq_hz": 7050000, "value": 120.0}])
        self.assertEqual(self.run_json("sweep", "7.000M", "7.010M", "--dwell", "0")[0]["points"], 11)

    def test_json_presets(self):
        self.assertEqual(self.run_json("preset", "save", "home", "--menu-max", "5", "--no-memories")[0]["name"], "home")
        self.assertEqual(self.run_json("preset", "list")[0]["presets"][0]["name"], "home")
        self.run_cli("set", "af", "90%")
        self.assertEqual(len(self.run_json("preset", "diff", "home")[0]["settings"]), 1)
        self.assertTrue(self.run_json("preset", "restore", "home", "--dry-run")[0]["dry_run"])
        self.assertEqual(self.run_json("preset", "restore", "home")[0]["restored_settings"], 1)
        self.assertEqual(self.run_json("preset", "restore", "home")[0]["restored_settings"], 0)

    def test_json_errors_and_exit_status(self):
        for argv, words in ((["set", "nb", "maybe"], "does not take"), (["set", "af", "loud"], "does not take"),
                            (["set", "split", "2"], "does not take"), (["set", "nope", "1"], "Unknown parameter"),
                            (["raw", "zz"], "Not hex"), (["menu", "1", "zz"], "Not hex"),
                            (["analyze", "nope.wav"], "no such file"), (["monitor"], "--seconds"),
                            (["stream"], "without --json"), (["cw", "CQ"], "--tx")):
            result, status = self.run_json(*argv)
            self.assertIn(words, result["error"])
            self.assertEqual((result["kind"], status), ("failed", 1))
        self.assertEqual(self.fake.tx_log, [])
        self.fake.on = False
        result, status = self.run_json("freq")
        self.assertEqual((result["kind"], status), ("no-radio", 3))
        p = subprocess.run([sys.executable, ic705.__file__, "freq"], capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (3, ""))
        self.assertIn("does not answer", p.stderr)

    def test_json_transmit(self):
        result, status = self.run_json("cw", "e_", "--sidetone", "--wpm", "40")
        self.assertEqual((result["how"], result["text"], status), ("sidetone", "E", 0))
        self.assertEqual(self.run_json("cw", "e", "--dry-run")[0]["how"], "rehearsed")
        self.assertFalse([e for e in self.fake.tx_log if e[0] == "ptt" and e[1]])
        result = self.run_json("cw", "e", "--tx")[0]
        self.assertEqual((result["how"], result["power_pct"], result["freq_hz"]), ("transmitted", 10, 7030000))
        self.assertFalse(self.fake.transmitting)
        result = self.run_json("ptt", "--tx", "--seconds", "0.5")[0]
        self.assertIn("swr", result["peak"])
        with unittest.mock.patch.dict(os.environ, IC705_NO_TX="1"):
            self.assertIn("switched off", self.run_json("cw", "e", "--tx")[0]["error"])

    def test_raw_never_transmits(self):
        for words in (["1c", "00", "01"], ["17", "41"], ["1c", "01", "02"]):
            self.assertIn("does not transmit", self.run_cli("raw", *words)[1])
        self.assertEqual(self.fake.tx_log, [])
        self.assertEqual(self.run_cli("raw", "19", "00")[0].strip(), "a4")

    def test_preset_round_trip(self):
        out, err = self.run_cli("preset", "save", "home", "--menu-max", "5")
        self.assertIsNone(err, out)
        with open(os.path.join(self.tmp.name, "home.json")) as f:
            saved = json.load(f)
        self.assertIn(self.fake.ticking, saved["skip"])
        self.assertIn("1a050004", saved["skip"])
        self.assertIn("1a050005", saved["skip"])
        self.assertIn("Already matches", self.run_cli("preset", "restore", "home")[0])
        # mess the radio up: frequency, a level, a function, a menu item
        self.run_cli("freq", "3.5M")
        self.run_cli("set", "af", "90%")
        self.run_cli("set", "nb", "on")
        self.run_cli("raw", "1a", "05", "00", "02", "00", "99")
        out, _ = self.run_cli("preset", "diff", "home")
        self.assertIn("4 setting(s) differ", out)
        out, _ = self.run_cli("preset", "restore", "home", "--dry-run")
        self.assertIn("would be written", out)
        self.assertEqual(self.fake.store["1a050002"].hex(), "0099")
        out, err = self.run_cli("preset", "restore", "home")
        self.assertIsNone(err, out)
        self.assertIn("Restored 4 of 4", out)
        self.assertEqual(self.fake.store["2500"], civ.freq_bytes(7030000))
        self.assertEqual(self.fake.store["1a050002"].hex(), "0050")
        self.assertEqual(self.fake.store["1622"], b"\x00")

    def test_preset_restores_pbt_with_filter_width(self):
        self.run_cli("raw", "1a", "03", "28")
        self.run_cli("raw", "14", "07", "00", "33")
        self.run_cli("raw", "14", "08", "00", "44")
        self.run_cli("preset", "save", "narrow", "--menu-max", "5")
        self.run_cli("raw", "1a", "03", "09")
        self.assertEqual(self.fake.store["1407"], civ.bcd(128, 2))
        out, err = self.run_cli("preset", "restore", "narrow")
        self.assertIsNone(err, out)
        self.assertIn("Restored 3 of 3", out)
        self.assertEqual(self.fake.store["1407"], civ.bcd(33, 2))
        self.assertEqual(self.fake.store["1408"], civ.bcd(44, 2))

    def test_call_sign_comes_from_config(self):
        with open(os.environ["IC705_CONFIG"], "w") as f:
            f.write('callsign = "n0call"\n')
        self.run_cli("keyer", "3", "tu 73 de {call}")
        self.assertEqual(self.fake.store["1a0203"].rstrip(), b"TU 73 DE N0CALL")
        out, err = self.run_cli("preset", "save", "club", "--menu-max", "5")
        self.assertIsNone(err, out)
        with open(os.path.join(self.tmp.name, "club.json")) as f:
            text = f.read()
        self.assertNotIn("N0CALL", text)
        self.assertIn("text:CQ CQ DE {call} {call} K", text)
        self.assertIn("0 setting(s) differ", self.run_cli("preset", "diff", "club")[0])
        # change the call sign in the config: restoring the preset puts the new one in the radio
        with open(os.environ["IC705_CONFIG"], "w") as f:
            f.write('callsign = "W1AW"\n')
        out, err = self.run_cli("preset", "restore", "club")
        self.assertIsNone(err, out)
        self.assertEqual(self.fake.store["1a0201"].rstrip(), b"CQ CQ DE W1AW W1AW K")
        # with no call sign set, a preset that needs one is refused
        os.remove(os.environ["IC705_CONFIG"])
        self.assertIn("ic705.toml", self.run_cli("preset", "diff", "club")[1])

    def test_memory_channel(self):
        out, err = self.run_cli("memory", "write", "5", "BKG")
        self.assertIsNone(err, out)
        self.assertIn("7.030000 MHz  CW filter 1  BKG", out)
        self.assertEqual(len(self.fake.store["1a0000000005"]), 111)
        self.assertIn("in use", self.run_cli("memory", "write", "5", "OTHER")[1])
        self.assertIn("00/05", self.run_cli("memory", "list")[0])
        self.assertIsNone(self.run_cli("memory", "select", "5")[1])
        self.assertEqual(self.fake.selected, "080005")

    def test_power_off_and_on(self):
        out, err = self.run_cli("power", "off")
        self.assertIsNone(err, out)
        self.assertIn("is off", out)
        self.assertFalse(self.fake.on)
        self.assertIn("does not answer", self.run_cli("freq")[1])
        out, err = self.run_cli("power", "on")
        self.assertIsNone(err, out)
        self.assertIn("is on", out)
        self.assertIn("already on", self.run_cli("power", "on")[0])

    def test_preset_ends_on_memory_channel(self):
        self.assertIn("is empty", self.run_cli("preset", "save", "club", "--memory", "5", "--menu-max", "5")[1])
        self.run_cli("memory", "write", "5", "BKG")
        out, err = self.run_cli("preset", "save", "club", "--memory", "5", "--menu-max", "5")
        self.assertIsNone(err, out)
        self.assertEqual(self.fake.selected, "080005")
        self.run_cli("memory", "vfo")
        self.run_cli("set", "af", "90%")
        out, err = self.run_cli("preset", "restore", "club")
        self.assertIsNone(err, out)
        self.assertIn("Restored 1 of 1", out)
        self.assertEqual(self.fake.selected, "080005")
        self.run_cli("memory", "vfo")
        self.assertIn("Already matches", self.run_cli("preset", "restore", "club")[0])
        self.assertEqual(self.fake.selected, "080005")

    def test_menu_names(self):
        self.assertEqual(civ.key_name("1a050125"), "0125 SET > Connectors > USB SEND/Keying > USB SEND")
        self.assertEqual(civ.menu_meaning("0125", "02"), "USB (A) RTS")
        self.assertEqual(civ.menu_meaning("0043", "05"), "30 min")
        self.fake.store["1a050125"] = b"\x02"
        out, err = self.run_cli("menu", "usb", "send")
        self.assertIsNone(err, out)
        self.assertIn("0125  SET > Connectors > USB SEND/Keying > USB SEND: 02 (USB (A) RTS)", out)
        self.run_cli("menu", "125", "00")
        self.assertEqual(self.fake.store["1a050125"], b"\x00")

    def test_preset_holds_memory_channels(self):
        self.run_cli("memory", "write", "5", "BKG")
        out, err = self.run_cli("preset", "save", "all", "--menu-max", "5")
        self.assertIsNone(err, out)
        self.assertIn("1 memory channels", out)
        saved = dict(self.fake.store)
        # change one, add one
        self.run_cli("freq", "7.1M")
        self.run_cli("memory", "write", "5", "CHANGED", "--force")
        self.run_cli("memory", "write", "6", "NEW")
        self.run_cli("freq", "7.03M")
        out, _ = self.run_cli("preset", "diff", "all")
        self.assertIn("1 memory channel(s) differ; 1 in use that the preset does not have", out)
        out, err = self.run_cli("preset", "restore", "all")
        self.assertIsNone(err, out)
        self.assertEqual(self.fake.store["1a0000000005"], saved["1a0000000005"])
        self.assertIn("1a0000000006", self.fake.store)            # the new one is left alone...
        out, err = self.run_cli("preset", "restore", "all", "--exact")
        self.assertIsNone(err, out)
        self.assertNotIn("1a0000000006", self.fake.store)         # ...unless --exact
        # a channel cleared since the save comes back
        del self.fake.store["1a0000000005"]
        self.run_cli("preset", "restore", "all")
        self.assertEqual(self.fake.store["1a0000000005"], saved["1a0000000005"])

    def test_scope(self):
        out, err = self.run_cli("scope", "--seconds", "0.5")
        self.assertIsNone(err, out)
        self.assertIn("3 sweeps of 41 points", out)
        self.assertIn("7.000000 MHz |", out)          # fixed mode: lower and upper edge
        self.assertIn("| 7.100000 MHz", out)
        self.assertIn("7.050000 MHz   120.0", out)    # the one strong signal, mid-span

    def test_sweep_restores_frequency(self):
        out, err = self.run_cli("sweep", "7.000M", "7.010M", "--step", "1k", "--dwell", "0")
        self.assertIsNone(err, out)
        self.assertEqual(self.fake.store["03"], civ.freq_bytes(7030000))

    def test_cw_refuses_without_tx(self):
        _, err = self.run_cli("cw", "CQ")
        self.assertIn("--tx", err)
        self.assertEqual(self.fake.tx_log, [])

    def test_cw_sidetone_does_not_transmit(self):
        self.fake.store["1647"] = b"\x01"   # break-in was on
        out, err = self.run_cli("cw", "e e", "--sidetone", "--wpm", "40")
        self.assertIsNone(err, out)
        self.assertEqual(self.fake.keyed, ["E E"])
        self.assertFalse(self.fake.transmitting)
        self.assertEqual(self.fake.store["1647"], b"\x01")   # put back

    def test_interrupt_stops_cw_even_if_started_ignoring_it(self):
        import subprocess
        # a shell script starts a program in the background with SIGINT ignored, and what that starts inherits it
        p = subprocess.Popen([sys.executable, ic705.__file__, "cw", "CQ CQ CQ CQ CQ DE TEST TEST TEST", "--tx"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN))
        end = time.monotonic() + 10
        while not self.fake.transmitting and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(self.fake.transmitting)
        asked = time.monotonic()
        p.send_signal(signal.SIGINT)
        p.communicate(timeout=8)
        self.assertLess(time.monotonic() - asked, 3)
        self.assertNotEqual(p.returncode, 0)
        self.assertFalse(self.fake.transmitting)
        self.assertEqual(self.fake.store["140a"], civ.bcd(255, 2))

    def test_cw_tx_caps_power_and_ends_in_receive(self):
        out, err = self.run_cli("cw", "TEST", "--tx", "--wpm", "40")
        self.assertIsNone(err, out)
        self.assertIn("Back in receive", out)
        event, text, power = self.fake.tx_log[0]
        self.assertEqual((event, text), ("cw", "TEST ^BK"))
        self.assertLessEqual(power, 26)                       # 10% of 255
        self.assertFalse(self.fake.transmitting)
        self.assertEqual(civ.unbcd(self.fake.store["140a"]), 255)  # power put back
        self.assertEqual(self.fake.store["1647"], b"\x00")         # break-in put back

    def test_r_r_sends_a_proper_roger(self):
        self.assertEqual(ic705.split_rogers("R R TU 73"), [("text", "R"), ("roger", ""), ("text", "TU 73")])
        self.assertEqual(ic705.split_rogers("R R R R"), [("text", "R"), ("roger", ""), ("text", "R"), ("roger", "")])
        self.assertEqual(ic705.split_rogers("CQ R"), [("text", "CQ R")])
        self.assertEqual(ic705.split_rogers("R~ TU"), [("roger", ""), ("text", "TU")])
        self.assertEqual(ic705.split_rogers("TU R~ R~"), [("text", "TU"), ("roger", ""), ("roger", "")])
        self.assertEqual(ic705.split_rogers("R R~"), [("text", "R"), ("roger", "")])
        self.assertIn("Cannot send '~'", self.run_cli("cw", "TU~ R", "--dry-run")[1])
        self.assertEqual(ic705.split_rogers("RR R"), [("text", "RR R")])
        events = []

        class Key:          # stands in for the RTS line of the radio's second serial port
            def __init__(self, path):
                events.append(("open", self_fake.transmitting, civ.unbcd(self_fake.store["140a"])))

            def down(self):
                events.append(("down", time.monotonic()))

            def up(self):
                events.append(("up", time.monotonic()))

            def close(self):
                events.append(("close", 0))

        self_fake, real = self.fake, ic705.KeyLine
        ic705.KeyLine = Key
        os.environ["IC705_KEY_PORT"] = self.fake.path
        try:
            out, err = self.run_cli("cw", "R R TU", "--tx", "--wpm", "40")
        finally:
            ic705.KeyLine = real
            del os.environ["IC705_KEY_PORT"]
        self.assertIsNone(err, out)
        self.assertIn("proper Roger", out)
        self.assertIn("Back in receive", out)
        self.assertEqual(self.fake.keyed, ["R", "TU"])                 # the radio's keyer sends the rest
        self.assertLessEqual(events[0][2], 26)                         # the key line is opened with power already capped
        downs = [e[1] for e in events if e[0] == "down"]
        ups = [e[1] for e in events if e[0] == "up"]
        held = sorted(u - d for d, u in zip(downs, [u for u in ups if u > downs[0]]))
        self.assertEqual(len(downs), 3)                                # dit, the long dah, dit
        self.assertAlmostEqual(held[-1], 2.0, delta=0.3)
        self.assertLess(held[1], 0.1)
        self.assertEqual(events[-1][0], "close")
        self.assertEqual(civ.unbcd(self.fake.store["140a"]), 255)      # power put back

    def test_proper_roger_counts_toward_the_time_limit(self):
        os.environ["IC705_KEY_PORT"] = self.fake.path
        try:
            out, err = self.run_cli("cw", " ".join(["R R"] * 12), "--tx", "--wpm", "40")
        finally:
            del os.environ["IC705_KEY_PORT"]
        self.assertIn("the limit is", str(err))
        self.assertEqual(self.fake.tx_log, [])

    def test_tx_limits(self):
        self.assertIn("over the limit", self.run_cli("ptt", "--tx", "--seconds", "1", "--power", "50")[1])
        self.assertIn("limit is", self.run_cli("ptt", "--tx", "--seconds", "600")[1])
        self.assertIn("Refusing", self.run_cli("ptt", "--seconds", "1")[1])
        self.assertEqual(self.fake.tx_log, [])

    def test_ptt(self):
        out, err = self.run_cli("ptt", "--tx", "--seconds", "0.5", "--power", "5")
        self.assertIsNone(err, out)
        self.assertEqual(self.fake.tx_log[0][:2], ("ptt", 1))
        self.assertEqual(self.fake.tx_log[0][2], 12)          # 5% of 255
        self.assertFalse(self.fake.transmitting)

    def test_rehearsal_keys_nothing(self):
        for argv in (["cw", "TEST", "--dry-run"], ["ptt", "--dry-run", "--seconds", "1"]):
            out, err = self.run_cli(*argv)
            self.assertIsNone(err, out)
            self.assertIn("REHEARSAL", out)
            self.assertIn("Back in receive", out)
        # only "PTT off" was ever sent, and at the capped power; then power went back
        self.assertEqual({e[:2] for e in self.fake.tx_log}, {("ptt", 0)})
        self.assertTrue(all(e[2] <= 26 for e in self.fake.tx_log))
        self.assertEqual(self.fake.keyed, [])
        self.assertEqual(civ.unbcd(self.fake.store["140a"]), 255)

    def test_ptt_stops_on_high_swr(self):
        self.fake.store["1512"] = civ.bcd(200, 2)     # about 5:1
        started = time.monotonic()
        out, err = self.run_cli("ptt", "--tx", "--seconds", "10")
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("Back in receive", out)
        self.assertFalse(self.fake.transmitting)

    def test_a_message_gets_an_ending(self):
        for text, sent, added in (
                ("cq de n0call", "CQ DE N0CALL K", "K"), ("cq de n0call/p", "CQ DE N0CALL/P K", "K"),
                ("ur 599 in ut", "UR 599 IN UT <BK>", "<BK>"), ("n0call de w1aw", "N0CALL DE W1AW <BK>", "<BK>"),
                ("tu 73 sk", "TU 73 <SK>", None), ("w1aw de n0call kn", "W1AW DE N0CALL <KN>", None),
                ("bk ur 599 bk", "<BK> UR 599 <BK>", None), ("ur 599 ar", "UR 599 +", None),
                ("qth ar bk", "QTH AR <BK>", None), ("ur 599 in ar hr", "UR 599 IN AR HR <BK>", "<BK>"),      # Arkansas
                ("ar", "+", None), ("de n0call test ar", "DE N0CALL TEST +", None),                       # end of message
                ("test ar_", "TEST AR", None),
                ("ur 599 <ar>", "UR 599 +", None), ("a <bt> b k", "A = B K", None), ("<as>", "<AS>", None),
                ("agn?", "AGN?", None), ("qrz", "QRZ", None), ("73 e e", "73 E E", None), ("r r", "R R", None), ("r~", "R~", None),
                ("name is_", "NAME IS", None), ("name is _", "NAME IS", None), ("_", "", None), ("", "", None)):
            self.assertEqual(procedure.prepare(text, "N0CALL"), (sent, added), text)
        self.assertEqual(procedure.prepare("ur 599 bk ut", "N0CALL", auto_end=False), ("UR 599 <BK> UT", None))
        self.assertEqual(procedure.prepare("test"), ("TEST <BK>", "<BK>"))         # no call sign set
        self.assertEqual(procedure.blanks("<NAME> <bk> <AR>"), ["<NAME>"])
        self.assertIn("Cannot send", self.run_cli("cw", "A_B", "--dry-run")[1])
        self.assertIn("Cannot send", self.run_cli("cw", "<NAME>", "--dry-run")[1])

    def test_prosigns_go_to_the_keyer_as_one_character(self):
        self.assertEqual(ic705.keyer_chunks("E" * 27 + " <SK>"), [["E" * 27 + " ", "E" * 27 + " "], ["^SK", "<SK>"]])     # not cut in two
        self.assertAlmostEqual(ic705.morse_seconds("<KN>", 12), ic705.morse_seconds("Y", 12) + 0.2)      # a dit and its gap more, less 2 for a dah
        self.assertIsNone(self.run_cli("cw", "tu <as> sk", "--sidetone", "--wpm", "40")[1])
        self.assertEqual(self.fake.keyed, ["TU ^AS ^SK"])
        self.assertEqual(copylog.last_sending()["text"], "TU <AS> <SK>")

    def test_auto_end_can_be_switched_off(self):
        with open(os.environ["IC705_CONFIG"], "w") as f:
            f.write('callsign = "N0CALL"\n[cw]\nauto_end = false\n')
        self.assertEqual(self.run_json("cw", "e", "--dry-run")[0]["text"], "E")

    def test_identification_is_asked_for(self):
        with open(os.environ["IC705_CONFIG"], "w") as f:
            f.write('callsign = "N0CALL"\n')
        warned = lambda text, how="--dry-run": self.run_json("cw", text, how, "--wpm", "48")[0]["warning"]
        self.assertIn("last 10 minutes", warned("E"))
        self.assertIsNone(warned("QRL?"))
        self.assertIsNone(warned("DE N0CALL"))                      # rehearsed: that did not identify us
        self.assertIn("last 10 minutes", warned("E"))
        self.assertIsNone(warned("N0CALL", "--sidetone"))
        self.assertIn("last 10 minutes", warned("E"))
        self.assertIsNone(warned("N0CALL", "--tx"))
        self.assertIsNone(warned("E"))
        self.assertIn("without your call sign", warned("73 SK"))
        os.unlink(copylog.folder() / "identified.json")
        copylog.add(id=1, t=time.time() - 700, kind="tx", text="DE N0CALL", done=True)
        copylog.add(id=2, t=time.time(), kind="rx", text="N0CALL DE W1AW", done=True)
        self.assertIn("last 10 minutes", warned("E"))
        copylog.add(id=3, t=time.time(), kind="tx", text="DEN0 CALL", done=True)     # sent with a key, as it was copied
        self.assertIsNone(warned("E"))

    def test_cw_long_text_goes_in_parts_of_30(self):
        out, err = self.run_cli("cw", "E" * 31, "--tx", "--wpm", "48")
        self.assertIsNone(err, out)
        self.assertEqual(self.fake.keyed, ["E" * 30, "E ^BK"])
        self.assertFalse(self.fake.transmitting)

    def test_killed_harness_leaves_radio_in_receive(self):
        env = dict(os.environ, IC705_PORT=self.fake.path)
        p = subprocess.Popen([sys.executable, ic705.__file__, "ptt", "--tx", "--seconds", "20"], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 5
        while not self.fake.transmitting and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(self.fake.transmitting)
        p.send_signal(signal.SIGKILL)
        p.wait()
        time.sleep(1.5)
        self.assertFalse(self.fake.transmitting)                      # the watchdog unkeyed it
        self.assertEqual(civ.unbcd(self.fake.store["140a"]), 255)     # and put the power back

    def test_ptt_refuses_when_already_transmitting(self):
        self.fake.transmitting = True
        self.assertIn("already transmitting", self.run_cli("ptt", "--tx", "--seconds", "1")[1])
        self.assertTrue(self.fake.transmitting)


class ActiveRecording(unittest.TestCase):
    """Recording only while there is a signal."""

    def blocks(self):
        import array
        import math
        import random
        rnd = random.Random(1)
        noise = array.array("h", [int(rnd.gauss(0, 400)) for _ in range(ic705.BLOCK)]).tobytes()
        tone = array.array("h", [int(3000 * math.sin(i * 2 * math.pi * 600 / 48000)) for i in range(ic705.BLOCK)]).tobytes()
        return noise, tone, bytes(ic705.BLOCK * 2)

    def run_through(self, sequence, **settings):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        log = []
        rec = ic705.ActiveRecorder(tmp.name, lambda t: f"{t:07.1f}.wav", log=log.append, **settings)
        now = 0
        for block, seconds in sequence:
            for _ in range(round(seconds * 10)):
                now += 0.1
                rec.feed(block, now)
        rec.close()
        import wave
        files = {}
        for name in sorted(os.listdir(tmp.name)):
            with wave.open(os.path.join(tmp.name, name)) as w:
                files[name] = w.getnframes() / 48000
        return files

    def test_only_the_signal_is_kept(self):
        noise, tone, silence = self.blocks()
        files = self.run_through([(noise, 60), (tone, 5), (noise, 40), (tone, 2), (noise, 100)], hang=10, pre=5, tail=3)
        self.assertEqual(list(files), ["00055.3.wav", "00100.3.wav"])       # each starts 5 s before its signal
        self.assertAlmostEqual(files["00055.3.wav"], 5 + 5 + 3, delta=0.5)   # lead-in, signal, tail
        self.assertAlmostEqual(files["00100.3.wav"], 5 + 2 + 3, delta=0.5)

    def test_a_contact_with_pauses_is_one_file(self):
        noise, tone, silence = self.blocks()
        files = self.run_through([(noise, 30), (tone, 10), (noise, 20), (tone, 10), (noise, 60)], hang=30)
        self.assertEqual(len(files), 1)
        self.assertAlmostEqual(list(files.values())[0], 5 + 10 + 20 + 10 + 3, delta=0.5)

    def test_noise_clicks_and_transmit_muting_are_not_signal(self):
        noise, tone, silence = self.blocks()
        click = [(noise, 20), (tone, 0.1)] * 5                          # one loud tenth of a second now and then
        files = self.run_through([(noise, 30)] + click + [(silence, 20), (noise, 60)], hang=10)
        self.assertEqual(files, {})


class ToneGate(unittest.TestCase):
    """The decoder's gate: static is not a signal, however loud."""

    def test_static_is_not_a_signal_and_weak_cw_is(self):
        import array
        import math
        import random
        rnd = random.Random(3)

        def block(noise, tone=0, pitch=600):
            return array.array("h", [int(rnd.gauss(0, noise) + tone * math.sin(i * 2 * math.pi * pitch / 48000))
                                     for i in range(ic705.BLOCK)]).tobytes()

        def heard(blocks, tone):
            detector = ic705.SignalDetector(6.0, tone)
            for _ in range(40):
                detector.feed(block(30))
            return any([detector.feed(b)[0] for b in blocks])
        static = [block(300) for _ in range(10)]
        self.assertTrue(heard(static, 0))               # loud enough for the recorder
        self.assertFalse(heard(static, 0.5))
        for pitch in (350, 600, 890):
            self.assertTrue(heard([block(30, 100, pitch) for _ in range(5)], 0.5), pitch)


class RecordWhileOn(unittest.TestCase):
    """record --active --while-on stops listening while the radio is off."""

    def test_no_audio_is_lost_while_the_radio_is_busy(self):
        code = "import sys\nfor i in range(40): sys.stdout.buffer.write(bytes([i]) * 9600); sys.stdout.buffer.flush()"
        proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        inlet = ic705.Inlet(proc)
        try:
            # 384 kB, far more than a pipe holds: it is taken in although nobody asks for it
            self.assertEqual(proc.wait(10), 0)
            got = [inlet.blocks.get(timeout=5) for _ in range(41)]
            self.assertEqual([chunk[:1] for chunk, _ in got], [bytes([i]) for i in range(40)] + [b""])
            self.assertLessEqual(got[0][1], got[-1][1])
        finally:
            inlet.stop()

    def test_suspends_and_resumes_with_the_radio(self):
        fake = FakeRadio()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.environ["IC705_CONFIG"] = os.path.join(tmp.name, "none.toml")
        os.environ["IC705_RECORDINGS"] = tmp.name
        os.environ["IC705_PORT"] = fake.path
        started = []

        def noise(cfg):         # stands in for pw-record: quiet audio at about real time
            started.append(time.monotonic())
            code = ("import sys, time\nwhile True:\n    sys.stdout.buffer.write(bytes(9600)); "
                    "sys.stdout.buffer.flush(); time.sleep(0.02)")
            return subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)

        real_source, real_poll = ic705.audio_source, ic705.POLL_SECONDS
        ic705.audio_source, ic705.POLL_SECONDS = noise, 0.3
        out = io.StringIO()
        stop = threading.Event()

        def run():
            real_sleep = time.sleep

            def sleep(s):               # lets the test end the recorder, which otherwise runs for ever
                if stop.is_set():
                    raise KeyboardInterrupt
                real_sleep(s)
            with contextlib.redirect_stdout(out):
                try:
                    ic705.time.sleep = sleep
                    ic705.main(["record", os.path.join(tmp.name, "rec"), "--active", "--while-on"])
                finally:
                    ic705.time.sleep = real_sleep

        def wait_for(text, seconds=10):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if text in out.getvalue():
                    return
                time.sleep(0.05)
            self.fail(f"never said {text!r}: {out.getvalue()}")

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            wait_for("The radio is on: listening.")
            fake.on = False
            wait_for("switched off: recording suspended.")
            self.assertEqual(len(started), 1)
            fake.on = True
            end = time.monotonic() + 10
            while len(started) < 2 and time.monotonic() < end:
                time.sleep(0.05)
            self.assertEqual(len(started), 2)                    # listening again, by itself
            self.assertEqual(out.getvalue().count("The radio is on: listening."), 2)
        finally:
            fake.on = False
            stop.set()
            thread.join(10)
            ic705.audio_source, ic705.POLL_SECONDS = real_source, real_poll
        self.assertIn("Stopped; 0 file(s) written.", out.getvalue())


class Services(unittest.TestCase):
    """serve.py: the services that are switched on, as one process tree."""

    def test_what_is_switched_on(self):
        import serve
        self.assertEqual(list(serve.parts({})), ["recorder", "decoder", "archive", "web"])
        self.assertEqual(list(serve.parts({"matrix": {"access_token": "x"}, "web": {"enabled": False}})), ["recorder", "decoder", "archive", "matrix"])
        self.assertEqual(list(serve.parts({"matrix": {"access_token": "x", "enabled": False}, "record": {"enabled": False}})), ["decoder", "archive", "web"])
        self.assertNotIn("archive", serve.parts({"qso": {"enabled": False}}))

    def test_example_settings_are_the_defaults(self):
        import tomllib
        with open(os.path.join(os.path.dirname(ic705.__file__), "ic705.example.toml")) as f:
            text = f.read()
        self.assertEqual(tomllib.loads(text)["tx"], ic705.TX_DEFAULTS)
        table = lambda name: tomllib.loads("".join(re.sub(r"^# (?=\w+ = )", "", line) for line in
                                                   text.split(f"[{name}]")[1].split("\n[")[0].splitlines(True)[1:]))
        self.assertEqual({k: v for k, v in table("decoder").items() if k != "enabled"}, decoder.DEFAULTS)
        self.assertEqual({k: v for k, v in table("qso").items() if k != "enabled"}, qso.DEFAULTS)

    def test_starts_and_stops_together(self):
        import subprocess
        import urllib.request
        fake = FakeRadio()
        with tempfile.TemporaryDirectory() as tmp:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            config = os.path.join(tmp, "ic705.toml")
            with open(config, "w") as f:
                f.write(f'[record]\nenabled = false\n[decoder]\ncommand = ""\n[web]\nport = {port}\n')
            env = {**os.environ, "IC705_CONFIG": config, "IC705_PORT": fake.path, "IC705_RECORDINGS": os.path.join(tmp, "rec"), "IC705_PRESETS": tmp}
            p = subprocess.Popen([sys.executable, os.path.join(os.path.dirname(ic705.__file__), "serve.py")], env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            try:
                state, end = {}, time.monotonic() + 15
                while state.get("link") != "online" or state.get("freq_hz") != 7030000 or "No decoder is set" not in state.get("decoder", ""):
                    self.assertLess(time.monotonic(), end, state)
                    time.sleep(0.2)
                    with contextlib.suppress(OSError):
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2) as r:
                            state = json.load(r)
                p.terminate()
                out = p.communicate(timeout=20)[0]
                self.assertEqual(p.returncode, 0, out)
                self.assertIn("Running: decoder, archive, web", out)
                with self.assertRaises(OSError):
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2)
            finally:
                if p.poll() is None:
                    p.kill()


class ContinuousRecording(unittest.TestCase):
    def test_files_split_on_the_clock(self):
        at = time.mktime((2026, 12, 26, 13, 4, 30, 0, 0, -1))
        self.assertEqual(time.strftime("%H:%M:%S", time.localtime(ic705.next_split(at, 60))), "14:00:00")
        self.assertEqual(time.strftime("%H:%M:%S", time.localtime(ic705.next_split(at, 10))), "13:10:00")
        self.assertEqual(ic705.recording_name(at, (144025000, "CW")), "20261226-130430_144.025000-CW.wav")
        self.assertEqual(ic705.recording_name(at), "20261226-130430.wav")


class WebPage(unittest.TestCase):
    """The web service against the pretend radio."""

    def setUp(self):
        self.fake = FakeRadio()
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["IC705_PRESETS"] = self.tmp.name
        os.environ["IC705_CONFIG"] = os.path.join(self.tmp.name, "none.toml")
        os.environ["IC705_RECORDINGS"] = self.tmp.name
        self.rig = web.Rig(ic705.load_config(), self.fake.path)
        web.Handler.rig = self.rig
        threading.Thread(target=self.rig.run, daemon=True).start()
        self.server = web.ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def get(self, path, headers={}, data=None):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.base + path, headers=headers, data=data)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def state(self, until):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            s = json.loads(self.get("/api/state")[1])
            if until(s):
                return s
            time.sleep(0.1)
        self.fail(f"state never arrived: {s}")

    def test_page_and_state(self):
        status, page = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"IC-705", page)
        s = self.state(lambda s: s.get("link") == "online" and "keyer" in s)
        self.assertEqual((s["freq_hz"], s["mode"], s["tx"]), (7030000, "CW", False))
        self.assertEqual(s["levels"]["power"], 255)
        self.assertEqual(s["keyer"][1], "QRL?")
        # a command-line command still gets the radio while the page is polling
        os.environ["IC705_PORT"] = self.fake.path
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ic705.main(["freq", "7.040M"])
        self.assertIn("7.040000 MHz", out.getvalue())
        self.state(lambda s: s.get("freq_hz") == 7040000)

    def test_only_this_machines_page_may_act(self):
        body = json.dumps({"on": True}).encode()
        self.assertEqual(self.get("/api/scope", data=body)[0], 403)                          # no X-Rig header
        self.assertEqual(self.get("/api/state", headers={"Host": "evil.example"})[0], 403)    # another site's name
        self.assertEqual(self.get("/api/preset/restore", headers={"X-Rig": "1"},
                                  data=json.dumps({"name": "../ic705"}).encode())[0], 404)

    def test_page_changes_receive_settings_and_never_transmit_ones(self):
        def put(kind, name, value):
            return self.get("/api/set", headers={"X-Rig": "1"}, data=json.dumps({"kind": kind, "name": name, "value": value}).encode())[0]
        self.state(lambda s: s.get("link") == "online" and "keyer" in s)
        for hz in (7031000, 7032000, 7033000):          # the last of a quick series is what counts
            self.assertEqual(put("radio", "freq", hz), 200)
        self.state(lambda s: s["freq_hz"] == 7033000)
        self.assertEqual(put("radio", "mode", "USB"), 200)
        self.state(lambda s: s["mode"] == "USB")
        self.assertEqual(put("radio", "filter", 3), 200)
        self.state(lambda s: (s["mode"], s["filter"]) == ("USB", 3))
        self.assertEqual(put("level", "af", 99), 200)
        self.state(lambda s: s["levels"]["af"] == 99)
        self.assertEqual(put("func", "nb", 1), 200)
        self.state(lambda s: s["funcs"]["nb"] == 1)
        # what the radio will not take is said, once
        self.assertEqual(put("func", "auto-notch", 1), 200)      # (the pretend radio has none)
        self.assertIn("refused auto-notch", self.state(lambda s: s.get("refused"))["refused"]["text"])
        # whatever has to do with transmitting is not the page's to change
        before = dict(self.fake.store)
        for kind, name, value in (("level", "power", 255), ("level", "mic", 255), ("level", "comp-level", 1), ("level", "vox-gain", 1),
                                  ("func", "vox", 1), ("func", "break-in", 2), ("func", "comp", 1), ("radio", "ptt", 1), ("cw", "x", "cq"),
                                  (["level"], "af", 1), ("level", {"a": 1}, 1)):
            self.assertEqual(put(kind, name, value), 403, (kind, name))
        for kind, name, value in (("level", "af", 256), ("level", "af", True), ("level", "af", [1]), ("func", "agc", 0),
                                  ("radio", "freq", 10), ("radio", "freq", 7.1e6), ("radio", "mode", "XX")):
            self.assertEqual(put(kind, name, value), 400, (kind, name, value))
        self.assertEqual(self.get("/api/set", data=b"{}")[0], 403)          # no X-Rig header
        self.assertEqual(self.get("/api/set", headers={"X-Rig": "1"}, data=b"[]")[0], 403)
        # nothing changes while the radio is transmitting
        self.fake.transmitting = True
        self.assertEqual(put("radio", "freq", 14000000), 200)
        self.state(lambda s: "transmitting" in s["refused"]["text"])
        self.fake.transmitting = False
        time.sleep(0.5)
        self.assertEqual(self.fake.store["03"], civ.freq_bytes(7033000))
        self.assertEqual({k: v for k, v in self.fake.store.items() if k[:4] in ("140a", "1647")},
                         {k: v for k, v in before.items() if k[:4] in ("140a", "1647")})
        self.assertEqual((self.fake.keyed, self.fake.tx_log), ([], []))

    def test_page_sends_cw_only_when_allowed_and_within_the_limits(self):
        def act(path, **body):
            return self.get(path, headers={"X-Rig": "1"}, data=json.dumps(body).encode())[0]
        self.state(lambda s: s.get("link") == "online" and "keyer" in s)
        self.assertFalse(json.loads(self.get("/api/info")[1])["transmit"])
        self.assertEqual(act("/api/cw", text="CQ", how="tx"), 403)              # off unless switched on
        self.assertEqual(act("/api/cw", text="CQ", how="sidetone"), 403)
        status, body = self.get("/api/cw/check", {"X-Rig": "1"}, b'{"text": "ur 599"}')     # only says what would be sent
        self.assertEqual((status, json.loads(body)), (200, {"text": "UR 599 <BK>", "added": "<BK>", "warning": None}))
        self.assertEqual(act("/api/cw/check", text=5), 400)
        self.rig.transmit = True
        self.assertEqual(self.get("/api/cw", data=json.dumps({"text": "CQ", "how": "tx"}).encode())[0], 403)     # no X-Rig header
        for text, how in (("", "tx"), ("CQ", "ptt"), ("CQ", None), (5, "tx"), ("E" * 301, "tx")):
            self.assertEqual(act("/api/cw", text=text, how=how), 400)
        self.assertEqual((self.fake.keyed, self.fake.tx_log), ([], []))
        self.assertEqual(act("/api/cw", text="cq de  test", how="tx"), 200)
        self.assertEqual(act("/api/cw", text="AGAIN", how="tx"), 409)           # one at a time
        s = self.state(lambda s: s["sending"] and not s["sending"]["running"])["sending"]
        self.assertTrue(s["ok"], s["output"])
        self.assertEqual("".join(self.fake.keyed), "CQ DE TEST ^BK")
        self.assertEqual(s["shown"], "CQ DE TEST <BK>")
        self.assertLessEqual(max(power for _, _, power in self.fake.tx_log), 26)      # capped at 10%
        self.assertEqual(self.fake.store["140a"], civ.bcd(255, 2))                  # and put back
        self.assertFalse(self.fake.transmitting)
        # text that looks like an option is text, and what cw will not send is not sent
        self.state(lambda s: s["link"] == "online")
        self.fake.keyed.clear()
        self.assertEqual(act("/api/cw", text="--dry-run ~", how="tx"), 200)
        s = self.state(lambda s: s["sending"]["n"] == 2 and not s["sending"]["running"])["sending"]
        self.assertFalse(s["ok"])
        self.assertIn("Cannot send", s["output"])
        self.assertEqual(self.fake.keyed, [])
        # stop
        self.state(lambda s: s["link"] == "online")
        self.assertEqual(act("/api/cw", text="CQ CQ CQ CQ DE TEST TEST TEST", how="tx"), 200)
        end = time.monotonic() + 8
        while not self.fake.keyed and time.monotonic() < end:
            time.sleep(0.05)
        self.assertTrue(self.fake.transmitting)
        self.assertEqual(act("/api/cw/stop"), 200)
        s = self.state(lambda s: s["sending"]["n"] == 3 and not s["sending"]["running"])["sending"]
        self.assertFalse(s["ok"])
        self.assertFalse(self.fake.transmitting)
        self.assertEqual(self.fake.store["140a"], civ.bcd(255, 2))
        # the transmit settings are open too now
        self.state(lambda s: s["link"] == "online")
        self.assertEqual(act("/api/set", kind="level", name="power", value=100), 200)
        self.state(lambda s: s["levels"]["power"] == 100)
        self.assertEqual(act("/api/set", kind="radio", name="ptt", value=1), 403)

    def test_a_program_that_may_not_transmit_cannot_use_the_page(self):
        import subprocess
        self.rig.transmit = True
        self.state(lambda s: s["link"] == "online")
        code = f"""if 1:
            import urllib.request, urllib.error
            req = urllib.request.Request("{self.base}/api/cw", b'{{"text": "", "how": "tx"}}', {{"X-Rig": "1"}})
            try: urllib.request.urlopen(req)
            except urllib.error.HTTPError as e: print(e.code)
            """
        run = lambda cmd, **env: subprocess.run(cmd, env={**os.environ, **env}, capture_output=True, text=True, timeout=20).stdout.strip()
        self.assertEqual(run([sys.executable, "-c", code]), "400")                      # let in (and nothing to send)
        self.assertEqual(run([sys.executable, "-c", code], IC705_NO_TX="1"), "403")
        # nor by dropping the variable in what it starts
        self.assertEqual(run(["sh", "-c", 'env -u IC705_NO_TX "$0" -c "$1"; true', sys.executable, code], IC705_NO_TX="1"), "403")

    def test_memory_channels(self):
        self.fake.store["1a0000000005"] = ic705.memory_bytes(144025000, "CW", 2, False, "BKG")
        self.rig.slower_at = 0.0
        end = time.monotonic() + 15
        while not (channels := json.loads(self.get("/api/channels")[1])):
            self.assertLess(time.monotonic(), end)
            time.sleep(0.1)
        self.assertEqual([(c["id"], c["ch"], c["name"], c["freq_hz"]) for c in channels], [("0/5", "00/05", "BKG", 144025000)])
        for value, status, said in (("0/6", 400, None), ("0/5", 200, "080005"), ("vfo", 200, "07")):
            self.assertEqual(self.get("/api/set", {"X-Rig": "1"}, json.dumps({"kind": "radio", "name": "memory", "value": value}).encode())[0], status)
            while said and getattr(self.fake, "selected", None) != said:
                self.assertLess(time.monotonic(), end)
                time.sleep(0.05)

    def test_copy_log(self):
        threading.Thread(target=self.rig.watch_copy, daemon=True).start()
        self.assertEqual(json.loads(self.get("/api/copy")[1]), [])
        before = self.state(lambda s: "copy_n" in s)["copy_n"]
        copylog.add(id=1, t=1.0, kind="rx", freq="7.030", text="CQ", done=False)
        copylog.add(id=1, t=2.0, kind="rx", freq="7.030", text="CQ DE W1AW", done=True)
        copylog.add(id=2, t=3.0, kind="rx", freq="7.030", text="", done=True)       # a signal, nothing copied
        with open(copylog.path(), "a") as f:
            f.write('{"id": 3, "te')                                                 # half written
        self.state(lambda s: s["copy_n"] != before)
        self.assertEqual([(e["id"], e["text"]) for e in json.loads(self.get("/api/copy")[1])], [(1, "CQ DE W1AW")])
        # it does not grow for ever
        with unittest.mock.patch.multiple(copylog, TRIM_AT=2000, KEEP=5):
            for n in range(100):
                copylog.add(id=10 + n, t=1.0, kind="rx", freq="7.030", text=f"N {n}", done=True)
        self.assertLess(copylog.path().stat().st_size, 2200)
        self.assertEqual(copylog.read()[-1]["text"], "N 99")

    def test_cw_says_that_it_is_sending(self):
        os.environ["IC705_PORT"] = self.fake.path
        seen = []
        real = ic705.key_parts
        with unittest.mock.patch.object(ic705, "key_parts", lambda *a: (seen.append(copylog.sending_now()), real(*a))):
            with contextlib.redirect_stdout(io.StringIO()):
                ic705.main(["cw", "E", "--sidetone"])
                ic705.main(["cw", "E", "--tx"])
        self.assertEqual(seen, ["sidetone", "tx"])
        self.assertIsNone(copylog.sending_now())
        self.assertTrue(copylog.last_sending()["complete"])
        self.assertTrue(copylog.last_sending()["text"])

    def test_reference_is_sound(self):
        status, body = self.get("/api/reference")
        self.assertEqual(status, 200)
        codes, phrases = {}, 0

        def check(page, where):
            self.assertTrue(page["title"])
            pages, blocks = page.get("pages", []), page.get("blocks", [])
            self.assertTrue(pages or blocks, where)
            self.assertEqual(len({p["title"] for p in pages}), len(pages), where)      # the page finds them by title
            for p in pages:
                check(p, [*where, p["title"]])
            for b in blocks:
                self.assertIn(b.get("tool"), (None, "calls", "grid", "antenna", "notes"))
                for row in b.get("rows", []):
                    self.assertEqual(len(row), len(b.get("columns", row)), row)
                    for mhz, _, mode in (cell.partition("@") for cell in row if "@" in cell):
                        mode, _, data = mode.partition("-D")
                        self.assertIn(mode, civ.MODE_CODES, row)
                        self.assertIn(round(float(mhz) * 1e6), web.SETTABLE["radio"]["freq"], row)
                if b.get("kind") == "morse":
                    codes.update(b.get("grid", []))
                for text, _ in b.get("phrases", []):
                    nonlocal phrases
                    phrases += 1
                    self.assertEqual(set(text.replace("{my}", "")) - {" ", *ic705.MORSE}, set(), text)
                    self.assertEqual([kind for kind, _ in ic705.split_rogers(text)], ["text"], text)
        check(json.loads(body), [])
        self.assertEqual(codes, ic705.MORSE)
        self.assertGreater(phrases, 20)

    def test_prefixes_are_sound(self):
        status, body = self.get("/api/prefixes")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIn("Permission is hereby granted", data["license"])
        self.assertGreater(len(data["countries"]), 330)
        for name, main, parts in data["countries"]:
            self.assertTrue(name and main and parts)
            for part, cq, itu, lat, lon, continent, calls in parts:
                self.assertTrue(1 <= cq <= 40 and 1 <= itu <= 90 and abs(lat) <= 90 and abs(lon) <= 180, (name, part))
                self.assertRegex(continent, r"^(AF|AN|AS|EU|NA|OC|SA)$")
                self.assertRegex(calls, r"^=?[A-Z0-9/]+( =?[A-Z0-9/]+)*$")

    def test_notes_are_kept_and_not_overwritten_unseen(self):
        def save(text, version, headers={"X-Rig": "1"}):
            status, body = self.get("/api/notes", headers, json.dumps({"text": text, "version": version}).encode())
            return status, json.loads(body)
        first = json.loads(self.get("/api/notes")[1])
        self.assertEqual(first, {"text": "", "version": "0"})
        self.assertEqual(save("x", "0", {})[0], 403)                     # not from our page
        status, saved = save("# Nets\n146.520@FM Tuesday \u2013 8 pm", "0")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(self.get("/api/notes")[1]), {"text": "# Nets\n146.520@FM Tuesday \u2013 8 pm", "version": saved["version"]})
        status, refused = save("from an old window", "0")
        self.assertEqual((status, refused["version"]), (409, saved["version"]))
        self.assertIn("Nets", json.loads(self.get("/api/notes")[1])["text"])
        self.assertEqual(save(5, saved["version"])[0], 400)
        self.assertEqual(save("x" * 100_001, saved["version"])[0], 400)
        self.assertEqual(save("new", refused["version"])[0], 200)

    def test_copy_in_english(self):
        def want(*ids):
            return self.get("/api/english", {"X-Rig": "1"}, json.dumps({"ids": ids}).encode())[0]
        log = lambda: {e["id"]: e for e in json.loads(self.get("/api/copy")[1])}

        def wait(until):
            end = time.monotonic() + 8
            while not until(log()) and time.monotonic() < end:
                time.sleep(0.05)
            self.assertTrue(until(log()), log())
        copylog.add(id=1, t=time.time(), kind="rx", freq="7.030", text="CQ DE W1AW K", done=True)
        copylog.add(id=2, t=time.time(), kind="tx", freq="7.030", text="W1AW DE N0CALL", done=True)
        copylog.add(id=3, t=time.time(), kind="rx", freq="7.030", text="UR 5NN", done=False)
        self.assertFalse(json.loads(self.get("/api/info")[1])["english"])
        self.assertEqual(want(1), 403)                          # no model is set up
        model = FakeModel("<think>hm</think>\nW1AW calls\nanyone.", "NONE")
        self.rig.model = model.settings()
        self.assertTrue(json.loads(self.get("/api/info")[1])["english"])
        self.assertEqual(want("1"), 400)
        self.assertEqual(want(*range(11)), 400)
        self.assertEqual(want(1, 2, 3, 99), 200)                # only what was received, and is finished
        wait(lambda l: l[1].get("english") == "W1AW calls anyone.")
        self.assertEqual(want(1), 200)
        time.sleep(0.3)
        self.assertEqual(len(model.requests), 1)                # asked once
        self.assertNotIn("english", log()[2])
        copylog.add(id=3, t=time.time(), kind="rx", freq="7.030", text="E E T", done=True)
        want(3)
        wait(lambda l: l[3].get("english") == "")
        copylog.add(id=4, t=time.time(), kind="rx", freq="7.030", text="73", done=True)
        self.rig.model = {**model.settings(), "base_url": "http://127.0.0.1:9/v1"}
        want(4)
        wait(lambda l: "no answer" in l[4].get("english_state", ""))
        self.rig.model = FakeModel("Best regards.").settings()
        want(4)                                                 # a failure may be tried again
        wait(lambda l: l[4].get("english") == "Best regards.")

    def test_contacts(self):
        post = lambda path, body, head={"X-Rig": "1"}: self.get(path, head, json.dumps(body).encode())
        at = time.time() - 5000
        for n, (kind, text) in enumerate([("rx", "CQ DE W1AW K"), ("tx", "W1AW DE N0CALL K"), ("rx", "UR 579 NAME DUANE"), ("tx", "TU 73")]):
            copylog.add(id=int((at + n * 30) * 1000), t=at + n * 30 + 20, kind=kind, freq="7.030", text=text, done=True)
        [q] = qso.archive_new(qso.DEFAULTS, "N0CALL")
        self.assertIn(b"CONTACTS", self.get("/qso")[1])
        for path in ("/", "/qso"):                                              # the shared code is put in
            self.assertEqual(self.get(path)[1].count(b"function cwHtml("), 1)
        self.assertIn(b'href="/qso"', self.get("/")[1])
        listed = json.loads(self.get("/api/qso")[1])
        self.assertEqual((listed["model"], [c["id"] for c in listed["contacts"]]), (False, [q["id"]]))
        this = "/api/qso/" + q["id"]
        self.assertEqual(len(json.loads(self.get(this)[1])["messages"]), 4)
        self.assertEqual(self.get("/api/qso/20200101-000000")[0], 404)
        self.assertEqual(self.get("/api/qso/..%2f..")[0], 404)
        self.assertEqual(self.get(this + "/audio.wav")[0], 404)
        (qso.folder() / q["id"] / "audio.wav").write_bytes(b"0123456789")
        part = lambda r: self.get(this + "/audio.wav", {"Range": r})
        self.assertEqual(self.get(this + "/audio.wav"), (200, b"0123456789"))
        self.assertEqual([part(r) for r in ("bytes=2-4", "bytes=7-", "bytes=-2", "bytes=5-99")],
                         [(206, b"234"), (206, b"789"), (206, b"89"), (206, b"56789")])
        self.assertEqual(part("bytes=10-")[0], 416)
        self.assertEqual(post(this + "/edit", {"name": "Duane"}, {})[0], 403)
        self.assertEqual([post(this + "/edit", b)[0] for b in ({}, [], {"id": "x"}, {"name": 1}, {"name": "x" * 41})], [400] * 5)
        self.assertEqual(json.loads(post(this + "/edit", {"name": " Duane "})[1])["name"], "Duane")
        self.assertEqual(post(this + "/describe", {})[0], 403)                 # no model
        self.rig.cfg = {**self.rig.cfg, "matrix": {"agent": FakeModel("no", Contacts.ANSWER).settings()}}
        self.assertEqual(post(this + "/describe", {})[0], 502)
        self.assertEqual(json.loads(post(this + "/describe", {})[1])["title"], "Duane in Clinton")
        self.assertEqual(post(this + "/delete", {})[0], 200)
        self.assertEqual((self.get(this)[0], json.loads(self.get("/api/qso")[1])["contacts"]), (404, []))

    def test_page_can_be_installed_as_an_app(self):
        self.assertIn(b'rel="manifest" href="/manifest.webmanifest"', self.get("/")[1])
        status, manifest = self.get("/manifest.webmanifest")
        self.assertEqual(status, 200)
        for icon in json.loads(manifest)["icons"]:
            status, png = self.get(icon["src"])
            self.assertEqual((status, png[:4]), (200, b"\x89PNG"))
            size = int.from_bytes(png[16:20], "big")
            self.assertEqual(icon["sizes"], f"{size}x{size}")
        self.assertEqual(self.get("/sw.js")[0], 200)
        self.assertEqual(self.get("/../ic705.toml")[0], 404)

    def test_page_opens_from_the_network(self):
        # 127.0.0.2 stands in for this machine's address on its network
        server = web.ThreadingHTTPServer(("0.0.0.0", 0), web.Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            port = server.server_address[1]
            self.base = f"http://127.0.0.2:{port}"
            self.assertEqual(self.get("/")[0], 200)
            on = json.dumps({"on": False}).encode()
            self.assertEqual(self.get("/api/scope", headers={"X-Rig": "1"}, data=on)[0], 200)
            self.assertEqual(self.get("/api/scope", data=on)[0], 403)
            for name in ("evil.example", f"evil.example:{port}", "10.0.0.9", ""):
                self.assertEqual(self.get("/", headers={"Host": name})[0], 403, name)
            self.rig.cfg["web"] = {"names": ["Shack.lan"]}
            self.assertEqual(self.get("/", headers={"Host": f"shack.lan:{port}"})[0], 200)
            self.assertEqual(self.get("/", headers={"Host": "evil.example"})[0], 403)
        finally:
            server.shutdown()
            server.server_close()

    def test_scope_switch(self):
        self.state(lambda s: s.get("link") == "online")
        self.assertEqual(self.get("/api/scope", headers={"X-Rig": "1"}, data=json.dumps({"on": True}).encode())[0], 200)
        s = self.state(lambda s: s.get("scope", {}).get("sweep"))
        self.assertEqual((s["scope"]["sweep"]["lo"], s["scope"]["sweep"]["hi"]), (7000000, 7100000))
        self.assertEqual(len(s["scope"]["sweep"]["points"]), 41)


class Contacts(unittest.TestCase):
    """qso.py: the archive of contacts."""

    T = time.mktime((2026, 12, 27, 10, 0, 0, 0, 0, -1))
    ANSWER = json.dumps({"title": "Duane in Clinton", "summary": "They exchanged names.", "call": "W1AW", "name": "Duane",
                         "qth": "Clinton, UT", "rst_sent": 599, "rst_received": "579", "rig": None, "more": "x"})

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.environ["IC705_RECORDINGS"] = self.tmp.name
        os.environ["IC705_CONFIG"] = os.path.join(self.tmp.name, "none.toml")

    def msg(self, at, kind, text, seconds=20, freq="144.060", **more):
        return {"id": int((self.T + at) * 1000), "t": self.T + at + seconds, "kind": kind, "freq": freq, "text": text, "done": True, **more}

    def contact(self, at=0, freq="144.060"):
        return [self.msg(at, "tx", "CQ CQ DE N0CALL K", freq=freq), self.msg(at + 30, "rx", "N0CALL DE W1AW K", freq=freq),
                self.msg(at + 60, "tx", "W1AW DE N0CALL UR 599 K", freq=freq), self.msg(at + 90, "rx", "R UR 579 NAME DUANE 73 E E", freq=freq)]

    def find(self, log, now=1e5, **cfg):
        return qso.contacts(log, {**qso.DEFAULTS, **cfg}, self.T + now)

    def keep(self, log):
        for m in log:
            copylog.add(**m)
        return qso.archive_new(qso.DEFAULTS, "N0CALL")

    def test_what_is_a_contact(self):
        log = self.contact()
        self.assertEqual(self.find(log), [log])
        self.assertEqual(self.find(log, now=300), [])                       # it may go on
        self.assertEqual(self.find(log[:3]), [])                            # one answer is not a back and forth
        self.assertEqual(self.find(log, min_overs=3), [])
        self.assertEqual(self.find(log, min_seconds=300), [])
        self.assertEqual(self.find([{**m, "kind": "rx"} for m in log]), [])  # others, overheard
        self.assertEqual(self.find([{**m, "kind": m["kind"].replace("tx", "sidetone")} for m in log]), [])
        self.assertEqual(self.find([m if m["kind"] == "tx" else {**m, "text": "E E TT I5"} for m in log]), [])     # noise

    def test_where_one_ends_and_the_next_begins(self):
        log = self.contact()
        self.assertEqual(self.find(log + self.contact(1000)), [log, self.contact(1000)])
        self.assertEqual(self.find(log + self.contact(130)), [log, self.contact(130)])          # a CQ
        self.assertEqual(self.find(log + self.contact(130), now=300), [log])                    # the first is over at once
        self.assertEqual(self.find(log + self.contact(130, "7.030")), [log, self.contact(130, "7.030")])
        noise = [self.msg(250, "rx", "E T E")]
        self.assertEqual(self.find(log + noise), [log])
        calls = [self.msg(-100, "tx", "CQ DE N0CALL K"), self.msg(-60, "tx", "CQ DE N0CALL K")]
        self.assertEqual(self.find(calls + log), [log])                     # calls nobody answered are not part of it

    def test_kept_once_even_when_the_log_is_trimmed(self):
        [q] = self.keep(self.contact())
        self.assertEqual((q["id"], q["freq"], q["about"]["call"], q["audio"]), ("20261227-095958", "144.060", "W1AW", None))
        self.assertEqual(q["overs"], {"sent": 2, "received": 2})
        self.assertEqual(qso.archive_new(qso.DEFAULTS, "N0CALL"), [])
        copylog.path().write_text("".join(json.dumps(m) + "\n" for m in self.contact()[1:] + [self.msg(120, "tx", "TU 73")]))
        self.assertEqual(qso.archive_new({**qso.DEFAULTS, "min_overs": 1}, "N0CALL"), [])
        self.assertTrue(qso.delete(q["id"]))
        self.assertEqual((qso.everything(), qso.archive_new({**qso.DEFAULTS, "min_overs": 1}, "N0CALL")), ([], []))
        self.assertFalse(qso.delete("../x"))
        self.assertIsNone(qso.audio_path("../x"))

    def wav(self, at, seconds, value, name="_144.060000-CW", unfinished=False):
        import wave
        path = os.path.join(self.tmp.name, time.strftime("%Y%m%d-%H%M%S", time.localtime(self.T + at)) + name + ".wav")
        with wave.open(path, "wb") as w:
            w.setparams((1, 2, 48000, 0, "NONE", ""))
            w.writeframes(int(value).to_bytes(2, "little") * int(48000 * seconds))
        if unfinished:
            with open(path, "r+b") as f:
                f.seek(40)
                f.write(bytes(4))
        os.utime(path, (self.T + at + seconds,) * 2)

    def test_audio_is_cut_from_the_recordings(self):
        import array
        import wave
        self.wav(-600, 60, 1)               # long before
        self.wav(-20, 60, 1000)             # from before it until 40 s in
        self.wav(80, 60, 2000, unfinished=True)
        with open(os.path.join(self.tmp.name, "20261227-100000_other.wav"), "wb") as f:
            f.write(b"not audio")
        [q] = self.keep(self.contact())
        with wave.open(str(qso.audio_path(q["id"]))) as w:
            self.assertEqual((w.getframerate(), w.getnchannels(), w.getsampwidth()), (8000, 1, 2))
            samples = array.array("h", w.readframes(w.getnframes()))
        # from 5 s before the first message to 2 s after the last, without the 40 s nobody recorded
        self.assertEqual(len(samples) / 8000, 45 + 32)
        self.assertEqual((samples[0], samples[45 * 8000 - 1], samples[45 * 8000], samples[-1]), (1000, 1000, 2000, 2000))
        self.assertEqual(q["audio"], {"seconds": 77})
        self.assertEqual([m["at"] for m in q["messages"]], [2, 32, 45, 52])

    def test_described_by_the_model(self):
        [q] = self.keep(self.contact())
        self.assertEqual(qso.shown(q)["title"], "Contact with W1AW on 144.060 MHz")
        model = FakeModel("sorry", "<think>{}</think>```json\n" + self.ANSWER + "\n```")
        with self.assertRaises(qso.agent.AgentError):
            qso.describe(q["id"], model.settings())
        self.assertIn("form", qso.load(q["id"])["trouble"])
        qso.edit(q["id"], {"name": "Dwayne", "title": ""})
        got = qso.shown(qso.describe(q["id"], model.settings()))
        self.assertEqual({k: got[k] for k in ("summary", "call", "qth", "rst_sent", "rst_received", "rig", "trouble", "described")},
                         {"summary": "They exchanged names.", "call": "W1AW", "qth": "Clinton, UT", "rst_sent": "599", "rst_received": "579",
                          "rig": "", "trouble": "", "described": True})
        self.assertEqual((got["name"], got["title"]), ("Dwayne", "Duane in Clinton"))      # the operator's word stands
        self.assertEqual(qso.shown(qso.edit(q["id"], {"name": "Duane"}))["edited"], [])
        asked = model.requests[-1][2]
        self.assertNotIn("tools", asked)
        self.assertIn("SENT: W1AW DE N0CALL UR 599 K", asked["messages"][1]["content"])

    def test_a_call_sign_that_was_not_copied_is_not_believed(self):
        [q] = self.keep(self.contact())
        about = qso.understand(self.ANSWER.replace("W1AW", "K9XYZ"), q)
        self.assertEqual(about["call"], "W1AW")

    def keyed(self, *overs, wpm=18):
        """An archived contact with real keying: (when, kind, text) a piece. Returns it, and when each character began."""
        import array
        import math
        import wave
        dot, codes, spans, starts = 1.2 / wpm, share.morse(), [], []
        for at, _, text in overs:
            begins = []
            for ch in text:
                begins.append(at)
                for x in codes.get(ch, ""):
                    spans.append((at, at + dot * (3 if x == "-" else 1)))
                    at = spans[-1][1] + dot
                at += dot * (2 if ch != " " else 4)
            starts.append(begins)
        samples = array.array("h", bytes(2 * 8000 * int(at + 3)))
        for a, b in spans:
            for i in range(int(a * 8000), int(b * 8000)):
                samples[i] = int(2000 * math.sin(i * 0.47))
        messages = [{**self.msg(at, kind, text), "at": round(at + 1.5)} for at, kind, text in overs]
        [q] = self.keep(self.contact())
        with wave.open(str(qso.folder() / q["id"] / "audio.wav"), "wb") as w:
            w.setparams((1, 2, 8000, 0, "NONE", ""))
            w.writeframes(samples.tobytes())
        q["messages"] = messages
        qso.save(q)
        return q, starts

    OVERS = (2, "rx", "CQ CQ DE W1AW K"), (24, "tx", "W1AW DE N0CALL UR 599 RYAN"), (52, "rx", "RYAN NAME IS DUANE QTH? K")

    def test_letters_are_timed_by_the_recording(self):
        q, starts = self.keyed(*self.OVERS)
        samples = share.samples_of(qso.audio_path(q["id"]))
        heard = share.letters(share.keying(samples))
        self.assertEqual("".join(ch or "?" for ch, _ in heard), "".join(t.replace(" ", "") for _, _, t in self.OVERS))
        times = share.timed(q["messages"], heard, len(samples) / 8000)
        for got, want, m in zip(times, starts, q["messages"]):
            self.assertEqual(len(got), len(m["text"]) + 1)
            self.assertEqual(got, sorted(got))
            for ch, a, b in zip(m["text"], got, want):
                if ch != " ":
                    self.assertAlmostEqual(a, b, delta=0.1)
        # nothing could be read: by the length of the Morse, one after the other
        blind = share.timed(q["messages"], [], 80)
        self.assertEqual(blind[0][0], q["messages"][0]["at"])
        self.assertEqual(sum(blind, []), sorted(sum(blind, [])))
        # the end of one over is not looked for in the next, which begins with the same word
        gone = [h for h in heard if not 24 + 15 < h[1] < 52]
        self.assertLess(share.timed(q["messages"], gone, 80)[1][-1], 52)

    def test_prosigns_have_a_time_for_each_letter(self):
        m = [{"kind": "tx", "text": "TU <SK>", "at": 1}]
        self.assertEqual(len(share.timed(m, [], 10)[0]), len("TU SK") + 1)
        self.assertEqual(share.lengths("<SK>"), [share.lengths("<SK>")[0]] * 2)

    def test_our_own_sending_is_not_shown_as_theirs(self):
        lost = self.msg(0, "tx", "", sent="WHERE R U BK", wrong=list(range(12)))
        said = lambda *m: [x["text"] for x in share.without_echo(m)]
        self.assertEqual(said(lost, self.msg(20, "rx", "HERE R U BK BK R R TU")), ["WHERE R U BK", "BK R R TU"])
        self.assertEqual(said(lost, self.msg(20, "rx", "WHERE R U BK")), ["WHERE R U BK"])
        self.assertEqual(said(lost, self.msg(20, "rx", "R R TU")), ["WHERE R U BK", "R R TU"])
        copied = self.msg(0, "tx", "WHERE R U BK", sent="WHERE R U BK")
        self.assertEqual(said(copied, self.msg(20, "rx", "WHERE R U BK OK")), ["WHERE R U BK", "WHERE R U BK OK"])     # they repeat it

    def test_a_page_to_share(self):
        import base64
        q, _ = self.keyed(*self.OVERS)
        q["about"] = {"title": "</script><b>x</b> {{audio}}", "summary": "s"}
        q["trouble"] = "secret"
        with unittest.mock.patch.object(share, "opus", lambda samples: b"sound"):
            text, about = share.page(q)
        self.assertEqual((about["messages"], about["timed"]), (3, 1.0))
        self.assertIn("<title>&lt;/script&gt;&lt;b&gt;x&lt;/b&gt; {{audio}}</title>", text)
        self.assertEqual(text.count("<b>x"), 0)
        self.assertIn(base64.b64encode(b"sound").decode(), text)
        self.assertNotIn("secret", text)
        self.assertNotRegex(text, r'(src|href)="?https?:')
        data = json.loads(re.search(r'id="data">(.*?)</script>', text, re.S).group(1))
        self.assertEqual([m["text"] for m in data["messages"]], [t for _, _, t in self.OVERS])
        self.assertTrue(any(r[0] == "QTH" for b in data["codes"]["blocks"] for r in b["rows"]))

    def test_export_needs_audio_and_ffmpeg(self):
        import shutil
        [q] = self.keep(self.contact())
        with self.assertRaisesRegex(share.ShareError, "no audio"):
            share.export(q)
        shutil.rmtree(qso.folder())
        q, _ = self.keyed(*self.OVERS)
        with unittest.mock.patch.object(share.shutil, "which", lambda name: None), self.assertRaisesRegex(share.ShareError, "ffmpeg"):
            share.export(q)
        if shutil.which("ffmpeg"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ic705.main(["qso", "export", q["id"], "--json"])
            made = json.loads(out.getvalue())
            self.assertEqual(made["file"], os.path.realpath(qso.folder() / q["id"] / "share.html"))
            self.assertLess(made["audio_bytes"], 16_000 * made["seconds"] / 4)      # a quarter of the WAV, at most

    def test_a_report_must_be_one(self):
        [q] = self.keep(self.contact())
        about = qso.understand(self.ANSWER.replace("599", '"5NN"').replace('"579"', '"60"'), q)
        self.assertEqual((about["rst_sent"], about["rst_received"]), ("599", ""))

    def test_the_service_asks_again_later(self):
        for m in self.contact():
            copylog.add(**m)
        model = FakeModel("no", self.ANSWER)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            keeper = qso.Archiver({"matrix": {"agent": model.settings()}}, "N0CALL")
            keeper.step()
            keeper.step()
            self.assertEqual(len(model.requests), 1)
            keeper.again.clear()
            keeper.step()
            keeper.step()
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(qso.shown(qso.everything()[0])["title"], "Duane in Clinton")
        self.assertIsNone(qso.Archiver({"qso": {"describe": False}, "matrix": {"agent": model.settings()}}, "").model)

    def test_command(self):
        def run(*args):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                ic705.main(["qso", *args, "--json"])
            return json.loads(out.getvalue())
        self.assertEqual(run(), [])
        [q] = self.keep(self.contact())
        self.assertEqual(run("list")[0]["id"], q["id"])
        self.assertEqual(len(run("show", q["id"])["messages"]), 4)
        with self.assertRaises(SystemExit):
            run("describe", q["id"])                                        # no model


class FakeHomeserver:
    """Enough of a Matrix homeserver for the bridge: one room, messages in and out."""

    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.said, self.incoming, self.batch, self.edits = [], [], 0, []
        self.events, self.busy = [], 0          # everything in the room, oldest first; how many requests to refuse as too many
        home = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.headers["Authorization"] != "Bearer sekrit":
                    return self.reply(401, {"error": "bad token"})
                path = self.path.split("?")[0]
                if path.endswith("/account/whoami"):
                    return self.reply(200, {"user_id": "@bot:test"})
                if path.endswith("/state/m.room.encryption"):
                    return self.reply(404, {"error": "not found"})
                if path.endswith("/messages"):          # newest first, three at a time
                    import urllib.parse
                    query = dict(urllib.parse.parse_qsl(self.path.split("?")[1]))
                    newest, at = home.events[::-1], int(query.get("from", 0))
                    return self.reply(200, {"chunk": newest[at:at + 3], **({"end": str(at + 3)} if at + 3 < len(newest) else {})})
                if path.endswith("/sync"):
                    if "since=" not in self.path:
                        return self.reply(200, {"next_batch": "0", "rooms": {"join": {"!r:test": {"timeline": {"events": [
                            {"type": "m.room.message", "sender": "@op:test", "content": {"msgtype": "m.text", "body": "OLD"}}]}}}}})
                    end = time.monotonic() + 0.3
                    while not home.incoming and time.monotonic() < end:
                        time.sleep(0.02)
                    events, home.incoming = home.incoming, []
                    home.batch += 1
                    return self.reply(200, {"next_batch": str(home.batch), "rooms": {"join": {"!r:test": {"timeline": {"events": [
                        {"type": "m.room.message", "sender": s, "content": {"msgtype": "m.text", "body": b, **(
                            {"m.mentions": {"user_ids": ["@bot:test"]}} if b.startswith("Radio bot: ") else {})}} for s, b in events]}}}}})
                self.reply(404, {"error": "?"})

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"] or 0))
                self.reply(200, {"room_id": "!r:test"})

            def do_PUT(self):
                content = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if home.busy:
                    home.busy -= 1
                    return self.reply(429, {"error": "Too Many Requests", "retry_after_ms": 10})
                if "/redact/" in self.path:
                    import urllib.parse
                    target = urllib.parse.unquote(self.path.split("/redact/")[1].split("/")[0])
                    next(e for e in home.events if e["event_id"] == target)["content"] = {}
                    return self.reply(200, {"event_id": "$redaction"})
                home.post("@bot:test", content, event=f"${len(home.said) + 1}")
                if "m.new_content" in content:      # an edit: what the message says now, and which message
                    home.edits.append(content["m.relates_to"]["event_id"])
                    content = content["m.new_content"]
                home.said.append(content["body"])
                self.reply(200, {"event_id": f"${len(home.said)}"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def post(self, sender, content, at=None, event=None):
        self.events.append({"type": "m.room.message", "sender": sender, "content": content, "event_id": event or f"$old{len(self.events)}",
                            "origin_server_ts": int((at or time.time()) * 1000)})
        return self.events[-1]["event_id"]

    def left(self):
        """What the room still shows, and the edits it still holds."""
        return [e["content"]["body"] for e in self.events if e["content"]]


class FakeModel:
    """An OpenAI-compatible chat API that answers from a script. `answers` holds, in order, either
    text or a shell command for the bash tool (as ("bash", command))."""

    def __init__(self, *answers):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        self.answers, self.requests = list(answers), []
        model = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.requests.append((self.path, self.headers["Authorization"], body))
                answer = model.answers.pop(0) if model.answers else "NONE"
                if isinstance(answer, tuple):
                    message = {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {
                        "name": answer[0], "arguments": json.dumps({"command": answer[1]})}}]}
                else:
                    message = {"role": "assistant", "content": answer}
                data = json.dumps({"choices": [{"message": message}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def settings(self, **more):
        return {"base_url": self.url, "api_key": "k", "model": "m", "english": False, **more}


class MatrixBridge(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRadio()
        self.home = FakeHomeserver()
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["IC705_CONFIG"] = os.path.join(self.tmp.name, "none.toml")
        os.environ["IC705_RECORDINGS"] = self.tmp.name
        os.environ["IC705_PORT"] = self.fake.path
        self.bridge = None

    def tearDown(self):
        if self.bridge:
            self.bridge.stop()
            self.decoder.stop()
        self.home.server.shutdown()
        self.home.server.server_close()
        self.tmp.cleanup()

    def start(self, **settings):
        cfg = {**matrix.DEFAULTS, "homeserver": self.home.url, "access_token": "sekrit", "room": "!r:test",
               "operators": ["@op:test"]}
        names = {"decoder": "command", "decoder_lag": "lag"}        # what is for decoder.py; the rest is the bridge's
        settings = {names.get(k, k): v for k, v in settings.items()}
        cfg.update({k: v for k, v in settings.items() if k not in decoder.DEFAULTS})
        self.decoder = decoder.Decoder({"command": "", "quiet_seconds": 0.3, "settle_seconds": 0.5, "signal_gate": False,
                                        **{k: v for k, v in settings.items() if k in decoder.DEFAULTS}}, ic705=[sys.executable, matrix.IC705])
        self.bridge = matrix.Bridge(cfg, ic705=[sys.executable, matrix.IC705])
        threading.Thread(target=self.bridge.run, daemon=True).start()
        if self.decoder.cfg["command"]:
            threading.Thread(target=self.decoder.run, daemon=True).start()
        self.assertTrue(self.bridge.listening.wait(20))     # past the first sync, which only marks where to start
        self.assertFalse(any("bridge" in x for x in self.home.said))        # a restart is not news

    def said(self, until, seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if until(self.home.said):
                return self.home.said
            time.sleep(0.05)
        self.fail(f"the room only heard: {self.home.said}")

    def test_the_room_hears_why_the_last_run_stopped_once(self):
        copylog.failed("web stopped (exit 1)")
        self.start()
        self.said(lambda s: any("restarted after an error: web stopped (exit 1)" in x for x in s))
        self.assertIsNone(copylog.failure())            # told
        copylog.failed("web stopped (exit 1)")
        self.assertIsNone(copylog.failure())            # the same again soon after
        copylog.failed("recorder stopped (exit 1)")
        self.assertEqual(copylog.failure(), "recorder stopped (exit 1)")

    def test_a_job_that_fails_is_reported_once_and_tried_again(self):
        self.start()
        tries = []

        def relay():
            tries.append(1)
            if len(tries) < 3:
                raise ValueError("broken")
        self.bridge.keep_running(relay, again=0.01)
        self.assertEqual(len(tries), 3)
        self.assertEqual([x for x in self.home.said if "Error in the bridge" in x], ["Error in the bridge (relay): ValueError: broken"])

    def test_the_bot_deletes_its_own_messages_once_confirmed(self):
        now = time.time()
        text = lambda body: {"msgtype": "m.text", "body": body}
        self.home.post("@bot:test", text("ancient"), now - 9000)
        self.home.post("@op:test", text("mine, stays"), now - 8000)
        for n in range(4):
            first = self.home.post("@bot:test", text(f"copy {n}"), now - 7000 + n)
            self.home.post("@bot:test", {**text(f"* copy {n} more"), "m.new_content": text(f"copy {n} more"),
                                         "m.relates_to": {"rel_type": "m.replace", "event_id": first}}, now - 6900 + n)
        self.start()
        before = self.home.left()
        self.assertEqual(len(before), 10)
        since = time.strftime("%Y-%m-%d %H:%M", time.localtime(now - 7100))
        self.home.incoming.append(("@stranger:test", "!delete all"))        # ignored
        self.home.incoming.append(("@op:test", "!delete yes"))              # nothing was shown yet
        self.said(lambda s: any("Nothing deleted" in x for x in s))
        self.home.incoming.append(("@op:test", f"!delete since {since} until {since}"))
        self.said(lambda s: any("Nothing to delete" in x for x in s))
        self.home.incoming.append(("@op:test", "!delete everything"))
        self.said(lambda s: any("!delete yes" in x and "ten messages" in x for x in s))
        self.home.incoming.append(("@op:test", "!delete 1"))                # the newest: the bot's answer just above
        self.said(lambda s: any("delete 1 of my messages" in x for x in s))
        self.assertEqual(self.home.left()[:10], before)                     # showing deletes nothing
        end = time.strftime("%Y-%m-%d %H:%M", time.localtime(now - 5000))
        self.home.incoming.append(("@op:test", f"!delete since {since} until {end}"))
        shown = next(x for x in self.said(lambda s: any("delete 4 of" in x for x in s)) if "delete 4 of" in x)
        self.assertIn("4 edits", shown)
        self.assertIn("copy 0 more", shown)
        self.assertIn("copy 3", shown)
        self.home.busy = 3                                                  # a server that wants us to slow down
        self.home.incoming.append(("@op:test", "!delete yes"))
        self.said(lambda s: "Deleted 4 of my messages." in s)
        left = self.home.left()
        self.assertEqual(left[:2], ["ancient", "mine, stays"])
        self.assertFalse(any("copy" in x for x in left), left)              # nor in the edits
        self.home.incoming.append(("@op:test", "!delete all"))
        self.said(lambda s: "This would delete" in s[-1])
        self.home.incoming.append(("@op:test", "!delete yes"))
        self.said(lambda s: s[-1].startswith("Deleted "))
        self.said(lambda s: self.home.left() == ["mine, stays", s[-1]])

    def test_trimming_the_log_does_not_bring_old_copy_back_as_news(self):
        for i in range(1, copylog.KEEP + 11):
            copylog.add(id=i, t=1.0, kind="rx", freq="7.030", text=f"OLD{i}", done=True)
        self.start()
        time.sleep(0.6)                     # the relay has read the log
        copylog.replace(copylog.path(), "".join(json.dumps(e) + "\n" for e in copylog.read(10 ** 6)[:20]))
        time.sleep(0.6)
        copylog.add(id=5000, t=2.0, kind="rx", freq="7.030", text="NEW", done=True)
        self.said(lambda s: "Received CW (7.030): `NEW`" in s)
        self.assertFalse(any("OLD" in x for x in self.home.said), self.home.said)

    def test_times_for_delete(self):
        now = time.mktime((2026, 12, 27, 16, 0, 0, 0, 0, -1))
        for text, want in (("9:40", (27, 9, 40)), ("9:40 AM", (27, 9, 40)), ("9:40pm", (27, 21, 40)), ("12:05am", (27, 0, 5)),
                           ("yesterday 21:15", (26, 21, 15)), ("2026-12-25 7:00", (25, 7, 0)), ("2026-12-25", (25, 0, 0))):
            t = time.localtime(matrix.when(text, now))
            self.assertEqual((t.tm_mday, t.tm_hour, t.tm_min), want, text)
        for text in ("", "9", "25:00", "13:00pm", "duane", "2026-13-01"):
            self.assertIsNone(matrix.when(text, now), text)

    def test_operator_message_is_keyed(self):
        self.start(transmit=True)
        self.home.incoming.append(("@op:test", "this is just chat, not for the radio"))
        self.home.incoming.append(("@op:test", "!tx cq de test"))
        self.said(lambda s: any(x.startswith("Sent.") for x in s))
        self.assertEqual("".join(self.fake.keyed), "CQ DE TEST ^BK")
        self.assertTrue(any("Added <BK>" in x for x in self.home.said))
        self.assertFalse(self.fake.transmitting)
        self.assertNotIn("OLD", "".join(self.fake.keyed))      # nothing from before the bot started

    def test_transmit_off_in_the_settings_cannot_be_overridden_from_the_room(self):
        self.start(transmit=False)
        self.home.incoming.append(("@op:test", "!tx cq"))
        self.said(lambda s: any("switched off (transmit = false" in x for x in s))
        self.home.incoming.append(("@op:test", "!tx on"))
        self.said(lambda s: sum("switched off (transmit = false" in x for x in s) == 2)
        self.assertEqual(self.fake.keyed, [])
        self.assertEqual(self.fake.tx_log, [])

    def test_sidetone_works_with_transmit_off_and_never_transmits(self):
        self.start(transmit=False)
        self.home.incoming.append(("@stranger:test", "!sidetone nope"))      # not an operator: ignored
        self.home.incoming.append(("@op:test", "!sidetone test"))
        self.said(lambda s: any(x.startswith("Sounded, not transmitted.") for x in s))
        self.assertEqual("".join(self.fake.keyed), "TEST ^BK")
        self.assertTrue(any("Sidetone only" in x for x in self.home.said))
        self.assertFalse(any(x.startswith("TX on") or "\nTX on" in x for x in self.home.said))
        self.assertFalse(self.fake.transmitting)

    def test_only_operators_transmit_and_chat_is_left_alone(self):
        self.start(transmit=True)
        before = len(self.home.said)
        for text in ("!tx cq", "!stop", "!help", "!status", "!ok", "!sidetone cq", "hello"):
            self.home.incoming.append(("@stranger:test", text))                # not an operator: no answer at all
        self.home.incoming.append(("@op:test", "cq cq de test"))             # no !tx: conversation
        self.home.incoming.append(("@op:test", "!frequency 144.060"))        # some other bot's command
        self.home.incoming.append(("@op:test", "!help"))
        self.said(lambda s: any("!tx TEXT" in x for x in s[before:]))
        self.assertEqual(len(self.home.said), before + 1)                    # only !help was answered
        self.assertEqual(self.fake.keyed, [])
        self.assertEqual(self.fake.tx_log, [])

    def test_what_cannot_be_sent_is_reported(self):
        self.start(transmit=True)
        self.home.incoming.append(("@op:test", "!tx hello ~ world"))
        self.said(lambda s: any(x.startswith("NOT sent.") and "~" in x for x in s))
        self.assertEqual(self.fake.keyed, [])

    def test_copied_text_is_posted(self):
        script = os.path.join(self.tmp.name, "decoder.py")
        with open(script, "w") as f:
            f.write("import time\nprint('[13:33:20] > CQ CQ DE W1AW', flush=True)\ntime.sleep(0.1)\n"
                    "print('[13:33:25] > K', flush=True)\ntime.sleep(30)\n")
        self.start(decoder=f"{sys.executable} {script}")
        self.said(lambda s: "Received CW (7.030): `CQ CQ DE W1AWK`" in s)      # pieces are joined as they come
        entry, = copylog.read()                                                 # and it is in the log the rig page shows
        self.assertEqual([entry[k] for k in ("kind", "freq", "text", "done")], ["rx", "7.030", "CQ CQ DE W1AWK", True])

    def test_decoder_is_restarted_and_radio_power_is_reported(self):
        script = os.path.join(self.tmp.name, "decoder.py")
        with open(script, "w") as f:
            f.write("print('[1] > CQ', flush=True)\n")             # copies once, then dies
        self.start(decoder=f"{sys.executable} {script}")
        self.said(lambda s: any("Not copying: the decoder stopped (exit 0)" in x for x in s))
        self.said(lambda s: "Received CW (7.030): `CQ`" in s)
        self.assertFalse(any("radio" in x.lower() and "switched off" in x for x in self.home.said))
        self.fake.on = False
        self.said(lambda s: "The radio has been switched off." in s, seconds=30)
        self.fake.on = True
        self.said(lambda s: "The radio is on." in s, seconds=30)

    def cw_decoder(self):
        script = os.path.join(self.tmp.name, "decoder.py")
        with open(script, "w") as f:            # copies something all the time
            f.write("import time\nwhile True:\n    print('TEST', flush=True)\n    time.sleep(1)\n")
        return f"{sys.executable} {script}"

    def test_nothing_is_copied_outside_cw(self):
        copies = lambda s: sum("CW (7.030): `TEST" in x for x in s)
        self.fake.store["04"] = b"\x00\x01"     # LSB from the start
        self.start(decoder=self.cw_decoder(), decoder_lag=0.0)
        self.said(lambda s: "The radio is in LSB: not copying until it is in CW." in s)
        self.fake.store["04"] = b"\x01\x01"     # from one voice mode to another is not news
        time.sleep(5)
        self.assertEqual(copies(self.home.said), 0)
        self.assertEqual(sum("not copying until" in x for x in self.home.said), 1)
        self.home.incoming.append(("@op:test", "!status"))
        self.said(lambda s: any("The radio is in USB: not copying" in x for x in s))
        self.fake.store["04"] = b"\x07\x01"     # CW-R counts as CW
        self.said(lambda s: "The radio is in CW: copying again." in s)
        self.said(lambda s: copies(s) > 0)

    def test_cw_only_can_be_switched_off(self):
        self.fake.store["04"] = b"\x00\x01"
        self.start(decoder=self.cw_decoder(), cw_only=False)
        self.said(lambda s: "Received CW (7.030): `TEST`" in s)
        self.assertFalse(any("not copying" in x for x in self.home.said))

    def test_missing_decoder_is_said_not_fatal(self):
        self.start(decoder="no-such-decoder-program --wpm 20")
        self.said(lambda s: any("no-such-decoder-program is not installed" in x for x in s))

    def test_copy_from_noise_is_not_posted(self):
        import array
        import math
        import random
        rnd = random.Random(2)
        noise = array.array("h", [int(rnd.gauss(0, 400)) for _ in range(ic705.BLOCK)]).tobytes()
        tone = array.array("h", [int(3000 * math.sin(i * 2 * math.pi * 600 / 48000)) for i in range(ic705.BLOCK)]).tobytes()
        audio_file = os.path.join(self.tmp.name, "audio.py")
        flag = os.path.join(self.tmp.name, "signal")
        with open(audio_file, "w") as f:        # stands in for pw-record: noise, or a tone while the flag file exists
            f.write(f"import os, sys, time\nnoise, tone = {noise!r}, {tone!r}\nwhile True:\n"
                    f"    sys.stdout.buffer.write(tone if os.path.exists({flag!r}) else noise)\n"
                    "    sys.stdout.buffer.flush(); time.sleep(0.01)\n")
        script = os.path.join(self.tmp.name, "decoder.py")
        with open(script, "w") as f:            # "copies" E from noise, and CQ once the flag file exists
            f.write(f"import os, time\nwhile True:\n    print('CQ DE W1AW' if os.path.exists({flag!r}) else 'E', flush=True)\n"
                    "    time.sleep(0.5)\n")
        real = ic705.audio_source
        ic705.audio_source = lambda cfg: subprocess.Popen([sys.executable, audio_file], stdout=subprocess.PIPE)
        try:
            self.start(decoder=f"{sys.executable} {script}", signal_gate=True, gate_seconds=1.0)
            time.sleep(3)                       # the detector learns the noise; E's keep coming and are dropped
            self.assertFalse(any("Received CW" in x for x in self.home.said), self.home.said)
            open(flag, "w").close()                 # a signal starts: one message, filled in as it goes
            self.said(lambda s: any(x.startswith("Receiving CW (7.030): `CQ DE W1AW") and x.endswith("…") for x in s))
            first = next(i for i, x in enumerate(self.home.said) if x.startswith("Receiving CW")) + 1
            os.remove(flag)                         # the signal stops: the same message is finished
            self.said(lambda s: any(x.startswith("Received CW (7.030): `CQ DE W1AW") for x in s))
            self.assertEqual(set(self.home.edits), {f"${first}"})       # every update edited that one message
            self.assertEqual(sum(x.startswith("Received CW") for x in self.home.said), 1)
            self.assertFalse(any("`E" in x for x in self.home.said), self.home.said)
            # the same signal while the radio is transmitting is our own sending, and says so
            self.fake.transmitting = True
            open(flag, "w").close()
            self.said(lambda s: any(x.startswith("Sending CW (7.030): `CQ DE W1AW") for x in s))
            os.remove(flag)
            self.said(lambda s: any(x.startswith("Sent CW (7.030): `CQ DE W1AW") for x in s))
            self.fake.transmitting = False
            # (this pretend decoder has no lag, so a word can be copied before the radio is seen to transmit)
            self.assertLessEqual(sum(x.startswith("Received CW") for x in self.home.said), 2)
            self.assertEqual([e["kind"] for e in copylog.read() if e["done"]][-1], "tx")
            # so is what `ic705.py cw` sends, which has the radio to itself meanwhile
            sent = sum(x.startswith("Sent CW") for x in self.home.said)
            copylog.sending("tx", 30)
            time.sleep(1)
            open(flag, "w").close()
            time.sleep(3)
            os.remove(flag)
            copylog.sending("tx", 0)
            self.said(lambda s: sum(x.startswith("Sent CW") for x in s) > sent)
            # in another mode, a signal gets no message at all
            self.fake.store["04"] = b"\x00\x01"
            self.said(lambda s: "The radio is in LSB: not copying until it is in CW." in s)
            time.sleep(1.5)                         # whatever was open is finished
            before = len(self.home.said)
            open(flag, "w").close()
            time.sleep(4)
            self.assertEqual(self.home.said[before:], [])
        finally:
            ic705.audio_source = real

    def test_assistant_runs_commands_for_an_operator_and_cannot_transmit(self):
        model = FakeModel(("bash", "echo no-tx=$IC705_NO_TX; ./ic705.py cw TEST --tx 2>&1 | tail -1"), "It is on 7.030.",
                          "should not be asked")
        self.start(transmit=True, agent=model.settings())
        self.home.incoming.append(("@stranger:test", "@bot what frequency?"))        # not an operator: not for the assistant
        self.home.incoming.append(("@op:test", "@bot what frequency?"))
        self.said(lambda s: "It is on 7.030." in s)
        self.assertEqual(len(model.requests), 2)
        path, auth, first = model.requests[0]
        self.assertEqual((path, auth, first["model"]), ("/v1/chat/completions", "Bearer k", "m"))
        self.assertEqual(first["tools"][0]["function"]["name"], "bash")
        self.assertIn("YOU NEVER TRANSMIT", first["messages"][0]["content"])
        self.assertIn("@op:test (an operator) says in the room: @bot what frequency?", first["messages"][-1]["content"])
        self.assertFalse(any("stranger" in m.get("content") or "" for m in first["messages"]))
        output = model.requests[1][2]["messages"][-1]
        self.assertEqual(output["role"], "tool")
        self.assertIn("no-tx=1", output["content"])
        self.assertIn("transmitting is switched off here", output["content"])
        self.assertTrue(any(x.startswith("$ echo no-tx") for x in self.home.said))     # the room saw the command
        self.assertEqual(self.fake.keyed, [])
        self.assertFalse(self.fake.transmitting)

    def test_assistant_answers_only_an_operator_who_addresses_it(self):
        model = FakeModel("one", "two", "three")
        self.start(agent=model.settings())
        for who, text in (("@op:test", "hello everyone"), ("@op:test", "the robot is neat"), ("@stranger:test", "@bot hi"),
                          ("@stranger:test", "Radio bot: hi"), ("@op:test", "mail me at op@bot.example")):
            self.home.incoming.append((who, text))
        time.sleep(1.5)
        self.assertEqual(model.requests, [])                    # none of that was for it, or went to the model
        self.home.incoming.append(("@op:test", "@bot hi"))
        self.said(lambda s: "one" in s)
        self.home.incoming.append(("@op:test", "Radio bot: hi"))          # a mention as a chat program marks it
        self.said(lambda s: "two" in s)
        self.home.incoming.append(("@op:test", "hey @bot:test, hi"))
        self.said(lambda s: "three" in s)
        told = " ".join(m["content"] for m in model.requests[-1][2]["messages"] if m["role"] == "user")
        self.assertNotIn("hello everyone", told)
        self.assertNotIn("stranger", told)

    def test_assistant_hints_after_received_cw_without_a_shell(self):
        model = FakeModel(("bash", "touch pwned"), "Hint: `W1AW DE AI7XP K`\nThey called CQ.")
        script = os.path.join(self.tmp.name, "decoder.py")
        with open(script, "w") as f:
            f.write("import time\ntime.sleep(1)\nprint('CQ CQ DE W1AW K', flush=True)\ntime.sleep(60)\n")
        self.start(decoder=f"{sys.executable} {script}", agent=model.settings())
        self.said(lambda s: any(x.startswith("Hint: `W1AW DE AI7XP K`") for x in s))
        for _, _, body in model.requests:
            self.assertNotIn("tools", body)             # what came off the air never gets a shell
        self.assertIn("Received CW (7.030): `CQ CQ DE W1AW K`", model.requests[0][2]["messages"][1]["content"])
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(matrix.IC705), "pwned")))
        self.assertFalse(any(x.startswith("$") for x in self.home.said))

    def test_a_declined_hint_is_not_posted_and_cannot_be_sent(self):
        model = FakeModel("Hint: `NONE`\nSingle stray O is too little to decode.", "Hint: `NONE`\nNothing to answer.")
        script = os.path.join(self.tmp.name, "decoder.py")
        with open(script, "w") as f:
            f.write("import time\ntime.sleep(1)\nprint('O', flush=True)\ntime.sleep(60)\n")
        self.start(transmit=True, decoder=f"{sys.executable} {script}", agent=model.settings())
        self.said(lambda s: any("Received CW" in x for x in s) and model.requests)
        time.sleep(1)
        self.assertFalse(any("NONE" in x or "stray" in x for x in self.home.said))
        self.home.incoming.append(("@op:test", "@bot what do I send?"))
        self.said(lambda s: any("Nothing to answer." in x for x in s))
        self.assertFalse(any("!ok sends it" in x for x in self.home.said))
        self.home.incoming.append(("@op:test", "!ok"))
        self.said(lambda s: any("no hint waiting" in x for x in s))
        self.assertEqual(self.fake.keyed, [])

    def test_what_counts_as_a_declined_hint(self):
        import agent
        for said in ("NONE", "NONE.", "None - only a stray O.", "Hint: NONE", "Hint: `NONE <BK>`\nToo little.", "Too little.\nHint: `NONE`"):
            self.assertTrue(agent.declined(said), said)
        for said in ("Hint: `W1AW DE AI7XP K`\nNone of it was clear.", "Hint: `AGN PSE`\nNONE", "NONEXISTENT"):
            self.assertFalse(agent.declined(said), said)

    def test_ok_sends_the_hint_once_and_only_for_an_operator(self):
        model = FakeModel("Hint: `W1AW DE AI7XP K`\nThey called CQ.", "Hint: `W1AW DE AI7XP <NAME> K`\nGive your name.")
        self.start(transmit=True, agent=model.settings())
        self.home.incoming.append(("@op:test", "!ok"))
        self.said(lambda s: any("no hint waiting" in x for x in s))
        self.home.incoming.append(("@op:test", "@bot what do I send to W1AW?"))
        self.said(lambda s: any(x.startswith("Hint: `W1AW DE AI7XP K`") and x.endswith("!ok sends it as it is.") for x in s))
        self.assertEqual(self.fake.keyed, [])                   # a hint by itself sends nothing
        self.home.incoming.append(("@stranger:test", "!ok"))        # not an operator: ignored, and the hint is kept
        time.sleep(1)
        self.assertEqual(self.fake.keyed, [])
        self.home.incoming.append(("@op:test", "!ok"))
        self.said(lambda s: any(x.startswith("Sent.") for x in s))
        self.assertEqual("".join(self.fake.keyed), "W1AW DE AI7XP K")
        self.home.incoming.append(("@op:test", "!ok"))          # one approval, one transmission
        self.said(lambda s: sum("no hint waiting" in x for x in s) == 2)
        self.home.incoming.append(("@op:test", "@bot and then?"))
        self.said(lambda s: any("<NAME>" in x for x in s))
        self.home.incoming.append(("@op:test", "!ok"))
        self.said(lambda s: any("has a blank to fill in" in x for x in s))
        self.assertEqual("".join(self.fake.keyed), "W1AW DE AI7XP K")

    def test_a_hint_shows_the_ending_that_ok_will_send(self):
        model = FakeModel("Hint: `r ur 599 sk`\nA report.", "Hint: `ur 599`\nA report.", "Hint: `name is_`\nMore to come.")
        self.start(transmit=True, agent=model.settings())
        for ask, shown, keyed in (("one", "R UR 599 <SK>", "R UR 599 ^SK"), ("two", "UR 599 <BK>", "UR 599 ^BK"), ("three", "NAME IS", "NAME IS")):
            self.fake.keyed.clear()
            self.home.incoming.append(("@op:test", f"@bot {ask}?"))
            self.said(lambda s: any(x.startswith(f"Hint: `{shown}`") for x in s))
            self.assertEqual(self.fake.keyed, [])
            sent = sum(x.startswith("Sent.") for x in self.home.said)
            self.home.incoming.append(("@op:test", "!ok"))
            self.said(lambda s: f"Sending the hint: `{shown}`" in s and sum(x.startswith("Sent.") for x in s) > sent)
            self.assertEqual("".join(self.fake.keyed), keyed)

    def test_ok_does_nothing_with_transmit_off(self):
        model = FakeModel("Hint: `W1AW DE AI7XP K`\nThey called CQ.")
        self.start(transmit=False, agent=model.settings())
        self.home.incoming.append(("@op:test", "@bot what do I send?"))
        self.said(lambda s: any(x.startswith("Hint: `W1AW DE AI7XP K`") for x in s))
        self.assertFalse(any("!ok sends it" in x for x in self.home.said))
        self.home.incoming.append(("@op:test", "!ok"))
        self.said(lambda s: any("switched off (transmit = false" in x for x in s))
        self.assertEqual(self.fake.keyed, [])

    def test_assistant_stays_quiet_about_noise_and_survives_a_dead_server(self):
        import agent
        model = FakeModel("NONE")
        a = agent.Agent(model.settings())
        self.assertIsNone(a.turn("Received CW: `E`"))
        model.answers.append("Hint: NONE")
        self.assertIsNone(a.turn("Received CW: `S`"))
        model.server.shutdown()
        model.server.server_close()
        with self.assertRaises(agent.AgentError):
            a.turn("Received CW: `T`")
        self.assertEqual([m["role"] for m in a.messages], ["user", "assistant"] * 2)    # the failed turn left nothing behind

    def test_copy_is_compared_with_what_was_sent(self):
        self.assertIsNone(copylog.misses("QRL? DE AI7XP", "QRL?DE AI7 XP"))      # spaces do not count
        self.assertIsNone(copylog.misses("A = B +", "A <BT> B <AR>"))
        self.assertEqual(copylog.misses("QRL? DE AI7XP", "RL? DE AI7XP"), [0])
        self.assertIsNone(copylog.misses("UR 599 <BK>", "UR 599<BK>"))
        self.assertIsNone(copylog.misses("UR 599 <BK>", "UR 599 BK"))            # a prosign or its letters
        self.assertEqual(copylog.misses("UR 599 <BK>", "R 599 ="), [0, 8, 9])
        self.assertEqual(copylog.misses("QRL?", ""), [0, 1, 2, 3])
        self.assertEqual(copylog.misses("TEST", "TESTE"), [])                    # something added
        self.assertEqual(copylog.misses("CQ DE W1AW", "CQ DE W1EW"), [8])

    def test_our_own_sending_is_logged_as_it_was_sent(self):
        d = decoder.Decoder({"settle_seconds": 0.3, "quiet_seconds": 0.3})
        d.tuned, d.listening = lambda: "7.030", True
        threading.Thread(target=d.writer, daemon=True).start()
        self.addCleanup(d.stop)

        def one(copy, text, how="tx", complete=True):
            started = copylog.sending(how, 30, text)
            d.note_sending(); d.we_send(how); d.ours_heard, d.last_signal = True, time.monotonic()
            d.copied.put(copy)
            time.sleep(0.4)
            copylog.sending(how, 0, text, started, complete)
            d.note_sending()
            time.sleep(1.2)
            d.note_sending()                # the file still tells of it: it is not taken for another one
            return copylog.read()[-1]
        e = one("RL? DE AI7XP K", "QRL? DE AI7XP K")
        self.assertEqual([e.get(k) for k in ("kind", "text", "sent", "wrong", "done")], ["tx", "RL? DE AI7XP K", "QRL? DE AI7XP K", [0], True])
        e = one("CQDE AI7XP", "CQ DE AI7XP", "sidetone")
        self.assertEqual([e.get(k) for k in ("kind", "sent", "wrong")], ["sidetone", "CQ DE AI7XP", None])
        e = one("CQ C", "CQ CQ CQ", complete=False)     # stopped: what was sent is not known
        self.assertEqual([e.get(k) for k in ("text", "sent", "wrong")], ["CQ C", None, None])
        d.spans[-1][1:] = [-1e8, -1e8]          # long ago
        d.last_signal = time.monotonic()
        d.copied.put("CQ DE W1AW")
        time.sleep(1.2)
        e = copylog.read()[-1]
        self.assertEqual([e.get(k) for k in ("kind", "text", "sent")], ["rx", "CQ DE W1AW", None])

    def test_the_room_sees_what_was_really_sent(self):
        self.start()
        copylog.add(id=1, t=time.time(), kind="tx", freq="7.030", text="RL?", done=True, sent="QRL?", wrong=[0])
        self.said(lambda s: "Sent CW (7.030): `QRL?` (decoded as `RL?`)" in s)
        copylog.add(id=2, t=time.time(), kind="tx", freq="7.030", text="CQDE X", done=True, sent="CQ DE X")
        self.said(lambda s: "Sent CW (7.030): `CQ DE X`" in s)
        copylog.add(id=3, t=time.time(), kind="tx", freq="7.030", text="", done=True, sent="K", wrong=[0])
        self.said(lambda s: "Sent CW (7.030): `K` (nothing was decoded)" in s)

    def test_the_room_gets_the_english_under_what_was_received(self):
        model = FakeModel("W1AW calls anyone & <waits>.", "NONE")
        self.start(agent=model.settings(hints=False, english=True))
        copylog.add(id=1, t=time.time(), kind="rx", freq="7.030", text="CQ DE W1AW K", done=True)
        self.said(lambda s: "Received CW (7.030): `CQ DE W1AW K`\nIn English: W1AW calls anyone & <waits>." in s)
        copylog.add(id=2, t=time.time(), kind="tx", freq="7.030", text="W1AW DE N0CALL", done=True)
        copylog.add(id=3, t=time.time(), kind="rx", freq="7.030", text="E E T", done=True)
        self.said(lambda s: "Received CW (7.030): `E E T`" in s)
        end = time.monotonic() + 5
        while len(model.requests) < 2 and time.monotonic() < end:
            time.sleep(0.05)
        time.sleep(0.5)
        self.assertEqual(len(model.requests), 2)                # not for our own
        self.assertEqual(sum("In English" in x for x in self.home.said), 1)
        self.assertIn("we sent: W1AW DE N0CALL", model.requests[1][2]["messages"][1]["content"])
        self.assertTrue(all("tools" not in body for _, _, body in model.requests))

    def test_late_copy_of_our_own_sending_is_ours(self):
        d = decoder.Decoder({"lag": 5.0, "gate_seconds": 8.0})
        now = time.monotonic()
        d.we_send("tx")
        ended = d.spans[-1][2]
        self.assertEqual(d.whose(ended + 4), "tx")
        self.assertEqual(d.whose(ended + 6), "rx")          # nothing of ours was in the audio: this is a reply
        d.ours_heard, d.last_signal = True, now
        self.assertEqual(d.whose(ended + 6), "tx")          # no other signal since: it can only be ours
        d.last_signal = ended + 3                           # someone answered
        self.assertEqual(d.whose(ended + 6), "tx")          # but ours comes out of the decoder first
        d.ours_copied = True
        self.assertEqual(d.whose(ended + 6), "rx")
        self.assertEqual(d.whose(ended + 9), "rx")
        d.we_send("tx")                                     # more of the same sending
        self.assertTrue(d.ours_heard and d.ours_copied)
        d.spans[-1][1:] = [now - 70, now - 60]
        d.we_send("tx")                                     # a new one
        self.assertFalse(d.ours_heard or d.ours_copied)

    def test_copy_with_times_goes_to_whoever_was_sending(self):
        d = decoder.Decoder({"settle_seconds": 0.5, "quiet_seconds": 0.3})
        d.tuned = lambda: "144.060"
        now = time.monotonic()
        clock = time.time() - now
        d.we_send("tx", now - 20, now - 10)                     # we sent, were answered at once, and sent again
        d.sendings[1.0] = {"how": "tx", "text": "WHERE R U <BK>", "complete": True, "seen": now, "going": False, "over": 1}
        copylog.sending("tx", 0, "TU <SK>", now - 5 + clock, True, now - 3 + clock)
        d.note_sending()
        said = [("WHERE", 19), (" ", 17), ("R U ", 16), ("<BK>", 11), (" ", 9.7), ("BK UTAH", 9.5), (" K", 6), ("TU <SK>", 4.5), ("E E", 1)]
        for part in (said[:6], said[6:]):                       # all of it late, and two overs in one piece
            d.copied.put(d.pieces(json.dumps({"t": 100, "committed": "", "now": 100, "tokens": [[text, 100 - ago] for text, ago in part]})))
        threading.Thread(target=d.writer, daemon=True).start()
        self.addCleanup(d.stop)
        end = time.monotonic() + 8
        while (len(copylog.read()) < 4 or not all(e["done"] for e in copylog.read())) and time.monotonic() < end:
            time.sleep(0.05)
        self.assertEqual([(e["kind"], e["text"], e.get("sent"), e.get("wrong")) for e in copylog.read()],
                         [("tx", "WHERE R U <BK>", "WHERE R U <BK>", None), ("rx", "BK UTAH K", None, None),
                          ("tx", "TU <SK>", "TU <SK>", None), ("rx", "E E", None, None)])

    def test_what_the_decoder_prints(self):
        d = decoder.Decoder({})
        self.assertEqual(d.pieces("[1] > CQ DE"), [("CQ DE", None)])
        self.assertEqual(d.pieces('{"t":7.2,"committed":"CQ"}'), [("CQ", None)])        # a code-smore that gives no times
        self.assertEqual((d.pieces('{"t":7.2,"end":true}'), d.pieces("{broken"), d.pieces("\n")), ([], [], []))
        (text, heard), = d.pieces('{"committed":"K","now":9.0,"tokens":[["K",7.0]]}')
        self.assertAlmostEqual(time.monotonic() - heard, 2.0, delta=0.2)

    def test_the_newest_letters_show_before_the_decoder_settles_on_them(self):
        d = decoder.Decoder({"signal_gate": False})
        texts = lambda line: "".join(ch for ch, _ in d.tail(line))
        self.assertIsNone(d.tail('{"t":1,"committed":"E"}'))         # no previews: nothing to guess
        d.settled = ""
        self.assertEqual(texts('{"t":2,"preview":"CQ XE"}'), "CQ XE")
        self.assertEqual(texts('{"t":2.5,"preview":"CQ XP"}'), "CQ XP")
        self.assertEqual(texts('{"t":2,"committed":"CQ","now":2.5,"tokens":[["CQ",1]]}'), " XP")
        self.assertEqual(texts('{"t":3,"preview":"CQ XP B"}'), " XP B")
        self.assertIsNone(d.tail('{"t":3,"end":true}'))
        d.cfg["signal_gate"] = True                                 # and not out of noise
        self.assertEqual(texts('{"t":4,"preview":"CQ XP BE"}'), "")

        d = decoder.Decoder({"settle_seconds": 1.0, "quiet_seconds": 0.5})
        d.tuned, d.listening = lambda: "144.060", True
        now = d.last_signal = time.monotonic()
        d.we_send("tx", now - 20, now - 5)
        d.copied.put({"pieces": [("TU ", now - 8), ("W1", now - 4)], "tail": [("A", now - 1), ("W", now - 1)]})
        threading.Thread(target=d.writer, daemon=True).start()
        self.addCleanup(d.stop)
        newest = lambda: [(e["kind"], e["text"], e.get("tail"), e["done"]) for e in copylog.read()]
        def wait(what):
            end = time.monotonic() + 6
            while what not in newest() and time.monotonic() < end:
                time.sleep(0.02)
            self.assertIn(what, newest())
        wait(("rx", "W1", "AW", False))
        d.copied.put({"pieces": [("AW", now - 1)], "tail": []})
        wait(("rx", "W1AW", None, True))

    def test_a_reply_is_not_added_to_what_we_sent(self):
        script = os.path.join(self.tmp.name, "decoder.py")
        go = os.path.join(self.tmp.name, "go")
        with open(script, "w") as f:    # copies our sending a little late, and then a reply close behind it
            f.write(f"import os, time\nwhile not os.path.exists({go!r}): time.sleep(0.05)\n"
                    "time.sleep(0.4)\nprint('CQ DE AI7XP', flush=True)\ntime.sleep(1.2)\n"
                    "print('AI7XP DE W1AW', flush=True)\ntime.sleep(0.3)\nprint(' K', flush=True)\ntime.sleep(60)\n")
        self.start(decoder=f"{sys.executable} {script}", decoder_lag=0.8, settle_seconds=3.0, quiet_seconds=3.0)
        self.decoder.spans.append(["tx", time.monotonic() - 1, time.monotonic()])             # our transmission has just ended
        open(go, "w").close()
        self.said(lambda s: "Received CW (7.030): `AI7XP DE W1AWK`" in s)
        self.assertIn("Sent CW (7.030): `CQ DE AI7XP`", self.home.said)
        self.assertFalse(any("AI7XP DE W1AW" in x for x in self.home.said if x.startswith("Sent")), self.home.said)

    def test_copy_format(self):
        self.assertEqual(decoder.clean_copy("[2026-12-26 13:33:20] > CQ DE W1AW\n"), "CQ DE W1AW")
        self.assertEqual(decoder.clean_copy("\x1b[2mTEST\x1b[22m"), "TEST")


if __name__ == "__main__":
    unittest.main()
