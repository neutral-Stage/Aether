"""``start_guide``: in Guide mode a task becomes a guide session, which then goes on without the
run that started it."""
from __future__ import annotations

import asyncio

import pytest

from aether.core import orchestrator, stop as stop_ctl
from aether.core.llm import LLMResponse
from aether.core.orchestrator import Agent
from aether.tools.registry import AgentContext, build_default_registry
from sidecar import mcp_server
from sidecar.guide_api import GuideError

from .test_early_executor import (  # noqa: F401 (mac and make_agent are fixtures)
    DONE, Reply, StreamingClient, drive, mac, make_agent)
from .test_mode_gate import execute, gated  # noqa: F401 (gated is a fixture)

REFUSED = "ERROR: start_guide only works inside a Guide mode task."
START = ("start_guide", {"goal": "add  a printer"})
NO_KEY = "Guide mode needs a cloud model key (see configs/router.yaml)."


class Guides:
    """What the sidecar sets as the hook: each start gives the next of ``answers``."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers) or [{"guide_id": "g1", "total": 3}]
        self.goals: list[str] = []

    async def __call__(self, goal: str, **_kw: object) -> dict:
        self.goals.append(goal)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def with_hook(agent: Agent, *answers: object) -> Guides:
    agent.start_guide_async = guides = Guides(*answers)
    return guides


class ToolsClient:
    """Answers at once, and keeps the names of the tools it was offered."""

    backend = "fake"

    def step(self, system, messages, tools, **_kw) -> LLMResponse:  # noqa: ANN001, ANN003
        self.system, self.offered = system, {t["name"] for t in tools}
        return LLMResponse(text="Here is how.", tool_calls=[], raw_content=[],
                           stop_reason="end_turn", backend="fake")


# ---- where it is offered ------------------------------------------------------------------

@pytest.mark.parametrize("in_mode", ["guide", "dry_run", "background", "drive"])
def test_start_guide_is_offered_only_in_guide_mode(gated, in_mode) -> None:  # noqa: ANN001, F811
    agent, client = gated(in_mode), ToolsClient()
    with_hook(agent)
    drive(agent, client)
    assert ("start_guide" in client.offered) == (in_mode == "guide")
    assert {"point_at", "ask_user", "finish"} <= client.offered
    assert (orchestrator.GUIDE_NOTE in client.system) == (in_mode == "guide")


def test_no_hook_no_tool(gated) -> None:  # noqa: ANN001, F811
    """The command line."""
    agent, client = gated("guide"), ToolsClient()
    drive(agent, client)
    assert "start_guide" not in client.offered and "point_at" in client.offered
    assert "Mode: Guide. You may not act. Answer, or point with point_at." in client.system
    assert "start_guide" not in client.system
    out = execute(gated("guide"), *START)
    assert (out.content, out.failed, out.finished) == (REFUSED, True, False)


def test_the_registered_tool() -> None:
    spec = build_default_registry().get("start_guide")
    assert spec.impact == "read" and spec.json_schema["properties"]["goal"]["type"] == "string"
    assert spec.handler({"goal": "x"}, AgentContext()) == REFUSED
    assert "start_guide" not in mcp_server.DEFAULT_EXPOSE_TOOLS


@pytest.mark.parametrize("in_mode", ["dry_run", "background", "drive"])
def test_start_guide_outside_guide_mode_is_refused(gated, mac, in_mode) -> None:  # noqa: ANN001, F811
    agent = gated(in_mode)
    guides = with_hook(agent)
    out = execute(agent, *START)
    assert (out.content, out.failed, out.finished) == (REFUSED, True, False)
    assert guides.goals == [] and mac.ran == []


# ---- what it does -------------------------------------------------------------------------

@pytest.mark.parametrize("early", [False, True])
def test_start_guide_ends_the_run_with_the_step_count(gated, mac, early) -> None:  # noqa: ANN001, F811
    agent, client = gated("guide", early_actions=early), StreamingClient(Reply(START))
    guides = with_hook(agent)
    assert drive(agent, client) == "Guiding you: 3 steps."
    assert guides.goals == ["add a printer"]
    assert len(client.requests) == 1 and mac.ran == []
    assert agent.said == ["Guiding you: 3 steps."]


def test_a_finish_in_the_same_reply_does_not_hide_the_step_count(gated) -> None:  # noqa: ANN001, F811
    agent = gated("guide")
    with_hook(agent)
    assert drive(agent, StreamingClient(Reply(START, DONE))) == "Guiding you: 3 steps."


@pytest.mark.parametrize("early", [False, True])
def test_a_second_start_guide_starts_nothing(gated, monkeypatch, early) -> None:  # noqa: ANN001, F811
    agent, outcomes = gated("guide", early_actions=early), []
    guides, real = with_hook(agent, {"total": 3}, {"total": 9}), agent._start_guide

    async def noted(args: dict, *, step: int):  # noqa: ANN202
        outcomes.append(await real(args, step=step))
        return outcomes[-1]

    monkeypatch.setattr(agent, "_start_guide", noted)
    again = ("start_guide", {"goal": "something else"})
    assert drive(agent, StreamingClient(Reply(START, again))) == "Guiding you: 3 steps."
    assert guides.goals == ["add a printer"]
    assert [o.finished for o in outcomes] == [True, False]
    assert outcomes[1].content == "A guide is already running. Nothing new was started."
    # The next run is another one.
    assert drive(agent, StreamingClient(Reply(again))) == "Guiding you: 9 steps."


@pytest.mark.parametrize("problem, detail", [
    (GuideError(400, NO_KEY), NO_KEY), (RuntimeError("it broke"), "it broke")])
def test_start_guide_failure_lets_the_run_continue(gated, problem, detail) -> None:  # noqa: ANN001, F811
    agent = gated("guide")
    guides = with_hook(agent, problem, {"total": 2})
    client = StreamingClient(Reply(START), Reply(START))
    assert drive(agent, client) == "Guiding you: 2 steps."      # it may try again
    assert client.results(1) == [f"ERROR: could not start the guide: {detail}"]
    assert len(guides.goals) == 2


@pytest.mark.parametrize("args", [{}, {"goal": ""}, {"goal": " \n"}, {"goal": None}])
def test_start_guide_needs_a_goal(gated, args) -> None:  # noqa: ANN001, F811
    agent = gated("guide")
    guides = with_hook(agent)
    out = execute(agent, "start_guide", args)
    assert (out.content, out.failed) == ("ERROR: start_guide needs a goal.", True)
    assert guides.goals == []


@pytest.mark.parametrize("total, said", [
    (1, "Guiding you: 1 step."), (2, "Guiding you: 2 steps.")])
def test_one_step_is_not_steps(gated, total, said) -> None:  # noqa: ANN001, F811
    agent = gated("guide")
    with_hook(agent, {"total": total})
    assert drive(agent, StreamingClient(Reply(START))) == said


@pytest.mark.parametrize("early", [False, True])
def test_a_stop_just_as_the_guide_has_started_ends_the_run_as_stopped(gated, early) -> None:  # noqa: ANN001, F811
    agent = gated("guide", early_actions=early)

    async def hook(_goal: str, **_kw: object) -> dict:
        stop_ctl.set_flag()
        return {"total": 3}

    agent.start_guide_async = hook
    try:
        assert drive(agent, StreamingClient(Reply(START))) == "Stopped by user."
        assert agent.world.status == "stopped"
    finally:
        stop_ctl.reset()


@pytest.mark.parametrize("ends", ["stop", "cancel"])
def test_a_run_that_ends_while_the_guide_is_planned_starts_none(gated, ends) -> None:  # noqa: ANN001, F811
    agent, seen = gated("guide"), []

    async def scenario() -> str:
        planning = asyncio.Event()

        async def hook(_goal: str, **_kw: object) -> dict:
            planning.set()
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                seen.append("cancelled")
                raise
            seen.append("started")
            return {"total": 1}

        agent.start_guide_async = hook
        agent.router.pick_client = lambda decision: StreamingClient(Reply(START))
        run = asyncio.create_task(agent.run_async("do it", run_id="t"))
        await asyncio.wait_for(planning.wait(), 5)
        if ends == "stop":
            stop_ctl.set_flag()
        else:
            run.cancel()
        try:
            return await asyncio.wait_for(run, 2)
        except asyncio.CancelledError:
            return "cancelled"
        finally:
            await asyncio.sleep(0)

    try:
        assert asyncio.run(scenario()) == {"stop": "Stopped by user.", "cancel": "cancelled"}[ends]
    finally:
        stop_ctl.reset()
    assert seen == ["cancelled"]
