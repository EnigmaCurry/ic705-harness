#!/usr/bin/env python3
"""Runs the harness's services together, as one process tree: ./serve.py

  recorder   ic705.py record --active --while-on    [record] enabled   (on unless switched off)
  decoder    decoder.py: copies CW                  [decoder] enabled  (on unless switched off)
  archive    qso.py: keeps each contact          [qso] enabled      (on unless switched off)
  web        web.py: the rig page                   [web] enabled      (on unless switched off)
  matrix     matrix.py: the Matrix bridge           [matrix] enabled   (on if [matrix] is filled in)

The settings are in ic705.toml. If one part stops, the rest are stopped too and
this exits with status 1, for systemd (or podman) to start it all again.
"""
import argparse
import signal
import subprocess
import sys
import time
from pathlib import Path

import copylog
import ic705

HERE = Path(__file__).resolve().parent


def parts(cfg):
    """{name: command} of what is switched on."""
    on = lambda table, default=True: bool(cfg.get(table, {}).get("enabled", default))
    commands = {}
    if on("record"):
        commands["recorder"] = ["ic705.py", "record", str(copylog.folder()), "--active", "--while-on"]
    if on("decoder"):
        commands["decoder"] = ["decoder.py"]
    if on("qso"):
        commands["archive"] = ["qso.py"]
    if on("web"):
        commands["web"] = ["web.py"]
    if on("matrix", bool(cfg.get("matrix", {}).get("access_token"))):
        commands["matrix"] = ["matrix.py"]
    return {name: [sys.executable, str(HERE / cmd[0]), *cmd[1:]] for name, cmd in commands.items()}


def main(argv=None):
    argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter).parse_args(argv)
    commands = parts(ic705.load_config())
    if not commands:
        sys.exit("Everything is switched off in ic705.toml.")
    copylog.folder().mkdir(parents=True, exist_ok=True)
    print("Running: " + ", ".join(commands), flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    running = {}
    try:
        for name, command in commands.items():
            # sessions of their own: Ctrl-C comes to us, and we stop each of them once
            running[name] = subprocess.Popen(command, start_new_session=True)
        while True:
            for name, p in running.items():
                if p.poll() is not None:
                    copylog.failed(f"{name} stopped (exit {p.returncode})")
                    sys.exit(f"{name} stopped (exit {p.returncode}); stopping the rest.")
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        for p in running.values():
            if p.poll() is None:
                p.terminate()
        end = time.monotonic() + 15         # one that is transmitting first puts the radio back in receive
        for p in running.values():
            try:
                p.wait(max(0.1, end - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    # see the same lines in ic705.py
    signal.signal(signal.SIGINT, signal.default_int_handler)
    main()
