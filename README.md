# ic705-harness

Operate an Icom IC-705 from Linux over its USB cable: read and change
settings, save and restore the whole radio state, record what it receives,
look for signals, and transmit behind safeguards.

Python 3.11+ standard library only. The harness speaks Icom's CI-V protocol
straight to the radio's serial port (no Hamlib). Audio needs PipeWire.

> Status: control, presets, audio, sweep, scope and sending CW have been used
> with a real IC-705. Not yet tried with one: `ptt` in a mode that sends a
> carrier, and the SWR stop and the watchdog, which are tested only against a
> pretend radio. See [Confirmed on hardware](#confirmed-on-hardware).

## Quick start

On a Linux host with systemd, PipeWire and podman (4.4 or later, for quadlets),
connect the radio over USB, switch it on, and give this prompt to a coding agent that
can run commands there, such as Claude Code:

```
Install the IC-705 harness on this machine, as a podman quadlet under my own user.

Clone https://github.com/EnigmaCurry/ic705-harness and read its README.md
first: follow "Setup" and "Running it all the time", and AGENTS.md for the
rules on operating the radio.

- Before you start, check that podman, systemd user services, PipeWire and
  the radio's USB serial ports are there, and that I may open the ports. If
  something is missing, or needs sudo, show me the command and ask first.
- Ask me for my call sign. Make ic705.toml from ic705.example.toml, readable
  only by me. Leave the [tx] limits as they are, transmitting from the rig
  page off, the page on 127.0.0.1, and the Matrix bridge off.
- Create the presets and recordings folders if they are not there. Build the
  image with container/rebuild, set the paths in the copy of
  container/ic705.container that you install to where this checkout is, and
  start ic705.service.
- Ask whether it should also run while I am not logged in (loginctl enable-linger).
- Do not transmit, and do not change any setting of the radio. If one should
  be changed, such as USB SEND, tell me which and why.
- Finish by checking that the service is active, that its log has no errors,
  and that http://127.0.0.1:7050 says the radio is online. Then tell me what
  you did, where the settings are, and how to stop, update and remove it.
```

The rest of this file is the same thing by hand, and everything else.

## Setup

The radio shows up as two serial ports and a USB sound card. The harness finds
them by name.

Serial port permission (the ports belong to group `dialout`):

```
sudo setfacl -m u:$USER:rw /dev/serial/by-id/usb-Icom_Inc._IC-705*   # until unplugged
```

or, for good on NixOS, add `"dialout"` to `users.users.<you>.extraGroups`.

On the radio (MENU > SET > Connectors):

- CI-V > CI-V Address: A4h (the default).
- CI-V > CI-V Transceive: ON if you want `monitor` to see the dial move.
- CI-V > CI-V USB Echo Back: either setting works.
- USB SEND/Keying: if USB SEND or USB Keying is set to DTR or RTS on the port
  the harness uses (port A), opening that port can key the radio, because
  Linux raises both lines on every open. Measured here, with USB SEND on
  "USB (A) RTS": a plain open raised RTS until the harness dropped it, well
  under a millisecond later. The harness now leaves the port's speed at 0 when
  it closes it, and Linux does not raise the lines on a port whose speed is 0
  (the speed means nothing on USB; CI-V works the same). So only the first
  harness command after the radio is plugged in, or after another program
  (code-smore, Hamlib, wfview) used the port, still raises them for a moment;
  that command prints a warning. To be rid of it entirely, put SEND and
  Keying on port (B), or switch them OFF. `./ic705.py info` shows how they
  are set.

Then:

```
cp ic705.example.toml ic705.toml && chmod 600 ic705.toml     # your call sign and settings
./ic705.py info
```

Everything is set in that one file. It can hold tokens, so git ignores it.

`./serve.py` runs the services, whichever are enabled in `ic705.toml`, as one
process tree: the recorder (`[record]`), the CW decoder (`[decoder]`), the
rig page (`[web]`) and the Matrix bridge (`[matrix]`). See
[Running it all the time](#running-it-all-the-time).

## Commands

```
./ic705.py info                      how Linux sees the radio; does it answer
./ic705.py status                    frequency, mode, meters, main settings
./ic705.py freq [14.074M]            read or set (14074000, 7030k, 14.074M, 14.074)
./ic705.py mode [CW] [--filter 2] [--data|--no-data]
./ic705.py params                    the settings get/set know by name
./ic705.py get [NAME ...]            read settings
./ic705.py set af 30%                change one (levels: 0-255 or N%; also 20wpm, 600hz)
./ic705.py meter [s po swr ...] [--watch 10]
./ic705.py monitor                   print changes made on the radio itself
./ic705.py raw 19 00                 send CI-V bytes, print the answer (never transmits)
./ic705.py menu usb keying           menu settings whose name has these words, with their values
./ic705.py menu 0125                 one menu setting and what its values mean
./ic705.py menu 0125 00              change it (the value as hex bytes)

./ic705.py clock [--set]             show the radio's clock; set it from this computer
                                     (local time and UTC offset, on the minute)

./ic705.py keyer                     show the eight CW keyer memories
./ic705.py keyer 1 "CQ DE {call} K"  write one; {call} is the call sign in ic705.toml

./ic705.py power off                 switch the radio off (a full power-down)
./ic705.py power on                  wake it over USB (about 5 seconds)

./ic705.py memory list               the named memory channels (--group N, default 0)
./ic705.py memory write 5 BKG        store the current frequency and mode in channel 5 as "BKG"
./ic705.py memory select 5           switch to memory mode on that channel (its name shows on the radio)
./ic705.py memory vfo                back to VFO mode

./ic705.py preset save NAME [--note TEXT]    store the whole radio state
./ic705.py preset save NAME --memory 5       ... and have restore end on memory channel 5
./ic705.py preset diff NAME                  what differs from it now
./ic705.py preset restore NAME [--dry-run]   write back everything that differs
./ic705.py preset restore NAME --exact       ... and clear memory channels the preset does not have
./ic705.py preset list

./ic705.py record out.wav --seconds 5 [--listen]
./ic705.py record recordings --continuous     until Ctrl-C: a new file each hour, on the hour
./ic705.py record recordings --active         until Ctrl-C: a file only while there is a signal
./ic705.py stream | some-decoder              live audio on standard output
./ic705.py listen                    receive audio on the computer's default output
./ic705.py analyze out.wav

./ic705.py qso                       the archive of contacts: when, who, where, title
./ic705.py qso show ID               one of them, with its transcript and where its audio is
./ic705.py qso export ID             one of them as a web page to give to a friend
./ic705.py qso describe ID           have the model write its title, summary and details again

./ic705.py sweep 7.000M 7.060M --step 500 [--csv f.csv]   S-meter by frequency
./ic705.py scope [--seconds 2] [--csv f.csv]               the radio's spectrum scope

./ic705.py cw "CQ TEST" --sidetone   Morse on the radio's speaker only, no RF
./ic705.py cw "CQ TEST" --tx [--wpm 20] [--power 5]
./ic705.py ptt --tx --seconds 3 [--play tone.wav] [--power 5]
./ic705.py cw "CQ TEST" --dry-run    rehearse: every step on the real radio except keying it
./ic705.py ptt --dry-run --seconds 3
```

`-v` before the command prints every CI-V byte sent and received.

## For scripts and agents

`--json`, before or after any command that finishes by itself, prints one JSON
object instead of text: the result, or `{"error": ..., "kind": ...}`. Settings
and meters come as `{"value", "unit", "raw", "text"}`. (`stream`, `listen`,
`record --active` and `--continuous`, and `monitor` without `--seconds` refuse
it.)

The exit status is 0 for done, 1 for refused or failed, 2 for a bad command
line, 3 when the radio cannot be reached (off, unplugged, busy, or no
permission), and 4 when, after transmitting, the radio could not be confirmed
back in receive.

`IC705_NO_TX=1` in the environment makes `cw --tx` and `ptt --tx` refuse. Set
it for an agent that should not transmit. The rig page takes no changes from a
program that has it set, or that was started by one.

`.claude/skills/ic705/SKILL.md` teaches an agent to operate the radio. Claude
Code finds it when started in this directory; to have it everywhere, link that
directory into `~/.claude/skills/`. `AGENTS.md` has the rules for
agents; `CLAUDE.md` is a link to it, under the name Claude Code looks for.

## Endings, prosigns and identifying

`cw` applies these rules (`procedure.py`), so they hold for the rig page and
the Matrix room too. What it adds is shown: the page shows the text as it will
be sent while TRANSMIT waits for CONFIRM, the assistant's hint shows it before you
approve it with `!ok`, and `!tx` gets it in the bot's reply.

- **A message that does not hand over gets an ending**: `K` if it ends with your
  own call sign, `BK` otherwise. Nothing is added after `K`, `KN`, `BK`, `SK`,
  `CL`, `+` (AR), `<AS>`, `73`, `TU`, `E E`, a Roger, `QRL`, `QRZ` or a question
  mark. End the text with `_` if more is to come: nothing is added, and the `_`
  is not sent. `auto_end = false` under `[cw]` in `ic705.toml` switches it off.
- **`BK`, `KN` and `SK` are sent as prosigns**: one character, no gap between the
  letters. So is `AR` at the end of the text, shown as `+`. Anywhere
  else `AR` is two letters, as in Arkansas (to end with the state, write
  `AR BK`). `<AR>` is always the prosign; `<AS>`, `<BT>`
  and `<HH>` can be written so too.
- **A note if you do not identify**: when your call sign is not in the text and
  was not sent in the last 10 minutes, or the text has `SK` in it. It is only a note:
  the message is sent. `QRL?` by itself gets none.

code-smore copies them both ways: `<BK>` is the prosign, `BK` the two letters. On
the rig page both are pink, the prosign with a line over it, and Q codes are
blue; hold the mouse over one for what it means. AR and BT are the same Morse
as `+` and `=`, so they are shown as those, in pink too. (KN is also an open
bracket and AS an `&`; they are shown as KN and AS.)

## The proper Roger

In `cw` text, `R~` (a word by itself) sends a proper Roger alone, and `R R` sends roger and then a proper Roger: dit, a dah held for
two seconds, dit. The second of two words that are just `R` becomes one, so
`./ic705.py cw "R R TU 73" --tx` sends R, the proper Roger, then TU 73. The
Matrix bridge passes text straight to `cw`, so it works from the room too.

The radio's keyer cannot hold an element that long, so the proper Roger is
keyed by hand on the RTS line of the radio's second serial port (the radio's
USB Keying (CW) = USB (B) RTS; USB (B) Function can stay OFF). The rest of the
text still goes through the radio's keyer. It all happens inside the same
transmit guards, the time limit counts the long dah, and the watchdog lets go
of the key. `--sidetone` and `--dry-run` work as for any other text.

The length is `roger_seconds` under `[cw]` in `ic705.toml` (default 2.0). The
keyer memories on the radio itself (M1 to M8) are plain keyer text: `R R`
there is two ordinary R's.

## The rig page

```
./web.py            then open http://127.0.0.1:7050
```

![The rig page](rig.png)

(The pictures here show made-up signals and contacts.)

A live page of the radio: frequency, mode, filter, memory name, S-meter (power
out while transmitting), supply, levels, functions, keyer memories, and the
USB keying settings. It talks to the radio about five times a second and lets
go of it in between, so `./ic705.py` commands work while the page is open
(the link lamp shows BUSY while one runs).

The page is one pane that fills the window and does not scroll; type, gauges and
the scope grow and shrink with it. Ordinary, ultrawide and upright monitors
show every panel. On a phone or in a small window the frequency and S-meter
stay in view, and tabs choose which other panel to show with them (REF is the
reference); the COPY and KEYER tabs are there only while the radio is in CW. In a small window
the clock is the radio's own, and UTC is under KEYER. On an upright phone the
green link lamp alone means ONLINE, and what does not fit in the top strip is
shortened (RECEIVE to RCV, ON AIR to TX). Text too
long for its panel (the CW copy, presets, keyer memories, the
reference) scrolls inside it.

![On a phone: the CW copy, and a page of the reference](rig-phone.png)

Where every panel shows, they can be arranged:

- **×** in a panel's corner closes it, and the others grow into its room.
- **The space between panels** resizes them when dragged. Double-click it to
  make both sides equal.
- **The bar at a panel's top centre** moves it: drag it to the edge of another
  panel to split that one, to its middle to swap the two, or to the outer edge
  of them all for a strip along that side.
- **RESET**, in the top strip once something was changed, shows every panel
  again, in its usual place and size.

The browser remembers it. Upright, ordinary and ultrawide windows each have
their own arrangement; which panels are closed is the same in all. Small windows
are not affected: the tabs still reach every panel.

MOBILE in the top strip (where every panel shows, and not on a phone or tablet)
puts the page in a frame the size of a phone, to see and use the small layout
on a big screen. Drag a corner
to resize it; ROTATE turns it on its side, DIM leaves only the frame on black
(no corners to drag, faint text above it), and FULL SIZE goes back. The browser
remembers the size and DIM.

On a Sway desktop, `rigpop` in [sway-home](https://github.com/EnigmaCurry/sway-home)
(`home-manager/pkgs/rigpop`) shows the page at such a size as a dropdown from waybar.

**CW DECODER** shows what [the decoder](#the-cw-decoder) copied, the newest
at the bottom (scroll up to read back, and it stays there while more comes in):
RX for a station heard, TX for our own sending, TONE for sidetone that
was not transmitted. CQ ONLY leaves only the messages with a CQ in them.
ENGLISH, there if a model is set up for [the assistant](#the-assistant), adds
a line under each received message that says it in plain English: the newest ten, and what
comes in while it is on. The model sees the few messages before it too, has no
tools, and can be wrong: the copy above it is what was heard. Its answers are
kept in `recordings/english.json`, so it is asked once for each. CQ
and call signs stand out; where the page may transmit, tapping a call sign
starts an answer to it (`W1AW DE N0CALL`) in the box for sending, and sends
nothing. The panel says why when nothing is being copied.

**REFERENCE** has the US band plan (who may use what, and what for), calling
frequencies, Morse code, a CW phrasebook, RST, the phonetic alphabet, Q
codes, what to send in contests and from parks and summits, and amateur
satellites. The ↑ button goes back up, and the band the radio is on is marked in
the band plan. An underlined frequency tunes there when tapped, and sets the
mode (for FT8 and the like, USB with data on). A phrase is added to the box
for sending CW, with your call sign filled in, where the page may transmit;
nothing is sent. Several make up a message; × in the box empties it. **+** opens another reference panel, up to four, each on a
page of its own; × closes it. The text is in `reference.json`: change it to
suit you. Satellites change often; the list is from December 2026. The band
plan follows the FCC's rules and the ARRL's band plan as of
December 2026; the rules themselves have the last word.

Some of its pages work something out:

- **Notes** are your own: nets, repeaters, friends. EDIT, then SAVE. A line that
  starts with `#` is a heading, and `146.520@FM` becomes a frequency to tap.
  They are in `recordings/notes.txt`, so every browser sees the same ones; if
  they were changed elsewhere while you were editing, SAVE says so first.
- **Call sign prefixes** finds the country of a call sign (or a country by
  name), its zones, and the distance and bearing from your grid square. The
  list, `prefixes.json`, is from Jim Reisert AD1C's
  [country files](https://www.country-files.com), under the license in it.
- **Grid squares** gives the distance and bearing between two, and turns
  latitude and longitude into a grid square. Yours is kept in the browser and
  sent nowhere.
- **Antenna lengths** are for the frequency the radio is on, or one you type.

![Three reference panels](rig-reference.png)

What the page can change:

- **Frequency.** Tap the top half of a digit to turn it up and the bottom half
  to turn it down (hold to repeat, or use the wheel over it); ENTER MHz takes
  a typed frequency; a tap on the scope tunes there, and the wheel over it
  tunes in steps of 10 Hz in CW, 100 Hz in other modes. With LOCK lit the page
  does not tune.
- **Memory channel.** Tap the top right corner of the display (the channel's
  name, or CH) for the list of the channels in use in group 00 and the call
  channels. VFO leaves memory mode.
- **Mode, filter, data.** Tap the mode or the filter.
- **Levels.** Drag a knob up or down, or use the wheel or the arrow keys;
  double-click a PBT knob to centre it.
- **Functions.** Tap one to switch it, or to step through its settings.

- **SCOPE** switches the radio's spectrum scope on and draws it with a
  waterfall. The radio only sends scope data while the scope is open on its
  own screen, which hides the memory name there; switching SCOPE off puts the
  radio's screen back as it was.
- **LOAD** on a preset (press, then press CONFIRM) runs
  `ic705.py preset restore NAME`. Click the result line to see what it did; it
  opens by itself only when the restore failed.

**Transmitting** is off unless the server is started with `--transmit` (or
`transmit = true` under `[web]` in `ic705.toml`). Without it the page cannot
transmit, and power, mic, compressor, VOX and break-in are shown but locked.
With it:

- A box under the CW decoder, and the same one under the keyer memories, sends
  CW: type the text, or tap a memory's label (M1) to put its text there, then press TRANSMIT and CONFIRM. TONE
  sounds it on the radio without transmitting. While it sends, that button and
  the ON AIR lamp are STOP.
- It is sent by `ic705.py cw TEXT --tx`, so the `[tx]` limits, the SWR stop and
  the watchdog apply, and one transmission goes at a time.
- The locked settings open. Raising the power and switching VOX on ask first.
  The power set there is the radio's own; CW sent from the page is still held
  to `max_power_pct`.

No setting changes while the radio is transmitting. It listens on this machine only, and refuses requests
that do not come from its own page, so another web site open in the same
browser cannot drive the radio.

To open it from a phone or another computer, run `./web.py --host 0.0.0.0` (or
set `host` under `[web]` in `ic705.toml`) and browse to the address it prints.
There is no password: anyone on that network can operate the radio, and with
`--transmit` send under your call sign, so do that only on a network you trust. A firewall on this machine must
let port 7050 in. To open the page by a name instead of an address, list the
name under `names` in `[web]`.

The page can be installed as an app (a PWA): its own icon, and no browser bars.
On an iPhone or iPad use Share, Add to Home Screen. Chrome on Android installs
apps only from `https` addresses, so either put the page behind an https proxy
(and list its name under `names` in `[web]`), or, on that phone only, add
`http://ADDRESS:7050` to `chrome://flags/#unsafely-treat-insecure-origin-as-secure`,
enable it, and relaunch Chrome. Over https the app also opens while the server
is unreachable, says NO SERVER, and goes live when it is back. The app's files
are in `pwa/`.

From a checkout, a change to `rig.html` needs only a reload of the page, and one
to the Python files a restart. In the container, both need `container/rebuild`.

`http://127.0.0.1:7050/?demo` draws made-up signals on the scope, to see what
it looks like on a quiet band.

## The CW decoder

`decoder.py` runs a program that copies CW from the radio's audio, and writes
what it copies to `recordings/copy.jsonl`. The rig page and the Matrix bridge
both read that log, and neither needs the other. The program is
[code-smore](https://github.com/EnigmaCurry/code-smore) by default, but
anything that prints what it copies will do (`command` in `[decoder]`). It is
looked for on PATH and in `~/bin`, `~/.local/bin` and `~/.cargo/bin`. If it
stops or is not installed, it is tried again every 20 seconds.

- **The rig page shows letters about a second after they are sent.** code-smore settles
  on its copy in steps of a few seconds; until then the page shows its guess,
  fainter, and the last letters may change as more is heard. The Matrix room gets
  only what is settled.
- **One transmission is one message**, filled in as the copy arrives and
  finished when the signal stops.
- **Our own sending** is copied too (with menu 0112 on, the sidetone is in the
  radio's audio) and is marked as ours, whether sent by `ic705.py cw`, the rig
  page, the Matrix bridge or a key. code-smore says when it heard each character
  (`decoder.py` runs it with `--json` for that), so what was heard while we sent is
  ours and what came after is the reply, however late it is copied. A decoder
  that prints only text is judged by when its copy arrives: more than `lag` seconds (5)
  after our sending ended it is someone else's, unless it can only be ours. Of what `ic705.py cw` sent, the
  log shows the text that was really sent: if the copy differs, the rig page
  marks the characters that were missed or wrong and shows the decoded text
  below it, and the room gets "(decoded as ...)". A sending that was stopped
  is shown as decoded. Keying the radio by hand with
  break-in off sounds the sidetone without transmitting, and that cannot be
  told from a station heard.
- **Noise is left out.** A decoder makes letters out of band noise (lone E's,
  S's and T's), so copy only counts if the audio had a signal over the noise
  when it was heard (`signal_gate`, `gate_db`, `gate_seconds`). Loud is not
  enough: half of the sound must be at one pitch (`gate_tone`), as CW is and
  bursts of static are not. The recorder has no such test, as it also
  records voices, so static can still start a recording. What is dropped shows
  in the service's log as "dropped, no signal".
- **Only in CW or CW-R**, as voices and data decode as nonsense. It checks the
  mode every 2 seconds. `cw_only = false` copies in every mode, for example to
  read CW while listening in SSB. The recorder is not affected.

With code-smore's older FFT decoder (`--legacy-decoder`) a station is only
copied when it is tuned to sound at the one pitch it listens at (`--tone`).

The log keeps the last 200 messages or more.

## The archive of contacts

`qso.py` finds the contacts (QSOs) in what the decoder copied, and keeps each
with its transcript, its audio, and a title, a summary and details: the other
station's call sign, name, place and rig, and the reports. They are at `/qso` on
the rig page (QSOS in the CW DECODER panel): find one by any word in it, play the
recording, and tap a time in the transcript to hear it from there. `./ic705.py qso`
lists them too.

- **A contact is a sustained back and forth**: we sent and somebody else was
  copied, each at least twice (`min_overs`), over at least 30 seconds (`min_seconds`), on one frequency. A pause of more
  than 5 minutes (`gap_seconds`) ends it, and so does a CQ or a change of
  frequency. Sidetone does not count, nor do the stray E's and T's
  that noise makes, nor contacts between others. It appears some 5 minutes
  after the last over, sooner if a CQ follows. The settings are in `[qso]`.
- **Only CW.** What is said on SSB or FM is recorded, but nothing here
  copies speech, so those contacts are not found.
- **The audio** is cut from the recorder's files, at 8 kHz (about 1 MB a minute), so
  those can be deleted once a contact is in the archive. Long silences that the
  recorder left out are left out. If it was not running there is only the transcript. Our own side is
  in it if the sidetone is in the radio's audio (menu 0112).
- **The model writes the title, summary and details**, the same one as for
  [the assistant](#the-assistant); the transcript is sent to its API (`describe = false` for not). It gets no
  tools, and it can be wrong. A call sign that is not in the transcript is not
  believed. If there is no answer it is asked again, after 10 minutes at first. Without a
  model there is still the call sign, if it was copied after a DE.
- **EDIT** corrects any of it, and what you wrote stays when WRITE AGAIN asks the
  model anew. **DELETE** moves the contact to `recordings/qso/deleted/`: it is not found
  again, and to have it back move its folder up one.

**To share one**, `./ic705.py qso export ID` makes a single HTML file (about 2 MB for ten
minutes) that needs neither the harness nor the net: the recording as Opus, and
the conversation, which appears letter by letter as it is heard, with the letter being sent and its
Morse, and prosigns and Q codes marked and explained like in the CW DECODER panel. Tapping a letter plays from there, and
`#t=93` after its address opens it at a moment. When each letter was sent is read from the keying in
the recording (`share.py`); where a signal is too weak for that it is estimated. It is
written to `share.html` in the contact's folder, or to `--out FILE.html`. It needs
`ffmpeg`, which the container does not have: run it from the checkout. Ask Claude Code to "share
the contact with W1AW" and it exports it and uploads it with its `publish` skill (see `AGENTS.md`).
Older browsers do not play Opus in WebM: iPhones need iOS 17.4 or so.

Each contact is a folder, `recordings/qso/ID/`, with `qso.json` and
`audio.wav`. The copy log is trimmed in time; these are not.

## The Matrix bridge

Fill in `[matrix]` in `ic705.toml` and set `enabled = true` there. `serve.py`
then runs it with the rest, or run it alone, beside `./decoder.py`:

```
./matrix.py
```

A bot that joins one Matrix room and bridges it to CW:

- **Radio to room.** What [the decoder](#the-cw-decoder) copies is posted. When
  a signal starts the bot posts ``Receiving CW (144.060) …``, fills that
  message in as the copy arrives, and when the signal stops finishes it as
  ``Received CW (144.060): `CQ CQ CQ TEST` ``: one transmission, one message,
  labelled so it cannot be mistaken for anything else said in the room. Our
  own sending is ``Sent CW (144.060): `TEST` ``, or
  ``Sidetone (144.060), not transmitted: `TEST` ``.
- **Room to radio, only on request.** `!tx TEXT` from an operator sends TEXT
  as CW by `ic705.py cw TEXT --tx`, so the `[tx]` limits, the SWR stop and the
  watchdog apply. The bot answers "Sent." with what was keyed, or "NOT sent."
  with the reason (not in CW mode, a character Morse does not have, longer
  than `max_seconds`, and so on). One `!tx` is one transmission; they queue.

Nothing else typed in the room is sent, so the room can be used for
conversation, including with an agent that controls the radio. The bot only
acts on its own commands: `!tx TEXT`, `!sidetone TEXT`, `!stop` (stop sending
now), `!delete`, `!status` and `!help`.

The bot answers only the `operators` named in `[matrix]`. Anyone else in
the room is ignored entirely: no commands (not even `!help`), no refusals,
no assistant.

`!sidetone TEXT` (operators only) sounds TEXT on the radio without
transmitting, by `ic705.py cw TEXT --sidetone`. It works whatever `transmit`
is set to, and with menu 0112 on the bridge copies it back into the room, so
it tests the whole path without going on the air.

Two things guard `!tx`. `transmit` in `[matrix]` is the master switch:
while it is `false`, `!tx` is refused for everyone and nothing in the room can
change that. With it `true`, only the Matrix IDs under `operators` can use
`!tx`. Messages from before the bot started are never acted on.

`!delete` deletes the bot's own messages, some or all:

```
!delete 10                       its last ten
!delete since 9:40               since then today (also 9:40pm, yesterday 21:15, 2026-12-27 9:40)
!delete since 9:40 until 13:00
!delete all
```

It first says how many that is, with the first and the last of them, and
deletes nothing until an operator answers `!delete yes` (within 5 minutes).
They are gone for everyone and cannot be brought back. `!delete stop` stops it
part way. The edits by which a message was filled in are deleted too, as
they hold its text; a homeserver that limits how fast a bot may act makes a
long deletion slow. Other people's messages, and the copy log that the rig page
shows (`recordings/copy.jsonl`), are not touched.

The room is not told each time the bridge starts, only of what goes wrong: the
decoder stopping, the radio switched off or unplugged, a message that was not
sent, an error in the bridge or the assistant, and, after a restart, which
part of the harness stopped (`web stopped (exit 1)`). An error that repeats is
said once.

Setting up:

1. Make a Matrix account for the bot and put its access token in
   `ic705.toml` (git ignores that file).
2. Make a room with encryption **off** (the bot cannot read encrypted rooms;
   it refuses to start in one) and invite the bot.
3. Put your own Matrix ID in `operators`.
4. Have the decoder working for receive.

### The assistant

Fill in `[matrix.agent]` in `ic705.toml` (`base_url`, `api_key`, `model`) and the
bridge gains an assistant on any OpenAI-compatible chat API (`agent.py`):

- **It works the radio for you.** It answers an operator, and only when
  addressed by its @ name (a mention, or `@name` typed out). Nothing else said
  in the room reaches it or the model's API, so the room stays a place for
  people. (`mention = false` makes every operator message a request.) It can run shell commands in the harness's directory
  (`./ic705.py ...`), and each command is shown in the room as it runs.
- **It gives hints.** When CW is received it suggests a reply, following the
  usual course of a contact and the Brass Knuckle Gang's Bylaw II (it writes
  `R R` for the proper Roger and keeps count of whether one has been sent):
  ``Hint: `W7XYZ DE AI7XP R R UR 579 ...` `` and a line saying why. When the copy
  is too little to answer, it posts nothing. Put your
  name, QTH and habits in `instructions` so it can fill them in.
- **It says what was received in English**, in a line added to the "Received
  CW" message a moment later (`english = false` for not). It is the same text
  as under ENGLISH on [the rig page](#the-rig-page), asked for once.
- **It never transmits; you approve.** `!ok` from an operator sends its
  latest hint exactly as shown, by the same rules as `!tx` (`transmit = true`,
  operators only). One `!ok` sends one hint once; a hint lapses when something
  new is received, after `hint_minutes`, or if it has a `<blank>` in it.

How it is kept from transmitting: its commands run with `IC705_NO_TX=1`,
which makes `ic705.py` refuse (`raw` already refuses transmit bytes), and a
turn started by received CW gets no shell at all, since anyone can send text
over the air. This is a guard against mistakes, not a wall: its shell is the
harness's own, so a determined program could unset the variable or write to
the serial port, and it can read `ic705.toml`. Run it in the container, and
use a model and an API you trust: what it reads and runs is sent there.

The bridge tells the room when the radio is switched off, unplugged, back on,
or taken out of CW, so that nothing is copied (`radio_notices = false` to keep
quiet about that), and when the decoder is not working.

## Running it all the time

`serve.py` runs what is enabled in `ic705.toml`. If one part stops it stops
the rest and exits, so that systemd starts them all again.

In a podman container run by systemd (a quadlet), which brings code-smore with
it. The container is the sandbox: it has the harness, the radio's serial ports
and sound card, `ic705.toml`, the presets and recordings folders, and this
machine's network, and nothing else of yours.

```
container/rebuild                 build the image from GitHub (the pushed harness and code-smore)
container/rebuild --local         or from the checkouts on this machine, as they are now
cp container/ic705.container ~/.config/containers/systemd/      # check the paths in it
systemctl --user daemon-reload
systemctl --user start ic705
journalctl --user -u ic705 -f     # what it hears, copies and says
podman exec -it ic705 ./ic705.py status      # a harness command inside it
```

With `-it`, Ctrl-C stops a command run that way. Without it, stopping
`podman exec` leaves the command running inside, a transmission too: give
`--seconds`, or `timeout -s INT 60` before `./ic705.py`.

Or without a container, from the checkout (not both):

```
cp systemd/ic705-serve.service ~/.config/systemd/user/     # check the path in it
systemctl --user daemon-reload
systemctl --user enable --now ic705-serve
journalctl --user -u ic705-serve -f
loginctl enable-linger "$USER"                               # to run without being logged in
```

What runs is what the image was built from: to change it, push to GitHub (or
edit locally) and run `container/rebuild` again, which also restarts the
service. `--local` takes the working trees as they are, uncommitted changes
included, but never the files git ignores, so `ic705.toml`, recordings and
build output stay out of the image. The log's first line says which revisions
are running.

`ic705.toml` is read from your checkout, not from the image: edit it there and
`systemctl --user restart ic705`. Presets are the checkout's too.

The container is given all of `/dev` rather than the radio's two device
files, because those are made anew each time the radio is plugged in. It
runs as you, so it can open only what you can. It uses this machine's network
directly, so that the rig page can listen on the address set in `[web]`.

## Presets: the whole radio state

`preset save` asks the radio for everything it will tell: both VFOs
(frequency, mode, filter, data mode), split, tuning step, attenuator, every
level (command 14) and function (command 16), RIT, tones, filter width, the
keyer memories, the scope settings, and every numbered menu item (command 1A
05, items 0000 to 0400 by default; `--menu-max` to go further). It does not
need to know what a setting means: whatever answers is stored as raw bytes in
`presets/NAME.json`, so it covers settings this program has no name for and
survives firmware differences. A save takes a few seconds.

Menu items are shown by name where Icom's CI-V Reference Guide (July 2020
edition) names them: `menu_items.json` has the 360 names and value meanings
taken from it. Items 0363 to 0385 exist on this radio's newer firmware and
are not in that edition, so they show as numbers only.

`preset restore` reads the same things again, shows each one that differs, and
writes the saved value back, menu items first, then frequency and mode, then
the rest. It then reads everything once more and lists anything that did not
take. `preset diff` (or `restore --dry-run`) only shows the differences, which
is also a quick way to find out what you changed.

The call sign is written in one place, `callsign` in `ic705.toml`. On save,
the call sign in a keyer memory goes into the preset file as `{call}`; on
restore and diff it is filled in again. To change call sign, change that one
line and restore the preset.

A preset also holds every memory channel that is in use (all 100 groups of
100, and the four call channels), which adds about 13 seconds to a save;
`--no-memories` leaves them out. Restore writes back each saved channel that
differs or has been cleared. Channels that are in use now but were not when
the preset was saved are listed and left alone, unless you add `--exact`,
which clears them.

Two kinds of menu item are saved but never written back, and are listed under
`skip` in the file: ones whose value changed by itself during the save, and
ones that hold today's date or the current time. This keeps a restore from
setting the radio's clock back.

What a preset cannot hold, because the radio does not offer it over CI-V this
way:

- Call sign memories, D-STAR repeater lists, band stacking registers, scan
  edges, and memory group names.
- Settings the radio keeps per band and per mode (preamp, filter widths and
  the like): a preset has the values for the band and mode it was saved on.
- Which VFO is A and which is B. The preset holds the *selected* and
  *unselected* VFO. Restored after you swapped them, the same two frequencies
  come back but under the other letters.
- Whether the radio was in VFO or memory mode: the radio does not report it.
  Say it yourself with `preset save NAME --memory CH`. Save and restore then
  switch to VFO mode for their work (in memory mode the second VFO does not
  read true) and finish by selecting that channel.

The radio shows a memory channel's name only while the scope is closed
(measured, and in Icom's manual). The scope's on/off state is part of a
preset, so a preset saved with the scope closed and `--memory` brings the
name back on screen.
- Settings that only show on the radio's own screen (display, sounds, Wi-Fi,
  Bluetooth pairing) unless they happen to have a menu item number.

For a backup of truly everything, also save the radio's own settings to its SD
card (MENU > SET > SD Card > Save Setting). That is the complete copy; presets
are the quick one you can restore without touching the radio.

A good habit: `./ic705.py preset save home` once the radio is how you like it,
and `./ic705.py preset save before-NAME` before any experiment.

## Audio

`record DIR --continuous` records until you stop it (Ctrl-C), into files named
by start time, frequency and mode, such as
`20261226-130000_144.025000-CW.wav`. A new file starts each hour on the hour
(`--minutes N` for another length); the new one starts before the old one
stops, so the two overlap by about half a second and nothing is lost between
them. An hour is about 350 MB. It stops by itself when the disk has less than
5 GB free (`--min-free-gb`). The frequency in the name is read when the file
starts; retuning during a file does not rename it.

`record DIR --active` listens all the time and writes a file only while there
is a signal, so a quiet band costs no disk. It learns the noise floor as it
goes (the median level of the last two minutes without signal) and takes
anything 6 dB over it as signal (`--threshold-db`). A file opens with the 5
seconds before the signal (`--pre`) and ends once there has been none for 90
seconds (`--hang`), which keeps a contact in one file through the pauses while
you send; the silence after the last signal is cut to 3 seconds. Single
clicks, and the dead silence while the radio transmits, do not start a file.
It prints a line when each file starts and ends.

With `--while-on` it also asks the radio every five seconds whether it is
on. When the radio is switched off or unplugged it closes the file in
progress and stops listening; when the radio is back it starts again by
itself, learning the noise floor afresh. If it has no permission for the
serial port it cannot ask, says so once, and listens regardless.

The audio is taken in while the radio is asked anything, so none is lost while
`cw` holds the radio. (Recordings from before December 27, 2026, 17:00 have gaps in our own sending.)

`serve.py` runs that all the time, into `recordings/` beside the harness (see
[Running it all the time](#running-it-all-the-time)). `./ic705.py` commands
work while it runs.

`record OUTDIR --active --from FILE.wav` does the same to a recording you
already have: the signals in an hour-long file come out as short files, named
by the time each one started.

`stream` writes the live receive audio to standard output until the reader
goes away or you press Ctrl-C: raw samples, mono, 16-bit signed little-endian,
48000 a second (`--rate 8000` and so on to have PipeWire resample). `--wav`
puts a WAV header in front for programs that want one. It can run at the same
time as `record`, `listen` and other `stream`s; it does not touch the serial
port. For example:

```
./ic705.py stream --wav | ffmpeg -i - -f null -          # anything that reads WAV
./ic705.py stream --rate 8000 | aplay -f S16_LE -r 8000 -c 1
```

Over USB the radio is a sound card (a PCM2901 codec). `record` writes mono,
48 kHz, 16-bit and prints the peak and RMS level and `~N Hz`: half the
zero-crossing rate, which is the pitch when a single tone dominates (a CW
signal) and a rough brightness measure otherwise.

The level and what is sent (audio after the squelch, or the IF) are set on the
radio: MENU > SET > Connectors > USB AF/IF Output.

To decode CW from the radio with code-smore, give it the radio's sound device
(`code-smore list-sound-devices`, then `code-smore receive --device NAME`), or
record a WAV here and use `code-smore receive --file`.

## Finding signals

`sweep` steps the radio across a range, reading the S-meter at each step, and
prints a strip chart and the strongest peaks. It works in any mode and needs
nothing set up, but it retunes the radio while it runs (the original frequency
is put back at the end, even on Ctrl-C).

`scope` reads the radio's own spectrum scope, which is far quicker and does
not retune, but shows only the span the scope is set to. It switches the
scope's CI-V output on, collects sweeps, and switches it off again.

## Transmitting

Nothing transmits unless the command line has `--tx`. With it:

- RF power is set to at most `max_power_pct` (default 10%) for the
  transmission and put back afterwards. `--power N` picks a value under that
  limit; a higher one is refused.
- A transmission longer than `max_seconds` (default 30) is refused before it
  starts.
- `ptt` reads power, SWR and ALC while keyed and stops if SWR passes
  `max_swr` (default 3.0).
- Leaving the command for any reason (finished, error, Ctrl-C, `kill`) sends
  "stop keying" and "PTT off", then asks the radio whether it is receiving,
  and says so. If it cannot confirm, it says that loudly instead.
- A second process watches the first. If the harness is killed outright or
  overruns its time, the watcher unkeys the radio.
- `raw` refuses the CI-V commands that transmit.
- `--dry-run` instead of `--tx` rehearses the transmission on the real radio:
  the limits are checked, the power is capped, the watchdog starts, "stop
  keying" and "PTT off" are sent, receive is confirmed and the power is put
  back. The one thing left out is keying the radio.

The limits live in `ic705.toml`, next to `ic705.py` (see `ic705.example.toml`
for everything that goes in it):

```toml
callsign = "N0CALL"           # fills {call} in keyer texts and presets
# port = "/dev/ttyACM1"       # default: found by USB name
# address = 0xA4
# audio_source = "..."        # PipeWire node names, if not found automatically
# audio_sink = "..."

[tx]
max_power_pct = 10
max_seconds = 30
max_swr = 3.0
```

The last line of defence is the radio's own Time-Out Timer (MENU > SET >
Function > Time-Out Timer). Set it.

`cw` uses the radio's built-in keyer (CI-V command 17), so timing is the
radio's, at the radio's KEY SPEED (`--wpm` changes it). The radio must already
be in CW. If break-in is off it is switched to semi break-in for the
transmission and put back. `cw --sidetone` does the opposite: it switches
break-in off, checks that it is off, and keys, so the radio sounds the Morse
without sending anything; if the radio goes to transmit anyway it stops.

`ptt --play FILE.wav` keys the radio and plays the file into its USB audio
input. The radio modulates from USB audio in data mode (`mode --data`) by
default, and from the microphone otherwise (MENU > SET > Connectors > MOD
Input).

## Tests

```
python3 -m unittest
```

`test_ic705.py` runs the real command line against a pretend radio on a
pseudo-terminal, including preset save/mess-up/restore and the transmit
safeguards. No hardware is touched.

Most of the time goes on waiting, so running the tests side by side is much faster:

```
python3 -c 'import unittest
for s in unittest.defaultTestLoader.loadTestsFromName("test_ic705"):
    for t in s: print(t.id())' | xargs -P 8 -n 2 python3 -m unittest -b
```

## Confirmed on hardware

Measured on this IC-705 on 2026-12-26:

- It answers at address A4h. Commands 03/05, 04/06, 0F, 10, 11, 14, 15, 16,
  1A 02/03/04/05/06, 1B, 1C 00 (read), 21, 25, 26 and 27 work in the form used
  here.
- `preset save` finds 436 settings (menu items 0001 to 0385) in about 3
  seconds. Changing the frequency, AF level and noise blanker and then
  restoring put all three back, and `preset diff` then showed no differences.
- The menu numbering in Icom's 2020 guide matches this radio: of the 239
  items whose range the guide states, 238 hold a value inside it (the other,
  0089 REF Adjust, reads 0270 where the guide says 0 to 255).
- Opening the serial port raises RTS and DTR unless the port's speed was left
  at 0 (see Setup). With it left at 0, three opens in a row raised nothing.
- Menu item 0165 is the date and 0166 the time (HHMM). Both are skipped on
  restore. Item 0170 is the UTC offset (hours, minutes, 00 for + or 01 for -).
  `clock --set` writes all three.
- The scope sends 475 points per sweep in 11 parts, laid out as `scope`
  expects. In centre mode the header gives the centre and the half-span.
- `sweep` retunes and puts the frequency back.
- `power off` (18 00) switches the radio off within a second; the USB serial
  port and sound card stay connected while it is off (on external power).
  `power on` (150 FE bytes, then 18 01) had it answering again in 5 seconds,
  with its settings and clock intact.
- `cw --sidetone` (break-in off, then text to the keyer with command 17): the
  radio took the text and reported "not transmitting" at every check while it
  keyed, the sidetone was heard from the radio's speaker, and break-in was
  put back afterwards. Not measured with a second receiver.
- Presets with memory channels: all 10,004 channels read in 13 seconds. A
  renamed channel was restored, and a channel added after the save was
  cleared by `restore --exact` (a channel is cleared by writing FF to it).
- `ptt --tx --seconds 2` in CW mode (PTT with no key down, so no carrier):
  the radio went to transmit for 2 seconds at the 10% power cap and came
  back to receive; the power-out meter stayed at zero (raw 1), and the power
  setting was put back to 50% afterwards.
- The rig page (`web.py`) against the radio: live state, a command-line
  command running alongside it (0.06 s, 0.13 s with the scope streaming), the
  scope switched on and off again (the radio sends no scope data while its
  own scope screen is closed), and a preset loaded from the page.
- CW sidetone in the USB audio: absent by default; present (about -29 dBFS)
  with menu 0112 "AF Beep/Speech... Output" ON, with `cw --sidetone` and
  while really transmitting.
- `cw --tx` on 2 m: used on the air on 2026-12-26 and 27. The decoder copied
  the radio's own sending of a whole CQ, 30 characters, without an error. The
  power sent was not measured.
- code-smore copying the radio live through PipeWire (`--device pipewire`):
  sidetone "TEST DE AI7XP TEST" came out as `TESTDEAI7XPTEST`; a recorded
  contact decoded from the WAV file with `--tone` set to the pitch the
  station was actually at (460 Hz, not 600).
- Prosigns by sidetone (`^` before the letters in command 17, no RF): SK, KN, BK
  and AS measured in the USB audio at 20 wpm with 60 ms, one dit, between all
  their elements. Not yet sent on the air.
- The proper Roger by sidetone (`cw "R R TU" --sidetone`, no RF): measured in
  the USB audio as dit 70 ms, dah 2010 ms, dit 70 ms, with the radio staying
  in receive. Not yet sent on the air.
- `record --active --from` over 2 h 46 min of recordings from the radio on a
  quiet 144.025: it kept the one contact (170 s, in one file) and four
  sidetone tests, and nothing else. Live `--active` caught a sidetone test
  within a second and named the file for the tuned frequency.
- `record --active --while-on` as a systemd user service: starts and listens.
  Suspending and resuming is tested on the pretend radio only; not yet with
  the real radio's power button.
- The container (image built from GitHub, run as a quadlet): reaches the
  radio's serial port and audio, records on signal, and code-smore's ML
  decoder copied a sidetone "CQ CQ TEST" into the Matrix room (as `CQ C` and
  `Q TEST`, plus a stray `I`). Not yet tried: unplugging and replugging the
  radio while it runs, and `container/rebuild --local`.
- Changing the IF filter width (1A 03) puts both passband tuning levels
  (14 07, 14 08) back to centre, so a restore writes the width first.
- Keyer memories (1A 02) read and write as 70 space-padded characters.
- A memory channel (1A 00, group, channel) is 111 bytes in the layout given
  in `ic705.py`; built from scratch it matched three existing channels byte
  for byte, and a new one was written and selected (07 VFO mode, 08 memory
  mode, 08 A0 group, 08 channel).

Not yet confirmed:

- `ptt --tx` in a mode that sends a carrier, the power cap as seen on the
  radio's own meter, the SWR stop, and the watchdog against the real radio. A
  rehearsal (`--dry-run`) of `ptt` ran on the radio: it accepted the power
  cap, the unkey commands and the restore, and stayed in receive.
- Restoring a menu item (1A 05). Writing an item's own value back was
  accepted; no item has yet been changed and restored. Look over the first
  `restore --dry-run` that lists menu items before letting it write.
- The scope with signals on it: the band was empty, so every point read 0.
- The meter scales (S-units, percent power, SWR, volts) are Icom's published
  points with straight lines between them.
