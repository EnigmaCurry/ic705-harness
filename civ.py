"""Icom CI-V for the IC-705 over its USB serial port. Standard library only.

A CI-V frame is  FE FE <to> <from> <command bytes...> FD.  The radio answers a
read with the same command bytes followed by data, a write with FB (OK), and
anything it does not accept with FA (NG).
"""

import collections
import fcntl
import glob
import json
import os
import re
import select
import struct
import termios
import time

PRE, END, OK, NG = 0xFE, 0xFD, 0xFB, 0xFA
RADIO_ADDR = 0xA4  # IC-705 default
CTRL_ADDR = 0xE0

MODES = {
    0x00: "LSB", 0x01: "USB", 0x02: "AM", 0x03: "CW", 0x04: "RTTY",
    0x05: "FM", 0x06: "WFM", 0x07: "CW-R", 0x08: "RTTY-R", 0x17: "DV",
}
MODE_CODES = {name: code for code, name in MODES.items()}

# Command 14: levels, each 0-255.
LEVELS = {
    "af": 0x01, "rf": 0x02, "sql": 0x03, "nr-level": 0x06, "pbt-inner": 0x07,
    "pbt-outer": 0x08, "cw-pitch": 0x09, "power": 0x0A, "mic": 0x0B,
    "key-speed": 0x0C, "notch": 0x0D, "comp-level": 0x0E, "bk-delay": 0x0F,
    "nb-level": 0x12, "monitor-level": 0x15, "vox-gain": 0x16, "anti-vox": 0x17,
}
# Command 16: functions, one byte each (mostly 0 = off, 1 = on).
FUNCS = {
    "preamp": 0x02, "agc": 0x12, "nb": 0x22, "nr": 0x40, "auto-notch": 0x41,
    "comp": 0x44, "monitor": 0x45, "vox": 0x46, "break-in": 0x47,
    "manual-notch": 0x48, "dial-lock": 0x50,
}
# Command 15: meters, each 0-255. Read only.
METERS = {"s": 0x02, "po": 0x11, "swr": 0x12, "alc": 0x13, "comp": 0x14, "vd": 0x15, "id": 0x16}

# Raw meter value -> real value, from the points Icom documents; linear between.
METER_SCALES = {
    "po": ("%", [(0, 0), (143, 50), (213, 100)]),
    "swr": (":1", [(0, 1.0), (48, 1.5), (80, 2.0), (120, 3.0), (255, 6.4)]),
    "vd": ("V", [(0, 0), (75, 5), (241, 16)]),
    "id": ("A", [(0, 0), (121, 2), (241, 4)]),
}
# Levels that have a natural unit: name -> (unit, value at 0, value at 255).
LEVEL_UNITS = {"key-speed": ("wpm", 6, 48), "cw-pitch": ("hz", 300, 900)}


class CivError(Exception):
    pass


class Rejected(CivError):
    """The radio answered NG."""


class NoReply(CivError):
    """The radio did not answer."""


Frame = collections.namedtuple("Frame", "dst src data")


def bcd(n, nbytes):
    """128, 2 -> b'\\x01\\x28'"""
    return bytes.fromhex(f"{n:0{2 * nbytes}d}")


def unbcd(data):
    return int(data.hex())


def freq_bytes(hz):
    """Frequency in Hz as the 5 BCD bytes CI-V uses, least significant first."""
    return bytes.fromhex(f"{hz:010d}")[::-1]


def bytes_freq(data):
    return int(data[::-1].hex())


def frame(payload, to=RADIO_ADDR, frm=CTRL_ADDR):
    return bytes([PRE, PRE, to, frm]) + bytes(payload) + bytes([END])


def split_frames(buf):
    """Return (complete frames in buf, the unfinished rest)."""
    frames = []
    while True:
        end = buf.find(END)
        if end < 0:
            return frames, buf
        chunk, buf = buf[:end], buf[end + 1:]
        start = chunk.rfind(bytes([PRE, PRE]))
        if start < 0:
            continue
        body = chunk[start + 2:]
        if len(body) >= 3:
            frames.append(Frame(body[0], body[1], bytes(body[2:])))


def interp(points, raw):
    """Piecewise-linear lookup through (raw, value) points."""
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if raw <= x1:
            return y0 + (y1 - y0) * (raw - x0) / (x1 - x0)
    return points[-1][1]


def s_units(raw):
    """S-meter reading: 120 is S9, 241 is S9+60 dB."""
    if raw <= 120:
        return f"S{round(raw / 120 * 9)}"
    return f"S9+{round((raw - 120) / 121 * 60)}dB"


def find_port():
    """The IC-705's first serial port (USB A: CI-V), or None."""
    found = sorted(glob.glob("/dev/serial/by-id/usb-Icom_Inc._IC-705*-if00"))
    return found[0] if found else None


class Port:
    """The serial port, raw, locked so two harness processes cannot interleave."""

    def __init__(self, path, lock_timeout=5.0):
        self.path = path
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        # Linux raises DTR and RTS when a serial port is opened, and the IC-705
        # can be set to transmit or key CW on those lines (USB SEND / USB
        # Keying). Measured on this radio: the lines are NOT raised if the
        # port's speed was left at 0 by whoever closed it last, and CI-V works
        # all the same (the speed means nothing on USB). So this program always
        # leaves the speed at 0. The first open after the radio is plugged in,
        # or after another program used the port, still raises them for a
        # moment; `raised` records that, and they are dropped at once.
        self.raised = self.lines_up()
        self.drop_lines()
        self.locked = False
        if not self.acquire(lock_timeout):
            os.close(self.fd)
            raise CivError(f"{path} is in use by another ic705 process")
        attrs = termios.tcgetattr(self.fd)
        attrs[0] = attrs[1] = attrs[3] = 0  # iflag, oflag, lflag: raw
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
        attrs[4] = attrs[5] = termios.B0   # see above: keeps RTS/DTR down on the next open
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        self.drop_lines()
        termios.tcflush(self.fd, termios.TCIOFLUSH)

    def acquire(self, timeout):
        """Take the lock that keeps two harness processes from talking to the
        radio at once. False if another process still holds it after `timeout`."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.locked = True
                return True
            except BlockingIOError:
                if time.monotonic() > deadline:
                    return False
                time.sleep(0.01)

    def release(self):
        """Let other harness processes use the radio (the web service does
        this between its polls)."""
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        self.locked = False

    def lines_up(self):
        """True if RTS or DTR is raised (False where that cannot be read)."""
        try:
            state = struct.unpack("I", fcntl.ioctl(self.fd, termios.TIOCMGET, b"\0\0\0\0"))[0]
        except OSError:
            return False
        return bool(state & (termios.TIOCM_RTS | termios.TIOCM_DTR))

    def drop_lines(self):
        try:
            bits = struct.pack("I", termios.TIOCM_DTR | termios.TIOCM_RTS)
            fcntl.ioctl(self.fd, termios.TIOCMBIC, bits)
        except OSError:
            pass  # not a real serial port (tests use a pty)

    def write(self, data):
        while data:
            select.select([], [self.fd], [])
            data = data[os.write(self.fd, data):]

    def read(self, timeout):
        ready, _, _ = select.select([self.fd], [], [], max(0.0, timeout))
        if not ready:
            return b""
        try:
            return os.read(self.fd, 4096)
        except BlockingIOError:
            return b""

    def close(self):
        os.close(self.fd)


class Radio:
    def __init__(self, port, addr=RADIO_ADDR, trace=None):
        self.port = port
        self.addr = addr
        self.trace = trace  # callable(direction, bytes) or None
        self.buf = b""
        self.queue = collections.deque()
        self.unsolicited = collections.deque(maxlen=1000)

    def send(self, payload):
        data = frame(payload, self.addr)
        if self.trace:
            self.trace(">", data)
        self.port.write(data)

    def recv(self, timeout):
        """The next frame from the radio, or None after `timeout` seconds. Our
        own frames echoed back (CI-V USB Echo Back) are dropped."""
        deadline = time.monotonic() + timeout
        while True:
            if self.queue:
                return self.queue.popleft()
            frames, self.buf = split_frames(self.buf)
            for f in frames:
                if self.trace:
                    self.trace("<", frame(f.data, f.dst, f.src))
                if f.src != CTRL_ADDR:
                    self.queue.append(f)
            if self.queue:
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self.buf += self.port.read(left)

    def ask(self, payload, timeout=1.0, retries=1):
        """Send a command. Return the data of the answer: for a read, the bytes
        after the echoed command; for a write, b''."""
        payload = bytes(payload)
        while (f := self.recv(0)) is not None:
            self.unsolicited.append(f)
        for _ in range(retries + 1):
            self.send(payload)
            deadline = time.monotonic() + timeout
            while (left := deadline - time.monotonic()) > 0:
                f = self.recv(left)
                if f is None:
                    break
                if f.dst == CTRL_ADDR and f.data[:1] == bytes([OK]):
                    return b""
                if f.dst == CTRL_ADDR and f.data[:1] == bytes([NG]):
                    raise Rejected(payload.hex(" "))
                if f.dst == CTRL_ADDR and f.data.startswith(payload) and len(f.data) > len(payload):
                    return f.data[len(payload):]
                self.unsolicited.append(f)
        raise NoReply(payload.hex(" "))

    def read(self, payload, **kw):
        """Like ask, but None if the radio rejects the command or stays silent."""
        try:
            return self.ask(payload, **kw)
        except (Rejected, NoReply):
            return None

    # -- the things most commands need --------------------------------------

    def radio_id(self):
        return self.ask([0x19, 0x00])[0]

    def freq(self):
        return bytes_freq(self.ask([0x03]))

    def set_freq(self, hz):
        self.ask(bytes([0x05]) + freq_bytes(hz))

    def mode(self):
        """(mode name, filter number, data mode on?)"""
        m = self.ask([0x04])
        d = self.read([0x1A, 0x06])
        return MODES.get(m[0], f"0x{m[0]:02x}"), m[1], bool(d and d[0])

    def set_mode(self, name, filt=None, data=None):
        cur_name, cur_filt, cur_data = self.mode()
        name = name or cur_name
        filt = filt or cur_filt
        self.ask([0x06, MODE_CODES[name], filt])
        if data is None:
            data = cur_data
        self.ask([0x1A, 0x06, 0x01, filt] if data else [0x1A, 0x06, 0x00, 0x00])

    def level(self, name):
        return unbcd(self.ask([0x14, LEVELS[name]]))

    def set_level(self, name, raw):
        self.ask(bytes([0x14, LEVELS[name]]) + bcd(raw, 2))

    def func(self, name):
        return self.ask([0x16, FUNCS[name]])[0]

    def set_func(self, name, value):
        self.ask([0x16, FUNCS[name], value])

    def meter(self, name):
        return unbcd(self.ask([0x15, METERS[name]]))

    def transmitting(self):
        return self.ask([0x1C, 0x00])[0] != 0

    def ptt(self, on):
        self.ask([0x1C, 0x00, 0x01 if on else 0x00])


# -- whole-radio state -------------------------------------------------------
#
# Nearly every setting follows one rule: sending a command prefix alone reads
# the value, and sending the prefix followed by that value writes it. A preset
# is therefore just {prefix: value} for every prefix the radio answers, known
# to this program by name or not.

def state_probes(menu_max=400):
    """Every command prefix worth asking the radio for, as bytes."""
    p = [[0x25, 0x00], [0x25, 0x01], [0x26, 0x00], [0x26, 0x01], [0x03], [0x04],
         [0x0F], [0x10], [0x11]]
    p += [[0x14, sub] for sub in range(0x01, 0x21)]
    p += [[0x16, sub] for sub in range(0x01, 0x71)]
    p += [[0x1A, 0x03], [0x1A, 0x04], [0x1A, 0x06]]
    p += [[0x1A, 0x02, n] for n in range(1, 9)]          # CW keyer memories
    p += [[0x1B, n] for n in range(3)]                    # repeater tone, TSQL, DTCS
    p += [[0x21, n] for n in range(3)]                    # RIT frequency, RIT, delta-TX
    p += [[0x27, 0x10]] + [[0x27, sub, 0x00] for sub in (0x14, 0x15, 0x16, 0x17, 0x19, 0x1A)]
    p += [[0x1A, 0x05, *bcd(n, 2)] for n in range(menu_max + 1)]  # menu settings
    return [bytes(x) for x in p]


def is_menu(key):
    return key.startswith("1a05")


def restore_order(key):
    """Menu settings first, then VFO frequency and mode, then the IF filter
    width (changing it centres the passband tuning, 14 07 and 14 08), then
    everything else (levels and functions can be remembered per mode)."""
    if is_menu(key):
        return 0
    if key[:2] in ("25", "26", "03", "04"):
        return 1
    if key == "1a03":
        return 2
    return 3


# A few values are read with one command and written with another.
WRITE_AS = {"03": "05", "04": "06"}


_menu = None


def menu_items():
    """{number: {"name": ..., "values": ...}} from menu_items.json: the names
    Icom's CI-V Reference Guide gives the 1A 05 items."""
    global _menu
    if _menu is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "menu_items.json")
        try:
            with open(path) as f:
                _menu = json.load(f)
        except OSError:
            _menu = {}
    return _menu


def menu_meaning(number, value):
    """What a menu item's value means, where the guide lists its values: '02' -> 'USB (A) RTS'."""
    hints = menu_items().get(number, {}).get("values", "")
    found = re.search(rf"(?:^|[ ,]){re.escape(value)}=(.*?)(?=,? ?\d+=|$)", hints)
    return found.group(1).strip(" ,") if found else None


def key_name(key):
    b = bytes.fromhex(key)
    if is_menu(key):
        item = menu_items().get(key[4:])
        return f"{key[4:]} {item['name']}" if item else f"{key[4:]} (menu item not in Icom's guide)"
    for table, cmd in ((LEVELS, 0x14), (FUNCS, 0x16)):
        if b[0] == cmd and len(b) == 2:
            for name, sub in table.items():
                if sub == b[1]:
                    return name
    fixed = {
        "2500": "selected VFO frequency", "2501": "unselected VFO frequency",
        "2600": "selected VFO mode", "2601": "unselected VFO mode",
        "03": "frequency", "04": "mode", "0f": "split/duplex", "10": "tuning step",
        "11": "attenuator", "1a03": "IF filter width", "1a04": "AGC time",
        "1a06": "data mode", "2100": "RIT frequency", "2101": "RIT", "2102": "delta-TX",
        "1b00": "repeater tone", "1b01": "TSQL tone", "1b02": "DTCS code",
        "2710": "scope",
    }
    if key in fixed:
        return fixed[key]
    if key.startswith("1a02"):
        return f"keyer memory {b[2]}"
    return "(unnamed)"
