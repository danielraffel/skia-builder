#!/usr/bin/env python3
"""Writes a C++ header holding the picture page's test font and PNG.

Both are built here from rectangles and four colors, so the expected pixels are
exact and no third-party font or image is committed.
"""
import struct
import sys
import zlib

# Outlines in pixels at text size 64 (units per em 64), y up, clockwise.
GLYPHS = [
    [],  # .notdef draws nothing, so a missing character leaves no ink
    [(4, 0), (4, 48), (16, 48), (16, 12), (36, 12), (36, 0)],  # L
    [(16, 0), (16, 36), (4, 36), (4, 48), (40, 48), (40, 36), (28, 36), (28, 0)],  # T
]
ADVANCE = 48


def glyph(points):
    if not points:
        return b""
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    data = struct.pack(">hhhhhHH", 1, min(xs), min(ys), max(xs), max(ys), len(points) - 1, 0)
    data += b"\x01" * len(points)  # on curve, 16-bit deltas
    for axis in (xs, ys):
        data += b"".join(struct.pack(">h", b - a) for a, b in zip([0] + axis, axis))
    return data + b"\0" * (-len(data) % 4)


def font():
    glyphs = [glyph(g) for g in GLYPHS]
    offsets = [sum(map(len, glyphs[:i])) for i in range(len(glyphs) + 1)]
    count = len(glyphs)
    # Format 4 cmap: one segment each for L and T, then the required end segment.
    segments = [(ord("L"), 1), (ord("T"), 2), (0xFFFF, 0)]
    codes = [c for c, _ in segments]
    deltas = [(g - c) & 0xFFFF for c, g in segments]
    body = struct.pack(">4H", len(segments) * 2, 4, 1, 2)
    body += struct.pack(f">{len(codes)}HH{len(codes)}H", *codes, 0, *codes)
    body += struct.pack(f">{len(deltas)}H", *deltas) + b"\0\0" * len(segments)
    cmap = struct.pack(">HHHHI", 0, 1, 3, 1, 12) + struct.pack(">3H", 4, len(body) + 6, 0) + body
    name = "PictureTest".encode("utf-16-be")
    tables = {
        "cmap": cmap,
        "glyf": b"".join(glyphs),
        "head": struct.pack(">IIIIHHqqhhhhHHhhh", 0x10000, 0x10000, 0, 0x5F0F3CF5, 3, 64,
                            0, 0, 0, 0, 40, 48, 0, 8, 2, 0, 0),  # short loca offsets
        "hhea": struct.pack(">IhhhHhhhhhhhhhhhH", 0x10000, 48, -16, 0, ADVANCE, 0, 0, 40,
                            1, 0, 0, 0, 0, 0, 0, 0, count),
        "hmtx": b"".join(struct.pack(">Hh", ADVANCE, min((p[0] for p in g), default=0))
                         for g in GLYPHS),
        "loca": struct.pack(f">{len(offsets)}H", *(o // 2 for o in offsets)),
        "maxp": struct.pack(">IH13H", 0x10000, count, 8, 1, 0, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0),
        "name": struct.pack(">HHH", 0, 1, 18) + struct.pack(">6H", 3, 1, 0x409, 1, len(name), 0)
                + name,
        "post": struct.pack(">IIhhIIIII", 0x30000, 0, 0, 0, 0, 0, 0, 0, 0),
    }
    offset = 12 + 16 * len(tables)
    directory, data = b"", b""
    for tag, table in tables.items():
        padded = table + b"\0" * (-len(table) % 4)
        checksum = sum(struct.unpack(f">{len(padded) // 4}I", padded)) & 0xFFFFFFFF
        directory += struct.pack(">4sIII", tag.encode(), checksum, offset + len(data), len(table))
        data += padded
    return struct.pack(">IHHHH", 0x10000, len(tables), 128, 3, len(tables) * 16 - 128) + directory + data


def png():
    """8x8 RGB, one color per quadrant."""
    top = bytes((10, 200, 120)) * 4 + bytes((240, 30, 60)) * 4
    bottom = bytes((20, 40, 220)) * 4 + bytes((250, 220, 30)) * 4
    rows = (b"\0" + top) * 4 + (b"\0" + bottom) * 4

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: make_picture_assets.py <out-header>")
    with open(sys.argv[1], "w") as out:
        for symbol, data in (("kTestFont", font()), ("kTestPng", png())):
            out.write(f"constexpr unsigned char {symbol}[] = {{{','.join(map(str, data))}}};\n")
