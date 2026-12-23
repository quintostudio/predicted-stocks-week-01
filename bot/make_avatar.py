"""Pure-stdlib 512x512 PNG avatar generator for Quinto Equities Weekly.

Produces a crisp geometric navy/emerald/gold trading desk emblem (valid PNG,
512x512 RGB, zero external dependencies, well under predicted.gg's 512 KiB cap).
"""

from __future__ import annotations

import math
from pathlib import Path
import struct
import zlib


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _blend(bg: tuple[int, int, int], fg: tuple[int, int, int], alpha: float) -> tuple[int, int, int]:
    a = min(1.0, max(0.0, alpha))
    return (
        int(bg[0] * (1.0 - a) + fg[0] * a),
        int(bg[1] * (1.0 - a) + fg[1] * a),
        int(bg[2] * (1.0 - a) + fg[2] * a),
    )


def generate_avatar_png(out_path: Path, size: int = 512) -> int:
    """Render a 512x512 geometric equities-desk emblem and write PNG bytes."""
    cx = size * 0.5
    cy = size * 0.5
    rows = bytearray()

    # Five rising candlestick bars representing the 5 NYSE trading sessions
    bars = [
        (134, 290, 344, 260, 366, (32, 201, 151)),
        (195, 258, 322, 232, 345, (42, 214, 165)),
        (256, 224, 296, 198, 318, (245, 196, 81)),  # Session 3 midpoint highlight
        (317, 192, 268, 164, 292, (42, 214, 165)),
        (378, 154, 236, 128, 258, (72, 236, 188)),
    ]

    for y in range(size):
        rows.append(0)  # PNG filter type 0 (None)
        ny = (y - cy) / (size * 0.5)
        for x in range(size):
            nx = (x - cx) / (size * 0.5)
            dist = math.hypot(nx, ny)

            # Deep institutional navy radial gradient background
            grad = min(1.0, dist * 0.85)
            r = int(13 + (1.0 - grad) * 14)
            g = int(26 + (1.0 - grad) * 24)
            b = int(48 + (1.0 - grad) * 34)
            pix = (r, g, b)

            # Subtle concentric radar rings
            if abs(dist - 0.86) < 0.016:
                pix = _blend(pix, (56, 189, 148), 0.72)
            elif abs(dist - 0.77) < 0.005:
                pix = _blend(pix, (148, 180, 216), 0.25)

            # Subtle coordinate grid inside the emblem
            if dist < 0.75 and (x % 48 == 0 or y % 48 == 0):
                pix = _blend(pix, (100, 140, 185), 0.14)

            # Rising smooth MPPM curve behind candlesticks
            if 108 <= x <= 404:
                t = (x - 108) / 296.0
                curve_y = 356.0 - 186.0 * (t ** 1.12) - 10.0 * math.sin(t * math.pi * 2.0)
                if abs(y - curve_y) <= 3.2:
                    pix = _blend(pix, (245, 196, 81), 0.85)

            # Five candlesticks (5 NYSE sessions)
            for bx, top, bot, w_top, w_bot, color in bars:
                if abs(x - bx) <= 2 and w_top <= y <= w_bot:
                    pix = _blend(pix, (218, 234, 248), 0.82)
                if abs(x - bx) <= 15 and top <= y <= bot:
                    pix = color

            # Crisp bottom horizon accent bar
            if 388 <= y <= 394 and 118 <= x <= 394:
                pix = (245, 196, 81)

            rows.extend(pix)

    compressed = zlib.compress(bytes(rows), level=9)
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(png_bytes)
    return len(png_bytes)


if __name__ == "__main__":
    target = Path(__file__).resolve().parent.parent / "avatars" / "quinto_equities_weekly.png"
    nbytes = generate_avatar_png(target)
    print(f"Generated {target} ({nbytes} bytes)")
