"""Shared fixtures. Tests never reach DNS or the network."""

import ipaddress
import socket

import pytest

from StepDaddyLiveHD import utils

PUBLIC_ADDRESS = "93.184.215.14"

# Hosts that resolve to an internal address, for ensure_public_url tests.
INTERNAL_NAMES = {
    "cloakbrowser.stepdaddy_default": "172.18.0.2",
    "nas.lan": "192.168.1.5",
    "rebound.example.com": "127.0.0.1",
    "v6.example.com": "fd00::5",
}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    """Resolve every name to a public address unless listed above."""

    async def getaddrinfo(host, port):
        if host == "a..example.com":
            raise UnicodeError("label empty or too long")
        if host == "unresolvable.example.com":
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        address = INTERNAL_NAMES.get(host)
        if address is None:
            try:
                address = str(ipaddress.ip_address(host))
            except ValueError:
                address = PUBLIC_ADDRESS
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(utils, "_getaddrinfo", getaddrinfo)
    # Each test starts with no cached DNS passes.
    monkeypatch.setattr(utils, "_public_hosts", {})
