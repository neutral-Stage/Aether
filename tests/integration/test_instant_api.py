"""POST /run with an instant command: no agent, and what the app gets to see."""
from __future__ import annotations

import json
import time

import pytest

from aether.core import stop as stop_ctl
from aether.core.metrics import MetricsCollector
from aether.core.policy import Policy, PolicyConfig
from sidecar import instant_api, run_store, server, session_store
from sidecar.instant_api import InstantRunner
from sidecar.rate_limit import get_limiter
from sidecar.server import RunState, _run_registry

from tests.unit.test_instant_runner import FakeAudit, FakeRegistry


class NoAgent(Exception):
    pass


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch, tmp_path) -> FakeRegistry:
    fake = FakeRegistry()
    runner = InstantRunner(
        registry=fake, policy=Policy(PolicyConfig()), ctx=object(), audit=FakeAudit(),
        metrics=MetricsCollector.get(), front_bundle=lambda: "com.apple.Safari",
        front_app=lambda: "Safari", pointer=lambda: (1, 2),
        busy=instant_api._hooks.busy, clear_stop=instant_api._hooks.clear_stop)
    monkeypatch.setattr(instant_api, "runner", lambda: runner)

    def no_agent(*_a, **_kw):  # noqa: ANN202
        raise NoAgent("an agent was built")

    monkeypatch.setattr(server, "Agent", no_agent)
    persisted: list[tuple] = []
    monkeypatch.setattr(run_store, "append", lambda *a, **kw: persisted.append((a, kw)))
    fake.persisted = persisted
    _run_registry._runs.clear()
    _run_registry._order.clear()
    server._unfinished_runs.clear()
    get_limiter().reset("run")
    yield fake
    get_limiter().reset("run")
    _run_registry._runs.clear()
    _run_registry._order.clear()
    server._unfinished_runs.clear()


def events(resp) -> list[dict]:  # noqa: ANN001
    return [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")]


def test_run_instant_emits_run_start_hud_done_and_builds_no_agent(
        sidecar_client, registry: FakeRegistry) -> None:
    resp = sidecar_client.post("/run", json={"goal": "scroll down"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    start, hud, done = events(resp)
    run_id = start["run_id"]
    assert start == {"type": "run_start", "run_id": run_id, "goal": "scroll down",
                     "instant": True, "label": "Scrolled down"}
    assert hud == {"type": "hud", "step": "Scrolled down", "last_action": "Scrolled down"}
    assert done == {"type": "done", "run_id": run_id, "result": "", "instant": True,
                    "label": "Scrolled down"}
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


def test_an_instant_command_starts_no_conversation(
        sidecar_client, registry: FakeRegistry, monkeypatch) -> None:
    def fail(*_a, **_kw):  # noqa: ANN202
        raise AssertionError("the session store was used")

    for name in ("exists", "create_session", "ensure_session", "add_turn"):
        monkeypatch.setattr(session_store, name, fail)
    resp = sidecar_client.post("/run", json={"goal": "scroll down", "session_id": "s1"})
    assert all("session_id" not in e for e in events(resp))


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
