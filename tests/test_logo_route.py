"""/logo route: only meta.json logos are fetched, cached under URL-derived names."""

import base64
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
    def __init__(self, status_code, content=b""):
        self.status_code, self.content = status_code, content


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


def test_meta_logos_map_to_hashed_names():
    files = backend._LOGO_FILES
    assert files, "meta.json lists logos"
    url, name = next(iter(files.items()))
    assert "/" not in name and name.endswith(".png") == url.endswith(".png")
    assert len(set(files.values())) == len(files)
