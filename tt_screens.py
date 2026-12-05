# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
TelTunes - screens (telnet "pages"). Each page_* returns the next state tuple.

The look (header bar, boxed search field, highlighted rows, confirm / message overlays,
terminal auto-detection) follows TelChatter's tc_screens.py and TelTube's home page, with
music instead of video:

  home      search box + SORTED BROWSING (YEAR / ARTIST / ALBUM / SONG NAME / GENRE)
  browse    the facets that are still free for the current drill-down + "show songs"
  values    pick one value of a facet (an A-Z / decade step first when the list is long)
  songs     the song list for the filters / search text
  song      details + the inline monotone ANSI-music player (not full screen, no captions)
  download  convert to 64 kbps VBR MP3 -> ZMODEM; progress bar on the top row; DONE + button

Q leaves from every screen (it asks first). ESC goes back one step.
"""
import asyncio
import threading
import time
import unicodedata

import tt_anmusic as am
import tt_media
from tt_db import FACET_ORDER, FACET_LABEL, sort_key
from tt_render import (Grid, shorten, WHITE, BLACK, RED, YELLOW, GREEN, CYAN, ORANGE, DGREY, MGREY,
                       LGREY, LGREEN, LBLUE, LRED)
from tt_session import Nav, STATE_TABLE, PETSCII_TTYPES
from tt_zmodem import ZmodemSender

NAME = "TELTUNES"
VERSION = "1.0"

TEXT, HINT, BORDER, ACCENT, TITLE = WHITE, MGREY, DGREY, CYAN, YELLOW


class UserQuit(ConnectionError):
    """The user chose to leave (Q + YES): unwinds to the connection handler."""


# ==================================================================== text helpers
_TRANS = {ord(a): b for a, b in {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-",
                                 "\u2014": "-", "\u2026": "...", "\u00a0": " ", "\u00d7": "x"}.items()}


def asc(s, default=""):
    """Text safe for a one-character-per-cell ASCII grid (accents folded, the rest '?')."""
    if s is None or s == "":
        return default
    s = unicodedata.normalize("NFKD", str(s).translate(_TRANS))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = "".join(c if 32 <= ord(c) < 127 else ("?" if ord(c) > 127 else " ") for c in s)
    return s.strip() or default


def fmt_time(sec):
    sec = int(max(0, sec or 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def wrap(text, width, maxlines):
    width = max(1, width)
    lines, cur = [], ""
    for w in str(text).split():
        while len(w) > width:
            if cur:
                lines.append(cur)
                cur = ""
            lines.append(w[:width])
            w = w[width:]
        if not w:
            continue
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= width:
            cur += " " + w
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > maxlines:
        lines = lines[:maxlines]
        last = lines[-1]
        lines[-1] = (last[:max(0, width - 3)].rstrip() + "...") if width > 3 else last[:width]
    return lines


def fit(s, n):
    s = asc(s)
    return s if len(s) <= n else (s[:max(0, n - 1)] + "~" if n > 1 else s[:n])


def center_x(cols, w):
    return max(0, (cols - w) // 2)


def text_char(k):
    if k == "SPACE":
        return " "
    if isinstance(k, str) and len(k) == 1 and k.isprintable() and ord(k) < 127:
        return k
    return None


def is_quit_key(k):
    return k in ("Q", "q")


# ==================================================================== drawing helpers
def chrome(g, session, title="", right=None):
    """Top bar: server name, page title, clock."""
    C = g.cols
    g.fill(0, 0, 1, C, bg=ACCENT, fg=BLACK)
    g.text(0, 1, fit(f"{session.cfg.server_name} - {title}" if title else str(session.cfg.server_name), C - 9),
           BLACK, ACCENT)
    clock = time.strftime("%H:%M") if right is None else right
    g.text(0, max(0, C - len(clock) - 1), clock, BLACK, ACCENT)


def hint(g, text):
    g.fill(g.rows - 1, 0, 1, g.cols, bg=BLACK)
    g.text(g.rows - 1, 0, fit(text, g.cols), HINT, BLACK)


def rule(g, r, c, w, label="", fg=BORDER, lfg=TITLE):
    g.text(r, c, "-" * max(0, w), fg, BLACK)
    if label:
        g.text(r, c + 1, f" {label} ", lfg, BLACK)


def logo(g, row=1):
    """Returns the first free row below the logo."""
    if g.cols >= 34 and g.rows >= 22:
        w = 30
        x = center_x(g.cols, w)
        g.text(row, x, "+" + "=" * (w - 2) + "+", ACCENT, BLACK)
        g.text(row + 1, x, "|" + " " * (w - 2) + "|", ACCENT, BLACK)
        g.center(row + 1, "* TELTUNES  MUSIC BBS *", TITLE, BLACK, x + 1, w - 2)
        g.text(row + 2, x, "+" + "=" * (w - 2) + "+", ACCENT, BLACK)
        return row + 3
    g.center(row, "* " + NAME + " *", TITLE, BLACK)
    return row + 1


def bar_cells(pct, width):
    f = int(width * max(0.0, min(100.0, pct)) / 100.0)
    return "#" * f + "-" * (width - f)


def draw_button(g, r, c, label, focused, w=None):
    s = f"[{label}]"
    if w:
        s = s.center(w)
    g.text(r, c, s, BLACK if focused else YELLOW, YELLOW if focused else BLACK)
    return len(s)


# ==================================================================== key / limits / overlays
def check_limits(session):
    cfg = session.cfg
    if not session.busy and session.idle_seconds() > float(cfg.session_idle_timeout_minutes) * 60:
        raise ConnectionError("idle timeout")
    if session.uptime_seconds() > float(cfg.session_max_session_hours) * 3600:
        raise ConnectionError("session time limit")


async def next_key(session, timeout=None):
    """get_key plus idle / session-length enforcement. Returns None on timeout."""
    check_limits(session)
    if timeout is None or timeout > 5:
        timeout = 5
    return await session.get_key(timeout)


async def goodbye(session):
    g = session.new_grid()
    g.center(max(1, session.rows // 2 - 1), "Thanks for listening!", TITLE, BLACK)
    g.center(session.rows // 2 + 1, f"{session.cfg.server_name} - see you next time", HINT, BLACK)
    await session.present(g, force=True)
    await asyncio.sleep(0.4)


async def confirm_overlay(session, question, seconds=8.0, default_no=True, backdrop=None):
    sel = 1 if default_no else 0
    end = time.monotonic() + seconds
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return False
        g = session.new_grid()
        if backdrop is not None:
            backdrop(g)
        w = min(session.cols - 2, max(len(question) + 4, 26))
        r0 = max(0, session.rows // 2 - 2)
        c0 = center_x(session.cols, w)
        g.box(r0, c0, 5, w, YELLOW, BLACK)
        g.center(r0 + 1, fit(question, w - 2), WHITE, BLACK, c0 + 1, w - 2)
        yes = "[ YES ]" if sel != 0 else "[>YES<]"
        no = "[ NO ]" if sel != 1 else "[>NO<]"
        g.text(r0 + 3, c0 + w // 2 - len(yes) - 1, yes, GREEN if sel == 0 else LGREY, BLACK)
        g.text(r0 + 3, c0 + w // 2 + 1, no, RED if sel == 1 else LGREY, BLACK)
        await session.present(g)
        k = await next_key(session, min(0.5, max(0.05, remaining)))
        if k in ("LEFT", "RIGHT", "UP", "DOWN", "TAB"):
            sel = 1 - sel
        elif k in ("y", "Y"):
            return True
        elif k in ("n", "N", "ESC"):
            return False
        elif k == "ENTER":
            return sel == 0


async def ask_quit(session, backdrop=None):
    """The Q key, everywhere: asks, then leaves."""
    if await confirm_overlay(session, "Leave TelTunes?", seconds=10.0, default_no=True, backdrop=backdrop):
        await goodbye(session)
        raise UserQuit("quit")


async def message_overlay(session, lines, seconds=None, backdrop=None):
    end = None if seconds is None else time.monotonic() + seconds
    lines = [fit(l, session.cols - 6) for l in lines]
    w = min(session.cols - 2, max(max((len(l) for l in lines), default=0) + 4, 20))
    r0 = max(0, session.rows // 2 - len(lines) // 2 - 1)
    c0 = center_x(session.cols, w)
    while True:
        g = session.new_grid()
        if backdrop is not None:
            backdrop(g)
        g.box(r0, c0, len(lines) + 4, w, RED, BLACK)
        for i, line in enumerate(lines):
            g.center(r0 + 1 + i, line, WHITE, BLACK, c0 + 1, w - 2)
        g.center(r0 + len(lines) + 2, "press ENTER", HINT, BLACK, c0 + 1, w - 2)
        await session.present(g)
        timeout = None if end is None else end - time.monotonic()
        if timeout is not None and timeout <= 0:
            return
        k = await next_key(session, timeout)
        if k in ("ENTER", "ESC", "SPACE"):
            return
        if is_quit_key(k):
            await ask_quit(session, backdrop)


async def choose_overlay(session, title, options, backdrop=None, lines=()):
    """A boxed list of choices. -> index, or None (ESC). `options` are (label, enabled)."""
    sel = next((i for i, o in enumerate(options) if o[1]), 0)
    while True:
        g = session.new_grid()
        if backdrop is not None:
            backdrop(g)
        info = [fit(l, session.cols - 8) for l in lines]
        labels = [f"{i + 1}) {fit(o[0], session.cols - 12)}" for i, o in enumerate(options)]
        w = min(session.cols - 2, max([len(title) + 4, 30] + [len(l) + 4 for l in labels + info]))
        h = len(options) + len(info) + 5
        r0 = max(1, session.rows // 2 - h // 2)
        c0 = center_x(session.cols, w)
        g.box(r0, c0, h, w, YELLOW, BLACK)
        g.center(r0 + 1, title, TITLE, BLACK, c0 + 1, w - 2)
        y = r0 + 2
        for l in info:
            g.text(y, c0 + 2, l, HINT, BLACK)
            y += 1
        for i, lab in enumerate(labels):
            ok = options[i][1]
            if i == sel:
                g.fill(y, c0 + 1, 1, w - 2, bg=YELLOW, fg=BLACK)
                g.text(y, c0 + 2, lab, BLACK, YELLOW)
            else:
                g.text(y, c0 + 2, lab, WHITE if ok else BORDER, BLACK)
            y += 1
        g.center(r0 + h - 2, "ESC cancel", HINT, BLACK, c0 + 1, w - 2)
        await session.present(g)
        k = await next_key(session, 0.5)
        if k is None:
            continue
        if k == "UP":
            sel = (sel - 1) % len(options)
        elif k in ("DOWN", "TAB"):
            sel = (sel + 1) % len(options)
        elif k == "ESC":
            return None
        elif k == "ENTER" and options[sel][1]:
            return sel
        elif isinstance(k, str) and k.isdigit() and 1 <= int(k) <= len(options) and options[int(k) - 1][1]:
            return int(k) - 1
        elif is_quit_key(k):
            await ask_quit(session, backdrop)


# ==================================================================== terminal detection (from TelChatter)
async def page_auto_detect(session):
    """ASCII vs PETSCII: a client that names itself C64/PETSCII is believed; anything else is
    asked with ESC[6n (only a real ANSI terminal answers); no answer -> the plain 1/2 menu."""
    session.chosen = True
    if any(h in session.ttype_seen for h in PETSCII_TTYPES):
        session.set_petscii()
        session.clear_raw()
        return ("post_detect",)
    if await _probe_ansi(session):
        session.set_ansi()
        session.clear_raw()
        return ("post_detect",)
    return ("choose_terminal",)


async def _probe_ansi(session, wait=1.2):
    session.cpr_seen = False
    session.write_raw(b"\x1b[6n")
    await session.flush()
    end = time.monotonic() + wait
    while time.monotonic() < end and not session.cpr_seen:
        await asyncio.sleep(0.03)
    return session.cpr_seen


async def page_choose_terminal(session):
    """Plain 7-bit text only (no escape codes) so every client can read it."""
    session.chosen = True
    sel = 0

    def draw():
        lines = ["", NAME, "",
                 ("> " if sel == 0 else "  ") + "1 = Generic ASCII / ANSI (flexible size)",
                 ("> " if sel == 1 else "  ") + "2 = C64 PETSCII (40x25)",
                 "", "Press 1 or 2, or arrows + ENTER", ""]
        session.write_raw(("\r\n".join(lines) + "\r\n").encode("ascii", "replace"))

    while True:
        draw()
        await session.flush()
        while True:
            k = await session.get_key()
            if k in ("1", "2"):
                sel = int(k) - 1
                break
            if k in ("UP", "DOWN", "LEFT", "RIGHT", "TAB"):
                sel = 1 - sel
                break
            if k == "ENTER":
                break
        if k in ("1", "2", "ENTER"):
            session.set_petscii() if sel == 1 else session.set_ansi()
            session.clear_raw()
            return ("post_detect",)


async def page_post_detect(session):
    session.in_app = True
    return ("home",)


# ==================================================================== home
def _library_lines(app, stats):
    sc, mb = app.scanner.status, app.mb.status
    lines = []
    if sc.get("error") and not stats["songs"]:
        lines.append(("Library: " + sc["error"], LRED))
    elif sc.get("running"):
        lines.append((f"Scanning the music folder... {sc.get('files', 0)} files so far", YELLOW))
    if mb.get("enabled") and stats["mb_pending"]:
        lines.append((f"Looking up missing details on MusicBrainz ({stats['mb_pending']} songs waiting)", HINT))
    return lines


async def page_home(session):
    app = session.app
    sel = 0
    stats, counts, t_stats = None, {}, 0.0
    last_size = None
    while True:
        now = time.monotonic()
        if stats is None or now - t_stats > 5.0:
            stats = await asyncio.to_thread(app.db.stats)
            counts = await asyncio.to_thread(app.db.distinct_counts)
            t_stats = now
        last_size = (session.cols, session.rows)

        def draw(g):
            C, R = g.cols, g.rows
            chrome(g, session, "Home")
            y = logo(g, 1) + 1
            # search box
            w = min(C - 4, 64)
            x = center_x(C, w)
            foc = sel == 0
            bgp = BLACK
            g.box(y, x, 3, w, YELLOW if foc else BORDER, bgp)
            g.text(y + 1, x + 2, " 1 ", BLACK if foc else WHITE, YELLOW if foc else ACCENT)
            g.text(y + 1, x + 7, fit("Search songs, artists, albums...", w - 18), HINT, BLACK)
            if foc:
                g.text(y + 1, x + w - 9, "[ENTER]", YELLOW, BLACK)
            y += 4
            rule(g, y, 2, C - 4, "SORTED BROWSING")
            y += 1
            two = R >= 30
            for i, facet in enumerate(FACET_ORDER):
                s = sel == i + 1
                n = counts.get(facet, 0)
                unit = {"year": "years", "artist": "artists", "album": "albums", "title": "songs", "genre": "genres"}[facet]
                bg = YELLOW if s else BLACK
                g.fill(y, 2, 1, C - 4, bg=bg, fg=BLACK if s else WHITE)
                g.text(y, 3, f"{i + 2}", BLACK if s else YELLOW, bg)
                g.text(y, 6, f"{FACET_LABEL[facet]:<10}", BLACK if s else WHITE, bg)
                g.text(y, 17, fit(f"{n} {unit}", C - 21), BLACK if s else HINT, bg)
                y += 1
                if two and C >= 60:
                    desc = {"year": "Start with the year, then pick artist, album...",
                            "artist": "Start with who made it",
                            "album": "Start with the record",
                            "title": "Start with the name of the song",
                            "genre": "Start with the style of music"}[facet]
                    g.text(y, 6, fit(desc, C - 10), HINT, BLACK)
                    y += 1
            y += 1
            if stats:
                g.text(y, 2, fit(f"{stats['songs']} songs - {stats['artists']} artists - {stats['albums']} albums", C - 4),
                       TEXT, BLACK)
                y += 1
            for text_, col in _library_lines(app, stats):
                if y < R - 2:
                    g.text(y, 2, fit(text_, C - 4), col, BLACK)
                    y += 1
            if stats and not stats["songs"] and y < R - 2:
                g.text(y, 2, fit("No songs yet - check [library] music_dir in tt_config.ini", C - 4), LRED, BLACK)
            hint(g, "ARROWS move  ENTER select  Q quit" if C < 60 else "ARROWS move   ENTER select   1-6 pick   Q quit")

        g = session.new_grid()
        draw(g)
        await session.present(g)
        k = await next_key(session, 0.5)
        if k is None:
            if (session.cols, session.rows) != last_size or time.monotonic() - t_stats > 5.0:
                continue
            continue
        if k in ("UP", "LEFT"):
            sel = (sel - 1) % 6
        elif k in ("DOWN", "RIGHT", "TAB"):
            sel = (sel + 1) % 6
        elif isinstance(k, str) and k in "123456" and len(k) == 1:
            sel = int(k) - 1
        elif k == "ESC" or is_quit_key(k):
            await ask_quit(session, draw)
        elif k == "ENTER":
            if sel == 0:
                return ("search", "")
            return ("values", FACET_ORDER[sel - 1], (), None, 0)


async def page_search(session, q=""):
    q = q or ""
    while True:
        def draw(g):
            C = g.cols
            chrome(g, session, "Search")
            y = max(2, session.rows // 2 - 5)
            g.center(y, "S E A R C H", TITLE, BLACK)
            w = min(C - 6, 60)
            x = center_x(C, w)
            g.box(y + 2, x, 3, w, YELLOW, BLACK)
            shown = (q + ("#" if session.petscii else "_"))[-(w - 5):]
            g.text(y + 3, x + 2, " " + shown, WHITE, BLACK)
            g.center(y + 6, "Words from the title, artist, album, genre or year", HINT, BLACK)
            g.center(y + 7, "ENTER search   ESC back   Q (empty box) quit", HINT, BLACK)
            hint(g, "type to search  ENTER go  ESC back")

        g = session.new_grid()
        draw(g)
        await session.present(g)
        k = await next_key(session, 0.5)
        if k is None:
            continue
        if k == "ESC":
            return ("home",)
        if k == "BACKSPACE":
            q = q[:-1]
        elif k == "ENTER":
            if q.strip():
                return ("songs", (), q.strip(), 0)
        elif is_quit_key(k) and not q:
            await ask_quit(session, draw)
        else:
            ch = text_char(k)
            if ch is not None and len(q) < 80:
                q += ch


# ==================================================================== scrolling list widget
async def pick_list(session, title, crumb, total, fetch, sel=0, jump=None, info="", hint_text=None, empty="Nothing here"):
    """Scrollable list. fetch(offset, n) -> [(left, right)]. -> ("pick", idx) or ("back",)."""
    sel = max(0, min(sel, max(0, total - 1)))
    top = 0
    hint_text = hint_text or "UP/DOWN move  PGUP/PGDN page  ENTER select  ESC back  Q quit"
    while True:
        R, C = session.rows, session.cols
        vis = max(3, R - 6)
        if sel < top:
            top = sel
        if sel >= top + vis:
            top = sel - vis + 1
        top = max(0, min(top, max(0, total - vis)))
        rows = fetch(top, vis) if total else []

        def draw(g):
            chrome(g, session, title)
            g.text(1, 1, fit(crumb, C - 2), TITLE, BLACK)
            g.text(2, 1, fit(info, C - 2), HINT, BLACK)
            g.text(3, 0, "-" * C, BORDER, BLACK)
            if not total:
                g.center(R // 2, empty, HINT, BLACK)
            for i, (left, right) in enumerate(rows):
                r = 4 + i
                s = (top + i) == sel
                bg, fg = (YELLOW, BLACK) if s else (BLACK, WHITE)
                g.fill(r, 0, 1, C - 1, bg=bg, fg=fg)
                rt = asc(right)
                lw = C - 3 - (len(rt) + 1 if rt else 0)
                g.text(r, 1, fit(left, lw), fg, bg)
                if rt:
                    g.text(r, C - 2 - len(rt), rt, BLACK if s else LGREEN, bg)
            if total > vis:                       # scroll bar
                for i in range(vis):
                    g.put(4 + i, C - 1, ":", BORDER, BLACK)
                pos = int(sel * (vis - 1) / max(1, total - 1))
                g.put(4 + pos, C - 1, "#", YELLOW, BLACK)
            g.text(R - 2, 1, f"{sel + 1 if total else 0}/{total}", HINT, BLACK)
            hint(g, hint_text)

        g = session.new_grid()
        draw(g)
        await session.present(g)
        size = (session.cols, session.rows)
        k = None
        while k is None:
            k = await next_key(session, 0.5)
            if (session.cols, session.rows) != size:
                break
        if k is None:
            continue
        if k == "UP":
            sel = max(0, sel - 1)
        elif k == "DOWN":
            sel = min(total - 1, sel + 1) if total else 0
        elif k == "PGUP":
            sel = max(0, sel - vis)
        elif k == "PGDN":
            sel = min(total - 1, sel + vis) if total else 0
        elif k == "HOME":
            sel = 0
        elif k == "END":
            sel = max(0, total - 1)
        elif k in ("ENTER", "RIGHT") and total:
            return ("pick", sel)
        elif k in ("ESC", "LEFT"):
            return ("back", sel)
        elif is_quit_key(k):
            await ask_quit(session, draw)
        elif jump and isinstance(k, str) and len(k) == 1 and k.isalnum():
            j = jump(k)
            if j is not None:
                sel = max(0, min(j, total - 1))


# ==================================================================== browse
def crumb_text(filters, text=None):
    parts = []
    for facet, value in filters:
        parts.append(f"{FACET_LABEL[facet]}: {asc(value, '(unknown)') if value is not None else '(unknown)'}")
    if text:
        parts.append(f'SEARCH: "{asc(text)}"')
    return " > ".join(parts) if parts else "ALL MUSIC"


async def page_browse(session, filters=()):
    """Which facet next? Lists the facets not yet used plus SHOW SONGS."""
    app = session.app
    filters = tuple(filters)
    n = await asyncio.to_thread(app.db.count, filters)
    counts = await asyncio.to_thread(app.db.distinct_counts, filters)
    free = [f for f in FACET_ORDER if f not in {x for x, _ in filters}]
    if not free or n == 0:
        return ("songs", filters, None, 0)
    unit = {"year": "years", "artist": "artists", "album": "albums", "title": "songs", "genre": "genres"}
    items = [(f"{FACET_LABEL[f]}", f"{counts.get(f, 0)} {unit[f]}") for f in free]
    items.append((f">> SHOW THE {n} SONGS", ""))

    def fetch(off, cnt):
        return items[off:off + cnt]

    res = await pick_list(session, "Sorted browsing", crumb_text(filters), len(items), fetch,
                          info=f"{n} songs match - choose how to narrow it down",
                          hint_text="UP/DOWN move  ENTER select  ESC back  Q quit")
    if res[0] == "back":
        return ("browse", filters[:-1]) if filters else ("home",)
    i = res[1]
    if i == len(free):
        return ("songs", filters, None, 0)
    return ("values", free[i], filters, None, 0)


def _bucket(facet, value, ignore_articles):
    if value is None:
        return "?"
    if facet == "year":
        return f"{(int(value) // 10) * 10}s"
    s = sort_key(value, ignore_articles)
    ch = s[:1]
    if ch.isdigit():
        return "0-9"
    if ch.isalpha():
        return ch.upper()
    return "#"


def _bucket_order(label):
    if label == "?":
        return (3, "")
    if label == "#":
        return (2, "")
    if label == "0-9":
        return (0, "")
    return (1, label)


async def page_values(session, facet, filters=(), bucket=None, sel=0):
    app, cfg = session.app, session.cfg
    filters = tuple(filters)
    ign = bool(cfg.browse_ignore_articles)
    raw = await asyncio.to_thread(app.db.facet_values, facet, filters, None)
    if facet == "year":
        desc = str(cfg.browse_year_order).lower() != "asc"
        known = sorted((x for x in raw if x[0] is not None), key=lambda x: x[0], reverse=desc)
        vals = known + [x for x in raw if x[0] is None]
    else:
        known = sorted((x for x in raw if x[0] is not None), key=lambda x: sort_key(x[0], ign))
        vals = known + [x for x in raw if x[0] is None]
    label = FACET_LABEL[facet]
    # long list: an A-Z / decade step first
    if bucket is None and len(vals) > int(cfg.browse_bucket_at):
        groups = {}
        for v, c in vals:
            b = _bucket(facet, v, ign)
            groups[b] = groups.get(b, 0) + 1
        if len(groups) > 1:
            order = sorted(groups, key=_bucket_order)
            if facet == "year" and str(cfg.browse_year_order).lower() != "asc":
                order = sorted((b for b in groups if b != "?"), key=lambda b: -int(b[:-1])) + (["?"] if "?" in groups else [])
            items = [(b if b != "?" else "(unknown)", f"{groups[b]} {label.lower()}s") for b in order]
            res = await pick_list(session, f"Pick a {label.lower()} range", crumb_text(filters), len(items),
                                  lambda o, n: items[o:o + n], info=f"{len(vals)} {label.lower()}s - choose a group",
                                  jump=lambda k: next((i for i, b in enumerate(order) if b.lower().startswith(k.lower())), None))
            if res[0] == "back":
                return ("browse", filters)
            return ("values", facet, filters, order[res[1]], 0)
    if bucket is not None:
        vals = [x for x in vals if _bucket(facet, x[0], ign) == bucket]
    items = [(asc(v, "(unknown)") if v is not None else "(unknown)", f"{c} song" + ("" if c == 1 else "s")) for v, c in vals]

    def jump(k):
        if facet == "year":
            return next((i for i, (v, _) in enumerate(vals) if v is not None and str(v).startswith(k)), None)
        return next((i for i, (v, _) in enumerate(vals) if v is not None and sort_key(v, ign).startswith(k.lower())), None)

    res = await pick_list(session, f"Pick {'an' if label[0] in 'AEIOU' else 'a'} {label.lower()}",
                          crumb_text(filters) + (f"  [{bucket}]" if bucket else ""), len(items),
                          lambda o, n: items[o:o + n], sel=sel,
                          info=f"{len(vals)} {label.lower()}s" + ("  - type a letter to jump" if facet != "year" else ""),
                          jump=jump)
    if res[0] == "back":
        if bucket is not None:
            return ("values", facet, filters, None, 0)
        return ("browse", filters)
    value = vals[res[1]][0]
    new = filters + ((facet, value),)
    total = await asyncio.to_thread(app.db.count, new)
    if total <= int(cfg.browse_auto_list_at) or len(new) >= len(FACET_ORDER):
        return ("songs", new, None, 0)
    return ("browse", new)


async def page_songs(session, filters=(), text=None, sel=0):
    app = session.app
    filters = tuple(filters)
    total = await asyncio.to_thread(app.db.count, filters, text)
    used = {f for f, _ in filters}
    order = app.db.default_order(filters)
    C = session.cols

    def fetch(off, cnt):
        rows = app.db.list_songs(filters, text, off, cnt, order)
        out = []
        for s in rows:
            left = asc(s["title"], "(untitled)")
            if "album" in used and s.get("track"):
                left = f"{s['track']:02d} {left}"
            if "artist" not in used and s.get("artist"):
                left += " - " + asc(s["artist"])
            if "album" not in used and C >= 80 and s.get("album"):
                left += "  (" + asc(s["album"]) + ")"
            out.append((left, fmt_time(s["duration"]) if s.get("duration") else ""))
        return out

    jump = None
    if order == "title" and not text:
        jump = lambda k: app.db.rank_before(filters, text, k.lower())
    res = await pick_list(session, "Songs", crumb_text(filters, text), total, fetch, sel=sel, jump=jump,
                          info=f"{total} song" + ("" if total == 1 else "s") + (" - type a letter to jump" if jump else ""),
                          empty="No songs match")
    here = ("songs", filters, text, 0)
    if res[0] == "back":
        if text is not None:
            return ("search", text)
        return ("browse", filters) if filters else ("home",)
    row = (await asyncio.to_thread(app.db.list_songs, filters, text, res[1], 1, order))
    if not row:
        return here
    return ("song", row[0]["id"], ("songs", filters, text, res[1]))


# ==================================================================== song page + inline ANSI-music player
def _details(song):
    """-> [(text, colour)] for the details block."""
    unk = "(unknown)"
    lines = []
    lines.append((asc(song.get("title"), "(untitled)"), TITLE))
    lines.append(("by " + asc(song.get("artist"), unk), ACCENT if song.get("artist") else HINT))
    alb = asc(song.get("album"), unk)
    if song.get("year"):
        alb += f" ({song['year']})"
    lines.append(("album: " + alb, TEXT))
    g = "genre: " + asc(song.get("genre"), unk)
    if song.get("track"):
        g += f"   track {song['track']}"
    lines.append((g, TEXT))
    fmt = (song.get("ext") or "?").upper()
    if song.get("bitrate"):
        fmt += f" {song['bitrate']} kbps"
    if song.get("duration"):
        fmt += f"  {fmt_time(song['duration'])}"
    lines.append((fmt, HINT))
    return lines


def _source_notes(song):
    notes = []
    mbf = [x for x in (song.get("mb_fields") or "").split(",") if x]
    if mbf:
        notes.append(("Filled in by MusicBrainz: " + ", ".join(mbf), LGREEN))
    elif song.get("mb_status") == "pending":
        notes.append(("Missing details - MusicBrainz lookup pending", HINT))
    elif song.get("mb_status") == "notfound":
        notes.append(("Not found on MusicBrainz", HINT))
    gu = [x for x in (song.get("guessed") or "").split(",") if x]
    if gu:
        notes.append(("Guessed from the file name: " + ", ".join(gu), HINT))
    return notes


def _draw_player_panel(g, y, h, ctx, session):
    """The inline player. Returns nothing; draws a box of height h starting at row y."""
    C = g.cols
    w = C - 4
    x = 2
    g.box(y, x, h, w, BORDER if ctx["mode"] == "idle" else YELLOW, BLACK)
    g.text(y, x + 2, " ANSI MUSIC PLAYER ", TITLE, BLACK)
    iw = w - 4
    r = y + 1
    mode = ctx["mode"]
    if mode == "idle":
        g.text(r, x + 2, fit(ctx.get("msg") or "Press 1 (PLAY) to listen or download this song", iw), HINT, BLACK)
        if h >= 6:
            g.text(r + 1, x + 2, fit("Monotone: 4 notes cycled ~70 times a second sound like chords.", iw), BORDER, BLACK)
            g.text(r + 2, x + 2, fit("Needs SyncTERM (or another ANSI-music terminal).", iw), BORDER, BLACK)
        return
    if mode == "analysing":
        g.text(r, x + 2, "Analysing the song for ANSI music...", WHITE, BLACK)
        g.text(r + 1, x + 2, f"[{bar_cells(ctx['pct'], max(4, iw - 8))}] {int(ctx['pct']):3d}%", YELLOW, BLACK)
        g.text(r + 2, x + 2, fit("(done once per song, then remembered)  ESC cancel", iw), HINT, BLACK)
        return
    pl = ctx["player"]
    tr = pl.track
    pos = min(pl.position(), tr.duration)
    state = "PAUSED" if pl.paused else ("FINISHED" if pl.ended else "PLAYING")
    g.text(r, x + 2, state, GREEN if state == "PLAYING" else YELLOW, BLACK)
    right = f"{tr.voices} voices x {tr.note_ms} ms"
    g.text(r, x + w - 2 - len(right), right, HINT, BLACK)
    left_t, right_t = fmt_time(pos), fmt_time(tr.duration)
    bw = max(4, iw - len(left_t) - len(right_t) - 4)
    frac = 100.0 * pos / tr.duration if tr.duration else 0
    g.text(r + 1, x + 2, left_t, YELLOW, BLACK)
    g.text(r + 1, x + 3 + len(left_t), "[" + bar_cells(frac, bw) + "]", ACCENT, BLACK)
    g.text(r + 1, x + 5 + len(left_t) + bw, right_t, YELLOW, BLACK)
    notes = [n for n in pl.current_notes() if n != am.REST]
    uniq = []
    for n in notes:
        if n not in uniq:
            uniq.append(n)
    g.text(r + 2, x + 2, fit("NOTES: " + ("  ".join(am.note_name(n) for n in uniq) if uniq else "--"), iw), WHITE, BLACK)
    # note "keyboard": one marker per sounding note, with the two previous frames dimmer
    rows_left = h - 5
    hist = ctx["hist"]
    for i in range(min(rows_left, 3)):
        strip = ["."] * iw
        src = hist[-1 - i] if i < len(hist) else []
        for n in src:
            if n != am.REST:
                strip[min(iw - 1, int(n * (iw - 1) / am.N_MAX))] = "#" if i == 0 else "+"
        g.text(r + 3 + i, x + 2, "".join(strip), (LGREEN, GREEN, BORDER)[i], BLACK)
    g.text(y + h - 2, x + 2, fit(f"LEFT/RIGHT seek {int(session.cfg.anmusic_seek_seconds)}s  SPACE pause  ESC stop", iw), HINT, BLACK)


async def page_song(session, song_id, back):
    app, cfg = session.app, session.cfg
    song = await asyncio.to_thread(app.db.get_song, song_id)
    if not song:
        await message_overlay(session, ["That song is no longer in the library"], seconds=3)
        return back
    ctx = {"mode": "idle", "msg": "", "pct": 0.0, "player": None, "hist": [], "task": None, "cancel": None}
    sel = 0
    buttons = ["1 PLAY", "2 DOWNLOAD", "3 BACK"]

    def stop_play(msg=""):
        if ctx["cancel"] is not None:
            ctx["cancel"].set()
        ctx.update(mode="idle", player=None, task=None, cancel=None, hist=[], msg=msg)
        session.busy = False
        session.touch()

    def draw(g):
        C, R = g.cols, g.rows
        chrome(g, session, "Song")
        y = 2
        det = _details(song)
        lines = wrap(det[0][0], C - 4, 2)
        for ln in lines:
            g.text(y, 2, ln, TITLE, BLACK)
            y += 1
        for text_, col in det[1:]:
            g.text(y, 2, fit(text_, C - 4), col, BLACK)
            y += 1
        for text_, col in _source_notes(song):
            if y < R - 12:
                g.text(y, 2, fit(text_, C - 4), col, BLACK)
                y += 1
        y += 1
        by = R - 4 if R >= 20 else R - 3
        ph = by - y - 1
        if ph >= 5:
            _draw_player_panel(g, y, min(ph, 9), ctx, session)
        # buttons
        x = 2
        for i, b in enumerate(buttons):
            lab = b
            if i == 0 and ctx["mode"] in ("analysing", "playing"):
                lab = "1 STOP"
            x += draw_button(g, by, x, lab, sel == i) + 2
        hint(g, ("LEFT/RIGHT seek  SPACE pause  ESC stop  Q quit" if ctx["mode"] == "playing"
                 else "LEFT/RIGHT move  ENTER select  1-3 pick  ESC back  Q quit"))

    async def start_ansi():
        if session.petscii:
            ctx["msg"] = "ANSI music needs an ANSI terminal (SyncTERM) - this is a PETSCII session"
            return
        if not cfg.anmusic_enabled:
            ctx["msg"] = "ANSI music is switched off on this server ([anmusic] enabled)"
            return
        if not app.ffmpeg:
            ctx["msg"] = "ffmpeg was not found on the server - ANSI music is unavailable"
            return
        ctx.update(mode="analysing", pct=0.0, msg="", cancel=threading.Event())

        def prog(p):
            ctx["pct"] = p

        ctx["task"] = asyncio.ensure_future(asyncio.to_thread(
            am.get_track, app.ffmpeg, cfg, song, prog, ctx["cancel"]))
        session.busy = True

    async def ask_play():
        choice = await choose_overlay(
            session, "How do you want it?",
            [("LISTEN now - monotone ANSI music", not session.petscii and bool(cfg.anmusic_enabled)),
             ("DOWNLOAD - 64 kbps MP3 over ZMODEM", True)],
            backdrop=draw,
            lines=("ANSI music plays in your terminal (SyncTERM).", "Download needs a ZMODEM-capable terminal."))
        if choice == 0:
            await start_ansi()
        elif choice == 1:
            stop_play()
            return ("download", song_id, back)
        return None

    last_draw = 0.0
    size = (session.cols, session.rows)
    try:
        while True:
            now = time.monotonic()
            if ctx["mode"] == "analysing" and ctx["task"].done():
                try:
                    track = ctx["task"].result()
                except am.Cancelled:
                    stop_play()
                except Exception as e:
                    stop_play("Could not analyse this song: " + asc(str(e) or type(e).__name__)[:60])
                else:
                    pl = am.AnPlayer(track, cfg, session.write_raw)
                    pl.start(0.0)
                    ctx.update(mode="playing", player=pl, hist=[])
            pl = ctx["player"]
            if ctx["mode"] == "playing":
                session.touch()
                if pl.tick():
                    await session.flush()
                if pl.ended:
                    stop_play("Finished playing - press 1 to play again")
            if ctx["mode"] == "playing" and now - last_draw > 0.12:
                ctx["hist"].append(pl.current_notes())
                del ctx["hist"][:-3]
            if now - last_draw > 0.25 or (session.cols, session.rows) != size:
                size = (session.cols, session.rows)
                g = session.new_grid()
                draw(g)
                await session.present(g)
                last_draw = now
            k = await next_key(session, 0.1 if ctx["mode"] != "idle" else 0.5)
            if k is None:
                continue
            last_draw = 0.0                                   # redraw right after any key
            playing = ctx["mode"] == "playing"
            if is_quit_key(k):
                await ask_quit(session, draw)
            elif k == "ESC":
                if ctx["mode"] != "idle":
                    stop_play("Stopped")
                else:
                    return back
            elif k == "SPACE" and playing:
                pl.toggle()
            elif k in ("LEFT", "RIGHT") and playing:
                pl.seek_by((-1 if k == "LEFT" else 1) * float(cfg.anmusic_seek_seconds))
            elif k == "LEFT":
                sel = (sel - 1) % len(buttons)
            elif k in ("RIGHT", "TAB"):
                sel = (sel + 1) % len(buttons)
            elif k in ("1", "2", "3", "ENTER"):
                act = sel if k == "ENTER" else int(k) - 1
                if act == 0:
                    if ctx["mode"] != "idle":
                        stop_play("Stopped")
                    else:
                        nxt = await ask_play()
                        if nxt:
                            return nxt
                elif act == 1:
                    stop_play()
                    return ("download", song_id, back)
                else:
                    stop_play()
                    return back
    finally:
        if ctx["cancel"] is not None:
            ctx["cancel"].set()
        session.busy = False


# ==================================================================== download (convert -> ZMODEM)
def progress_row(g, pct, label, done=False):
    """The top-row bar: the highest character-grid row of the screen."""
    C = g.cols
    g.fill(0, 0, 1, C, bg=LGREEN if done else YELLOW, fg=BLACK)
    head = f" {label} "
    bw = max(4, C - len(head) - 8)
    g.text(0, 0, head, BLACK, LGREEN if done else YELLOW)
    g.text(0, len(head), "[" + bar_cells(pct, bw) + "]", BLACK, LGREEN if done else YELLOW)
    g.text(0, len(head) + bw + 2, f"{int(pct):3d}%", BLACK, LGREEN if done else YELLOW)


def ansi_progress_bytes(cols, pct, label):
    """The same bar as raw ANSI for in-band use between ZMODEM windows: save cursor, home,
    black-on-yellow text, restore cursor. Contains no '*' (ZPAD) and no CAN (0x18) bytes,
    so a ZMODEM receiver that sees it as line noise cannot mistake it for a frame."""
    head = f" {label} "
    bw = max(4, cols - len(head) - 8)
    text = (head + "[" + bar_cells(pct, bw) + "] " + f"{int(pct):3d}%").ljust(cols - 1)[:cols - 1]
    return b"\x1b[s\x1b[1;1H\x1b[0;30;43m" + text.encode("ascii", "replace") + b"\x1b[0m\x1b[u"


async def page_download(session, song_id, back):
    app, cfg = session.app, session.cfg
    song = await asyncio.to_thread(app.db.get_song, song_id)
    if not song:
        return back
    if not app.converter:
        await message_overlay(session, ["Downloads are unavailable:", "ffmpeg was not found on the server"], seconds=4)
        return ("song", song_id, back)
    name = tt_media.download_name(song, bool(cfg.zmodem_ascii_filenames))
    title = fit(f"{asc(song.get('artist'), '?')} - {asc(song.get('title'), '?')}", session.cols - 6)
    plan = app.converter.plan(song)

    # ---------------- 1. convert (skipped when cached / already a low-bitrate VBR mp3)
    cancel = threading.Event()
    prog = {"pct": 0.0}
    task = asyncio.ensure_future(asyncio.to_thread(app.converter.prepare, song, lambda p: prog.update(pct=p), cancel))
    try:
        while not task.done():
            def draw(g):
                chrome(g, session, "Download")
                progress_row(g, prog["pct"], "CONVERTING", False)
                g.center(3, title, TITLE, BLACK)
                g.center(5, "Converting to 64 kbps MP3 (VBR, fast mode)..." if plan == "convert"
                         else "Using the saved 64 kbps MP3...", WHITE, BLACK)
                g.center(7, f"file name: {name}", HINT, BLACK)
                g.center(9, "ESC cancel   Q quit", HINT, BLACK)
                hint(g, "converting... ESC cancel")
            g = session.new_grid()
            draw(g)
            await session.present(g)
            k = await next_key(session, 0.15)
            session.touch()
            if k == "ESC":
                cancel.set()
                return ("song", song_id, back)
            if is_quit_key(k):
                await ask_quit(session, draw)
        try:
            path, how = task.result()
        except tt_media.Cancelled:
            return ("song", song_id, back)
        except Exception as e:
            await message_overlay(session, ["Could not prepare the MP3", asc(str(e))[:60]], seconds=None)
            return ("song", song_id, back)
        data = await asyncio.to_thread(lambda: open(path, "rb").read())
    finally:
        cancel.set() if not task.done() else None

    # ---------------- 2. the ZMODEM transfer
    petscii = session.petscii
    size = len(data)
    state = {"pct": 0.0, "acked": 0}

    def on_safe_point(s):
        state["acked"], state["pct"] = s.acked, 100.0 * s.acked / max(1, s.size)
        if petscii or not cfg.zmodem_inject_progress:
            return None
        return ansi_progress_bytes(session.cols, state["pct"], "DOWNLOADING")

    def waiting_screen(g, pct=0.0, label="WAITING FOR YOUR TERMINAL"):
        chrome(g, session, "Download")
        progress_row(g, pct, label, False)
        g.center(3, title, TITLE, BLACK)
        g.center(5, f"{name}   {size // 1024} KB", WHITE, BLACK)
        g.center(7, "Your terminal should now ask where to save the file.", WHITE, BLACK)
        g.center(8, "SyncTERM opens its ZMODEM download dialog by itself;", HINT, BLACK)
        g.center(9, "if not, use its Download / ZModem command.", HINT, BLACK)
        g.center(11, "ESC cancels (before the transfer starts)", HINT, BLACK)
        hint(g, "waiting for the terminal...  ESC cancel")

    g = session.new_grid()
    waiting_screen(g)
    await session.present(g, force=True)      # drawn BEFORE the invitation: nothing is drawn once it is out
    await session.flush()

    sender = ZmodemSender(
        send=session.write_binary, name=name, data=data, block=int(cfg.zmodem_block_size),
        window=int(cfg.zmodem_window_kb) * 1024, escape_all=bool(cfg.zmodem_escape_ctrl),
        use_crc32=bool(cfg.zmodem_crc32), log=lambda m: session.rawlog.log(session.ip, "zmodem", m),
        start_timeout=float(cfg.zmodem_start_timeout_seconds), stall_timeout=float(cfg.zmodem_stall_timeout_seconds),
        on_safe_point=on_safe_point, rz_prefix=bool(cfg.zmodem_rz_prefix))
    if petscii:
        sender.inject_enabled = False
    cancelled_by_user = False
    await session.start_zmodem(sender)
    try:
        while not sender.done:
            if session.closed:
                raise ConnectionError("closed during download")
            session.touch()
            sender.poll()
            k = session.try_key()
            if k is not None and not sender.started and (k == "ESC" or is_quit_key(k)):
                cancelled_by_user = True
                sender.cancel("cancelled before the transfer began")
                break
            await asyncio.sleep(0.05)
        if sender.finished:
            await asyncio.sleep(0.3)           # let the terminal finish its own "transfer complete" handling
    finally:
        session.stop_zmodem()
        session.keys.clear()
        session.presenter.reset()              # the terminal drew its own transfer window: repaint everything
        session.busy = False
        session.touch()

    # ---------------- 3. DONE / failed screen with the button back to the song
    ok = sender.finished and not sender.skipped
    if cancelled_by_user:
        return ("song", song_id, back)
    sel = 0
    reason = sender.failed or ("your terminal skipped the file" if sender.skipped else "")

    def draw_done(g):
        chrome(g, session, "Download")
        if ok:
            progress_row(g, 100.0, "DONE", True)
            g.center(3, title, TITLE, BLACK)
            g.center(5, "Done! Saved by your terminal as:", GREEN, BLACK)
            g.center(6, name, WHITE, BLACK)
            g.center(7, f"{size // 1024} KB - 64 kbps MP3", HINT, BLACK)
        else:
            progress_row(g, 100.0 * sender.acked / max(1, size), "FAILED", False)
            g.center(3, title, TITLE, BLACK)
            g.center(5, "The download did not complete", LRED, BLACK)
            for i, l in enumerate(wrap(reason or "unknown reason", session.cols - 8, 3)):
                g.center(6 + i, l, WHITE, BLACK)
        y = 11
        x = center_x(session.cols, 24)
        draw_button(g, y, x, "1 BACK TO THE SONG", sel == 0, 22)
        draw_button(g, y + 2, x, "2 DOWNLOAD AGAIN" if not ok else "2 DOWNLOAD AGAIN ", sel == 1, 22)
        hint(g, "ENTER select  1-2 pick  ESC back to the song  Q quit")

    while True:
        g = session.new_grid()
        draw_done(g)
        await session.present(g, force=True)
        k = await next_key(session, 0.5)
        if k is None:
            continue
        if k in ("UP", "DOWN", "TAB", "LEFT", "RIGHT"):
            sel = 1 - sel
        elif k in ("1", "ESC") or (k == "ENTER" and sel == 0):
            return ("song", song_id, back)
        elif k == "2" or (k == "ENTER" and sel == 1):
            return ("download", song_id, back)
        elif is_quit_key(k):
            await ask_quit(session, draw_done)


# ==================================================================== state table
STATE_TABLE.update({
    "auto_detect": page_auto_detect,
    "choose_terminal": page_choose_terminal,
    "post_detect": page_post_detect,
    "home": page_home,
    "search": page_search,
    "browse": page_browse,
    "values": page_values,
    "songs": page_songs,
    "song": page_song,
    "download": page_download,
})
