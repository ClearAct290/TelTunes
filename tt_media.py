# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
TelTunes - ffmpeg discovery and the 64 kbps MP3 conversion behind every download.

ffmpeg is looked for (in this order): [convert] ffmpeg_path, ``./ffmpeg/ffmpeg(.exe)``,
``./ffmpeg/bin/ffmpeg(.exe)``, the binary shipped inside the ``imageio-ffmpeg`` pip package
(installed by start.bat - that is what "ffmpeg included in the codebase" means on a fresh
Windows PC with nothing else installed), and finally ``ffmpeg`` on PATH.
``tools/get_ffmpeg.py`` downloads a standalone Windows build into ``./ffmpeg`` if you'd
rather have a local copy than rely on the pip package.

Conversion rules (from the spec):
  * every download is converted to MP3, ~64 kbps, LAME VBR, in LAME's *fast mode*
    (``-compression_level 7`` is ffmpeg's name for LAME's ``-q 7`` speed/quality trade-off -
    not to be confused with the VBR quality knob, ``-q:a``, which is a separate setting);
  * unless the song was **already converted and is VBR**: a finished conversion is kept in
    the cache folder and re-used on a later request for the same song+settings, and a
    source file that already is a low-bitrate VBR MP3 is sent completely untouched
    ([convert] reuse_vbr_mp3) rather than wastefully re-encoded;
  * the downloaded file name stays the original file's name, only the extension becomes
    .mp3 (tt_media.download_name).
"""
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata

log = logging.getLogger("teltunes")

_NOWIN = {"creationflags": 0x08000000} if sys.platform == "win32" else {}      # CREATE_NO_WINDOW
EXE = ".exe" if sys.platform == "win32" else ""


def _works(path):
    try:
        p = subprocess.run([path, "-hide_banner", "-version"], capture_output=True, timeout=20, **_NOWIN)
        return p.returncode == 0 and b"ffmpeg" in p.stdout.lower()
    except (OSError, subprocess.SubprocessError):
        return False


def find_ffmpeg(cfg):
    """-> (path, how) if a working ffmpeg was found, or (None, a message listing what was tried)."""
    base = cfg.base
    tried = []
    configured = str(cfg.convert_ffmpeg_path).strip()
    cands = []
    if configured:
        cands.append((configured if os.path.isabs(configured) else os.path.join(base, configured), "config"))
        w = shutil.which(configured)
        if w:
            cands.append((w, "config (PATH)"))
    cands += [(os.path.join(base, "ffmpeg", "ffmpeg" + EXE), "./ffmpeg folder"),
              (os.path.join(base, "ffmpeg", "bin", "ffmpeg" + EXE), "./ffmpeg/bin folder")]
    try:
        import imageio_ffmpeg
        cands.append((imageio_ffmpeg.get_ffmpeg_exe(), "imageio-ffmpeg package"))
    except Exception:
        pass
    w = shutil.which("ffmpeg")
    if w:
        cands.append((w, "PATH"))
    for path, how in cands:
        tried.append(f"{path} ({how})")
        if os.path.isfile(path) and _works(path):
            return path, how
    return None, "tried: " + ("; ".join(tried) if tried else "(nothing found to try)")


def has_encoder(ffmpeg, name="libmp3lame"):
    try:
        p = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, timeout=20, **_NOWIN)
        return name.encode() in p.stdout
    except (OSError, subprocess.SubprocessError):
        return False


_BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def download_name(song, ascii_only=True):
    """Original file name with the extension replaced by .mp3 (accents folded when ascii_only,
    since some older telnet terminals and ZMODEM save dialogs mishandle non-ASCII names)."""
    stem = os.path.splitext(os.path.basename(song["path"]))[0]
    if ascii_only:
        stem = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode("ascii")
    stem = _BAD_NAME.sub("_", stem).strip(" .") or "song"
    return stem[:120] + ".mp3"


class Cancelled(Exception):
    pass


class ConvertError(Exception):
    pass


class Converter:
    """Converts/caches/reuses the MP3 that gets ZMODEM'd to the client. One Converter is
    shared by the whole server; a per-song lock means two listeners asking for the same
    song at once share one conversion rather than racing two ffmpeg processes."""

    def __init__(self, cfg, ffmpeg, cache_dir):
        self.cfg, self.ffmpeg = cfg, ffmpeg
        self.dir = os.path.join(cache_dir, "mp3")
        os.makedirs(self.dir, exist_ok=True)
        self._sem = threading.BoundedSemaphore(max(1, int(cfg.convert_max_jobs)))
        self._locks = {}
        self._glock = threading.Lock()

    # ---------------------------------------------------------------- decisions
    def settings_key(self):
        c = self.cfg
        return "|".join(str(x) for x in (c.convert_bitrate_kbps, c.convert_mode, c.convert_vbr_quality,
                                         c.convert_speed_level, c.convert_sample_rate, c.convert_channels))

    def cache_key(self, song):
        raw = f"{song['path']}|{song['size']}|{song['mtime']}|{self.settings_key()}"
        return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()

    def cache_path(self, song):
        return os.path.join(self.dir, self.cache_key(song) + ".mp3")

    def reusable_source(self, song):
        """True when the file itself already is a low-bitrate VBR MP3 - nothing to convert,
        the spec's "unless already converted and in VBR" case."""
        if not self.cfg.convert_reuse_vbr_mp3 or (song.get("ext") or "").lower() != "mp3":
            return False
        br = song.get("bitrate") or 0
        target = float(self.cfg.convert_bitrate_kbps)
        return bool(song.get("vbr")) and 0 < br <= target * 1.25

    def plan(self, song):
        """-> 'source' | 'cached' | 'convert' (what a download will have to do right now) -
        used by the UI to decide whether to show a conversion spinner at all."""
        if self.reusable_source(song):
            return "source"
        if os.path.isfile(self.cache_path(song)):
            return "cached"
        return "convert"

    # ---------------------------------------------------------------- the ffmpeg command
    def command(self, src, dst):
        c = self.cfg
        mode = str(c.convert_mode).lower()
        br = int(c.convert_bitrate_kbps)
        cmd = [self.ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", src,
               "-vn", "-map", "0:a:0", "-map_metadata", "0", "-c:a", "libmp3lame"]
        if mode == "vbr":
            cmd += ["-q:a", str(max(0, min(9, int(c.convert_vbr_quality))))]
        elif mode == "abr":
            cmd += ["-abr", "1", "-b:a", f"{br}k"]
        else:
            cmd += ["-b:a", f"{br}k"]
        cmd += ["-compression_level", str(max(0, min(9, int(c.convert_speed_level)))),
                "-ar", str(int(c.convert_sample_rate))]
        if int(c.convert_channels) in (1, 2):
            cmd += ["-ac", str(int(c.convert_channels))]
        cmd += ["-id3v2_version", "3", "-write_xing", "1", "-f", "mp3", "-progress", "pipe:1", "-nostats", dst]
        return cmd

    # ---------------------------------------------------------------- converting
    def prepare(self, song, progress=None, cancel=None):
        """Blocking - run it in a thread. -> (path_to_mp3, how) with how in
        'source' | 'cached' | 'converted'. progress(pct 0..100) is called while ffmpeg runs;
        `cancel` is a threading.Event the caller can set to abort (e.g. the listener left)."""
        if self.reusable_source(song):
            return song["path"], "source"
        key = self.cache_key(song)
        dst = os.path.join(self.dir, key + ".mp3")
        with self._glock:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:                                              # two users asking for one song: convert once
            if os.path.isfile(dst):
                os.utime(dst, None)
                if progress:
                    progress(100.0)
                return dst, "cached"
            with self._sem:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                self._run(song, dst, progress, cancel)
        return dst, "converted"

    def _run(self, song, dst, progress, cancel):
        tmp = dst + ".part"
        cmd = self.command(song["path"], tmp)
        log.info("converting %s", song.get("rel") or song["path"])
        t0 = time.monotonic()
        dur = float(song.get("duration") or 0)
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **_NOWIN)
        except OSError as e:
            raise ConvertError(f"could not start ffmpeg: {e}")
        tail = []
        killer = None
        if cancel is not None:
            def watch():
                while proc.poll() is None:
                    if cancel.wait(0.1):
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        return
            killer = threading.Thread(target=watch, daemon=True)
            killer.start()
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                    try:
                        sec = int(line.split("=", 1)[1]) / 1e6
                    except ValueError:
                        continue
                    if progress and dur > 0:
                        progress(max(0.0, min(99.0, sec * 100.0 / dur)))
                elif "=" not in line and line:
                    tail.append(line)
                    del tail[:-12]
            rc = proc.wait(timeout=float(self.cfg.convert_timeout_seconds))
        except subprocess.TimeoutExpired:
            proc.kill()
            self._rm(tmp)
            raise ConvertError("conversion timed out")
        finally:
            if proc.poll() is None:
                proc.kill()
        if cancel is not None and cancel.is_set():
            self._rm(tmp)
            raise Cancelled()
        if rc != 0 or not os.path.isfile(tmp) or os.path.getsize(tmp) < 128:
            self._rm(tmp)
            raise ConvertError("ffmpeg failed: " + (" | ".join(tail[-3:]) or f"exit code {rc}"))
        os.replace(tmp, dst)
        if progress:
            progress(100.0)
        log.info("converted in %.1fs -> %d bytes", time.monotonic() - t0, os.path.getsize(dst))

    @staticmethod
    def _rm(p):
        try:
            os.remove(p)
        except OSError:
            pass

    # ---------------------------------------------------------------- housekeeping
    def cache_bytes(self):
        total = 0
        try:
            for fn in os.listdir(self.dir):
                try:
                    total += os.path.getsize(os.path.join(self.dir, fn))
                except OSError:
                    pass
        except OSError:
            pass
        return total
