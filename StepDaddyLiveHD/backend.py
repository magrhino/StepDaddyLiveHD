import asyncio
import contextlib
import hashlib
import logging
import os
import random
import tempfile
import time
import zlib
from datetime import UTC, datetime
from urllib.parse import urlparse

from fastapi import FastAPI, Response, status
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from rxconfig import config
from StepDaddyLiveHD.events import (
    EventSettings,
    SlotPlanner,
    SlotStream,
    guide_xmltv,
    slots_needed,
    slots_playlist,
)
from StepDaddyLiveHD.gif_segment import gif_payload, is_gif
from StepDaddyLiveHD.segment_stats import SegmentStats
from StepDaddyLiveHD.step_daddy import Channel, StepDaddy, UpstreamBlocked

from .utils import InvalidToken, ensure_public_url, urlsafe_base64_decode

logger = logging.getLogger(__name__)

fastapi_app = FastAPI()
step_daddy = StepDaddy()
segment_stats = SegmentStats()
event_settings = EventSettings.from_env()
slot_planner = SlotPlanner(event_settings)
# Room for every event slot plus some direct /stream viewers, so a full set of
# slots doesn't thrash the token cache.
step_daddy.cache_size = max(step_daddy.cache_size, event_settings.slots + 8)

CHANNEL_RETRY_SECONDS = 60  # wait before retrying a failed channel list load


@fastapi_app.get("/stream/{channel_id}.m3u8")
async def stream(channel_id: str):
    if step_daddy.nsfw_ids_unknown():
        return JSONResponse(content={"error": "Channel list not loaded yet"},
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            headers={"Retry-After": str(CHANNEL_RETRY_SECONDS)})
    if step_daddy.is_hidden(channel_id):
        return JSONResponse(content={"error": "Stream not found"}, status_code=status.HTTP_404_NOT_FOUND)
    try:
        return Response(
            content=await step_daddy.stream(channel_id),
            media_type="application/vnd.apple.mpegurl",
            headers={
                "Content-Disposition": f"attachment; filename={channel_id}.m3u8"}
        )
    except IndexError:
        return JSONResponse(content={"error": "Stream not found"}, status_code=status.HTTP_404_NOT_FOUND)
    except UpstreamBlocked as e:
        return _blocked_response(e)
    except Exception as e:
        logger.warning("Stream %s failed: %s", channel_id, e)
        return JSONResponse(content={"error": "Stream failed"}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _blocked_response(e: UpstreamBlocked, **extra):
    return JSONResponse(content={"error": str(e), **extra},
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        headers={"Retry-After": str(max(1, int(e.retry_after)))})


def _invalid_token_response():
    return JSONResponse(content={"error": "Invalid request"}, status_code=status.HTTP_400_BAD_REQUEST)


@fastapi_app.get("/key/{url}/{host}")
async def key(url: str, host: str):
    try:
        return Response(
            content=await step_daddy.key(url, host),
            media_type="application/octet-stream",
            headers={"Content-Disposition": "attachment; filename=key"}
        )
    except InvalidToken as e:
        logger.info("Key request refused: %s", e)
        return _invalid_token_response()
    except UpstreamBlocked as e:
        return _blocked_response(e)
    except Exception as e:
        logger.warning("Key request failed: %s", e)
        return JSONResponse(content={"error": "Key request failed"}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

# TIKTIKTSGZ - gzip-compressed MPEG-TS follows the marker
MAGIC_TS_GZ = b"TIKTIKTSGZ"
# TIKTIKRAW  - raw MPEG-TS follows the marker
MAGIC_TS_RAW = b"TIKTIKRAW"
# TIKTIKPX   - marker embedded in decoded PNG pixels
MAGIC_PIX = b"TIKTIKPX"

TS_SYNC = 0x47          # MPEG-TS sync byte
TS_PACKET_SIZE = 0xBC  # 188 bytes

MAX_SEGMENT_BYTES = 32 * 1024 * 1024  # larger upstream segments are refused


# --------------------------------------------------------------------------
# Decompression helpers
# --------------------------------------------------------------------------

# Decompressed segment data larger than this is refused (zip bomb guard).
MAX_DECODED_BYTES = 32 * 1024 * 1024


def bounded_decompress(data: bytes, wbits: int) -> bytes:
    d = zlib.decompressobj(wbits)
    out = d.decompress(data, MAX_DECODED_BYTES + 1)
    if len(out) > MAX_DECODED_BYTES:
        raise ValueError("Decompressed segment exceeds size limit")
    if not d.eof:
        raise zlib.error("incomplete or truncated stream")
    return out


def gunzip(data: bytes) -> bytes:
    return bounded_decompress(data, 16 + zlib.MAX_WBITS)


def inflate_zlib(data: bytes) -> bytes:
    return bounded_decompress(data, zlib.MAX_WBITS)


def paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


# --------------------------------------------------------------------------
# Container probes
# --------------------------------------------------------------------------

def webp_exif_ts(data: bytes) -> bytes | None:
    if len(data) < 0x10:
        return None
    if data[0:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None

    pos = 0x0C
    while pos + 8 <= len(data):
        chunk_type = data[pos:pos + 4]
        chunk_size = int.from_bytes(data[pos + 4:pos + 8], "little")
        pos += 8
        if chunk_size < 0 or pos + chunk_size > len(data):
            return None
        if chunk_type == b"EXIF":
            payload = data[pos:pos + chunk_size]
            # A valid payload starts with the TS sync byte and repeats it 188
            # bytes later (i.e. the next packet).
            if len(payload) > TS_PACKET_SIZE \
                    and payload[0] == TS_SYNC \
                    and payload[TS_PACKET_SIZE] == TS_SYNC:
                return payload
            return None
        # RIFF chunks are word aligned: pad odd-sized chunks with one byte.
        pos += chunk_size + (chunk_size & 1)

    return None


def png_iend_ts(data: bytes) -> bytes | None:
    if len(data) < 0x10 or data[0] != 0x89 or data[1] != 0x50:  # '\\x89P'
        return None

    pos = 0x08
    while pos + 8 <= len(data):
        chunk_len = int.from_bytes(data[pos:pos + 4], "big")
        if chunk_len > len(data) - pos - 12:
            return None
        chunk_type = data[pos + 4:pos + 8]
        pos += 8 + chunk_len + 4
        if chunk_type == b"IEND":
            if pos < len(data) \
                    and data[pos] == TS_SYNC \
                    and pos + TS_PACKET_SIZE < len(data) \
                    and data[pos + TS_PACKET_SIZE] == TS_SYNC:
                return data[pos:]
            return None

    return None


# --------------------------------------------------------------------------
# PNG decoding (pixel steganography path)
# --------------------------------------------------------------------------

# Larger IHDR dimensions are refused before any buffer is sized from them.
MAX_PNG_DIMENSION = 4096


def png_rgb(data: bytes) -> bytes | None:
    if len(data) < 8 or data[0] != 0x89 or data[1] != 0x50:
        return None

    width = height = 0
    bit_depth = colour_type = interlace = 0
    idat = bytearray()

    pos = 0x08
    while pos + 8 <= len(data):
        chunk_len = int.from_bytes(data[pos:pos + 4], "big")
        if chunk_len > len(data) - pos - 12:
            return None
        chunk_type = data[pos + 4:pos + 8]
        if chunk_type == b"IHDR":
            if chunk_len != 13:  # fixed IHDR size; shorter would IndexError
                return None
            chunk = data[pos + 8:pos + 8 + chunk_len]
            width = int.from_bytes(chunk[0:4], "big")
            height = int.from_bytes(chunk[4:8], "big")
            bit_depth = chunk[8]
            colour_type = chunk[9]
            interlace = chunk[12]
        elif chunk_type == b"IDAT":
            idat += data[pos + 8:pos + 8 + chunk_len]
        elif chunk_type == b"IEND":
            break
        pos += 12 + chunk_len

    if not width or not height or bit_depth != 8 or interlace \
            or (colour_type != 2 and colour_type != 6):
        return None
    if width > MAX_PNG_DIMENSION or height > MAX_PNG_DIMENSION:
        return None

    raw = inflate_zlib(idat)

    bpp = 4 if colour_type == 6 else 3
    stride = width * bpp
    if len(raw) < height * (1 + stride):
        return None
    out = bytearray(width * height * 3)

    prev = bytes(stride)      # previously reconstructed scanline
    off = 0                   # read cursor into `raw`
    dst = 0                   # write cursor into `out`

    for _ in range(height):
        if off + 1 + stride > len(raw):
            return None
        ftype = raw[off]
        line = raw[off + 1:off + 1 + stride]
        off += 1 + stride

        if ftype == 0:                                    # filter: None
            if colour_type == 2:
                out[dst:dst + stride] = line
            else:
                j = dst
                for i in range(0, stride, 4):
                    out[j] = line[i]
                    out[j + 1] = line[i + 1]
                    out[j + 2] = line[i + 2]
                    j += 3
            dst += width * 3
            prev = line
            continue

        cur = bytearray(stride)
        for i in range(stride):
            left = cur[i - bpp] if i >= bpp else 0
            up = prev[i]
            upleft = prev[i - bpp] if i >= bpp else 0
            x = line[i]
            if ftype == 1:        # Sub
                x += left
            elif ftype == 2:      # Up
                x += up
            elif ftype == 3:      # Average
                x += (left + up) >> 1
            elif ftype == 4:      # Paeth
                x += paeth(left, up, upleft)
            else:
                return None
            cur[i] = x & 0xFF

        if colour_type == 2:
            out[dst:dst + stride] = cur
            dst += stride
        else:
            for i in range(0, stride, 4):
                out[dst] = cur[i]
                out[dst + 1] = cur[i + 1]
                out[dst + 2] = cur[i + 2]
                dst += 3
        prev = bytes(cur)

    return bytes(out)


def find_pixel(rgb: bytes | None) -> int:
    if not rgb or len(rgb) < 0x0C:
        return -1
    return rgb.find(MAGIC_PIX)


def unwrap_pixels(data: bytes) -> bytes | None:
    rgb = png_rgb(data)
    idx = find_pixel(rgb)
    if rgb is None or idx < 0 or idx + 12 > len(rgb):
        return None

    size = int.from_bytes(rgb[idx + 8:idx + 12], "big")
    if size <= 0 or idx + 12 + size > len(rgb):
        return None

    blob = rgb[idx + 12:idx + 12 + size]
    if len(blob) < 2 or blob[0] != 0x1F or blob[1] != 0x8B:
        return None

    try:
        out = gunzip(blob)
    except zlib.error:
        return None

    if not out or out[0] != TS_SYNC:
        return None
    return out


def unwrap_gif(data: bytes) -> bytes | None:
    blob = gif_payload(data)
    if blob is None:
        return None
    try:
        out = gunzip(blob)
    except zlib.error:
        return None
    return out if out[:1] == b"\x47" else None


# --------------------------------------------------------------------------
# Top level segment unwrapping
# --------------------------------------------------------------------------

def unwrap_segment(data: bytes) -> bytes:
    data = bytes(data)

    # 0. GIF with the TS hidden in the decoded pixels. "G" is also the TS sync
    #    byte, so this must not fall through to the sync scan below.
    if is_gif(data):
        hit = unwrap_gif(data)
        if hit:
            return hit
        raise ValueError("TS payload not found")

    # 1. WebP with an EXIF chunk carrying the TS.
    hit = webp_exif_ts(data)
    if hit:
        return hit

    # 2. PNG with the TS appended after IEND.
    hit = png_iend_ts(data)
    if hit:
        return hit

    # 3. PNG with the TS hidden in the decoded pixels.
    is_png = len(data) >= 8 and data[0] == 0x89 and data[1] == 0x50
    if is_png:
        try:
            hit = unwrap_pixels(data)
        except zlib.error:
            # png_rgb returns None for a malformed PNG, and a corrupt
            # stream is reported as the generic "TS payload not found".
            # Only the decompression size limit (ValueError) propagates.
            hit = None
        if hit:
            return hit
        raise ValueError("TS payload not found")

    # 4. "TIKTIKRAW" marker followed by the raw TS.
    i = data.find(MAGIC_TS_RAW)
    while 0 <= i < len(data) - len(MAGIC_TS_RAW):
        payload = data[i + len(MAGIC_TS_RAW):]
        if payload[0] == TS_SYNC:
            return payload
        i = data.find(MAGIC_TS_RAW, i + 1)

    # 5. "TIKTIKTSGZ" marker followed by a gzip-compressed TS.
    i = data.find(MAGIC_TS_GZ)
    if 0 <= i < len(data) - len(MAGIC_TS_GZ):
        return gunzip(data[i + len(MAGIC_TS_GZ):])

    # 6. Fall back to scanning for the MPEG-TS sync pattern: 0x47 at offset
    #    i and again at i+188 (the start of the next 188-byte packet).
    i = data.find(TS_SYNC)
    while 0 <= i < len(data) - TS_PACKET_SIZE:
        if data[i + TS_PACKET_SIZE] == TS_SYNC:
            return data[i:]
        i = data.find(TS_SYNC, i + 1)
    raise ValueError("TS payload not found")


def unwrap_now(data: bytes) -> bytes:
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return data
    data = bytes(data)

    try:
        out = unwrap_segment(data)
    except zlib.error:
        return data

    if not out or out[0] != TS_SYNC:
        return data
    return out


# Segment URLs end in .ts so FFmpeg >= 7.1 (allowed_segment_extensions) accepts them.
@fastapi_app.get("/content/{path}/{host}.ts")
async def content(path: str, host: str):
    started = time.monotonic()  # "fetch" time includes the DNS check below
    try:
        host = step_daddy.content_url(host)
        url = step_daddy.content_url(path)
        await ensure_public_url(url)
    except InvalidToken as e:
        logger.info("Content request refused: %s", e)
        return _invalid_token_response()
    try:
        # No DLHD back-off check here: segments come from a third-party CDN, not
        # DLHD's edge, so its errors say nothing about a DLHD block.
        async with step_daddy.stream_segment(url, referer=host) as response:
            if response.status_code != 200:
                logger.warning("Segment upstream returned %s from %s",
                               response.status_code, urlparse(url).hostname)
                return JSONResponse(content={"error": "Upstream segment request failed"},
                                    status_code=status.HTTP_502_BAD_GATEWAY)

            # ----------------------------------------------------------
            # Encoded media segment
            #
            # We need the complete segment because the PNG/WebP
            # structure cannot necessarily be decoded incrementally.
            # ----------------------------------------------------------

            encoded = bytearray()

            async for chunk in response.aiter_content(
                chunk_size= 16384 * 1024
            ):
                encoded.extend(chunk)
                if len(encoded) > MAX_SEGMENT_BYTES:
                    logger.warning("Segment from %s exceeds %s bytes",
                                   urlparse(url).hostname, MAX_SEGMENT_BYTES)
                    return JSONResponse(content={"error": "Upstream segment too large"},
                                        status_code=status.HTTP_502_BAD_GATEWAY)

            try:
                fetched = time.monotonic()
                ts = await asyncio.to_thread(unwrap_now, encoded)

            except Exception as exc:
                logger.warning("Unable to decode media segment: %s", exc)
                return JSONResponse(
                    content={
                        "error": "Unable to decode media segment",
                    },
                    status_code=502,
                )

            segment_stats.record(encoded, fetched - started, time.monotonic() - fetched, len(ts))

            # ----------------------------------------------------------
            # Send MPEG-TS downstream
            # ----------------------------------------------------------

            async def ts_stream():
                chunk_size = 16384 * 1024

                for offset in range(
                    0,
                    len(ts),
                    chunk_size,
                ):
                    yield ts[offset:offset + chunk_size]

            return StreamingResponse(
                ts_stream(),
                media_type="video/mp2t",
                headers={
                    "Content-Length": str(len(ts)),
                    "Cache-Control": "no-cache",
                },
            )
    except Exception as e:
        logger.warning("Content proxying failed: %s", e)
        return JSONResponse(
            content={
                "error": "An internal server error occurred during content proxying.",
            },
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


async def update_channels():
    while True:
        try:
            await step_daddy.load_channels()
            # A page with no channel cards (e.g. a challenge page) leaves streams gated; retry soon.
            delay = CHANNEL_RETRY_SECONDS if step_daddy.nsfw_ids_unknown() else random.randint(1700, 2000)
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            # Reflex cancels lifespan tasks on shutdown; swallowing it kept this
            # loop running until the container was killed.
            raise
        except UpstreamBlocked as e:
            delay = max(e.retry_after, CHANNEL_RETRY_SECONDS)
            logger.warning("Channel list load skipped while DLHD blocks this IP; retrying in %ds", delay)
            await asyncio.sleep(delay)
        except Exception:
            logger.exception("Channel list load failed; retrying in %ss", CHANNEL_RETRY_SECONDS)
            await asyncio.sleep(CHANNEL_RETRY_SECONDS)


def get_channels():
    return step_daddy.channels


def get_channel(channel_id) -> Channel | None:
    if not channel_id or channel_id == "":
        return None
    return next((channel for channel in step_daddy.channels if channel.id == channel_id), None)


@fastapi_app.get("/playlist.m3u8")
def playlist():
    return Response(content=step_daddy.playlist(), media_type="application/vnd.apple.mpegurl", headers={"Content-Disposition": "attachment; filename=playlist.m3u8"})


async def get_schedule():
    try:
        return await step_daddy.schedule()
    except Exception as e:
        # The schedule page shows an empty schedule instead of failing to load.
        logger.warning("Schedule unavailable: %s", e)
        return {}


# ---------------------------------------------------------------------------
# DLHD events (guide + event slots). See events.py.
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(UTC)


async def update_schedule():
    while True:
        try:
            await step_daddy.load_schedule()
            now = _now()
            slot_planner.set_events(step_daddy.events, now)
            if slot_planner.overflow:
                logger.warning("Schedule: %d events, %d did not fit in %d event slots; "
                               "EVENT_SLOTS=%d would fit them all",
                               len(step_daddy.events), len(slot_planner.overflow), event_settings.slots,
                               slots_needed(step_daddy.events, event_settings, now))
            else:
                logger.info("Schedule: %d events, all fit in %d event slots",
                            len(step_daddy.events), event_settings.slots)
            delay = 900
        except asyncio.CancelledError:
            raise
        except UpstreamBlocked as e:
            delay = max(e.retry_after, 60)
            logger.warning("Schedule refresh skipped while DLHD blocks this IP; retrying in %ds", delay)
        except Exception as e:
            logger.warning("Schedule refresh failed, retrying in 60s: %s", e)
            delay = 60
        await asyncio.sleep(delay)


@fastapi_app.get("/epg.xml")
async def epg():  # async: keeps planner access on the event loop, not a threadpool
    now = _now()
    return Response(
        content=guide_xmltv(step_daddy.events, {c.id: c.name for c in step_daddy.channels},
                            event_settings, slot_planner.assignments(now)),
        media_type="application/xml",
    )


@fastapi_app.get("/events.m3u8")
def events_playlist():
    return Response(content=slots_playlist(config.api_url, event_settings),
                    media_type="application/vnd.apple.mpegurl",
                    headers={"Content-Disposition": "attachment; filename=events.m3u8"})


# slot -> playlist continuity state; its source (event key, DLHD channel id) is
# tried first next time so a slot doesn't hop between an event's channels.
_slot_streams: dict[int, SlotStream] = {}
# slot -> the fetch in progress for it. Viewers who ask while one is running
# share its result, so only one fetch at a time updates the slot's state (in
# order) and DLHD sees one set of requests however many viewers there are.
_slot_fetches: dict[int, tuple[str, asyncio.Future]] = {}  # slot -> (event key, fetch)
# Seconds one slot request may spend across all of an event's channels, so a
# client isn't left waiting while dead channels time out one by one.
EVENT_STREAM_DEADLINE = 20
# A channel that times out with less time than this left was cut short by the
# deadline, not hung, so it isn't sent to the back.
EVENT_STREAM_FAIR_SHARE = EVENT_STREAM_DEADLINE / 2


@fastapi_app.get("/event/{slot}.m3u8")
async def event_stream(slot: int):
    assignment = slot_planner.resolve(slot, _now())
    if assignment is None:
        return JSONResponse(content={"error": "No event in this slot right now"},
                            status_code=status.HTTP_404_NOT_FOUND)
    ev = assignment.event
    running = _slot_fetches.get(slot)
    if running is not None and running[0] == ev.key and not running[1].done():
        fetch = running[1]
    else:
        # Nothing running, or it's for the event the slot just moved away from.
        fetch = asyncio.ensure_future(_serve_slot(slot, ev))
        fetch.add_done_callback(_log_fetch_error)
        _slot_fetches[slot] = (ev.key, fetch)
    # shield: a viewer who disconnects mustn't cancel the fetch the others wait on.
    # The same Response object goes to every viewer; Starlette only reads it.
    return await asyncio.shield(fetch)


def _log_fetch_error(fetch: asyncio.Future) -> None:
    # Viewers who are still waiting get the exception too; this makes sure it is
    # logged when they have all gone.
    if not fetch.cancelled() and fetch.exception() is not None:
        logger.error("Event slot fetch failed", exc_info=fetch.exception())


async def _serve_slot(slot: int, ev):
    ids = [c.id for c in ev.channels]
    slot_stream = _slot_streams.setdefault(slot, SlotStream())
    last = slot_stream.source
    loop = asyncio.get_running_loop()
    # A channel that failed or timed out goes to the back for a while, so one
    # hung channel can't use up the deadline on every refresh.
    ids = slot_stream.order(ev.key, ids, loop.time())
    errors = []
    deadline = loop.time() + EVENT_STREAM_DEADLINE
    for channel_id in ids:
        remaining = deadline - loop.time()
        if remaining <= 0:
            errors.append(f"{channel_id}: skipped, {EVENT_STREAM_DEADLINE}s deadline reached")
            break
        try:
            content = await asyncio.wait_for(step_daddy.stream(channel_id), remaining)
            if not content.startswith("#EXTM3U"):
                raise Exception("not an m3u8 playlist")
        except UpstreamBlocked as e:
            # Not this channel's fault, and the others share the same block.
            logger.warning("Event slot %d (%s): %s", slot, ev.label, e)
            return _blocked_response(e, event=ev.label)
        except TimeoutError:
            if remaining < EVENT_STREAM_FAIR_SHARE:
                errors.append(f"{channel_id}: cut short, {EVENT_STREAM_DEADLINE}s deadline reached")
                break
            errors.append(f"{channel_id}: timed out")
            slot_stream.record_failure(channel_id, loop.time())
            continue
        except Exception as e:
            logger.warning("Event slot %d (%s): channel %s failed: %s", slot, ev.label, channel_id, e)
            errors.append(f"{channel_id}: failed")
            slot_stream.record_failure(channel_id, loop.time())
            continue
        current = _slot_fetches.get(slot)
        if current is not None and current[1] is not asyncio.current_task():
            # The slot moved to another event while this ran: leave its state to
            # that fetch, and give these viewers what it returns.
            return await asyncio.shield(current[1])
        if last != (ev.key, channel_id):
            logger.info("Event slot %d -> DLHD %s (%s)", slot, channel_id, ev.label)
        content = slot_stream.rewrite(content, (ev.key, channel_id))
        return Response(content=content, media_type="application/vnd.apple.mpegurl",
                        headers={"Content-Disposition": f"attachment; filename=event-{slot}.m3u8"})
    logger.warning("Event slot %d (%s): all channels failed: %s", slot, ev.label, errors)
    return JSONResponse(content={"error": "All channels for this event failed", "event": ev.label,
                                 "details": errors},
                        status_code=status.HTTP_502_BAD_GATEWAY)


# Only the logos in meta.json are fetched, so /logo can't be used to proxy any
# URL. Each is cached under a name derived from its URL, never from the request.
_LOGO_FILES = {
    url: hashlib.sha256(url.encode()).hexdigest()[:32] + os.path.splitext(urlparse(url).path)[1]
    for url in step_daddy.logo_urls()
}


def _write_logo(path: str, content: bytes):
    # Write to a temp file and rename it into place, so a concurrent request
    # or a crash mid-write never leaves a truncated logo at the final path.
    os.makedirs("./logo-cache", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir="./logo-cache", prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.chmod(tmp, 0o644)  # mkstemp creates 0600; keep the old mode
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@fastapi_app.get("/logo/{logo}")
async def logo(logo: str):
    try:
        url = urlsafe_base64_decode(logo)
    except ValueError:  # bad base64 or not UTF-8
        url = None
    file = _LOGO_FILES.get(url)
    if file is None:
        return JSONResponse(content={"error": "Logo not found"}, status_code=status.HTTP_404_NOT_FOUND)
    if os.path.exists(f"./logo-cache/{file}"):
        return FileResponse(f"./logo-cache/{file}")
    try:
        response = await step_daddy.fetch_logo(url)
        content_type = response.headers.get("content-type", "").lower()
        if response.status_code == 200 and content_type.startswith("image/"):
            await asyncio.to_thread(_write_logo, f"./logo-cache/{file}", response.content)
            return FileResponse(f"./logo-cache/{file}")
        else:
            return JSONResponse(content={"error": "Logo not found"}, status_code=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        logger.warning("Logo fetch failed for %s: %s", url, e)
        return JSONResponse(content={"error": "Logo fetch failed"}, status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
