import logging
import os
from urllib.parse import urlsplit

import reflex as rx

# rxconfig is the first module Reflex imports in every process, so the app's
# logging is set up here, before the settings below are logged.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

proxy_content = os.environ.get("PROXY_CONTENT", "TRUE").upper() == "TRUE"
socks5 = os.environ.get("SOCKS5", "")
cdp_host = os.environ.get("CDP_HOST", "http://cloakbrowser:9222")
# NSFW channels stay hidden unless HIDE_NSFW is explicitly turned off.
hide_nsfw = os.environ.get("HIDE_NSFW", "TRUE").strip().upper() not in ("FALSE", "0", "NO", "OFF")


def _proxy_host(proxy: str) -> str:
    """The proxy's host only: SOCKS5 may hold user:password."""
    try:
        # Drop the userinfo first, so a password with / or # in it can't leak.
        return urlsplit("socks5://" + proxy.rpartition("@")[2]).hostname or "unknown host"
    except ValueError:
        return "unknown host"


logger.info("PROXY_CONTENT: %s", proxy_content)
logger.info("SOCKS5: %s", f"set ({_proxy_host(socks5)})" if socks5 else "not set")
logger.info("HIDE_NSFW: %s", hide_nsfw)

config = rx.Config(
    app_name="StepDaddyLiveHD",
    proxy_content=proxy_content,
    cdp_host = cdp_host,
    telemetry_enabled=False,
    socks5=socks5,
    hide_nsfw=hide_nsfw,
    show_built_with_reflex=False,
    plugins=[
        rx.plugins.SitemapPlugin(),
        rx.plugins.TailwindV4Plugin(),
        rx.plugins.RadixThemesPlugin(theme=rx.theme(appearance="dark", accent_color="red")),
    ],
)
