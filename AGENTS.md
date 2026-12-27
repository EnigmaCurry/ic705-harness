# ic705-harness

A command-line harness for a real Icom IC-705 on this machine's USB. See
README.md for the commands, and `.claude/skills/ic705/SKILL.md` for how to
operate the radio with them (`--json`, exit statuses). Python standard library only; keep it that way.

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

- The user runs the harness as `ic705.service`, a podman quadlet
  (`container/ic705.container`): `serve.py`, which runs what is enabled in
  `ic705.toml` (recorder, CW decoder, archive of contacts, rig page, Matrix bridge), built from
  GitHub by `container/rebuild`. It is theirs: do not
  stop or disable it unless asked. Changes to the code reach it only after a
  push and `container/rebuild` (or `container/rebuild --local`).
- `ic705.toml` holds the bot's access token and an API key. Never print it, and
  never commit it or an editor backup of it. `ic705.example.toml` is the one in
  git; a new setting goes in there, with its default.

## Sharing a contact

When the user asks to share, export or publish a contact (QSO):

1. `./ic705.py qso list --json` finds its ID. If several fit, ask which.
2. `./ic705.py qso export ID --json`, from the checkout and not in the container (it needs `ffmpeg`).
   It gives `file`, one HTML page with the audio in it. `timed` is how much of the text was
   found in the recording: under about 0.3 the letters are timed by estimate, so say so.
3. Tell the user the title, summary, name and place that are on the page: the model wrote them, and they can be
   wrong. They are corrected with EDIT at `/qso` on the rig page; then export again.
4. If they asked to publish or share it (not only to export it), upload `file` with the `publish` skill: a temporary link, unless
   they ask for one that lasts. Anyone with the link can read and hear it. Give them the link, and when it expires.
   Exporting and publishing the same contact again replaces the page at the same link.

No publish skill here: give them the file, which can be sent as it is. Never publish a
contact unasked.

## Working on the code

- `serve.py` starts the services; `decoder.py` copies CW into the log in
  `recordings/` (`copylog.py`) that the page and the bridge read. The page
  refuses changes from a process under `IC705_NO_TX`: keep that.
- `reference.json` is the text of the rig page's reference panel; in it
  `7.030@CW` is a frequency to tune to, with its mode, and `"tool"` names one of
  `TOOLS` in `rig.html`. `prefixes.json` is made from a CTY release
  (country-files.com): keep its license. `recordings/notes.txt` is the user's.
- `procedure.py` has the rules for what we send (endings, prosigns, identifying);
  `cmd_cw` applies them, and the page, the room and the assistant's hints only show the result (`check_cw`).
- `english.py` has the model say received CW in plain English, for the page and
  the room. It gets no tools: keep that.
- `qso.py` finds contacts in the copy log and keeps them in `recordings/qso/` (the user's: do not
  delete or edit any unless asked); `qso.html` is their page. Its model gets no tools either: keep that. What came off the
  air, and what the model wrote, goes into the page as text, or through `cwHtml`, which escapes it.
- `cwmarks.js` marks up CW (prosigns, Q codes, calls) for `rig.html`, `qso.html` and `share.html`, which have it put in
  where they say `// {{cwmarks.js}}`. `share.py` makes the page to share from `share.html`: one file, no requests to anywhere.
- `civ.py` is the protocol, `audio.py` is PipeWire, `ic705.py` is the command
  line, `web.py` and `rig.html` are the live rig page (it transmits
  only by running `ic705.py cw ... --tx`, never by its own CI-V, and only when
  started with `--transmit`; what decides whether or how strongly the radio
  transmits is in `SETTABLE_TX`, open only then). Do not press its TRANSMIT, or
  call `/api/cw` on the real radio, unless the user asked for that transmission. `matrix.py` is the Matrix bridge: it transmits only by
  running `ic705.py cw ... --tx`, never by its own CI-V, and only for
  `operators`. Do not set `transmit = true`, or send `!tx` in its room,
  unless the user asked for that transmission. `agent.py` is the room's assistant on an OpenAI-compatible
  API: it must never be given a way to transmit (its shell runs with
  `IC705_NO_TX=1`, and copy off the air gets no shell); the operator's `!ok`
  is what sends its hint. `test_ic705.py` runs the command line against a pretend radio:
  `python3 -m unittest`.
- A command's function prints text for people and returns the data `--json`
  prints; keep both. An unreachable radio raises `NoRadio` (exit status 3);
  other refusals are `sys.exit("message")`. When commands or their JSON
  change, update the skill too. `CLAUDE.md` is a link to this file.
- The tests take about two minutes in a row; README.md (Tests) has the
  line that runs them side by side.
- When a CI-V command is confirmed (or found wrong) on the real radio, update
  "Not yet confirmed on hardware" in README.md.
- Python: `python3` is on PATH here; other tools via `nix run nixpkgs#...`.
