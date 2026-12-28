"""GET and PUT /mode, the mode event, and the stop when the new mode does not act."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Iterator

import pytest

from aether.core import mode
from aether.core import stop as stop_ctl
from aether.core.config import Config
from sidecar import confirmation, mode_api, run_store, server
from sidecar.server import RunState, _run_registry


class FakeAudit:
    def __init__(self) -> None:
        self.records: list[tuple[str, dict]] = []

    def record(self, event_type: str, **kwargs: object) -> None:
        self.records.append((event_type, kwargs))


@pytest.fixture(autouse=True)
def audit(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAudit]:
    """Nothing here writes to the data dir, and no run is left over."""
    fake = FakeAudit()
    monkeypatch.setattr(server, "_audit", lambda: fake)
    monkeypatch.setattr(run_store, "append", lambda *_a, **_kw: None)
    monkeypatch.setattr(run_store, "non_terminal", lambda: [])

    def clear() -> None:
        _run_registry._runs.clear()
        _run_registry._order.clear()
        server._unfinished_runs.clear()
        server._event_subscribers.clear()
        server._events_only_subscribers.clear()

    clear()
    yield fake
    clear()


@pytest.fixture
def queues() -> tuple[asyncio.Queue, asyncio.Queue]:
    """One listener like a run's stream, and one like GET /events."""
    run_stream: asyncio.Queue = asyncio.Queue()
    events_only: asyncio.Queue = asyncio.Queue()
    server._event_subscribers.append(run_stream)
    server._events_only_subscribers.append(events_only)
    return run_stream, events_only


@pytest.fixture
def stops(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    real = server._stop_everything

    async def spy(reason: str, run_id: str | None = None) -> list[str]:
        seen.append(reason)
        return await real(reason, run_id)

    monkeypatch.setattr(server, "_stop_everything", spy)
    return seen


def drain(queue: asyncio.Queue) -> list[dict]:
    return [queue.get_nowait() for _ in range(queue.qsize())]


def running(run_id: str = "r1") -> RunState:
    state = RunState(run_id=run_id, goal="do it")
    _run_registry.register(state)
    return state


def test_get_mode_reports_the_default(sidecar_client) -> None:  # noqa: ANN001
    assert sidecar_client.get("/mode").json() == {
        "mode": "drive", "modes": list(mode.MODES), "default": "drive"}
    mode.store("guide")
    assert sidecar_client.get("/mode").json()["mode"] == "guide"


@pytest.mark.parametrize("raw,expected", [
    ({"agent": {"mode": "background"}}, "background"), ({"agent": {"mode": "turbo"}}, "dry_run")])
def test_startup_reads_the_configured_default(
        monkeypatch: pytest.MonkeyPatch, raw: dict, expected: str) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.delenv("AETHER_SIDECAR_TOKEN", raising=False)
    monkeypatch.setattr(server, "load_config", lambda *_a, **_kw: Config(
        raw=raw, anthropic_api_key=None, openai_api_key=None, api_keys={}))
    with TestClient(server.app) as client:
        body = client.get("/mode").json()
    assert (body["mode"], body["default"]) == (expected, expected)


def test_a_config_that_cannot_be_read_at_startup_means_dry_run(
        monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_a: object, **_kw: object) -> None:
        raise ValueError("bad yaml")

    monkeypatch.setattr(server, "load_config", broken)
    server._set_default_mode()
    assert mode.current() == "dry_run"


def test_the_mode_endpoints_need_the_token(
        sidecar_client, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("AETHER_SIDECAR_TOKEN", "secret")
    assert sidecar_client.get("/mode").status_code == 401
    assert sidecar_client.put("/mode", json={"mode": "guide"}).status_code == 401
    assert mode.current() == "drive"


def test_put_mode_stores_audits_and_sends_an_event(
        sidecar_client, audit: FakeAudit, queues) -> None:  # noqa: ANN001
    run_stream, events_only = queues
    resp = sidecar_client.put("/mode", json={"mode": "background", "source": "menu"})
    assert resp.status_code == 200
    assert resp.json() == {"mode": "background", "changed": True, "allowed": True,
                           "reply": "Background mode. I'll work without taking your pointer."}
    assert mode.current() == "background"
    assert audit.records == [
        ("mode_change", {"extra": {"old": "drive", "new": "background", "source": "menu"}})]
    assert drain(events_only) == [{"type": "mode", "mode": "background", "source": "menu"}]
    assert drain(run_stream) == []


def test_the_source_is_api_when_not_given(sidecar_client, audit: FakeAudit) -> None:  # noqa: ANN001
    assert sidecar_client.put("/mode", json={"mode": "guide"}).status_code == 200
    assert audit.records[0][1]["extra"]["source"] == "api"


@pytest.mark.parametrize("source", ["voice", "auto"])
@pytest.mark.parametrize("new", ["background", "drive"])
def test_put_mode_refuses_voice_and_auto_for_acting_modes(
        sidecar_client, audit: FakeAudit, queues, source: str, new: str) -> None:  # noqa: ANN001
    mode.store("guide")
    resp = sidecar_client.put("/mode", json={"mode": new, "source": source})
    assert resp.status_code == 403
    # The app reads the sentence from there (OrchestratorClient.errorMessage).
    assert resp.json() == {"ok": False, "status_code": 403,
                           "error": {"code": "http_403", "message": mode.refused(new)}}
    assert mode.current() == "guide"
    assert audit.records == [] and drain(queues[1]) == []


@pytest.mark.parametrize("source", ["voice", "auto"])
@pytest.mark.parametrize("now", mode.MODES)
def test_the_mode_in_effect_is_never_refused(
        sidecar_client, audit: FakeAudit, queues, stops: list[str], source: str,
        now: str) -> None:  # noqa: ANN001
    mode.store(now)
    running()
    resp = sidecar_client.put("/mode", json={"mode": now, "source": source})
    assert resp.status_code == 200
    assert resp.json() == {"mode": now, "changed": False, "allowed": True,
                           "reply": mode.reply(now)}
    assert mode.current() == now
    assert audit.records == [] and drain(queues[1]) == [] and stops == []


@pytest.mark.parametrize("body", [
    {"mode": "turbo"}, {"mode": "Drive"}, {"mode": "guide", "source": "telepathy"},
    {"mode": "turbo", "source": "voice"}])
def test_put_unknown_mode_or_source_is_400(
        sidecar_client, audit: FakeAudit, body: dict) -> None:  # noqa: ANN001
    assert sidecar_client.put("/mode", json=body).status_code == 400
    assert mode.current() == "drive" and audit.records == []


@pytest.mark.parametrize("new", ["guide", "dry_run"])
def test_switch_to_guide_stops_tasks_and_lifts_stop(
        sidecar_client, stops: list[str], new: str) -> None:  # noqa: ANN001
    state = running()
    server._unfinished_runs.add("r1")
    seen: dict = {}

    async def send(_event: dict) -> None:
        pass

    async def fake_run() -> None:
        seen["approved"] = await confirmation.request_confirmation(
            "Do it", run_id="r1", broadcaster=send)
        seen["stopped"] = stop_ctl.is_set()
        server._unfinished_runs.discard("r1")

    task = sidecar_client.portal.start_task_soon(fake_run)
    deadline = time.monotonic() + 5
    while not confirmation.pending_count() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert confirmation.pending_count() == 1

    assert sidecar_client.put("/mode", json={"mode": new, "source": "voice"}).status_code == 200
    task.result(timeout=5)
    assert stops == ["live"]
    assert seen == {"approved": False, "stopped": True}
    assert state.status == "stopped"
    assert not stop_ctl.is_set()


def test_a_run_still_winding_down_keeps_its_stop(
        sidecar_client, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    """The flag stays up while the run needs it, and is lifted once the run has returned."""
    monkeypatch.setattr(server, "STOP_FINISH_SECONDS", 0.1)
    state = running()
    release = threading.Event()

    @server._tracks_unfinished
    async def slow_run(_run_id: str) -> None:
        while not release.is_set():
            await asyncio.sleep(0.01)

    task = sidecar_client.portal.start_task_soon(slow_run, "r1")
    try:
        deadline = time.monotonic() + 5
        while "r1" not in server._unfinished_runs and time.monotonic() < deadline:
            time.sleep(0.01)
        assert sidecar_client.put("/mode", json={"mode": "guide"}).status_code == 200
        assert state.status == "stopped" and stop_ctl.is_set()
    finally:
        release.set()
    task.result(timeout=5)
    assert not stop_ctl.is_set()


@pytest.mark.parametrize("new,expected_stops", [
    ("guide", ["live"]), ("dry_run", ["live"]), ("background", [])])
def test_a_mode_that_cannot_be_stored_still_stops_the_tasks(
        sidecar_client, monkeypatch: pytest.MonkeyPatch, audit: FakeAudit, queues,
        stops: list[str], new: str, expected_stops: list[str]) -> None:  # noqa: ANN001
    def broken(_mode: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(mode, "store", broken)
    running()
    with pytest.raises(OSError, match="disk full"):
        sidecar_client.put("/mode", json={"mode": new})
    assert stops == expected_stops
    assert mode.current() == "drive"
    assert drain(queues[1]) == [] and audit.records == []


def test_a_switch_with_nothing_running_leaves_stop_alone(
        sidecar_client, stops: list[str]) -> None:  # noqa: ANN001
    stop_ctl.set_flag()
    assert sidecar_client.put("/mode", json={"mode": "guide"}).status_code == 200
    assert stops == [] and stop_ctl.is_set()


def test_switch_between_acting_modes_stops_nothing(
        sidecar_client, stops: list[str]) -> None:  # noqa: ANN001
    state = running()
    for new in ("background", "drive"):
        assert sidecar_client.put("/mode", json={"mode": new}).json()["changed"] is True
    assert stops == [] and state.status == "running" and not stop_ctl.is_set()


def test_unchanged_mode_sends_nothing(
        sidecar_client, audit: FakeAudit, queues, stops: list[str]) -> None:  # noqa: ANN001
    mode.store("guide")
    running()
    resp = sidecar_client.put("/mode", json={"mode": "guide", "source": "voice"})
    assert resp.json() == {"mode": "guide", "changed": False, "allowed": True,
                           "reply": "Guide mode. I'll point, you click."}
    assert audit.records == [] and drain(queues[1]) == [] and stops == []


def test_an_audit_that_fails_does_not_keep_the_tasks_running(
        sidecar_client, monkeypatch: pytest.MonkeyPatch, stops: list[str]) -> None:  # noqa: ANN001
    def broken() -> None:
        raise OSError("disk full")

    monkeypatch.setattr(server, "_audit", broken)
    running()
    assert sidecar_client.put("/mode", json={"mode": "guide"}).status_code == 200
    assert stops == ["live"]


def test_change_mode_applies_the_rule_for_other_callers(audit: FakeAudit) -> None:
    mode.store("dry_run")
    out = asyncio.run(mode_api.change_mode("drive", "auto"))
    assert out == {"mode": "dry_run", "changed": False, "allowed": False,
                   "reply": mode.refused("drive")}
    for new, source in (("turbo", "menu"), ("guide", "telepathy")):
        with pytest.raises(ValueError):
            asyncio.run(mode_api.change_mode(new, source))
    assert mode.current() == "dry_run" and audit.records == []


def test_the_events_stream_gets_events_only_sends() -> None:
    async def scenario() -> None:
        stream = server._events_stream()
        for _ in range(2):      # the mode and the companion's last event
            await stream.__anext__()
        first = asyncio.ensure_future(stream.__anext__())
        await asyncio.sleep(0)
        assert len(server._events_only_subscribers) == 1
        assert server._events_only_subscribers == server._event_subscribers
        await server._send_events_only({"type": "mode", "mode": "guide"})
        chunk = await asyncio.wait_for(first, 2)
        assert json.loads(chunk[5:]) == {"type": "mode", "mode": "guide"}
        await stream.aclose()
        assert server._events_only_subscribers == [] and server._event_subscribers == []

    asyncio.run(scenario())


@pytest.mark.parametrize("send", ["_broadcast", "_send_events_only"])
def test_a_full_queue_is_dropped_from_both_lists(send: str) -> None:
    """Else one kind of event would go on arriving while the other is lost for good."""
    async def scenario() -> None:
        full: asyncio.Queue = asyncio.Queue(maxsize=1)
        full.put_nowait({})
        server._event_subscribers.append(full)
        server._events_only_subscribers.append(full)
        await getattr(server, send)({"type": "x"})
        assert server._event_subscribers == [] and server._events_only_subscribers == []

    asyncio.run(scenario())
