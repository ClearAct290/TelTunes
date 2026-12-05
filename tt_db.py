# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
TelTunes - the SQL database (teltunes.db, sqlite3).

One table, ``songs``, holds everything known about every file in the music folder: what
the file's own tags said, what was guessed from its path, and what MusicBrainz added
(``mb_fields`` lists which columns came from MusicBrainz). Browsing is plain SQL.

``mb_status``: ''  nothing to look up | pending | found | notfound | error (retry later)
"""
import sqlite3
import threading
import time
import unicodedata

FACETS = {"year": "year", "artist": "artist", "album": "album", "title": "title", "genre": "genre"}
FACET_ORDER = ["year", "artist", "album", "title", "genre"]
FACET_LABEL = {"year": "YEAR", "artist": "ARTIST", "album": "ALBUM", "title": "SONG NAME", "genre": "GENRE"}
DETAIL_FIELDS = ("title", "artist", "album", "year", "genre")      # "all details" for MusicBrainz purposes

COLUMNS = ("path", "rel", "ext", "size", "mtime", "codec", "duration", "bitrate", "vbr", "samplerate", "channels",
           "title", "artist", "album", "album_artist", "year", "genre", "track", "disc",
           "title_guess", "guessed", "mb_fields", "mb_status", "mb_checked", "mb_recording", "mb_release", "search")

SCHEMA = """
CREATE TABLE IF NOT EXISTS songs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL UNIQUE,
  rel TEXT, ext TEXT, size INTEGER, mtime REAL,
  codec TEXT, duration REAL, bitrate INTEGER, vbr INTEGER, samplerate INTEGER, channels INTEGER,
  title TEXT, artist TEXT, album TEXT, album_artist TEXT, year INTEGER, genre TEXT,
  track INTEGER, disc INTEGER,
  title_guess INTEGER DEFAULT 0, guessed TEXT DEFAULT '', mb_fields TEXT DEFAULT '',
  mb_status TEXT DEFAULT '', mb_checked REAL, mb_recording TEXT, mb_release TEXT,
  search TEXT
);
CREATE INDEX IF NOT EXISTS i_artist ON songs(artist COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS i_album  ON songs(album COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS i_title  ON songs(title COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS i_genre  ON songs(genre COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS i_year   ON songs(year);
CREATE INDEX IF NOT EXISTS i_mb     ON songs(mb_status);
CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, ts REAL);
"""


def norm(s):
    """Lower-case ASCII folding used for searching and sorting ("Beyonce" matches "Beyonce")."""
    if s is None:
        return ""
    s = unicodedata.normalize("NFKD", str(s))
    return s.encode("ascii", "ignore").decode("ascii").lower()


def sort_key(value, ignore_articles=True):
    s = norm(value).strip()
    if ignore_articles:
        for art in ("the ", "a ", "an "):
            if s.startswith(art) and len(s) > len(art) + 1:
                s = s[len(art):]
                break
    return s


def search_blob(rec):
    return norm(" ".join(str(rec.get(k) or "") for k in ("title", "artist", "album", "album_artist", "genre", "year", "rel")))


def missing_details(rec):
    """Names of the DETAIL_FIELDS that are blank (a title only guessed from the file name counts as missing)."""
    out = [f for f in DETAIL_FIELDS if rec.get(f) in (None, "")]
    if rec.get("title_guess") and "title" not in out:
        out.append("title")
    return out


class Db:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.con = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.con.row_factory = sqlite3.Row
        with self.lock:
            try:
                self.con.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            self.con.execute("PRAGMA synchronous=NORMAL")
            self.con.executescript(SCHEMA)
            self.con.commit()

    def close(self):
        with self.lock:
            self.con.commit()
            self.con.close()

    # ------------------------------------------------------------ writing
    def upsert_song(self, rec):
        rec = dict(rec)
        rec["search"] = search_blob(rec)
        vals = [rec.get(c) for c in COLUMNS]
        sets = ",".join(f"{c}=excluded.{c}" for c in COLUMNS if c != "path")
        sql = (f"INSERT INTO songs ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))}) "
               f"ON CONFLICT(path) DO UPDATE SET {sets}")
        with self.lock:
            self.con.execute(sql, vals)

    def commit(self):
        with self.lock:
            self.con.commit()

    def known_files(self):
        with self.lock:
            return {r["path"]: (r["id"], r["size"], r["mtime"])
                    for r in self.con.execute("SELECT id, path, size, mtime FROM songs")}

    def delete_ids(self, ids):
        ids = list(ids)
        with self.lock:
            for i in range(0, len(ids), 500):
                part = ids[i:i + 500]
                self.con.execute(f"DELETE FROM songs WHERE id IN ({','.join('?' * len(part))})", part)
            self.con.commit()

    # ------------------------------------------------------------ MusicBrainz bookkeeping
    def mb_pending(self, limit, retry_before):
        with self.lock:
            rows = self.con.execute(
                "SELECT * FROM songs WHERE mb_status='pending' OR (mb_status='error' AND (mb_checked IS NULL OR mb_checked<?)) "
                "ORDER BY (mb_status='pending') DESC, id LIMIT ?", (retry_before, limit)).fetchall()
        return [dict(r) for r in rows]

    def mb_set_status(self, song_id, status):
        with self.lock:
            self.con.execute("UPDATE songs SET mb_status=?, mb_checked=? WHERE id=?", (status, time.time(), song_id))
            self.con.commit()

    def mb_apply(self, song_id, fields, rec_id="", rel_id=""):
        """Fill blanks from a MusicBrainz match. Existing tag values are never overwritten
        (except a title that was only guessed from the file name)."""
        with self.lock:
            row = self.con.execute("SELECT * FROM songs WHERE id=?", (song_id,)).fetchone()
            if row is None:
                return []
            rec = dict(row)
            filled = []
            for k, v in fields.items():
                if v in (None, ""):
                    continue
                cur = rec.get(k)
                if cur in (None, "") or (k == "title" and rec.get("title_guess")):
                    rec[k] = v
                    filled.append(k)
                    if k == "title":
                        rec["title_guess"] = 0
            had = [x for x in (rec.get("mb_fields") or "").split(",") if x]
            rec["mb_fields"] = ",".join(sorted(set(had + filled)))
            rec["search"] = search_blob(rec)
            self.con.execute(
                "UPDATE songs SET title=?, artist=?, album=?, year=?, genre=?, track=?, title_guess=?, mb_fields=?, "
                "mb_status='found', mb_checked=?, mb_recording=?, mb_release=?, search=? WHERE id=?",
                (rec["title"], rec["artist"], rec["album"], rec["year"], rec["genre"], rec["track"], rec["title_guess"],
                 rec["mb_fields"], time.time(), rec_id or rec.get("mb_recording"), rel_id or rec.get("mb_release"),
                 rec["search"], song_id))
            self.con.commit()
            return filled

    def cache_get(self, key):
        with self.lock:
            r = self.con.execute("SELECT value FROM cache WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def cache_put(self, key, value):
        with self.lock:
            self.con.execute("INSERT OR REPLACE INTO cache(key,value,ts) VALUES(?,?,?)", (key, value, time.time()))
            self.con.commit()

    # ------------------------------------------------------------ reading
    def get_song(self, song_id):
        with self.lock:
            r = self.con.execute("SELECT * FROM songs WHERE id=?", (song_id,)).fetchone()
        return dict(r) if r else None

    @staticmethod
    def _where(filters, text=None):
        clauses, params = [], []
        for facet, value in filters:
            col = FACETS[facet]
            if value is None:
                clauses.append(f"({col} IS NULL OR {col} = '')" if facet != "year" else "year IS NULL")
            elif facet == "year":
                clauses.append("year = ?")
                params.append(int(value))
            else:
                clauses.append(f"{col} = ? COLLATE NOCASE")
                params.append(value)
        for tok in norm(text).split():
            clauses.append("search LIKE ? ESCAPE '\\'")
            params.append("%" + tok.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def count(self, filters=(), text=None):
        w, p = self._where(filters, text)
        with self.lock:
            return self.con.execute("SELECT COUNT(*) FROM songs" + w, p).fetchone()[0]

    def facet_values(self, facet, filters=(), text=None):
        """-> [(value or None, count)] unsorted (the UI sorts)."""
        col = FACETS[facet]
        w, p = self._where(filters, text)
        if facet == "year":
            sql = f"SELECT year AS v, COUNT(*) AS c FROM songs{w} GROUP BY year"
        else:
            sql = (f"SELECT MIN(CASE WHEN {col}='' THEN NULL ELSE {col} END) AS v, COUNT(*) AS c "
                   f"FROM songs{w} GROUP BY LOWER(NULLIF({col},''))")
        with self.lock:
            return [(r["v"], r["c"]) for r in self.con.execute(sql, p)]

    def distinct_counts(self, filters=(), text=None):
        """{facet: number of distinct values} for the browse menu."""
        w, p = self._where(filters, text)
        used = {f for f, _ in filters}
        out = {}
        with self.lock:
            for facet in FACET_ORDER:
                if facet in used:
                    continue
                col = FACETS[facet]
                if facet == "year":
                    sql = f"SELECT COUNT(DISTINCT year) FROM songs{w}"
                else:
                    sql = f"SELECT COUNT(DISTINCT LOWER({col})) FROM songs{w}"
                out[facet] = self.con.execute(sql, p).fetchone()[0]
        return out

    @staticmethod
    def default_order(filters):
        used = {f for f, _ in filters}
        if "album" in used:
            return "album"
        if "artist" in used:
            return "artist"
        return "title"

    ORDERS = {
        "title": "LOWER(title), LOWER(artist), id",
        "artist": "LOWER(COALESCE(album,'')), COALESCE(disc,0), COALESCE(track,0), LOWER(title), id",
        "album": "COALESCE(disc,0), COALESCE(track,0), LOWER(title), id",
    }

    def list_songs(self, filters=(), text=None, offset=0, limit=20, order=None):
        w, p = self._where(filters, text)
        order = order or self.default_order(filters)
        sql = f"SELECT * FROM songs{w} ORDER BY {self.ORDERS[order]} LIMIT ? OFFSET ?"
        with self.lock:
            return [dict(r) for r in self.con.execute(sql, p + [limit, offset])]

    def rank_before(self, filters, text, letter):
        """How many songs sort (by title) before `letter` - used by the letter-jump key."""
        w, p = self._where(filters, text)
        extra = (" AND " if w else " WHERE ") + "LOWER(title) < ?"
        with self.lock:
            return self.con.execute("SELECT COUNT(*) FROM songs" + w + extra, p + [letter.lower()]).fetchone()[0]

    def stats(self):
        with self.lock:
            q = self.con.execute
            songs = q("SELECT COUNT(*) FROM songs").fetchone()[0]
            artists = q("SELECT COUNT(DISTINCT LOWER(artist)) FROM songs WHERE artist IS NOT NULL").fetchone()[0]
            albums = q("SELECT COUNT(DISTINCT LOWER(COALESCE(artist,''))||'|'||LOWER(album)) FROM songs WHERE album IS NOT NULL").fetchone()[0]
            pending = q("SELECT COUNT(*) FROM songs WHERE mb_status IN ('pending','error')").fetchone()[0]
            found = q("SELECT COUNT(*) FROM songs WHERE mb_status='found'").fetchone()[0]
        return {"songs": songs, "artists": artists, "albums": albums, "mb_pending": pending, "mb_found": found}
