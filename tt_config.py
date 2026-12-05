# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""TelTunes - config (tt_config.ini).

Same "flexible config" idea as TelChatter / TelTube: every key has a built-in default,
``cfg.section_key`` attribute access (the first "_" splits section from key), and the
file is written next to the program on first run. Relative paths in [paths] resolve
against the folder that holds the config file, not the shell's working directory.
"""
import configparser
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_INI = r"""; TelTunes configuration.  Missing keys fall back to these defaults.
; Restart the server after editing this file.  (Delete a line to get its default.)

[library]
; >>> WHERE YOUR MUSIC LIVES <<<   Every sub-folder below it is scanned too.
music_dir = E:\MUSIC
; file types that count as songs (WMA, MP3, FLAC, M4A, OGG ... anything ffmpeg can read)
extensions = mp3, wma, flac, m4a, aac, ogg, oga, opus, wav, wv, ape, mp2, mka, aif, aiff, mpc, tta, dsf
; minutes between automatic re-scans while the server runs (0 = scan only at start-up)
rescan_minutes = 30
; when a file has no tags, guess artist/album/title from "Artist\Album\01 - Title.mp3"
guess_from_path = true

[server]
host = 0.0.0.0
port = 2323
; shown in the title bar
name = TelTunes
max_clients = 50
max_clients_per_ip = 4
; comma separated IPs / CIDR ranges. Empty allow_ips = everybody allowed.
allow_ips =
deny_ips =
; used until the client reports its window size (telnet NAWS)
default_cols = 80
default_rows = 24
; PETSCII (Commodore) clients always use this fixed size
commodore_cols = 40
commodore_rows = 25
; seconds to wait for telnet option negotiation before the first screen
negotiate_wait = 0.3

[session]
; minutes without a key press before disconnecting (never counted while a song plays
; or a download runs)
idle_timeout_minutes = 30
max_session_hours = 12

[display]
; truecolor | 256 | 16   (ANSI clients only; PETSCII always uses the C64 palette)
color_mode = truecolor
; per-client bytes/second budgets for screen updates
rate_limit_bytes = 400000
commodore_rate_limit_bytes = 4500
delta_gap_merge = 3
full_refresh_seconds = 20.0

[browse]
; jump straight to the song list once a drill-down leaves this many songs or fewer
auto_list_at = 8
; lists with more values than this get an A-Z (or decade) step first
bucket_at = 40
; desc = newest year first, asc = oldest first
year_order = desc
; sort "The Beatles" under B
ignore_articles = true

[musicbrainz]
; look up songs that are missing details (artist, album, year, genre ...) and keep the
; answers in the SQL database. Needs internet; never overwrites tags a file already has.
enabled = true
; MusicBrainz asks every program to identify itself - put your own contact here
user_agent = TelTunes/1.0 ( https://github.com/ClearAct290/TelTunes )
; minimum MusicBrainz match score (0-100) to accept a result
min_score = 90
; seconds between requests (MusicBrainz allows 1 per second)
rate_seconds = 1.1
; hours before a lookup that failed (no internet) is tried again
retry_hours = 12
timeout_seconds = 15
; when a recording has no genre tags, ask for the artist's genres instead
genre_from_artist = true

[convert]
; ffmpeg used for downloads and ANSI-music analysis. Empty = automatic:
;   1) ./ffmpeg/ffmpeg(.exe) or ./ffmpeg/bin/ffmpeg(.exe)  2) the copy bundled by the
;   "imageio-ffmpeg" pip package (installed by start.bat)  3) ffmpeg on PATH
ffmpeg_path =
; downloads are always MP3 at about this bitrate
bitrate_kbps = 64
; vbr = LAME variable bitrate | abr = average bitrate | cbr
mode = vbr
; LAME VBR quality 0 (best) .. 9 (smallest). 9 averages roughly 64-65 kbps.
vbr_quality = 9
; LAME speed/quality trade-off 0 (slow, best) .. 9 (fastest). 7 is LAME's "fast mode".
speed_level = 7
sample_rate = 44100
; 0 = keep the source's channels, 1 = force mono, 2 = force stereo
channels = 0
; an .mp3 that is already VBR and near the target bitrate is sent as-is (no re-encode)
reuse_vbr_mp3 = true
; at most this many conversions at once (the rest wait their turn)
max_jobs = 2
timeout_seconds = 900

[zmodem]
; ZMODEM download (server -> your terminal). Nothing here usually needs changing.
; sub-packet size in bytes
block_size = 1024
; the sender stops after this many KB and waits for the terminal's ZACK: that is what
; gives the progress bar a safe moment to be updated. 32 = good for any link.
window_kb = 32
; use CRC-32 when the terminal supports it
crc32 = true
; send every control character escaped (ESCCTL). Leave off unless a link eats control
; bytes; SyncTERM prefers it off. (A terminal that asks for it gets it anyway.)
escape_ctrl = false
; also print "rz" + CR before the first ZRQINIT (only for terminals that need it)
rz_prefix = false
; seconds to wait for your terminal's save-location dialog before giving up
start_timeout_seconds = 300
stall_timeout_seconds = 60
; update the top-row progress bar in-band, between ZMODEM windows (terminals that draw
; their own transfer window just ignore it). If a terminal ever answers an update with a
; ZNAK/retransmit, updates switch themselves off for the rest of that transfer.
inject_progress = true
; send the file name as plain ASCII (accents removed) - safest for old terminals
ascii_filenames = true

[anmusic]
; monotone ANSI-music player (SyncTERM style)
enabled = true
; syncterm = ESC[| ... ^N   | ansi = ESC[=2M ESC[M ... ^N   | banana = ESC[N ... ^N
introducer = syncterm
; background = the terminal buffers notes (UI stays responsive) | foreground = terminal blocks per chunk
mode = background
; how many frequencies are interleaved. Every note lasts note_ms, so 4 voices = each voice
; sounds ~18 times a second. More voices = fuller but more "warbly".
voices = 4
; length of one note in ms. SyncTERM at tempo 255 / length 64 plays 14 ms (integer maths).
; If songs drift out of sync with the progress bar on your terminal, adjust this.
note_ms = 14
; seconds of music per transmitted chunk, and how far ahead of real time chunks are sent
chunk_seconds = 0.3
lookahead_seconds = 0.6
; never let one music string exceed this many bytes (terminal buffers are small)
max_chunk_bytes = 240
; shift every note by this many semitones (if your terminal's note table is offset)
transpose = 0
; ignore frequencies more than this many dB quieter than the loudest one in a frame
rel_db = 24
; frames quieter than this (dBFS) are played as silence
silence_db = -60
; a = perceptual (A-weighted) loudness, none = raw magnitude
weighting = a
; drop octave/fifth overtones that are clearly weaker than the note below them
suppress_harmonics = true
; keep a note that sounded in the previous frame if it is almost as loud as a new one
stickiness = 0.25
; seconds jumped by LEFT / RIGHT in the player
seek_seconds = 10
; keep analysed songs in the cache folder
cache = true

[paths]
database = teltunes.db
cache = cache

[logging]
level = INFO
file =
; plain-text log of raw client bytes (telnet negotiation, keys, ZMODEM frames) - for debugging
raw_enabled = false
raw_file = raw_data.log
raw_max_dump_bytes = 256
"""


class Config:
    def __init__(self, path=None):
        self.path = os.path.abspath(path or os.path.join(BASE_DIR, "tt_config.ini"))
        self.base = os.path.dirname(self.path)
        self.overrides = {}
        self._cp = configparser.ConfigParser(inline_comment_prefixes=(";",), interpolation=None)
        self._cp.read_string(DEFAULT_INI)
        if os.path.exists(self.path):
            self._cp.read(self.path, encoding="utf-8")
        else:
            try:
                with open(self.path, "w", encoding="utf-8") as f:
                    f.write(DEFAULT_INI)
                print(f"Wrote default config to {self.path}")
            except OSError:
                pass

    def set(self, name, value):
        """Command-line overrides (e.g. --music-dir) win over the file."""
        self.overrides[name] = value

    def __getattr__(self, name):
        if name.startswith("_") or "_" not in name or name == "overrides":
            raise AttributeError(name)
        if name in self.__dict__.get("overrides", {}):
            return self.overrides[name]
        section, key = name.split("_", 1)
        if not self._cp.has_option(section, key):
            raise AttributeError(name)
        raw = self._cp.get(section, key).strip()
        if section == "paths" or (section == "logging" and key in ("file", "raw_file")):
            return raw if (not raw or os.path.isabs(raw)) else os.path.join(self.base, raw)
        low = raw.lower()
        if low in ("true", "yes", "on"):
            return True
        if low in ("false", "no", "off"):
            return False
        try:
            return int(raw)
        except ValueError:
            pass
        try:
            return float(raw)
        except ValueError:
            return raw

    def get_list(self, name):
        return [x.strip().lower().lstrip(".") for x in str(getattr(self, name)).split(",") if x.strip()]
