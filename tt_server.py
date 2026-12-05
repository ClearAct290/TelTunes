# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""TelTunes - server entry point: App (shared state), background workers, the accept loop.

    python tt_server.py                      # uses tt_config.ini next to this file
    python tt_server.py -c other.ini
    python tt_server.py --music-dir D:\\Music --port 2323
"""
import argparse
import asyncio
import ipaddress
import logging
import os
import sys
import threading
import time

from tt_config import Config
from tt_db import Db
from tt_library import Scanner, start_scan_thread
from tt_media import Converter, find_ffmpeg, has_encoder
from tt_musicbrainz import MusicBrainz, start_mb_thread
from tt_session import RawLogger, Session
import tt_screens  # noqa: F401  (populates tt_session.STATE_TABLE on import)

log = logging.getLogger("teltunes")
VERSION = "1.0"


def banner(cfg, app):
    lines = [f"TelTunes {VERSION} - music BBS door", "-" * 52,
             f"music folder : {cfg.library_music_dir}",
             f"ffmpeg       : {app.ffmpeg or 'NOT FOUND'}" + (f" ({app.ffmpeg_how})" if app.ffmpeg else ""),
             f"database     : {cfg.paths_database}",
             f"MusicBrainz  : {'on' if cfg.musicbrainz_enabled else 'off'}",
             f"listening on : telnet://{cfg.server_host}:{cfg.server_port}   (Ctrl+C to stop)"]
    print("\n".join(lines))


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.rawlog = RawLogger(cfg.logging_raw_file, enabled=cfg.logging_raw_enabled, max_dump=cfg.logging_raw_max_dump_bytes)
        os.makedirs(str(cfg.paths_cache), exist_ok=True)
        self.db = Db(cfg.paths_database)
        self.ffmpeg, self.ffmpeg_how = find_ffmpeg(cfg)
        self.converter = None
        if self.ffmpeg:
            if has_encoder(self.ffmpeg, "libmp3lame"):
                self.converter = Converter(cfg, self.ffmpeg, str(cfg.paths_cache))
            else:
                log.warning("this ffmpeg has no libmp3lame encoder - MP3 downloads are disabled (%s)", self.ffmpeg)
        else:
            log.warning("ffmpeg not found (%s). Browsing works; WMA tags, downloads and ANSI music need ffmpeg.", self.ffmpeg_how)
            self.ffmpeg_how = ""
            self.ffmpeg = None
        self.stop = threading.Event()
        self.scanner = Scanner(cfg, self.db, self.ffmpeg, mb_enabled=bool(cfg.musicbrainz_enabled))
        self.mb = MusicBrainz(cfg, self.db)
        self.sessions = set()
        self.allow = self._nets(cfg.server_allow_ips)
        self.deny = self._nets(cfg.server_deny_ips)

    @staticmethod
    def _nets(s):
        return [ipaddress.ip_network(x.strip(), strict=False) for x in str(s).split(",") if x.strip()]

    def allowed(self, ip):
        try:
            a = ipaddress.ip_address(str(ip).split("%")[0])
            if a.version == 6 and a.ipv4_mapped:
                a = a.ipv4_mapped
        except ValueError:
            return False
        if any(a in n for n in self.deny):
            return False
        return not self.allow or any(a in n for n in self.allow)

    def start_workers(self):
        start_scan_thread(self.scanner, self.stop)
        if self.cfg.musicbrainz_enabled:
            start_mb_thread(self.mb, self.stop, self.scanner.wake_mb)

    def ip_count(self, ip):
        return sum(1 for s in self.sessions if s.ip == ip)

    async def handle(self, reader, writer):
        ip = writer.get_extra_info("peername")
        ip = ip[0] if ip else "?"
        try:
            import socket
            sock = writer.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass
        if not self.allowed(ip):
            log.info("[%s] refused (ACL)", ip)
            writer.write(b"Access denied.\r\n")
            writer.close()
            return
        if len(self.sessions) >= int(self.cfg.server_max_clients) or self.ip_count(ip) >= int(self.cfg.server_max_clients_per_ip):
            log.info("[%s] refused (limits)", ip)
            writer.write(b"Server is full, try again later.\r\n")
            writer.close()
            return
        sess = Session(self, reader, writer, ip)
        self.sessions.add(sess)
        log.info("[%s] connected (%d online)", ip, len(self.sessions))
        try:
            await sess.run()
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.CancelledError):
            pass
        except Exception:
            log.exception("[%s] fatal session error", ip)
        finally:
            self.sessions.discard(sess)
            await sess.close()
            log.info("[%s] disconnected (%d online)", ip, len(self.sessions))


def setup_logging(cfg):
    handlers = [logging.StreamHandler()]
    if cfg.logging_file:
        handlers.append(logging.FileHandler(str(cfg.logging_file), encoding="utf-8"))
    logging.basicConfig(level=getattr(logging, str(cfg.logging_level).upper(), logging.INFO),
                        handlers=handlers, format="%(asctime)s %(levelname)s %(message)s")


async def _idle_reaper(app):
    """Backstop: screens enforce idle / session limits themselves, this catches the rest."""
    while True:
        await asyncio.sleep(30)
        idle = float(app.cfg.session_idle_timeout_minutes) * 60
        mx = float(app.cfg.session_max_session_hours) * 3600
        for s in list(app.sessions):
            try:
                if (not s.busy and s.idle_seconds() > idle + 60) or s.uptime_seconds() > mx + 60:
                    s.closed = True
                    s.key_ev.set()
            except Exception:
                pass


async def serve(cfg, app=None, ready=None):
    app = app or App(cfg)
    server = await asyncio.start_server(app.handle, cfg.server_host, cfg.server_port)
    app.start_workers()
    asyncio.ensure_future(_idle_reaper(app))
    if ready is not None:
        ready.set_result((app, server))
    else:
        banner(cfg, app)
    async with server:
        await server.serve_forever()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="TelTunes - a telnet BBS music browser, ANSI-music player and ZMODEM downloader")
    ap.add_argument("-c", "--config", default=None, help="config file (default: tt_config.ini next to tt_server.py)")
    ap.add_argument("--music-dir", default=None, help="override [library] music_dir for this run")
    ap.add_argument("--port", type=int, default=None, help="override [server] port for this run")
    ap.add_argument("--no-musicbrainz", action="store_true", help="do not look up missing details online")
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    cfg = Config(args.config)
    if args.music_dir:
        cfg.set("library_music_dir", args.music_dir)
    if args.port:
        cfg.set("server_port", args.port)
    if args.no_musicbrainz:
        cfg.set("musicbrainz_enabled", False)
    setup_logging(cfg)
    try:
        asyncio.run(serve(cfg))
    except KeyboardInterrupt:
        print("\nbye")
    except OSError as e:
        print(f"Could not start the server: {e}\n(Is port {cfg.server_port} already in use? Change [server] port in the config.)")
        sys.exit(1)


if __name__ == "__main__":
    main()
