"""Proxy URL tokens in /key and /content URLs can't be forged or edited."""

import asyncio
import base64
import sys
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

from fastapi.testclient import TestClient

from StepDaddyLiveHD import backend, utils
from StepDaddyLiveHD.utils import (
    InvalidToken,
    decrypt,
    decrypt_url,
    encrypt,
    ensure_public_url,
)

SOURCE = "https://src.test/embed/stream-1.php"
SEGMENT = "https://cdn.test/seg/0001.png"
KEY = "https://key.test/key/abc"
FORGE_TARGET = "http://internal.test/"


def b64decode(token):
    return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))


def b64encode(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def flip(token, index):
    raw = bytearray(b64decode(token))
    raw[index] ^= 0x01
    return b64encode(bytes(raw))


def xor_forge(token, known, target, offset=0):
    """Apply the repeating-key XOR known-plaintext trick to a token."""
    raw = bytearray(b64decode(token))
    for i, (k, t) in enumerate(zip(known.encode(), target.encode(), strict=False)):
        raw[offset + i] ^= k ^ t
    return b64encode(bytes(raw))


def test_round_trip():
    for url in (SOURCE, SEGMENT, KEY, "https://cdn.test/ünïcode?q=1&x=%20"):
        token = encrypt(url)
        assert decrypt(token) == url
        assert decrypt_url(token) == url
        # Tokens go in URL paths.
        assert "/" not in token and "=" not in token


def test_same_url_gives_same_token():
    # Players see stable segment URIs across playlist reloads, as before.
    assert encrypt(SEGMENT) == encrypt(SEGMENT)
    assert encrypt(SEGMENT) != encrypt(KEY)


def test_plaintext_is_not_in_token():
    assert b"cdn.test" not in b64decode(encrypt(SEGMENT))


@pytest.mark.parametrize("index", [0, 11, 12, 20, -1])
def test_tampered_token_is_rejected(index):
    # Nonce, ciphertext and tag bytes are all covered.
    with pytest.raises(InvalidToken):
        decrypt(flip(encrypt(SOURCE), index))


@pytest.mark.parametrize("bad", ["", "a", "!!!!", "AAAA", b64encode(b"x" * 40)])
def test_malformed_token_is_rejected(bad):
    with pytest.raises(InvalidToken):
        decrypt(bad)


def test_invalid_token_is_a_value_error():
    assert issubclass(InvalidToken, ValueError)


@pytest.mark.parametrize("offset", [0, 12])
def test_xor_known_plaintext_forgery_is_rejected(offset):
    # offset 0: the trick as it worked against the old XOR tokens.
    # offset 12: aimed at the ciphertext after the nonce (CTR is malleable,
    # so this is the edit GCM's tag has to catch).
    forged = xor_forge(encrypt(SOURCE), SOURCE, FORGE_TARGET, offset)
    with pytest.raises(InvalidToken):
        decrypt(forged)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://files.test/x",
        "gopher://h.test/",
        "/rel",
        "http://[x",  # urlparse raises ValueError
    ],
)
def test_non_http_scheme_is_refused(url):
    token = encrypt(url)
    assert decrypt(token) == url  # a genuine token
    with pytest.raises(InvalidToken):
        decrypt_url(token)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:2019/config/",  # Caddy admin API
        "http://localhost:6379/",
        "http://cloakbrowser:9222/json/version",  # single-label container name
        "http://redis/",
        "http://printer.local/",
        "http://metadata.google.internal/",
        "http://app.localhost/",
        "http://10.0.0.5/key",
        "http://172.18.0.2:9222/",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",  # carrier-grade NAT
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[fd00::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://2130706433/",  # 127.0.0.1 as one decimal number
        "http://0x7f.0.0.1/",  # hex label
        "http://0x7f.1/",  # shorthand
        "http://127.1/",
        "http://LOCALHOST./",
        "http://%31%32%37.0.0.1:2019/config/",  # curl percent-decodes hosts
        "http://a.%6cocalhost/",
        "http://\uff11\uff12\uff17.0.0.1/",  # full-width digits, IDNA-mapped
        "http://[::127.0.0.1]/",  # IPv4-compatible IPv6
        "http://cdn.test:99999/",  # bad port
        "http://user@cdn.test/seg",  # userinfo: parsers disagree on the host
        "http://cdn.test\\@127.0.0.1/",
        "http://cdn.test /seg",
        "http://cdn.test/\nseg",
    ],
)
def test_internal_url_is_refused(url):
    token = encrypt(url)
    with pytest.raises(InvalidToken):
        decrypt_url(token)


@pytest.mark.parametrize(
    "url",
    [
        SEGMENT,
        KEY,
        "https://cdn.example.com:8443/hls/seg-1.ts?token=abc",
        "http://8.8.8.8/key",
        "https://[2606:4700:4700::1111]/seg",
        "https://CDN.Example.COM./seg",
    ],
)
def test_public_url_is_allowed(url):
    assert decrypt_url(encrypt(url)) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://cloakbrowser.stepdaddy_default:9222/json/version",
        "http://nas.lan/",
        "https://rebound.example.com/key",
        "https://v6.example.com/seg",
        "https://unresolvable.example.com/seg",
        "https://a..example.com/seg",
    ],
)
def test_name_resolving_to_internal_address_is_refused(url):
    decrypt_url(encrypt(url))  # passes the syntax checks
    with pytest.raises(InvalidToken):
        asyncio.run(ensure_public_url(url))


@pytest.mark.parametrize("url", [SEGMENT, KEY, "https://[2606:4700:4700::1111]/seg"])
def test_name_resolving_to_public_address_is_allowed(url):
    asyncio.run(ensure_public_url(url))


# --------------------------------------------------------------------------
# Routes: a bad token is refused before any outbound request.
# --------------------------------------------------------------------------


class NoNetwork:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            pytest.fail(f"step_daddy._session.{name} called for a bad token")

        return fail


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(backend.step_daddy, "_session", NoNetwork())
    monkeypatch.setattr(backend.step_daddy, "_blocked_until", 0.0)
    return TestClient(backend.fastapi_app)


def bad_tokens():
    good = encrypt(SOURCE)
    return {
        "garbage": "not-a-token",
        "tampered": flip(good, 20),
        "forged": xor_forge(good, SOURCE, FORGE_TARGET),
        "file_scheme": encrypt("file:///etc/passwd"),
        "internal": encrypt("http://cloakbrowser:9222/json/version"),
        "resolves_internal": encrypt("http://nas.lan/key"),
    }


@pytest.mark.parametrize(
    "kind",
    ["garbage", "tampered", "forged", "file_scheme", "internal", "resolves_internal"],
)
def test_key_route_refuses_bad_url_token(client, kind):
    r = client.get(f"/key/{bad_tokens()[kind]}/{encrypt(SOURCE)}")
    assert r.status_code == 400
    assert r.json() == {"error": "Invalid request"}


@pytest.mark.parametrize("kind", ["garbage", "tampered", "forged"])
def test_key_route_refuses_bad_host_token(client, kind):
    r = client.get(f"/key/{encrypt(KEY)}/{bad_tokens()[kind]}")
    assert r.status_code == 400


@pytest.mark.parametrize(
    "kind",
    ["garbage", "tampered", "forged", "file_scheme", "internal", "resolves_internal"],
)
def test_content_route_refuses_bad_path_token(client, kind):
    r = client.get(f"/content/{bad_tokens()[kind]}/{encrypt(SOURCE)}.ts")
    assert r.status_code == 400
    assert r.json() == {"error": "Invalid request"}


@pytest.mark.parametrize("kind", ["garbage", "tampered", "forged", "file_scheme"])
def test_content_route_refuses_bad_host_token(client, kind):
    r = client.get(f"/content/{encrypt(SEGMENT)}/{bad_tokens()[kind]}.ts")
    assert r.status_code == 400


def test_bad_token_is_logged_below_warning(client, caplog):
    caplog.set_level("DEBUG")
    client.get(f"/content/not-a-token/{encrypt(SOURCE)}.ts")
    client.get(f"/key/not-a-token/{encrypt(SOURCE)}")
    refused = [r for r in caplog.records if "refused" in r.getMessage()]
    assert len(refused) == 2
    assert all(r.levelno < 30 for r in refused)


# --------------------------------------------------------------------------
# /content upstream errors: generic 502, no upstream URL or body echoed.
# --------------------------------------------------------------------------


class FakeSegment:
    def __init__(self, status, chunks=()):
        self.status_code = status
        self.url = SEGMENT + "?token=secret"
        self.text = "upstream body secret"
        self.chunks = chunks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_content(self, chunk_size=None):
        for chunk in self.chunks:
            yield chunk


def test_content_upstream_error_is_generic_502(client, monkeypatch, caplog):
    session = types.SimpleNamespace(
        stream=lambda method, url, headers=None: FakeSegment(404)
    )
    monkeypatch.setattr(backend.step_daddy, "_session", session)
    r = client.get(f"/content/{encrypt(SEGMENT)}/{encrypt(SOURCE)}.ts")
    assert r.status_code == 502
    assert "cdn.test" not in r.text and "secret" not in r.text
    assert "404" in caplog.text and "cdn.test" in caplog.text


def test_content_oversized_segment_is_502(client, monkeypatch):
    monkeypatch.setattr(backend, "MAX_SEGMENT_BYTES", 10)
    chunks = [b"x" * 6, b"x" * 6, b"never read"]
    session = types.SimpleNamespace(
        stream=lambda method, url, headers=None: FakeSegment(200, chunks)
    )
    monkeypatch.setattr(backend.step_daddy, "_session", session)
    r = client.get(f"/content/{encrypt(SEGMENT)}/{encrypt(SOURCE)}.ts")
    assert r.status_code == 502
    assert r.json() == {"error": "Upstream segment too large"}


# --------------------------------------------------------------------------
# ensure_public_url keeps a host's pass for PUBLIC_HOST_TTL seconds.
# --------------------------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


def counting_dns(monkeypatch):
    """Wrap the fake resolver; returns the list of hosts it was asked for."""
    asked = []
    resolve = utils._getaddrinfo

    async def getaddrinfo(host, port):
        asked.append(host)
        return await resolve(host, port)

    monkeypatch.setattr(utils, "_getaddrinfo", getaddrinfo)
    clock = FakeClock()
    monkeypatch.setattr(utils, "time", clock)
    return asked, clock


def test_public_host_pass_is_reused_within_ttl(monkeypatch):
    asked, clock = counting_dns(monkeypatch)
    asyncio.run(ensure_public_url(SEGMENT))
    clock.now += utils.PUBLIC_HOST_TTL - 1
    asyncio.run(ensure_public_url("https://cdn.test/seg/0002.png"))
    assert asked == ["cdn.test"]


def test_public_host_is_checked_again_after_ttl(monkeypatch):
    asked, clock = counting_dns(monkeypatch)
    asyncio.run(ensure_public_url(SEGMENT))
    clock.now += utils.PUBLIC_HOST_TTL
    asyncio.run(ensure_public_url(SEGMENT))
    assert asked == ["cdn.test", "cdn.test"]


def test_refused_host_is_not_cached(monkeypatch):
    asked, _ = counting_dns(monkeypatch)
    for _ in range(2):
        with pytest.raises(InvalidToken):
            asyncio.run(ensure_public_url("https://nas.lan/seg"))
    assert asked == ["nas.lan", "nas.lan"]


def test_public_host_cache_is_bounded(monkeypatch):
    counting_dns(monkeypatch)
    monkeypatch.setattr(utils, "_PUBLIC_HOSTS_MAX", 2)
    for host in ("a.test", "b.test", "c.test"):
        asyncio.run(ensure_public_url(f"https://{host}/seg"))
    assert list(utils._public_hosts) == [("b.test", 443), ("c.test", 443)]
