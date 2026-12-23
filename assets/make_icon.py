"""Generate assets/app.ico for the redistributable build.

Pure standard library (struct + zlib): a rounded blurple tile with a download
arrow and a tray. Small sizes are supersampled so the glyph stays readable.

    python assets/make_icon.py            # writes assets/app.ico
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path
from typing import List, Sequence, Tuple

Pixel = Tuple[int, int, int, int]
SIZES = (16, 24, 32, 48, 64, 128, 256)
SUPERSAMPLE = 4

BACKGROUND = (88, 101, 242)  # blurple
GLYPH = (255, 255, 255)
SHADOW = (66, 76, 190)


# --------------------------------------------------------------------------- #
# vector-ish shapes in normalised 0..1 space
# --------------------------------------------------------------------------- #
def _rounded_tile(x: float, y: float) -> bool:
    inset, radius = 0.03, 0.22
    left, top, right, bottom = inset, inset, 1.0 - inset, 1.0 - inset
    if not (left <= x <= right and top <= y <= bottom):
        return False
    cx = min(max(x, left + radius), right - radius)
    cy = min(max(y, top + radius), bottom - radius)
    return (x - cx) ** 2 + (y - cy) ** 2 <= radius**2 or (
        left + radius <= x <= right - radius or top + radius <= y <= bottom - radius
    )


def _arrow_shaft(x: float, y: float) -> bool:
    return 0.425 <= x <= 0.575 and 0.20 <= y <= 0.50


def _arrow_head(x: float, y: float) -> bool:
    # triangle: apex (0.5, 0.685), corners (0.30, 0.465) / (0.70, 0.465)
    if not (0.465 <= y <= 0.685):
        return False
    half = 0.20 * (0.685 - y) / (0.685 - 0.465)
    return abs(x - 0.5) <= half


def _tray(x: float, y: float) -> bool:
    return 0.28 <= x <= 0.72 and 0.775 <= y <= 0.845


def _glyph(x: float, y: float) -> bool:
    return _arrow_shaft(x, y) or _arrow_head(x, y) or _tray(x, y)


# --------------------------------------------------------------------------- #
# rasterising
# --------------------------------------------------------------------------- #
def render(size: int) -> List[List[Pixel]]:
    """Render one size as rows of RGBA pixels, supersampled then box-filtered."""
    n = size * SUPERSAMPLE
    big: List[List[Pixel]] = []
    for py in range(n):
        row: List[Pixel] = []
        v = (py + 0.5) / n
        for px in range(n):
            u = (px + 0.5) / n
            if not _rounded_tile(u, v):
                row.append((0, 0, 0, 0))
            elif _glyph(u, v):
                row.append((*GLYPH, 255))
            else:
                # subtle vertical shade so the tile is not flat
                blend = 0.12 * (v - 0.5)
                base = tuple(int(min(255, max(0, c * (1.0 - blend)))) for c in BACKGROUND)
                row.append((*base, 255))
        big.append(row)

    out: List[List[Pixel]] = []
    for oy in range(size):
        row = []
        for ox in range(size):
            r = g = b = a = 0
            for dy in range(SUPERSAMPLE):
                for dx in range(SUPERSAMPLE):
                    pr, pg, pb, pa = big[oy * SUPERSAMPLE + dy][ox * SUPERSAMPLE + dx]
                    r += pr * pa
                    g += pg * pa
                    b += pb * pa
                    a += pa
            count = SUPERSAMPLE * SUPERSAMPLE
            if a == 0:
                row.append((0, 0, 0, 0))
            else:
                row.append((r // a, g // a, b // a, a // count))
        out.append(row)
    return out


def png_bytes(size: int, pixels: Sequence[Sequence[Pixel]]) -> bytes:
    raw = bytearray()
    for row in pixels:
        raw.append(0)  # filter type 0
        for r, g, b, a in row:
            raw += bytes((r, g, b, a))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def bmp_bytes(size: int, pixels: Sequence[Sequence[Pixel]]) -> bytes:
    """32bpp BI_RGB bottom-up DIB with an all-zero AND mask (alpha is in BGRA)."""
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, size * size * 4, 0, 0, 0, 0)
    body = bytearray()
    for y in range(size - 1, -1, -1):
        for r, g, b, a in pixels[y]:
            body += bytes((b, g, r, a))
    mask_stride = ((size + 31) // 32) * 4
    return header + bytes(body) + bytes(mask_stride * size)


def build_ico() -> bytes:
    images = []
    for size in SIZES:
        pixels = render(size)
        if size >= 256:
            images.append((size, png_bytes(size, pixels), True))
        else:
            images.append((size, bmp_bytes(size, pixels), False))

    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    directory = bytearray()
    blob = bytearray()
    for size, payload, _is_png in images:
        dimension = 0 if size >= 256 else size
        directory += struct.pack("<BBBBHHII", dimension, dimension, 0, 0, 1, 32, len(payload), offset)
        offset += len(payload)
        blob += payload
    return bytes(header + directory + blob)


def main() -> int:
    target = Path(__file__).resolve().parent / "app.ico"
    data = build_ico()
    target.write_bytes(data)
    print(f"wrote {target} ({len(data):,} bytes, {len(SIZES)} sizes: {', '.join(map(str, SIZES))})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
