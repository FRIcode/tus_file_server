#!/usr/bin/env python3
"""One-shot thumbnail worker.

Run as a short-lived subprocess by the TUS server so the whole render can be
hard-killed after a wall-clock timeout: a slow or pathological input can then
never block the server's event loop or wedge other users' uploads.

usage: thumbnailer.py <src> <dst> <max_size>

Renderers, tried in order until one produces a thumbnail:
  * PDF   -> PyMuPDF (MuPDF) renders page 1. MuPDF opens the document lazily and
            seeks straight to the first page, so this stays sub-second even on a
            400+ MB, several-hundred-page scanned PDF that makes poppler/libvips
            parse the whole file (minutes) before it can touch page 1.
  * image -> libvips (rasters, SVG, TIFF, … with shrink-on-load).
  * video -> ffmpeg grabs an early frame.
Exits 0 on success, non-zero on any failure so the caller records "no thumbnail".
"""
import subprocess
import sys


def _is_pdf(path: str) -> bool:
    try:
        with open(path, 'rb') as handle:
            head = handle.read(1024)
    except OSError:
        return False
    # %PDF- is normally at offset 0, but the spec tolerates leading bytes.
    return b'%PDF-' in head


def make_pdf_thumbnail(src: str, dst: str, size: int) -> None:
    """First-page PDF thumbnail via PyMuPDF. Render page 1 at just enough
    resolution to fill the target box, then let libvips do the final fit + JPEG
    encode so the output matches every other thumbnail path."""
    import pymupdf
    import pyvips
    doc = pymupdf.open(src)
    try:
        page = doc.load_page(0)
        rect = page.rect
        longest = max(rect.width, rect.height) or 1.0
        zoom = max(size / longest, 0.01)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        image = pyvips.Image.new_from_memory(pix.samples, pix.width, pix.height, pix.n, 'uchar')
        image.thumbnail_image(size).write_to_file(dst)
    finally:
        doc.close()


def make_image_thumbnail(src: str, dst: str, size: int) -> None:
    """Image / vector thumbnail via libvips (shrink-on-load, so it does not
    decode the full-resolution asset)."""
    import pyvips
    pyvips.Image.thumbnail(src, size).write_to_file(dst)


def make_video_thumbnail(src: str, dst: str, size: int) -> None:
    """First-frame thumbnail for videos. Fast-seek (-ss before -i) keeps this
    cheap even for large files; the scale filter fits the frame within
    size x size while preserving aspect ratio."""
    scale_filter = f"scale=w={size}:h={size}:force_original_aspect_ratio=decrease"
    subprocess.run(
        ['ffmpeg', '-y', '-ss', '1', '-i', src, '-frames:v', '1', '-vf', scale_filter, dst],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main() -> int:
    if len(sys.argv) != 4:
        print('usage: thumbnailer.py <src> <dst> <max_size>', file=sys.stderr)
        return 2
    src, dst, size = sys.argv[1], sys.argv[2], int(sys.argv[3])

    renderers = []
    if _is_pdf(src):
        renderers.append(('pdf', make_pdf_thumbnail))
    renderers.append(('image', make_image_thumbnail))
    renderers.append(('video', make_video_thumbnail))

    errors = []
    for name, render in renderers:
        try:
            render(src, dst, size)
            return 0
        except Exception as err:  # noqa: BLE001 - fall through to the next renderer
            errors.append(f'{name}: {err!r}')
    print('; '.join(errors), file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
