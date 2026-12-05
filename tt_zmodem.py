# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
TelTunes - ZMODEM *sender* (server -> client file download).

TelChatter only had a ZMODEM receiver (client -> server upload). This is the same
protocol run the other way round: the BBS offers a file with ZRQINIT, the terminal
(SyncTERM, Qodem, Tera Term, lrzsz ``rz`` ...) pops up its own "where do I save this"
dialog, answers ZRINIT, and the file then flows as CRC-checked sub-packets. A damaged
block is re-requested by the terminal (ZRPOS) and re-sent from the right offset.

Pure protocol: bytes in, bytes out, no sockets, no asyncio, so it can be unit-tested
against a receiver directly:

    zs = ZmodemSender(send=write_binary, name="song.mp3", data=mp3_bytes)
    zs.start()                    # sends ZRQINIT
    stray = zs.feed(bytes_from_terminal)
    zs.poll()                     # call ~20x/second: timeouts + resend of ZRQINIT
    zs.done / zs.finished / zs.failed / zs.acked / zs.size

Flow control: the file is sent in *windows* (default 32 KB). The last sub-packet of a
window is ZCRCW ("I will wait for your ZACK"), so after every window the sender is
silent and the terminal is idle between frames - the one safe moment to slip a progress
bar update into the stream (``on_safe_point``). If a terminal ever answers such an update
with a ZNAK / retransmit request, updates switch themselves off for the rest of the
transfer (``inject_enabled``), so a fussy terminal costs the progress bar, never the file.

Telnet's 0xFF doubling is NOT done here: hand in a ``send`` that does it
(Session.write_binary).
"""
import binascii
import re
import time
import zlib

ZPAD, ZDLE = 0x2A, 0x18
ZBIN, ZHEX, ZBIN32 = 0x41, 0x42, 0x43

(ZRQINIT, ZRINIT, ZSINIT, ZACK, ZFILE, ZSKIP, ZNAK, ZABORT, ZFIN, ZRPOS, ZDATA, ZEOF, ZFERR,
 ZCRC, ZCHALLENGE, ZCOMPL, ZCAN, ZFREECNT, ZCOMMAND, ZSTDERR) = range(20)

FRAME_NAMES = ("ZRQINIT", "ZRINIT", "ZSINIT", "ZACK", "ZFILE", "ZSKIP", "ZNAK", "ZABORT", "ZFIN",
               "ZRPOS", "ZDATA", "ZEOF", "ZFERR", "ZCRC", "ZCHALLENGE", "ZCOMPL", "ZCAN",
               "ZFREECNT", "ZCOMMAND", "ZSTDERR")

ZCRCE, ZCRCG, ZCRCQ, ZCRCW = 0x68, 0x69, 0x6A, 0x6B

# capability flags in the last (ZF0) byte of a receiver's ZRINIT
CANFDX, CANOVIO, CANBRK, CANCRY, CANLZW, CANFC32, ESCCTL, ESC8 = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80

CAN5 = b"\x18" * 5
CANIT = b"\x18" * 8 + b"\x08" * 8            # "abort the transfer" string senders/receivers understand
_ALWAYS_ESCAPED = (0x18, 0x10, 0x90, 0x11, 0x91, 0x13, 0x93)
_AT_CR = re.compile(rb"([@\xc0])\r")
_XOFF_SET = frozenset((0x11, 0x13, 0x91, 0x93))


def hex_header(ftype, data=0):
    """``**<ZDLE>B`` + 14 lowercase hex digits (type, 4 data bytes, CRC-16) + CR + LF|0x80
    (+ XON except after ZFIN/ZACK), exactly as lrzsz writes them."""
    if isinstance(data, int):
        data = (data & 0xFFFFFFFF).to_bytes(4, "little")
    body = bytes([ftype]) + bytes(data)
    crc = binascii.crc_hqx(body, 0)
    out = b"**\x18B" + binascii.hexlify(body + crc.to_bytes(2, "big")) + b"\r\x8a"
    if ftype not in (ZFIN, ZACK):
        out += b"\x11"
    return out


def _unesc(c):
    if c == 0x6C:
        return 0x7F
    if c == 0x6D:
        return 0xFF
    if (c & 0x60) == 0x40:
        return c ^ 0x40
    return None


class _Bad(Exception):
    pass


def _read_escaped(buf, i, count):
    """Decode `count` ZDLE-escaped bytes from buf[i:] -> (bytes, next_i) or None if the buffer
    ends first. Raises _Bad on an impossible escape."""
    out = bytearray()
    n = len(buf)
    while len(out) < count:
        if i >= n:
            return None
        c = buf[i]
        i += 1
        if c == ZDLE:
            if i >= n:
                return None
            v = _unesc(buf[i])
            i += 1
            if v is None:
                raise _Bad()
            out.append(v)
        elif c not in _XOFF_SET:
            out.append(c)
    return bytes(out), i


class ZmodemSender:
    def __init__(self, send, name, data, mtime=None, mode=0o100644, block=1024, window=32768,
                 escape_all=False, use_crc32=True, log=None, clock=time.monotonic,
                 start_timeout=300.0, stall_timeout=60.0, zrqinit_interval=8.0,
                 on_safe_point=None, rz_prefix=False):
        self._send = send
        self.name = name
        self.data = bytes(data)
        self.size = len(self.data)
        self.mtime = int(mtime if mtime is not None else time.time())
        self.mode = int(mode)
        self.block = max(64, min(int(block), 8192))
        self.window = max(self.block, int(window))
        self.cfg_crc32 = bool(use_crc32)
        self.escape_all = bool(escape_all)
        self.crc32 = False                    # decided when the terminal's ZRINIT says CANFC32
        self._logf = log or (lambda m: None)
        self.clock = clock
        self.start_timeout = float(start_timeout)
        self.stall_timeout = float(stall_timeout)
        self.zrqinit_interval = float(zrqinit_interval)
        self.on_safe_point = on_safe_point
        self.inject_enabled = on_safe_point is not None
        self._inj_pending = False             # bytes were injected and the next ZACK has not come yet
        self.rz_prefix = bool(rz_prefix)

        self.rx = bytearray()
        self.state = "idle"                   # idle | start | zfile | data | eof | fin | done
        self.started = False                  # the terminal answered (a ZMODEM header was seen)
        self.finished = False                 # ZFIN exchanged and the whole file was accepted
        self.skipped = False
        self.failed = ""
        self.acked = 0                        # bytes the terminal has confirmed
        self.sent_end = 0                     # end offset of the window currently in flight
        self.windows_sent = 0
        self.retransmits = 0
        self.last_rx = clock()
        self._t_state = clock()
        self._last_zrqinit = -1e9
        self._last_zfile = -1e9
        self._can_tail = b""
        self._last_at = False
        self._rx_buflen = 0
        self._build_table()

    # ------------------------------------------------------------------ helpers
    def _log(self, msg):
        try:
            self._logf(msg)
        except Exception:
            pass

    def _set_state(self, st):
        self.state = st
        self._t_state = self.clock()

    @property
    def done(self):
        return self.finished or bool(self.failed) or self.state == "done"

    def _fail(self, reason):
        if not self.failed and not self.finished:
            self.failed = reason
            self._log(f"FAILED: {reason}")
        self._set_state("done")

    def _build_table(self):
        tab = []
        for c in range(256):
            if self.escape_all and c == 0x7F:
                tab.append(bytes([ZDLE, 0x6C]))
            elif self.escape_all and c == 0xFF:
                tab.append(bytes([ZDLE, 0x6D]))
            elif c in _ALWAYS_ESCAPED or (self.escape_all and (c & 0x60) == 0):
                tab.append(bytes([ZDLE, c ^ 0x40]))
            else:
                tab.append(bytes([c]))
        self._tab = tab

    def _esc(self, data):
        out = b"".join(map(self._tab.__getitem__, data))
        out = _AT_CR.sub(b"\\1\x18M", out)               # CR after '@' is always escaped (telnet "@ CR")
        if self._last_at and out[:1] == b"\r":
            out = b"\x18M" + out[1:]
        if out:
            self._last_at = out[-1] in (0x40, 0xC0)
        return out

    def _bin_hdr(self, ftype, pos=0):
        body = bytes([ftype]) + (pos & 0xFFFFFFFF).to_bytes(4, "little")
        if self.crc32:
            tail = zlib.crc32(body).to_bytes(4, "little")
        else:
            tail = binascii.crc_hqx(body, 0).to_bytes(2, "big")
        return bytes([ZPAD, ZDLE, ZBIN32 if self.crc32 else ZBIN]) + self._esc(body + tail)

    def _sub(self, data, term):
        if self.crc32:
            crc = zlib.crc32(bytes([term]), zlib.crc32(data)).to_bytes(4, "little")
        else:
            crc = binascii.crc_hqx(bytes([term]), binascii.crc_hqx(data, 0)).to_bytes(2, "big")
        return self._esc(data) + bytes([ZDLE, term]) + self._esc(crc)

    def _tx(self, data, note=""):
        self._log(f"tx {note} ({len(data)}B)")
        self._send(data)

    # ------------------------------------------------------------------ public API
    def start(self):
        """Offer the file: (optional "rz\\r") + ZRQINIT. A ZMODEM-aware terminal now opens its
        own download dialog by itself."""
        self._set_state("start")
        if self.rz_prefix:
            self._send(b"rz\r")
        self._send_zrqinit()

    def _send_zrqinit(self):
        self._last_zrqinit = self.clock()
        self._tx(hex_header(ZRQINIT, 0), "ZRQINIT")

    def cancel(self, reason="cancelled"):
        if not self.done:
            self._send(CANIT)
            self._fail(reason)

    def poll(self):
        """Timeouts and the repeated invitation. Call about every 50 ms."""
        if self.done:
            return
        now = self.clock()
        if self.state == "start":
            if now - self._t_state > self.start_timeout:
                self._fail("timed out waiting for your terminal to accept the download")
            elif now - self._last_zrqinit >= self.zrqinit_interval:
                self._send_zrqinit()
        elif self.state == "zfile":
            if now - self.last_rx > self.start_timeout:
                self._fail("timed out waiting for your terminal to accept the file")
        elif self.state == "fin":
            if now - self._t_state > 5.0:          # the file is complete; a missing final ZFIN is harmless
                self._send(b"OO")
                self.finished = not self.skipped
                self._set_state("done")
        elif self.state in ("data", "eof"):
            if now - self.last_rx > self.stall_timeout:
                self._fail("transfer stalled (no answer from your terminal)")

    def feed(self, data):
        """Bytes from the terminal. Returns bytes that were NOT part of the ZMODEM talk before
        the terminal had answered (ordinary keystrokes such as ESC)."""
        if not data:
            return b""
        self.last_rx = self.clock()
        probe = self._can_tail + bytes(data)
        self._can_tail = probe[-4:]
        if CAN5 in probe and not self.done:
            self._log("rx 5x CAN")
            self.rx.clear()
            self._fail("cancelled by your terminal")
            return b""
        if self.done:
            return b""
        self.rx += data
        stray = bytearray()
        while self.rx and not self.done:
            if not self._scan_header(stray):
                break
        return bytes(stray)

    # ------------------------------------------------------------------ parsing the terminal's frames
    def _noise(self, chunk, stray):
        if not self.started:
            stray += chunk

    def _scan_header(self, stray):
        buf = self.rx
        p = buf.find(b"*")
        if p < 0:
            self._noise(buf, stray)
            buf.clear()
            return False
        if p:
            self._noise(buf[:p], stray)
            del buf[:p]
        n = len(buf)
        q = 0
        while q < n and buf[q] == ZPAD:
            q += 1
        if q >= n:
            return False
        if buf[q] != ZDLE:
            self._noise(buf[:q], stray)
            del buf[:q]
            return True
        if q + 1 >= n:
            return False
        fmt = buf[q + 1]
        start = q + 2
        if fmt == ZHEX:
            if n < start + 14:
                return False
            try:
                raw = binascii.unhexlify(bytes(buf[start:start + 14]))
            except (binascii.Error, ValueError):
                del buf[:start]
                return True
            body, got = raw[:5], int.from_bytes(raw[5:], "big")
            if binascii.crc_hqx(body, 0) != got:
                self._log("rx hex header CRC mismatch (ignored)")
                del buf[:start]
                return True
            del buf[:start + 14]
            self._on_header(body[0], bytes(body[1:5]))
            return True
        if fmt in (ZBIN, ZBIN32):
            clen = 2 if fmt == ZBIN else 4
            try:
                res = _read_escaped(buf, start, 5 + clen)
            except _Bad:
                del buf[:start]
                return True
            if res is None:
                return False
            data, end = res
            body, tail = data[:5], data[5:]
            ok = (binascii.crc_hqx(body, 0) == int.from_bytes(tail, "big")) if fmt == ZBIN \
                else (zlib.crc32(body) == int.from_bytes(tail, "little"))
            if not ok:
                self._log("rx binary header CRC mismatch (ignored)")
                del buf[:start]
                return True
            del buf[:end]
            self._on_header(body[0], body[1:5])
            return True
        del buf[:q + 1]
        return True

    # ------------------------------------------------------------------ protocol state machine
    def _injection_suspect(self, why):
        """The terminal complained right after we slipped a progress update into the stream."""
        if self._inj_pending and self.inject_enabled:
            self.inject_enabled = False
            self._log(f"progress updates switched off: terminal answered with {why} right after one")
        self._inj_pending = False

    def _on_header(self, ftype, d4):
        self.started = True
        pos = int.from_bytes(d4, "little")
        name = FRAME_NAMES[ftype] if ftype < len(FRAME_NAMES) else f"?{ftype}"
        self._log(f"rx {name} pos={pos} state={self.state}")
        if ftype == ZRINIT:
            self._on_zrinit(d4)
        elif ftype == ZRPOS:
            if self.state in ("zfile", "data", "eof"):
                if self.state != "zfile":
                    self.retransmits += 1
                    self._injection_suspect("ZRPOS")
                self._start_data(pos)
        elif ftype == ZACK:
            if self.state == "data":
                self._inj_pending = False
                self.acked = max(self.acked, min(pos, self.size))
                if pos >= self.sent_end:
                    self._start_data(self.sent_end)
        elif ftype == ZSKIP:
            if self.state == "zfile":
                self.skipped = True
                self._log("terminal skipped the file")
                self._send_zfin()
        elif ftype == ZNAK:
            if self.state == "zfile":
                self._send_zfile()
            elif self.state in ("data", "eof"):
                self.retransmits += 1
                self._injection_suspect("ZNAK")
                self._start_data(self.acked)
        elif ftype == ZCRC:
            if self.state == "zfile":
                self._tx(self._bin_hdr(ZCRC, zlib.crc32(self.data)), "ZCRC")
        elif ftype == ZFIN:
            if self.state == "fin":
                self._send(b"OO")
                self.finished = not self.skipped
                self._set_state("done")
        elif ftype in (ZABORT, ZCAN):
            self._fail("cancelled by your terminal")
        elif ftype == ZFERR:
            self._fail("your terminal reported a file error")
        elif ftype == ZFREECNT:
            self._tx(hex_header(ZACK, 0xFFFFFFFF), "ZACK(freecnt)")
        elif ftype == ZCHALLENGE:
            self._tx(hex_header(ZACK, pos), "ZACK(challenge)")

    def _on_zrinit(self, d4):
        zf0 = d4[3]
        self._rx_buflen = d4[0] | (d4[1] << 8)
        if self.state == "start":
            self.crc32 = bool(zf0 & CANFC32) and self.cfg_crc32
            if zf0 & ESCCTL and not self.escape_all:
                self.escape_all = True
                self._build_table()
            if self._rx_buflen:
                self.window = max(self.block, min(self.window, self._rx_buflen // self.block * self.block))
            self._log(f"receiver flags=0x{zf0:02x} crc32={self.crc32} escape_all={self.escape_all} "
                      f"buflen={self._rx_buflen} window={self.window}")
            self._send_zfile()
        elif self.state == "zfile":
            # the terminal repeated its ZRINIT: our ZFILE may have been lost (rate limited: it also
            # repeats ZRINIT in answer to each ZRQINIT we resend)
            if self.clock() - self._last_zfile > 3.0:
                self._send_zfile()
        elif self.state == "eof":
            # the terminal accepted the whole file (it asks for the next one) -> we are done with it
            self.acked = self.size
            self._inj_pending = False
            self._safe_point()
            self._send_zfin()

    def _send_zfile(self):
        info = (self.name.encode("latin-1", "replace") + b"\x00" +
                f"{self.size} {self.mtime:o} {self.mode:o} 0 1 {self.size}".encode("ascii") + b"\x00")
        self._set_state("zfile")
        self._last_zfile = self.clock()
        self._tx(self._bin_hdr(ZFILE, 0) + self._sub(info, ZCRCW), f"ZFILE {self.name!r} {self.size}B")

    def _send_zfin(self):
        self._set_state("fin")
        self._tx(hex_header(ZFIN, 0), "ZFIN")

    def _safe_point(self):
        """The terminal is idle between frames: let the caller slip a status update in."""
        if self.on_safe_point is None:
            return
        try:
            extra = self.on_safe_point(self)
        except Exception as e:                       # a broken progress bar must never break a download
            self._log(f"on_safe_point error: {e}")
            extra = None
        if extra and self.inject_enabled:
            self._send(bytes(extra))
            self._inj_pending = True

    def _start_data(self, pos):
        pos = max(0, min(int(pos), self.size))
        self.acked = pos
        self._safe_point()
        self._send_window(pos)

    def _send_window(self, pos):
        size, block = self.size, self.block
        end = min(pos + self.window, size)
        out = bytearray(self._bin_hdr(ZDATA, pos))
        p = pos
        if size == 0:
            out += self._sub(b"", ZCRCE)
        while p < end:
            chunk = self.data[p:min(p + block, end)]
            p += len(chunk)
            if p >= size:
                term = ZCRCE                         # last sub-packet of the file
            elif p >= end:
                term = ZCRCW                         # end of window: the terminal must ZACK
            else:
                term = ZCRCG                         # more follow, no answer needed
            out += self._sub(chunk, term)
        self.sent_end = max(p, pos)
        self.windows_sent += 1
        if self.sent_end >= size:
            out += self._bin_hdr(ZEOF, size)
            self._set_state("eof")
        else:
            self._set_state("data")
        self._tx(bytes(out), f"window {pos}..{self.sent_end}")
