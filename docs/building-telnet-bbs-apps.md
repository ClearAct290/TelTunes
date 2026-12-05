---
name: building-telnet-bbs-apps
description: Use when building or extending a telnet/BBS-style "door" program in Python - a server people connect to with telnet/SyncTERM/a C64, with ANSI or PETSCII rendering, ZMODEM file transfer, ANSI music, or an INI config. Covers the design patterns shared by TelChatter, TelTube and TelTunes.
---

# Building telnet BBS "door" apps

A reference for the design patterns behind a family of Python telnet servers (TelChatter -
chat, TelTube - YouTube over telnet, TelTunes - a music library/player/downloader). These
are single-process `asyncio` telnet servers that render a character grid to real terminal
emulators (SyncTERM, Qodem, PuTTY, plain `telnet`) **and** to real Commodore 64 hardware,
with inline media (video/ANSI-music/images) and file transfer (ZMODEM) built on top of
plain telnet. Use this when asked to build something in that space, or to add a feature
(ZMODEM transfer, ANSI music, PETSCII support, a config file) to an existing one.

## Architecture at a glance

```
tX_server.py    entry point: shared state (App), background workers, asyncio accept loop
tX_session.py   per-connection: telnet negotiation, key parsing, ZMODEM byte hand-over
tX_screens.py   every screen ("page_*" functions), each returning the next state tuple
tX_render.py    Grid (character/fg/bg arrays) + Presenter (delta-only ANSI/PETSCII encoder)
tX_zmodem.py    ZMODEM protocol state machine - pure bytes in/out, no sockets
tX_config.py    flexible INI loader, see "Config style" below
tX_db.py        SQLite persistence, if the app needs it
```

One `asyncio` event loop serves every connection; each connection gets one `Session`
object and one coroutine (`Session.run()`) that is just a loop over "pages" (see below).
Nothing here needs threads for the network side - only CPU-bound work (ffmpeg, audio
analysis, file I/O) gets `asyncio.to_thread` or a background `threading.Thread`.

## Screens as a state machine, not a class hierarchy

Each screen is an `async def page_X(session, *args) -> state_tuple` function. The session
loop is just:

```python
state = ("home",)
while True:
    fn = STATE_TABLE[state[0]]
    state = await fn(session, *state[1:])
```

A page returns the *next* state tuple (e.g. `return ("songs", filters, text, 0)`), so
navigation forward and back is just "what tuple did this page return", not a stack you
manage by hand. `Nav` exceptions let a page jump to an unrelated state from deep inside a
helper (rare - prefer a return value). Register pages into a shared `STATE_TABLE` dict at
the bottom of the screens module, populated at import time, so the session module (which
owns the loop) never has to import the screens module itself (avoids a circular import:
screens need session helpers, session's state table needs to be filled by screens).

Reusable overlays - a yes/no confirm, a message box, a scrollable picker - are plain
`async` functions parameterized by a `backdrop(g)` draw callback, so any page can pop one
up over whatever it was already showing (press Q anywhere, get "Leave? Y/N" over the
current screen, not a blank one).

## Rendering: Grid + Presenter (delta-only)

A `Grid` is three `numpy` arrays - `ch`, `fg`, `bg` (one int per character cell, 0-15 color
index). Pages don't emit escape codes; they call `grid.text(r, c, "...", fg, bg)`,
`grid.box(...)`, `grid.fill(...)`. A `Presenter` then diffs the new grid against the last
one it actually *sent* (not the last one drawn - a frame skipped for rate-limiting is
folded into the next diff) and emits only the changed cells, grouped into runs with cursor
moves between them. This is the single most important idea to reuse: it is what makes a
24-bit-color full-screen UI usable over a slow telnet link and over a C64's few-KB/s link,
and it is identical code for both targets - only the final byte encoding differs (ANSI
escape codes vs PETSCII cursor/color control codes).

Two more things the Presenter does that are easy to miss if reimplementing from scratch:

- **Byte-budget rationing.** A background bitrate limit (`cap`, refilled over time like a
  token bucket) means a frame that would blow the budget gets *masked down* to the
  highest-value changed runs (`_limit_mask`, scored by "how much actually changed" per byte
  of escape-code overhead) rather than sent in full or dropped entirely - so a plain-color
  area paints as one solid run instead of flickering partial updates.
- **Periodic full refresh** (`full_refresh_seconds`) as a backstop against any drift between
  what the terminal actually has and what the Presenter thinks it sent (a resize, a missed
  frame, terminal-side mangling).

For PETSCII: build a lookup table folding ASCII onto the (unshifted, uppercase-only) C64
character set once, substitute characters PETSCII lacks (`\` -> `/`, `^` -> `@`, smart
quotes -> `'`, etc.), and reuse reverse-video (reverse flag + foreground-as-background) for
what ANSI would do with a background color, since real PETSCII has no true per-cell
background - only 16 foreground colors and a single global screen background you can't set
over the wire. Treat Commodore mode as a fixed 40x25 grid; never try to resize it.

## Terminal auto-detection

Don't trust a window-size reply (NAWS) or a self-reported terminal type by itself - WiFi
modems and C64 telnet clients often claim to be "ansi" while speaking PETSCII. The reliable
test: send `ESC[6n` (cursor position report) and wait ~1 second. Only a genuine ANSI
terminal answers it (`ESC[row;colR`). If the terminal's own TTYPE negotiation already said
`C64`/`PETSCII`/`CBM`, skip the probe and go straight to PETSCII. If neither trust signal
exists (no TTYPE, no CPR answer), fall back to a one-screen, plain-7-bit-text menu
(`1 = Generic ASCII`, `2 = C64 PETSCII`) that every client, however broken, can render -
never put an escape code in a screen a client might fail detection on. As a last-resort
correction, watch for a C64's actual cursor-left/up byte (0x9D/0x91, which a 7-bit ANSI
terminal would never send) arriving while the session still thinks it's ANSI, and switch
on the spot.

## ZMODEM: upload and download are two different roles

ZMODEM is a header/sub-packet protocol (ZRQINIT/ZRINIT/ZFILE/ZDATA/ZEOF/ZFIN, hex or
binary+CRC16/32 headers, ZDLE-escaped payloads) that is symmetric in format but not in who
goes first:

- **Download (server -> client, "door offers a file"):** server sends `ZRQINIT`
  unprompted, repeating it until the terminal's own ZMODEM auto-detection answers with
  `ZRINIT` (which is when most terminals pop their save-location dialog by themselves - no
  separate "are you ready" prompt is needed or wanted). Then `ZFILE` (name + size), wait for
  `ZRPOS` (position to start from - 0 on a fresh transfer, the correct resume point after a
  `ZNAK`/bad CRC), then stream the file in **windows**: every sub-packet in a window is
  "more data, no ack needed" (`ZCRCG`) except the last, which is `ZCRCW` ("stop and wait for
  your `ZACK`") - this is what bounds how much can be in flight and gives a safe moment to
  slip something else into the stream (see below). On the final sub-packet of the whole
  file, use `ZCRCE`. Finish with `ZEOF`, then `ZFIN`, then the plain two bytes `"OO"`
  ("over and out" - not a ZMODEM frame, just convention).
- **Upload (client -> server, "someone sends the door a file"):** the server sends `ZRINIT`
  first (announcing capabilities and that it's ready to receive), and reacts to whatever
  `ZFILE`/`ZDATA`/`ZEOF` the sending terminal pushes.

Build this as a **pure state machine with no I/O** - `feed(bytes_in) -> stray_bytes`,
a `send` callback, `poll()` for timeouts, properties like `.finished`/`.failed`/`.acked`.
That lets you unit-test a sender against an independently-written receiver (or vice versa)
purely in memory, which is the only practical way to get CRC/escaping edge cases right
before ever touching a real terminal - see `tests/test_zmodem_sender.py` for the pattern
(wire two state machines together with bytearrays standing in for the socket, inject
corruption/cancellation/odd file sizes, assert byte-exact transfer). Specific traps that
only show up against real terminals, not spec-reading:

- **`ESCCTL` is not free.** It asks the other side to escape every control byte. At least
  one real terminal (SyncTERM) was found treating the `CR`/`LF`/`XON` bytes that terminate
  every ZMODEM header as "unescaped control characters" once ESCCTL was on, and rejected the
  header outright. Default it **off**; only turn it on because the other side's `ZRINIT`
  flags explicitly asked for it.
- **Nothing else may be drawn to the screen between the invitation and the transfer
  ending.** A terminal that recognizes `ZRQINIT`/`ZRINIT` takes over the connection for its
  own transfer dialog; a status-screen redraw sent into the middle of that is read as
  garbage ZMODEM data and corrupts the frame. Gate your normal screen-present function on
  "is a transfer attached right now" and just return.
- **A progress bar can still be shown, in-band, between windows** - that's what the
  `ZCRCW`-forced pause is for: the terminal is guaranteed idle right there. Make this
  self-disabling: if the next `ZACK` you get back is actually a `ZNAK`/retransmit request
  right after you injected bytes, the terminal choked on it - turn injection off for the
  rest of that transfer rather than ever risking it again (`inject_enabled` flag, `_inj_pending`
  tracking). A fussy terminal then still gets a perfect file, just no bar.
- **Telnet's own IAC-doubling still applies to ZMODEM's binary payload.** A literal 0xFF
  byte must go out as `0xFF 0xFF` once telnet negotiated binary mode on your side
  (`write_binary` helper); undo the same doubling on the way in. Keep this conversion in
  the session layer, not inside the protocol state machine, which should only ever see
  clean bytes.
- **5 consecutive `CAN` (0x18) bytes mid-transfer means "abort"** from either side -
  check for it on every `feed()` before anything else.

## ANSI music (SyncTERM-style)

Terminals like SyncTERM support "ANSI music" - a BASIC-`PLAY`-derived text mini-language
sent as `ESC [ |  <letters and numbers>  ^N` (the introducer varies: `ESC[|` is the modern
standard-compliant one; `ESC[M`/`ESC[N` are older forms some terminals still expect). The
practical limit: **it can only play one note at a time.** To fake polyphony:

1. Decode the source audio to mono PCM (via `ffmpeg -f s16le` to a pipe - stream it, don't
   load the whole file, so memory stays flat regardless of song length).
2. Analyze in short frames (an FFT window per frame, e.g. 4096 samples). Within each frame,
   find spectral peaks, weight them by **A-weighted loudness** (raw FFT magnitude
   over-favors bass a listener barely notices), map each to the nearest semitone against
   the terminal's own note-number table, optionally strip harmonics that are really just
   an overtone of a lower fundamental you already picked, and keep the loudest N
   ("voices" - 3-4 is a good default).
3. Add a little **stickiness**: a note already sounding gets a slight score bonus so the
   sound doesn't flutter between two near-identical candidates frame to frame.
4. Cycle the chosen notes through the terminal one at a time, each for a handful of
   milliseconds (`note_ms`) - the arpeggio rate is `voices * note_ms`, e.g. 4 voices * 14 ms
   = a chord refreshed every 56 ms, fast enough for the ear to fuse it.
5. Cache the analysis to disk (it's deterministic for a given file + settings) so replaying
   or re-downloading a song is instant the second time.
6. Stream it to the client **a little ahead of real time**, not all at once: model the
   terminal's own playback queue (each chunk gets a `[wall_start, wall_end)` slot) and only
   send more when queued playback is below a lookahead threshold (e.g. 0.6s). This is what
   lets pause/seek feel responsive - pausing just stops sending (whatever's already queued
   plays out, since there's no "stop now" for queued ANSI-music text), and seeking clears
   the queue model and jumps the send position.

**Never emit a character outside the terminal's documented music alphabet.** A single
illegal character silently drops the *entire* string, introducer included, on at least one
real client - so encode "no note this slot" as the terminal's own rest character, never as
an out-of-range note number, and assert the whole string against the allowed character set
before sending in development.

## Media conversion and discovery (ffmpeg)

Don't require users to have ffmpeg on PATH. Search, in order: (1) an explicit config path,
(2) a `./ffmpeg/` or `./ffmpeg/bin/` folder next to the program, (3) the binary bundled
inside the `imageio-ffmpeg` pip package (this is the one that makes "works on a fresh
Windows PC with nothing installed" actually true - it ships a real `ffmpeg.exe`), (4)
`ffmpeg` on PATH. Verify a candidate by actually running `-version` and checking the output,
not just checking the path exists. Provide a `tools/get_ffmpeg.py` as a fallback for anyone
who wants a standalone build instead of the pip-bundled one (e.g. from
`BtbN/FFmpeg-Builds`'s GitHub releases for Windows).

For any "convert on demand" feature (a download, a thumbnail, an analysis pass): key the
cache off everything that affects the output - source path + size + mtime + a hash of the
*current* conversion settings - so changing a quality setting in the config naturally
invalidates stale cache entries without you tracking versions by hand. Guard concurrent
requests for the *same* source with a per-key lock (a dict of `threading.Lock`, created
lazily under one global lock) so two listeners asking for the same song at once share one
conversion instead of racing two ffmpeg processes.

## Config style: flexible INI with built-in defaults

One pattern, reused across all three projects: a config class holds the *entire* default
INI as a triple-quoted string baked into the source, parses it first, then overlays
whatever the user's actual file on disk provides - so **every key has a working default**
and a user's config only needs to list what they're changing (delete a line to silently
get its default back). Attribute access splits the name on the first underscore into
section/key (`cfg.library_music_dir` -> `[library] music_dir`), auto-coercing
`true`/`false`/`yes`/`no`/`on`/`off` to bool and numeric strings to int/float. Relative
paths in a `[paths]` section resolve against the folder holding the config file, not the
process's current working directory, so the program behaves the same run from anywhere.
Put the single most important setting (the thing nobody could guess, like the content
folder to serve) at the very top of the file with a loud comment, since most users only
ever look at the top of an INI file.

```ini
[library]
; >>> WHERE YOUR CONTENT LIVES <<<
content_dir = E:\MUSIC
```

Support command-line overrides for the handful of settings people change per-run (port,
content folder) without editing the file, applied *after* the file is loaded so they win.

## Easy to run, especially on Windows

- `requirements.txt` listing only what's actually imported (resist adding "just in case"
  dependencies - every one is a thing that can fail to install on someone's machine).
- `start.bat` (`@echo off` / `cd /d "%~dp0"` / `python tX_server.py %*` / `pause` - the
  `pause` matters, otherwise an error flashes and the window closes before anyone can read
  it) and `start.sh` (`cd "$(dirname "$0")"` then `exec python3 tX_server.py "$@"`).
- The program writes its own default config/database next to itself on first run rather
  than requiring a setup step.
- ffmpeg (or any other native binary dependency) is either bundled via a pure-Python pip
  package, auto-discovered from a few sane locations, or has a one-command fetch script -
  never "install this yourself from this website" as the only path.

## Public GitHub README structure

Every README in this family follows the same shape, which reads well both as a GitHub
landing page and as actual documentation:

1. Title + one-line pitch in bold + license/Python-version badges.
2. Short "what is this and who's it for" paragraph.
3. `## Features` - a bullet list, each bullet leading with the user-facing name in bold,
   then a sentence of *how* it works when that's interesting (not just marketing copy -
   "delta-compressed" is a feature, but say what that buys the user: light on slow links).
4. `## Quick start` - clone, install, run, connect, in that order, as copy-pasteable
   fenced code blocks with minimal prose between them.
5. `## Connecting` - a table of client types and what's different about each.
6. `## Controls` / `## Using it` - the actual key bindings and screen flow, since this is a
   keyboard-driven text UI with no other discoverability.
7. `## Configuration` - a table of the config keys someone is actually likely to change
   (not every key in the file - point to the file itself for the exhaustive list).
8. `## Running it for real` - a systemd unit, a reminder that telnet is unencrypted plaintext.
9. `## How it works` - a one-line-per-file table, useful both to contributors and to anyone
   (including a future AI assistant) picking the codebase back up cold.
10. `## Tests` + `## Status` - what's actually been verified (automated tests; real-hardware
    testing vs. simulated) stated plainly, including known-untested parts - this is more
    useful to a reader than silence, and matches how these projects' own READMEs flag "C64
    hardware itself is still untried" rather than implying full coverage.
11. `## License` - copyright line + which GPL version + a pointer to the `LICENSE` file.

## LICENSE file

Use the unmodified, official GPL-3.0-or-later text as `LICENSE` (get it from
`https://www.gnu.org/licenses/gpl-3.0.txt` or copy it verbatim from another GPLv3 project -
never paraphrase a license). The per-project copyright notice (`Copyright (C) <year>
<author>`) goes in the README's License section and as a one-line header comment at the
top of every source file (alongside an SPDX identifier) - not pasted into the LICENSE file
itself, which stays the FSF's exact boilerplate:

```python
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# <ProjectName> - Copyright (C) <year> <author>
```

## Testing a text-UI telnet server without a human at a real terminal

Build a small test kit once per project, reused across all its tests: a scripted
`Terminal` class that opens a real socket to the server, answers telnet negotiation and
the ANSI cursor-position probe like a real client would, and feeds every incoming byte into
[`pyte`](https://pypi.org/project/pyte/) (a terminal emulator library) so `t.text()` gives
you the actual rendered screen as a human would see it - not raw escape codes. Then:

- `t.key("1")`, `t.key("ENTER")`, ... drive it like a human pressing keys.
- `t.wait("some substring")` polls the rendered screen until text appears (with a timeout
  that raises and dumps the current screen - essential for debugging a failing assertion
  without rerunning with print statements added).
- For ZMODEM, wire the real sender/receiver state machines directly to the test socket's
  byte stream instead of mocking the protocol.
- Take real screenshots at key points (render the `pyte` screen to a PNG) - cheap to do,
  and both a human reviewer and a future session resuming this work can *see* the UI
  instead of re-deriving it from code.

This is also how to verify a feature end-to-end before calling it done: scripted key
presses through every screen in the flow, not just unit tests of the protocol/render
helpers in isolation.
