"""The IC-705's USB audio through PipeWire: record, play, route to speakers."""

import array
import ctypes
import json
import math
import shutil
import signal
import subprocess
import sys
import time
import wave

MATCH = ("Burr-Brown", "USB_Audio_CODEC")  # the IC-705's PCM2901 codec


def die_with_parent():
    """Run in a child before it starts: the kernel stops it when this program
    dies, however that happens, so no recording or route is left running."""
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # 1 = PR_SET_PDEATHSIG


def need(tool):
    if not shutil.which(tool):
        sys.exit(f"{tool} not found (PipeWire is required for audio).")


def nodes():
    """{'source': name or None, 'sink': name or None} for the radio's codec."""
    found = {"source": None, "sink": None}
    if not shutil.which("pw-dump"):
        return found
    try:
        objs = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True).stdout)
    except ValueError:
        return found
    for o in objs:
        props = (o.get("info") or {}).get("props") or {}
        name = props.get("node.name", "")
        if not any(m in name for m in MATCH):
            continue
        kind = {"Audio/Source": "source", "Audio/Sink": "sink"}.get(props.get("media.class"))
        if kind and not found[kind]:
            found[kind] = name
    return found


def node(kind, cfg):
    name = cfg.get(f"audio_{kind}") or nodes()[kind]
    if not name:
        sys.exit(f"No PipeWire {kind} for the IC-705 was found. Is it plugged in? "
                 f"Set audio_{kind} in ic705.toml if it has an unusual name.")
    return name


class Recorder:
    """Records the radio's receive audio (mono, 48 kHz, 16 bit)."""

    def __init__(self, path, cfg):
        need("pw-record")
        self.path = path
        self.proc = subprocess.Popen(
            ["pw-record", "--target", node("source", cfg), "--rate", "48000",
             "--channels", "1", "--format", "s16", path],
            stderr=subprocess.PIPE, preexec_fn=die_with_parent,
        )
        time.sleep(0.5)  # let the stream start
        if self.proc.poll() is not None:
            sys.exit("pw-record failed: " + self.proc.stderr.read().decode())

    def stop(self):
        self.proc.terminate()
        self.proc.wait()
        return analyze(self.path)


class Listen:
    """Routes the radio's receive audio to the default output while it exists."""

    def __init__(self, cfg, enabled=True):
        self.proc = None
        if enabled:
            need("pw-loopback")
            self.proc = subprocess.Popen(
                ["pw-loopback", "--name", "ic705-monitor", "--capture", node("source", cfg)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=die_with_parent,
            )

    def stop(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait()
            self.proc = None


def play(path, cfg):
    """Start playing a WAV file into the radio's modulation input."""
    need("pw-play")
    return subprocess.Popen(["pw-play", "--target", node("sink", cfg), path],
                            stderr=subprocess.PIPE, preexec_fn=die_with_parent)


def wav_seconds(path):
    with wave.open(path, "rb") as w:
        return w.getnframes() / w.getframerate()


def analyze(path):
    """Level stats for a 16-bit WAV file. `tone_hz` is half the zero-crossing
    rate: the pitch, when one tone dominates (a CW signal); otherwise a rough
    measure of how bright the noise is."""
    with wave.open(path, "rb") as w:
        if w.getsampwidth() != 2:
            sys.exit(f"{path}: expected 16-bit audio")
        rate, frames, chans = w.getframerate(), w.getnframes(), w.getnchannels()
        samples = array.array("h", w.readframes(frames))[::chans]
    if not samples:
        return {"seconds": 0.0, "peak_db": -math.inf, "rms_db": -math.inf, "tone_hz": 0.0}
    db = lambda x: 20 * math.log10(x) if x > 0 else -math.inf
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    return {
        "seconds": frames / rate,
        "peak_db": db(max(abs(s) for s in samples) / 32768),
        "rms_db": db(math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768),
        "tone_hz": crossings / (frames / rate) / 2,
    }


def show(label, s):
    print(f"{label}: {s['seconds']:.2f}s, peak {s['peak_db']:.1f} dBFS, "
          f"rms {s['rms_db']:.1f} dBFS, ~{s['tone_hz']:.0f} Hz")
