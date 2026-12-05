# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""Loopback tests: TelTunes' ZmodemSender against TelChatter's independent ZmodemReceiver."""
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import tt_zmodem as tz
import zm_receiver as zr


def run(data, name="song.mp3", rx_kw=None, tx_kw=None, corrupt=None, inject=None, fussy=False):
    """Wire a sender and a receiver together. `corrupt`: damage one data window once.
    `fussy`: the receiver answers any bytes that are not a ZMODEM frame (an injected status
    line) with a ZNAK, like a strict terminal might."""
    to_rx, to_tx = bytearray(), bytearray()
    log, points = [], []

    def tx_send(b):
        b = bytes(b)
        if corrupt is not None and len(b) > 600 and not corrupt["done"] and corrupt["after"] <= tx.windows_sent:
            corrupt["done"] = True
            b = bytearray(b)
            b[len(b) // 2] ^= 0x04
            b = bytes(b)
        to_rx.extend(b)

    def on_point(s):
        points.append(s.acked)
        return inject(s) if inject else None

    tx = tz.ZmodemSender(send=tx_send, name=name, data=data, on_safe_point=on_point, log=log.append, **(tx_kw or {}))
    rx = zr.ZmodemReceiver(send=lambda b: to_tx.extend(b), max_bytes=len(data) + 10, **(rx_kw or {}))
    tx.start()
    idle = 0
    for _ in range(200000):
        moved = False
        if to_rx:
            chunk = bytes(to_rx)
            to_rx.clear()
            moved = True
            if fussy and chunk[:1] == b"\x1b":
                to_tx.extend(tz.hex_header(tz.ZNAK, 0))          # "what was THAT?"
                chunk = chunk[chunk.find(b"**") if b"**" in chunk else len(chunk):]
            rx.feed(chunk)
        if to_tx:
            chunk = bytes(to_tx)
            to_tx.clear()
            moved = True
            tx.feed(chunk)
        if tx.done and not to_rx and not to_tx:
            break
        if not moved:
            tx.poll()
            idle += 1
            if idle > 50:
                break
        else:
            idle = 0
    return tx, rx, points, log


def check(label, ok):
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        raise SystemExit(1)


def main():
    rnd = random.Random(7)
    mp3ish = (bytes(rnd.randrange(256) for _ in range(300_000)) + b"\xff\xfb\x90\x00" * 4000
              + b"@\r" * 500 + bytes(range(256)) * 20)

    tx, rx, pts, log = run(mp3ish)
    check("CRC32 windowed transfer completes", tx.finished and rx.finished)
    check("file arrives byte-exact (name kept)", bool(rx.files) and rx.files[0][1] == mp3ish and rx.files[0][0] == "song.mp3")
    check("safe points fire once per window (+ start + end)", len(pts) >= len(mp3ish) // 32768 and pts[-1] == len(mp3ish))
    check("acked reaches size", tx.acked == len(mp3ish))

    tx, rx, pts, log = run(mp3ish, tx_kw=dict(use_crc32=False))
    check("CRC16 transfer byte-exact", tx.finished and rx.files[0][1] == mp3ish)

    tx, rx, pts, log = run(mp3ish, tx_kw=dict(escape_all=True))
    check("ESCCTL (escape every control byte) byte-exact", tx.finished and rx.files[0][1] == mp3ish)
    tx, rx, pts, log = run(mp3ish, rx_kw=dict(escape_ctrl=True))
    check("a receiver asking for ESCCTL is honoured", tx.finished and tx.escape_all and rx.files[0][1] == mp3ish)

    tx, rx, pts, log = run(mp3ish, corrupt={"done": False, "after": 2})
    check("corrupt block -> ZRPOS -> retransmit -> byte-exact", tx.finished and rx.files[0][1] == mp3ish and tx.retransmits >= 1)

    bar = lambda s: b"\x1b7\x1b[1;1H\x1b[0;30;42m[" + b"#" * (s.acked * 40 // max(1, s.size)) + b"]\x1b[0m\x1b8"
    tx, rx, pts, log = run(mp3ish, inject=bar)
    check("progress-bar bytes between windows: still byte-exact", tx.finished and rx.files[0][1] == mp3ish)
    check("... and the bar stays on with a tolerant receiver", tx.inject_enabled)

    tx, rx, pts, log = run(mp3ish, inject=bar, fussy=True)
    check("a fussy terminal that NAKs the bar: file still byte-exact", tx.finished and rx.files[0][1] == mp3ish)
    check("... and the sender switched the bar off by itself", not tx.inject_enabled)

    for n in (0, 1, 1023, 1024, 1025, 32768, 32769):
        d = bytes(rnd.randrange(256) for _ in range(n))
        tx, rx, pts, log = run(d)
        check(f"size {n} byte-exact", tx.finished and bool(rx.files) and rx.files[0][1] == d)

    tx = tz.ZmodemSender(send=lambda b: None, name="x.mp3", data=b"abc")
    tx.start()
    tx.feed(b"\x18" * 8)
    check("5x CAN from the terminal fails the transfer", bool(tx.failed))

    tx = tz.ZmodemSender(send=lambda b: None, name="x.mp3", data=b"abc")
    tx.start()
    check("a stray ESC before the terminal answers is handed back as a key", tx.feed(b"\x1b") == b"\x1b")

    t = [0.0]
    tx = tz.ZmodemSender(send=lambda b: None, name="x.mp3", data=b"abc", clock=lambda: t[0], start_timeout=10)
    tx.start()
    t[0] = 11
    tx.poll()
    check("start timeout", bool(tx.failed))

    sent = []
    tx = tz.ZmodemSender(send=sent.append, name="x.mp3", data=b"abc", clock=lambda: t[0], zrqinit_interval=5)
    t[0] = 100
    tx.start()
    t[0] = 106
    tx.poll()
    check("ZRQINIT is repeated while the terminal stays silent", len(sent) == 2)
    print("ALL ZMODEM SENDER TESTS PASSED")


if __name__ == "__main__":
    main()
