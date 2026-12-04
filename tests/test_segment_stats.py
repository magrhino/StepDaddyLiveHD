"""Segment timing summary and its use in the /content route."""

import logging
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

from fastapi.testclient import TestClient

from StepDaddyLiveHD import backend
from StepDaddyLiveHD.segment_stats import SegmentStats, container
from StepDaddyLiveHD.utils import encrypt

TS = (b"\x47" + bytes(187)) * 4
PNG = b"\x89PNG\r\n\x1a\n" + bytes(8)
WEBP = b"RIFF" + bytes(4) + b"WEBP"


@pytest.mark.parametrize(
    ("data", "kind"),
    [(PNG, "png"), (WEBP, "webp"), (TS, "ts"), (b"<html>", "other"), (b"", "other")],
)
def test_container(data, kind):
    assert container(data) == kind
    assert container(bytearray(data)) == kind


class Clock:
    def __init__(self):
        self.now = 50.0

    def __call__(self):
        return self.now


def test_summary_waits_for_the_interval(caplog):
    clock = Clock()
    stats = SegmentStats(interval=300, clock=clock)
    with caplog.at_level(logging.INFO, logger="StepDaddyLiveHD.segment_stats"):
        stats.record(PNG, 0.4, 0.1, 2_000_000)
        clock.now += 299
        stats.record(PNG, 0.2, 0.3, 2_000_000)
    assert caplog.records == []


def test_summary_reports_window_and_resets(caplog):
    clock = Clock()
    stats = SegmentStats(interval=300, clock=clock)
    with caplog.at_level(logging.INFO, logger="StepDaddyLiveHD.segment_stats"):
        stats.record(PNG, 0.4, 0.1, 2_000_000)
        clock.now += 150
        stats.record(WEBP, 0.2, 0.3, 1_000_000)
        clock.now += 150
        stats.record(PNG, 0.3, 0.2, 3_000_000)
        assert len(caplog.records) == 1
        msg = caplog.records[0].getMessage()
        assert msg == (
            "Segments over 300s: 3 served (png 2, webp 1), avg 2.0 MB; "
            "fetch avg 300 ms, max 400 ms; unwrap avg 200 ms, max 300 ms"
        )
        # The next window starts at its own first segment.
        clock.now += 1000
        stats.record(TS, 1.0, 0.0, 1_000_000)
        clock.now += 299
        stats.record(TS, 1.0, 0.0, 1_000_000)
    assert len(caplog.records) == 1


def test_idle_gap_closes_the_window(caplog):
    clock = Clock()
    stats = SegmentStats(interval=300, clock=clock)
    with caplog.at_level(logging.INFO, logger="StepDaddyLiveHD.segment_stats"):
        stats.record(PNG, 0.4, 0.1, 2_000_000)
        clock.now += 100
        stats.record(PNG, 0.2, 0.1, 2_000_000)
        clock.now += 300  # nobody watched for a whole interval
        stats.record(TS, 1.0, 0.0, 1_000_000)
        assert [r.getMessage() for r in caplog.records] == [
            "Segments over 100s: 2 served (png 2), avg 2.0 MB; "
            "fetch avg 300 ms, max 400 ms; unwrap avg 100 ms, max 100 ms"
        ]
        # The segment after the gap opened a new window.
        for _ in range(2):
            clock.now += 150
            stats.record(TS, 1.0, 0.0, 1_000_000)
    assert len(caplog.records) == 2
    msg = caplog.records[1].getMessage()
    assert msg.startswith("Segments over 300s: 3 served (ts 3)")


class FakeSegment:
    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_content(self, chunk_size=None):
        yield TS


def test_content_route_records_served_segment(monkeypatch):
    recorded = []

    class Recorder:
        def record(self, data, fetch_s, decode_s, out_bytes):
            recorded.append((container(data), fetch_s >= 0, decode_s >= 0, out_bytes))

    monkeypatch.setattr(backend, "segment_stats", Recorder())
    monkeypatch.setattr(
        backend.step_daddy._session,
        "stream",
        lambda method, url, headers=None: FakeSegment(),
    )
    path = f"/content/{encrypt('https://cdn.test/s.png')}/{encrypt('https://src.test/1')}.ts"
    r = TestClient(backend.fastapi_app).get(path)
    assert r.status_code == 200 and r.content == TS
    assert recorded == [("ts", True, True, len(TS))]


def test_content_fetch_time_includes_dns_check(monkeypatch):
    clock = Clock()
    fetch_times = []

    class Recorder:
        def record(self, data, fetch_s, decode_s, out_bytes):
            fetch_times.append(fetch_s)

    async def slow_dns_check(url):
        clock.now += 0.25

    monkeypatch.setattr(backend, "time", types.SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(backend, "ensure_public_url", slow_dns_check)
    monkeypatch.setattr(backend, "segment_stats", Recorder())
    monkeypatch.setattr(
        backend.step_daddy._session,
        "stream",
        lambda method, url, headers=None: FakeSegment(),
    )
    path = f"/content/{encrypt('https://cdn.test/s.png')}/{encrypt('https://src.test/1')}.ts"
    assert TestClient(backend.fastapi_app).get(path).status_code == 200
    assert fetch_times == [0.25]
