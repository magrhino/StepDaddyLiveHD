"""rxconfig's startup log, loaded against a stand-in reflex (no network)."""

import importlib.util
import logging
import sys
from pathlib import Path
from unittest import mock

import pytest

RXCONFIG = Path(__file__).resolve().parent.parent / "rxconfig.py"


def load_rxconfig(monkeypatch, caplog, socks5):
    """Import rxconfig.py as a fresh module and return what it logged."""
    monkeypatch.setitem(sys.modules, "reflex", mock.MagicMock())
    if socks5 is None:
        monkeypatch.delenv("SOCKS5", raising=False)
    else:
        monkeypatch.setenv("SOCKS5", socks5)
    spec = importlib.util.spec_from_file_location("rxconfig_under_test", RXCONFIG)
    module = importlib.util.module_from_spec(spec)
    with caplog.at_level(logging.DEBUG):
        spec.loader.exec_module(module)
    return caplog.text


@pytest.mark.parametrize(
    ("socks5", "host"),
    [
        ("bob:hunter2@proxy.example:1080", "proxy.example"),
        # unencoded / and # in the password must not cut the host short
        ("bob:hu/nt#er2@10.0.0.1:1080", "10.0.0.1"),
        ("proxy.example:1080", "proxy.example"),
    ],
)
def test_socks5_logs_host_only(monkeypatch, caplog, socks5, host):
    text = load_rxconfig(monkeypatch, caplog, socks5)
    assert f"SOCKS5: set ({host})" in text
    assert "hunter2" not in text and "hu/nt" not in text and "bob" not in text


def test_socks5_unset(monkeypatch, caplog):
    text = load_rxconfig(monkeypatch, caplog, None)
    assert "SOCKS5: not set" in text
    assert "PROXY_CONTENT: True" in text and "HIDE_NSFW: True" in text
