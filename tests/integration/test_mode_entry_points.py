"""The mode holds at every way in that does not go through the agent loop: instant commands,
/mcp, direct skill replay and the fleet endpoints. And the ways that start an agent run carry the
mode into it: Live, the realtime voice bridge and orchestrated replay."""
from __future__ import annotations

import copy
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from aether.core import fast_router, mode
from aether.core import stop as stop_ctl
from aether.core.config import Config
from aether.core.metrics import MetricsCollector
from aether.core.orchestrator import Agent
from aether.core.policy import Policy, PolicyConfig
from aether.core.router import RouteDecision, RouteTier
from aether.fleet.manager import SessionManager
from aether.memory.skills import SkillStore
from aether.tools import registry as registry_mod
from aether.tools.registry import (BACKSTOP, AgentContext, Registry, build_default_registry,
                                   mode_of)
from sidecar import confirmation, instant_api, live_api, mcp_server, run_store, server
from sidecar.instant_api import InstantRunner
from sidecar.mode_api import MODE_409
from sidecar.server import _run_registry

from tests.integration.test_fleet_api import client as fleet  # noqa: F401 (a fixture)
from tests.integration.test_instant_api import NoAgent, no_agent  # noqa: F401 (a fixture)
from tests.integration.test_live_api import until, world  # noqa: F401 (world is a fixture)
from tests.unit.test_early_executor import DONE, Reply, StreamingClient, click
from tests.unit.test_instant_runner import FakeAudit

ACTING = ("background", "drive")
NOT_ACTING = ("dry_run", "guide")
GOAL = "tidy up this window"
WOULD = "ok\n\nAether would:\n1. click(element_index=1)"


# ---- helpers ------------------------------------------------------------------------------

class Tools:
    """A real registry, backstop included, whose handlers only note the call and the mode they
    ran in. Not a ``Registry`` itself: the guard on the instant runner wants a fake."""

    def __init__(self) -> None:
        self.ran: list[tuple[str, str]] = []
        self.after = lambda: None
        self.registry = Registry()
        self.registry.settle_sleep = lambda _s: None
        real = build_default_registry()
        for name in ("scroll", "open_app", "click", "type_text", "screenshot", "set_volume"):
            def handler(_args: dict, ctx: Any, name: str = name) -> str:
                self.ran.append((name, mode_of(ctx)))
                self.after()
                return f"did {name}"
            self.registry.register(replace(real.get(name), handler=handler))

    def __getattr__(self, name: str) -> Any:
        return getattr(self.registry, name)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Iterator[None]:  # noqa: ANN001
    """Nothing here writes to the data dir, and no run is left over."""
    monkeypatch.setenv("AETHER_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(run_store, "append", lambda *_a, **_kw: None)
    monkeypatch.setattr(run_store, "non_terminal", lambda: [])

    def clear() -> None:
        _run_registry._runs.clear()
        _run_registry._order.clear()
        server._unfinished_runs.clear()

    clear()
    yield
    clear()


@pytest.fixture
def tools() -> Tools:
    return Tools()


def body_409(in_mode: str) -> dict:
    """The whole body of a refusal. The app reads the sentence from there
    (OrchestratorClient.errorMessage)."""
    return {"ok": False, "status_code": 409,
            "error": {"code": "http_409", "message": MODE_409.format(label=mode.LABELS[in_mode])}}


# ---- instant commands ---------------------------------------------------------------------

@pytest.fixture
def instant(tools: Tools, use_instant_runner, monkeypatch) -> InstantRunner:  # noqa: ANN001
    """The sidecar's runner on tools that do nothing, with Safari in front."""
    monkeypatch.setattr(fast_router, "installed_apps", lambda: {"safari": "Safari"})
    runner = InstantRunner(
        registry=tools, policy=Policy(PolicyConfig()), ctx=AgentContext(), audit=FakeAudit(),
        metrics=MetricsCollector.get(), front_bundle=lambda: "com.apple.Safari",
        front_app=lambda: "Safari", pointer=lambda: (1, 2),
        busy=instant_api._hooks.busy, clear_stop=instant_api._hooks.clear_stop)
    use_instant_runner(runner)
    return runner


@pytest.mark.parametrize("in_mode", NOT_ACTING)
@pytest.mark.parametrize("text", ["scroll down", "open Safari", "volume 30"])
def test_instant_runner_declines_in_dry_run_and_guide(
        sidecar_client, no_agent, instant, tools, in_mode, text) -> None:  # noqa: ANN001, F811
    mode.store(in_mode)
    stop_ctl.trigger("test")
    assert instant.try_run(text) is None
    assert tools.ran == [] and instant._audit.records == []
    assert stop_ctl.is_set()
    stop_ctl.reset()
    with pytest.raises(NoAgent):     # the model path took it
        sidecar_client.post("/run", json={"goal": text, "local_only": True, "stream": False})
    assert tools.ran == [] and instant._audit.records == []


@pytest.mark.parametrize("in_mode", mode.MODES)
def test_instant_runner_answers_questions_in_every_mode(instant, tools, in_mode) -> None:  # noqa: ANN001
    mode.store(in_mode)
    assert instant.try_run("what app is this?").result == "This is Safari."
    assert tools.ran == []


def test_instant_command_acts_at_once_in_background(instant, tools) -> None:  # noqa: ANN001
    mode.store("background")
    assert instant.try_run("scroll down").label == "Scrolled down"
    assert tools.ran == [("scroll", "drive")]


def test_instant_runner_reads_the_mode_for_each_command(instant, tools) -> None:  # noqa: ANN001
    """Its context lives on, and must not carry the mode of an earlier command."""
    for stored, ran in (("drive", True), ("dry_run", False), ("background", True),
                        ("guide", False)):
        mode.store(stored)
        tools.ran.clear()
        assert (instant.try_run("scroll down") is not None) is ran
        assert tools.ran == ([("scroll", "drive")] if ran else [])


def test_a_switch_to_guide_ends_a_command_that_is_under_way(instant, tools) -> None:  # noqa: ANN001
    tools.after = lambda: mode.store("guide")
    ran = instant.try_run("scroll down 3 pages")
    assert ran.partial and ran.label == "Scrolled down 1 page of 3"
    assert tools.ran == [("scroll", "drive")]


# ---- /mcp ---------------------------------------------------------------------------------

@pytest.fixture
def mcp(sidecar_client, tools: Tools, monkeypatch):  # noqa: ANN001, ANN201
    """``call(tool, args)`` over HTTP. ``call.audit`` has the audit records."""
    cfg = {"mcp_server": {"enabled": True,
                          "expose_tools": ["click", "type_text", "screenshot"]}}
    audit = FakeAudit()
    monkeypatch.setattr(mcp_server, "load_config", lambda *_a, **_kw: cfg)
    monkeypatch.setattr(mcp_server, "_registry", lambda: tools)
    monkeypatch.setattr(mcp_server, "_ctx", AgentContext())
    monkeypatch.setattr(mcp_server.AuditLog, "get", lambda **_kw: audit)

    def call(tool: str, args: dict) -> tuple[str, bool]:
        resp = sidecar_client.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": args}})
        result = resp.json()["result"]
        return result["content"][0]["text"], result["isError"]

    call.audit = audit
    return call


@pytest.mark.parametrize("in_mode", NOT_ACTING)
def test_mcp_refuses_an_acting_tool_in_guide(mcp, tools, in_mode) -> None:  # noqa: ANN001
    mode.store(in_mode)
    refused = BACKSTOP.format(label=mode.LABELS[in_mode])
    assert mcp("click", {"element_index": 1}) == (refused, True)
    assert mcp("type_text", {"text": "my secret"}) == (refused, True)
    assert tools.ran == []
    assert mcp.audit.records == [
        ("mcp_tool_call", {"tool": name, "summary": refused, "extra": {"refused": True}})
        for name in ("click", "type_text")]     # and nothing of what was to be typed
    assert mcp("screenshot", {}) == ("did screenshot", False)
    assert tools.ran == [("screenshot", in_mode)]
    assert "extra" not in mcp.audit.records[-1][1]


# ---- skill replay -------------------------------------------------------------------------

@pytest.fixture
def skills(tools: Tools, monkeypatch, tmp_path):  # noqa: ANN001, ANN201
    """A learned skill with one click, and careful mode, so that a replay asks first."""
    class Skills:
        opened = 0
        asked: list[str] = []

    path = tmp_path / "skills.db"
    store = SkillStore(path)
    Skills.id = store.distill_from_trace(GOAL, [
        {"tool": "click", "args": {"element_index": 1}}, {"tool": "finish", "args": {}}])
    store.close()

    def open_store() -> SkillStore:
        Skills.opened += 1
        return SkillStore(path)

    async def ask(desc: str, **_kw: object) -> bool:
        Skills.asked.append(desc)
        return True

    monkeypatch.setattr(server, "_skill_store", open_store)
    monkeypatch.setattr(confirmation, "request_confirmation", ask)
    monkeypatch.setattr(registry_mod, "DEFAULT_REGISTRY", tools)
    monkeypatch.setattr(server, "load_config", lambda *_a, **_kw: Config(
        raw={"agent": {"careful": True}}))
    return Skills


@pytest.mark.parametrize("in_mode", NOT_ACTING)
def test_direct_skill_replay_is_409_in_dry_run(
        sidecar_client, skills, tools, in_mode) -> None:  # noqa: ANN001
    mode.store(in_mode)
    resp = sidecar_client.post(f"/skills/{skills.id}/replay", json={"via_orchestrator": False})
    assert resp.status_code == 409
    assert resp.json() == body_409(in_mode)
    assert skills.opened == 0 and skills.asked == [] and tools.ran == []


def test_a_switch_while_a_replay_asks_keeps_the_step_from_running(
        sidecar_client, skills, tools, monkeypatch) -> None:  # noqa: ANN001
    async def ask(_desc: str, **_kw: object) -> bool:
        mode.store("guide")
        return True

    monkeypatch.setattr(confirmation, "request_confirmation", ask)
    body = sidecar_client.post(f"/skills/{skills.id}/replay",
                               json={"via_orchestrator": False}).json()
    assert (body["success"], body["error"]) == (False, BACKSTOP.format(label="Guide"))
    assert tools.ran == []


# ---- the fleet ----------------------------------------------------------------------------

@pytest.mark.parametrize("in_mode", NOT_ACTING)
def test_fleet_spawn_and_send_are_409_in_guide(fleet, in_mode) -> None:  # noqa: ANN001, F811
    c, workspace = fleet
    job = {"agent_type": "claude", "prompt": "fix tests", "workspace": workspace}
    sid = c.post("/fleet/spawn", json=job).json()["session_id"]
    mode.store(in_mode)
    for path, body in (("/fleet/spawn", job), (f"/fleet/{sid}/send", {"text": "carry on"}),
                       ("/fleet/nope/send", {"text": "carry on"})):
        resp = c.post(path, json=body)
        assert (resp.status_code, resp.json()) == (409, body_409(in_mode))
    assert len(SessionManager.get().list()) == 1

    # Looking and stopping work in every mode.
    assert len(c.get("/fleet").json()["sessions"]) == 1
    assert c.get(f"/fleet/{sid}").json()["state"] == "running"
    output = c.get(f"/fleet/{sid}/output").json()["events"]
    assert not any("carry on" in event["content"] for event in output)
    assert c.post(f"/fleet/{sid}/stop").json()["state"] == "stopped"
    assert c.post("/fleet/stop_all").status_code == 200


# ---- what starts an agent run -------------------------------------------------------------

@pytest.fixture
def agents(monkeypatch, minimal_config) -> list[Agent]:  # noqa: ANN001
    """The agents the sidecar builds. Each is a real one that clicks once and finishes, with a
    dispatch that only notes the call in ``agent.dispatched``."""
    built: list[Agent] = []
    real = server.Agent
    minimal_config.raw["agent"].update({"early_actions": False, "verify_screenshots": "off"})
    minimal_config.raw["beta"] = {"realtime_voice": True}
    minimal_config.raw["voice"]["mode"] = "realtime"

    def build(cfg: Config, **kwargs: object) -> Agent:
        agent = real(cfg, **kwargs)
        agent.dispatched = []

        def dispatch(name: str, *_a: object, **_kw: object) -> str:
            agent.dispatched.append(name)
            return f"did {name}"

        model = StreamingClient(Reply(click(1)), Reply(DONE))
        monkeypatch.setattr(agent.registry, "dispatch", dispatch)
        agent.world.refresh = lambda force=False: {}
        agent.world.verify = lambda expected, observation: True
        agent.router.route = lambda *_a, **_kw: RouteDecision(
            tier=RouteTier.CLOUD_FRONTIER, reason="test")
        agent.router.pick_client = lambda _decision: model
        built.append(agent)
        return agent

    monkeypatch.setattr(server, "Agent", build)
    monkeypatch.setattr(server, "load_config", lambda *_a, **_kw: copy.deepcopy(minimal_config))
    return built


def assert_ran_in(in_mode: str, agents: list[Agent], result: str) -> None:
    (agent,) = agents
    assert (agent.mode, agent.ctx.mode) == (in_mode, in_mode)
    assert agent.dispatched == (["click"] if in_mode in ACTING else [])
    assert result == (WOULD if in_mode == "dry_run" else "ok")


@pytest.mark.parametrize("in_mode", mode.MODES)
def test_live_task_runs_in_the_stored_mode(world, agents, instant, tools, in_mode) -> None:  # noqa: ANN001, F811
    live_api.configure(start_task=server._start_live_task, stop_all=server._stop_for_live,
                       clear_stop=server._clear_stop)
    mode.store(in_mode)
    # In Dry-run also what is an instant command otherwise.
    goal = "scroll down" if in_mode == "dry_run" else GOAL
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        said = world.run(world.brains[0].sink.on_tool_call, "do_task", {"goal": goal})
        assert "started" in said
        until(lambda: world.calls("add_context"))
        ((told, _),) = world.calls("add_context")
    (state,) = _run_registry._runs.values()
    assert state.run_id.startswith("live-") and state.goal == goal
    assert_ran_in(in_mode, agents, state.result)
    assert state.result in told
    assert tools.ran == []


@pytest.mark.parametrize("in_mode", mode.MODES)
def test_realtime_task_runs_in_the_stored_mode(
        sidecar_client, agents, monkeypatch, in_mode) -> None:  # noqa: ANN001
    from aether.voice import realtime

    class Session(realtime.RealtimeSession):
        """No connection: the model calls ``do_task`` with whatever the user types."""

        async def connect(self, ws: object = None) -> None:
            pass

        async def close(self) -> None:
            pass

        async def send_text(self, text: str) -> None:
            for handler in self._event_handlers:
                handler({"type": "task", "result": await self.task_fn(text)})

    monkeypatch.setattr(realtime, "RealtimeSession", Session)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    mode.store(in_mode)
    with sidecar_client.websocket_connect("/voice/realtime") as ws:
        assert ws.receive_json()["type"] == "session.ready"
        ws.send_json({"type": "input_text", "text": GOAL})
        said = ws.receive_json()
        ws.send_json({"type": "close"})
    assert said["type"] == "task"
    assert_ran_in(in_mode, agents, said["result"])


@pytest.mark.parametrize("in_mode", mode.MODES)
def test_orchestrated_skill_replay_runs_in_the_stored_mode(
        sidecar_client, skills, agents, tools, in_mode) -> None:  # noqa: ANN001
    mode.store(in_mode)
    resp = sidecar_client.post(f"/skills/{skills.id}/replay", json={"goal_override": GOAL})
    assert resp.status_code == 200
    assert_ran_in(in_mode, agents, resp.json()["result"])
    assert skills.asked == [] and tools.ran == []


# ---- and in the acting modes --------------------------------------------------------------

@pytest.mark.parametrize("in_mode", ACTING)
def test_all_entry_points_act_in_drive(
        instant, mcp, skills, fleet, tools, in_mode) -> None:  # noqa: ANN001, F811
    """As before there was a mode. Live and realtime have it in their own tests above."""
    c, workspace = fleet
    mode.store(in_mode)
    assert instant.try_run("scroll down").tools == ["scroll"]
    assert mcp("click", {"element_index": 1}) == ("did click", False)
    assert mcp.audit.records == [("mcp_tool_call", {
        "tool": "click", "tool_args": {"element_index": 1}, "summary": "did click"})]
    replayed = c.post(f"/skills/{skills.id}/replay", json={"via_orchestrator": False}).json()
    assert replayed["success"] and replayed["observations"] == ["did click"]
    assert len(skills.asked) == 1
    assert tools.ran == [("scroll", "drive"), ("click", in_mode), ("click", in_mode)]
    spawned = c.post("/fleet/spawn", json={
        "agent_type": "claude", "prompt": "fix tests", "workspace": workspace})
    assert spawned.status_code == 200
    sent = c.post(f"/fleet/{spawned.json()['session_id']}/send", json={"text": "carry on"})
    assert sent.json()["delivered"] is True
