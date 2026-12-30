"""What the app is told on GET /events: the mode, and what Aether does and where, once each."""
from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from starlette.requests import Request

from aether import talk
from aether.core import mode
from aether.core import stop as stop_ctl
from aether.core.config import Config
from aether.core.metrics import MetricsCollector
from aether.core.policy import Policy, PolicyConfig
from aether.guide.plan import GuideStep
from aether.guide.session import GuideSession
from aether.perception.pointing import Target
from aether.tools.registry import AgentContext
from sidecar import (companion, confirmation, guide_api, instant_api, questions, run_store, server,
                     session_store, talk_api)
from sidecar.instant_api import InstantRunner
from sidecar.rate_limit import get_limiter

from tests.unit.test_instant_runner import FakeAudit, FakeRegistry

SPOT = {"x": 812.0, "y": 440.0, "w": 64.0, "h": 22.0}


def drain(queue: asyncio.Queue) -> list[dict]:
    return [queue.get_nowait() for _ in range(queue.qsize())]


def shown(events: list[dict]) -> list[tuple[str, str]]:
    return [(e["state"], e["label"]) for e in events if e["type"] == "companion"]


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch, tmp_path, minimal_config) -> Iterator[None]:  # noqa: ANN001
    """A feed, a data dir and a run registry of its own for each test."""
    monkeypatch.setenv("AETHER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(run_store, "append", lambda *_a, **_kw: None)
    monkeypatch.setattr(run_store, "non_terminal", lambda: [])
    monkeypatch.setattr(session_store, "history", lambda _sid: [])
    monkeypatch.setattr(server, "load_config", lambda *_a, **_kw: copy.deepcopy(minimal_config))
    monkeypatch.setattr(server, "_run_registry", server._RunRegistry())
    monkeypatch.setattr(server, "_unfinished_runs", set())
    monkeypatch.setattr(companion, "_loop", None)

    def clear() -> None:
        server._event_subscribers.clear()
        server._events_only_subscribers.clear()
        get_limiter().reset("run")
        get_limiter().reset("instant")
        companion.configure(send=server._send_companion)
        stop_ctl.reset()

    clear()
    yield
    clear()


@pytest.fixture
def listener() -> asyncio.Queue:
    """What GET /events is sent apart from what every subscriber gets."""
    queue: asyncio.Queue = asyncio.Queue()
    server._events_only_subscribers.append(queue)
    return queue


def runs_as(monkeypatch: pytest.MonkeyPatch,
            work: Callable[[server.Agent], Awaitable[str]]) -> None:
    """Every agent does ``work(agent)`` in place of a run."""
    async def run_async(self: server.Agent, _goal: str, **_kwargs: object) -> str:
        return await work(self)
    monkeypatch.setattr(server.Agent, "run_async", run_async)


def call(agent: server.Agent, n: int) -> None:
    agent._emit({"type": "tool_call", "step": n, "tool": "press_key", "description": f"press {n}"})


async def three_calls(agent: server.Agent) -> str:
    """From the loop's thread and from a tool's, as an agent does."""
    call(agent, 1)
    await asyncio.to_thread(call, agent, 2)
    call(agent, 3)
    return "ok"


async def task(run_id: str = "r1", stream: asyncio.Queue | None = None) -> None:
    await server._run_agent_task(run_id, "do it", careful=False, local_only=True, narrate=False,
                                 max_steps=None, event_queue=stream or asyncio.Queue(),
                                 loop=asyncio.get_running_loop())
    await asyncio.sleep(0.01)      # for what is still being sent


async def read(stream) -> dict:  # noqa: ANN001
    """The next event of a stream of server-sent events."""
    return json.loads((await asyncio.wait_for(stream.__anext__(), 2))[5:])


def within(seconds: float, scenario: Callable[[], Awaitable[Any]]) -> Any:
    """Run ``scenario`` on a loop of its own. A loop that never yields again would hang the whole
    test run, so it gets a deadline and fails here in its place."""
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["result"] = asyncio.run(scenario())
        except BaseException as e:  # noqa: BLE001 (handed to the caller below)
            box["error"] = e

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), "the event loop stopped answering"
    if "error" in box:
        raise box["error"]
    return box["result"]


async def streamed_run(goal: str = "do it") -> list[dict]:
    """``POST /run`` with a stream, as the app sends it; its events as the client reads them."""
    request = Request({"type": "http", "method": "POST", "path": "/run", "headers": [],
                       "query_string": b"", "client": ("test", 1)})
    body = server.RunRequest(goal=goal, local_only=True, stream=True)
    response = await server.run_agent(body, request, _auth=None)
    return [json.loads(chunk[5:]) async for chunk in response.body_iterator]


def until(queue: asyncio.Queue, count: int) -> list[dict]:
    deadline = time.monotonic() + 5
    while queue.qsize() < count:
        assert time.monotonic() < deadline, drain(queue)
        time.sleep(0.01)
    return drain(queue)


THREE = [("thinking", ""), ("working", "Press 1"), ("working", "Press 2"),
         ("working", "Press 3"), ("done", "")]


# ---- the stream -----------------------------------------------------------------------------

def test_events_stream_starts_with_mode_and_snapshot() -> None:
    mode.store("background")

    async def scenario() -> list[dict]:
        companion.feed().instant("Scrolled down", {"x": 1, "y": 2})
        await asyncio.sleep(0)
        stream = server._events_stream()
        got = [await read(stream) for _ in range(2)]
        await server._broadcast({"type": "say", "text": "hi"})
        await server._send_events_only({"type": "mode", "mode": "guide", "source": "menu"})
        got += [await read(stream) for _ in range(2)]
        await stream.aclose()
        return got

    first, snapshot, *rest = asyncio.run(scenario())
    assert first == {"type": "mode", "mode": "background", "source": "api"}
    assert snapshot == {"type": "companion", "seq": 2, "state": "done", "label": "Scrolled down",
                        "target": {"x": 1.0, "y": 2.0, "w": 0.0, "h": 0.0}, "would": False,
                        "mode": "background", "run_id": None}
    assert rest == [{"type": "say", "text": "hi"},
                    {"type": "mode", "mode": "guide", "source": "menu"}]


def test_what_happens_while_a_listener_connects_is_not_out_of_order() -> None:
    async def scenario() -> list[int]:
        stream = server._events_stream()
        await read(stream)                             # the mode
        companion.feed().instant("Scrolled down")      # before the snapshot is read
        await asyncio.sleep(0)
        seqs = [(await read(stream))["seq"] for _ in range(3)]
        await stream.aclose()
        return seqs
    assert asyncio.run(scenario()) == [0, 1, 2]


def test_companion_events_reach_events_only(monkeypatch, listener) -> None:  # noqa: ANN001
    runs_as(monkeypatch, three_calls)

    async def scenario() -> tuple[list[dict], list[dict]]:
        other: asyncio.Queue = asyncio.Queue()
        stream: asyncio.Queue = asyncio.Queue()
        server._event_subscribers.append(other)
        await task(stream=stream)
        return drain(other), drain(stream)

    other, stream = asyncio.run(scenario())
    assert shown(drain(listener)) == THREE
    assert other and "companion" not in {e["type"] for e in [*other, *stream]}


# ---- runs -----------------------------------------------------------------------------------

def test_a_streamed_run_feeds_each_event_once(monkeypatch, listener) -> None:  # noqa: ANN001
    runs_as(monkeypatch, three_calls)
    sent = [e["type"] for e in within(10, streamed_run)]
    assert sent[-1] == "done" and "companion" not in sent
    events = until(listener, 5)
    assert shown(events) == THREE
    assert [e["seq"] for e in events] == [1, 2, 3, 4, 5]


def test_live_task_feeds_the_companion(monkeypatch, listener) -> None:  # noqa: ANN001
    async def work(agent: server.Agent) -> str:
        call(agent, 1)
        await asyncio.to_thread(agent.ctx.announce, SPOT)
        return "ok"

    runs_as(monkeypatch, work)
    monkeypatch.setattr(server.Agent, "_current_call", (1, "press_key", "press 1"))
    mode.store("background")

    async def scenario() -> str:
        handle = await server._start_live_task("do it", "live-abc")
        await handle.done
        await asyncio.sleep(0.01)
        return handle.run_id

    run_id = asyncio.run(scenario())
    events = drain(listener)
    assert shown(events) == [("thinking", ""), ("working", "Press 1"), ("working", "Press 1"),
                             ("done", "")]
    assert events[2]["target"] == SPOT
    assert {(e["mode"], e["run_id"]) for e in events} == {("background", run_id)}


@pytest.mark.parametrize("how,state", [
    ("error", "error"), ("stopped", "idle"), ("cancelled", "idle"), ("no agent", "error")])
def test_a_run_ends_once_however_it_ends(monkeypatch, listener, how, state) -> None:  # noqa: ANN001
    begun: list[int] = []

    async def work(agent: server.Agent) -> str:
        if how == "error":
            raise RuntimeError("no such app")
        begun.append(1)
        if how == "cancelled":
            await asyncio.sleep(60)
        agent.world.status = "stopped"
        return "Stopped by user."

    runs_as(monkeypatch, work)
    if how == "no agent":
        def broken(*_a: object, **_kw: object) -> None:
            raise RuntimeError("bad config")
        monkeypatch.setattr(server, "Agent", broken)

    async def scenario() -> None:
        running = asyncio.ensure_future(task())
        if how == "cancelled":
            while not begun:
                await asyncio.sleep(0.005)
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert [s for s, _ in shown(drain(listener))] == ["thinking", state]


def test_a_run_stopped_before_it_began_is_over_for_the_companion(monkeypatch, listener) -> None:  # noqa: ANN001
    async def never(_agent: server.Agent) -> str:
        raise AssertionError("it ran")

    runs_as(monkeypatch, never)
    server._run_registry.register(server.RunState(run_id="r1", goal="x", status="stopped",
                                                  result="Stopped by user."))
    asyncio.run(task())
    assert [s for s, _ in shown(drain(listener))] == ["thinking", "idle"]


def test_a_hung_run_that_is_given_up_on_no_longer_counts(listener) -> None:  # noqa: ANN001
    async def scenario() -> None:
        companion.feed().run_started("hung", "drive")
        server._run_registry.register(server.RunState(
            run_id="hung", goal="x", status="stopped", finished_at=time.time() - 60))
        server._unfinished_runs.add("hung")
        assert not server._still_stopping()
        companion.feed().run_started("next", "drive")
        companion.feed().run_ended("next", "done")
        await asyncio.sleep(0.01)
    asyncio.run(scenario())
    assert [s for s, _ in shown(drain(listener))] == ["thinking", "idle", "thinking", "done"]


# ---- the rest -------------------------------------------------------------------------------

@pytest.fixture
def commands(use_instant_runner) -> FakeRegistry:  # noqa: ANN001
    fake = FakeRegistry()
    use_instant_runner(InstantRunner(
        registry=fake, policy=Policy(PolicyConfig()), ctx=AgentContext(), audit=FakeAudit(),
        metrics=MetricsCollector.get(), front_bundle=lambda: "com.apple.Safari",
        front_app=lambda: "Safari", pointer=lambda: (400, 300),
        busy=instant_api._hooks.busy, clear_stop=instant_api._hooks.clear_stop))
    return fake


def test_instant_command_feeds_the_companion(sidecar_client, commands, listener) -> None:  # noqa: ANN001
    sidecar_client.post("/run", json={"goal": "scroll down"})
    label = "Scrolled down"
    events = until(listener, 2)
    assert shown(events) == [("working", label), ("done", label)]
    assert [name for name, _, _ in commands.calls] == ["scroll"]
    args = commands.calls[0][1]
    where = {"x": 400.0, "y": 300.0, "w": 0.0, "h": 0.0} if "x" in args else None
    assert [e["target"] for e in events] == [where, where]

    sidecar_client.post("/run", json={"goal": "volume 30"})
    assert [(s, t) for s, t in ((e["state"], e["target"]) for e in until(listener, 2))] == [
        ("working", None), ("done", None)]


def test_an_instant_command_at_the_pointer_has_its_place(sidecar_client, commands, listener) -> None:  # noqa: ANN001
    sidecar_client.post("/run", json={"goal": "click"})
    events = until(listener, 2)
    assert [e["target"] for e in events] == [{"x": 400.0, "y": 300.0, "w": 0.0, "h": 0.0}] * 2


def test_questions_failures_and_mode_commands_are_no_instant_work(
        sidecar_client, commands, listener, monkeypatch) -> None:  # noqa: ANN001
    sidecar_client.post("/run", json={"goal": "what app is this?"})
    commands.results = ["ERROR: no"]
    runs_as(monkeypatch, three_calls)
    sidecar_client.post("/run", json={"goal": "volume 30", "local_only": True,
                                      "stream": False})      # the agent takes it
    assert shown(until(listener, 5)) == THREE
    sidecar_client.post("/run", json={"goal": "guide mode"})
    assert [e["type"] for e in until(listener, 1)] == ["mode"]


def test_confirmation_and_question_feed_waiting(monkeypatch, listener) -> None:  # noqa: ANN001
    async def answer() -> None:
        while not (confirmation.pending_count() or questions.pending_count()):
            await asyncio.sleep(0)
        if confirm := confirmation.pending_for({"r1"}):
            confirmation.resolve_confirmation(confirm.request_id, True)
        else:
            questions.resolve_answer(questions.pending_for({"r1"}), "yes")

    async def work(agent: server.Agent) -> str:
        for ask in (lambda: agent.confirm_async("Send it?"),
                    lambda: agent.ask_async("Which one?", [])):
            # What came before the question, with no turn of the loop in between.
            agent._emit({"type": "tool_result", "step": 1, "tool": "x", "ok": True})
            answering = asyncio.ensure_future(answer())
            assert await ask()
            await answering
        return "ok"

    runs_as(monkeypatch, work)
    asyncio.run(task())
    assert shown(drain(listener)) == [
        ("thinking", ""), ("thinking", ""), ("waiting", "Waiting for your OK"), ("thinking", ""),
        ("thinking", ""), ("waiting", "Waiting for your answer"), ("thinking", ""), ("done", "")]


def test_a_confirmation_that_nobody_can_see_is_no_wait(monkeypatch, listener) -> None:  # noqa: ANN001
    monkeypatch.setattr(confirmation, "_broadcaster", None)
    monkeypatch.setattr(questions, "_broadcaster", None)

    async def scenario() -> None:
        assert not await confirmation.request_confirmation("Send it?", run_id="r1")
        assert await questions.request_answer("Which?", run_id="r1") is None
        await asyncio.sleep(0)
    asyncio.run(scenario())
    assert drain(listener) == []


def test_guide_steps_point(monkeypatch, listener) -> None:  # noqa: ANN001
    sent: list[dict] = []

    async def broadcast(event: dict) -> None:
        sent.append(event)

    monkeypatch.setattr(guide_api, "_broadcast", broadcast)
    target = {"kind": "point", **SPOT, "label": "Add"}
    guide = [{"type": "guide_step", "guide_id": "g1", "say": "Click Add", "target": target},
             {"type": "guide_step", "guide_id": "g1", "say": "Type a name", "target": None},
             {"type": "guide_step", "guide_id": "g1", "say": "Click Add", "target": target},
             {"type": "guide_done", "guide_id": "g1", "status": "done"}]

    async def scenario() -> None:
        for event in guide:
            await guide_api._emit(event)
        await asyncio.sleep(0)
    asyncio.run(scenario())
    events = drain(listener)
    assert shown(events) == [("working", "Add"), ("idle", ""), ("working", "Add"), ("idle", "")]
    assert events[0]["target"] == SPOT and sent == guide


def test_a_talk_that_points_feeds_the_companion(sidecar_client, monkeypatch, listener) -> None:  # noqa: ANN001
    reply = talk.TalkReply(answer="Here.", raw="", session_id="s", talk_ms=1.0, targets=[
        Target("point", 812, 440, "Bluetooth", 64, 22)])
    monkeypatch.setattr(Config, "has_cloud_llm", lambda self: True)
    monkeypatch.setattr(talk_api, "_client", lambda _cfg: None)
    monkeypatch.setattr(talk, "ask", lambda *_a, **_kw: reply)
    assert sidecar_client.post("/talk", json={"question": "where"}).status_code == 200
    events = until(listener, 2)
    assert shown(events) == [("working", "Bluetooth"), ("done", "Bluetooth")]
    assert [e["target"] for e in events] == [SPOT, SPOT]


class Clicks:
    """A click watcher that sees none."""
    running = False

    def stop(self) -> None:
        pass


def test_the_late_end_of_an_old_guide_leaves_the_new_one(monkeypatch, listener) -> None:  # noqa: ANN001
    """The old one notices its end only when it has looked at the screen."""
    def session(name: str, x: float, seconds: float) -> GuideSession:
        class Slow:
            def __init__(self, _step: GuideStep) -> None:
                pass

            def snapshot(self) -> None:
                time.sleep(seconds)

            def done(self, *_a: object, **_kw: object) -> bool:
                return False

        return GuideSession(name, [GuideStep(name, target=name)], emit=guide_api._emit,
                            detector_factory=Slow, clicks=Clicks(), poll=0.01,
                            resolve=lambda _s: Target("point", x, 1, name, 2, 2))

    async def scenario() -> None:
        old, new = session("Old", 1, 0.2), session("New", 5, 0)
        first = asyncio.ensure_future(old.run())
        await asyncio.sleep(0.05)
        old.control("stop")
        second = asyncio.ensure_future(new.run())
        assert await first == "stopped"
        await asyncio.sleep(0.02)
        assert shown(drain(listener)) == [("working", "Old"), ("working", "New")]
        new.control("stop")
        await second
        await asyncio.sleep(0.01)
        assert shown(drain(listener)) == [("idle", "")]
    asyncio.run(scenario())


@pytest.mark.parametrize("last", ["guide_done", "guide_handoff"])
def test_a_guide_that_is_over_points_no_more(listener, last) -> None:  # noqa: ANN001
    async def scenario() -> None:
        await guide_api._emit({"type": "guide_step", "guide_id": "g1",
                               "target": {**SPOT, "label": "Add"}})
        await guide_api._emit({"type": last, "guide_id": "g1"})
        await asyncio.sleep(0)
    asyncio.run(scenario())
    assert shown(drain(listener)) == [("working", "Add"), ("idle", "")]


def test_a_guide_that_breaks_points_no_more(monkeypatch, listener) -> None:  # noqa: ANN001
    async def breaks(self: GuideSession) -> str:
        await self._emit_async({"type": "guide_step", "target": {**SPOT, "label": "Add"}})
        raise RuntimeError("no screen")

    monkeypatch.setattr(GuideSession, "run", breaks)
    monkeypatch.setattr(guide_api.plan, "recipe_steps", lambda _goal: [GuideStep("Add")])
    monkeypatch.setattr(guide_api.ClickWatcher, "start", lambda _self: False)
    monkeypatch.setattr(guide_api, "load_config", server.load_config)

    async def scenario() -> None:
        guide = await guide_api.begin_guide("add it")
        await asyncio.gather(guide_api._TASKS.pop(guide["guide_id"]), return_exceptions=True)
        guide_api._GUIDES.pop(guide["guide_id"])
        await asyncio.sleep(0.01)
    asyncio.run(scenario())
    assert shown(drain(listener)) == [("working", "Add"), ("idle", "")]


def test_a_broken_feed_breaks_nothing(sidecar_client, commands, monkeypatch) -> None:  # noqa: ANN001
    def broken(*_a: object, **_kw: object) -> None:
        raise RuntimeError("broken")

    for method in ("instant", "run_started", "run_event", "run_ended", "waiting",
                   "talk_pointing", "guide_pointing", "guide_ended"):
        monkeypatch.setattr(companion.CompanionFeed, method, broken)
    resp = sidecar_client.post("/run", json={"goal": "scroll down", "stream": False}).json()
    assert (resp["status"], resp["result"]) == ("idle", "Scrolled down")
    runs_as(monkeypatch, three_calls)
    resp = sidecar_client.post("/run", json={"goal": "do it", "local_only": True,
                                             "stream": False}).json()
    assert (resp["status"], resp["result"]) == ("idle", "ok")
