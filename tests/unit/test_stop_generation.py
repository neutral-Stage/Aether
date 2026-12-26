"""A run that a STOP hit stays stopped, even when the STOP flag is lifted before it notices."""
from __future__ import annotations

import asyncio

import pytest

from aether.core import fast_router
from aether.core import stop as stop_ctl
from aether.core.config import Config
from aether.core.orchestrator import Agent

from . import test_orchestrator_selfcorrect as selfcorrect

ScriptedClient = selfcorrect.ScriptedClient
agent = selfcorrect.agent     # a fixture

CLICK = ("click", {"element_index": 1})
DONE = ("finish", {"message": "ok"})


def drive(agent: Agent, monkeypatch, client: ScriptedClient, dispatch, *, goal="click OK",
          **kwargs) -> str:
    monkeypatch.setattr(agent.router, "pick_client", lambda decision: client)
    monkeypatch.setattr(agent.world, "verify", lambda expected, observation: True)
    monkeypatch.setattr(agent.registry, "dispatch", dispatch)
    return asyncio.run(agent.run_async(goal, run_id="t", **kwargs))


def stop_and_lift() -> None:
    """A STOP whose flag is gone again before the run looks at it."""
    stop_ctl.trigger("test")
    stop_ctl.reset()


def test_every_stop_is_a_new_generation() -> None:
    first = stop_ctl.generation()
    assert stop_ctl.set_flag() and stop_ctl.generation() == first + 1
    assert not stop_ctl.set_flag()     # on already, but runs that began since then are hit too
    stop_ctl.trigger("again")
    assert stop_ctl.generation() == first + 3
    stop_ctl.reset()
    assert stop_ctl.generation() == first + 3


@pytest.mark.parametrize("script", [
    [[CLICK, CLICK], [DONE]],     # the next call of the same step
    [[CLICK], [CLICK], [DONE]],     # the next step
    [[("batch_actions", {"actions": [
        {"tool": "click", "args": {"element_index": 1}}] * 2})], [DONE]],
])
def test_run_hit_by_a_stop_runs_no_other_tool_once_the_flag_is_lifted(
        agent, monkeypatch, script) -> None:
    ran: list[str] = []

    def hang(name, args, ctx) -> str:
        ran.append(name)
        stop_and_lift()
        return f"did {name}"
    client = ScriptedClient(script)
    assert drive(agent, monkeypatch, client, hang) == "Stopped by user."
    assert ran == ["click"] and len(client.calls) == 1
    assert agent.world.status == "stopped" and not stop_ctl.is_set()


def test_yes_to_a_confirmation_from_before_the_stop_runs_nothing(agent, monkeypatch) -> None:
    async def confirm(_text: str) -> bool:
        stop_and_lift()
        return True
    agent.confirm_async = confirm
    agent.policy.config.careful = True
    ran: list[str] = []
    client = ScriptedClient([[CLICK], [DONE]])
    assert drive(agent, monkeypatch, client, lambda n, a, c: ran.append(n) or "did") \
        == "Stopped by user."
    assert not ran


@pytest.mark.parametrize("goal", ["click OK", "open safari"])     # by the model, by the fast route
def test_tool_that_waited_for_a_thread_through_the_stop_does_not_run(
        agent, monkeypatch, goal) -> None:
    monkeypatch.setattr(fast_router, "installed_apps", lambda: {"safari": "Safari"})
    ran: list[str] = []
    stops: list[str] = []
    to_thread = asyncio.to_thread

    async def late(fn, *args, **kwargs):
        if "dispatch" in getattr(fn, "__name__", "") and not stops:
            stops.append(args[0])
            stop_and_lift()
        return await to_thread(fn, *args, **kwargs)
    monkeypatch.setattr(asyncio, "to_thread", late)
    client = ScriptedClient([[CLICK], [DONE]])
    assert drive(agent, monkeypatch, client, lambda n, a, c: ran.append(n) or "did", goal=goal) \
        == "Stopped by user."
    assert stops == ["click" if goal == "click OK" else "open_app"] and not ran


def test_stop_during_the_model_call_of_a_run_is_not_forgotten(agent, monkeypatch) -> None:
    class Slow(ScriptedClient):
        def step(self, *args, **kwargs):
            stop_and_lift()
            return super().step(*args, **kwargs)
    ran: list[str] = []
    assert drive(agent, monkeypatch, Slow([[CLICK]]), lambda n, a, c: ran.append(n) or "did") \
        == "Stopped by user."
    assert not ran


@pytest.mark.parametrize("reset_stop", [True, False])
def test_run_started_after_the_stop_is_unaffected(agent, monkeypatch, reset_stop) -> None:
    ran: list[str] = []

    def dispatch(name, args, ctx) -> str:
        ran.append(name)
        return f"did {name}"
    stop_and_lift()
    for _ in range(2):     # the CLI uses one agent for run after run
        client = ScriptedClient([[CLICK], [CLICK], [DONE]])
        assert drive(agent, monkeypatch, client, dispatch, reset_stop=reset_stop) == "ok"
        stop_and_lift()
    assert ran == ["click"] * 4


def test_stop_hits_the_run_that_was_alive_and_not_the_one_after_it(
        minimal_config: Config, agent, monkeypatch) -> None:
    """Two agents at once, as when Aether gave up on a hung run and started another."""
    later = Agent(minimal_config, hud=None)
    for name in ("refresh", "verify"):
        monkeypatch.setattr(later.world, name, lambda *a, **k: True)
    monkeypatch.setattr(later, "say", lambda text: None)
    monkeypatch.setattr(later.router, "route", agent.router.route)
    monkeypatch.setattr(later.router, "pick_client", lambda d: ScriptedClient([[DONE]]))
    finals: list[str] = []

    def hang(name, args, ctx) -> str:
        stop_ctl.trigger("test")
        finals.append(asyncio.run(later.run_async("click OK", run_id="later")))
        return "did it at last"
    assert drive(agent, monkeypatch, ScriptedClient([[CLICK], [CLICK]]), hang) == "Stopped by user."
    assert finals == ["ok"]
