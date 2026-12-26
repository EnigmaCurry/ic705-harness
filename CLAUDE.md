# ic705-harness

A command-line harness for a real Icom IC-705 on this machine's USB. See
README.md for the commands. Python standard library only; keep it that way.

## Rules for operating the radio

- **Never pass `--tx` unless the user asked for that transmission in this
  conversation.** Each transmission goes on the air under their call sign. A
  go-ahead for one transmission is not a go-ahead for the next.
- Never edit the `[tx]` limits in `ic705.toml`, and never work around the
  safeguards (for example by writing transmit CI-V bytes yourself).
- Before changing settings for an experiment, run
  `./ic705.py preset save before-<what>`, and offer to restore it afterwards.
- Run `preset restore NAME --dry-run` and look at the list before a real
  restore.
- `sweep` retunes the radio while it runs. Say so before using it if the user
  may be listening.

- The user runs two systemd user units: `ic705-record.service` (`record
  --active --while-on`) and `ic705-matrix.service` (`matrix.py`). They are
  theirs: do not stop or disable them unless asked. After changing the code,
  `systemctl --user restart ic705-record ic705-matrix` picks it up.
- `matrix.toml` holds the bot's access token. Never print it, and never
  commit it or an editor backup of it.

## Working on the code

- `civ.py` is the protocol, `audio.py` is PipeWire, `ic705.py` is the command
  line, `web.py` and `rig.html` are the live rig page (it must never gain a
  way to transmit). `matrix.py` is the Matrix bridge: it transmits only by
  running `ic705.py cw ... --tx`, never by its own CI-V, and only for
  `operators`. Do not start it with transmit on, or type in its room as an
  operator, unless the user asked for that transmission. `test_ic705.py` runs the command line against a pretend radio:
  `python3 -m unittest`.
- When a CI-V command is confirmed (or found wrong) on the real radio, update
  "Not yet confirmed on hardware" in README.md.
- Python: `python3` is on PATH here; other tools via `nix run nixpkgs#...`.
