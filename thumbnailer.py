#!/usr/bin/env python3
"""One-shot thumbnail worker.

Run as a short-lived subprocess by the TUS server so the whole render can be
hard-killed after a wall-clock timeout: a slow or pathological input can then
never block the server's event loop or wedge other users' uploads.

usage: thumbnailer.py <src> <dst> <max_size> [<dst> <max_size> ...]

Renders every requested size in one invocation. Renderer is picked by input:
  * PDF   -> PyMuPDF renders page 1. MuPDF opens the document lazily and seeks
             straight to the first page, so this stays sub-second even on a
             400+ MB scanned PDF that poppler/libvips would parse whole (minutes).
  * video -> ffmpeg grabs an early frame (fast-seek), one call per size.
  * other -> libvips (rasters, SVG, TIFF, ... with shrink-on-load).
Exits 0 iff every requested thumbnail was produced; the caller treats any other
exit (or a timeout kill) as "no thumbnail".
"""
import os
import subprocess
import sys


def is_pdf(path):
    with open(path, 'rb') as handle:
        # %PDF- is normally at offset 0, but the spec tolerates leading bytes.
        return b'%PDF-' in handle.read(1024)


def render_pdf(src, jobs):
    import pymupdf
    import pyvips
    doc = pymupdf.open(src)
    try:
        page = doc.load_page(0)
        longest = max(page.rect.width, page.rect.height) or 1.0
        for dst, size in jobs:
            # Rasterize page 1 at just enough resolution for the target box,
            # then let libvips do the final fit + encode like every other path.
            pix = page.get_pixmap(matrix=pymupdf.Matrix(size / longest, size / longest), alpha=False)
            image = pyvips.Image.new_from_memory(pix.samples, pix.width, pix.height, pix.n, 'uchar')
            image.thumbnail_image(size).write_to_file(dst)
    finally:
        doc.close()


def render_image(src, jobs):
    import pyvips
    for dst, size in jobs:
        pyvips.Image.thumbnail(src, size).write_to_file(dst)


def render_video(src, jobs):
    for dst, size in jobs:
        scale = f'scale=w={size}:h={size}:force_original_aspect_ratio=decrease'
        subprocess.run(
            ['ffmpeg', '-y', '-ss', '1', '-i', src, '-frames:v', '1', '-vf', scale, dst],
            check=True, capture_output=True,
        )


def main():
    if len(sys.argv) < 4 or len(sys.argv) % 2 != 0:
        print('usage: thumbnailer.py <src> <dst> <max_size> [<dst> <max_size> ...]', file=sys.stderr)
        return 2
    src = sys.argv[1]
    jobs = [(sys.argv[i], int(sys.argv[i + 1])) for i in range(2, len(sys.argv), 2)]

    renderers = [render_pdf] if is_pdf(src) else [render_image, render_video]
    errors = []
    for render in renderers:
        try:
            render(src, jobs)
            break
        except Exception as e:  # noqa: BLE001 - try the next renderer
            errors.append(f'{render.__name__}: {e!r}')
    else:
        print('; '.join(errors), file=sys.stderr)
        return 1

    # ffmpeg can exit 0 without producing a frame (e.g. seeking past the end of
    # a sub-second clip), so "rendered" means every output actually exists.
    missing = [dst for dst, _ in jobs if not os.path.exists(dst) or os.path.getsize(dst) == 0]
    if missing:
        print(f'renderer finished but produced no output for: {", ".join(missing)}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
