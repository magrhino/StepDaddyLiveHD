"""Segments hidden in GIF pixels: decoding, limits and the /content path."""

import gzip
import random
import struct
import sys
import types

import pytest

try:
    import rxconfig  # noqa: F401  (real config when reflex is installed)
except ImportError:
    sys.modules["rxconfig"] = types.SimpleNamespace(
        config=types.SimpleNamespace(
            api_url="http://localhost:3535", proxy_content=True, socks5=""
        )
    )

from StepDaddyLiveHD import backend, gif_segment
from StepDaddyLiveHD.segment_stats import container

_rng = random.Random(7)
# Random packets fill the LZW table; the zeros make it emit long runs.
TS = (
    b"".join(b"\x47" + _rng.randbytes(187) for _ in range(60))
    + (b"\x47" + bytes(187)) * 40
)
GREY = bytes(v for i in range(256) for v in (i, 0, 0))


def lzw(data, min_size=8):
    """GIF LZW encoder. Leaves the table full rather than clearing it."""
    clear, end = 1 << min_size, (1 << min_size) + 1
    table = {bytes([i]): i for i in range(clear)}
    size, width = end + 1, min_size + 1
    bits = nbits = 0
    out = bytearray()

    def emit(code):
        nonlocal bits, nbits
        bits |= code << nbits
        nbits += width
        while nbits >= 8:
            out.append(bits & 0xFF)
            bits >>= 8
            nbits -= 8

    emit(clear)
    run = b""
    for i in range(len(data)):
        grown = run + data[i : i + 1]
        if grown in table:
            run = grown
            continue
        emit(table[run])
        if size < 4096:
            table[grown] = size
            size += 1
            if size == (1 << width) + 1 and width < 12:
                width += 1
        run = data[i : i + 1]
    if run:
        emit(table[run])
    if size == 1 << width and width < 12:  # the decoder adds one more entry
        width += 1
    emit(end)
    if nbits:
        out.append(bits & 0xFF)
    return bytes(out)


def blocks(data):
    parts = [data[i : i + 255] for i in range(0, len(data), 255)]
    return b"".join(bytes([len(p)]) + p for p in parts) + b"\0"


def gif(pixels, width=64, palette=GREY, local=False, interlace=False, size=None):
    height = -(-len(pixels) // width)
    pixels = pixels.ljust(width * height, b"\0")
    if interlace:
        order = [
            y
            for start, step in ((0, 8), (4, 8), (2, 4), (1, 2))
            for y in range(start, height, step)
        ]
        pixels = b"".join(pixels[y * width : (y + 1) * width] for y in order)
    w, h = size or (width, height)
    screen = struct.pack("<HHBBB", w, h, 0 if local else 0x87, 0, 0)
    flags = (0x87 if local else 0) | (0x40 if interlace else 0)
    return (
        b"GIF89a"
        + screen
        + (b"" if local else palette)
        + b"\x21\xf9\x04\0\0\0\0\0"  # graphic control extension
        + b"\x2c"
        + struct.pack("<HHHHB", 0, 0, w, h, flags)
        + (palette if local else b"")
        + b"\x08"
        + blocks(lzw(pixels))
        + b"\x3b"
    )


def hidden(ts=TS, blob=None, prefix=b"junk"):
    """Payload bytes as DLHD's CDN escapes them: no bare FF or 31."""
    blob = gzip.compress(ts) if blob is None else blob
    raw = prefix + gif_segment.MAGIC_GIF + struct.pack(">I", len(blob)) + blob
    return raw.replace(b"\xff", b"\xff\x01").replace(b"\x31", b"\xff\x02")


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("interlace", [False, True])
def test_gif_pixels(local, interlace):
    data = gif(hidden(), local=local, interlace=interlace)
    assert backend.unwrap_now(data) == TS


def test_shuffled_palette():
    order = list(range(256))
    random.Random(1).shuffle(order)
    palette = bytes(v for i in range(256) for v in (order[i], 9, 9))
    pixels = hidden().translate(bytes(order.index(i) for i in range(256)))
    assert backend.unwrap_now(gif(pixels, palette=palette)) == TS


@pytest.mark.parametrize(
    "data",
    [
        gif(b"no marker here" * 20),
        gif(hidden(blob=b"not gzip")),
        gif(hidden(blob=gzip.compress(TS)[:-20])),
        gif(hidden(ts=b"not a transport stream")),
        gif(hidden())[:3000],
        gif(hidden())[:20],
        b"GIF89a",
    ],
)
def test_unusable_gif_fails(data):
    # Never served as is: a GIF starts with 0x47, the TS sync byte.
    with pytest.raises(ValueError, match="TS payload not found"):
        backend.unwrap_now(data)


def test_gif_never_reaches_the_sync_scan():
    data = bytearray(gif(b"no marker here" * 40))
    data[188] = 0x47
    with pytest.raises(ValueError, match="TS payload not found"):
        backend.unwrap_now(data)


def test_huge_dimensions_are_refused_before_decoding(monkeypatch):
    monkeypatch.setattr(gif_segment, "_lzw", lambda *a: pytest.fail("decoded"))
    assert gif_segment.gif_payload(gif(hidden(), size=(65535, 65535))) is None


def test_gzip_bomb_fails(monkeypatch):
    monkeypatch.setattr(backend, "MAX_DECODED_BYTES", len(TS) - 1)
    with pytest.raises(ValueError, match="exceeds size limit"):
        backend.unwrap_now(gif(hidden()))


def test_random_corruption_never_crashes():
    good = gif(hidden())
    rng = random.Random(3)
    for _ in range(60):
        data = bytearray(good)
        for _ in range(3):
            data[rng.randrange(6, len(data))] = rng.randrange(256)
        gif_segment.gif_payload(bytes(data))


def test_container_is_gif_not_ts():
    assert container(gif(hidden())) == "gif"
