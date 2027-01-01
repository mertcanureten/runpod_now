"""Pure-Python brand icon generator for macOS (.icns) and Windows (.ico).

Draws the runpod_now mark (rounded #000000 squircle with #c6f24e hexagon outline and
play triangle, matching DESIGN.md) using only the Python standard library (`struct`, `zlib`).
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

BG_RGB = (0, 0, 0)
ACCENT_RGB = (0xC6, 0xF2, 0x4E)


def _point_to_segment_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx = bx - ax
    dy = by - ay
    len_sq = dx * dx + dy * dy
    if len_sq == 0.0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len_sq))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _rounded_rect_sdf(px: float, py: float, half_w: float, half_h: float, radius: float) -> float:
    qx = abs(px - 0.5) - (half_w - radius)
    qy = abs(py - 0.5) - (half_h - radius)
    return math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - radius


def _point_in_triangle(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
) -> bool:
    d1 = (px - bx) * (ay - by) - (ax - bx) * (py - by)
    d2 = (px - cx) * (by - cy) - (bx - cx) * (py - cy)
    d3 = (px - ax) * (cy - ay) - (cx - ax) * (py - ay)
    has_neg = (d1 < 0) or (d2 < 0) or (d3 < 0)
    has_pos = (d1 > 0) or (d2 > 0) or (d3 > 0)
    return not (has_neg and has_pos)


def _sample_pixel(px: float, py: float) -> tuple[int, int, int, int]:
    """Sample RGBA color at normalized coordinate (px, py) in [0, 1]."""
    # Outer rounded squircle
    bg_sdf = _rounded_rect_sdf(px, py, 0.46, 0.46, 0.115)
    if bg_sdf > 0.0:
        return (0, 0, 0, 0)

    # Hexagon vertices matching DESIGN.md logo mark (mapped to 28x28 viewBox)
    hex_pts = [
        (0.50, 0.17),
        (0.79, 0.32),
        (0.79, 0.68),
        (0.50, 0.83),
        (0.21, 0.68),
        (0.21, 0.32),
    ]
    min_edge_dist = min(
        _point_to_segment_dist(px, py, hex_pts[i][0], hex_pts[i][1], hex_pts[(i + 1) % 6][0], hex_pts[(i + 1) % 6][1])
        for i in range(6)
    )
    if min_edge_dist <= 0.032:
        return (*ACCENT_RGB, 255)

    # Inner play triangle
    if _point_in_triangle(px, py, 0.42, 0.36, 0.64, 0.50, 0.42, 0.64):
        return (*ACCENT_RGB, 255)

    return (*BG_RGB, 255)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def render_icon_png(size: int) -> bytes:
    """Render the brand icon as an RGBA PNG byte string with 2x2 supersampling."""
    if size <= 0:
        raise ValueError("Icon size must be positive")
    offsets = (0.25, 0.75)
    rows = bytearray()
    for y in range(size):
        rows.append(0)  # PNG filter type 0 (None)
        for x in range(size):
            r_sum = g_sum = b_sum = a_sum = 0
            for oy in offsets:
                for ox in offsets:
                    r, g, b, a = _sample_pixel((x + ox) / size, (y + oy) / size)
                    r_sum += r * a
                    g_sum += g * a
                    b_sum += b * a
                    a_sum += a
            if a_sum == 0:
                rows.extend((0, 0, 0, 0))
            else:
                a_out = round(a_sum / 4.0)
                rows.extend(
                    (
                        min(255, round(r_sum / a_sum)),
                        min(255, round(g_sum / a_sum)),
                        min(255, round(b_sum / a_sum)),
                        min(255, a_out),
                    )
                )

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(rows), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def write_ico(path: Path, sizes: tuple[int, ...] = (16, 32, 64, 128, 256)) -> Path:
    """Write a multi-resolution PNG-backed Windows `.ico` file."""
    images = [(sz, render_icon_png(sz)) for sz in sizes]
    header = struct.pack("<HHH", 0, 1, len(images))
    entries = bytearray()
    payload = bytearray()
    offset = 6 + 16 * len(images)

    for sz, png_bytes in images:
        dim = 0 if sz >= 256 else sz
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png_bytes), offset))
        payload.extend(png_bytes)
        offset += len(png_bytes)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + bytes(entries) + bytes(payload))
    return path


def write_icns(path: Path) -> Path:
    """Write a macOS `.icns` container with embedded PNG icon chunks."""
    # (chunk type, pixel dimension)
    chunk_specs = (
        (b"icp4", 16),
        (b"icp5", 32),
        (b"icp6", 64),
        (b"ic07", 128),
        (b"ic08", 256),
        (b"ic09", 512),
    )
    body = bytearray()
    for tag, sz in chunk_specs:
        png_bytes = render_icon_png(sz)
        body.extend(tag)
        body.extend(struct.pack(">I", 8 + len(png_bytes)))
        body.extend(png_bytes)

    total_len = 8 + len(body)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"icns" + struct.pack(">I", total_len) + bytes(body))
    return path
