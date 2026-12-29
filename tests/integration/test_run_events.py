"""A run's events reach every listener once, in the order they happened, and ``done`` comes last.

That holds for the stream of ``POST /run`` and for ``GET /events``, also for what a run emits
just before it ends, from the loop's thread or from a tool's.
"""
from __future__ import annotations

import asyncio

from sidecar import server

from tests.integration.test_companion_events import (  # noqa: F401 (fresh is a fixture)
    call, fresh, runs_as, streamed_run, three_calls, within)

RUN = [("run_start", None), ("tool_call", 1), ("tool_call", 2), ("tool_call", 3), ("done", None)]


def listen() -> asyncio.Queue:
    """A listener like ``GET /events``, for what every subscriber is sent."""
    queue: asyncio.Queue = asyncio.Queue()
    server._event_subscribers.append(queue)
    return queue


def kinds(events: list[dict]) -> list[tuple[str, int | None]]:
    return [(e["type"], e.get("step")) for e in events]


def test_a_streamed_run_sends_each_event_once_to_its_stream_and_to_listeners(monkeypatch) -> None:  # noqa: ANN001
    runs_as(monkeypatch, three_calls)

    async def scenario() -> tuple[list[dict], list[dict]]:
        other = listen()
        stream = await streamed_run()
        await asyncio.sleep(0.05)       # anything that would still come after the stream ended
        return stream, [other.get_nowait() for _ in range(other.qsize())]

    stream, other = within(10, scenario)
    assert kinds(stream) == RUN
    assert kinds(other) == RUN
    assert len({e["run_id"] for e in stream}) == 1


def test_what_a_run_sends_last_still_comes_before_done(monkeypatch) -> None:  # noqa: ANN001
    """Events handed over from a tool's thread and from the loop right before the run returns."""
    async def late(agent: server.Agent) -> str:
        await asyncio.to_thread(call, agent, 1)
        call(agent, 2)
        return "ok"

    runs_as(monkeypatch, late)

    async def scenario() -> list[dict]:
        other = listen()
        await server._run_agent_task("r1", "do it", careful=False, local_only=True,
                                     narrate=False, max_steps=None, event_queue=asyncio.Queue(),
                                     loop=asyncio.get_running_loop())
        await asyncio.sleep(0.05)
        return [other.get_nowait() for _ in range(other.qsize())]

    assert kinds(within(10, scenario)) == [("run_start", None), ("tool_call", 1), ("tool_call", 2),
                                           ("done", None)]


def test_a_run_that_fails_sends_its_events_and_then_the_error(monkeypatch) -> None:  # noqa: ANN001
    async def broken(agent: server.Agent) -> str:
        call(agent, 1)
        raise RuntimeError("no model")

    runs_as(monkeypatch, broken)

    async def scenario() -> tuple[list[dict], list[dict]]:
        other = listen()
        stream = await streamed_run()
        await asyncio.sleep(0.05)
        return stream, [other.get_nowait() for _ in range(other.qsize())]

    stream, other = within(10, scenario)
    assert kinds(stream) == kinds(other) == [("run_start", None), ("tool_call", 1),
                                             ("error", None)]
    assert stream[-1]["message"] == "no model"
