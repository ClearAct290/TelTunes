# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
TelTunes - music library scanner.

Walks [library] music_dir (every sub-folder), reads each file's tags and stores one row per
song in the SQL database. Re-scans are incremental: a file whose size and modified time are
unchanged is not read again; files that disappeared are removed (but never when the music
folder itself is unreachable, e.g. an unplugged drive).

Tags come from `mutagen` when it is installed (fast: MP3/ID3, WMA/ASF, FLAC, M4A, OGG ...).
Anything mutagen cannot read - or everything, when mutagen is missing - is read through
ffmpeg instead, so WMA and odd formats always work.
Blank artist / album / title are guessed from the path ("Artist\\Album\\01 - Title.mp3"); the
guesses are remembered in ``guessed`` so the UI and MusicBrainz know they are guesses.
"""
import logging
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from tt_db import missing_details

log = logging.getLogger("teltunes")

_NOWIN = {"creationflags": 0x08000000} if sys.platform == "win32" else {}      # CREATE_NO_WINDOW
_YEAR_RE = re.compile(r"(?<!\d)(1[0-9]{3}|20[0-9]{2})(?!\d)")
_NUM_RE = re.compile(r"\d+")
_ID3_NUM_GENRE = re.compile(r"^\((\d{1,3})\)\s*(.*)$")


def _first_int(v):
    m = _NUM_RE.search(str(v or ""))
    return int(m.group()) if m else None


def _year_of(v):
    m = _YEAR_RE.search(str(v or ""))
    return int(m.group(1)) if m else None


def _clean(s):
    if s is None:
        return None
    s = str(s).replace("\x00", " ").strip()
    return s or None


def _genre(s):
    s = _clean(s)
    if not s:
        return None
    m = _ID3_NUM_GENRE.match(s)
    if m:
        if m.group(2):
            return m.group(2).strip()
        try:
            from mutagen.id3 import GENRES
            return GENRES[int(m.group(1))]
        except Exception:
            return None
    return s


# --------------------------------------------------------------------------- tag readers
_KEYS = {
    "title": ("title", "Title", "TITLE", "\xa9nam"),
    "artist": ("artist", "Author", "WM/Author", "ARTIST", "\xa9ART"),
    "album": ("album", "WM/AlbumTitle", "ALBUM", "\xa9alb"),
    "album_artist": ("albumartist", "album_artist", "WM/AlbumArtist", "ALBUMARTIST", "aART"),
    "date": ("date", "originaldate", "WM/Year", "YEAR", "DATE", "\xa9day", "year"),
    "genre": ("genre", "WM/Genre", "GENRE", "\xa9gen"),
    "track": ("tracknumber", "track", "WM/TrackNumber", "TRACKNUMBER", "trkn"),
    "disc": ("discnumber", "disc", "WM/PartOfSet", "DISCNUMBER", "disk"),
}


def _tag_first(tags, names):
    for k in names:
        try:
            v = tags.get(k)
        except Exception:
            v = None
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            if not v:
                continue
            v = v[0]
        s = _clean(getattr(v, "value", v))
        if s:
            return s
    return None


def tags_from_mapping(tags):
    """Map any dict-like tag container (EasyID3, ASF, Vorbis, MP4) onto our field names."""
    out = {}
    if tags is None:
        return out
    for field, names in _KEYS.items():
        out[field] = _tag_first(tags, names)
    return out


def read_mutagen(path):
    try:
        import mutagen
    except ImportError:
        return None
    mf = None
    for easy in (True, False):
        try:
            mf = mutagen.File(path, easy=easy)
        except Exception:
            mf = None
        if mf is not None:
            break
    if mf is None:
        return None
    info = getattr(mf, "info", None)
    out = tags_from_mapping(getattr(mf, "tags", None))
    out["duration"] = float(getattr(info, "length", 0) or 0) or None
    br = int(getattr(info, "bitrate", 0) or 0)
    out["bitrate"] = br // 1000 if br > 1000 else (br or None)
    out["samplerate"] = int(getattr(info, "sample_rate", 0) or 0) or None
    out["channels"] = int(getattr(info, "channels", 0) or 0) or None
    out["codec"] = type(mf).__name__.lower()
    try:
        from mutagen.mp3 import BitrateMode
        mode = getattr(info, "bitrate_mode", None)
        if mode is not None:
            out["vbr"] = 1 if mode in (BitrateMode.VBR, BitrateMode.ABR) else 0
    except Exception:
        pass
    return out


_DUR_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?).*?bitrate:\s*(\d+)\s*kb/s", re.S)
_DUR_ONLY = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_AUDIO_RE = re.compile(r"Audio:\s*([A-Za-z0-9_]+)[^\n]*?(\d+)\s*Hz,\s*([A-Za-z0-9. ]+?),")


def parse_ffmpeg_info(stdout, stderr):
    """Tags from `ffmpeg -i file -f ffmetadata -` (stdout) and stream info (stderr)."""
    meta = {}
    for line in stdout.splitlines():
        if line.startswith(";") or "=" not in line or line.startswith("["):
            continue
        k, _, v = line.partition("=")
        meta[k.strip().lower()] = re.sub(r"\\(.)", r"\1", v)
    out = {
        "title": _clean(meta.get("title")), "artist": _clean(meta.get("artist")),
        "album": _clean(meta.get("album")), "album_artist": _clean(meta.get("album_artist")),
        "date": _clean(meta.get("date") or meta.get("year")), "genre": _clean(meta.get("genre")),
        "track": _clean(meta.get("track") or meta.get("tracknumber")), "disc": _clean(meta.get("disc") or meta.get("discnumber")),
    }
    m = _DUR_RE.search(stderr)
    if m:
        out["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        out["bitrate"] = int(m.group(4))
    else:
        m = _DUR_ONLY.search(stderr)
        if m:
            out["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    a = _AUDIO_RE.search(stderr)
    if a:
        out["codec"] = a.group(1)
        out["samplerate"] = int(a.group(2))
        ch = a.group(3).strip().lower()
        out["channels"] = 1 if ch in ("mono", "1 channels") else (2 if ch.startswith("stereo") else None)
    return out


def read_ffmpeg(ffmpeg, path):
    if not ffmpeg:
        return {}
    try:
        p = subprocess.run([ffmpeg, "-hide_banner", "-nostdin", "-i", path, "-f", "ffmetadata", "-"],
                           capture_output=True, timeout=45, **_NOWIN)
    except (OSError, subprocess.SubprocessError):
        return {}
    return parse_ffmpeg_info(p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace"))


# --------------------------------------------------------------------------- guessing from the path
_TRACKNO_RE = re.compile(r"^\s*(?:cd\s*\d+\s*[-_. ]\s*)?(\d{1,3})\s*[-_. )]+\s*(?=\S)", re.I)
_GENERIC_DIRS = {"music", "mp3", "mp3s", "audio", "songs", "my music", "itunes", "library", "downloads", "new folder", "various artists"}


def guess_from_path(rel):
    """-> dict(title, artist, album, track) guessed from a path relative to the music folder."""
    parts = [p for p in re.split(r"[\\/]+", rel) if p]
    stem = os.path.splitext(parts[-1])[0] if parts else ""
    dirs = parts[:-1]
    out = {"track": None, "artist": None, "album": None}
    m = _TRACKNO_RE.match(stem)
    if m:
        out["track"] = int(m.group(1))
        stem = stem[m.end():]
    stem = stem.replace("_", " ").strip()
    title = stem
    if " - " in stem:
        left, right = stem.split(" - ", 1)
        if left.strip() and right.strip():
            out["artist"], title = left.strip(), right.strip()
    out["title"] = title or stem or "Unknown"
    if len(dirs) >= 2:
        out["album"] = dirs[-1]
        if not out["artist"] and dirs[-2].lower() not in _GENERIC_DIRS:
            out["artist"] = dirs[-2]
    elif len(dirs) == 1 and dirs[-1].lower() not in _GENERIC_DIRS and not out["artist"]:
        out["artist"] = dirs[-1]
    return out


def build_record(path, rel, st, tags, guess=True):
    """Merge tag data with path guesses into a database record."""
    tags = tags or {}
    rec = {
        "path": path, "rel": rel, "ext": os.path.splitext(path)[1].lower().lstrip("."),
        "size": st.st_size, "mtime": st.st_mtime, "codec": tags.get("codec"),
        "duration": tags.get("duration"), "bitrate": tags.get("bitrate"), "vbr": tags.get("vbr"),
        "samplerate": tags.get("samplerate"), "channels": tags.get("channels"),
        "title": _clean(tags.get("title")), "artist": _clean(tags.get("artist")) or _clean(tags.get("album_artist")),
        "album": _clean(tags.get("album")), "album_artist": _clean(tags.get("album_artist")),
        "year": _year_of(tags.get("date")), "genre": _genre(tags.get("genre")),
        "track": _first_int(tags.get("track")), "disc": _first_int(tags.get("disc")),
        "title_guess": 0, "guessed": "", "mb_fields": "", "mb_status": "", "mb_checked": None,
        "mb_recording": None, "mb_release": None,
    }
    guessed = []
    if guess:
        g = guess_from_path(rel)
        if not rec["title"]:
            rec["title"], rec["title_guess"] = g["title"], 1
            guessed.append("title")
        if not rec["artist"] and g["artist"]:
            rec["artist"] = g["artist"]
            guessed.append("artist")
        if not rec["album"] and g["album"]:
            rec["album"] = g["album"]
            guessed.append("album")
        if rec["track"] is None and g["track"] is not None:
            rec["track"] = g["track"]
    elif not rec["title"]:
        rec["title"] = os.path.splitext(os.path.basename(path))[0]
        rec["title_guess"] = 1
        guessed.append("title")
    rec["guessed"] = ",".join(guessed)
    return rec


def read_song(path, rel, st, ffmpeg, guess=True):
    tags = read_mutagen(path)
    if not tags or not (tags.get("title") or tags.get("artist") or tags.get("album")) or not tags.get("duration"):
        # mutagen could not read it (or found nothing useful): ask ffmpeg, keep whatever mutagen did know
        ff = read_ffmpeg(ffmpeg, path)
        if tags:
            for k, v in ff.items():
                if tags.get(k) in (None, "") and v not in (None, ""):
                    tags[k] = v
        else:
            tags = ff
    return build_record(path, rel, st, tags, guess)


# --------------------------------------------------------------------------- scanning
class Scanner:
    """Incremental scan of the music folder into the database. Safe to call run_once() from a thread."""

    def __init__(self, cfg, db, ffmpeg, mb_enabled=True):
        self.cfg, self.db, self.ffmpeg = cfg, db, ffmpeg
        self.mb_enabled = mb_enabled
        self.status = {"running": False, "files": 0, "new": 0, "changed": 0, "removed": 0, "total": 0,
                       "done_at": 0.0, "error": "", "root": ""}
        self.wake_mb = threading.Event()

    def run_once(self):
        st = self.status
        root = os.path.expanduser(str(self.cfg.library_music_dir))
        st.update(running=True, files=0, new=0, changed=0, removed=0, error="", root=root)
        exts = set(self.cfg.get_list("library_extensions"))
        guess = bool(self.cfg.library_guess_from_path)
        if not os.path.isdir(root):
            st.update(running=False, error=f"music folder not found: {root}", done_at=time.time())
            log.warning("music folder not found: %s", root)
            return st
        known = self.db.known_files()
        seen, todo = set(), []
        walk_errors = []
        for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: walk_errors.append(e)):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith((".", "$")) and d != "System Volume Information")
            for fn in sorted(filenames):
                if os.path.splitext(fn)[1].lower().lstrip(".") not in exts:
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    stt = os.stat(full)
                except OSError:
                    continue
                seen.add(full)
                st["files"] += 1
                k = known.get(full)
                if k and k[1] == stt.st_size and abs((k[2] or 0) - stt.st_mtime) < 1.0:
                    continue
                todo.append((full, os.path.relpath(full, root), stt, k is not None))
        st["total"] = len(seen)

        def work(item):
            full, rel, stt, _was = item
            try:
                return item, read_song(full, rel, stt, self.ffmpeg, guess)
            except Exception as e:                                    # a bad file must never stop a scan
                log.warning("could not read %s: %s", full, e)
                return item, build_record(full, rel, stt, {}, guess)

        n = 0
        with ThreadPoolExecutor(max_workers=4) as pool:
            for item, rec in pool.map(work, todo):
                if self.mb_enabled and missing_details(rec):
                    rec["mb_status"] = "pending"
                self.db.upsert_song(rec)
                st["changed" if item[3] else "new"] += 1
                n += 1
                if n % 200 == 0:
                    self.db.commit()
        self.db.commit()
        if not walk_errors:
            gone = [v[0] for p, v in known.items() if p not in seen]
            if gone:
                self.db.delete_ids(gone)
            st["removed"] = len(gone)
        st.update(running=False, done_at=time.time())
        log.info("library scan: %d files, %d new, %d changed, %d removed", st["files"], st["new"], st["changed"], st["removed"])
        if st["new"] or st["changed"]:
            self.wake_mb.set()
        return st


def start_scan_thread(scanner, stop_event):
    minutes = float(scanner.cfg.library_rescan_minutes)

    def loop():
        while not stop_event.is_set():
            try:
                scanner.run_once()
            except Exception:
                log.exception("library scan failed")
                scanner.status["running"] = False
            if minutes <= 0:
                break
            stop_event.wait(minutes * 60)

    t = threading.Thread(target=loop, name="library-scan", daemon=True)
    t.start()
    return t
