"""Channel and schedule loaders keep good data on failure and respect the DLHD block (#13, #14)."""

import asyncio
import contextlib
import sys
import time
import types

import pytest

try:
    import rxconfig  # noqa: F401  (real config when reflex is installed)
except ImportError:
    sys.modules["rxconfig"] = types.SimpleNamespace(
        config=types.SimpleNamespace(
            api_url="http://localhost:3535",
            proxy_content=True,
            socks5="",
            hide_nsfw=True,
        )
    )

from StepDaddyLiveHD import backend
from StepDaddyLiveHD.step_daddy import StepDaddy, UpstreamBlocked

CARDS = "".join(
    f'<a class="card" href="/watch.php?id={cid}">\n<div class="card__title">{name}</div></a>'
    for cid, name in {"51": "ABC USA", "52": "Adult Swim"}.items()
)


class Resp:
    def __init__(self, url, status=200, text="", headers=None):
        self.url, self.status_code, self.text = url, status, text
        self.headers = headers or {}


class RecordingSession:
    """Answers every GET with the response `reply` builds, and records the URLs asked for."""

    def __init__(self, reply):
        self.reply, self.urls = reply, []

    async def get(self, url, headers=None, timeout=None):  # noqa: ASYNC109  mirrors AsyncSession.get
        self.urls.append(url)
        return self.reply(url)


def cards(url):
    return Resp(url, text=CARDS)


def no_cards(url):
    return Resp(url, status=403, text="<html>Just a moment...</html>")


def unreachable(url):
    raise ConnectionError("listing unreachable")


def rate_limited(url):
    return Resp(url, status=429, text="slow down", headers={"retry-after": "120"})


def make(reply=cards):
    sd = StepDaddy()
    sd._session = RecordingSession(reply)
    return sd


def load(sd, loader):
    return asyncio.run(getattr(sd, loader)())


# --- #13: a failed reload keeps the channel list -----------------------------


@pytest.mark.parametrize(
    "bad,raises",
    [(no_cards, None), (unreachable, ConnectionError), (rate_limited, UpstreamBlocked)],
)
def test_failed_reload_keeps_previous_channels(bad, raises):
    sd = make()
    load(sd, "load_channels")
    before, playlist = list(sd.channels), sd.playlist()
    assert len(before) == 2

    sd._session = RecordingSession(bad)
    with pytest.raises(raises) if raises else contextlib.nullcontext():
        load(sd, "load_channels")

    assert sd.channels == before
    assert sd.playlist() == playlist
    assert sd._channels_loaded


@pytest.mark.parametrize("bad", [no_cards, unreachable, rate_limited])
def test_failed_first_load_leaves_channels_unloaded(bad):
    sd = make(bad)
    with contextlib.suppress(ConnectionError, UpstreamBlocked):
        load(sd, "load_channels")
    assert sd.channels == []
    assert not sd._channels_loaded


def test_blocked_reload_logs_the_block_once(caplog):
    sd = make()
    load(sd, "load_channels")
    sd._session = RecordingSession(rate_limited)
    with caplog.at_level("WARNING"), pytest.raises(UpstreamBlocked):
        load(sd, "load_channels")
    assert len(caplog.records) == 1
    assert "Retry-After 120" in caplog.text


def test_failed_reload_is_logged(caplog):
    sd = make()
    load(sd, "load_channels")
    sd._session = RecordingSession(unreachable)
    with caplog.at_level("WARNING"), pytest.raises(ConnectionError):
        load(sd, "load_channels")
    assert "keeping the previous 2 channels" in caplog.text


def test_reload_with_cards_replaces_the_list():
    sd = make()
    load(sd, "load_channels")
    sd._session = RecordingSession(
        lambda url: Resp(url, text=CARDS.replace("ABC USA", "ABC East"))
    )
    load(sd, "load_channels")
    assert sorted(c.name for c in sd.channels) == ["ABC East", "Adult Swim"]


# --- #14: loaders respect the block --------------------------------------------


@pytest.mark.parametrize("loader", ["load_channels", "load_schedule"])
def test_no_request_while_blocked(loader):
    sd = make()
    sd._blocked_until = time.monotonic() + 600
    with pytest.raises(UpstreamBlocked) as blocked:
        load(sd, loader)
    assert sd._session.urls == []
    assert 590 < blocked.value.retry_after <= 600


@pytest.mark.parametrize("loader", ["load_channels", "load_schedule"])
def test_rate_limit_starts_a_block(loader):
    sd = make(rate_limited)
    with pytest.raises(UpstreamBlocked):
        load(sd, loader)
    assert len(sd._session.urls) == 1
    assert sd._blocked_until - time.monotonic() > 110

    # Every DLHD caller now backs off, the stream path included.
    with pytest.raises(UpstreamBlocked):
        load(sd, "load_channels")
    with pytest.raises(UpstreamBlocked):
        asyncio.run(sd.stream("51"))
    assert len(sd._session.urls) == 1


def test_schedule_error_without_retry_after_does_not_block():
    sd = make(lambda url: Resp(url, status=500))
    with pytest.raises(Exception, match="code 500"):
        load(sd, "load_schedule")
    assert sd._blocked_until == 0.0


def test_schedule_page_gets_empty_schedule_while_blocked(monkeypatch, caplog):
    sd = make()
    sd._blocked_until = time.monotonic() + 600
    monkeypatch.setattr(backend, "step_daddy", sd)
    with caplog.at_level("WARNING", logger=backend.logger.name):
        assert asyncio.run(backend.get_schedule()) == {}
    assert sd._session.urls == []
    assert "Schedule unavailable" in caplog.text


# --- #14: refresh loops wait out the block -------------------------------------


class Stop(BaseException):
    """Ends a refresh loop at its first sleep."""


def first_sleep(monkeypatch, loop_name, error):
    async def blocked_load():
        raise error

    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        raise Stop

    sd = types.SimpleNamespace(
        load_channels=blocked_load,
        load_schedule=blocked_load,
        nsfw_ids_unknown=lambda: True,
    )
    monkeypatch.setattr(backend, "step_daddy", sd)
    monkeypatch.setattr(backend.asyncio, "sleep", fake_sleep)
    with pytest.raises(Stop):
        asyncio.run(getattr(backend, loop_name)())
    return sleeps[0]


@pytest.mark.parametrize(
    "loop_name,normal",
    [("update_channels", backend.CHANNEL_RETRY_SECONDS), ("update_schedule", 60)],
)
def test_loop_sleeps_for_retry_after(monkeypatch, loop_name, normal):
    assert first_sleep(monkeypatch, loop_name, UpstreamBlocked(900)) == 900
    # A block that ends sooner still waits the normal retry interval.
    assert first_sleep(monkeypatch, loop_name, UpstreamBlocked(5)) == normal


@pytest.mark.parametrize("loop_name", ["update_channels", "update_schedule"])
def test_loop_still_stops_when_cancelled_during_block(monkeypatch, loop_name):
    async def blocked_load():
        raise UpstreamBlocked(900)

    sd = types.SimpleNamespace(
        load_channels=blocked_load,
        load_schedule=blocked_load,
        nsfw_ids_unknown=lambda: True,
    )
    monkeypatch.setattr(backend, "step_daddy", sd)

    async def run():
        task = asyncio.create_task(getattr(backend, loop_name)())
        await asyncio.sleep(0.05)  # the loop is now in its 900 s back-off sleep
        task.cancel()
        await asyncio.wait({task}, timeout=1)
        return task.cancelled()

    assert asyncio.run(run())
