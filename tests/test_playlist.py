"""/playlist.m3u8 can't be given extra entries through a channel name."""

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

from StepDaddyLiveHD.step_daddy import Channel, StepDaddy


@pytest.mark.parametrize("logo", [None, "http://localhost:3535/logo/abc"])
@pytest.mark.parametrize("sep", ["\n", "\r\n", "\r", "\u2028", "\x0b"])
def test_line_breaks_in_a_name_add_no_playlist_lines(logo, sep):
    sd = StepDaddy()
    evil = f"Sky Sports{sep}#EXTINF:-1,Evil{sep}http://evil.test/x.m3u8"
    sd.channels = [Channel(id="1", name=evil, tags=[], logo=logo)]

    lines = sd.playlist().splitlines()

    assert len(lines) == 3  # #EXTM3U, #EXTINF, stream URL
    assert lines[1].endswith(",Sky Sports #EXTINF:-1,Evil http://evil.test/x.m3u8")
    assert lines[2].endswith("/stream/1.m3u8")


def test_runs_of_spaces_fold_to_one():
    sd = StepDaddy()
    sd.channels = [Channel(id="7", name="BBC One  HD", tags=[], logo=None)]
    assert sd.playlist().splitlines()[1].endswith(",BBC One HD")
