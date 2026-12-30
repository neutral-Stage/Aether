"""POST /run with an instant command: no agent, and what the app gets to see."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest

from aether.core import fast_router
from aether.core import stop as stop_ctl
from aether.core.metrics import MetricsCollector
from aether.core.policy import Policy, PolicyConfig
from aether.live.session import LiveBusy
from aether.tools.registry import AgentContext, Registry
from sidecar import instant_api, run_store, server, session_store
from sidecar.instant_api import InstantRunner
from sidecar.rate_limit import get_limiter
from sidecar.server import RunState, _run_registry

from tests.unit.test_instant_runner import FakeAudit, FakeRegistry


class NoAgent(Exception):
    pass


@pytest.fixture
def no_agent(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Building an agent raises ``NoAgent``. No run is left over, before or after."""
    def build(*_a, **_kw):  # noqa: ANN202
        raise NoAgent("an agent was built")

    def clear() -> None:
        _run_registry._runs.clear()
        _run_registry._order.clear()
        server._unfinished_runs.clear()
        for bucket in ("run", "instant"):
            get_limiter().reset(bucket)

    monkeypatch.setattr(server, "Agent", build)
    clear()
    yield
    clear()


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, no_agent,  # noqa: ANN001
             use_instant_runner) -> FakeRegistry:  # noqa: ANN001
    fake = FakeRegistry()
    runner = InstantRunner(
        registry=fake, policy=Policy(PolicyConfig()), ctx=AgentContext(), audit=FakeAudit(),
        metrics=MetricsCollector.get(), front_bundle=lambda: "com.apple.Safari",
        front_app=lambda: "Safari", pointer=lambda: (1, 2),
        busy=instant_api._hooks.busy, clear_stop=instant_api._hooks.clear_stop)
    use_instant_runner(runner)
    persisted: list[tuple] = []
    monkeypatch.setattr(run_store, "append", lambda *a, **kw: persisted.append((a, kw)))
    fake.persisted = persisted
    return fake


def events(resp) -> list[dict]:  # noqa: ANN001
    return [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")]


def test_a_test_that_does_not_opt_in_reaches_no_tool(
        sidecar_client, no_agent, monkeypatch) -> None:  # noqa: ANN001
    """On a Mac Safari is installed, so "open safari" is an instant command there."""
    dispatched: list[str] = []

    def dispatch(_self, name: str, *_a, **_kw) -> str:  # noqa: ANN001
        dispatched.append(name)
        return "Opened Safari"

    monkeypatch.setattr(fast_router, "installed_apps", lambda: {"safari": "Safari"})
    monkeypatch.setattr(Registry, "dispatch", dispatch)
    with pytest.raises(NoAgent):
        sidecar_client.post("/run", json={"goal": "open safari", "local_only": True,
                                          "stream": False})
    assert dispatched == []


def test_run_instant_emits_run_start_hud_done_and_builds_no_agent(
        sidecar_client, registry: FakeRegistry) -> None:
    resp = sidecar_client.post("/run", json={"goal": "scroll down"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    start, hud, done = events(resp)
    run_id = start["run_id"]
    assert start == {"type": "run_start", "run_id": run_id, "goal": "scroll down",
                     "mode": "drive", "instant": True, "label": "Scrolled down"}
    assert hud == {"type": "hud", "step": "Scrolled down", "last_action": "Scrolled down"}
    assert done == {"type": "done", "run_id": run_id, "result": "", "instant": True,
                    "label": "Scrolled down",
                    "world": {"current_step": "Scrolled down", "last_action": "Scrolled down",
                              "status": "idle"}}
    assert [name for name, _, _ in registry.calls] == ["scroll"]

    run = sidecar_client.get(f"/runs/{run_id}").json()
    assert (run["status"], run["goal"], run["result"]) == ("idle", "scroll down", "Scrolled down")
    assert run["finished_at"] >= run["started_at"]
    assert registry.persisted == [(("run", run_id, "idle"), {"goal": "scroll down"})]


def test_run_instant_without_streaming_answers_like_a_finished_run(
        sidecar_client, registry: FakeRegistry) -> None:
    body = sidecar_client.post("/run", json={"goal": "scroll down", "stream": False}).json()
    assert body == {"run_id": body["run_id"], "session_id": None, "status": "idle",
                    "result": "Scrolled down", "error": None}


def test_a_spoken_intent_keeps_its_result(sidecar_client, registry: FakeRegistry) -> None:
    done = events(sidecar_client.post("/run", json={"goal": "volume 30"}))[-1]
    assert done["result"] == "ok" and done["instant"] is True


def test_an_instant_command_without_a_session_starts_no_conversation(
        sidecar_client, registry: FakeRegistry, monkeypatch) -> None:
    def fail(*_a, **_kw):  # noqa: ANN202
        raise AssertionError("the session store was used")

    for name in ("exists", "create_session", "ensure_session", "add_turn"):
        monkeypatch.setattr(session_store, name, fail)
    resp = sidecar_client.post("/run", json={"goal": "scroll down"})
    assert events(resp)[-1]["type"] == "done"
    assert all("session_id" not in e for e in events(resp))


@pytest.mark.parametrize("stream", [True, False])
def test_an_instant_command_is_a_turn_of_its_conversation(
        sidecar_client, registry: FakeRegistry, stream: bool) -> None:
    sid = session_store.create_session("hello")
    for goal in ("scroll down", "volume 30"):
        resp = sidecar_client.post("/run", json={"goal": goal, "session_id": sid,
                                                 "stream": stream})
        assert resp.status_code == 200
    turns = session_store.get_session(sid)["turns"]
    assert [(t["goal"], t["result"], t["actions"], t["status"]) for t in turns] == [
        ("scroll down", "Scrolled down", [], "idle"), ("volume 30", "ok", [], "idle")]
    assert all(_run_registry.get(t["run_id"]) for t in turns)
    assert session_store.history(sid)[:2] == [
        {"role": "user", "content": "scroll down"},
        {"role": "assistant", "content": "Scrolled down"}]


def test_a_stopped_command_is_kept_as_stopped(sidecar_client, registry: FakeRegistry) -> None:
    sid = session_store.create_session("hello")
    registry.on_dispatch = lambda: stop_ctl.trigger("test")
    sidecar_client.post("/run", json={"goal": "scroll down 3 pages", "session_id": sid})
    [turn] = session_store.get_session(sid)["turns"]
    assert (turn["result"], turn["status"]) == ("Stopped by user.", "stopped")


def test_a_turn_that_cannot_be_kept_does_not_fail_the_command(
        sidecar_client, registry: FakeRegistry, monkeypatch) -> None:
    def broken(*_a, **_kw) -> None:
        raise OSError("disk full")

    sid = session_store.create_session("hello")
    monkeypatch.setattr(session_store, "add_turn", broken)
    resp = sidecar_client.post("/run", json={"goal": "scroll down", "session_id": sid})
    assert resp.status_code == 200 and events(resp)[-1]["type"] == "done"
    monkeypatch.setattr(session_store, "create_session", broken)
    resp = sidecar_client.post("/run", json={"goal": "volume 30"})
    assert resp.status_code == 200 and events(resp)[-1]["result"] == "ok"
    assert len(registry.calls) == 2


@pytest.mark.parametrize("goal", ["scroll down", "volume 30", "write a poem"])
def test_an_unknown_session_is_refused_before_anything_runs(
        sidecar_client, registry: FakeRegistry, goal: str) -> None:
    resp = sidecar_client.post("/run", json={"goal": goal, "session_id": "missing",
                                             "local_only": True})
    assert resp.status_code == 404 and "Unknown session" in resp.text
    assert registry.calls == [] and not session_store.exists("missing")


@pytest.mark.parametrize("stream", [True, False])
def test_a_one_step_request_as_the_first_message_starts_a_conversation(
        sidecar_client, registry: FakeRegistry, stream: bool) -> None:
    resp = sidecar_client.post("/run", json={"goal": "volume 30", "stream": stream})
    if stream:
        start, _hud, done = events(resp)
        sid = start.get("session_id")
        assert done.get("session_id") == sid
    else:
        sid = resp.json()["session_id"]
    assert sid
    [turn] = session_store.get_session(sid)["turns"]
    assert (turn["goal"], turn["result"], turn["status"]) == ("volume 30", "ok", "idle")


def test_a_stopped_silent_command_starts_no_conversation(
        sidecar_client, registry: FakeRegistry) -> None:
    registry.on_dispatch = lambda: stop_ctl.trigger("test")
    body = sidecar_client.post("/run", json={"goal": "scroll down 3 pages",
                                             "stream": False}).json()
    assert (body["status"], body["session_id"]) == ("stopped", None)


def test_a_command_that_fails_part_way_is_finished_and_starts_no_agent(
        sidecar_client, registry: FakeRegistry) -> None:
    registry.results = ["ok", "ERROR no"]
    sid = session_store.create_session("hello")
    _start, hud, done = events(sidecar_client.post(
        "/run", json={"goal": "scroll down 3 pages", "session_id": sid}))
    assert hud["step"] == done["label"] == "Scrolled down 1 page of 3"
    assert done["type"] == "done" and done["result"] == ""
    assert len(registry.calls) == 2
    assert session_store.get_session(sid)["turns"][0]["result"] == "Scrolled down 1 page of 3"


def test_a_stop_during_the_command_is_reported_and_starts_no_run(
        sidecar_client, registry: FakeRegistry) -> None:
    registry.on_dispatch = lambda: stop_ctl.trigger("test")
    body = sidecar_client.post("/run", json={"goal": "scroll down 3 pages",
                                             "stream": False}).json()
    assert (body["status"], body["result"]) == ("stopped", "Stopped by user.")
    assert len(registry.calls) == 1


@pytest.mark.parametrize("extra", [{"goal": "write a poem"},
                                   {"goal": "scroll down", "careful": True}])
def test_run_non_instant_takes_the_normal_path(
        sidecar_client, registry: FakeRegistry, extra: dict) -> None:
    with pytest.raises(NoAgent):
        sidecar_client.post("/run", json={"local_only": True, "stream": False, **extra})
    assert registry.calls == []


def test_switched_off_takes_the_normal_path(
        sidecar_client, registry: FakeRegistry, monkeypatch) -> None:
    monkeypatch.setattr(instant_api, "runner", lambda: None)
    with pytest.raises(NoAgent):
        sidecar_client.post("/run", json={"goal": "scroll down", "local_only": True,
                                          "stream": False})


def test_instant_refused_while_a_stopped_run_winds_down(
        sidecar_client, registry: FakeRegistry) -> None:
    state = RunState(run_id="old", goal="g", status="stopped", finished_at=time.time())
    _run_registry.register(state)
    server._unfinished_runs.add("old")
    stop_ctl.trigger("test")
    resp = sidecar_client.post("/run", json={"goal": "scroll down"})
    assert resp.status_code == 409
    assert registry.calls == [] and stop_ctl.is_set()


def test_instant_refused_while_a_run_is_active(sidecar_client, registry: FakeRegistry) -> None:
    _run_registry.register(RunState(run_id="busy", goal="g"))
    assert sidecar_client.post("/run", json={"goal": "scroll down"}).status_code == 409
    assert registry.calls == []


def test_a_stale_stop_is_lifted(sidecar_client, registry: FakeRegistry) -> None:
    stop_ctl.trigger("test")
    assert events(sidecar_client.post("/run", json={"goal": "scroll down"}))[-1]["result"] == ""
    assert len(registry.calls) == 1 and not stop_ctl.is_set()


@pytest.mark.parametrize("state, unfinished", [("stopped", True), ("running", False)])
def test_the_runners_clear_stop_leaves_a_runs_stop_alone_from_any_thread(
        no_agent, state: str, unfinished: bool) -> None:  # noqa: ANN001
    """The run appeared after the runner had looked whether anything is busy."""
    run = RunState(run_id="old", goal="g", status=state, finished_at=time.time())
    _run_registry.register(run)
    if unfinished:
        server._unfinished_runs.add("old")
    stop_ctl.trigger("test")
    with ThreadPoolExecutor(1) as threads:
        threads.submit(instant_api._hooks.clear_stop).result()      # does not raise
        assert stop_ctl.is_set() and not server._clear_stop_when_finished
        _run_registry._runs.clear()
        server._unfinished_runs.clear()
        threads.submit(instant_api._hooks.clear_stop).result()
    assert not stop_ctl.is_set()


# ---- its own rate limit -------------------------------------------------------------------

class Limiter:
    """Says no for the buckets in ``empty``, and notes what was asked."""

    def __init__(self, *empty: str) -> None:
        self.empty = empty
        self.asked: list[str] = []

    def allow(self, bucket: str, _key: str) -> tuple[bool, float]:
        self.asked.append(bucket)
        return bucket not in self.empty, 1.0


def test_twenty_quick_commands_all_run(sidecar_client, registry: FakeRegistry) -> None:
    codes = [sidecar_client.post("/run", json={"goal": "scroll down"}).status_code
             for _ in range(20)]
    assert codes == [200] * 20 and len(registry.calls) == 20


def test_an_instant_command_does_not_use_up_the_run_limit(
        sidecar_client, registry: FakeRegistry, monkeypatch) -> None:
    limiter = Limiter("run")
    monkeypatch.setattr(server, "get_limiter", lambda: limiter)
    assert sidecar_client.post("/run", json={"goal": "scroll down"}).status_code == 200
    assert limiter.asked == ["instant"]
    assert sidecar_client.post("/run", json={"goal": "write a poem"}).status_code == 429


def test_over_the_instant_limit_the_normal_path_decides(
        sidecar_client, registry: FakeRegistry, monkeypatch) -> None:
    limiter = Limiter("instant")
    monkeypatch.setattr(server, "get_limiter", lambda: limiter)
    with pytest.raises(NoAgent):
        sidecar_client.post("/run", json={"goal": "scroll down", "local_only": True,
                                          "stream": False})
    assert registry.calls == [] and limiter.asked == ["instant", "run"]


# ---- nothing starts in the middle of a command --------------------------------------------

FINISHING = "Aether is finishing a quick command; try again in a moment."


def test_no_run_or_live_task_starts_while_a_command_executes(
        sidecar_client, registry: FakeRegistry, monkeypatch) -> None:
    monkeypatch.setattr(server, "_max_concurrent_runs", lambda: 3)
    entered, release = threading.Event(), threading.Event()

    def hold() -> None:
        entered.set()
        assert release.wait(5)

    registry.on_dispatch = hold
    codes: list[int] = []
    command = threading.Thread(target=lambda: codes.append(
        sidecar_client.post("/run", json={"goal": "scroll down"}).status_code))
    command.start()
    try:
        assert entered.wait(5)
        refused = sidecar_client.post("/run", json={"goal": "write a poem"})
        assert refused.status_code == 409 and FINISHING in refused.text
        with pytest.raises(LiveBusy, match=FINISHING):
            asyncio.run(server._start_live_task("write a poem", "s1"))
    finally:
        release.set()
        command.join(5)
    assert codes == [200]
    server._run_gate()          # open again
