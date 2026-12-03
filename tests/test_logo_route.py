"""/logo route: only meta.json logos are fetched, cached under URL-derived names."""

import asyncio
import base64
import stat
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
from StepDaddyLiveHD.utils import urlsafe_base64

KNOWN = "https://logos.test/channels/abc.png"


class FakeResponse:
    def __init__(self, status_code, content=b"", content_type="image/png"):
        self.status_code, self.content = status_code, content
        self.headers = {"content-type": content_type}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # logo-cache is relative to the working dir
    monkeypatch.setitem(backend._LOGO_FILES, KNOWN, "known.png")
    requested = []
    responses = {}

    async def fake_get(url, headers=None):
        requested.append(url)
        result = responses.get(url, FakeResponse(200, b"PNG"))
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(backend.step_daddy._session, "get", fake_get)
    return types.SimpleNamespace(
        client=TestClient(backend.fastapi_app),
        requested=requested,
        responses=responses,
        cache=tmp_path / "logo-cache",
    )


def test_known_logo_fetched_once_then_cached(env):
    r = env.client.get(f"/logo/{urlsafe_base64(KNOWN)}")
    assert r.status_code == 200 and r.content == b"PNG"
    assert (env.cache / "known.png").read_bytes() == b"PNG"
    r = env.client.get(f"/logo/{urlsafe_base64(KNOWN)}")
    assert r.status_code == 200 and env.requested == [KNOWN]


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",  # SSRF target
        "http://cloakbrowser:9222/json/version",
        "https://logos.test/channels/..",  # used to resolve to logo-cache/..
        "https://evil.test/channels/abc.png",  # same basename as a real logo
    ],
)
def test_unknown_urls_are_not_fetched(env, url):
    r = env.client.get(f"/logo/{urlsafe_base64(url)}")
    assert r.status_code == 404
    assert env.requested == []
    assert not env.cache.exists() or not any(env.cache.iterdir())


@pytest.mark.parametrize("logo", ["a", base64.urlsafe_b64encode(b"\xff\xfe").decode()])
def test_undecodable_logo_is_404(env, logo):
    assert env.client.get(f"/logo/{logo}").status_code == 404
    assert env.requested == []


def test_fetch_error_details_are_logged_not_returned(env, caplog):
    env.responses[KNOWN] = Exception("connect to 10.0.0.5:9222 refused")
    r = env.client.get(f"/logo/{urlsafe_base64(KNOWN)}")
    assert r.status_code == 500 and "10.0.0.5" not in r.text
    assert "10.0.0.5" in caplog.text


def test_image_is_cached_and_served(env, monkeypatch):
    write_logo, on_loop = backend._write_logo, []

    def spy(*args):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:  # no loop in this thread: off the event loop
            on_loop.append(False)
        write_logo(*args)

    monkeypatch.setattr(backend, "_write_logo", spy)
    env.responses[KNOWN] = FakeResponse(200, b"\x89PNG", "Image/PNG; charset=binary")
    r = env.client.get(f"/logo/{urlsafe_base64(KNOWN)}")
    assert r.status_code == 200 and r.content == b"\x89PNG"
    assert on_loop == [False]
    assert [p.name for p in env.cache.iterdir()] == ["known.png"]  # no temp file left
    cached = env.cache / "known.png"
    assert cached.read_bytes() == b"\x89PNG"
    assert stat.S_IMODE(cached.stat().st_mode) == 0o644


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse(200, b"<html>parked</html>", "text/html; charset=utf-8"),
        FakeResponse(200, b"PNG", ""),  # no content-type
        FakeResponse(404, b"PNG", "image/png"),
    ],
)
def test_non_image_or_error_response_is_not_cached(env, response):
    env.responses[KNOWN] = response
    r = env.client.get(f"/logo/{urlsafe_base64(KNOWN)}")
    assert r.status_code == 404 and r.json() == {"error": "Logo not found"}
    assert not env.cache.exists() or not any(env.cache.iterdir())
    # The next request fetches again instead of serving a cached error page.
    env.client.get(f"/logo/{urlsafe_base64(KNOWN)}")
    assert env.requested == [KNOWN, KNOWN]


def test_failed_write_leaves_no_partial_file(env, monkeypatch):
    real_fdopen = backend.os.fdopen

    class BrokenFile:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def write(self, data):
            self.f.write(data[:2])  # partial write, then the disk fills up
            raise OSError("No space left on device")

    monkeypatch.setattr(
        backend.os, "fdopen", lambda *a, **kw: BrokenFile(real_fdopen(*a, **kw))
    )
    r = env.client.get(f"/logo/{urlsafe_base64(KNOWN)}")
    assert r.status_code == 500 and "No space" not in r.text
    assert not any(env.cache.iterdir())  # neither the final file nor a temp file
    monkeypatch.setattr(backend.os, "fdopen", real_fdopen)
    r = env.client.get(f"/logo/{urlsafe_base64(KNOWN)}")
    assert r.status_code == 200 and r.content == b"PNG"
    assert env.requested == [KNOWN, KNOWN]


def test_meta_logos_map_to_hashed_names():
    files = backend._LOGO_FILES
    assert files, "meta.json lists logos"
    url, name = next(iter(files.items()))
    assert "/" not in name and name.endswith(".png") == url.endswith(".png")
    assert len(set(files.values())) == len(files)
