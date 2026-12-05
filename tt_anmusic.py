# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
TelTunes - the monotone ANSI-music player.

A text terminal such as SyncTERM can only play ONE note at a time ("ANSI music", a subset
of IBM BASIC's PLAY statement - see CTerm's own cterm.txt, which documents the standard-
compliant ``CSI |`` introducer this module uses by default). To sound polyphonic anyway,
this uses the old arpeggio trick: the song is analysed in short frames, the loudest few
frequencies of every frame are picked, and the terminal is told to play them one after
another, each for a handful of milliseconds, over and over. The ear fuses the rapid
alternation into a rough chord - the same idea chiptune "arpeggio channels" use to fake
polyphony on hardware with only one oscillator per channel.

Pipeline
  1. ffmpeg decodes the song to mono 16 kHz PCM (streamed, so long files are fine and
     memory use stays flat regardless of song length).
  2. Every ``voices * note_ms`` (default 4 * 14ms = 56 ms) one FFT frame is taken;
     spectral peaks are weighted by perceived loudness (A-weighting), mapped to the
     nearest semitone, optionally stripped of octave/fifth overtones that are just an
     artifact of a lower fundamental, and the loudest ``voices`` are kept. A note that
     already sounded in the previous frame gets a small bonus (``stickiness``) so the
     sound does not flutter needlessly between two very close candidates.
  3. The result - ``frames[F, voices]`` of terminal note numbers (255 = silence) - is
     cached to disk, so replaying or re-downloading the same song never re-analyses it.
  4. AnPlayer streams it to the client in small chunks, a little ahead of real time, as
     one SyncTERM MML string per chunk:
     ``ESC [ |  MB ML T255 L64  N45 N52 N57 N61 ...  ^N``
     (T255 L64 = CTerm's own integer math gives exactly ``note_ms`` per note at those
     settings; ``legato`` removes CTerm's normal inter-note gap so the arpeggio runs
     seamlessly).

Notes are sent as ``N<number>``: CTerm's own documentation (cterm.txt) gives the note
table as 0-71, note 0 = C in octave 0 at 65406 Hz, each entry one equal-tempered semitone
above the last. Using absolute numbers keeps pitch independent of the terminal's current
octave state, which an arpeggio that spans several octaves per frame would otherwise have
to track and re-synchronise after every string.
"""
import hashlib
import logging
import math
import os
import subprocess
import sys
import time
from collections import deque

import numpy as np

log = logging.getLogger("teltunes")
_NOWIN = {"creationflags": 0x08000000} if sys.platform == "win32" else {}

REST = 255                           # our own "no note" sentinel (never sent as N255 - see encode_frames)
BASE_HZ = 65.406                     # CTerm's documented note 0 (C, octave 0)
N_MIN, N_MAX = 0, 71                 # CTerm's own documented valid range for N###
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
SR = 16000                           # analysis sample rate
WIN = 4096                           # FFT window (0.256 s @ 16kHz: ~3.9 Hz bins, enough to separate low semitones)

# Characters CTerm's own cterm.txt lists as the ENTIRE allowed alphabet for a music
# string; anything else and the whole string (introducer included) is silently dropped.
# encode_frames() below is built to never emit outside this set.
ALLOWED_CHARS = frozenset("aAbBcCdDeEfFgGlLmMnNoOpPsStT0123456789.-+#<> ")


def note_freq(n):
    return BASE_HZ * 2.0 ** (n / 12.0)


def note_name(n):
    """Scientific-ish pitch name of terminal note number n (0 -> C0), for the UI."""
    if n is None or n == REST:
        return "--"
    return f"{NOTE_NAMES[n % 12]}{n // 12}"


def a_weight(f):
    """Amplitude gain of the A-weighting curve at frequency f (Hz), normalised to 1.0 at 1 kHz.
    Picking peaks by raw FFT magnitude over-favours low bass rumble a listener barely
    perceives; A-weighting approximates how loud a frequency actually sounds to a human ear,
    so the voices picked are the ones a listener would call "the loud part" of the mix."""
    f2 = np.asarray(f, dtype=np.float64) ** 2
    ra = (12194.0 ** 2 * f2 ** 2) / ((f2 + 20.6 ** 2) * np.sqrt((f2 + 107.7 ** 2) * (f2 + 737.9 ** 2)) * (f2 + 12194.0 ** 2))
    ref = (12194.0 ** 2 * 1e12) / ((1e6 + 20.6 ** 2) * math.sqrt((1e6 + 107.7 ** 2) * (1e6 + 737.9 ** 2)) * (1e6 + 12194.0 ** 2))
    return ra / np.maximum(ref, 1e-30)


class Cancelled(Exception):
    pass


class NoteTrack:
    """The analysed song: frames[F, voices] (uint8 note numbers, REST = silence)."""

    def __init__(self, frames, voices, note_ms, duration):
        self.frames = np.asarray(frames, dtype=np.uint8)
        self.voices = int(voices)
        self.note_ms = int(note_ms)
        self.duration = float(duration)

    @property
    def frame_s(self):
        return self.voices * self.note_ms / 1000.0

    def save(self, path):
        tmp = path + ".part.npz"
        np.savez_compressed(tmp, frames=self.frames, voices=self.voices, note_ms=self.note_ms, duration=self.duration)
        os.replace(tmp, path)

    @staticmethod
    def load(path):
        z = np.load(path)
        return NoteTrack(z["frames"], int(z["voices"]), int(z["note_ms"]), float(z["duration"]))

    def notes_at(self, t):
        i = int(t / self.frame_s)
        if 0 <= i < len(self.frames):
            return [int(x) for x in self.frames[i]]
        return []


# ================================================================== analysis
class Analyzer:
    def __init__(self, cfg):
        a = lambda k: getattr(cfg, "anmusic_" + k)
        self.voices = max(1, min(8, int(a("voices"))))
        self.note_ms = max(5, int(a("note_ms")))
        self.rel = 10.0 ** (-float(a("rel_db")) / 20.0)
        self.silence_db = float(a("silence_db"))
        self.harm = bool(a("suppress_harmonics"))
        self.stick = float(a("stickiness"))
        self.hop = max(1, int(round(SR * self.voices * self.note_ms / 1000.0)))
        self.window = np.hanning(WIN).astype(np.float32)
        freqs = np.fft.rfftfreq(WIN, 1.0 / SR)
        self.binw = freqs[1]
        self.kmin = max(1, int(math.ceil(note_freq(N_MIN) * 0.9 / self.binw)))
        self.kmax = int(min(len(freqs) - 2, math.floor(min(SR / 2 - 1, note_freq(N_MAX) * 1.1) / self.binw)))
        self.weight = (a_weight(freqs).astype(np.float32) if str(a("weighting")).lower() == "a"
                       else np.ones(len(freqs), np.float32))
        self.prev = np.zeros(N_MAX + 1, bool)

    def key(self):
        return (f"{self.voices}|{self.note_ms}|{self.rel:.4f}|{self.silence_db}|{int(self.harm)}|{self.stick}|"
                f"{self.weight[10]:.3f}|v4")

    # ------------------------------------------------------------ frame batch -> notes
    def analyse_batch(self, wins):
        """wins: float32 (B, WIN) windows centred on each frame -> uint8 (B, voices)."""
        B = wins.shape[0]
        mid_lo, mid_hi = WIN // 2 - self.hop // 2, WIN // 2 + self.hop // 2
        rms = np.sqrt((wins[:, mid_lo:mid_hi] ** 2).mean(axis=1) + 1e-20)
        loud_db = 20.0 * np.log10(rms)
        spec = np.fft.rfft(wins * self.window, axis=1)
        amp = (np.abs(spec) * (4.0 / WIN)).astype(np.float32) * self.weight
        left, mid, right = amp[:, :-2], amp[:, 1:-1], amp[:, 2:]
        band = np.zeros(mid.shape, bool)
        band[:, self.kmin - 1:self.kmax] = True
        top = (mid * band).max(axis=1)
        is_peak = (mid > left) & (mid >= right) & band & (mid > (top * self.rel)[:, None]) & (mid > 1e-7)
        fi, ki = np.nonzero(is_peak)
        S = np.zeros((B, N_MAX + 1), np.float32)
        if fi.size:
            a = np.log(left[fi, ki] + 1e-12)
            b = np.log(mid[fi, ki] + 1e-12)
            c = np.log(right[fi, ki] + 1e-12)
            den = a - 2 * b + c
            delta = np.where(np.abs(den) > 1e-9, 0.5 * (a - c) / np.where(den == 0, 1, den), 0.0)
            freq = (ki + 1 + np.clip(delta, -1, 1)) * self.binw
            n = np.rint(12.0 * np.log2(np.maximum(freq, 1e-6) / BASE_HZ)).astype(np.int32)
            ok = (n >= N_MIN) & (n <= N_MAX)
            n = np.clip(n, N_MIN, N_MAX)
            np.maximum.at(S, (fi[ok], n[ok]), mid[fi[ok], ki[ok]])
        if self.harm:
            S0 = S.copy()
            kill = np.zeros(S.shape, bool)
            for h in (12, 19, 24, 28, 31):                 # 2nd .. 6th harmonic of a note h semitones below
                lower, upper = S0[:, :-h], S0[:, h:]
                kill[:, h:] |= (upper > 0) & (upper < 0.7 * lower)
            S[kill] = 0.0
        out = np.full((B, self.voices), REST, np.uint8)
        prev = self.prev
        V = self.voices
        for i in range(B):
            if loud_db[i] < self.silence_db:
                prev = np.zeros_like(prev)
                continue
            s = S[i]
            if not s.any():
                prev = np.zeros_like(prev)
                continue
            s = np.where(prev, s * (1.0 + self.stick), s)
            nz = np.nonzero(s > 0)[0]
            if nz.size > V:
                nz = nz[np.argpartition(s[nz], -V)[-V:]]
            nz = np.sort(nz)
            for j in range(V):                             # cycle the notes through all slots
                out[i, j] = nz[j % nz.size]
            prev = np.zeros_like(prev)
            prev[nz] = True
        self.prev = prev
        return out


def decode_pcm(ffmpeg, path, cancel=None, start=0.0):
    """Generator of float32 mono 16 kHz blocks from ffmpeg (about 2 s each)."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", path, "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, **_NOWIN)
    try:
        block = SR * 2 * 2
        carry = b""
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            data = proc.stdout.read(block)
            if not data:
                break
            data = carry + data
            if len(data) % 2:
                carry, data = data[-1:], data[:-1]
            else:
                carry = b""
            if data:
                yield np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
        rc = proc.wait()
        if rc not in (0, None):
            raise RuntimeError("ffmpeg could not decode this file")
    finally:
        if proc.poll() is None:
            proc.kill()


def analyse_file(ffmpeg, path, cfg, duration=None, progress=None, cancel=None):
    """Decode + analyse a whole song -> NoteTrack. progress(pct) and cancel (Event) are optional."""
    an = Analyzer(cfg)
    hop = an.hop
    lead = WIN // 2 - hop // 2
    buf = np.zeros(lead, np.float32)
    base = 0                                   # absolute sample index at which buf[0] now sits
    nframes = 0
    rows = []
    total = 0
    t0 = time.monotonic()

    def drain():
        nonlocal buf, base, nframes
        starts = []
        while True:
            start = nframes * hop - base
            if start + WIN > len(buf):
                break
            starts.append(start)
            nframes += 1
            if len(starts) >= 192:
                rows.append(an.analyse_batch(np.stack([buf[s:s + WIN] for s in starts])))
                starts = []
        if starts:
            rows.append(an.analyse_batch(np.stack([buf[s:s + WIN] for s in starts])))
        cut = nframes * hop - base
        if cut > 0:
            buf = buf[cut:]
            base += cut

    for pcm in decode_pcm(ffmpeg, path, cancel):
        buf = np.concatenate([buf, pcm])
        total += len(pcm)
        drain()
        if progress and duration:
            progress(min(99.0, total / SR * 100.0 / duration))
    need = int(math.ceil(total / hop))
    buf = np.concatenate([buf, np.zeros(WIN + hop, np.float32)])
    drain()
    frames = np.concatenate(rows)[:max(1, need)] if rows else np.full((1, an.voices), REST, np.uint8)
    dur = total / SR
    log.info("analysed %s: %.0fs of audio -> %d frames in %.1fs", os.path.basename(path), dur,
              len(frames), time.monotonic() - t0)
    if progress:
        progress(100.0)
    return NoteTrack(frames, an.voices, an.note_ms, dur)


def track_cache_path(cfg, song):
    raw = f"{song['path']}|{song['size']}|{song['mtime']}|{Analyzer(cfg).key()}"
    d = os.path.join(str(cfg.paths_cache), "anmusic")
    return os.path.join(d, hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest() + ".npz")


def get_track(ffmpeg, cfg, song, progress=None, cancel=None):
    """Cached analysis of a library song (blocking; run it in a thread)."""
    path = track_cache_path(cfg, song)
    if cfg.anmusic_cache and os.path.isfile(path):
        try:
            tr = NoteTrack.load(path)
            if progress:
                progress(100.0)
            return tr
        except Exception:
            pass
    tr = analyse_file(ffmpeg, song["path"], cfg, song.get("duration"), progress, cancel)
    if cfg.anmusic_cache:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tr.save(path)
        except OSError as e:
            log.warning("could not cache analysis: %s", e)
    return tr


# ================================================================== encoding for the terminal
# CTerm's own documented introducers: CSI | is the "standard compliant" one and always
# works; CSI N (BananaCom's) and CSI M (needs CSI =2M first - the historical DL conflict)
# are offered for terminals/emulators that only recognise the older forms.
INTRO = {
    "syncterm": b"\x1b[|",             # CSI |   : CTerm's own standard-compliant introducer
    "ansi": b"\x1b[M",                 # CSI M   : needs ESC[=2M first (see SETUP) - the historical form
    "banana": b"\x1b[N",               # CSI N   : BananaCom's disambiguated form
}
SETUP = {"syncterm": b"", "ansi": b"\x1b[=2M", "banana": b"\x1b[=1M"}
TERMINATOR = b"\x0e"                   # ^N (SO) ends a music string (CTerm docs; also BASIC convention)


def encode_frames(frames, voices, cfg):
    """frames: uint8 (n, voices) -> bytes of one complete music string (introducer ... ^N).
    Every character emitted is a member of ALLOWED_CHARS (CTerm's documented alphabet) -
    a single character outside it drops the WHOLE string per spec, so REST is encoded as
    the rest character 'P', never as a literal 'N255' (255 is out of CTerm's valid 0-71
    range and would itself be silently ignored, wasting the slot rather than resting it)."""
    intro = INTRO.get(str(cfg.anmusic_introducer).lower(), INTRO["syncterm"])
    shift = int(cfg.anmusic_transpose)
    fore = str(cfg.anmusic_mode).lower() == "foreground"
    parts = ["MF" if fore else "MB", "ML", "T255", "L64"]
    for row in frames:
        for n in row:
            if n == REST:
                parts.append("P")
            else:
                parts.append("N%d" % max(N_MIN, min(N_MAX, int(n) + shift)))
    body = "".join(parts)
    assert all(c in ALLOWED_CHARS for c in body), "internal error: MML string left CTerm's allowed alphabet"
    return intro + body.encode("ascii") + TERMINATOR


def frames_per_chunk(cfg, voices):
    frame_s = voices * int(cfg.anmusic_note_ms) / 1000.0
    n = max(1, int(round(float(cfg.anmusic_chunk_seconds) / frame_s)))
    per_frame = voices * 4                                 # "N45" (up to 4 bytes) per note, worst case
    room = max(1, (int(cfg.anmusic_max_chunk_bytes) - 24) // per_frame)
    return max(1, min(n, room))


class AnPlayer:
    """Streams a NoteTrack to one client in real time.

    The terminal queues what it is sent and plays it at its own pace, so the server keeps a
    model of that queue: every chunk gets a [wall_start, wall_end) slot, chunks are sent
    whenever less than ``lookahead_seconds`` of music is queued, and ``position()`` is the
    song position of whatever is playing right now. Pause simply stops sending (whatever was
    already queued, up to ``lookahead_seconds``, still plays out - CTerm has no "stop now"
    for music already queued); seek moves the send position with the same small delay."""

    def __init__(self, track, cfg, send, clock=time.monotonic):
        self.track, self.cfg, self.send, self.clock = track, cfg, send, clock
        self.lookahead = float(cfg.anmusic_lookahead_seconds)
        self.per_chunk = frames_per_chunk(cfg, track.voices)
        self.next_frame = 0
        self.queue = deque()               # (wall_start, wall_end, frame_start, nframes)
        self.term_end = 0.0                # wall time at which everything sent so far finishes playing
        self.paused = False
        self.started = False
        self.ended = False
        self.bytes_sent = 0
        self.chunks_sent = 0
        self.setup_sent = False

    # ---------------------------------------------------------------- control
    def start(self, pos=0.0):
        self.next_frame = max(0, int(pos / self.track.frame_s))
        self.started = True
        self.paused = False
        self.ended = False

    def pause(self):
        self.paused = True

    def resume(self):
        if self.started:
            self.paused = False

    def toggle(self):
        if self.paused:
            self.resume()
        else:
            self.pause()

    def seek_to(self, t):
        t = max(0.0, min(float(t), max(0.0, self.track.duration - 0.2)))
        self.next_frame = int(t / self.track.frame_s)
        self.ended = False
        # drop anything already queued at the old position so position() reflects the seek at once
        self.queue.clear()
        self.term_end = self.clock()

    def seek_by(self, dt):
        self.seek_to(self.position() + dt)

    # ---------------------------------------------------------------- pacing
    def backlog(self):
        return max(0.0, self.term_end - self.clock())

    def tick(self):
        """Send as many chunks as the lookahead allows. Returns the number of bytes written."""
        if not self.started or self.paused:
            self._prune()
            return 0
        written = 0
        now = self.clock()
        total = len(self.track.frames)
        while self.next_frame < total and self.backlog() < self.lookahead:
            i0 = self.next_frame
            i1 = min(total, i0 + self.per_chunk)
            data = encode_frames(self.track.frames[i0:i1], self.track.voices, self.cfg)
            if not self.setup_sent:
                data = SETUP.get(str(self.cfg.anmusic_introducer).lower(), b"") + data
                self.setup_sent = True
            self.send(data)
            dur = (i1 - i0) * self.track.frame_s
            start = max(self.term_end, now)
            self.queue.append((start, start + dur, i0, i1 - i0))
            self.term_end = start + dur
            self.next_frame = i1
            written += len(data)
            self.bytes_sent += len(data)
            self.chunks_sent += 1
        if self.next_frame >= total and self.backlog() <= 0 and not self.ended:
            self.ended = True
        self._prune()
        return written

    def _prune(self):
        now = self.clock()
        while self.queue and self.queue[0][1] <= now:
            self.queue.popleft()

    # ---------------------------------------------------------------- what is audible now
    def position(self):
        now = self.clock()
        for ws, we, f0, nf in self.queue:
            if ws <= now < we:
                return f0 * self.track.frame_s + (now - ws)
            if now < ws:
                return f0 * self.track.frame_s
        return self.next_frame * self.track.frame_s

    def current_notes(self):
        return self.track.notes_at(self.position())
