# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# TelTunes - Copyright (C) 2026 ClearAct290
"""
Downloads a standalone Windows ffmpeg build into ./ffmpeg next to the program, for anyone
who would rather have a real ffmpeg.exe on disk than rely on the one bundled inside the
`imageio-ffmpeg` pip package (see tt_media.find_ffmpeg for the full search order - this is
entirely optional, not a requirement to run TelTunes).

Usage:
    python tools\\get_ffmpeg.py

Downloads a GPL "essentials" build from the BtbN/FFmpeg-Builds project (the same builds
TelTube/TelChatter authors have historically pointed to), unzips it, and copies
ffmpeg.exe / ffprobe.exe into ./ffmpeg/ so tt_media.find_ffmpeg picks them up automatically
on the next start - no PATH changes needed.
"""
import io
import os
import sys
import urllib.request
import zipfile

URL = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
HERE = os.path.dirname(os.path.abspath(__file__))
DEST = os.path.join(os.path.dirname(HERE), "ffmpeg")


def main():
    if sys.platform != "win32":
        print("This downloads a Windows build. On Linux/macOS, install ffmpeg with your "
              "package manager instead (apt/brew/...), or just `pip install imageio-ffmpeg`.")
        return 1
    os.makedirs(DEST, exist_ok=True)
    print(f"Downloading ffmpeg from:\n  {URL}")
    try:
        with urllib.request.urlopen(URL, timeout=120) as resp:
            data = resp.read()
    except Exception as e:
        print(f"Download failed: {e}\n"
              f"You can download a build yourself from https://github.com/BtbN/FFmpeg-Builds/releases "
              f"and place ffmpeg.exe (and ffprobe.exe) in:\n  {DEST}")
        return 1
    print(f"Downloaded {len(data) / 1e6:.1f} MB, extracting ffmpeg.exe / ffprobe.exe ...")
    found = 0
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            name = os.path.basename(info.filename)
            if name.lower() in ("ffmpeg.exe", "ffprobe.exe"):
                out_path = os.path.join(DEST, name)
                with z.open(info) as src, open(out_path, "wb") as dst:
                    dst.write(src.read())
                print(f"  wrote {out_path}")
                found += 1
    if not found:
        print("Could not find ffmpeg.exe inside the downloaded archive - the release layout may "
              "have changed. Grab a build manually from https://github.com/BtbN/FFmpeg-Builds/releases "
              f"and place ffmpeg.exe in:\n  {DEST}")
        return 1
    print(f"\nDone. TelTunes will now find ffmpeg automatically in {DEST}\\ on its next start.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
