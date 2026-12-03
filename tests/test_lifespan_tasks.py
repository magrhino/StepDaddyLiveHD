"""Background refresh loops end when Reflex cancels its lifespan tasks on shutdown."""

import asyncio
import contextlib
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

from StepDaddyLiveHD import backend


class Escape(BaseException):
    """Ends a loop that ignores cancellation, so a failing test can't hang."""


async def never():
    await asyncio.Event().wait()


async def instant():
    return None


async def escape():
    raise Escape


def fake_step_daddy(load):
    return types.SimpleNamespace(
        load_channels=load,
        load_schedule=load,
        nsfw_ids_unknown=lambda: False,
        events=[],
    )


async def stops_when_cancelled(loop_fn):
    task = asyncio.create_task(loop_fn())
    await asyncio.sleep(0.05)  # let it reach the load or the refresh sleep
    assert not task.done()
    task.cancel()
    # asyncio.wait, not wait_for: on timeout wait_for cancels again and waits
    # for the task, which hangs forever if the loop swallows cancels.
    await asyncio.wait({task}, timeout=1)
    if task.done():
        return task.cancelled()
    # Still running: make its next load raise, then wake it so it exits.
    backend.step_daddy.load_channels = backend.step_daddy.load_schedule = escape
    task.cancel()
    with contextlib.suppress(Escape, asyncio.CancelledError):
        await task
    return False


@pytest.mark.parametrize("loop_name", ["update_channels", "update_schedule"])
@pytest.mark.parametrize("load", [never, instant], ids=["during-load", "during-sleep"])
def test_loop_stops_when_cancelled(monkeypatch, loop_name, load):
    monkeypatch.setattr(backend, "step_daddy", fake_step_daddy(load))
    assert asyncio.run(stops_when_cancelled(getattr(backend, loop_name))), (
        f"{loop_name} kept running after it was cancelled"
    )
