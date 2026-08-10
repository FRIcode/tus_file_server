#!/usr/bin/env python3
"""One-shot thumbnail worker.

Run as a short-lived subprocess by the TUS server so the whole render can be
hard-killed after a wall-clock timeout: a slow or pathological input — e.g. a
huge scanned PDF that takes minutes inside libvips/poppler — can then never
block the server's event loop or wedge other users' uploads. It renders exactly
what the server used to render inline, just in a process that can be killed.

usage: thumbnailer.py <src> <dst> <max_size>

Produces a thumbnail of <src> at <dst> fitting within <max_size> px. It first
tries an image/PDF render (libvips, which covers rasters, PDFs, SVGs, TIFFs,
…); if the input is not something libvips can decode (most video containers),
it falls back to grabbing an early video frame with ffmpeg. Exits 0 on success,
non-zero on any failure so the caller can record "no thumbnail".
"""
import subprocess
import sys


def make_image_thumbnail(src: str, dst: str, size: int) -> None:
    """Image / PDF / vector thumbnail via libvips (shrink-on-load, so it does
    not decode the full-resolution asset). Same call the server used inline."""
    import pyvips
    image = pyvips.Image.thumbnail(src, size)
    image.write_to_file(dst)


def make_video_thumbnail(src: str, dst: str, size: int) -> None:
    """First-frame thumbnail for videos. Fast-seek (-ss before -i) keeps this
    cheap even for very large files, and the scale filter fits the frame within
    size x size while preserving aspect ratio."""
    scale_filter = f"scale=w={size}:h={size}:force_original_aspect_ratio=decrease"
    subprocess.run(
        [
            'ffmpeg', '-y',
            '-ss', '1',          # seek to ~1s in (before -i = fast seek)
            '-i', src,
            '-frames:v', '1',
            '-vf', scale_filter,
            dst,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main() -> int:
    if len(sys.argv) != 4:
        print('usage: thumbnailer.py <src> <dst> <max_size>', file=sys.stderr)
        return 2
    src, dst, size = sys.argv[1], sys.argv[2], int(sys.argv[3])

    try:
        make_image_thumbnail(src, dst, size)
        return 0
    except Exception as image_error:  # noqa: BLE001 - fall back to video below
        try:
            make_video_thumbnail(src, dst, size)
            return 0
        except Exception as video_error:  # noqa: BLE001
            print(f'image render failed: {image_error!r}; '
                  f'video render failed: {video_error!r}', file=sys.stderr)
            return 1


if __name__ == '__main__':
    sys.exit(main())
