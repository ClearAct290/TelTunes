# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
TelTunes - per-connection session: telnet I/O, key parsing, ZMODEM hand-over.

Adapted from TelChatter's tc_session.py (same author, GPL-3.0-or-later): telnet
negotiation (NAWS, TTYPE), the lone-ESC-vs-arrow-key timeout trick, PETSCII cursor
bytes, the raw-traffic debug log and the "wire belongs to ZMODEM" switch. Accounts and
NEW-ENVIRON preset logins were removed - TelTunes has no logins.

New here: ``write_binary`` (telnet IAC-doubling for ZMODEM payloads: this time WE are the
sender, so every literal 0xFF we emit must go out as 0xFF 0xFF).
"""
import asyncio
import binascii
import threading
import time
from collections import deque

from tt_render import Grid, Presenter


class RawLogger:
    """Timestamped, per-IP plain-text log of raw client traffic (off by default)."""

    def __init__(self, path, enabled=False, max_dump=256):
        self.path = path
        self.enabled = bool(enabled) and bool(path)
        self.max_dump = max(16, int(max_dump))
        self._lock = threading.Lock()
        self._fh = None
        if self.enabled:
            try:
                self._fh = open(path, "a", encoding="utf-8", buffering=1)
            except OSError:
                self.enabled = False

    def hexdump(self, data):
        n = len(data)
        if n <= self.max_dump:
            head, tail, skipped = data, b"", 0
        else:
            half = self.max_dump // 2
            head, tail, skipped = data[:half], data[-half:], n - 2 * half

        def fmt(b):
            h = binascii.hexlify(b).decode("ascii")
            pairs = " ".join(h[i:i + 2] for i in range(0, len(h), 2))
            ascii_ = "".join(chr(c) if 32 <= c < 127 else "." for c in b)
            return f"{pairs}  |{ascii_}|"

        if not tail:
            return f"{n}B: {fmt(head)}"
        return f"{n}B: {fmt(head)} ... [{skipped}B omitted] ... {fmt(tail)}"

    def log(self, ip, tag, msg):
        if not self.enabled or self._fh is None:
            return
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{ip}] {tag}: {msg}\n"
        try:
            with self._lock:
                self._fh.write(line)
        except OSError:
            self.enabled = False


class _NullRawLogger:
    enabled = False

    def hexdump(self, data):
        return f"{len(data)}B"

    def log(self, ip, tag, msg):
        pass


NULL_RAWLOG = _NullRawLogger()

IAC, DONT, DO, WONT, WILL, SB, SE = 255, 254, 253, 252, 251, 250, 240
OPT_BINARY, OPT_ECHO, OPT_SGA, OPT_TTYPE, OPT_NAWS = 0, 1, 3, 24, 31

PET_DOWN, PET_UP, PET_RIGHT, PET_LEFT, PET_DEL = 0x11, 0x91, 0x1D, 0x9D, 0x14
PET_CRSR = {PET_DOWN: "DOWN", PET_UP: "UP", PET_RIGHT: "RIGHT", PET_LEFT: "LEFT", PET_DEL: "BACKSPACE"}
PETSCII_TTYPES = ("PETSCII", "C64", "CBM", "C64TERM")


class Nav(Exception):
    """Raised to jump to a different screen/state."""

    def __init__(self, state):
        self.state = state


class Session:
    def __init__(self, app, reader, writer, ip):
        self.app = app
        self.cfg = app.cfg
        self.reader, self.writer, self.ip = reader, writer, ip
        self.cols = int(app.cfg.server_default_cols)
        self.rows = int(app.cfg.server_default_rows)
        self.term_mode = "ansi"
        self.petscii = False
        self.skipped = 0
        self.chosen = False
        self.in_app = False            # True once past terminal detection (stops PETSCII second-guessing)
        self.naws_seen = False
        self.cpr_seen = False          # client answered our ESC[6n probe (=> a real ANSI terminal)
        self.ttype_seen = ""
        self.color_mode = str(app.cfg.display_color_mode)
        self.presenter = self._make_presenter(False)
        self.keys = deque()
        self.key_ev = asyncio.Event()
        self.closed = False
        self.inbuf = b""
        self.after_cr = False
        self.refused = set()
        self.rtask = None
        self.connected_at = time.monotonic()
        self.last_input_at = time.monotonic()
        self.busy = False              # a song is playing / a download runs: never idle-kicked
        # ZMODEM transfer in progress: an object with start()/feed(bytes) -> stray bytes, or None.
        self.zmodem = None
        self._zm_carry = b""
        self._zm_known_opts = frozenset((OPT_BINARY, OPT_ECHO, OPT_SGA, OPT_TTYPE, OPT_NAWS))
        self.rawlog = getattr(app, "rawlog", None) or NULL_RAWLOG
        self.rawlog.log(self.ip, "connect", "new session")

    # ---------------------------------------------------------- low level io
    def _make_presenter(self, petscii):
        c = self.cfg
        if petscii:
            return Presenter(True, "16", rate=c.display_commodore_rate_limit_bytes,
                             gap=c.display_delta_gap_merge, full_refresh=c.display_full_refresh_seconds)
        return Presenter(False, self.color_mode, rate=c.display_rate_limit_bytes,
                         gap=c.display_delta_gap_merge, full_refresh=c.display_full_refresh_seconds)

    def write_raw(self, b):
        try:
            self.writer.write(bytes(b))
        except Exception:
            self.closed = True

    def write_binary(self, b):
        """Telnet-safe write of arbitrary binary (ZMODEM): a literal 0xFF is sent as IAC IAC."""
        self.write_raw(bytes(b).replace(b"\xff", b"\xff\xff"))

    async def flush(self):
        try:
            await asyncio.wait_for(self.writer.drain(), 30)
        except (asyncio.TimeoutError, Exception):
            self.closed = True

    def new_grid(self):
        return Grid(self.rows, self.cols)

    async def present(self, g, force=False):
        if self.closed:
            return
        if self.zmodem is not None:
            # While a ZMODEM transfer is attached the wire belongs to the protocol: a screen
            # redraw here would land in the middle of a frame. The page redraws afterwards.
            return
        if not force:
            try:
                pending = self.writer.transport.get_write_buffer_size()
            except Exception:
                pending = 0
            limit = int((self.cfg.display_commodore_rate_limit_bytes if self.petscii
                         else self.cfg.display_rate_limit_bytes) * 0.25)
            if pending > limit and self.skipped < 4:
                self.skipped += 1
                return
        self.skipped = 0
        data = self.presenter.encode(g, force=force)
        if data:
            self.write_raw(data)
            await self.flush()

    def set_petscii(self):
        self.term_mode = "petscii"
        self.petscii = True
        self.cols = int(self.cfg.server_commodore_cols)
        self.rows = int(self.cfg.server_commodore_rows)
        self.presenter = self._make_presenter(True)
        self.rawlog.log(self.ip, "term", f"-> petscii (ttype={self.ttype_seen!r} naws={self.naws_seen} cpr={self.cpr_seen})")

    def set_ansi(self):
        self.term_mode = "ansi"
        self.petscii = False
        self.presenter = self._make_presenter(False)
        self.rawlog.log(self.ip, "term", f"-> ansi (ttype={self.ttype_seen!r} naws={self.naws_seen} cpr={self.cpr_seen})")

    def clear_raw(self):
        if self.petscii:
            self.write_raw(bytes([0x93]))
        else:
            self.write_raw(b"\x1b[0m\x1b[2J\x1b[H")

    def uptime_seconds(self):
        return time.monotonic() - self.connected_at

    def idle_seconds(self):
        return time.monotonic() - self.last_input_at

    def touch(self):
        """Count as activity (a playing song or running download is not 'idle')."""
        self.last_input_at = time.monotonic()

    # ---------------------------------------------------------- telnet / keys
    def on_negotiate(self, cmd, opt):
        if cmd == WILL and opt == OPT_TTYPE:
            self.write_raw([IAC, SB, OPT_TTYPE, 1, IAC, SE])
            return
        if cmd == DO and opt == OPT_NAWS:
            return
        if opt in (OPT_BINARY, OPT_ECHO, OPT_SGA, OPT_TTYPE, OPT_NAWS) or opt in self.refused:
            return
        self.refused.add(opt)
        if cmd == DO:
            self.write_raw([IAC, WONT, opt])
        elif cmd == WILL:
            self.write_raw([IAC, DONT, opt])

    def on_sb(self, d):
        if not d:
            return
        if d[0] == OPT_NAWS and len(d) >= 5 and self.term_mode != "petscii":
            w = (d[1] << 8) | d[2]
            h = (d[3] << 8) | d[4]
            if w > 0 and h > 0:
                self.naws_seen = True
                self.cols, self.rows = max(40, min(w, 240)), max(14, min(h, 100))
                self.presenter.reset()
        elif d[0] == OPT_TTYPE and len(d) >= 2 and d[1] == 0:
            try:
                self.ttype_seen = d[2:].decode("ascii", "replace").upper()
                self.rawlog.log(self.ip, "ttype", repr(self.ttype_seen))
            except Exception:
                pass

    def emit_key(self, k):
        if len(self.keys) < 128:
            self.keys.append((k, time.monotonic()))
            self.key_ev.set()

    def parse(self, data):
        if self.zmodem is not None:
            self._parse_zmodem(data)
            return
        self._parse_keys(data)

    def _parse_keys(self, data):
        if data:
            self.rawlog.log(self.ip, "recv", self.rawlog.hexdump(data))
        buf = self.inbuf + data
        i, n = 0, len(buf)
        while i < n:
            b = buf[i]
            if b == IAC:
                if i + 1 >= n:
                    break
                c = buf[i + 1]
                if c in (WILL, WONT, DO, DONT):
                    if i + 2 >= n:
                        break
                    self.on_negotiate(c, buf[i + 2])
                    i += 3
                elif c == SB:
                    j = buf.find(bytes([IAC, SE]), i + 2)
                    if j < 0:
                        break
                    self.on_sb(buf[i + 2:j])
                    i = j + 2
                else:
                    i += 2
                continue
            if b in PET_CRSR:
                if (b in (0x91, 0x9D) and self.term_mode == "ansi" and not self.in_app
                        and (i == 0 or buf[i - 1] < 0x80)):
                    # UP / LEFT from a real C64 keyboard: high-bit bytes a 7-bit ANSI terminal never
                    # sends. We guessed wrong about the terminal - switch to PETSCII.
                    self.set_petscii()
                    self.clear_raw()
                self.emit_key(PET_CRSR[b])
                i += 1
                self.after_cr = False
                continue
            if self.term_mode == "petscii" and 0xC1 <= b <= 0xDA:
                self.emit_key(chr(b - 0x80))
                i += 1
                self.after_cr = False
                continue
            if b == 27:
                if i + 1 >= n:
                    break
                c = buf[i + 1]
                if c in (ord("["), ord("O")):
                    j = i + 2
                    while j < n and not (0x40 <= buf[j] <= 0x7E):
                        j += 1
                    if j >= n:
                        break
                    fin = chr(buf[j])
                    k = {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT", "H": "HOME", "F": "END"}.get(fin)
                    if fin == "~" and c == ord("["):
                        num = bytes(buf[i + 2:j]).decode("ascii", "ignore")
                        k = {"5": "PGUP", "6": "PGDN", "1": "HOME", "4": "END", "7": "HOME", "8": "END"}.get(num)
                    if k:
                        self.emit_key(k)
                    elif fin == "R" and c == ord("["):
                        self.cpr_seen = True
                    i = j + 1
                else:
                    self.emit_key("ESC")
                    i += 1
                self.after_cr = False
                continue
            i += 1
            if b in (13, 10):
                if b == 10 and self.after_cr:
                    self.after_cr = False
                    continue
                self.after_cr = (b == 13)
                self.emit_key("ENTER")
                continue
            if b == 0 and self.after_cr:
                self.after_cr = False
                continue
            self.after_cr = False
            if b in (8, 127):
                self.emit_key("BACKSPACE")
            elif b == 9:
                self.emit_key("TAB")
            elif b == 32:
                self.emit_key("SPACE")
            elif 32 < b < 127:
                self.emit_key(chr(b))
        self.inbuf = buf[i:]

    def _parse_zmodem(self, data):
        """While a ZMODEM transfer is attached, undo only the telnet framing that is certain
        (IAC IAC, IAC SB..SE, IAC WILL/WONT/DO/DONT for options we know) and hand every
        other byte to the transfer object untouched - see TelChatter's notes: in telnet
        BINARY mode a lone 0xFF is ordinary data."""
        buf = self._zm_carry + data
        self._zm_carry = b""
        out = bytearray()
        i, n = 0, len(buf)
        while i < n:
            b = buf[i]
            if b != IAC:
                out.append(b)
                i += 1
                continue
            if i + 1 >= n:
                self._zm_carry = bytes(buf[i:])
                break
            c = buf[i + 1]
            if c == IAC:
                out.append(IAC)
                i += 2
                continue
            if c in (WILL, WONT, DO, DONT) and i + 2 < n and buf[i + 2] in self._zm_known_opts:
                self.on_negotiate(c, buf[i + 2])
                i += 3
                continue
            if c == SB and i + 2 < n and buf[i + 2] in self._zm_known_opts:
                j = buf.find(bytes([IAC, SE]), i + 2)
                if j < 0:
                    self._zm_carry = bytes(buf[i:])
                    break
                self.on_sb(buf[i + 2:j])
                i = j + 2
                continue
            out.append(b)
            i += 1
        if not out:
            return
        self.rawlog.log(self.ip, "zmodem-recv", self.rawlog.hexdump(bytes(out)))
        zm = self.zmodem
        if zm is None:
            return
        stray = zm.feed(bytes(out))
        if stray:
            stray = stray.replace(b"rz\r", b"")
            self._parse_keys(stray)

    async def start_zmodem(self, xfer):
        """Attach `xfer` (an object with start() and feed()) so parse() feeds it the wire."""
        self.zmodem = xfer
        self.keys.clear()
        self.inbuf = b""
        self._zm_carry = b""
        self.rawlog.log(self.ip, "zmodem-start", "transfer attached")
        xfer.start()
        await self.flush()

    def stop_zmodem(self):
        self.zmodem = None
        self._zm_carry = b""
        self.rawlog.log(self.ip, "zmodem-stop", "transfer detached")

    async def _read_loop(self):
        try:
            while True:
                lone_esc = self.inbuf == b"\x1b"
                try:
                    data = await asyncio.wait_for(self.reader.read(65536), 0.06 if lone_esc else None)
                except asyncio.TimeoutError:
                    self.inbuf = b""
                    self.emit_key("ESC")
                    continue
                if not data:
                    break
                self.parse(data)
        except (ConnectionError, OSError):
            pass
        finally:
            self.closed = True
            self.key_ev.set()

    def try_key(self):
        if self.keys:
            return self.keys.popleft()[0]
        return None

    async def get_key(self, timeout=None):
        """Returns a key name / character, or None on timeout."""
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.keys:
                k, _t = self.keys.popleft()
                self.last_input_at = time.monotonic()
                return k
            if self.closed:
                raise ConnectionError("closed")
            rem = None if end is None else end - time.monotonic()
            if rem is not None and rem <= 0:
                return None
            self.key_ev.clear()
            try:
                await asyncio.wait_for(self.key_ev.wait(), 5 if rem is None else min(rem, 5))
            except asyncio.TimeoutError:
                pass

    # ---------------------------------------------------------- lifecycle
    async def run(self):
        self.write_raw([IAC, WILL, OPT_ECHO, IAC, WILL, OPT_SGA, IAC, WILL, OPT_BINARY, IAC, DO, OPT_BINARY,
                        IAC, DO, OPT_NAWS, IAC, DO, OPT_TTYPE])
        await self.flush()
        self.rtask = asyncio.ensure_future(self._read_loop())
        await asyncio.sleep(float(self.cfg.server_negotiate_wait))
        state = ("auto_detect",)
        while True:
            try:
                fn = STATE_TABLE[state[0]]
                state = await fn(self, *state[1:])
            except Nav as nv:
                state = nv.state
            except ConnectionError:
                raise
            except Exception:
                import logging
                logging.getLogger("teltunes").exception("[%s] session error", self.ip)
                state = ("choose_terminal",) if not self.chosen else ("home",)

    async def close(self):
        if self.rtask:
            self.rtask.cancel()
        try:
            self.clear_raw()
            await asyncio.wait_for(self.writer.drain(), 2)
        except Exception:
            pass
        try:
            self.writer.close()
        except Exception:
            pass


# STATE_TABLE is filled in by tt_screens (avoids a circular import at module load)
STATE_TABLE = {}
