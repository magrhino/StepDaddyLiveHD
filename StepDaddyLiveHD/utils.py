import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import os
import socket
import struct
import time
from urllib.parse import urlparse

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# Proxy URLs (/key, /content) carry the upstream URL in an authenticated
# AES-GCM token, so clients can't forge or edit the URL the server fetches.
# The nonce is derived from the plaintext (HMAC), so the same URL always gives
# the same token, as before; GCM only needs distinct nonces for distinct URLs.
_token_key = AESGCM.generate_key(bit_length=128)
_nonce_key = os.urandom(32)


class InvalidToken(ValueError):
    """A proxy token that is malformed, tampered with or not for a web URL."""


def encrypt(input_string: str):
    input_bytes = input_string.encode()
    nonce = hmac.new(_nonce_key, input_bytes, hashlib.sha256).digest()[:12]
    result = nonce + AESGCM(_token_key).encrypt(nonce, input_bytes, None)
    return base64.urlsafe_b64encode(result).decode().rstrip('=')


def decrypt(input_string: str):
    try:
        input_bytes = base64.urlsafe_b64decode(input_string + '=' * (-len(input_string) % 4))
        if len(input_bytes) < 12 + 16:
            raise ValueError("token too short")
        result = AESGCM(_token_key).decrypt(input_bytes[:12], input_bytes[12:], None)
        return result.decode()
    except (ValueError, InvalidTag, binascii.Error, UnicodeDecodeError) as e:
        raise InvalidToken("Invalid proxy token") from e


# Names that only resolve inside a local network or this host.
_LOCAL_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal", ".home.arpa")


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _IPV4_COMPATIBLE:  # deprecated ::a.b.c.d form
            return False
    return ip.is_global


_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


def _is_public_host(hostname: str | None) -> bool:
    """False for hosts that point into this container or the local network.

    The upstream playlist names the key and segment URLs, so a malicious or
    compromised upstream could aim them at internal services (cloakbrowser's
    CDP port, Caddy's admin API). This rejects IP literals that aren't
    globally routable, in any form curl accepts (``0x7f.1`` is 127.0.0.1),
    single-label or local-only names such as ``cloakbrowser`` or
    ``localhost``, and percent-encoded or non-ASCII hosts, which curl decodes
    into something else. ensure_public_url() then checks what a name
    resolves to.
    """
    if not hostname or "%" in hostname or not hostname.isascii():
        return False
    host = hostname.lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:  # inet_aton takes the shorthand and hex/octal forms curl does
            ip = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            ip = None
    if ip is not None:
        return _is_public_ip(ip)
    if "." not in host or host == "localhost":
        return False
    return not host.endswith(_LOCAL_SUFFIXES)


def decrypt_url(input_string: str) -> str:
    """Decrypt a proxy token and allow only http(s) URLs on public hosts."""
    url = decrypt(input_string)
    # Backslashes, whitespace and control characters are parsed differently by
    # urlparse and curl, so the host checked here might not be the one fetched.
    if any(c == "\\" or ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        raise InvalidToken("Proxy token URL has characters that are not allowed")
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme.lower()
        hostname = parsed.hostname
        has_userinfo = "@" in parsed.netloc
        parsed.port  # noqa: B018  (raises ValueError for a bad port)
    except ValueError as e:
        raise InvalidToken("Proxy token is not a valid URL") from e
    if scheme not in ("http", "https"):
        raise InvalidToken("Proxy token is not an http(s) URL")
    if has_userinfo or not _is_public_host(hostname):
        raise InvalidToken("Proxy token URL is not on a public host")
    return url


async def _getaddrinfo(host: str, port: int):
    return await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)


# Hosts that passed ensure_public_url, (host, port) -> time.monotonic() expiry.
# A player fetches a segment every few seconds from the same CDN host, and a
# lookup costs 7-100 ms in Docker. Only passes are kept; refusals and lookup
# failures are checked again every time.
PUBLIC_HOST_TTL = 60
_PUBLIC_HOSTS_MAX = 256
_public_hosts: dict[tuple[str, int], float] = {}


async def ensure_public_url(url: str) -> None:
    """Refuse a URL whose host resolves to a non-public address.

    This catches names the syntax checks in decrypt_url() can't, such as a
    Docker ``container.network`` name or a LAN name like ``nas.lan``. curl
    resolves the name again when it connects (also with a socks5:// proxy),
    so a host that changes its DNS answer in between isn't caught; a host
    that passed is trusted for PUBLIC_HOST_TTL seconds.
    """
    parsed = urlparse(url)
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    key = (parsed.hostname, port)
    if _public_hosts.get(key, 0.0) > time.monotonic():
        return
    try:
        infos = await _getaddrinfo(parsed.hostname, port)
    except (OSError, UnicodeError) as e:  # UnicodeError: IDNA rejects the name
        raise InvalidToken("Proxy token host does not resolve") from e
    for *_, sockaddr in infos:
        if not _is_public_ip(ipaddress.ip_address(sockaddr[0])):
            raise InvalidToken("Proxy token host resolves to a non-public address")
    _public_hosts.pop(key, None)
    _public_hosts[key] = time.monotonic() + PUBLIC_HOST_TTL
    while len(_public_hosts) > _PUBLIC_HOSTS_MAX:
        _public_hosts.pop(next(iter(_public_hosts)))  # oldest pass first


def urlsafe_base64(input_string: str) -> str:
    input_bytes = input_string.encode("utf-8")
    base64_bytes = base64.urlsafe_b64encode(input_bytes)
    base64_string = base64_bytes.decode("utf-8")
    return base64_string


def urlsafe_base64_decode(base64_string: str) -> str:
    padding = '=' * (-len(base64_string) % 4)
    base64_string_padded = base64_string + padding
    base64_bytes = base64_string_padded.encode("utf-8")
    decoded_bytes = base64.urlsafe_b64decode(base64_bytes)
    return decoded_bytes.decode("utf-8")


def b64url_bytes(s: str) -> bytes:
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)

def custom_aes_decrypt(line: str, b64key: str, seq: int) -> str:
    key = b64url_bytes(b64key)
    sealed = b64url_bytes(line)
    playlist_iv = struct.pack(">QQ", 0, seq & 0xFFFFFFFFFFFFFFFF)
    decryptor = Cipher(algorithms.AES(key), modes.CTR(playlist_iv)).decryptor()
    plaintext = decryptor.update(sealed) + decryptor.finalize()
    return plaintext.decode("utf-8")
