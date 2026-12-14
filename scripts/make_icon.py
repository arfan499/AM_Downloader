"""Write ``assets/amdl.ico`` with only the Python standard library (no Pillow).

The ICO holds two images — 16x16 (the notification-area glyph) and 32x32 — each an
uncompressed 32-bit BGRA DIB with an alpha channel, so :func:`ctypes.windll.user32.LoadImageW`
with ``LR_LOADFROMFILE`` accepts it and Windows honours transparency for the rounded corners.

The picture is deterministic: a white downward arrow on a rounded blue square, drawn
pixel-by-pixel from a fixed formula (no randomness, no clock, no filesystem reads).  Run it
directly (``python scripts/make_icon.py``) or import :func:`build_ico` to get the bytes.
"""

from __future__ import annotations

import struct
import sys

# -- palette (RGB) --------------------------------------------------------------------------
BLUE = (28, 99, 192)        # the app's accent blue
ARROW = (245, 248, 252)     # near-white arrow for contrast

# -- arrow geometry in normalised [0,1] coordinates -----------------------------------------
SHAFT_HALF = 0.12
SHAFT_TOP = 0.22
HEAD_TOP = 0.48
HEAD_APEX_Y = 0.80
HEAD_HALF = 0.28


def _is_arrow(nx: float, ny: float) -> bool:
    """True when the normalised point lies inside the downward-arrow shape."""
    # shaft
    if SHAFT_TOP <= ny <= HEAD_TOP and abs(nx - 0.5) <= SHAFT_HALF:
        return True
    # triangular head: half-width tapers from HEAD_HALF at HEAD_TOP to 0 at the apex
    if HEAD_TOP < ny <= HEAD_APEX_Y:
        taper = (HEAD_APEX_Y - ny) / (HEAD_APEX_Y - HEAD_TOP)
        return abs(nx - 0.5) <= HEAD_HALF * taper
    return False


def _in_rounded(x: int, y: int, size: int) -> bool:
    """True inside a square with rounded corners of radius ``size // 4``."""
    if x < 0 or x >= size or y < 0 or y >= size:
        return False
    cx = min(x, size - 1 - x)
    cy = min(y, size - 1 - y)
    r = size // 4
    if cx < r and cy < r:
        dx = r - cx
        dy = r - cy
        return (dx * dx + dy * dy) <= (r * r)
    return True


def build_rgba(size: int) -> list[list[tuple[int, int, int, int]]]:
    """A ``size`` x ``size`` grid of RGBA tuples, top row first, drawn from fixed formulas."""
    grid: list[list[tuple[int, int, int, int]]] = []
    for y in range(size):
        row: list[tuple[int, int, int, int]] = []
        for x in range(size):
            if not _in_rounded(x, y, size):
                row.append((0, 0, 0, 0))
                continue
            nx = (x + 0.5) / size
            ny = (y + 0.5) / size
            if _is_arrow(nx, ny):
                row.append((*ARROW, 255))
            else:
                row.append((*BLUE, 255))
        grid.append(row)
    return grid


def _dib(size: int) -> bytes:
    """A BITMAPINFOHEADER (height doubled for the AND mask) + bottom-up BGRA + empty AND mask."""
    grid = build_rgba(size)
    # header: biSize, biWidth, biHeight(=2*size), biPlanes, biBitCount, biCompression,
    # biSizeImage, biXPelsPerMeter, biYPelsPerMeter, biClrUsed, biClrImportant
    pixel_bytes = size * size * 4
    and_row_bytes = ((size + 31) // 32) * 4
    and_bytes = and_row_bytes * size
    header = struct.pack(
        "<IiiHHIIiiII",
        40, size, size * 2, 1, 32, 0, pixel_bytes, 0, 0, 0, 0,
    )
    # BGRA rows, bottom-up
    parts = [header]
    for row in reversed(grid):
        line = bytearray()
        for (r, g, b, a) in row:
            line += bytes((b, g, r, a))
        parts.append(bytes(line))
    # AND mask: all zero (fully opaque via the alpha channel)
    parts.append(b"\x00" * and_bytes)
    return b"".join(parts)


def build_ico() -> bytes:
    """Assemble a valid multi-image ICO with 16x16 and 32x32 32-bit BGRA entries."""
    images = [(16, _dib(16)), (32, _dib(32))]
    count = len(images)
    icon_dir = struct.pack("<HHH", 0, 1, count)
    header_size = 6 + 16 * count
    entries = bytearray()
    body = bytearray()
    offset = header_size
    for size, dib in images:
        # width/height are bytes; 0 means 256 (we only emit 16 and 32)
        entries += struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(dib), offset)
        body += dib
        offset += len(dib)
    return icon_dir + bytes(entries) + bytes(body)


def main(argv: list[str]) -> int:
    from pathlib import Path

    out = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent / "assets" / "amdl.ico"
    out.parent.mkdir(parents=True, exist_ok=True)
    data = build_ico()
    out.write_bytes(data)
    print(f"wrote {out} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
