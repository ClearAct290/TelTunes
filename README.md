# TelTunes

**A telnet music BBS - browse your own MP3/FLAC/WMA/... library by year, artist, album,
song or genre, listen to it live as monotone ANSI music (SyncTERM-style arpeggiated
"chords"), or download a 64 kbps MP3 straight to your terminal over ZMODEM.**

![license: GPL-3.0-or-later](https://img.shields.io/badge/license-GPL--3.0--or--later-blue)
![python: 3.10+](https://img.shields.io/badge/python-3.10%2B-green)

Connect with nothing but `telnet` (or a retro terminal such as SyncTERM, Qodem or Tera
Term) and dig through your own music collection like an old-school BBS "door". TelTunes
scans a music folder (every sub-folder too), reads each file's tags, fills in whatever is
missing from [MusicBrainz](https://musicbrainz.org/), and serves it all as a fast,
delta-rendered text UI that works over the slowest link.

TelTunes reuses the author's own telnet/BBS building blocks - the terminal rendering and
ZMODEM protocol code began life in [TelChatter](https://github.com/) (telnet chat) and
[TelTube](https://github.com/) (YouTube over telnet) - adapted here for a music library
instead of chat rooms or video.

![TelTunes home screen](docs/01_home.png)

---

## Features

- **Sorted browsing** - drill down by **YEAR**, **ARTIST**, **ALBUM**, **SONG NAME** or
  **GENRE**, one facet at a time, until the list is short enough to just show the songs.
  Long lists get an A-Z (or decade) range picker first. Or just search by any word in the
  title, artist, album, genre or year.
- **Incremental library scan** - every sub-folder under your music folder is scanned at
  startup and again on a timer; re-scans only touch files whose size/modified time changed,
  and files that disappeared (an unplugged drive doesn't count) are removed automatically.
- **Broad format support** - MP3, WMA, FLAC, M4A/AAC, OGG/Opus, WAV, WavPack, APE, MPC, TTA,
  DSF and more. Tags come from [mutagen](https://mutagen.readthedocs.io/) when installed
  (fast), with an **ffmpeg fallback** for anything mutagen can't read (so WMA and odd
  formats always work even without mutagen). Missing artist/album/title/track are guessed
  from the file path (`Artist\Album\01 - Title.mp3`) and clearly marked as guesses.
- **MusicBrainz lookup** - any song still missing title/artist/album/year/genre after
  tags + path-guessing is looked up on MusicBrainz (using whatever details it does have,
  including track length) in a polite, rate-limited background thread. Only **blank**
  fields are ever filled in - a tag your file already has is never overwritten. Results are
  cached in the SQL database, so each song is looked up once, ever.
- **Monotone ANSI-music playback** - plays a *approximation* of the song right there in
  your terminal (no audio needed - SyncTERM, Qodem and similar support "ANSI music", a text
  protocol that can only sound one note at a time). TelTunes gets around that with the
  classic chiptune arpeggio trick: the song is analysed in short frames, the loudest few
  frequencies (by human-perceived loudness, A-weighted) are picked each frame, and the
  terminal cycles through them dozens of times a second - fast enough that the ear fuses it
  into a rough chord. Analysis is cached per-song so replaying is instant.
- **ZMODEM download** - pick **DOWNLOAD** instead and the song is converted to a 64 kbps
  VBR MP3 (fast LAME mode) - unless it's already a low-bitrate VBR MP3, which is sent
  untouched - then offered to your terminal over ZMODEM with a byte-exact, CRC-checked
  transfer. Your terminal's own save dialog pops up; a live progress bar is slipped into the
  very top row of the screen between transfer windows (and switches itself off if your
  terminal doesn't like that). The downloaded file keeps the original name, just with a
  `.mp3` extension. Finished conversions are cached, so downloading the same song twice
  doesn't re-encode it.
- **C64 PETSCII support** - real Commodore hardware (or a WiFi modem / 1541 Ultimate) gets
  the fixed 40x25 C64 palette and PETSCII control codes automatically; everything else gets
  resizable ANSI (truecolor by default, 256/16-colour configurable).
- **Light on slow links** - like the author's other telnet projects, only the character
  cells that actually changed are ever re-sent, under a configurable bytes/second budget.
- **`Q` quits, anywhere** - asks "Leave TelTunes?" first (unless you're mid-transfer).
- **Easy to host** - `pip install -r requirements.txt`, run one file, one INI config.
  Nothing to install for Windows: `imageio-ffmpeg` bundles a real ffmpeg for you.

---

## Quick start

Requires **Python 3.10+**.

```sh
git clone <your-repo-url> TelTunes
cd TelTunes
pip install -r requirements.txt     # numpy + mutagen + imageio-ffmpeg (bundles ffmpeg)

python3 tt_server.py                # or ./start.sh  /  start.bat on Windows
```

Then connect:

```sh
telnet localhost 2323
```

On first start TelTunes writes `tt_config.ini` next to the program - **open it and set**
`[library] music_dir` **to your music folder** (it defaults to `E:\MUSIC`). Restart after
editing. Every sub-folder underneath it is scanned too.

Use another config file with `python3 tt_server.py -c /path/to/other.ini`, or override the
music folder / port for one run without touching the config:

```sh
python3 tt_server.py --music-dir "D:\Music" --port 2323
python3 tt_server.py --no-musicbrainz        # skip the online lookups entirely
```

### ffmpeg

TelTunes needs ffmpeg for: reading tags on formats mutagen can't handle, every 64 kbps
MP3 conversion, and the ANSI-music analysis. It looks in this order (see
[`tt_media.find_ffmpeg`](tt_media.py)):

1. `[convert] ffmpeg_path` in the config, if you set one
2. `./ffmpeg/ffmpeg(.exe)` or `./ffmpeg/bin/ffmpeg(.exe)` next to the program
3. the copy bundled inside the `imageio-ffmpeg` pip package (installed by
   `requirements.txt` / `start.bat` - **this is what makes TelTunes work on a fresh
   Windows PC with nothing else installed**)
4. `ffmpeg` on your `PATH`

If you'd rather have a real `ffmpeg.exe` on disk than rely on the pip package, run
`python tools\get_ffmpeg.py` to download a standalone Windows build into `./ffmpeg`.

---

## Connecting

| Client | Notes |
| --- | --- |
| Any `telnet` / PuTTY / SyncTERM / etc. | Window size is picked up automatically (telnet NAWS). Use an 8-bit-clean terminal; colour is 24-bit by default (`[display] color_mode` for 256/16-colour terminals). **ZMODEM downloads need a ZMODEM-capable terminal** (SyncTERM, Qodem, mTelnet, Tera Term, `lrzsz`'s `rz`, ...). **ANSI music needs a terminal that supports it** - SyncTERM is the reference client; set `[anmusic] introducer` to match yours if it uses a different one. |
| Commodore 64 (WiFi modem, 1541 Ultimate, ...) | Detected from the terminal type, or choose **2 = C64 PETSCII** on the first menu. ANSI music and ZMODEM downloads are ANSI-terminal features; a PETSCII session can still browse and see full song details. |

---

## Using it

1. **Home** - a search box, plus **SORTED BROWSING** by YEAR / ARTIST / ALBUM / SONG NAME /
   GENRE, each showing how many distinct values exist.
2. Pick a facet, then a value (a long list gets an A-Z/decade range first), and keep
   narrowing - or jump straight to the song list once narrow enough
   (`[browse] auto_list_at`).
3. Pick a song to see its **details** (title, artist, album, year, genre, track, format,
   bitrate, duration - plus a note if anything was filled in by MusicBrainz or guessed from
   the file name) and two buttons:
   - **PLAY** asks whether you want to **LISTEN** (ANSI music, right there in the song
     screen - no new screen, no captions) or **DOWNLOAD**.
   - **DOWNLOAD** goes straight to the ZMODEM transfer.
4. While listening: `SPACE` pauses/resumes, `LEFT`/`RIGHT` seeks, `ESC` stops (back to the
   song page with its details still shown).
5. `Q` anywhere asks **"Leave TelTunes?"** before disconnecting you - except mid-transfer,
   where `ESC` cancels instead.

---

## Configuration

`tt_config.ini` (written with defaults on first run; delete a line to get its default;
restart after editing). The full set of keys and their comments are in the file itself -
here are the ones you're most likely to change:

| Section | Key | Default | Meaning |
| --- | --- | --- | --- |
| `[library]` | `music_dir` | `E:\MUSIC` | **your music folder** - every sub-folder is scanned too |
| | `extensions` | `mp3, wma, flac, m4a, aac, ogg, oga, opus, wav, wv, ape, mp2, mka, aif, aiff, mpc, tta, dsf` | file types that count as songs |
| | `rescan_minutes` | `30` | minutes between automatic re-scans (`0` = only at startup) |
| | `guess_from_path` | `true` | guess artist/album/title from the file path when tags are missing |
| `[server]` | `host`, `port` | `0.0.0.0`, `2323` | listen address |
| | `max_clients`, `max_clients_per_ip` | `50`, `4` | connection limits |
| | `allow_ips`, `deny_ips` | *(empty)* | comma-separated IPs/CIDR ranges |
| `[session]` | `idle_timeout_minutes` | `30` | disconnect after this long idle (never while playing/downloading) |
| | `max_session_hours` | `12` | hard session limit |
| `[display]` | `color_mode` | `truecolor` | `truecolor` \| `256` \| `16` (ANSI clients; PETSCII always uses the C64 palette) |
| `[browse]` | `auto_list_at` | `8` | jump straight to the song list once a drill-down leaves this many songs or fewer |
| | `bucket_at` | `40` | lists longer than this get an A-Z/decade step first |
| `[musicbrainz]` | `enabled` | `true` | look up songs missing details; needs internet, never overwrites existing tags |
| | `min_score` | `90` | minimum MusicBrainz match confidence (0-100) to accept a result |
| `[convert]` | `ffmpeg_path` | *(empty = auto-detect)* | see [ffmpeg](#ffmpeg) above |
| | `bitrate_kbps`, `mode`, `vbr_quality`, `speed_level` | `64`, `vbr`, `9`, `7` | every download is ~64 kbps LAME VBR in LAME's fast mode |
| | `reuse_vbr_mp3` | `true` | a source file that's already a low-bitrate VBR MP3 is sent as-is, no re-encode |
| | `max_jobs` | `2` | simultaneous conversions |
| `[zmodem]` | `block_size`, `window_kb` | `1024`, `32` | ZMODEM sub-packet/window size - rarely needs changing |
| | `inject_progress` | `true` | in-band top-row progress bar between ZMODEM windows (off automatically if your terminal objects) |
| `[anmusic]` | `enabled` | `true` | the monotone ANSI-music player |
| | `introducer` | `syncterm` | `syncterm` \| `ansi` \| `banana` - which ANSI-music escape sequence your terminal expects |
| | `voices` | `4` | how many frequencies are interleaved per frame (more = fuller but more "warbly") |
| | `note_ms` | `14` | length of one note in ms - adjust if music drifts out of sync with your terminal |
| `[paths]` | `database`, `cache` | `teltunes.db`, `cache` | SQLite database and converted-MP3/analysed-music cache |

---

## Running it for real

Telnet is **unencrypted**. This is meant for a home network or a retro-BBS-style public
door, not for anything sensitive.

A minimal systemd unit:

```ini
[Unit]
Description=TelTunes
After=network.target

[Service]
WorkingDirectory=/opt/TelTunes
ExecStart=/usr/bin/python3 /opt/TelTunes/tt_server.py
Restart=on-failure
User=teltunes

[Install]
WantedBy=multi-user.target
```

Back up `teltunes.db` (SQLite: every song's tags, guesses and MusicBrainz results) if you
care about not re-doing the MusicBrainz lookups.

---

## How it works

| File | Role |
| --- | --- |
| `tt_server.py` | entry point: shared state, background workers, the telnet accept loop |
| `tt_session.py` | per-connection telnet I/O: negotiation (NAWS, TTYPE), key parsing, ZMODEM hand-over |
| `tt_screens.py` | every screen: home/search, sorted browsing, song details + inline player, download |
| `tt_render.py` | character grid + presenter; ANSI and PETSCII encoders that send only changed cells |
| `tt_zmodem.py` | ZMODEM **sender** (the download direction) - pure protocol, no sockets, unit-tested against an independent receiver |
| `tt_media.py` | ffmpeg discovery and the 64 kbps MP3 conversion behind every download |
| `tt_anmusic.py` | the monotone ANSI-music analyser/player (arpeggiated "chords") |
| `tt_library.py` | incremental folder scanner: mutagen+ffmpeg tag reading, path-guessing |
| `tt_musicbrainz.py` | rate-limited MusicBrainz lookup, fills blanks only |
| `tt_db.py` | SQLite schema, browse facets, MusicBrainz bookkeeping |
| `tt_config.py` | flexible INI config loader with built-in defaults |

---

## Tests

```sh
python3 tests/test_zmodem_sender.py
```

Loopback-tests the ZMODEM **sender** (the new, download-direction code this project adds)
against an independently-written ZMODEM **receiver** (`tests/zm_receiver.py`, copied
unchanged from TelChatter): CRC-16 and CRC-32 transfers, ESCCTL negotiation, a corrupted
block forcing a ZRPOS retransmit, in-band progress-bar injection between windows (including
a "fussy" terminal that NAKs it, and the sender switching the bar off by itself), edge-case
file sizes (0 bytes through just past one window), 5x-CAN cancellation, and ZRQINIT
repetition while the terminal stays silent. Every transfer is checked **byte-exact**.

## Status

The ZMODEM sender is tested against an independent receiver as above and its CRC/header
framing matches known real `sz`/`rz` frames byte for byte; it has not yet been tried
against a real hardware terminal. If a download misbehaves, `[logging] raw_enabled` turns
on a plain-text log of the exact bytes sent and received (see TelChatter's own README for
the format this follows).

---

## License

Copyright (C) 2026 ClearAct290

TelTunes is free software: you can redistribute it and/or modify it under the terms of the
**GNU General Public License v3.0** (or, at your option, any later version). See
[`LICENSE`](LICENSE). It comes with ABSOLUTELY NO WARRANTY.

Built on rendering, telnet and ZMODEM code originally written for TelChatter and TelTube
(same author, GPL-3.0-or-later).
