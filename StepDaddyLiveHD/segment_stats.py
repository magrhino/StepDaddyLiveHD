"""Timings of proxied /content segments, logged as a periodic summary.

One INFO line per window instead of one per segment: a viewer pulls a segment
every few seconds, so per-segment lines would flood the log. The summary shows
where a segment's time goes (upstream fetch or unwrapping) and which container
DLHD wraps segments in, which decides what is worth optimizing.
"""

import logging
import time

logger = logging.getLogger(__name__)

SUMMARY_SECONDS = 300


def container(data: bytes | bytearray) -> str:
    """The wrapper a segment arrived in, from its leading bytes."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):  # before "ts": "G" is the sync byte
        return "gif"
    if data[:1] == b"\x47":  # MPEG-TS sync byte: not wrapped
        return "ts"
    return "other"


class SegmentStats:
    def __init__(self, interval: float = SUMMARY_SECONDS, clock=time.monotonic):
        self._interval = interval
        self._clock = clock
        self._reset()

    def _reset(self):
        self._started = None  # clock() at the window's first segment
        self._last = None  # clock() at the window's latest segment
        self._count = 0
        self._bytes = 0
        self._fetch_total = self._fetch_max = 0.0
        self._decode_total = self._decode_max = 0.0
        self._containers: dict[str, int] = {}

    def record(
        self, data: bytes | bytearray, fetch_s: float, decode_s: float, out_bytes: int
    ):
        """Add one served segment; logs and starts a new window when it is due."""
        now = self._clock()
        if self._last is not None and now - self._last >= self._interval:
            # Idle for a whole interval: close the window at its last segment,
            # so one summary never spans a gap between viewing sessions.
            self._log(self._last - self._started)
            self._reset()
        if self._started is None:
            self._started = now
        self._last = now
        self._count += 1
        self._bytes += out_bytes
        self._fetch_total += fetch_s
        self._fetch_max = max(self._fetch_max, fetch_s)
        self._decode_total += decode_s
        self._decode_max = max(self._decode_max, decode_s)
        kind = container(data)
        self._containers[kind] = self._containers.get(kind, 0) + 1
        if now - self._started >= self._interval:
            self._log(now - self._started)
            self._reset()

    def _log(self, elapsed: float):
        n = self._count
        kinds = ", ".join(f"{k} {c}" for k, c in sorted(self._containers.items()))
        logger.info(
            "Segments over %ds: %d served (%s), avg %.1f MB; "
            "fetch avg %d ms, max %d ms; unwrap avg %d ms, max %d ms",
            elapsed,
            n,
            kinds,
            self._bytes / n / 1e6,
            self._fetch_total / n * 1000,
            self._fetch_max * 1000,
            self._decode_total / n * 1000,
            self._decode_max * 1000,
        )
