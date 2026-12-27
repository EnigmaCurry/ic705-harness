#!/usr/bin/env python3
"""Operate an Icom IC-705 over USB: control, presets, audio, scope, guarded TX.

Run ./ic705.py --help, or see README.md.
"""

import argparse
import array
import cmath
import collections
import contextlib
import datetime
import fcntl
import io
import json
import math
import os
import queue
import re
import select
import shutil
import signal
import statistics
import subprocess
import struct
import sys
import termios
import threading
import time
import tomllib
import wave
from pathlib import Path

import audio
import civ
import copylog
import procedure
from civ import CivError

HERE = Path(__file__).resolve().parent
TX_DEFAULTS = {"max_power_pct": 10, "max_seconds": 30, "max_swr": 3.0}


class NoRadio(SystemExit):
    """The radio cannot be reached (off, unplugged, busy, no permission), which
    trying the command differently will not cure. Exit status 3."""


def load_config():
    path = Path(os.environ.get("IC705_CONFIG") or HERE / "ic705.toml")
    cfg = tomllib.loads(path.read_text()) if path.exists() else {}
    cfg["tx"] = {**TX_DEFAULTS, **cfg.get("tx", {})}
    return cfg


def presets_dir():
    return Path(os.environ.get("IC705_PRESETS") or HERE / "presets")


def port_path(args, cfg):
    return args.port or os.environ.get("IC705_PORT") or cfg.get("port") or civ.find_port()


OPEN_PORTS = []
KEYING_ITEMS = ("0125", "0126", "0127")   # USB SEND, USB Keying (CW), USB Keying (RTTY)

ACCESS_HELP = """\
No permission to open {path}.
For now (lasts until the radio is unplugged):
    sudo setfacl -m u:$USER:rw /dev/serial/by-id/usb-Icom_Inc._IC-705*
For good, on NixOS: add "dialout" to users.users.<you>.extraGroups, rebuild,
and log in again."""


def open_radio(args, cfg, check=True):
    path = port_path(args, cfg)
    if not path:
        raise NoRadio("No IC-705 serial port found. Is the radio on and plugged in?")
    try:
        port = civ.Port(path)
    except PermissionError:
        raise NoRadio(ACCESS_HELP.format(path=path))
    except (OSError, CivError) as e:
        raise NoRadio(f"Cannot open {path}: {e}")
    trace = None
    if args.verbose:
        trace = lambda d, data: print(f"  {d} {data.hex(' ')}", file=sys.stderr)
    radio = civ.Radio(port, cfg.get("address", civ.RADIO_ADDR), trace)
    OPEN_PORTS.append(port)
    if not check:
        return radio
    try:
        radio.radio_id()
    except CivError:
        raise NoRadio(f"The radio does not answer on {path}. Check that it is switched on and that "
                      "its CI-V address is A4h (MENU > SET > Connectors > CI-V).")
    if port.raised:
        wired = [f"{civ.menu_items().get(n, {}).get('name', n).split(' > ')[-1]} = {civ.menu_meaning(n, v.hex()) or v.hex()}"
                 for n in KEYING_ITEMS if (v := radio.read(bytes.fromhex("1a05" + n))) and v != b"\x00"]
        if wired:
            print("Warning: opening the serial port raised RTS and DTR for a moment, and the radio is set to "
                  f"act on them ({'; '.join(wired)}). It may have keyed for about a millisecond. This happens on "
                  "the first use after the radio is plugged in or after another program used the port.",
                  file=sys.stderr)
    return radio


# -- values ------------------------------------------------------------------

def parse_freq(text):
    """'14074000', '7030k', '14.074M', or a bare decimal taken as MHz -> Hz."""
    m = re.fullmatch(r"([0-9]*\.?[0-9]+)\s*(hz|k|khz|m|mhz)?", text.strip().lower().replace("_", ""))
    if not m:
        raise argparse.ArgumentTypeError(f"not a frequency: {text!r}")
    unit = m.group(2) or ("m" if "." in m.group(1) else "hz")
    return round(float(m.group(1)) * {"h": 1, "k": 1e3, "m": 1e6}[unit[0]])


def fmt_freq(hz):
    return f"{hz / 1e6:.6f} MHz"


def pct(raw):
    return raw * 100 / 255


def fmt_level(name, raw):
    if name in civ.LEVEL_UNITS:
        unit, lo, hi = civ.LEVEL_UNITS[name]
        return f"{lo + (hi - lo) * raw / 255:.0f} {unit} (raw {raw})"
    return f"{pct(raw):.0f}% (raw {raw})"


def parse_level(name, text):
    text = text.strip().lower()
    if name in civ.LEVEL_UNITS:
        unit, lo, hi = civ.LEVEL_UNITS[name]
        if text.endswith(unit):
            value = float(text[:-len(unit)])
            if not lo <= value <= hi:
                sys.exit(f"{name}: {lo} to {hi} {unit}")
            return round((value - lo) * 255 / (hi - lo))
    raw = round(float(text[:-1]) * 255 / 100) if text.endswith("%") else int(text)
    if not 0 <= raw <= 255:
        sys.exit(f"{name}: 0 to 255, or 0% to 100%")
    return raw


def fmt_meter(name, raw):
    if name == "s":
        return f"{civ.s_units(raw)} (raw {raw})"
    if name in civ.METER_SCALES:
        unit, points = civ.METER_SCALES[name]
        return f"{civ.interp(points, raw):.1f}{unit} (raw {raw})"
    return f"raw {raw}"


def level_reading(name, raw):
    """A level for --json. Every setting and meter there is {"value", "text"},
    with "unit" and the radio's own 0-255 "raw" where it has them."""
    unit, lo, hi = civ.LEVEL_UNITS.get(name, ("%", 0, 100))
    return {"value": round(lo + (hi - lo) * raw / 255), "unit": unit, "raw": raw, "text": fmt_level(name, raw)}


def meter_reading(name, raw):
    if name == "s":
        return {"value": civ.s_units(raw), "raw": raw, "text": fmt_meter(name, raw)}
    if name in civ.METER_SCALES:
        unit, points = civ.METER_SCALES[name]
        return {"value": round(civ.interp(points, raw), 1), "unit": unit.strip(), "raw": raw, "text": fmt_meter(name, raw)}
    return {"value": raw, "raw": raw, "text": fmt_meter(name, raw)}


PARAMS = [*civ.LEVELS, *civ.FUNCS, "att", "split"]


def read_param(r, name):
    """One setting, as level_reading describes."""
    if name in civ.LEVELS:
        return level_reading(name, r.level(name))
    if name in civ.FUNCS:
        value = r.func(name)
        return {"value": value, "text": str(value)}
    if name == "att":
        value = r.ask([0x11])[0]
        return {"value": civ.unbcd(bytes([value])), "unit": "dB", "text": f"{value:x} dB" if value else "off"}
    if name == "split":
        on = r.ask([0x0F])[0] == 1
        return {"value": on, "text": "on" if on else "off"}
    sys.exit(f"Unknown parameter {name!r}. See: ic705.py params")


def write_param(r, name, text):
    onoff = {"on": 1, "off": 0}
    if name in civ.LEVELS:
        r.set_level(name, parse_level(name, text))
    elif name in civ.FUNCS:
        r.set_func(name, onoff[text] if text in onoff else int(text))
    elif name == "att":
        db = {"on": 20, "off": 0}.get(text)
        r.ask([0x11, *civ.bcd(int(text) if db is None else db, 1)])
    elif name == "split":
        r.ask([0x0F, onoff[text]])
    else:
        sys.exit(f"Unknown parameter {name!r}. See: ic705.py params")


# -- text graphics -----------------------------------------------------------

def strip(values, width=72, top=None):
    """Values as one line of block characters, each column the max of its bucket."""
    if not values:
        return ""
    top = top or max(values) or 1
    width = min(width, len(values))
    out = []
    for i in range(width):
        bucket = values[i * len(values) // width:(i + 1) * len(values) // width] or [0]
        out.append(" ▁▂▃▄▅▆▇█"[min(8, round(max(bucket) / top * 8))])
    return "".join(out)


def peaks(values, margin, count=8):
    """Indexes of the strongest local maxima that stand `margin` above the median."""
    if len(values) < 3:
        return []
    floor = statistics.median(values)
    found = [i for i in range(len(values))
             if values[i] >= floor + margin
             and values[i] >= values[max(0, i - 1)] and values[i] >= values[min(len(values) - 1, i + 1)]]
    chosen = []
    gap = max(1, len(values) // 100)
    for i in sorted(found, key=lambda i: -values[i]):
        if all(abs(i - j) > gap for j in chosen):
            chosen.append(i)
        if len(chosen) == count:
            break
    return sorted(chosen)


# -- commands: information ---------------------------------------------------

def cmd_info(args, cfg):
    path = port_path(args, cfg)
    n = audio.nodes()
    found = {"serial_port": path, "audio_in": cfg.get("audio_source") or n["source"],
             "audio_out": cfg.get("audio_sink") or n["sink"], "tx_limits": cfg["tx"],
             "tx_switched_off": bool(os.environ.get("IC705_NO_TX"))}
    print(f"serial port:  {path or 'not found'}")
    print(f"audio in:     {found['audio_in'] or 'not found'}")
    print(f"audio out:    {found['audio_out'] or 'not found'}")
    if not path:
        return {**found, "answers": False}
    r = open_radio(args, cfg)
    model, transmitting, keying = r.radio_id(), r.transmitting(), {}
    print(f"radio:        answers at CI-V address {r.addr:02X}h, model id {model:02X}h")
    print(f"transmitting: {'YES' if transmitting else 'no'}")
    for n in KEYING_ITEMS:
        value = r.read(bytes.fromhex("1a05" + n))
        if value is not None:
            name = civ.menu_items().get(n, {}).get("name", n).split(" > ")[-1]
            keying[name] = civ.menu_meaning(n, value.hex()) or value.hex()
            print(f"{name + ':':13} {keying[name]}")
    t = cfg["tx"]
    print(f"tx limits:    {t['max_power_pct']}% power, {t['max_seconds']} s, SWR {t['max_swr']}")
    return {**found, "answers": True, "address": r.addr, "model_id": model, "transmitting": transmitting,
            "keying": keying}


def get_status(r):
    s = {}
    s["freq_hz"] = r.freq()
    s["mode"], s["filter"], s["data"] = r.mode()
    s["transmitting"] = r.transmitting()
    split = r.read([0x0F])
    s["split"] = bool(split and split[0] == 1)
    for name in ("af", "rf", "sql", "power"):
        s[name] = r.level(name)
    for name in ("preamp", "agc", "nb", "nr", "break-in"):
        try:
            s[name] = r.func(name)
        except CivError:
            s[name] = None
    att = r.read([0x11])
    s["att"] = att[0] if att else None
    for name in ("s", "vd"):
        s["meter_" + name] = r.meter(name)
    return s


def cmd_status(args, cfg):
    s = get_status(open_radio(args, cfg))
    print(f"{fmt_freq(s['freq_hz'])}  {s['mode']}{'-D' if s['data'] else ''}  filter {s['filter']}"
          f"{'  SPLIT' if s['split'] else ''}{'  ** TRANSMITTING **' if s['transmitting'] else ''}")
    print(f"S-meter {fmt_meter('s', s['meter_s'])}   supply {fmt_meter('vd', s['meter_vd'])}")
    print("  ".join(f"{n} {pct(s[n]):.0f}%" for n in ("af", "rf", "sql", "power")))
    print("  ".join(f"{n} {s[n]}" for n in ("preamp", "att", "agc", "nb", "nr", "break-in")))
    # The levels and meters among these are the radio's 0-255; "readings" says what they mean.
    return {**s, "readings": {**{n: level_reading(n, s[n]) for n in ("af", "rf", "sql", "power")},
                              **{"meter_" + n: meter_reading(n, s["meter_" + n]) for n in ("s", "vd")}}}


def cmd_freq(args, cfg):
    r = open_radio(args, cfg)
    if args.hz is not None:
        r.set_freq(args.hz)
    hz = r.freq()
    print(fmt_freq(hz))
    return {"freq_hz": hz}


def cmd_mode(args, cfg):
    r = open_radio(args, cfg)
    if args.name or args.filter or args.data is not None:
        name = args.name.upper() if args.name else None
        if name and name not in civ.MODE_CODES:
            sys.exit(f"Modes: {', '.join(civ.MODE_CODES)}")
        r.set_mode(name, args.filter, args.data)
    name, filt, data = r.mode()
    print(f"{name}{'-D' if data else ''} filter {filt}")
    return {"mode": name, "filter": filt, "data": data}


def cmd_params(args, cfg):
    print("levels (0-255, or N%):  " + ", ".join(civ.LEVELS))
    print("  key-speed also takes 20wpm; cw-pitch also takes 600hz")
    print("functions (on/off or a number):  " + ", ".join(civ.FUNCS))
    print("  agc: 1 fast, 2 mid, 3 slow;  break-in: 0 off, 1 semi, 2 full")
    print("other:  att (on/off), split (on/off)")
    print("meters (read only):  " + ", ".join(civ.METERS))
    return {"levels": list(civ.LEVELS), "functions": list(civ.FUNCS), "other": ["att", "split"],
            "meters": list(civ.METERS), "modes": list(civ.MODE_CODES)}


def cmd_get(args, cfg):
    r = open_radio(args, cfg)
    found = {}
    for name in args.names or PARAMS:
        try:
            found[name] = read_param(r, name)
        except CivError:
            found[name] = None
        print(f"{name:14} {found[name]['text'] if found[name] else 'n/a'}")
    return found


def cmd_set(args, cfg):
    r = open_radio(args, cfg)
    try:
        write_param(r, args.name, args.value)
    except (KeyError, ValueError):
        sys.exit(f"{args.name} does not take {args.value!r}. See: ic705.py params")
    now = read_param(r, args.name)
    print(f"{args.name:14} {now['text']}")
    return {args.name: now}


def cmd_meter(args, cfg):
    r = open_radio(args, cfg)
    names = args.names or list(civ.METERS)
    if unknown := [n for n in names if n not in civ.METERS]:
        sys.exit(f"Unknown meter {unknown[0]!r}. Meters: {', '.join(civ.METERS)}")
    end = time.monotonic() + args.watch if args.watch else None
    started, samples = time.monotonic(), []
    while True:
        now = {n: r.meter(n) for n in names}
        print("  ".join(f"{n} {fmt_meter(n, raw)}" for n, raw in now.items()), flush=True)
        if args.json:
            samples.append({"t": round(time.monotonic() - started, 2),
                            **{n: meter_reading(n, raw) for n, raw in now.items()}})
        if not end or time.monotonic() >= end:
            break
        time.sleep(args.interval)
    if args.json:
        return {"samples": samples} if end else {n: samples[0][n] for n in names}


def cmd_monitor(args, cfg):
    """Print what the radio reports by itself (needs CI-V Transceive ON)."""
    r = open_radio(args, cfg)
    end = time.monotonic() + args.seconds if args.seconds else None
    changes = []
    try:
        while not end or time.monotonic() < end:
            f = r.recv(0.5)
            if f is None:
                continue
            d = f.data
            if d[0] == 0x00 and len(d) == 6:
                change = {"freq_hz": civ.bytes_freq(d[1:])}
                print(f"frequency {fmt_freq(change['freq_hz'])}", flush=True)
            elif d[0] == 0x01 and len(d) >= 2:
                change = {"mode": civ.MODES.get(d[1], d[1:2].hex()), "filter": d[2] if len(d) > 2 else None}
                print(f"mode {change['mode']} filter {change['filter'] or '?'}", flush=True)
            else:
                change = {"raw": d.hex(" ")}
                print(change["raw"], flush=True)
            if args.json:
                changes.append(change)
    except KeyboardInterrupt:
        pass
    return {"changes": changes}


def cmd_raw(args, cfg):
    try:
        payload = bytes.fromhex("".join(args.hex))
    except ValueError:
        sys.exit(f"Not hex bytes: {' '.join(args.hex)}")
    if payload[:1] == b"\x17" or (payload[:2] == b"\x1c\x00" and payload[2:3] not in (b"", b"\x00")) \
            or payload[:3] == b"\x1c\x01\x02":
        sys.exit("raw does not transmit. Use the cw or ptt command, which have the safeguards.")
    r = open_radio(args, cfg)
    try:
        data = r.ask(payload)
        print(data.hex(" ") if data else "OK")
        return {"reply": data.hex(" ") if data else ""}
    except civ.Rejected:
        sys.exit("NG (the radio rejected it)")
    except civ.NoReply:
        sys.exit("no reply")


# -- commands: presets -------------------------------------------------------

def snapshot(r, menu_max, show_progress=True):
    state = {}
    probes = civ.state_probes(menu_max)
    for i, p in enumerate(probes):
        if show_progress and sys.stderr.isatty() and i % 20 == 0:
            print(f"\rreading {i}/{len(probes)}", end="", file=sys.stderr)
        data = r.read(p, timeout=0.5, retries=0)
        if data is not None:
            state[p.hex()] = data.hex()
    if show_progress and sys.stderr.isatty():
        print("\r" + " " * 30 + "\r", end="", file=sys.stderr)
    # 25/26 cover both VFOs; keep 03/04 only for a radio that lacks them.
    if "2500" in state:
        state.pop("03", None)
    if "2600" in state:
        state.pop("04", None)
    return state


def looks_like_date(value):
    """True for a 4-byte value that reads as a 20xx date: the radio's calendar,
    whether or not it is set to today (measured: item 0165 on this radio)."""
    try:
        return 2000 <= datetime.datetime.strptime(value, "%Y%m%d").year <= 2099
    except ValueError:
        return False


KEYER_LENGTH = 70


def callsign(cfg):
    return str(cfg.get("callsign", "")).strip().upper()


def fill_call(text, cfg):
    """Replace {call} with the call sign from ic705.toml: the one place it is
    written, so changing it there changes it everywhere."""
    if "{call}" not in text.lower():
        return text
    if not callsign(cfg):
        sys.exit('This text has {call} in it. Put your call sign in ic705.toml:  callsign = "N0CALL"')
    return re.sub(r"\{call\}", callsign(cfg), text, flags=re.IGNORECASE)


def keyer_bytes(text, cfg):
    text = fill_call(text, cfg).upper()
    if len(text) > KEYER_LENGTH or not text.isascii():
        sys.exit(f"Keyer text is at most {KEYER_LENGTH} plain characters: {text!r}")
    return text.ljust(KEYER_LENGTH).encode()


def preset_path(name):
    return presets_dir() / f"{name}.json"


def load_preset(name, cfg):
    path = preset_path(name)
    if not path.exists():
        sys.exit(f"No preset {name!r}. See: ic705.py preset list")
    preset = json.loads(path.read_text())
    for key, value in preset["state"].items():
        if value.startswith("text:"):   # a keyer memory, kept as readable text
            preset["state"][key] = keyer_bytes(value[5:], cfg).hex()
    return preset


def select_memory(r, group, ch):
    r.ask([0x08])                                    # memory mode
    r.ask(bytes([0x08, 0xA0]) + civ.bcd(group, 2))   # group
    r.ask(bytes([0x08]) + civ.bcd(ch, 2))            # channel


def memory_slots():
    """Every memory channel address: groups 00-99 of 100 channels, and the
    four call channels the radio keeps as group 100."""
    return [(g, ch) for g in range(100) for ch in range(100)] + [(100, ch) for ch in range(4)]


def slot_name(group, ch):
    return f"{group:03d}/{ch:02d}"


def read_memories(r, show_progress=True):
    """{"GGG/CC": hex} for every memory channel that is in use (about 13 s)."""
    found = {}
    slots = memory_slots()
    for i, (g, ch) in enumerate(slots):
        if show_progress and sys.stderr.isatty() and i % 500 == 0:
            print(f"\rreading memory channels {i}/{len(slots)}", end="", file=sys.stderr)
        d = r.read(memory_addr(g, ch), timeout=0.5, retries=0)
        if d not in (None, MEMORY_BLANK):
            found[slot_name(g, ch)] = d.hex()
    if show_progress and sys.stderr.isatty():
        print("\r" + " " * 40 + "\r", end="", file=sys.stderr)
    return found


def compare_memories(r, preset):
    """(changed, extra): channels that differ from the preset as (slot, now,
    saved), and channels in use now that the preset does not have."""
    saved, now = preset["memories"], read_memories(r)
    changed = [(slot, now.get(slot), saved[slot]) for slot in sorted(saved) if now.get(slot) != saved[slot]]
    extra = [(slot, now[slot]) for slot in sorted(now) if slot not in saved]
    return changed, extra


def print_memory_diffs(changed, extra, exact):
    show = lambda value: "(empty)" if value is None else describe_memory(bytes.fromhex(value))
    for slot, now, saved in changed:
        print(f"  memory {slot}: now {show(now)}  ->  saved {show(saved)}")
    for slot, now in extra:
        print(f"  memory {slot}: {show(now)}  (not in the preset: "
              f"{'would be cleared' if exact else 'left alone; --exact clears it'})")


def write_memory(r, slot, value):
    """Write a channel from a preset, or clear it when value is None."""
    group, ch = (int(x) for x in slot.split("/"))
    data = MEMORY_BLANK if value is None else bytes.fromhex(value)
    try:
        r.ask(memory_addr(group, ch) + data, retries=0)
    except CivError:
        pass  # shown by the check that follows


def cmd_preset_save(args, cfg):
    r = open_radio(args, cfg)
    if args.memory is not None:
        # The VFOs only read true in VFO mode; the memory is selected again below.
        if r.read(memory_addr(args.group, args.memory)) in (None, MEMORY_BLANK):
            sys.exit(f"Memory channel {args.group:02d}/{args.memory:02d} is empty.")
        r.ask([0x07])
    started = time.monotonic()
    state = snapshot(r, args.menu_max)
    # A setting that changes by itself (the clock) must never be written back.
    time.sleep(max(0.0, 2.0 - (time.monotonic() - started)))
    skip = {}
    for key in [k for k in state if civ.is_menu(k)]:
        again = r.read(bytes.fromhex(key), timeout=0.5, retries=0)
        if again is not None and again.hex() != state[key]:
            skip[key] = "changes by itself"
        elif looks_like_date(state[key]):
            skip[key] = "looks like the date"
            # The time of day is the next item (measured: 0166, as HHMM). It
            # only changes once a minute, so the re-read above can miss it.
            after = f"1a05{int(key[4:]) + 1:04d}"
            if re.fullmatch(r"([01]\d|2[0-3])[0-5]\d", state.get(after, "")):
                skip[after] = "the time, next to the date"
    # Keyer memories are kept as text, with the call sign as {call}.
    for key in [k for k in state if k.startswith("1a02")]:
        text = bytes.fromhex(state[key]).decode("ascii", "replace").rstrip()
        if callsign(cfg):
            text = text.replace(callsign(cfg), "{call}")
        state[key] = "text:" + text
    preset = {
        "name": args.name,
        "saved": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "note": args.note or "",
        "summary": f"{fmt_freq(r.freq())} {r.mode()[0]}",
        "skip": skip,
        "state": state,
    }
    if not args.no_memories:
        preset["memories"] = read_memories(r)
    if args.memory is not None:
        preset["memory"] = [args.group, args.memory]
        select_memory(r, *preset["memory"])
    presets_dir().mkdir(parents=True, exist_ok=True)
    preset_path(args.name).write_text(json.dumps(preset, indent=1) + "\n")
    menu = sum(1 for k in state if civ.is_menu(k))
    print(f"Saved {args.name}: {len(state)} settings ({menu} menu items, {len(skip)} never restored)"
          + (f", {len(preset['memories'])} memory channels" if "memories" in preset else "")
          + f" -> {preset_path(args.name)}")
    return {"name": args.name, "path": str(preset_path(args.name)), "settings": len(state), "menu_items": menu,
            "never_restored": len(skip), "memory_channels": len(preset["memories"]) if "memories" in preset else None}


def compare(r, preset, vfo_mode=True):
    """[(key, value now or None, saved value)] for every saved setting that differs.
    With vfo_mode false the radio may be on a memory channel, where the second
    VFO does not read true, so it is left out."""
    diffs = []
    for key in sorted(preset["state"], key=lambda k: (civ.restore_order(k), k)):
        if key in preset["skip"] or (not vfo_mode and key in ("2501", "2601")):
            continue
        now = r.read(bytes.fromhex(key), timeout=0.5, retries=0)
        now = now.hex() if now is not None else None
        if now != preset["state"][key]:
            diffs.append((key, now, preset["state"][key]))
    return diffs


def fmt_value(key, value):
    if value is None:
        return "(unreadable)"
    if key in ("2500", "2501", "03"):
        return fmt_freq(civ.bytes_freq(bytes.fromhex(value)))
    if key.startswith("1a02"):
        return repr(bytes.fromhex(value).decode("ascii", "replace").rstrip())
    if civ.is_menu(key) and (meaning := civ.menu_meaning(key[4:], value)):
        return f"{bytes.fromhex(value).hex(' ')} ({meaning})"
    return bytes.fromhex(value).hex(" ")


def print_diffs(diffs):
    for key, now, saved in diffs:
        print(f"  {civ.key_name(key)} [{bytes.fromhex(key).hex(' ')}]: "
              f"now {fmt_value(key, now)}  ->  saved {fmt_value(key, saved)}")


def diff_data(diffs, changed=(), extra=()):
    """What print_diffs and print_memory_diffs show, for --json."""
    show = lambda value: None if value is None else describe_memory(bytes.fromhex(value))
    return {"settings": [{"key": key, "name": civ.key_name(key), "now": fmt_value(key, now), "saved": fmt_value(key, saved)}
                         for key, now, saved in diffs],
            "memories": [{"channel": slot, "now": show(now), "saved": show(saved)} for slot, now, saved in changed],
            "memories_not_in_preset": [{"channel": slot, "now": show(now)} for slot, now in extra]}


def cmd_preset_diff(args, cfg):
    r = open_radio(args, cfg)
    preset = load_preset(args.name, cfg)
    diffs = compare(r, preset, vfo_mode="memory" not in preset)
    print_diffs(diffs)
    print(f"{len(diffs)} setting(s) differ from preset {args.name}.")
    changed, extra = [], []
    if "memories" in preset:
        changed, extra = compare_memories(r, preset)
        print_memory_diffs(changed, extra, False)
        print(f"{len(changed)} memory channel(s) differ; {len(extra)} in use that the preset does not have.")
    return diff_data(diffs, changed, extra)


def cmd_preset_restore(args, cfg):
    preset = load_preset(args.name, cfg)
    r = open_radio(args, cfg)
    if r.transmitting():
        sys.exit("The radio is transmitting. Not restoring.")
    memory = preset.get("memory")
    changed, extra = compare_memories(r, preset) if "memories" in preset else ([], [])
    todo = changed + ([(slot, now, None) for slot, now in extra] if args.exact else [])
    if args.dry_run:
        diffs = compare(r, preset, vfo_mode=not memory)
        print_diffs(diffs)
        print_memory_diffs(changed, extra, args.exact)
        print(f"{len(diffs)} setting(s) and {len(todo)} memory channel(s) would be written."
              + (f" Then memory channel {memory[0]:02d}/{memory[1]:02d} would be selected." if memory else ""))
        return {"dry_run": True, "clears_extra_memories": args.exact, "selects_memory": memory,
                **diff_data(diffs, changed, extra)}
    if todo:
        print_memory_diffs(changed, extra, args.exact)
        for slot, _, saved in todo:
            write_memory(r, slot, saved)
        left_changed, left_extra = compare_memories(r, preset)
        failed = len(left_changed) + (len(left_extra) if args.exact else 0)
        print(f"Restored {len(todo) - failed} of {len(todo)} memory channel(s).")
        if failed:
            print_memory_diffs(left_changed, left_extra if args.exact else [], args.exact)
            sys.exit("Some memory channels could not be restored. Settings were not touched.")
    if memory:
        r.ask([0x07])   # VFO mode while settings are compared and written
    diffs = compare(r, preset)
    if not diffs:
        if memory:
            select_memory(r, *memory)
        print(f"{'Settings already match' if todo else 'Already matches'} preset {args.name}.")
        return {"restored_settings": 0, "restored_memories": len(todo), "selected_memory": memory}
    print_diffs(diffs)
    for key, _, saved in diffs:
        write = bytes.fromhex(civ.WRITE_AS.get(key, key) + saved)
        try:
            r.ask(write, retries=0)
        except CivError:
            pass  # counted by the check below
    left = compare(r, preset)
    if memory:
        select_memory(r, *memory)
        print(f"Selected memory channel {memory[0]:02d}/{memory[1]:02d}.")
    print(f"Restored {len(diffs) - len(left)} of {len(diffs)} setting(s) from preset {args.name}.")
    if left:
        print("These could not be restored:")
        print_diffs(left)
        sys.exit(1)
    return {"restored_settings": len(diffs), "restored_memories": len(todo), "selected_memory": memory}


def cmd_preset_list(args, cfg):
    found = []
    for path in sorted(presets_dir().glob("*.json")):
        p = json.loads(path.read_text())
        print(f"{p['name']:20} {p['saved']}  {p['summary']}  {p['note']}")
        found.append({k: p[k] for k in ("name", "saved", "summary", "note")})
    return {"presets": found}


# -- commands: clock ---------------------------------------------------------

# Menu items of the radio's clock, measured on this IC-705 (see README.md).
CLOCK_DATE, CLOCK_TIME, CLOCK_OFFSET = "1a050165", "1a050166", "1a050170"


def read_clock(r):
    """(date YYYYMMDD, time HHMM, UTC offset as text), checked for shape so a
    firmware with other item numbers is refused instead of written to."""
    date, hhmm, off = (r.ask(bytes.fromhex(k)).hex() for k in (CLOCK_DATE, CLOCK_TIME, CLOCK_OFFSET))
    if not (looks_like_date(date) and re.fullmatch(r"([01]\d|2[0-3])[0-5]\d", hhmm)
            and re.fullmatch(r"[01]\d[0-5]\d0[01]", off)):
        sys.exit(f"Menu items 0165/0166/0170 do not look like a clock here ({date} {hhmm} {off}).")
    return date, hhmm, f"{'-' if off[5] == '1' else '+'}{off[:2]}:{off[2:4]}"


def cmd_clock(args, cfg):
    r = open_radio(args, cfg)
    read_clock(r)
    if args.set:
        now = datetime.datetime.now().astimezone()
        wait = 60 - now.second - now.microsecond / 1e6
        print(f"Setting at the start of the next minute ({wait:.0f} s)...", flush=True)
        time.sleep(wait + 0.05)   # the radio takes hours and minutes only
        now = datetime.datetime.now().astimezone()
        minutes = round(now.utcoffset().total_seconds() / 60)
        offset = f"{abs(minutes) // 60:02d}{abs(minutes) % 60:02d}{'01' if minutes < 0 else '00'}"
        r.ask(bytes.fromhex(CLOCK_OFFSET + offset))
        r.ask(bytes.fromhex(CLOCK_DATE + now.strftime("%Y%m%d")))
        r.ask(bytes.fromhex(CLOCK_TIME + now.strftime("%H%M")))
    date, hhmm, off = read_clock(r)
    print(f"radio:    {date[:4]}-{date[4:6]}-{date[6:]} {hhmm[:2]}:{hhmm[2:]}  UTC{off}")
    print(f"computer: {datetime.datetime.now().astimezone():%Y-%m-%d %H:%M:%S  UTC%z}")
    return {"radio": f"{date[:4]}-{date[4:6]}-{date[6:]}T{hhmm[:2]}:{hhmm[2:]}{off}",
            "computer": datetime.datetime.now().astimezone().isoformat(timespec="seconds")}


# -- commands: menu items ----------------------------------------------------

def cmd_menu(args, cfg):
    """The radio's numbered menu settings (CI-V 1A 05), by name."""
    names = civ.menu_items()
    r = open_radio(args, cfg)
    if len(args.words) >= 1 and re.fullmatch(r"\d{1,4}", args.words[0]):
        number = f"{int(args.words[0]):04d}"
        if len(args.words) > 1:
            try:
                value = bytes.fromhex("".join(args.words[1:]))
            except ValueError:
                sys.exit(f"Not hex bytes: {' '.join(args.words[1:])}. The values are listed by: ic705.py menu {number}")
            r.ask(bytes.fromhex("1a05" + number) + value)
        numbers = [number]
    else:
        words = [w.lower() for w in args.words]
        numbers = [n for n in sorted(names) if all(w in names[n]["name"].lower() for w in words)]
    found = []
    for n in numbers:
        value = r.read(bytes.fromhex("1a05" + n), timeout=0.5, retries=0)
        item = names.get(n, {"name": "(not in Icom's guide)"})
        shown = "not available" if value is None else fmt_value("1a05" + n, value.hex())
        print(f"{n}  {item['name']}: {shown}")
        if len(numbers) == 1 and item.get("values"):
            print(f"      values: {item['values']}")
        found.append({"number": n, "name": item["name"], "hex": value.hex(" ") if value is not None else None,
                      "meaning": civ.menu_meaning(n, value.hex()) if value is not None else None,
                      "values": item.get("values")})
    return {"items": found}


# -- commands: power ---------------------------------------------------------

def answers(r):
    # While it starts up the radio answers NG, or OK to an earlier command;
    # only its model id counts as awake.
    return bool(r.read([0x19, 0x00], timeout=0.5, retries=0))


def cmd_power(args, cfg):
    """Switch the radio off, or wake it. Off is a full power-down."""
    if args.state == "off":
        r = open_radio(args, cfg)
        if r.transmitting():
            sys.exit("The radio is transmitting. Not switching it off.")
        r.ask([0x18, 0x00])
        end = time.monotonic() + 10
        while (on := answers(r)) and time.monotonic() < end:
            time.sleep(0.5)
        print("The radio is off." if not on else "Power-off was accepted, but the radio still answers.")
        return {"on": on}
    r = open_radio(args, cfg, check=False)
    if answers(r):
        print("The radio is already on.")
        return {"on": True}
    # A sleeping radio needs a run of FE bytes to wake its CI-V before the command.
    end = time.monotonic() + 30
    while time.monotonic() < end:
        r.port.write(b"\xfe" * 150 + civ.frame([0x18, 0x01], r.addr))
        for _ in range(10):
            if answers(r):
                print(f"The radio is on: {fmt_freq(r.freq())}")
                return {"on": True}
            time.sleep(0.5)
    raise NoRadio("The radio did not wake. Press its power button.")


# -- commands: keyer memories ------------------------------------------------

def cmd_keyer(args, cfg):
    """The radio's eight CW keyer memories (M1-M8), 70 characters each."""
    r = open_radio(args, cfg)
    if args.text is not None:
        if not 1 <= (args.number or 0) <= 8:
            sys.exit("keyer N TEXT: N is 1 to 8.")
        r.ask(bytes([0x1A, 0x02, args.number]) + keyer_bytes(args.text, cfg))
    found = {}
    for n in [args.number] if args.number else range(1, 9):
        found[f"M{n}"] = r.ask([0x1A, 0x02, n]).decode(errors="replace").rstrip()
        print(f"M{n}  {found[f'M{n}']}")
    return found


# -- commands: memory channels -----------------------------------------------
#
# Layout of a memory channel, measured on this IC-705 (111 bytes): a flag
# byte, then two identical 47-byte halves (receive and split-transmit), then a
# 16-character name. A half is: frequency (5), mode, filter, data mode,
# duplex/tone, digital squelch, repeater tone (3), TSQL tone (3), DTCS (3), DV
# code, duplex offset (3), and three 8-character D-STAR call signs.

MEMORY_NAME = 16
MEMORY_BLANK = b"\xff"


def memory_addr(group, ch):
    return bytes([0x1A, 0x00]) + civ.bcd(group, 2) + civ.bcd(ch, 2)


def memory_bytes(hz, mode, filt, data, name):
    half = (civ.freq_bytes(hz) + bytes([civ.MODE_CODES[mode], filt, int(data), 0x00, 0x00])
            + bytes.fromhex("000885" "000885" "000023" "00" "006000") + b"CQCQCQ  " + b" " * 16)
    return b"\x00" + half + half + name.ljust(MEMORY_NAME).encode()


def describe_memory(d):
    mode = civ.MODES.get(d[6], f"0x{d[6]:02x}")
    return f"{fmt_freq(civ.bytes_freq(d[1:6]))}  {mode}{'-D' if d[8] else ''} filter {d[7]}  {d[-MEMORY_NAME:].decode('ascii', 'replace').rstrip()}"


def memory_data(group, ch, d):
    return {"group": group, "channel": ch, "name": d[-MEMORY_NAME:].decode("ascii", "replace").rstrip(),
            "freq_hz": civ.bytes_freq(d[1:6]), "mode": civ.MODES.get(d[6], f"0x{d[6]:02x}"),
            "filter": d[7], "data": bool(d[8])}


def cmd_memory(args, cfg):
    r = open_radio(args, cfg)
    if args.action == "list":
        found = []
        for ch in range(100):
            d = r.read(memory_addr(args.group, ch), timeout=0.5, retries=0)
            if d and d != MEMORY_BLANK:
                print(f"{args.group:02d}/{ch:02d}  {describe_memory(d)}")
                found.append(memory_data(args.group, ch, d))
        return {"channels": found}
    elif args.action == "write":
        if args.ch is None or not args.name:
            sys.exit("memory write CH NAME: stores the radio's current frequency and mode under NAME.")
        if len(args.name) > MEMORY_NAME or not args.name.isascii():
            sys.exit(f"A memory name is at most {MEMORY_NAME} plain characters.")
        old = r.ask(memory_addr(args.group, args.ch))
        if old != MEMORY_BLANK and not args.force:
            sys.exit(f"Channel {args.group:02d}/{args.ch:02d} is in use ({describe_memory(old)}). "
                     "Pick a free one, or add --force.")
        mode, filt, data = r.mode()
        r.ask(memory_addr(args.group, args.ch) + memory_bytes(r.freq(), mode, filt, data, args.name), retries=0)
        new = r.ask(memory_addr(args.group, args.ch))
        print(f"{args.group:02d}/{args.ch:02d}  {describe_memory(new)}")
        return memory_data(args.group, args.ch, new)
    elif args.action == "select":
        if args.ch is None:
            sys.exit("memory select CH")
        if r.transmitting():
            sys.exit("The radio is transmitting. Not switching.")
        select_memory(r, args.group, args.ch)
        name, filt, data = r.mode()
        hz = r.freq()
        print(f"Memory {args.group:02d}/{args.ch:02d}: {fmt_freq(hz)} {name}{'-D' if data else ''} filter {filt}")
        return {"group": args.group, "channel": args.ch, "freq_hz": hz, "mode": name, "filter": filt, "data": data}
    elif args.action == "vfo":
        r.ask([0x07])
        hz = r.freq()
        print(f"VFO: {fmt_freq(hz)}")
        return {"freq_hz": hz}


# -- commands: audio ---------------------------------------------------------

def next_split(now, minutes):
    """The next clock time that is a whole number of `minutes` (60: the top of the hour)."""
    step = minutes * 60
    return (int(now) // step + 1) * step


def recording_name(now, freq_mode=None):
    """20261226-130000_144.025000-CW.wav"""
    name = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    if freq_mode:
        name += f"_{freq_mode[0] / 1e6:.6f}-{freq_mode[1]}"
    return name + ".wav"


def tuned_to(args, cfg):
    """(Hz, mode) for a file name, or None if the radio is off or busy; recording goes on either way."""
    try:
        r = open_radio(args, cfg)
        try:
            return r.freq(), r.mode()[0]
        finally:
            r.port.close()
            OPEN_PORTS.remove(r.port)
    except (SystemExit, OSError, CivError):
        return None


def record_continuous(args, cfg):
    """One file after another until interrupted, split on the clock. Each new file starts
    before the last one stops, so nothing is lost at the join (they overlap by about half a second)."""
    def interrupt(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    os.makedirs(args.path, exist_ok=True)
    listen = audio.Listen(cfg, args.listen)
    rec = None
    try:
        while True:
            free = shutil.disk_usage(args.path).free / 1e9
            if free < args.min_free_gb:
                print(f"Stopping: {free:.1f} GB free on disk, less than --min-free-gb {args.min_free_gb:g}.")
                break
            now = time.time()
            path = os.path.join(args.path, recording_name(now, tuned_to(args, cfg)))
            new = audio.Recorder(path, cfg)
            if rec:
                rec.proc.terminate()
                rec.proc.wait()
            rec = new
            print(f"Recording {path}", flush=True)
            time.sleep(max(1, next_split(now, args.minutes) - time.time()))
    except KeyboardInterrupt:
        pass
    finally:
        if rec:
            rec.proc.terminate()
            rec.proc.wait()
            print(f"Stopped; last file {rec.path}")
        listen.stop()


BLOCK = 4800            # samples in a tenth of a second at 48 kHz


def block_db(chunk):
    """Level of a block of 16-bit samples in dBFS (every other sample is plenty)."""
    a = array.array("h")
    a.frombytes(chunk[:len(chunk) // 2 * 2])
    part = a[::2]
    if not part:
        return -96.0
    return 20 * math.log10(max(1.0, math.sqrt(sum(x * x for x in part) / len(part))) / 32768)


def tone_share(chunk):
    """How much of a block's sound (100 to 3500 Hz) is at one pitch, 0 to 1. A CW signal has most of
    it there; static, clicks and voices spread it out."""
    a = array.array("h")
    a.frombytes(chunk[:len(chunk) // 2 * 2])
    a = [sum(a[i:i + 6]) for i in range(0, len(a) - 5, 6)]              # 8 kHz is plenty
    n = min(len(a), 1024)
    if n < 2:
        return 0.0
    x = [v * (0.5 - 0.5 * math.cos(2 * math.pi * i / (n - 1))) for i, v in enumerate(a[:n])] + [0.0] * (1024 - n)

    def fft(x):
        if len(x) == 1:
            return x
        even, odd, half = fft(x[::2]), fft(x[1::2]), len(x) // 2
        odd = [o * cmath.exp(-1j * math.pi * k / half) for k, o in enumerate(odd)]
        return [e + o for e, o in zip(even, odd)] + [e - o for e, o in zip(even, odd)]

    power = [abs(v) ** 2 for v in fft(x)[13:449]]                       # 7.8 Hz each, from 100 Hz
    top = max(range(len(power)), key=power.__getitem__)
    return sum(power[max(0, top - 3):top + 4]) / (sum(power) or 1.0)    # within 25 Hz of the strongest


class SignalDetector:
    """Says whether there is a signal in the audio, a tenth of a second at a time.

    The noise floor is the median level of the last two minutes of blocks that
    were not signal; a block is loud when it is `threshold` dB above that, and
    there is a signal when three of the last ten blocks were loud (so a single
    click is not one). With `tone`, a block must also have that share of its
    sound at one pitch: a burst of static, however loud, is then noise."""

    def __init__(self, threshold=6.0, tone=0.0):
        self.threshold, self.tone = threshold, tone
        self.floor_blocks = collections.deque(maxlen=1200)
        self.floor = None
        self.recent = collections.deque(maxlen=10)

    def feed(self, chunk):
        """Returns (signal now, this block loud, this block's level in dBFS)."""
        db = block_db(chunk)
        if self.floor is None or len(self.floor_blocks) < 30:
            loud = False                                    # still learning the noise floor
        else:
            loud = db > self.floor + self.threshold and (not self.tone or tone_share(chunk) >= self.tone)
        if not loud:
            self.floor_blocks.append(db)
            if len(self.floor_blocks) % 10 == 0:
                # Dead silence (squelch closed, or the receiver muted while transmitting) is not the floor.
                self.floor = max(-60.0, statistics.median(self.floor_blocks))
        self.recent.append(loud)
        return sum(self.recent) >= 3, loud, db


class ActiveRecorder:
    """Keeps only the parts of the audio that have a signal in them.

    The audio comes in tenth-of-a-second blocks. The noise floor is the median
    level of the last two minutes of blocks that were not signal; a block is
    signal when it is `threshold` dB above that. Three such blocks within a
    second start a file, which opens with the `pre` seconds before them. The
    file ends when there has been no signal for `hang` seconds (long enough to
    sit through the other side of a contact, or your own turn to send), and
    keeps `tail` seconds after the last signal."""

    def __init__(self, directory, name, threshold=6.0, pre=5.0, hang=90.0, tail=3.0, log=print):
        self.directory, self.name, self.log = directory, name, log
        self.threshold, self.hang = threshold, hang
        self.pre = collections.deque(maxlen=max(1, round(pre * 10)))
        self.tail = max(1, round(tail * 10))
        self.detector = SignalDetector(threshold)
        self.wav = self.path = None
        self.pending = []           # blocks since the last signal, written only if signal comes back
        self.quiet = 0              # blocks since the last signal
        self.start = self.peak = self.blocks = 0
        self.files = 0

    def feed(self, chunk, now):
        """One block of audio that ended at clock time `now`."""
        signal_now, loud, db = self.detector.feed(chunk)
        if self.wav is None:
            if signal_now:
                self.open(now)
                for old in self.pre:
                    self.write(old)
                self.pre.clear()
                self.write(chunk)
                self.quiet = 0
                self.peak = db
            else:
                self.pre.append(chunk)
            return
        self.peak = max(self.peak, db)
        if signal_now and loud:
            for old in self.pending:
                self.write(old)
            self.pending = []
            self.write(chunk)
            self.quiet = 0
            return
        self.pending.append(chunk)
        self.quiet += 1
        if self.quiet >= self.hang * 10:
            self.close()

    def open(self, now):
        self.start = now - len(self.pre) / 10
        self.path = os.path.join(self.directory, self.name(self.start))
        self.wav = wave.open(self.path, "wb")
        self.wav.setnchannels(1)
        self.wav.setsampwidth(2)
        self.wav.setframerate(48000)
        self.blocks = 0
        self.log(f"{time.strftime('%H:%M:%S', time.localtime(self.start))}  signal: recording {self.path}")

    def write(self, chunk):
        self.wav.writeframesraw(chunk)
        self.blocks += 1

    def close(self):
        """End the file, keeping a short tail after the last signal."""
        if self.wav is None:
            return
        for old in self.pending[:self.tail]:
            self.write(old)
        self.pre.extend(self.pending[self.tail:])       # the rest may be the lead-in of the next one
        self.pending = []
        self.wav.close()
        self.wav = None
        self.files += 1
        self.log(f"          ended: {self.blocks / 10:.0f} s, peak {self.peak:.0f} dBFS, "
                 f"noise floor {self.detector.floor:.0f} dBFS")


class Inlet:
    """Takes in the audio from audio_source in the background, a tenth of a second at a time with the clock
    time it ended at, so that none is lost while its user waits for the radio (which `cw` holds while it sends)."""

    def __init__(self, proc):
        self.proc, self.blocks = proc, queue.Queue()
        self.thread = threading.Thread(target=self.fill, daemon=True)
        self.thread.start()

    def fill(self):
        while True:
            chunk = self.proc.stdout.read(BLOCK * 2)
            self.blocks.put((chunk, time.time()))
            if len(chunk) < BLOCK * 2:          # it ended
                return

    def stop(self):
        self.proc.terminate()
        self.proc.wait()
        self.thread.join()
        self.proc.stdout.close()


RECORD_DEFAULTS = {"threshold_db": 6.0, "hang": 90.0, "pre": 5.0}


def record_active(args, cfg):
    """Listen all the time; write a file only while there is a signal."""
    for key, default in RECORD_DEFAULTS.items():        # the command line, then [record] in ic705.toml
        if getattr(args, key) is None:
            setattr(args, key, float(cfg.get("record", {}).get(key, default)))
    def interrupt(*_):
        raise KeyboardInterrupt
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, interrupt)
    os.makedirs(args.path, exist_ok=True)

    def log(line):
        print(line, flush=True)

    if args.source:                 # go through an existing recording instead of the radio
        stamp = re.match(r"(\d{8}-\d{6})(_.*)?\.wav$", os.path.basename(args.source))
        t0 = time.mktime(time.strptime(stamp.group(1), "%Y%m%d-%H%M%S")) if stamp else os.path.getmtime(args.source)
        suffix = (stamp.group(2) or "") if stamp else ""
        rec = ActiveRecorder(args.path, lambda t: time.strftime("%Y%m%d-%H%M%S", time.localtime(t)) + suffix + ".wav",
                             args.threshold_db, args.pre, args.hang, log=log)
        with open(args.source, "rb") as f:
            f.seek(44)
            n = 0
            while len(chunk := f.read(BLOCK * 2)) == BLOCK * 2:
                n += 1
                rec.feed(chunk, t0 + n / 10)
        rec.close()
        print(f"{rec.files} file(s) from {n / 10 / 60:.0f} minutes of {args.source}")
        return

    tuned = {"at": 0, "to": None}

    def name(t):                    # the radio is asked where it is tuned at most once a minute
        if time.time() - tuned["at"] > 60:
            tuned.update(at=time.time(), to=tuned_to(args, cfg))
        return recording_name(t, tuned["to"])

    rec = ActiveRecorder(args.path, name, args.threshold_db, args.pre, args.hang, log=log)
    listen = audio.Listen(cfg, args.listen)
    log(f"A file is written to {args.path} when a signal is {args.threshold_db:g} dB over the noise; "
        f"it ends after {args.hang:g} s without one."
        + (" Recording is suspended while the radio is off or unplugged." if args.while_on else ""))
    inlet, said, checked = None, None, 0

    def say(state, line):           # once per change, not once per check
        nonlocal said
        if state != said:
            said = state
            log(time.strftime("%H:%M:%S  ") + line)

    def suspend():
        nonlocal inlet, rec
        if inlet:
            inlet.stop()
            inlet = None
        rec.close()
        files = rec.files
        rec = ActiveRecorder(args.path, name, args.threshold_db, args.pre, args.hang, log=log)   # learn the noise afresh
        rec.files = files

    try:
        while True:
            if args.while_on and time.monotonic() - checked >= POLL_SECONDS:
                checked = time.monotonic()
                power = radio_power(args, cfg)
                if power in ("off", "unplugged"):
                    suspend()
                    say(power, f"The radio is {'switched off' if power == 'off' else 'unplugged'}: recording suspended.")
                elif power == "no access":
                    say(power, "Cannot ask the radio whether it is on (no permission for its serial port): "
                               "listening regardless.")
                if power in ("off", "unplugged"):
                    time.sleep(POLL_SECONDS)
                    continue
            if inlet is None:
                try:
                    inlet = Inlet(audio_source(cfg))
                except SystemExit as e:             # the radio's sound card is not there
                    if not args.while_on:
                        raise
                    say("no audio", f"{e}: recording suspended.")
                    time.sleep(POLL_SECONDS)
                    continue
                say("listening", "The radio is on: listening.")
            chunk, at = inlet.blocks.get()
            if len(chunk) < BLOCK * 2:
                if not args.while_on:
                    log("The audio stopped.")
                    break
                suspend()
                say("no audio", "The audio stopped: recording suspended.")
                time.sleep(POLL_SECONDS)
                continue
            rec.feed(chunk, at)
            if rec.blocks % 600 == 1 and shutil.disk_usage(args.path).free / 1e9 < args.min_free_gb:
                log(f"Stopping: less than --min-free-gb {args.min_free_gb:g} free on disk.")
                break
    except KeyboardInterrupt:
        pass
    finally:
        suspend()
        listen.stop()
        log(f"Stopped; {rec.files} file(s) written.")


POLL_SECONDS = 5        # how often --while-on asks the radio whether it is on


def audio_source(cfg):
    """The radio's receive audio as a stream of raw 16-bit mono samples at 48 kHz."""
    audio.need("pw-record")
    return subprocess.Popen(
        ["pw-record", "--target", audio.node("source", cfg), "--rate", "48000", "--channels", "1",
         "--format", "s16", "--raw", "-"], stdout=subprocess.PIPE, preexec_fn=audio.die_with_parent)


def radio_power(args, cfg):
    """"on"; "off" (plugged in but not answering: switched off); "unplugged"; "no access"
    (its serial port cannot be opened); or "busy" (another harness command has it, so it is on)."""
    path = port_path(args, cfg)
    if not path or not os.path.exists(path):
        return "unplugged"
    try:
        port = civ.Port(path, lock_timeout=2.0)
    except PermissionError:
        return "no access"
    except CivError:
        return "busy"
    except OSError:
        return "unplugged"
    try:
        civ.Radio(port, cfg.get("address", civ.RADIO_ADDR)).radio_id()
        return "on"
    except CivError:
        return "off"
    finally:
        port.close()


def audio_data(path, stats):
    # silence measures -inf dB, which JSON has no number for
    return {"path": str(path), **{k: round(v, 2) if math.isfinite(v) else None for k, v in stats.items()}}


def cmd_record(args, cfg):
    if args.active or args.source:
        return record_active(args, cfg)
    if args.continuous:
        return record_continuous(args, cfg)
    listen = audio.Listen(cfg, args.listen)
    rec = audio.Recorder(args.path, cfg)
    try:
        time.sleep(args.seconds)
    except KeyboardInterrupt:
        pass
    stats = rec.stop()
    audio.show(args.path, stats)
    listen.stop()
    return audio_data(args.path, stats)


def cmd_stream(args, cfg):
    """Live receive audio on standard output, for piping into another program."""
    if sys.stdout.isatty():
        sys.exit("stream writes audio to standard output: pipe it into a program or a file.")
    audio.need("pw-record")
    if args.wav:        # a WAV header with no known length, which ffmpeg, sox and most decoders take as "until it ends"
        rate, big = args.rate, 0xFFFFFFFF
        sys.stdout.buffer.write(b"RIFF" + big.to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
                                + (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + rate.to_bytes(4, "little")
                                + (rate * 2).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
                                + b"data" + big.to_bytes(4, "little"))
        sys.stdout.buffer.flush()
    # pw-record keeps running after its reader has gone, so pass the audio along here and stop it ourselves
    proc = subprocess.Popen(
        ["pw-record", "--target", audio.node("source", cfg), "--rate", str(args.rate), "--channels", "1",
         "--format", "s16", "--latency", f"{args.latency_ms}ms", "--raw", "-"],
        stdout=subprocess.PIPE, preexec_fn=audio.die_with_parent)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    out = sys.stdout.buffer
    try:
        while chunk := proc.stdout.read1(65536):
            out.write(chunk)
            out.flush()
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        proc.terminate()
        proc.wait()
        try:
            sys.stdout = open(os.devnull, "w")      # nothing more to say to a reader that has gone
        except OSError:
            pass


def cmd_listen(args, cfg):
    listen = audio.Listen(cfg)
    try:
        time.sleep(args.seconds or 1e9)
    except KeyboardInterrupt:
        pass
    listen.stop()


def cmd_analyze(args, cfg):
    try:
        stats = audio.analyze(args.path)
    except (wave.Error, EOFError) as e:
        sys.exit(f"{args.path} is not a WAV file this can read: {e}")
    audio.show(args.path, stats)
    return audio_data(args.path, stats)


# -- commands: the archive of contacts ----------------------------------------

def cmd_qso(args, cfg):
    import agent
    import qso
    if args.action == "list":
        found = [qso.shown(q, messages=False) for q in qso.everything()]
        for q in found:
            print(f"{q['id']}  {q['call'] or '?':10} {q['freq'] or '?':>8} MHz  {(q['end'] - q['start']) / 60:3.0f} min  {q['title']}")
        if not found:
            print("No contacts in the archive yet.")
        return found
    if not args.id:
        sys.exit(f"qso {args.action} needs the ID of a contact: see ic705.py qso list")
    if not qso.load(args.id):
        sys.exit(f"There is no contact {args.id} in the archive.")
    if args.action == "describe":
        if not (model := qso.model_of(cfg)):
            sys.exit("No model is set up ([matrix.agent] in ic705.toml).")
        try:
            qso.describe(args.id, model)
        except agent.AgentError as e:
            sys.exit(f"Not described: {e}")
    if args.action == "export":
        import share
        try:
            made = share.export(qso.load(args.id), args.out)
        except share.ShareError as e:
            sys.exit(f"Not exported: {e}")
        print(f"{made['file']}\n{made['bytes'] / 1e6:.1f} MB: {made['seconds'] / 60:.0f} min of audio, {made['messages']} messages, "
              f"{made['timed']:.0%} of the letters found in the recording")
        return made
    q = qso.shown(qso.load(args.id))
    q["audio_path"] = str(qso.audio_path(args.id) or "") or None
    print(q["title"])
    print(time.strftime("%Y-%m-%d %H:%M", time.gmtime(q["start"])) + time.strftime(" to %H:%M UTC", time.gmtime(q["end"]))
          + f", {q['freq'] or '?'} MHz {q['mode']}")
    for name in ("call", "name", "qth", "rst_sent", "rst_received", "rig"):
        if q[name]:
            print(f"  {name.replace('_', ' '):13} {q[name]}")
    if q["audio_path"]:
        print(f"  audio         {q['audio_path']}")
    if q["summary"]:
        print(f"\n{q['summary']}")
    print()
    for m in q["messages"]:
        print(f"{time.strftime('%H:%M:%S', time.localtime(m['id'] / 1000))} {m['kind'].upper()}  {qso.words(m)}")
    return q


# -- commands: finding signals -----------------------------------------------

def report(freqs, values, top, margin, csv):
    print(f"{fmt_freq(freqs[0])} |{strip(values, top=top)}| {fmt_freq(freqs[-1])}")
    found = []
    for i in peaks(values, margin):
        found.append({"freq_hz": freqs[i], "value": round(values[i], 1),
                      **({"s": civ.s_units(values[i])} if top == 241 else {})})
        print(f"  {fmt_freq(freqs[i])}  {values[i]:6.1f}" + (f"  {civ.s_units(values[i])}" if top == 241 else ""))
    if csv:
        Path(csv).write_text("hz,value\n" + "".join(f"{f},{v:.1f}\n" for f, v in zip(freqs, values)))
        print(f"wrote {csv}")
    return {"from_hz": freqs[0], "to_hz": freqs[-1], "points": len(values), "median": round(statistics.median(values), 1),
            "max": round(max(values), 1), "peaks": found, "csv": csv}


def cmd_sweep(args, cfg):
    """Step across a range reading the S-meter. Retunes the radio, then puts
    the frequency back."""
    freqs = list(range(args.start, args.end + 1, args.step))
    if not 2 <= len(freqs) <= 2000:
        sys.exit(f"That is {len(freqs)} steps; use 2 to 2000.")
    r = open_radio(args, cfg)
    if r.transmitting():
        sys.exit("The radio is transmitting. Not retuning.")
    original = r.freq()
    values = []
    try:
        for f in freqs:
            r.set_freq(f)
            time.sleep(args.dwell)
            values.append(r.meter("s"))
    finally:
        r.set_freq(original)
    return report(freqs, values, 241, 12, args.csv)


def parse_scope(sweeps, state, data):
    """Feed one scope frame (the bytes after 27 00). Over USB one sweep comes
    in several parts: part 1 has the frequency range, the rest have points."""
    seq, total, body = civ.unbcd(data[1:2]), civ.unbcd(data[2:3]), data[3:]
    if seq == 1:
        f1, f2 = civ.bytes_freq(body[1:6]), civ.bytes_freq(body[6:11])
        state["range"] = (f1 - f2, f1 + f2) if body[0] == 0 else (f1, f2)
        state["parts"] = {1: body[12:]}
    elif "parts" in state:
        state["parts"][seq] = body
    if seq == total and len(state.get("parts", {})) == total:
        points = b"".join(state["parts"][i] for i in range(1, total + 1))
        sweeps.append((state["range"], list(points)))
        state.pop("parts")


def cmd_scope(args, cfg):
    """Read the radio's spectrum scope for a few seconds."""
    r = open_radio(args, cfg)
    was_on = r.read([0x27, 0x10])
    if was_on == b"\x00":
        r.ask([0x27, 0x10, 0x01])
    out_was = r.read([0x27, 0x11])
    r.ask([0x27, 0x11, 0x01])
    sweeps, state = [], {}
    try:
        end = time.monotonic() + args.seconds
        while time.monotonic() < end:
            f = r.recv(0.5)
            if f is None or f.data[:2] != b"\x27\x00":
                continue
            if args.dump:
                print(f.data.hex(" "))
            parse_scope(sweeps, state, f.data[2:])
    finally:
        if out_was != b"\x01":              # leave the data output on if something else (the rig page) had it on
            r.read([0x27, 0x11, 0x00])
        if was_on == b"\x00":
            r.read([0x27, 0x10, 0x00])
    if not sweeps:
        sys.exit("No scope data arrived. Try --dump, and see README.md (Scope).")
    (lo, hi), _ = sweeps[-1]
    rows = [points for rng, points in sweeps if rng == (lo, hi)]
    n = min(len(p) for p in rows)
    values = [statistics.mean(p[i] for p in rows) for i in range(n)]
    freqs = [round(lo + (hi - lo) * i / (n - 1)) for i in range(n)]
    print(f"{len(rows)} sweeps of {n} points")
    return {"sweeps": len(rows), **report(freqs, values, 160, 10, args.csv)}


# -- commands: transmitting --------------------------------------------------

def start_watchdog(radio, seconds, also=b"", key=None):
    """A child process that puts the radio back in receive if this program dies
    or overruns `seconds`, whatever the reason. `also` is sent after the unkey
    (the frame that puts the RF power back). `key` is the key line, let go first."""
    rfd, wfd = os.pipe()
    parent = os.getpid()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(wfd)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            ready, _, _ = select.select([rfd], [], [], seconds)
            if ready and os.read(rfd, 1) == b"x":
                os._exit(0)
            unkey = civ.frame([0x17, 0xFF], radio.addr) + civ.frame([0x1C, 0x00, 0x00], radio.addr)
            if key:
                key.up()
            for _ in range(3):
                os.write(radio.port.fd, unkey)
                time.sleep(0.2)
            os.write(radio.port.fd, also)
            if not ready:
                os.kill(parent, signal.SIGTERM)
        finally:
            os._exit(1)
    os.close(rfd)
    return pid, wfd


def stop_watchdog(dog):
    pid, wfd = dog
    try:
        os.write(wfd, b"x")
    except OSError:
        pass
    os.close(wfd)
    os.waitpid(pid, 0)


def on_sigterm(signum, frame):
    raise SystemExit("terminated")


class Transmit:
    """Everything that must be true around a transmission. Leaving the block,
    for any reason, puts the radio back in receive and checks that it is."""

    def __init__(self, radio, cfg, args, seconds, cw=False, key_path=None):
        self.radio, self.cw, self.seconds = radio, cw, seconds
        self.key_path, self.key = key_path, None     # the key line, when something is keyed by hand
        self.limits = cfg["tx"]
        self.args = args
        # A rehearsal does everything around a transmission (checks, power cap,
        # watchdog, unkey, confirm, restore) on the real radio, and keys nothing.
        self.rehearse = getattr(args, "dry_run", False)

    def __enter__(self):
        r, lim = self.radio, self.limits
        if not self.args.tx and not self.rehearse:
            sys.exit("This transmits. Refusing without --tx (or rehearse with --dry-run).")
        if os.environ.get("IC705_NO_TX") and not self.rehearse:
            sys.exit("This transmits, and transmitting is switched off here (IC705_NO_TX is set).")
        if self.seconds > lim["max_seconds"]:
            sys.exit(f"That would transmit for {self.seconds:.0f} s; the limit is "
                     f"{lim['max_seconds']} s (tx.max_seconds in ic705.toml).")
        if self.args.power is not None and self.args.power > lim["max_power_pct"]:
            sys.exit(f"--power {self.args.power:g}% is over the limit of {lim['max_power_pct']}% "
                     "(tx.max_power_pct in ic705.toml).")
        if r.transmitting():
            sys.exit("The radio is already transmitting. Not touching it.")
        self.old_power = r.level("power")
        want = self.args.power if self.args.power is not None else min(pct(self.old_power), lim["max_power_pct"])
        self.power = min(255, int(want * 255 / 100))
        if self.power != self.old_power:
            r.set_level("power", self.power)
        name, _, data = r.mode()
        hz = r.freq()
        self.about = {"how": "rehearsed" if self.rehearse else "transmitted", "freq_hz": hz, "mode": name, "data": data,
                      "power_pct": round(pct(self.power))}
        print(f"{'REHEARSAL, nothing is keyed. Would TX' if self.rehearse else 'TX'} on {fmt_freq(hz)} "
              f"{name}{'-D' if data else ''}, power {pct(self.power):.0f}%, up to {self.seconds:.0f} s", flush=True)
        restore = b""
        if self.power != self.old_power:
            restore = civ.frame(bytes([0x14, civ.LEVELS["power"]]) + civ.bcd(self.old_power, 2), r.addr)
        if self.key_path and not self.rehearse:
            # Opened only now: the first open after the radio is plugged in pulses
            # the line, which keys the radio, and by now the power is capped.
            self.key = KeyLine(self.key_path)
        self.dog = start_watchdog(r, self.seconds + 2, restore, self.key)
        self.old_term = signal.signal(signal.SIGTERM, on_sigterm)
        return self

    def __exit__(self, *exc):
        r = self.radio
        back = False
        if self.key:
            self.key.close()
        for _ in range(20):
            try:
                if self.cw:
                    r.read([0x17, 0xFF], retries=0)
                r.ptt(False)
                if not r.transmitting():
                    back = True
                    break
            except CivError:
                pass
            time.sleep(0.2)
        stop_watchdog(self.dog)
        signal.signal(signal.SIGTERM, self.old_term)
        if not back:
            print("\n*** COULD NOT CONFIRM THE RADIO IS BACK IN RECEIVE. CHECK IT NOW. ***", file=sys.stderr)
            os._exit(4)
        if self.power != self.old_power:
            r.set_level("power", self.old_power)
        print("Back in receive.")
        return False


MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.", "H": "....",
    "I": "..", "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---", "P": ".--.",
    "Q": "--.-", "R": ".-.", "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..", "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.", "/": "-..-.", "?": "..--..",
    ".": ".-.-.-", ",": "--..--", "-": "-....-", "=": "-...-", "+": ".-.-.", "@": ".--.-.",
}


def morse_seconds(text, wpm):
    """How long the text takes at standard timing (dot = 1.2 / wpm seconds)."""
    units = 0
    for word in text.split():
        for code in [procedure.PROSIGNS[word]] if word in procedure.PROSIGNS else [MORSE[ch] for ch in word]:
            units += sum(1 if c == "." else 3 for c in code) + len(code) - 1 + 3
        units += 4  # a word gap is 7: the 3 after the last letter plus 4
    return units * 1.2 / wpm


class KeyLine:
    """The radio's CW key, as the RTS line of its second serial port (the radio's
    USB Keying (CW) = USB (B) RTS). Down is key down. Used for what the radio's
    keyer cannot send: an element held longer than Morse allows."""

    def __init__(self, path):
        self.port = civ.Port(path)      # opens with the line down, and leaves it so it stays down next time
        self.bits = struct.pack("I", termios.TIOCM_RTS)

    def down(self):
        fcntl.ioctl(self.port.fd, termios.TIOCMBIS, self.bits)

    def up(self):
        try:
            fcntl.ioctl(self.port.fd, termios.TIOCMBIC, self.bits)
        except OSError:
            pass

    def close(self):
        self.up()
        self.port.close()


def key_port_path(args, cfg):
    """The serial port whose RTS keys the radio: USB (B), the one after the CI-V port."""
    path = os.environ.get("IC705_KEY_PORT") or cfg.get("key_port")
    if not path:
        civ_port = port_path(args, cfg) or ""
        path = civ_port[:-len("-if00")] + "-if02" if civ_port.endswith("-if00") else None
    if not path or not os.path.exists(path):
        sys.exit("A proper Roger is keyed on the radio's second serial port (USB B), which was not found. "
                 "Set key_port in ic705.toml.")
    return path


def split_rogers(text):
    """`R R` is roger, then a proper Roger: di daaaaaaaaaaah dit. Returns the text in
    parts, [("text", "TU R"), ("roger", ""), ("text", "73")]: the second R of each
    pair of words that are just R becomes a proper Roger. `R~` is a proper Roger by itself."""
    parts, words, last_plain_r = [], [], False
    for word in text.split():
        if word == "R~" or (word == "R" and last_plain_r):
            if words:
                parts.append(("text", " ".join(words)))
            parts.append(("roger", ""))
            words, last_plain_r = [], False
        else:
            words.append(word)
            last_plain_r = word == "R"
    if words:
        parts.append(("text", " ".join(words)))
    return parts


def roger_seconds(wpm, hold):
    return hold + 11 * 1.2 / wpm        # dit, gap, the long dah, gap, dit, word gap


def key_roger(key, wpm, hold, check):
    """Dit, a dah held for `hold` seconds, dit: keyed by hand on the key line."""
    dit = 1.2 / wpm
    try:
        key.down(); time.sleep(dit); key.up(); time.sleep(dit)
        key.down()
        end = time.monotonic() + hold
        while (left := end - time.monotonic()) > 0:
            time.sleep(min(0.25, left))
            check()
        key.up(); time.sleep(dit)
        key.down(); time.sleep(dit); key.up()
    finally:
        key.up()
    time.sleep(7 * dit)


def key_parts(r, parts, wpm, check, key, hold):
    for i, (kind, text) in enumerate(parts):
        if kind == "roger":
            key_roger(key, wpm, hold, check)
        else:   # no pause after the keyer's last letter when a proper Roger follows it
            key_text(r, text, wpm, check, tail=0 if parts[i + 1:i + 2] == [("roger", "")] else 0.5)


def keyer_chunks(text):
    """The text in parts of at most 30 characters as the radio's keyer takes them, each with how it
    is written here. The keyer sends what follows a ^ without gaps: <BK> is ^BK, never cut in two."""
    chunks = [["", ""]]
    for piece in re.findall(r"<[A-Z]+>|.", text):
        code = "^" + piece[1:-1] if piece in procedure.PROSIGNS else piece
        if len(chunks[-1][0]) + len(code) > 30:
            chunks.append(["", ""])
        chunks[-1][0] += code
        chunks[-1][1] += piece
    return chunks


def key_text(r, text, wpm, check, tail=0.5):
    """Hand the text to the radio's keyer, 30 characters at a time, waiting
    while each part is sent. `check` runs a few times a second."""
    for code, chunk in keyer_chunks(text):
        for attempt in range(20):
            try:
                r.ask(bytes([0x17]) + code.encode(), retries=0)
                break
            except civ.Rejected:
                time.sleep(0.5)
        else:
            sys.exit("The radio's keyer would not take the text.")
        end = time.monotonic() + morse_seconds(chunk, wpm)
        while time.monotonic() < end:
            time.sleep(0.25)
            check()
    time.sleep(tail)


def check_cw(text, cfg):
    """What `cw` will make of the text, for the operator to see before it is sent."""
    text, added = procedure.prepare(text, callsign(cfg), cfg.get("cw", {}).get("auto_end", True))
    return {"text": text, "added": added, "warning": procedure.warning(text, callsign(cfg))}


def cmd_cw(args, cfg):
    call = callsign(cfg)
    text, added = procedure.prepare(args.text, call, cfg.get("cw", {}).get("auto_end", True))
    bad = sorted({ch for word in text.split() if word != "R~" and word not in procedure.PROSIGNS for ch in word if ch not in MORSE})
    if bad or not text:
        sys.exit(f"Cannot send {''.join(bad)!r}. Letters, digits and / ? . , - = + @ only "
                 "(and as words by themselves R~, a proper Roger, and prosigns: <AR> <AS> <BK> <BT> <HH> <KN> <SK>; "
                 "and _ at the end: more to come).")
    if not args.tx and not args.sidetone and not args.dry_run:
        sys.exit("cw needs --tx (on the air), --sidetone (the radio's speaker only, no RF), "
                 "or --dry-run (rehearse a transmission without keying).")
    r = open_radio(args, cfg)
    if r.mode()[0] not in ("CW", "CW-R"):
        sys.exit(f"The radio is in {r.mode()[0]}. Set CW first: ic705.py mode CW")
    if args.wpm:
        r.set_level("key-speed", parse_level("key-speed", f"{args.wpm}wpm"))
    wpm = 6 + 42 * r.level("key-speed") / 255
    parts = split_rogers(text)
    rogers = sum(kind == "roger" for kind, _ in parts)
    hold = float(cfg.get("cw", {}).get("roger_seconds", 2.0))
    key_path = key_port_path(args, cfg) if rogers else None
    plain = " ".join(t for kind, t in parts if kind == "text")
    seconds = morse_seconds(plain, wpm) * 1.1 + 2 + rogers * (roger_seconds(wpm, hold) + 1)
    shown = " ".join(t if kind == "text" else f"[proper Roger, {hold:g} s]" for kind, t in parts)
    warning = None if args.sidetone else procedure.warning(text, call)
    if added:
        print(f"Added {added} at the end (_ at the end of the text: more to come, add nothing).", flush=True)
    if warning:
        print(f"Note: {warning}", flush=True)
    old_bk = r.func("break-in")
    about = {"how": "sidetone"}
    sent = " ".join(t if kind == "text" else "R~" for kind, t in parts)      # for the copy log
    key = started = ended = None
    complete = False
    try:
        if args.sidetone:
            # With break-in off the keyer sounds its sidetone and sends nothing.
            r.set_func("break-in", 0)
            if r.func("break-in") != 0 or r.transmitting():
                sys.exit("Could not switch break-in off. Not keying.")

            def check():
                if r.transmitting():
                    r.read([0x17, 0xFF], retries=0)
                    r.ptt(False)
                    sys.exit("The radio went to transmit. Stopped.")
            print(f"Sidetone only, {wpm:.0f} wpm: {shown}", flush=True)
            if rogers:
                key = KeyLine(key_path)
                if key.port.raised:
                    time.sleep(0.3)
            started = copylog.sending("sidetone", seconds + 2, sent)
            key_parts(r, parts, wpm, check, key, hold)
            complete, ended = True, time.time()
        else:
            with Transmit(r, cfg, args, seconds, cw=True, key_path=key_path) as tx:
                about = tx.about
                if old_bk == 0:
                    r.set_func("break-in", 1)
                print(f"{wpm:.0f} wpm: {shown}", flush=True)
                if tx.rehearse:
                    chunks = sum(len(keyer_chunks(t)) for kind, t in parts if kind == "text")
                    print(f"Would key {chunks} part(s)" + (f" and {rogers} proper Roger(s) on {key_path}" if rogers else "")
                          + f", about {seconds - 2:.1f} s.")
                    time.sleep(1)
                else:
                    started = copylog.sending("tx", seconds + 2, sent)
                    key_parts(r, parts, wpm, lambda: None, tx.key, hold)
                    complete, ended = True, time.time()
                    if procedure.has_call(text, call):
                        copylog.identified(now=True)
    finally:
        if started:
            copylog.sending("tx" if args.tx else "sidetone", 0, sent, started, complete, ended)
        if key:
            key.close()
        if r.func("break-in") != old_bk:
            r.set_func("break-in", old_bk)
    return {**about, "text": shown, "added": added, "warning": warning, "wpm": round(wpm)}


def cmd_ptt(args, cfg):
    seconds = args.seconds
    if args.play:
        seconds = audio.wav_seconds(args.play) + 0.5
    if seconds is None:
        sys.exit("ptt needs --seconds N or --play FILE.wav")
    r = open_radio(args, cfg)
    if args.play and not r.mode()[2]:
        print("Note: data mode is off, so the radio takes its modulation from the microphone "
              "unless you changed that. Set it with: ic705.py mode --data", file=sys.stderr)
    stopped = False
    worst = {"po": 0, "swr": 0, "alc": 0}
    max_swr = cfg["tx"]["max_swr"]
    with Transmit(r, cfg, args, seconds) as tx:
        player = None
        if not tx.rehearse:
            r.ptt(True)
            player = audio.play(args.play, cfg) if args.play else None
        end = time.monotonic() + (min(seconds, 2) if tx.rehearse else seconds)
        while time.monotonic() < end:
            time.sleep(0.2)
            for name in worst:
                worst[name] = max(worst[name], r.meter(name))
            swr = civ.interp(civ.METER_SCALES["swr"][1], worst["swr"])
            if swr > max_swr:
                print(f"SWR {swr:.1f} is over {max_swr}. Stopping.", file=sys.stderr)
                stopped = True
                break
        if player:
            player.terminate()
            player.wait()
    print("peak: " + "  ".join(f"{n} {fmt_meter(n, v)}" for n, v in worst.items()))
    return {**tx.about, "stopped_for_swr": stopped, "peak": {n: meter_reading(n, v) for n, v in worst.items()}}


# -- command line ------------------------------------------------------------

EPILOG = """\
exit status: 0 done; 1 refused or failed (the message says why); 2 bad command line;
3 the radio cannot be reached (off, unplugged, busy, or no permission);
4 after transmitting, could not confirm that the radio is back in receive: check it now.
With --json, standard output is one JSON object: the result, or {"error", "kind"}."""


def add_json(parser):
    """--json after any command as well as before it."""
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print the result as JSON")
    for a in parser._actions:
        if isinstance(a, argparse._SubParsersAction):
            for sp in a.choices.values():
                add_json(sp)


def run(args):
    """Run the command. Its return value is what --json prints."""
    try:
        return args.fn(args, load_config())
    except civ.Rejected as e:
        sys.exit(f"The radio rejected: {e}")
    except civ.NoReply as e:
        raise NoRadio(f"The radio did not answer: {e}")
    except FileNotFoundError as e:
        sys.exit(f"{e.filename}: no such file or directory")
    finally:
        while OPEN_PORTS:
            OPEN_PORTS.pop().close()


def run_json(args):
    """Run the command with its text held back, and print one JSON object."""
    said, status = io.StringIO(), 0
    try:
        if args.command in ("stream", "listen"):
            sys.exit(f"{args.command} has no result to give as JSON. Run it without --json.")
        if args.command == "record" and (args.active or args.continuous or args.source):
            sys.exit("record gives JSON only for a plain recording (--seconds N).")
        if args.command == "monitor" and not args.seconds:
            sys.exit("monitor with --json needs --seconds N, or it would never end.")
        with contextlib.redirect_stdout(said):
            result = run(args)
    except SystemExit as e:
        status = 3 if isinstance(e, NoRadio) else 1
        told = said.getvalue().strip()
        result = {"error": e.code if isinstance(e.code, str) else told or "failed",
                  "kind": "no-radio" if status == 3 else "failed"}
        if told and result["error"] != told:
            result["output"] = told         # how far it got
    print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
    if status:
        sys.exit(status)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0], epilog=EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", help="serial port (default: found by USB name)")
    p.add_argument("-v", "--verbose", action="store_true", help="print the CI-V bytes")
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, fn, help):
        sp = sub.add_parser(name, help=help)
        sp.set_defaults(fn=fn)
        return sp

    add("info", cmd_info, "how Linux sees the radio, and whether it answers")
    add("status", cmd_status, "frequency, mode, meters, main settings")
    add("freq", cmd_freq, "read or set the frequency").add_argument(
        "hz", nargs="?", type=parse_freq, help="14074000, 7030k, 14.074M or 14.074")
    sp = add("mode", cmd_mode, "read or set the mode")
    sp.add_argument("name", nargs="?", help=", ".join(civ.MODE_CODES))
    sp.add_argument("--filter", type=int, choices=(1, 2, 3))
    sp.add_argument("--data", action=argparse.BooleanOptionalAction, default=None)
    add("params", cmd_params, "list the settings get and set know")
    add("get", cmd_get, "read settings (all, or those named)").add_argument("names", nargs="*")
    sp = add("set", cmd_set, "change a setting")
    sp.add_argument("name")
    sp.add_argument("value")
    sp = add("meter", cmd_meter, "read the meters")
    sp.add_argument("names", nargs="*", help=", ".join(civ.METERS))
    sp.add_argument("--watch", type=float, metavar="SECONDS", help="keep reading for this long")
    sp.add_argument("--interval", type=float, default=0.5)
    add("monitor", cmd_monitor, "print changes made on the radio itself").add_argument("--seconds", type=float)
    add("raw", cmd_raw, "send CI-V bytes, e.g. raw 19 00").add_argument("hex", nargs="+")

    pp = add("preset", None, "save and restore the whole radio state").add_subparsers(dest="action", required=True)
    sp = pp.add_parser("save", help="read every setting the radio will give and store it")
    sp.set_defaults(fn=cmd_preset_save)
    sp.add_argument("name")
    sp.add_argument("--note")
    sp.add_argument("--menu-max", type=int, default=400, help="highest menu item number to try")
    sp.add_argument("--no-memories", action="store_true", help="leave the memory channels out (saves 13 s)")
    sp.add_argument("--memory", type=int, metavar="CH", help="restore ends on this memory channel")
    sp.add_argument("--group", type=int, default=0, help="memory group for --memory")
    sp = pp.add_parser("diff", help="show what differs from a preset")
    sp.set_defaults(fn=cmd_preset_diff)
    sp.add_argument("name")
    sp = pp.add_parser("restore", help="write back everything that differs")
    sp.set_defaults(fn=cmd_preset_restore)
    sp.add_argument("name")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--exact", action="store_true",
                    help="also clear memory channels that are in use now but not in the preset")
    pp.add_parser("list", help="list presets").set_defaults(fn=cmd_preset_list)

    add("clock", cmd_clock, "show the radio's clock, or set it from this computer").add_argument(
        "--set", action="store_true")

    sp = add("keyer", cmd_keyer, "show or write the CW keyer memories")
    sp.add_argument("number", nargs="?", type=int, help="1 to 8")
    sp.add_argument("text", nargs="?", help="{call} becomes the call sign in ic705.toml")

    add("menu", cmd_menu, "menu settings by name: menu [WORDS], menu NUMBER [HEX VALUE]").add_argument(
        "words", nargs="*", help="words to search the names for, or an item number and a new value")
    add("power", cmd_power, "switch the radio off, or wake it").add_argument("state", choices=("off", "on"))
    sp = add("memory", cmd_memory, "memory channels: list, write, select, or back to vfo")
    sp.add_argument("action", choices=("list", "write", "select", "vfo"))
    sp.add_argument("ch", nargs="?", type=int, help="channel 0 to 99")
    sp.add_argument("name", nargs="?", help="for write: the name shown on the radio")
    sp.add_argument("--group", type=int, default=0)
    sp.add_argument("--force", action="store_true", help="write over a channel that is in use")

    sp = add("record", cmd_record, "record receive audio to a WAV file")
    sp.add_argument("path", help="the WAV file; with --continuous, the directory for the files")
    sp.add_argument("--seconds", type=float, default=5)
    sp.add_argument("--listen", action="store_true", help="also play it on the default output")
    sp.add_argument("--continuous", action="store_true",
                    help="record until interrupted, a new file in directory PATH each hour on the hour")
    sp.add_argument("--minutes", type=int, default=60, help="with --continuous: length of each file (default 60)")
    sp.add_argument("--min-free-gb", type=float, default=5,
                    help="with --continuous or --active: stop when the disk has less than this free (default 5)")
    sp.add_argument("--active", action="store_true",
                    help="listen until interrupted, but write a file in directory PATH only while there is a signal")
    sp.add_argument("--threshold-db", type=float, help="with --active: how far over the noise counts as signal (default 6)")
    sp.add_argument("--hang", type=float, help="with --active: seconds without signal that end a file (default 90)")
    sp.add_argument("--pre", type=float, help="with --active: seconds kept from before the signal (default 5)")
    sp.add_argument("--while-on", action="store_true",
                    help="with --active: suspend while the radio is switched off or unplugged, and carry on when it is back")
    sp.add_argument("--from", dest="source", metavar="FILE.wav",
                    help="with --active: pick the signals out of an existing recording instead of listening")
    sp = add("stream", cmd_stream, "live receive audio to standard output (raw 16-bit mono), for piping")
    sp.add_argument("--rate", type=int, default=48000, help="samples per second (default 48000)")
    sp.add_argument("--wav", action="store_true", help="put a WAV header in front, for programs that want one")
    sp.add_argument("--latency-ms", type=int, default=100, help="how much audio is delivered at a time (default 100)")
    add("listen", cmd_listen, "play receive audio on the default output").add_argument("--seconds", type=float)
    sp = add("qso", cmd_qso, "the archive of contacts: list them, show one, have the model describe it again, or export one as a page to share")
    sp.add_argument("action", nargs="?", choices=("list", "show", "describe", "export"), default="list")
    sp.add_argument("id", nargs="?", help="as list prints it")
    sp.add_argument("--out", metavar="FILE.html", help="for export: where to write the page (default: share.html in the contact's folder)")
    add("analyze", cmd_analyze, "measure a recording").add_argument("path")

    sp = add("sweep", cmd_sweep, "S-meter across a frequency range")
    sp.add_argument("start", type=parse_freq)
    sp.add_argument("end", type=parse_freq)
    sp.add_argument("--step", type=parse_freq, default=1000)
    sp.add_argument("--dwell", type=float, default=0.15, help="seconds to settle on each step")
    sp.add_argument("--csv")
    sp = add("scope", cmd_scope, "read the spectrum scope")
    sp.add_argument("--seconds", type=float, default=2)
    sp.add_argument("--csv")
    sp.add_argument("--dump", action="store_true", help="print the raw scope frames")

    sp = add("cw", cmd_cw, "send Morse with the radio's keyer (R R sends roger, then a proper Roger; R~ a proper Roger alone)")
    sp.add_argument("text")
    sp.add_argument("--wpm", type=float)
    sp.add_argument("--sidetone", action="store_true", help="sound it on the radio without transmitting")
    sp = add("ptt", cmd_ptt, "key the transmitter, optionally playing a WAV file into it")
    sp.add_argument("--seconds", type=float)
    sp.add_argument("--play", metavar="FILE.wav")
    for sp in (sub.choices["cw"], sub.choices["ptt"]):
        sp.add_argument("--tx", action="store_true", help="really transmit")
        sp.add_argument("--dry-run", action="store_true",
                        help="rehearse on the real radio: every step except keying it")
        sp.add_argument("--power", type=float, metavar="PERCENT", help="RF power for this transmission")

    add_json(p)
    args = p.parse_args(argv)
    args.json = getattr(args, "json", False)
    if args.json:
        run_json(args)
    else:
        run(args)


if __name__ == "__main__":
    # Started in the background by a shell script, a program is told to ignore SIGINT. It is
    # what stops a transmission here, so it must work however we were started.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        main()
    except NoRadio as e:
        print(e.code, file=sys.stderr)
        sys.exit(3)
