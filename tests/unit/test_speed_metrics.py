"""The numbers that show how quick a task feels: what is recorded, when, and where it shows."""
from __future__ import annotations

import asyncio
import time

from aether.core import fast_router
from aether.core.llm import LLMResponse
from aether.core.metrics import MetricsCollector
from aether.core.router import RouteDecision, RouteTier

from . import test_orchestrator_selfcorrect as selfcorrect

ScriptedClient = selfcorrect.ScriptedClient
agent = selfcorrect.agent     # a fixture

CLICK = ("click", {"element_index": 1})
DONE = ("finish", {"message": "ok"})
SPEED_HISTOGRAMS = ("first_action_ms", "instant_ms", "agent_init_ms", "model_first_token_ms",
                    "model_total_ms")
SPEED_COUNTERS = ("early_actions", "stable_prompt_steps")


def speed() -> dict:
    return MetricsCollector.get().snapshot()["speed"]


def drive(agent, monkeypatch, client, *, goal="click OK", dispatch=None) -> str:
    monkeypatch.setattr(agent.router, "pick_client", lambda decision: client)
    monkeypatch.setattr(agent.world, "verify", lambda expected, observation: True)
    monkeypatch.setattr(agent.registry, "dispatch", dispatch or (lambda n, a, c: f"did {n}"))
    return asyncio.run(agent.run_async(goal, run_id="t"))


# ---- first_action_ms ------------------------------------------------------------------

def test_first_action_ms_recorded_once_per_run(agent, monkeypatch) -> None:
    ran_at: list[float] = []

    def dispatch(name, args, ctx) -> str:
        ran_at.append(time.perf_counter())
        time.sleep(0.03)
        return f"did {name}"
    started = time.perf_counter()
    drive(agent, monkeypatch, ScriptedClient([[CLICK, CLICK], [CLICK], [DONE]]),
          dispatch=dispatch)
    assert len(ran_at) == 3
    row = speed()["first_action_ms"]
    assert row["count"] == 1
    # taken as the first tool was entered, not after it (30 ms) or at a later one
    until_first = (ran_at[0] - started) * 1000
    assert until_first - 20 < row["p50"] <= until_first + 0.1


def test_first_action_ms_is_recorded_again_for_the_next_run(agent, monkeypatch) -> None:
    for _ in range(2):     # the CLI reuses one agent
        drive(agent, monkeypatch, ScriptedClient([[CLICK], [DONE]]))
    assert speed()["first_action_ms"]["count"] == 2


def test_first_action_ms_counts_the_fast_route(agent, monkeypatch) -> None:
    monkeypatch.setattr(fast_router, "installed_apps", lambda: {"safari": "Safari"})
    client = ScriptedClient([])
    drive(agent, monkeypatch, client, goal="open safari")
    assert not client.calls
    assert speed()["first_action_ms"]["count"] == 1


def test_first_action_ms_is_not_recorded_without_a_tool(agent, monkeypatch) -> None:
    drive(agent, monkeypatch, ScriptedClient([[DONE]]))
    assert speed()["first_action_ms"]["count"] == 0


# ---- model timings --------------------------------------------------------------------

class SlowStreamClient:
    """Streams one word after ``before`` seconds and ends ``after`` seconds later."""

    def __init__(self, before: float, after: float) -> None:
        self.before, self.after = before, after
        self.listeners: list = []

    def step(self, system, messages, tools, *, abort_event=None, on_token=None):  # noqa: ANN001
        self.listeners.append(on_token)
        time.sleep(self.before)
        if on_token is not None:
            on_token("Hello there.")
        time.sleep(self.after)
        return LLMResponse(text="Hello there.", tool_calls=[], raw_content=[],
                           stop_reason="end_turn", backend="fake")


def test_model_timings_recorded(agent, monkeypatch) -> None:
    events: list[dict] = []
    agent.emit = events.append
    drive(agent, monkeypatch, SlowStreamClient(0.03, 0.08))
    first, total = speed()["model_first_token_ms"], speed()["model_total_ms"]
    assert first["count"] == total["count"] == 1
    assert first["p50"] >= 25
    assert total["p50"] - first["p50"] >= 70     # taken at the token, not at the end
    assert [e["text"] for e in events if e["type"] == "token"] == ["Hello there."]


def test_without_a_listener_only_the_total_is_timed(agent, monkeypatch) -> None:
    client = SlowStreamClient(0.0, 0.0)
    drive(agent, monkeypatch, client)
    assert client.listeners == [None]     # measuring does not turn streaming on
    assert speed()["model_total_ms"]["count"] == 1
    assert speed()["model_first_token_ms"]["count"] == 0


def test_a_reply_without_text_counts_the_whole_call_as_the_first_token(
        agent, monkeypatch) -> None:
    agent.emit = lambda event: None
    drive(agent, monkeypatch, ScriptedClient([[DONE]]))
    assert speed()["model_first_token_ms"]["p50"] == speed()["model_total_ms"]["p50"]
    assert speed()["model_first_token_ms"]["count"] == 1


def test_a_fallback_to_the_cloud_times_one_call(agent, monkeypatch) -> None:
    called: list[str] = []

    class DeadLocalClient:
        def step(self, system, messages, tools, *, abort_event=None):  # noqa: ANN001
            called.append("local")
            raise RuntimeError("local model is not running")

    class CloudClient(ScriptedClient):
        def step(self, *args, **kwargs):  # noqa: ANN002, ANN003
            called.append("cloud")
            return super().step(*args, **kwargs)

    tiers = iter([RouteTier.LOCAL_FAST, RouteTier.CLOUD_FRONTIER])
    monkeypatch.setattr(agent.router, "route", lambda *a, **kw: RouteDecision(
        tier=next(tiers), reason="test"))
    clients = {RouteTier.LOCAL_FAST: DeadLocalClient(),
               RouteTier.CLOUD_FRONTIER: CloudClient([[DONE]])}
    monkeypatch.setattr(agent.router, "pick_client", lambda decision: clients[decision.tier])
    asyncio.run(agent.run_async("click OK", run_id="t"))
    assert called == ["local", "cloud"]
    assert speed()["model_total_ms"]["count"] == 1     # the call that failed is not a sample


# ---- agent_init_ms --------------------------------------------------------------------

def test_agent_init_ms_recorded(monkeypatch) -> None:
    from sidecar import server

    class FakeWorld:
        status = "idle"

        def snapshot(self) -> dict:
            return {}

        def set_screen_stream(self, summary: str) -> None:     # left by an earlier test
            pass

    class FakeAgent:
        def __init__(self, cfg, hud=None) -> None:  # noqa: ANN001
            time.sleep(0.03)
            self.cfg, self.world = cfg, FakeWorld()

        async def run_async(self, goal, **kwargs) -> str:  # noqa: ANN001, ANN003
            return "done"

    monkeypatch.setattr(server, "Agent", FakeAgent)
    monkeypatch.setattr(server, "patch_agent_for_sidecar", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_persist_run", lambda state: None)
    monkeypatch.setattr(server, "_run_registry", type(server._run_registry)())  # noqa: SLF001

    async def scenario() -> None:
        await server._run_agent_task(  # noqa: SLF001
            "speed-init", "do it", careful=False, local_only=False, narrate=False,
            max_steps=None, event_queue=asyncio.Queue(), loop=asyncio.get_running_loop())
    asyncio.run(scenario())
    row = speed()["agent_init_ms"]
    assert row["count"] == 1 and row["p50"] >= 25


# ---- where it shows -------------------------------------------------------------------

def test_snapshot_has_a_speed_section() -> None:
    empty = speed()
    assert set(empty) == {*SPEED_HISTOGRAMS, *SPEED_COUNTERS}
    assert all(row == {"count": 0, "p50": None, "p95": None} for row in empty.values())

    metrics = MetricsCollector.get()
    for ms in range(1, 101):
        metrics.observe("instant_ms", float(ms))
    metrics.inc("early_actions", 3)
    assert speed()["instant_ms"] == {"count": 100, "p50": 51.0, "p95": 96.0}
    assert speed()["early_actions"] == {"count": 3, "p50": None, "p95": None}
    # reading the section must not create histograms or counters
    assert set(metrics.snapshot()["histograms"]) == {"instant_ms"}


def test_dashboard_shows_speed(sidecar_client) -> None:  # noqa: ANN001
    MetricsCollector.get().observe("first_action_ms", 1234.0)
    page = sidecar_client.get("/dashboard").text
    section = page.split("<h2>Speed</h2>", 1)[1].split("<h2>", 1)[0]
    for name in (*SPEED_HISTOGRAMS, *SPEED_COUNTERS):
        assert f"<td>{name}</td>" in section
    assert "<td>first_action_ms</td><td>1</td><td>1234.0</td>" in section
    assert "None" not in section


def test_metrics_endpoint_carries_speed(sidecar_client) -> None:  # noqa: ANN001
    MetricsCollector.get().observe("first_action_ms", 5.0)
    assert sidecar_client.get("/metrics").json()["speed"]["first_action_ms"]["count"] == 1
