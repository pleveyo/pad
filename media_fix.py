"""Repairs HLS downloads whose segments were disguised as PNG images.

Some video hosts (for example the Tengu server on jkanime) put a small PNG image in front of
every MPEG-TS segment, so the segments look like pictures. yt-dlp joins the segments as they are,
so the .mp4 file is really PNG + TS + PNG + TS ... and Plex cannot play it. The repair removes
every fake image and remuxes the MPEG-TS into a real MP4 without re-encoding.

Command line, for files already in the library:
    python media_fix.py [--keep DIR] PATH...
PATH can be a file or a folder (searched recursively). With --keep, each original is moved to
DIR instead of being replaced, so it can be restored until the repaired file has been checked.
"""
import os
import sys
import json
import shutil
import logging
import argparse
import subprocess

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TS_PACKET = 188
TS_SYNC = 0x47
MIN_SECONDS = 60   # a repaired episode shorter than this is treated as a failure


def is_disguised(path):
    """True when a video file starts with a PNG image instead of video data."""
    with open(path, "rb") as f:
        return f.read(len(PNG_SIGNATURE)) == PNG_SIGNATURE


def strip_fake_images(data):
    """Returns (mpeg_ts_bytes, images_removed). Walks the file segment by segment: a fake PNG
    (signature up to the end of its IEND chunk), then MPEG-TS packets of 188 bytes. Anything else
    raises ValueError, so an unknown format is never "repaired" into a broken file."""
    out = bytearray()
    pos, images, size = 0, 0, len(data)
    while pos < size:
        if data.startswith(PNG_SIGNATURE, pos):
            end = data.find(b"IEND", pos)
            if end < 0:
                raise ValueError(f"image at byte {pos} has no end")
            pos = end + 8   # 'IEND' + 4-byte CRC
            images += 1
            continue
        start = pos
        while pos < size and data[pos] == TS_SYNC:
            pos += TS_PACKET
        if pos == start:
            raise ValueError(f"unexpected data at byte {pos}")
        if pos > size:
            raise ValueError("the last video packet is cut short")
        out += data[start:pos]
    return bytes(out), images


def video_seconds(path):
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", path],
        capture_output=True, text=True, check=True)
    return float(json.loads(result.stdout)["format"]["duration"])


def repair_file(path, keep_dir=None):
    """Repairs one disguised file in place. Returns (images_removed, seconds).
    Work files are hidden (dot names) so Plex never picks them up."""
    folder, name = os.path.split(path)
    ts_path = os.path.join(folder, f".{name}.repair.ts")
    mp4_path = os.path.join(folder, f".{name}.repair.mp4")
    try:
        with open(path, "rb") as f:
            ts_data, images = strip_fake_images(f.read())
        with open(ts_path, "wb") as f:
            f.write(ts_data)
        del ts_data
        result = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "mpegts", "-i", ts_path,
             "-c", "copy", "-movflags", "+faststart", "-f", "mp4", mp4_path],
            capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(f"ffmpeg failed: {result.stderr.strip()[-300:]}")
        seconds = video_seconds(mp4_path)
        if seconds < MIN_SECONDS:
            raise RuntimeError(f"repaired video is only {seconds:.0f} s long")
        if keep_dir:
            os.makedirs(keep_dir, exist_ok=True)
            shutil.move(path, os.path.join(keep_dir, name))
        os.replace(mp4_path, path)
        return images, seconds
    finally:
        for work_file in (ts_path, mp4_path):
            if os.path.exists(work_file):
                os.remove(work_file)


def find_videos(paths):
    for path in paths:
        if os.path.isfile(path):
            yield path
            continue
        for root, dirs, files in os.walk(path):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))   # skips the --keep folder
            for name in sorted(files):
                if name.lower().endswith(".mp4") and not name.startswith("."):
                    yield os.path.join(root, name)


def main():
    parser = argparse.ArgumentParser(description="Repair videos whose segments were disguised as PNG images.")
    parser.add_argument("paths", nargs="+", help="files or folders")
    parser.add_argument("--keep", metavar="DIR", help="move each original to DIR instead of replacing it")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    repaired = failed = 0
    for path in find_videos(args.paths):
        if not is_disguised(path):
            continue
        label = os.path.basename(path)
        try:
            images, seconds = repair_file(path, args.keep)
            logging.info(f"Repaired: {label} ({images} fake images removed, {seconds / 60:.1f} min)")
            repaired += 1
        except Exception as err:
            logging.error(f"Not repaired: {label}: {err}")
            failed += 1
    logging.info(f"Done: {repaired} repaired, {failed} failed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
