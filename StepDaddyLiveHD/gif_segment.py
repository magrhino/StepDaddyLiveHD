"""Extraction of media segments that DLHD's CDN hides in GIF pixels.

The GIF's palette maps each pixel to a payload byte (the entry's red value).
The bytes are escaped, and hold a marker, a big-endian length and a gzip blob
with the MPEG-TS. Ported from upstream (Plaza4756/StepDaddyLiveHD#32), with size
limits. Pure Python with no reflex/rxconfig imports, like ``events.py``.
"""

import re
import struct

GIF_SIGNATURES = (b"GIF87a", b"GIF89a")
MAGIC_GIF = b"TIKTIKGF"

# Larger images are refused before any pixel is decoded.
MAX_GIF_PIXELS = 32 * 1024 * 1024
MAX_LZW_CODES = 4096

# FF 01 -> FF, FF 02 -> 31, FF xx -> xx
_ESCAPED = re.compile(rb"\xff(.)", re.DOTALL)
_UNESCAPE = {b"\x01": b"\xff", b"\x02": b"\x31"}


def is_gif(data: bytes) -> bool:
    return data[:6] in GIF_SIGNATURES


def _sub_blocks(data: bytes, pos: int) -> tuple[bytes, int]:
    """Join the length-prefixed blocks at ``pos``; also returns the end offset."""
    parts = []
    while pos < len(data):
        size = data[pos]
        pos += 1
        if not size:
            break
        parts.append(data[pos : pos + size])
        pos += size
    return b"".join(parts), pos


def _lzw(min_size: int, data: bytes, limit: int) -> bytes:
    """Decode GIF LZW, stopping at ``limit`` bytes or at the first bad code."""
    clear, end = 1 << min_size, (1 << min_size) + 1
    base = [bytes([i]) for i in range(clear)] + [b"", b""]
    table, width, prev = base[:], min_size + 1, b""
    out = bytearray()
    bits = nbits = 0
    for byte in data:
        bits |= byte << nbits
        nbits += 8
        while nbits >= width:
            code = bits & ((1 << width) - 1)
            bits >>= width
            nbits -= width
            if code == clear:
                table, width, prev = base[:], min_size + 1, b""
                continue
            if code == end:
                return bytes(out)
            if code < len(table):
                entry = table[code]
            elif code == len(table) and prev:
                entry = prev + prev[:1]
            else:
                return bytes(out)
            out += entry
            if len(out) >= limit:
                return bytes(out[:limit])
            # A full table stays as it is until the next clear code.
            if prev and len(table) < MAX_LZW_CODES:
                table.append(prev + entry[:1])
                if len(table) == 1 << width and width < 12:
                    width += 1
            prev = entry
    return bytes(out)


def _deinterlace(pixels: bytes, width: int, height: int) -> bytes:
    out, src = bytearray(len(pixels)), 0
    for start, step in ((0, 8), (4, 8), (2, 4), (1, 2)):
        for y in range(start, height, step):
            out[y * width : (y + 1) * width] = pixels[src : src + width]
            src += width
    return bytes(out)


def _red_values(data: bytes) -> bytes | None:
    """The red value of every pixel in the first frame."""
    pos, palette = 13, b""
    if data[10] & 0x80:
        size = 3 << ((data[10] & 7) + 1)
        palette, pos = data[pos : pos + size], pos + size

    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag == 0x21:  # extension: skip its label and blocks
            _, pos = _sub_blocks(data, pos + 1)
            continue
        if tag != 0x2C:  # trailer, or not a GIF block
            return None

        width, height = struct.unpack_from("<HH", data, pos + 4)
        flags = data[pos + 8]
        pos += 9
        if flags & 0x80:
            size = 3 << ((flags & 7) + 1)
            palette, pos = data[pos : pos + size], pos + size
        count = width * height
        min_size = data[pos]
        if not palette or not 0 < count <= MAX_GIF_PIXELS or not 2 <= min_size <= 8:
            return None

        compressed, _ = _sub_blocks(data, pos + 1)
        pixels = _lzw(min_size, compressed, count)
        if len(pixels) < count:
            return None
        if flags & 0x40:
            pixels = _deinterlace(pixels, width, height)
        return pixels.translate(palette[::3].ljust(256, b"\0"))
    return None


def gif_payload(data: bytes) -> bytes | None:
    """The gzip blob hidden in a GIF, or None if there isn't a complete one."""
    if not is_gif(data):
        return None
    try:
        raw = _red_values(data)
    except (IndexError, struct.error):  # truncated GIF
        return None
    if raw is None:
        return None
    raw = _ESCAPED.sub(lambda m: _UNESCAPE.get(m[1], m[1]), raw)

    pos = raw.find(MAGIC_GIF)
    start = pos + len(MAGIC_GIF) + 4
    if pos < 0 or start > len(raw):
        return None
    size = int.from_bytes(raw[start - 4 : start], "big")
    blob = raw[start : start + size]
    if len(blob) != size or blob[:2] != b"\x1f\x8b":
        return None
    return blob
