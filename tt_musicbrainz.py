# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
TelTunes - MusicBrainz lookups for songs with missing details.

A background thread takes songs whose database row says ``mb_status = 'pending'`` (some of
title/artist/album/year/genre blank), searches MusicBrainz using *every detail the song has*
(title + artist + album + length), and fills only the blanks - tags already in the file are
never overwritten. Results are stored in the SQL database, so each song is looked up once.

Rules MusicBrainz asks for are followed: a real User-Agent ([musicbrainz] user_agent), at
most one request per second, and polite back-off on HTTP 503. No internet is not an error
for the server: the song stays 'error' and is retried after [musicbrainz] retry_hours.
"""
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from tt_db import norm

log = logging.getLogger("teltunes")
API = "https://musicbrainz.org/ws/2/"


class MbNetworkError(Exception):
    """No internet / MusicBrainz busy: try again later (never recorded as 'not found')."""


def lucene_escape(s):
    s = re.sub(r"[\x00-\x1f]", " ", str(s))
    return s.replace("\\", "\\\\").replace('"', '\\"')


def build_query(song, with_duration=False):
    parts = []
    if song.get("title"):
        parts.append(f'recording:"{lucene_escape(song["title"])}"')
    if song.get("artist"):
        parts.append(f'artist:"{lucene_escape(song["artist"])}"')
    if song.get("album"):
        parts.append(f'release:"{lucene_escape(song["album"])}"')
    if with_duration and song.get("duration"):
        ms = int(song["duration"] * 1000)
        parts.append(f"dur:[{max(0, ms - 4000)} TO {ms + 4000}]")
    return " AND ".join(parts)


def _similar(a, b):
    a, b = re.sub(r"[^a-z0-9]+", " ", norm(a)).strip(), re.sub(r"[^a-z0-9]+", " ", norm(b)).strip()
    if not a or not b:
        return False
    return a == b or (len(min(a, b, key=len)) >= 4 and (a in b or b in a))


def pick_recording(recs, song, min_score):
    for r in recs:
        if int(r.get("score", 0)) < min_score:
            break
        if song.get("title") and not _similar(r.get("title"), song["title"]):
            continue
        if song.get("artist"):
            names = [c.get("name", "") for c in r.get("artist-credit", []) if isinstance(c, dict)]
            if names and not any(_similar(n, song["artist"]) for n in names):
                continue
        return r
    return None


def pick_release(rec, song):
    rels = rec.get("releases") or []
    if not rels:
        return None

    def key(rel):
        same_album = 0 if song.get("album") and _similar(rel.get("title"), song["album"]) else 1
        official = 0 if rel.get("status") == "Official" else 1
        rtype = ((rel.get("release-group") or {}).get("primary-type") or "")
        typ = 0 if rtype == "Album" else (1 if rtype in ("Single", "EP") else 2)
        date = rel.get("date") or "9999"
        return (same_album, official, typ, date)

    return sorted(rels, key=key)[0]


def fields_from_match(rec, rel):
    f = {"title": rec.get("title")}
    credits = [c for c in rec.get("artist-credit", []) if isinstance(c, dict)]
    if credits:
        f["artist"] = "".join(c.get("name", "") + c.get("joinphrase", "") for c in credits).strip()
    if rel:
        f["album"] = rel.get("title")
        m = re.match(r"(\d{4})", rel.get("date") or "")
        if m:
            f["year"] = int(m.group(1))
        try:
            n = rel["media"][0]["track"][0]["number"]
            if str(n).isdigit():
                f["track"] = int(n)
        except (KeyError, IndexError, TypeError):
            pass
    tags = sorted(rec.get("tags") or [], key=lambda t: -t.get("count", 0))
    if tags:
        f["genre"] = tags[0]["name"].title()
    return f


class MusicBrainz:
    def __init__(self, cfg, db, fetch=None):
        self.cfg, self.db = cfg, db
        self._fetch = fetch or self._http_json
        self._last = 0.0
        self._lock = threading.Lock()
        self.status = {"enabled": bool(cfg.musicbrainz_enabled), "active": False, "done": 0, "last_error": ""}
        self._artist_genre = {}

    # ------------------------------------------------------------------ HTTP
    def _http_json(self, url):
        with self._lock:                                          # one request at a time, spaced out
            wait = float(self.cfg.musicbrainz_rate_seconds) - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": str(self.cfg.musicbrainz_user_agent),
                                                   "Accept": "application/json"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=float(self.cfg.musicbrainz_timeout_seconds)) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code in (503, 429) and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                if e.code in (400, 404):
                    return {}
                raise MbNetworkError(f"HTTP {e.code}")
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError) as e:
                raise MbNetworkError(str(e))
        raise MbNetworkError("MusicBrainz busy")

    # ------------------------------------------------------------------ one song
    def lookup(self, song):
        """-> (fields dict, recording_id, release_id) or None when MusicBrainz has no good match."""
        min_score = int(self.cfg.musicbrainz_min_score)
        rec = None
        for with_dur in (True, False):
            q = build_query(song, with_dur)
            if not q:
                return None
            url = API + "recording/?" + urllib.parse.urlencode({"query": q, "fmt": "json", "limit": 5})
            data = self._fetch(url) or {}
            rec = pick_recording(data.get("recordings") or [], song, min_score)
            if rec or not song.get("duration"):
                break
        if not rec:
            return None
        rel = pick_release(rec, song)
        fields = fields_from_match(rec, rel)
        if not fields.get("genre") and self.cfg.musicbrainz_genre_from_artist:
            fields["genre"] = self._artist_genre_for(rec)
        return fields, rec.get("id", ""), (rel or {}).get("id", "")

    def _artist_genre_for(self, rec):
        try:
            aid = rec["artist-credit"][0]["artist"]["id"]
        except (KeyError, IndexError, TypeError):
            return None
        if aid in self._artist_genre:
            return self._artist_genre[aid]
        cached = self.db.cache_get("mb_artist_genre:" + aid)
        if cached is not None:
            self._artist_genre[aid] = cached or None
            return self._artist_genre[aid]
        data = self._fetch(API + f"artist/{aid}?" + urllib.parse.urlencode({"inc": "genres+tags", "fmt": "json"})) or {}
        items = sorted((data.get("genres") or data.get("tags") or []), key=lambda t: -t.get("count", 0))
        g = items[0]["name"].title() if items else ""
        self.db.cache_put("mb_artist_genre:" + aid, g)
        self._artist_genre[aid] = g or None
        return self._artist_genre[aid]

    def process(self, song):
        """Look one song up and store the outcome. Returns the status written."""
        try:
            res = self.lookup(song)
        except MbNetworkError as e:
            self.status["last_error"] = str(e)
            self.db.mb_set_status(song["id"], "error")
            raise
        if res is None:
            self.db.mb_set_status(song["id"], "notfound")
            return "notfound"
        fields, rec_id, rel_id = res
        self.db.mb_apply(song["id"], fields, rec_id, rel_id)
        return "found"

    # ------------------------------------------------------------------ worker thread
    def run(self, stop_event, wake_event):
        if not self.cfg.musicbrainz_enabled:
            return
        retry_s = float(self.cfg.musicbrainz_retry_hours) * 3600
        while not stop_event.is_set():
            batch = self.db.mb_pending(20, time.time() - retry_s)
            if not batch:
                self.status["active"] = False
                wake_event.wait(30)
                wake_event.clear()
                continue
            self.status["active"] = True
            for song in batch:
                if stop_event.is_set():
                    return
                try:
                    st = self.process(song)
                    self.status["done"] += 1
                    log.debug("MusicBrainz %s: %s", st, song.get("rel"))
                except MbNetworkError as e:
                    log.info("MusicBrainz unavailable (%s) - will retry later", e)
                    stop_event.wait(120)
                    break
                except Exception:
                    log.exception("MusicBrainz lookup failed for %s", song.get("rel"))
                    self.db.mb_set_status(song["id"], "error")


def start_mb_thread(mb, stop_event, wake_event):
    t = threading.Thread(target=mb.run, args=(stop_event, wake_event), name="musicbrainz", daemon=True)
    t.start()
    return t
