"""POST /guide and what the agent calls share one function, and the endpoint answers as it did
when it was all one body."""
from __future__ import annotations

import asyncio
import copy
import functools
import threading
from collections.abc import Callable, Iterator
from types import SimpleNamespace

import pytest

from aether.core import mode
from aether.core import stop as stop_ctl
from aether.core.config import Config
from aether.core.orchestrator import Agent, CallOutcome
from aether.core.router import RouteDecision, RouteTier
from aether.guide.plan import GuideStep
from aether.guide.session import GuideSession
from sidecar import guide_api, mode_api, run_store, server
from sidecar.server import RunState, _run_registry

from tests.unit.test_early_executor import Reply, StreamingClient

STEP = GuideStep("Click Add", target="Add")
REAL_RUN = GuideSession.run
NO_KEY = "Guide mode needs a cloud model key (see configs/router.yaml)."
NO_STEPS = "Couldn't work out the steps for that. Try asking Aether to do it."


@pytest.fixture(autouse=True)
def guides(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """A planner, a click watcher and an audit log that are not real. ``run`` lasts until the
    guide is told to stop."""
    made = SimpleNamespace(steps=[STEP], planned=[], audited=[])

    def plan_steps(goal: str, client: object, **kw: str) -> list[GuideStep]:
        made.planned.append((goal, client, kw))
        if isinstance(made.steps, Exception):
            raise made.steps
        return made.steps

    async def run(self: GuideSession) -> str:
        self.status = "running"
        while await self._commands.get() != "stop":
            pass
        self.status = "stopped"
        return self.status

    monkeypatch.setattr(Config, "has_cloud_llm", lambda self: True)
    monkeypatch.setattr(guide_api.talk_api, "_client", lambda cfg: "client")
    monkeypatch.setattr(guide_api, "_screen_summary", lambda redact: ("screen", "notes"))
    monkeypatch.setattr(guide_api.plan, "plan_steps", plan_steps)
    monkeypatch.setattr(guide_api.ClickWatcher, "start", lambda self: False)
    monkeypatch.setattr(GuideSession, "run", run)
    monkeypatch.setattr(guide_api.AuditLog, "get", classmethod(lambda cls, **kw: SimpleNamespace(
        record=lambda event, **kw: made.audited.append((event, kw)))))
    guide_api._GUIDES.clear()
    guide_api._TASKS.clear()
    yield made
    guide_api._GUIDES.clear()
    guide_api._TASKS.clear()


# (goal, what the planner gives, whether there is a key) -> (status, detail)
FAILURES = [
    ("  ", [STEP], True, 400, "goal is required"),
    ("fold a crane", [STEP], False, 400, NO_KEY),
    ("fold a crane", [], True, 422, NO_STEPS),
    ("fold a crane", RuntimeError("no such model"), True, 502,
     "Could not plan the guide: no such model"),
]


def test_endpoint_behaves_as_before(sidecar_client, guides, monkeypatch) -> None:  # noqa: ANN001
    resp = sidecar_client.post("/guide", json={"goal": "show me how  to rename a playlist"})
    body = resp.json()
    first = body.pop("guide_id")
    assert resp.status_code == 200
    assert body.pop("status") in ("ready", "running")     # its task may have begun
    assert body == {"goal": "rename a playlist", "index": 0, "total": 1,
                    "steps": [STEP.as_dict()], "click_detection": False, "source": "model"}
    assert guides.planned == [
        ("rename a playlist", "client", {"screen_summary": "screen", "pack_hint": "notes"})]
    assert guides.audited == [
        ("guide_start", {"summary": "rename a playlist", "extra": {"steps": 1}})]

    # A written guide needs no model. The guide before it ends.
    monkeypatch.setattr(Config, "has_cloud_llm", lambda self: False)
    body = sidecar_client.post("/guide", json={"goal": "how do I add a printer"}).json()
    assert (body["source"], body["total"], len(guides.planned)) == ("recipe", 4, 1)
    assert sidecar_client.get(f"/guide/{first}").json()["status"] == "stopped"

    for goal, steps, key, status, detail in FAILURES:
        guides.steps = steps
        monkeypatch.setattr(Config, "has_cloud_llm", lambda self, key=key: key)
        resp = sidecar_client.post("/guide", json={"goal": goal})
        assert (resp.status_code, resp.json()) == (status, {
            "ok": False, "status_code": status,
            "error": {"code": f"http_{status}", "message": detail}})
    assert len(guides.audited) == 2 and len(guide_api._GUIDES) == 2


@pytest.mark.parametrize("goal, steps, key, status, detail", FAILURES)
def test_begin_guide_says_why_it_failed(
        guides, monkeypatch, goal, steps, key, status, detail) -> None:  # noqa: ANN001
    guides.steps = steps
    monkeypatch.setattr(Config, "has_cloud_llm", lambda self: key)
    with pytest.raises(guide_api.GuideError) as failed:
        asyncio.run(guide_api.begin_guide(goal))
    assert (failed.value.status, failed.value.detail, str(failed.value)) == (
        status, detail, detail)
    assert guide_api._GUIDES == {} and guides.audited == []


# ---- a guide and STOP ---------------------------------------------------------------------

class NeverDone:
    """A detector for a step that the user does not do."""

    def __init__(self, _step: GuideStep) -> None:
        pass

    def snapshot(self) -> None:
        return None

    def done(self, *_a: object, **_kw: object) -> bool:
        return False


@pytest.fixture
def real_sessions(guides, monkeypatch) -> list[dict]:  # noqa: ANN001
    """Guide sessions run for real, on a screen with nothing on it. Gives their events."""
    events: list[dict] = []

    async def broadcast(event: dict) -> None:
        events.append(event)

    monkeypatch.setattr(GuideSession, "run", REAL_RUN)
    monkeypatch.setattr(guide_api, "GuideSession", functools.partial(
        GuideSession, detector_factory=NeverDone, resolve=lambda _step: None, poll=0.01))
    monkeypatch.setattr(guide_api, "_broadcast", broadcast)
    return events


@pytest.fixture
def runs(monkeypatch) -> Iterator[None]:  # noqa: ANN001
    """No run is left over, and nothing is written to the data dir."""
    monkeypatch.setattr(run_store, "append", lambda *_a, **_kw: None)
    monkeypatch.setattr(server, "_audit", lambda: SimpleNamespace(record=lambda *_a, **_kw: None))

    def clear() -> None:
        _run_registry._runs.clear()
        _run_registry._order.clear()
        server._unfinished_runs.clear()
        stop_ctl.reset()

    clear()
    monkeypatch.setattr(server, "_clear_stop_when_finished", False)
    yield
    clear()


def test_guide_starts_right_after_a_switch(real_sessions, runs, monkeypatch) -> None:  # noqa: ANN001
    """The run that the switch stopped is still winding down, so its STOP is still on."""
    monkeypatch.setattr(server, "STOP_FINISH_SECONDS", 0.05)

    async def scenario() -> None:
        release = asyncio.Event()
        state = RunState(run_id="r1", goal="do it")
        _run_registry.register(state)

        @server._tracks_unfinished
        async def slow_run(_run_id: str) -> None:
            await release.wait()

        old_run = asyncio.create_task(slow_run("r1"))
        await asyncio.sleep(0)
        await mode_api.change_mode("guide", "menu")
        assert state.status == "stopped" and stop_ctl.is_set()

        guide = guide_api._GUIDES[(await guide_api.begin_guide("rename a playlist"))["guide_id"]]
        running = guide_api._TASKS[guide.id]
        await asyncio.sleep(0.1)
        assert stop_ctl.is_set() and guide.status == "running"
        release.set()
        await old_run
        assert not stop_ctl.is_set()
        await asyncio.sleep(0.05)
        assert guide.status == "running"
        assert [e["type"] for e in real_sessions] == ["guide_step"]

        # A STOP that comes now is meant for it, even when it is lifted at once.
        stop_ctl.set_flag()
        stop_ctl.reset()
        assert await asyncio.wait_for(running, 2) == "stopped"
        assert real_sessions[-1]["type"] == "guide_done"

    asyncio.run(scenario())


def test_a_stop_while_the_steps_are_planned_ends_the_guide(
        real_sessions, runs, monkeypatch) -> None:  # noqa: ANN001
    def planning(*_a: object, **_kw: object) -> list[GuideStep]:
        stop_ctl.set_flag()
        return [STEP]

    monkeypatch.setattr(guide_api.plan, "plan_steps", planning)

    async def scenario() -> None:
        guide_id = (await guide_api.begin_guide("rename a playlist"))["guide_id"]
        assert await asyncio.wait_for(guide_api._TASKS[guide_id], 2) == "stopped"
        assert [e["type"] for e in real_sessions] == ["guide_done"]     # nothing was shown

    asyncio.run(scenario())


def test_a_start_that_is_cancelled_leaves_no_click_watcher(guides, monkeypatch) -> None:  # noqa: ANN001
    seen: list[str] = []
    starting, go_on = threading.Event(), threading.Event()

    def start(_self: object) -> bool:
        starting.set()
        assert go_on.wait(5)
        seen.append("started")
        return True

    monkeypatch.setattr(guide_api.ClickWatcher, "start", start)
    monkeypatch.setattr(guide_api.ClickWatcher, "stop", lambda _self: seen.append("stopped"))

    async def scenario() -> None:
        task = asyncio.create_task(guide_api.begin_guide("rename a playlist"))
        assert await asyncio.to_thread(starting.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        go_on.set()
        for _ in range(200):
            if "stopped" in seen:
                break
            await asyncio.sleep(0.01)

    asyncio.run(scenario())
    assert seen == ["started", "stopped"] and guide_api._GUIDES == {}


# ---- one at a time ------------------------------------------------------------------------

def test_two_starts_at_once_leave_one_guide(real_sessions, runs, monkeypatch) -> None:  # noqa: ANN001
    """The second is under way before the first, whose steps take longer to plan, is stored."""
    planning, go_on = threading.Event(), threading.Event()

    def plan_steps(goal: str, *_a: object, **_kw: object) -> list[GuideStep]:
        if goal == "slow":
            planning.set()
            assert go_on.wait(5)
        return [STEP]

    monkeypatch.setattr(guide_api.plan, "plan_steps", plan_steps)

    async def scenario() -> dict[str, str]:
        slow = asyncio.create_task(guide_api.begin_guide("slow"))
        assert await asyncio.to_thread(planning.wait, 5)
        await guide_api.begin_guide("quick")
        go_on.set()
        await slow
        await asyncio.sleep(0.1)
        return {g.goal: g.status for g in guide_api._GUIDES.values()}

    assert asyncio.run(scenario()) == {"quick": "stopped", "slow": "running"}


def test_a_guide_that_has_not_begun_can_be_stopped(real_sessions, runs) -> None:  # noqa: ANN001
    """Two starts can end in the same turn of the loop, before the first guide's task runs."""
    async def scenario() -> str:
        guide = guide_api._GUIDES[(await guide_api.begin_guide("one"))["guide_id"]]
        assert guide.status == "ready"
        guide.control("stop")
        await asyncio.wait({guide_api._TASKS[guide.id]}, timeout=0.5)
        return guide.status

    assert asyncio.run(scenario()) == "stopped"


# ---- from a task --------------------------------------------------------------------------

@pytest.fixture
def guide_run(real_sessions, runs, monkeypatch, minimal_config) -> Callable:  # noqa: ANN001
    """Runs a task in Guide mode whose model starts a guide at once. ``before`` is called just
    before the agent starts it. Gives the run."""
    for module in (server, guide_api):
        monkeypatch.setattr(module, "load_config",
                            lambda *_a, **_kw: copy.deepcopy(minimal_config))
    real = server.Agent
    mode.store("guide")

    async def run(before: Callable[[], object] = lambda: None) -> RunState:
        def build(cfg: Config, **kw: object) -> Agent:
            agent = real(cfg, **kw)
            agent.world.refresh = lambda force=False: {}
            agent.router.route = lambda *_a, **_kw: RouteDecision(
                tier=RouteTier.CLOUD_FRONTIER, reason="test")
            client = StreamingClient(Reply(("start_guide", {"goal": "rename a playlist"})))
            agent.router.pick_client = lambda _decision: client
            start_guide = agent._start_guide

            async def noted(args: dict, *, step: int) -> CallOutcome:
                before()
                return await start_guide(args, step=step)

            agent._start_guide = noted
            return agent

        monkeypatch.setattr(server, "Agent", build)
        await server._run_agent_task(
            "r1", "rename a playlist", careful=False, local_only=False, narrate=False,
            max_steps=None, event_queue=asyncio.Queue(), loop=asyncio.get_running_loop())
        return _run_registry.get("r1")

    return run


def test_a_task_in_guide_mode_starts_a_guide_that_outlives_it(guide_run) -> None:  # noqa: ANN001
    async def scenario() -> None:
        assert (await guide_run()).result == "Guiding you: 1 step."
        (guide,) = guide_api._GUIDES.values()
        await asyncio.sleep(0.05)
        assert guide.status == "running" and guide.goal == "rename a playlist"
        guide.control("stop")
        assert await asyncio.wait_for(guide_api._TASKS[guide.id], 2) == "stopped"

    asyncio.run(scenario())


def test_a_stop_pressed_as_the_agent_starts_a_guide_ends_it(guide_run) -> None:  # noqa: ANN001
    """It comes after the agent's last look at STOP and before begin_guide begins."""
    async def scenario() -> None:
        state = await guide_run(
            lambda: asyncio.get_running_loop().call_soon(stop_ctl.set_flag))
        await asyncio.sleep(0.1)
        assert [g.status for g in guide_api._GUIDES.values()] in ([], ["stopped"])
        assert (state.result, state.status) == ("Stopped by user.", "stopped")

    asyncio.run(scenario())
