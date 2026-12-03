"""Segment unwrapping: the bytes.find scans match the old per-byte scans, and
/content decodes segments off the event loop."""

import asyncio
import gzip
import random
import struct
import sys
import tracemalloc
import types
import zlib

import pytest

try:
    import rxconfig  # noqa: F401  (real config when reflex is installed)
except ImportError:
    sys.modules["rxconfig"] = types.SimpleNamespace(
        config=types.SimpleNamespace(
            api_url="http://localhost:3535", proxy_content=True, socks5=""
        )
    )

from fastapi.testclient import TestClient

from StepDaddyLiveHD import backend
from StepDaddyLiveHD.utils import encrypt

# --------------------------------------------------------------------------
# Reference: the per-byte scans backend.py used before bytes.find.
# --------------------------------------------------------------------------


def old_find_pixel(rgb):
    if not rgb or len(rgb) < 0x0C:
        return -1
    for i in range(len(rgb) - 7):
        if rgb[i] != backend.MAGIC_PIX[0]:
            continue
        if rgb[i : i + len(backend.MAGIC_PIX)] == backend.MAGIC_PIX:
            return i
    return -1


def old_unwrap_pixels(data):
    rgb = backend.png_rgb(data)
    idx = old_find_pixel(rgb)
    if rgb is None or idx < 0 or idx + 12 > len(rgb):
        return None
    size = int.from_bytes(rgb[idx + 8 : idx + 12], "big")
    if size <= 0 or idx + 12 + size > len(rgb):
        return None
    blob = rgb[idx + 12 : idx + 12 + size]
    if len(blob) < 2 or blob[0] != 0x1F or blob[1] != 0x8B:
        return None
    try:
        out = backend.gunzip(blob)
    except zlib.error:
        return None
    if not out or out[0] != backend.TS_SYNC:
        return None
    return out


def old_unwrap_segment(data):
    data = bytes(data)
    hit = backend.webp_exif_ts(data)
    if hit:
        return hit
    hit = backend.png_iend_ts(data)
    if hit:
        return hit
    if len(data) >= 8 and data[0] == 0x89 and data[1] == 0x50:
        try:
            hit = old_unwrap_pixels(data)
        except zlib.error:
            hit = None
        if hit:
            return hit
        raise ValueError("TS payload not found")
    raw, gz = backend.MAGIC_TS_RAW, backend.MAGIC_TS_GZ
    for i in range(len(data) - len(raw)):
        if data[i : i + len(raw)] == raw:
            payload = data[i + len(raw) :]
            if payload and payload[0] == backend.TS_SYNC:
                return payload
    for i in range(len(data) - len(gz)):
        if data[i : i + len(gz)] == gz:
            return backend.gunzip(data[i + len(gz) :])
    for i in range(len(data) - backend.TS_PACKET_SIZE):
        if (
            data[i] == backend.TS_SYNC
            and data[i + backend.TS_PACKET_SIZE] == backend.TS_SYNC
        ):
            return data[i:]
    raise ValueError("TS payload not found")


def old_unwrap_now(data):
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return data
    data = bytes(data)
    try:
        out = old_unwrap_segment(data)
    except zlib.error:
        return data
    if not out or out[0] != backend.TS_SYNC:
        return data
    return out


def outcome(fn, data):
    try:
        return "ok", fn(data)
    except Exception as e:
        return "error", type(e)


def assert_same(data, expected=None):
    old = outcome(old_unwrap_segment, data)
    new = outcome(backend.unwrap_segment, data)
    assert new == old
    assert outcome(backend.unwrap_now, data) == outcome(old_unwrap_now, data)
    if expected is not None:
        assert new == expected


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------

rng = random.Random(15)
TS = b"".join(b"\x47" + rng.randbytes(187) for _ in range(4))


def junk(n, seed=0):
    """Random bytes with no TS sync byte, so only planted markers match."""
    return random.Random(seed).randbytes(n).replace(b"\x47", b"\x48")


def png_chunk(kind, body):
    return (
        struct.pack(">I", len(body))
        + kind
        + body
        + struct.pack(">I", zlib.crc32(kind + body))
    )


def png(width, height, rgb):
    stride = width * 3
    raw = bytearray()
    for y in range(height):
        line = rgb[y * stride : (y + 1) * stride]
        if y % 2:  # Sub filter on odd rows, None on even rows
            raw.append(1)
            raw += bytes(
                (line[i] - (line[i - 3] if i >= 3 else 0)) & 0xFF for i in range(stride)
            )
        else:
            raw.append(0)
            raw += line
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(bytes(raw)))
        + png_chunk(b"IEND", b"")
    )


def pixel_png(offset_from_end=40):
    width, height = 64, 48
    gz = gzip.compress(TS)
    body = backend.MAGIC_PIX + struct.pack(">I", len(gz)) + gz
    rgb = bytearray(junk(width * height * 3, seed=1))
    at = len(rgb) - len(body) - offset_from_end
    rgb[at : at + len(body)] = body
    return png(width, height, bytes(rgb))


# --------------------------------------------------------------------------
# Equivalence per marker type
# --------------------------------------------------------------------------


def test_webp_exif():
    exif = b"EXIF" + struct.pack("<I", len(TS)) + TS
    other = b"VP8 " + struct.pack("<I", 3) + b"abc\x00"
    body = b"WEBP" + other + exif
    data = b"RIFF" + struct.pack("<I", len(body)) + body
    assert_same(data, ("ok", TS))


def test_png_after_iend():
    assert_same(png(4, 4, junk(48)) + TS, ("ok", TS))


@pytest.mark.parametrize("offset_from_end", [0, 40, 3000])
def test_png_pixels(offset_from_end):
    assert_same(pixel_png(offset_from_end), ("ok", TS))


def test_png_without_payload_is_not_found():
    assert_same(png(8, 8, junk(192)), ("error", ValueError))


def test_tiktikraw():
    raw = backend.MAGIC_TS_RAW
    assert_same(junk(500) + raw + TS, ("ok", TS))
    # A first marker not followed by a sync byte is skipped.
    assert_same(junk(50) + raw + b"x" + junk(50, 2) + raw + TS, ("ok", TS))
    # A marker at the very end has no payload; the old scan never matched it.
    assert_same(junk(500) + raw)
    # One byte after the marker: the last offset the old scan matched.
    assert_same(junk(500) + raw + b"\x47", ("ok", b"\x47"))


def test_tiktiktsgz():
    gz = backend.MAGIC_TS_GZ
    assert_same(junk(500) + gz + gzip.compress(TS), ("ok", TS))
    # A broken gzip payload raises zlib.error; unwrap_now returns the input.
    assert_same(junk(500) + gz + b"not gzip", ("error", zlib.error))
    # A marker at the very end: the old scan skipped it.
    assert_same(junk(500) + gz)
    assert_same(TS + gz)
    # One byte after the marker: the old scan tried to gunzip it.
    assert_same(junk(500) + gz + b"x", ("error", zlib.error))


def test_bare_ts_sync():
    assert_same(junk(1000) + TS, ("ok", TS))
    # A lone sync byte without a second one 188 bytes later is skipped.
    assert_same(junk(10) + b"\x47" + junk(300, 3) + TS, ("ok", TS))
    # Last position the old scan checked: i = len - 189.
    tail = b"\x47" + junk(187, 4) + b"\x47"
    assert_same(junk(30) + tail, ("ok", tail))


def test_not_found():
    assert_same(b"", ("error", ValueError))
    assert_same(junk(2000), ("error", ValueError))
    # Shorter than a packet, with sync bytes.
    assert_same(b"\x47" * 100, ("error", ValueError))
    assert_same(b"\x47" * 188, ("error", ValueError))
    assert_same(b"\x47" * 189, ("ok", b"\x47" * 189))


def test_random_inputs_match_old_scan():
    pieces = [
        b"\x47",
        backend.MAGIC_TS_RAW,
        backend.MAGIC_TS_GZ,
        b"TIKTIK",
        gzip.compress(TS[:200]),
    ]
    r = random.Random(1515)
    for n in range(300):
        data = bytearray(junk(r.randrange(0, 600), seed=n))
        for _ in range(r.randrange(0, 6)):
            at = r.randrange(0, len(data) + 1)
            data[at:at] = r.choice(pieces)
        assert_same(bytes(data))


def test_find_pixel_matches_old_scan():
    for rgb in [None, b"", b"TIKTIKPX", b"xxxxTIKTIKPX", b"TIKTIKP" * 9 + b"X"]:
        assert backend.find_pixel(rgb) == old_find_pixel(rgb)
    rgb = junk(5000) + backend.MAGIC_PIX + b"tail"
    assert backend.find_pixel(rgb) == old_find_pixel(rgb) == 5000


def test_unwrap_now_accepts_bytearray():
    assert backend.unwrap_now(bytearray(junk(100) + TS)) == TS


# --------------------------------------------------------------------------
# Decompression output is bounded
# --------------------------------------------------------------------------


def test_bounded_decompress_matches_zlib_below_the_limit():
    gz = gzip.compress(TS)
    assert backend.gunzip(gz) == zlib.decompress(gz, 31) == TS
    # Trailing bytes after the gzip member are ignored, as before.
    assert backend.gunzip(gz + b"junk") == TS
    assert backend.inflate_zlib(zlib.compress(TS)) == TS
    for bad in [b"", gz[:-3], b"not gzip"]:
        with pytest.raises(zlib.error):
            backend.gunzip(bad)


def test_bounded_decompress_limit_is_inclusive(monkeypatch):
    monkeypatch.setattr(backend, "MAX_DECODED_BYTES", 100)
    assert backend.gunzip(gzip.compress(b"a" * 100)) == b"a" * 100
    with pytest.raises(ValueError, match="size limit"):
        backend.gunzip(gzip.compress(b"a" * 101))
    with pytest.raises(ValueError, match="size limit"):
        backend.inflate_zlib(zlib.compress(b"a" * 101))


BOMB = gzip.compress(b"\0" * (backend.MAX_DECODED_BYTES + 1))


def test_gzip_bomb_after_marker_fails():
    assert len(BOMB) < 100_000
    data = junk(500) + backend.MAGIC_TS_GZ + BOMB
    with pytest.raises(ValueError, match="size limit"):
        backend.unwrap_segment(data)
    with pytest.raises(ValueError, match="size limit"):
        backend.unwrap_now(data)


def test_png_idat_bomb_fails():
    width = backend.MAX_PNG_DIMENSION
    height = backend.MAX_DECODED_BYTES // (1 + width * 3) + 1
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\0" * (height * (1 + width * 3)))
    data = (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", idat)
        + png_chunk(b"IEND", b"")
    )
    with pytest.raises(ValueError, match="size limit"):
        backend.unwrap_segment(data)


# --------------------------------------------------------------------------
# IHDR validation
# --------------------------------------------------------------------------


def png_with_ihdr(ihdr, idat=b""):
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(idat))
        + png_chunk(b"IEND", b"")
    )


def test_png_rgb_decodes_valid_png():
    rgb = junk(16 * 6 * 3, seed=2)
    assert backend.png_rgb(png(16, 6, rgb)) == rgb


def test_png_rgb_decodes_at_dimension_limit():
    rgb = junk(backend.MAX_PNG_DIMENSION * 3, seed=3)
    assert backend.png_rgb(png(backend.MAX_PNG_DIMENSION, 1, rgb)) == rgb


@pytest.mark.parametrize(
    "width, height",
    [
        (backend.MAX_PNG_DIMENSION + 1, 1),
        (1, backend.MAX_PNG_DIMENSION + 1),
        (0xFFFFFFFF, 0xFFFFFFFF),
    ],
)
def test_png_rgb_rejects_huge_dimensions(width, height):
    data = png_with_ihdr(struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    assert backend.png_rgb(data) is None
    with pytest.raises(ValueError, match="not found"):
        backend.unwrap_segment(data)


def test_png_rgb_does_not_allocate_beyond_inflated_data():
    side = backend.MAX_PNG_DIMENSION
    data = png_with_ihdr(
        struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0), b"\0" * 100
    )
    tracemalloc.start()
    try:
        assert backend.png_rgb(data) is None
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 1024 * 1024  # the RGB buffer would be 48 MiB


@pytest.mark.parametrize("length", [0, 8, 12])
def test_png_rgb_rejects_short_ihdr(length):
    ihdr = struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0)[:length]
    data = png_with_ihdr(ihdr, b"\0" * (8 * 25))
    assert backend.png_rgb(data) is None
    with pytest.raises(ValueError, match="not found"):
        backend.unwrap_segment(data)


def rgba_png(width, height, rows):
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return png_with_ihdr(ihdr, b"".join(b"\0" + row for row in rows))


def test_png_rgb_decodes_rgba_and_rejects_truncated_data():
    width, height = 5, 3
    rgba = junk(width * height * 4, seed=4)
    rows = [rgba[y * width * 4 : (y + 1) * width * 4] for y in range(height)]
    rgb = b"".join(rgba[i : i + 3] for i in range(0, len(rgba), 4))
    assert backend.png_rgb(rgba_png(width, height, rows)) == rgb
    # One byte short of the last scanline.
    rows[-1] = rows[-1][:-1]
    assert backend.png_rgb(rgba_png(width, height, rows)) is None


def test_content_short_ihdr_returns_502(monkeypatch):
    body = png_with_ihdr(b"\0" * 8)
    monkeypatch.setattr(
        backend.step_daddy._session,
        "stream",
        lambda method, url, headers=None: FakeSegment(body),
    )
    path = f"/content/{encrypt('https://cdn.test/s.png')}/{encrypt('https://src.test/1')}.ts"
    r = TestClient(backend.fastapi_app).get(path)
    assert r.status_code == 502
    assert r.json() == {"error": "Unable to decode media segment"}


# --------------------------------------------------------------------------
# /content decodes off the event loop
# --------------------------------------------------------------------------


class FakeSegment:
    status_code, headers, url, text = 200, {}, "https://cdn.test/s", ""

    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_content(self, chunk_size=None):
        yield self.body[:100]
        yield self.body[100:]

    aiter_bytes = aiter_raw = aiter_content


def test_content_unwraps_segment_in_worker_thread(monkeypatch):
    body = junk(300) + backend.MAGIC_TS_RAW + TS
    monkeypatch.setattr(
        backend.step_daddy._session,
        "stream",
        lambda method, url, headers=None: FakeSegment(body),
    )
    calls = []
    real_unwrap_now = backend.unwrap_now

    def spy(data):
        try:
            asyncio.get_running_loop()
            calls.append("event loop")
        except RuntimeError:
            calls.append("worker thread")
        return real_unwrap_now(data)

    monkeypatch.setattr(backend, "unwrap_now", spy)
    path = f"/content/{encrypt('https://cdn.test/s.png')}/{encrypt('https://src.test/1')}.ts"
    r = TestClient(backend.fastapi_app).get(path)
    assert r.status_code == 200
    assert r.content == TS
    assert calls == ["worker thread"]


def test_content_decode_failure_in_worker_thread_returns_502(monkeypatch):
    monkeypatch.setattr(
        backend.step_daddy._session,
        "stream",
        lambda method, url, headers=None: FakeSegment(png(8, 8, junk(192))),
    )
    path = f"/content/{encrypt('https://cdn.test/s.png')}/{encrypt('https://src.test/1')}.ts"
    r = TestClient(backend.fastapi_app).get(path)
    assert r.status_code == 502
    assert r.json() == {"error": "Unable to decode media segment"}


def test_content_gzip_bomb_returns_502(monkeypatch):
    body = junk(300) + backend.MAGIC_TS_GZ + BOMB
    monkeypatch.setattr(
        backend.step_daddy._session,
        "stream",
        lambda method, url, headers=None: FakeSegment(body),
    )
    path = f"/content/{encrypt('https://cdn.test/s.png')}/{encrypt('https://src.test/1')}.ts"
    r = TestClient(backend.fastapi_app).get(path)
    assert r.status_code == 502
    assert r.json() == {"error": "Unable to decode media segment"}
