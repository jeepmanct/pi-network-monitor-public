#!/usr/bin/env python3
"""Draws the app icons (a yellow pulse / ping trace on a dark tile) as PNGs with only the
standard library, so they can be regenerated anywhere:  python3 scripts/make_icons.py
Writes web/icon-192.png, icon-512.png, icon-maskable-512.png and apple-touch-icon.png."""
import struct
import zlib
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "web"
BG, PULSE = (13, 27, 42), (255, 200, 40)
# A heartbeat/ping trace in unit coordinates: flat, a small bump, the sharp spike and dip, a settling bump, flat.
PATH = [(0.08, 0.52), (0.27, 0.52), (0.33, 0.46), (0.39, 0.52), (0.44, 0.56), (0.52, 0.18), (0.60, 0.78), (0.66, 0.52), (0.72, 0.52), (0.78, 0.43), (0.84, 0.52), (0.92, 0.52)]
HALF_WIDTH = 0.047


def chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def png(size, rgba_rows):
    raw = b"".join(b"\x00" + bytes(row) for row in rgba_rows)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def _dist2(px, py, a, b):
    """Squared distance from a point to the segment a-b (round caps come for free)."""
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    qx, qy = ax + t * dx - px, ay + t * dy - py
    return qx * qx + qy * qy


def render(size, maskable=False, ss=3, square=False):
    """Supersampled drawing: a rounded dark tile (full-bleed if maskable or square) with the pulse line across it.
    square=True is for the iPhone icon: iOS applies its own rounded corners and paints transparent ones black."""
    k = 0.8 if maskable else 1.0                               # maskable icons need a larger safe margin
    pts = [(0.5 + (x - 0.5) * k, 0.5 + (y - 0.5) * k) for x, y in PATH]
    hw2 = (HALF_WIDTH * k) ** 2
    segs = [(a, b, min(a[0], b[0]) - HALF_WIDTH, max(a[0], b[0]) + HALF_WIDTH, min(a[1], b[1]) - HALF_WIDTH, max(a[1], b[1]) + HALF_WIDTH)
            for a, b in zip(pts, pts[1:])]
    rows = []
    for py in range(size):
        row = []
        for px in range(size):
            acc = [0, 0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    x, y = (px + (sx + 0.5) / ss) / size, (py + (sy + 0.5) / ss) / size
                    if not (maskable or square):
                        r = 0.22
                        dx, dy = max(abs(x - 0.5) - (0.5 - r), 0), max(abs(y - 0.5) - (0.5 - r), 0)
                        if dx * dx + dy * dy > r * r:
                            continue
                    colour = BG
                    for a, b, x0, x1, y0, y1 in segs:
                        if x0 <= x <= x1 and y0 <= y <= y1 and _dist2(x, y, a, b) <= hw2:
                            colour = PULSE
                            break
                    for i in range(3):
                        acc[i] += colour[i]
                    acc[3] += 255
            n = ss * ss
            row += [acc[0] // n, acc[1] // n, acc[2] // n, acc[3] // n] if acc[3] else [0, 0, 0, 0]
        rows.append(row)
    return png(size, rows)


if __name__ == "__main__":
    for name, size, maskable, square in (("icon-192.png", 192, False, False), ("icon-512.png", 512, False, False), ("icon-maskable-512.png", 512, True, False),
                                         ("apple-touch-icon.png", 180, False, True)):
        (OUT / name).write_bytes(render(size, maskable, square=square))
        print("wrote", OUT / name)
