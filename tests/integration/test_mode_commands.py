"""The mode, changed by a goal sent to POST /run or by words in Live. Only typing can raise it."""
from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from aether.core import mode
from aether.core.config import Config
from sidecar import live_api, mode_api, questions, run_store, server, session_store
from sidecar.rate_limit import get_limiter
from sidecar.server import RunState, _run_registry

from tests.integration.test_instant_api import events, no_agent  # noqa: F401
from tests.integration.test_live_api import until, world  # noqa: F401


@pytest.fixture(autouse=True)
def audit(monkeypatch: pytest.MonkeyPatch, no_agent) -> Iterator[list[dict]]:  # noqa: ANN001, F811
    """No agent can be built. Returns what the mode changes leave in the audit log."""
    records: list[dict] = []

    class FakeAudit:
        def record(self, event: str, *, extra: dict) -> None:
            assert event == "mode_change"
            records.append(extra)

    def unused(*_a, **_kw) -> None:
        raise AssertionError("the session store was used")

    monkeypatch.setattr(server, "_audit", FakeAudit)
    monkeypatch.setattr(run_store, "append", lambda *_a, **_kw: None)
    for name in ("exists", "create_session", "ensure_session", "add_turn"):
        monkeypatch.setattr(session_store, name, unused)
    yield records
    server._event_subscribers.clear()
    server._events_only_subscribers.clear()


def run(client, goal: str, **body):  # noqa: ANN001, ANN202
    resp = client.post("/run", json={"goal": goal, **body})
    assert resp.status_code == 200, resp.text
    return resp


def result(client, goal: str, **body) -> str:  # noqa: ANN001
    return run(client, goal, stream=False, **body).json()["result"]


def test_run_with_a_mode_command_changes_the_mode_and_starts_no_agent(
        sidecar_client, audit) -> None:  # noqa: ANN001
    resp = run(sidecar_client, "Switch to guide mode.")
    assert resp.headers["content-type"].startswith("text/event-stream")
    start, done = events(resp)
    run_id = start["run_id"]
    assert run_id and start == {
        "type": "run_start", "run_id": run_id, "goal": "Switch to guide mode.", "mode": "guide",
        "instant": True, "label": "Guide"}
    assert done == {"type": "done", "run_id": run_id, "result": mode.reply("guide"),
                    "instant": True, "label": "Guide",
                    "mode": "guide", "allowed": True, "changed": True}
    assert mode.current() == "guide"

    body = run(sidecar_client, "dry run mode", stream=False).json()
    assert body == {"run_id": body["run_id"], "session_id": None, "status": "idle",
                    "result": mode.reply("dry_run"), "error": None,
                    "mode": "dry_run", "allowed": True, "changed": True}
    assert mode.current() == "dry_run" and _run_registry.active() == []
    assert [(r["new"], r["source"]) for r in audit] == [("guide", "typed"), ("dry_run", "typed")]


def test_mode_command_works_while_a_run_is_active(sidecar_client) -> None:  # noqa: ANN001
    state = RunState(run_id="r1", goal="do it")
    _run_registry.register(state)
    its_stream: asyncio.Queue = asyncio.Queue()
    server._event_subscribers.append(its_stream)

    assert events(run(sidecar_client, "background mode"))[-1]["label"] == "Background"
    assert state.status == "running"
    assert its_stream.empty()     # a "done" there would end the stream of the other run

    assert [e["type"] for e in events(run(sidecar_client, "guide mode"))] == ["run_start", "done"]
    assert state.status == "stopped" and mode.current() == "guide"
    assert [its_stream.get_nowait()["type"] for _ in range(its_stream.qsize())] == ["stopped"]


@pytest.mark.parametrize("new", ["drive", "background"])
@pytest.mark.parametrize("stream", [True, False])
def test_spoken_origin_cannot_raise(sidecar_client, audit, new, stream) -> None:  # noqa: ANN001
    mode.store("guide")
    resp = run(sidecar_client, f"{new} mode", origin="spoken", stream=stream)
    if stream:
        start, done = events(resp)
        assert done["result"] == mode.refused(new)
        assert (start["mode"], start["label"], done["label"]) == ("guide", "Guide", "Guide")
    else:
        done = resp.json()
        assert done["result"] == mode.refused(new)
    assert (done["mode"], done["allowed"], done["changed"]) == ("guide", False, False)
    assert mode.current() == "guide" and audit == []


def test_the_mode_in_effect_is_not_refused_when_spoken(sidecar_client, audit) -> None:  # noqa: ANN001
    done = events(run(sidecar_client, "drive mode", origin="spoken"))[-1]
    assert done["result"] == mode.reply("drive")
    assert (done["mode"], done["allowed"], done["changed"]) == ("drive", True, False)
    assert mode.current() == "drive" and audit == []


def test_auto_origin_cannot_raise(sidecar_client, audit) -> None:  # noqa: ANN001
    mode.store("dry_run")
    for new in ("drive", "background"):
        assert result(sidecar_client, f"{new} mode", origin="auto") == mode.refused(new)
    assert mode.current() == "dry_run" and audit == []


@pytest.mark.parametrize("origin, source", [("spoken", "voice"), ("auto", "auto")])
def test_every_origin_can_lower(sidecar_client, audit, origin, source) -> None:  # noqa: ANN001
    assert result(sidecar_client, "guide mode", origin=origin) == mode.reply("guide")
    assert audit == [{"old": "drive", "new": "guide", "source": source}]


@pytest.mark.parametrize("body", [{}, {"origin": "typed"}])
def test_typed_origin_can_raise(sidecar_client, audit, body) -> None:  # noqa: ANN001
    mode.store("guide")
    assert result(sidecar_client, "drive mode", **body) == mode.reply("drive")
    assert mode.current() == "drive"
    assert audit == [{"old": "guide", "new": "drive", "source": "typed"}]


def test_mode_command_is_seen_with_careful_and_with_fast_router_off(
        sidecar_client, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(server, "load_config", lambda *_a, **_kw: Config(
        raw={"agent": {"fast_router": False}}, anthropic_api_key=None, openai_api_key=None,
        api_keys={}))     # no model key either

    def limited(*_a, **_kw):  # noqa: ANN202
        raise AssertionError("a mode command counts against no limit")

    monkeypatch.setattr(get_limiter(), "allow", limited)
    assert result(sidecar_client, "guide mode", careful=True) == mode.reply("guide")
    # Nor is the conversation looked up.
    assert result(sidecar_client, "drive mode", session_id="gone") == mode.reply("drive")


def test_unknown_origin_is_422(sidecar_client) -> None:  # noqa: ANN001
    for origin in ("menu", "api", "voice", "", None):
        resp = sidecar_client.post("/run", json={"goal": "guide mode", "origin": origin})
        assert resp.status_code == 422
    assert mode.current() == "drive"


def test_a_mode_command_needs_the_token(sidecar_client, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("AETHER_SIDECAR_TOKEN", "secret")
    assert sidecar_client.post("/run", json={"goal": "guide mode"}).status_code == 401
    assert mode.current() == "drive"


# ---- Live ------------------------------------------------------------------------------------

def test_wake_words_over_the_socket_cannot_raise_and_typed_words_can(
        world, audit) -> None:  # noqa: ANN001, F811
    mode.store("guide")
    world.consent()
    with world.connect() as ws:
        world.start(ws, source="wake", text="drive mode")
        until(lambda: world.calls("respond"))
        assert mode.current() == "guide" and audit == []
        assert "not allowed by voice" in world.calls("respond")[0][1]
        ws.send_json({"type": "input_text", "text": "drive mode"})
        until(lambda: len(world.calls("respond")) == 2)
        assert mode.current() == "drive"
        assert audit == [{"old": "guide", "new": "drive", "source": "typed"}]
        assert live_api._active.session.deps.set_mode is mode_api.change_mode


def test_drive_mode_said_in_drive_is_not_refused(world, audit) -> None:  # noqa: ANN001, F811
    world.consent()
    with world.connect() as ws:
        world.start(ws, source="wake", text="drive mode")
        until(lambda: world.calls("respond"))
        assert "already in Drive mode" in world.calls("respond")[0][1]
        assert mode.current() == "drive" and audit == []


def test_guide_mode_closes_an_open_question_instead_of_answering_it(world) -> None:  # noqa: ANN001, F811
    """With the real switch and its stop, and a question that a Live task asks."""
    world.consent()

    async def send(_event: dict) -> None:
        pass

    with world.connect() as ws:
        world.start(ws)
        live_api._active.session.run_ids.add("live-q")
        _run_registry.register(RunState(run_id="live-q", goal="do it"))
        server._unfinished_runs.add("live-q")

        async def ask() -> str | None:
            try:
                return await questions.request_answer("Which?", run_id="live-q", broadcaster=send)
            finally:
                server._unfinished_runs.discard("live-q")

        asked = world.client.portal.start_task_soon(ask)
        until(questions.pending_count)
        ws.send_json({"type": "input_text", "text": "guide mode"})
        assert asked.result(timeout=5) is None     # not the words
        until(lambda: mode.current() == "guide")
        assert _run_registry.get("live-q").status == "stopped"
