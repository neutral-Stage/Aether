"""Tool calls that start while the model is still writing: at most once, in order, and nothing
that would not have run without it."""
from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from collections.abc import Callable

import pytest

from aether.core import stop as stop_ctl
from aether.core.batch_stream import BatchItems
from aether.core.early import EarlyExecutor
from aether.core.llm import INVALID_ARGS_KEY, LLMResponse
from aether.core.metrics import MetricsCollector
from aether.core.orchestrator import (CUT_OFF_NOTE, NOT_RUN, REPEATED_ID, Agent,
                                      CallOutcome)
from aether.core.router import RouteDecision, RouteTier

from .test_bench_speed import load_script
from .test_orchestrator_selfcorrect import _assert_valid_conversation

WAIT = 5.0      # only ever reached when a test fails
QUIET = 0.08    # long enough for a call that wrongly starts to show up


def click(n: int) -> tuple[str, dict]:
    return ("click", {"element_index": n})


def item(n: int, tool: str = "press_key") -> dict:
    return {"tool": tool, "args": {"key": str(n)}}


def batch(*items) -> tuple[str, dict]:  # noqa: ANN002
    return ("batch_actions", {"actions": list(items)})


DONE = ("finish", {"message": "ok"})


class Reply:
    """What the model writes in one turn: tool calls, and what happens after each hand-over.

    ``streamed`` gives, by call position, the argument text to stream when it differs from the
    final input (a repaired or a broken batch); such a call is left to the reply. ``after`` runs on the client's thread once
    everything of that call was handed over."""

    def __init__(self, *calls: tuple[str, dict], text: str = "",
                 streamed: dict[int, str] | None = None,
                 after: dict[int, Callable[[], object]] | None = None,
                 fail: Exception | None = None, final: list[dict] | None = None) -> None:
        self.calls, self.text = list(calls), text
        self.streamed, self.after = streamed or {}, after or {}
        self.fail, self.final = fail, final


class StreamingClient:
    """Hands over calls and batch items as a real client does, then returns the reply."""

    backend = "fake"

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.requests: list[tuple[str, list[dict]]] = []
        self.callbacks: list[tuple] = []

    def step(self, system, messages, tools, *, abort_event=None, on_token=None,  # noqa: ANN001
             on_tool_call=None, on_batch_item=None) -> LLMResponse:
        _assert_valid_conversation(messages)
        self.requests.append((system, copy.deepcopy(messages)))
        self.callbacks.append((on_tool_call, on_batch_item))
        reply = self.replies.pop(0) if self.replies else Reply(DONE)
        turn, calls = len(self.requests), []
        for n, (name, args) in enumerate(reply.calls):
            call = {"id": f"t{turn}_{n}", "name": name, "input": args}
            written = reply.streamed.get(n, json.dumps(args))
            if name == "batch_actions" and on_batch_item is not None:
                for index, one in enumerate(BatchItems().feed(written)[:5]):
                    on_batch_item(call["id"], index, one)
            if on_tool_call is not None and n not in reply.streamed:     # else not valid JSON
                on_tool_call(copy.deepcopy(call))
            calls.append(call)
            reply.after.get(n, lambda: None)()
        if reply.fail is not None:
            raise reply.fail
        calls = calls if reply.final is None else reply.final
        blocks = [{"type": "text", "text": reply.text}] if reply.text else []
        return LLMResponse(text=reply.text, tool_calls=calls, stop_reason="tool_use",
                           raw_content=[*blocks, *({"type": "tool_use", **c} for c in calls)],
                           backend="fake")

    def results(self, request: int = -1) -> list[str]:
        """The tool results that ended this request."""
        return [b["content"] for b in self.requests[request][1][-1]["content"]
                if b.get("type") == "tool_result"]


class Mac:
    """The tools: notes what ran, and lets a test wait for that."""

    def __init__(self) -> None:
        self.ran: list[object] = []      # the element index or key of each call
        self.errors: set[object] = set()
        self.hold: dict[object, threading.Event] = {}
        self._changed = threading.Condition()

    def dispatch(self, name, args, ctx) -> str:  # noqa: ANN001
        what = args.get("element_index", args.get("key", name))
        with self._changed:
            self.ran.append(what)
            self._changed.notify_all()
        if what in self.hold:
            assert self.hold[what].wait(WAIT)
        return f"ERROR: no {what}" if what in self.errors else f"did {name} {what}"

    def wait_for(self, *ran) -> Callable[[], None]:  # noqa: ANN002
        """For ``Reply.after``: write on only once exactly these have started."""
        def wait() -> None:
            with self._changed:
                assert self._changed.wait_for(lambda: self.ran == list(ran), WAIT), self.ran
        return wait


@pytest.fixture
def mac() -> Mac:
    return Mac()


@pytest.fixture
def make_agent(minimal_config, monkeypatch, mac):  # noqa: ANN001, ANN201
    def make(**agent_cfg) -> Agent:  # noqa: ANN003
        minimal_config.raw["agent"].update(
            {"max_steps": 6, "narrate": False, "verify_screenshots": "off", **agent_cfg})
        a = Agent(minimal_config, hud=None)
        monkeypatch.setattr(a.registry, "dispatch", mac.dispatch)
        a.world.refresh = lambda force=False: {}
        a.world.verify = lambda expected, observation: True
        a.say = lambda text: None
        a.router.route = lambda *args, **kw: RouteDecision(
            tier=RouteTier.CLOUD_FRONTIER, reason="test")
        return a
    return make


def drive(agent: Agent, client: StreamingClient) -> str:
    agent.router.pick_client = lambda decision: client
    return asyncio.run(agent.run_async("do it", run_id="t"))


def ending(agent: Agent, client: StreamingClient) -> str:
    """How the run ended: its final text, or the error that ended it."""
    try:
        return drive(agent, client)
    except (Exception, asyncio.CancelledError) as e:  # noqa: BLE001
        return repr(e)


def counted() -> int:
    return MetricsCollector.get().snapshot()["speed"]["early_actions"]["count"]


def quiet() -> None:
    time.sleep(QUIET)


# ---- it starts early ----------------------------------------------------------------------

def test_two_calls_first_starts_before_the_reply_ends(make_agent, mac) -> None:
    client = StreamingClient(Reply(click(1), click(2), after={0: mac.wait_for(1)}))
    assert drive(make_agent(), client) == "ok"
    assert mac.ran == [1, 2]
    assert client.results() == ["did click 1", "did click 2"]


def test_batch_items_start_as_they_arrive_and_the_rest_runs_after(make_agent, mac) -> None:
    """A slip that the client repairs: one item was handed over, the final call has three."""
    broken = '{"actions": [' + json.dumps(item(1)) + ', {"tool": "press_key",}, '
    client = StreamingClient(Reply(batch(item(1), item(2), item(3)), streamed={0: broken},
                                   after={0: mac.wait_for("1")}))
    assert drive(make_agent(), client) == "ok"
    assert mac.ran == ["1", "2", "3"] and counted() == 1
    assert client.results() == ["1. press 1: did press_key 1\n2. press 2: did press_key 2\n"
                                "3. press 3: did press_key 3"]


def test_every_item_of_a_batch_can_run_early(make_agent, mac) -> None:
    client = StreamingClient(Reply(batch(item(1), item(2)), after={0: mac.wait_for("1", "2")}))
    drive(make_agent(), client)
    assert mac.ran == ["1", "2"]


def test_early_actions_counter(make_agent, mac) -> None:
    client = StreamingClient(
        Reply(click(1), batch(item(2), item(3)), after={1: mac.wait_for(1, "2", "3")}))
    drive(make_agent(), client)
    assert counted() == 3


def test_first_action_ms_shows_the_early_start(make_agent, mac) -> None:
    client = StreamingClient(Reply(click(1), after={0: lambda: time.sleep(0.4)}))
    drive(make_agent(), client)
    speed = MetricsCollector.get().snapshot()["speed"]
    assert speed["first_action_ms"]["p50"] < speed["model_total_ms"]["p95"] - 200


def test_benchmark_shows_a_gain_for_the_batch() -> None:
    out = load_script().run_benchmark(token_delay_ms=4, tool_delay_ms=1, runs=1)
    assert out["batch_of_three_on"]["first_action_ms"] \
        < out["batch_of_three_off"]["first_action_ms"] * 0.8


# ---- the same step as without it ----------------------------------------------------------

def _broken(*items) -> str:  # noqa: ANN002
    return json.dumps({"actions": list(items)})[:-2] + ", oops"


SCRIPTS = {
    "two calls": lambda: Reply(click(1), click(2), text="Clicking twice."),
    "a failed call": lambda: Reply(click("bad"), click(2)),
    "an unknown tool": lambda: Reply(("no_such_tool", {}), click(2)),
    "missing arguments": lambda: Reply(("type_text", {}), click(2)),
    "a batch": lambda: Reply(batch(item(1), item(2), item(3))),
    "a call, a batch, a call": lambda: Reply(click(1), batch(item(2)), click(3)),
    "a batch that fails": lambda: Reply(batch(item(1), item("bad"), item(3)), click(4)),
    "a batch that is too long": lambda: Reply(batch(*map(item, range(7)))),
    "a batch with a bad item": lambda: Reply(batch(item(1), "bad", item(3))),
    "a batch with a tool it may not hold": lambda: Reply(
        batch(item(1), {"tool": "run_shell", "args": {"command": "ls"}}, item(3))),
    "a batch with broken JSON": lambda: Reply(
        ("batch_actions", {INVALID_ARGS_KEY: _broken(item(1), item(2))}),
        streamed={0: _broken(item(1), item(2))}),
    "a batch repaired after one item": lambda: Reply(
        batch(item(1), item(2), item(3)), streamed={0: _broken(item(1))}),
    "an empty batch": lambda: Reply(batch(), click(1)),
    "two batches": lambda: Reply(batch(item(1)), batch(item(2), item(3))),
    "finish after a call": lambda: Reply(click(1), DONE),
    "finish before a call": lambda: Reply(DONE, click(1)),
}


@pytest.mark.parametrize("script", SCRIPTS)
@pytest.mark.parametrize("pause", [0, 0.03])     # the reply ends at once, or after the calls
def test_results_match_the_sequential_loop(make_agent, mac, script, pause) -> None:
    mac.errors = {"bad"}

    def run(early: bool) -> dict:
        reply = SCRIPTS[script]()
        reply.after = {n: lambda: time.sleep(pause) for n in range(len(reply.calls))}
        client = StreamingClient(reply, Reply(click(8)), Reply(DONE))
        before = counted()
        agent, audit, events = make_agent(early_actions=early), [], []
        agent.audit.record = lambda event, **kw: audit.append((event, copy.deepcopy(kw)))
        agent.emit = lambda event: events.append(dict(event))
        mac.ran.clear()
        final = drive(agent, client)
        assert early or counted() == before
        if early and pause and script not in ("an empty batch", "finish before a call"):
            assert counted() > before
        return {"final": final, "ran": list(mac.ran), "requests": client.requests,
                "steps": agent.world.task_trace(), "tools": agent.world.tool_trace(),
                "audit": [a for a in audit if a[0] != "decision"],
                "decisions": [a for a in audit if a[0] == "decision"],
                "events": [e for e in events if e["type"] != "text"],
                "texts": [e for e in events if e["type"] == "text"]}
    off, on = run(False), run(True)
    # The model's decision is only known when the reply has ended, so its audit record and the
    # text event may follow the first actions. Everything else has the same order.
    assert on == off
    assert off["requests"] and off["audit"]


def test_batch_stops_at_first_failure_early_and_reports_like_today(make_agent, mac) -> None:
    mac.errors = {"2"}

    def written() -> None:
        mac.wait_for("1", "2")()
        quiet()
        assert mac.ran == ["1", "2"]
    client = StreamingClient(Reply(batch(item(1), item(2), item(3)), after={0: written}))
    drive(make_agent(), client)
    assert mac.ran == ["1", "2"]
    assert client.results() == ["1. press 1: did press_key 1\n2. press 2: ERROR: no 2\n"
                                "Stopped after action 2; the rest did not run."]


def test_non_batchable_item_ends_early_execution(make_agent, mac) -> None:
    def written() -> None:
        quiet()
        assert mac.ran == ["1"]
    client = StreamingClient(Reply(
        batch(item(1), {"tool": "run_shell", "args": {"command": "ls"}}, item(3)), click(4),
        after={1: written}))
    drive(make_agent(), client)
    assert mac.ran == ["1", 4] and counted() == 1
    assert "2. run_shell: ERROR not allowed in a batch" in client.results()[0]


def test_failed_call_leaves_the_rest_to_the_loop(make_agent, mac) -> None:
    mac.errors = {1}

    def written() -> None:
        quiet()
        assert mac.ran == [1]
    drive(make_agent(), StreamingClient(Reply(click(1), click(2), after={1: written})))
    assert mac.ran == [1, 2] and counted() == 1


@pytest.mark.parametrize("name", ["finish", "ask_user", "make_tool"])
def test_finish_ask_user_make_tool_never_start_early(make_agent, mac, name) -> None:
    began: list[str] = []
    agent = make_agent()
    real = agent._execute_call  # noqa: SLF001

    async def execute(tool, args, **kw):  # noqa: ANN001, ANN003, ANN202
        began.append(tool)
        return await real(tool, args, **kw) if tool == "click" else CallOutcome("ok")
    agent._execute_call = execute  # noqa: SLF001

    def written() -> None:
        quiet()
        assert began == ["click"]
    drive(agent, StreamingClient(
        Reply(click(1), (name, {"question": "?", "message": "x"}), click(2), after={2: written})))
    assert began[:3] == ["click", name, "click"]


def test_batch_that_the_policy_refuses_runs_nothing(make_agent, mac) -> None:
    agent = make_agent()
    allows = agent.policy.allows_tool
    agent.policy.allows_tool = lambda spec: spec.name != "batch_actions" and allows(spec)
    client = StreamingClient(Reply(batch(item(1)), after={0: quiet}))
    drive(agent, client)
    assert mac.ran == [] and client.results()[0].startswith("Permission denied")


# ---- confirmations ------------------------------------------------------------------------

@pytest.mark.parametrize("answer", [True, False])
def test_confirmation_blocks_later_calls(make_agent, mac, answer) -> None:
    asked, decide = threading.Event(), threading.Event()
    agent = make_agent(careful=True)
    questions: list[str] = []

    async def confirm(text: str) -> bool:
        questions.append(text)
        if len(questions) > 1:
            return True
        asked.set()
        assert await asyncio.to_thread(decide.wait, WAIT)
        return answer
    agent.confirm_async = confirm
    agent.policy.config.careful = True

    def written() -> None:     # the reply keeps streaming meanwhile
        assert asked.wait(WAIT)
        quiet()
        assert mac.ran == [] and len(questions) == 1
        decide.set()
        if answer:
            mac.wait_for(1, 2)()
    client = StreamingClient(Reply(click(1), click(2), after={1: written}))
    drive(agent, client)
    assert mac.ran == ([1, 2] if answer else [2])
    assert client.results()[0] == ("did click 1" if answer else "User declined this action.")


def test_declined_call_stops_early_execution(make_agent, mac) -> None:
    agent = make_agent()
    agent.policy.config.careful = True
    questions: list[str] = []

    async def confirm(text: str) -> bool:
        questions.append(text)
        return len(questions) > 1
    agent.confirm_async = confirm

    def written() -> None:
        quiet()
        assert len(questions) == 1
    drive(agent, StreamingClient(Reply(click(1), click(2), after={1: written})))
    assert mac.ran == [2] and counted() == 1


# ---- a reply that fails ---------------------------------------------------------------------

@pytest.mark.parametrize("tier", [RouteTier.CLOUD_FRONTIER, RouteTier.LOCAL_FAST])
def test_stream_failure_after_early_call_does_not_repeat_it(make_agent, mac, tier) -> None:
    agent = make_agent()
    agent.router.route = lambda *a, **kw: RouteDecision(tier=tier, reason="test")
    client = StreamingClient(Reply(click(1), after={0: mac.wait_for(1)},
                                   fail=RuntimeError("connection lost")))
    assert drive(agent, client) == "ok"
    assert mac.ran == [1]
    assert len(client.requests) == 2     # the failed one and the next step's
    assert client.results() == [f"did click 1\n\n{CUT_OFF_NOTE}"]
    turn = client.requests[1][1][-2]
    assert [(b["name"], b["input"]) for b in turn["content"]] == [click(1)]


def test_stream_failure_waits_for_the_running_call_and_starts_no_other(make_agent, mac) -> None:
    mac.hold[1] = threading.Event()

    def written() -> None:
        mac.wait_for(1)()
        threading.Timer(QUIET, mac.hold[1].set).start()     # after the reply has failed
    client = StreamingClient(Reply(click(1), click(2), DONE, after={2: written},
                                   fail=OSError("connection lost")))
    assert drive(make_agent(), client) == "ok"
    assert mac.ran == [1]
    assert client.results() == ["did click 1", NOT_RUN, f"{NOT_RUN}\n\n{CUT_OFF_NOTE}"]


def test_stream_failure_after_a_failed_call_names_the_calls_that_did_not_run(
        make_agent, mac) -> None:
    mac.errors = {1}
    client = StreamingClient(Reply(click(1), click(2), after={0: quiet}, fail=OSError("lost")))
    drive(make_agent(), client)
    assert mac.ran == [1]
    assert client.results() == ["ERROR: no 1", f"{NOT_RUN}\n\n{CUT_OFF_NOTE}"]


def test_stream_failure_in_a_batch_keeps_only_the_items_that_ran(make_agent, mac) -> None:
    mac.hold["2"] = threading.Event()

    def written() -> None:
        mac.wait_for("1", "2")()
        threading.Timer(QUIET, mac.hold["2"].set).start()
    text = _broken(item(1), item(2), item(3))
    client = StreamingClient(Reply(("batch_actions", {INVALID_ARGS_KEY: text}),
                                   streamed={0: text}, after={0: written}, fail=OSError("lost")))
    assert drive(make_agent(), client) == "ok"
    assert mac.ran == ["1", "2"]
    assert client.requests[1][1][-2]["content"] == [
        {"type": "tool_use", "id": "t1_0", "name": "batch_actions",
         "input": {"actions": [item(1), item(2)]}}]
    assert client.results() == ["1. press 1: did press_key 1\n2. press 2: did press_key 2"
                                f"\n\n{CUT_OFF_NOTE}"]


def test_stream_failure_after_a_whole_batch_says_what_did_not_run(make_agent, mac) -> None:
    mac.hold["1"] = threading.Event()

    def written() -> None:
        mac.wait_for("1")()
        threading.Timer(QUIET, mac.hold["1"].set).start()
    client = StreamingClient(Reply(batch(item(1), item(2)), after={0: written},
                                   fail=OSError("lost")))
    drive(make_agent(), client)
    assert mac.ran == ["1"]
    assert client.results() == ["1. press 1: did press_key 1\nThe rest of the batch did not run."
                                f"\n\n{CUT_OFF_NOTE}"]


@pytest.mark.parametrize("early", [True, False])
def test_stream_failure_before_anything_started_behaves_as_today(make_agent, mac, early) -> None:
    agent = make_agent(early_actions=early)
    with pytest.raises(OSError, match="connection lost"):
        drive(agent, StreamingClient(Reply(fail=OSError("connection lost"))))

    tiers = iter([RouteTier.LOCAL_FAST] + [RouteTier.CLOUD_FRONTIER] * 5)
    agent.router.route = lambda *a, **kw: RouteDecision(tier=next(tiers), reason="test")
    client = StreamingClient(Reply(fail=RuntimeError("not running")), Reply(click(1)))
    assert drive(agent, client) == "ok"
    assert mac.ran == [1]
    assert client.requests[0] == client.requests[1]     # the same step, asked again in the cloud


@pytest.mark.parametrize("delay", [0, 0, 0, 0.0005, 0.001, 0.002, 0.005])
def test_call_queued_when_the_reply_fails_runs_or_is_retried_never_both(
        make_agent, mac, delay) -> None:
    agent = make_agent()
    tiers = iter([RouteTier.LOCAL_FAST] + [RouteTier.CLOUD_FRONTIER] * 9)
    agent.router.route = lambda *a, **kw: RouteDecision(tier=next(tiers), reason="test")
    client = StreamingClient(Reply(click(1), after={0: lambda: time.sleep(delay)},
                                   fail=RuntimeError("lost")), Reply(click(2)))
    drive(agent, client)
    retried = client.requests[0] == client.requests[1]
    assert mac.ran == ([2] if retried else [1, 2])


def test_a_call_still_queued_when_the_reply_fails_does_not_run_during_the_fallback(
        make_agent, mac, monkeypatch) -> None:
    """The queue made slow: the model is asked again before the call's turn has come."""
    monkeypatch.setattr(EarlyExecutor, "_enqueue", lambda self, call, item: (
        self._queue.append((call, item)),
        self._loop.call_soon_threadsafe(self._loop.call_later, 0.1, self._wake)))
    agent = make_agent()
    tiers = iter([RouteTier.LOCAL_FAST] + [RouteTier.CLOUD_FRONTIER] * 9)
    agent.router.route = lambda *a, **kw: RouteDecision(tier=next(tiers), reason="test")
    client = StreamingClient(Reply(click(1), fail=RuntimeError("lost")),
                             Reply(click(2), after={0: lambda: time.sleep(0.2)}))
    drive(agent, client)
    assert mac.ran == [2] and client.requests[0] == client.requests[1]


def test_a_closed_executor_starts_no_queued_call() -> None:
    """The race itself, in both orders."""
    async def scenario(started: bool) -> None:
        ran: list[str] = []
        release = asyncio.Event()

        async def execute(name, args, **kw):  # noqa: ANN001, ANN003, ANN202
            ran.append(name)
            await release.wait()
            return CallOutcome("ok")
        early = EarlyExecutor(execute, loop=asyncio.get_running_loop(), step=1, rid="r")
        for n in ("a", "b"):
            early.on_tool_call({"id": n, "name": n, "input": {}})
        if started:
            await asyncio.sleep(0.01)
        asyncio.get_running_loop().call_later(0.02, release.set)
        await early.cancel()
        assert early.started is started
        await asyncio.sleep(0.01)
        early.on_tool_call({"id": "c", "name": "c", "input": {}})
        await asyncio.sleep(0.01)
        assert ran == (["a"] if started else [])
        assert list(await early.finish([{"id": "a"}, {"id": "b"}])) == ran
    asyncio.run(scenario(False))
    asyncio.run(scenario(True))


def test_error_raised_by_an_early_call_ends_the_run_as_today(make_agent, mac) -> None:
    for early, fail in ((False, None), (True, None), (True, OSError("lost"))):
        agent = make_agent(early_actions=early)

        async def broken(text: str) -> bool:
            raise KeyError("confirm hook")
        agent.confirm_async = broken
        agent.policy.config.careful = True
        with pytest.raises(KeyError):
            drive(agent, StreamingClient(Reply(batch(item(1)), after={0: quiet}, fail=fail)))
    assert mac.ran == []


@pytest.mark.parametrize("early", [True, False])
def test_call_that_ends_cancelled_ends_the_run_and_is_never_asked_again(
        make_agent, mac, early) -> None:
    """The confirmation is cancelled although the run is not."""
    agent = make_agent(early_actions=early)
    agent.policy.config.careful = True
    asked: list[str] = []

    async def confirm(text: str) -> bool:
        asked.append(text)
        if len(asked) == 1:
            raise asyncio.CancelledError
        return True
    agent.confirm_async = confirm
    client = StreamingClient(Reply(click(1), click(2), after={0: quiet, 1: quiet}))
    assert (ending(agent, client), len(asked), mac.ran) == ("CancelledError()", 1, [])


def test_call_that_began_and_has_no_result_is_not_reported_as_not_run() -> None:
    """The second guard, should an error ever get lost."""
    async def scenario(hand_over: Callable[[EarlyExecutor], None]) -> CallOutcome | None:
        async def execute(name, args, **kw):  # noqa: ANN001, ANN003, ANN202
            raise asyncio.CancelledError
        early = EarlyExecutor(execute, loop=asyncio.get_running_loop(), step=1, rid="r")
        hand_over(early)
        await asyncio.sleep(0.01)
        try:
            await early.cancel()
        except asyncio.CancelledError:
            return None
        early._error = None  # noqa: SLF001
        return (await early.finish([{"id": "a"}])).get("a")
    call = {"id": "a", "name": "click", "input": {}}
    outcome = asyncio.run(scenario(lambda early: early.on_tool_call(call)))
    assert outcome is not None and outcome.error and "began" in outcome.content
    outcome = asyncio.run(scenario(lambda early: early.on_batch_item("a", 0, item(1))))
    assert outcome is not None
    assert [(i, o.error) for i, o in outcome.batch_items] == [(item(1), True)]


# ---- the end of the run -----------------------------------------------------------------------

@pytest.mark.parametrize("where", ["decision record", "bookkeeping after the calls"])
def test_nothing_starts_once_the_run_has_ended_with_an_error(make_agent, mac, where) -> None:
    """On a loop that lives on, as the sidecar's does."""
    mac.hold[1] = threading.Event()
    agent = make_agent()

    def broken(*args, **kw) -> None:  # noqa: ANN002, ANN003
        raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")
    if where == "decision record":
        agent.audit.record = lambda event, **kw: broken() if event == "decision" else None
    else:
        agent._verification_screenshot = broken  # noqa: SLF001
    threading.Timer(0.3, mac.hold[1].set).start()
    after = {0: mac.wait_for(1)}
    agent.router.pick_client = lambda d: StreamingClient(
        Reply(click(1), click(2), click(3), after=after))

    async def scenario() -> tuple[list, list]:
        with pytest.raises(UnicodeEncodeError):
            await agent.run_async("do it", run_id="t")
        at_the_end = list(mac.ran)
        await asyncio.sleep(0.2)
        return at_the_end, list(mac.ran)
    at_the_end, later = asyncio.run(scenario())
    assert at_the_end == later == ([1] if where == "decision record" else [1, 2, 3])


def _broken_decision(agent: Agent) -> list[tuple[str, str | None]]:
    """Recording the model's decision fails. Returns the audit records, as they come."""
    records: list[tuple[str, str | None]] = []

    def record(event: str, **kw) -> None:  # noqa: ANN003
        records.append((event, kw.get("tool")))
        if event == "decision":
            raise OSError("disk full")
    agent.audit.record = record
    return records


def test_a_run_that_fails_waits_for_the_tool_that_is_running(make_agent, mac) -> None:
    mac.hold[1] = threading.Event()
    agent, events = make_agent(), []
    agent.emit = lambda event: events.append((event["type"], event.get("tool")))
    records = _broken_decision(agent)
    agent.router.pick_client = lambda d: StreamingClient(
        Reply(click(1), click(2), after={0: mac.wait_for(1)}))

    async def scenario() -> None:
        run = asyncio.ensure_future(agent.run_async("do it", run_id="t"))
        while ("decision", None) not in records:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        assert not run.done(), "the run was over while its tool was still acting"
        mac.hold[1].set()
        with pytest.raises(OSError, match="disk full"):
            await run
        assert records[-1] == ("action", "click")
        assert [e for e in events if e[0].startswith("tool_")] == [
            ("tool_call", "click"), ("tool_result", "click")]
        await asyncio.sleep(0.05)
    asyncio.run(scenario())
    assert mac.ran == [1]


def test_cancelling_a_run_that_waits_for_its_last_tool_ends_it(make_agent, mac) -> None:
    mac.hold[1] = threading.Event()
    agent = make_agent()
    records = _broken_decision(agent)
    agent.router.pick_client = lambda d: StreamingClient(
        Reply(click(1), click(2), after={0: mac.wait_for(1)}))

    async def scenario() -> None:
        run = asyncio.ensure_future(agent.run_async("do it", run_id="t"))
        while ("decision", None) not in records:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(run), 1)
        mac.hold[1].set()
        await asyncio.sleep(0.05)
    asyncio.run(scenario())
    assert mac.ran == [1]


def _confirms_late(agent: Agent) -> tuple[list[str], asyncio.Event]:
    """A confirmation that a cancel does not end, as ``asyncio.wait_for`` on Python 3.11 when
    the answer comes at the same moment. It answers yes once the event is set."""
    asked: list[str] = []
    answer = asyncio.Event()

    async def confirm(text: str) -> bool:
        asked.append(text)
        while not answer.is_set():
            try:
                await answer.wait()
            except asyncio.CancelledError:
                pass
        return True
    agent.confirm_async = confirm
    agent.policy.config.careful = True
    return asked, answer


@pytest.mark.parametrize("ends", ["cancelled", "error"])
@pytest.mark.parametrize("next_run", [False, True])     # the CLI uses one agent for many runs
def test_a_yes_after_the_run_ended_dispatches_nothing(make_agent, mac, ends, next_run) -> None:
    agent = make_agent()

    async def scenario() -> None:
        asked, answer = _confirms_late(agent)
        written = threading.Event()

        def write_on() -> None:
            assert written.wait(WAIT)
        client = StreamingClient(Reply(click(1), click(2), after={1: write_on}))
        agent.router.pick_client = lambda d: client
        if ends == "error":
            _broken_decision(agent)
        run = asyncio.ensure_future(agent.run_async("do it", run_id="t"))
        while not asked:
            await asyncio.sleep(0.005)
        if ends == "cancelled":
            run.cancel()
        written.set()
        with pytest.raises((asyncio.CancelledError, OSError)):
            await asyncio.wait_for(asyncio.shield(run), 1)
        if next_run:
            agent.audit.record = lambda event, **kw: None
            assert await agent.run_async("something else", run_id="t2") == "ok"
        answer.set()
        await asyncio.sleep(0.1)
        assert len(asked) == 1
    asyncio.run(scenario())
    assert mac.ran == []


def test_an_agent_that_is_used_again_acts_again(make_agent, mac) -> None:
    agent = make_agent()
    _broken_decision(agent)
    with pytest.raises(OSError):
        drive(agent, StreamingClient(Reply(click(1), after={0: mac.wait_for(1)})))
    agent.audit.record = lambda event, **kw: None
    client = StreamingClient(Reply(click(2), click(3), after={0: mac.wait_for(1, 2)}))
    assert drive(agent, client) == "ok"
    assert mac.ran == [1, 2, 3]


# ---- a failed reply of which nothing could start ----------------------------------------------

def test_failure_after_only_finish_was_handed_over_asks_once_more_without_callbacks(
        make_agent, mac) -> None:
    client = StreamingClient(Reply(DONE, after={0: quiet}, fail=OSError("lost")),
                             Reply(click(1), DONE))
    assert ending(make_agent(), client) == "ok"
    assert [c[0] is None and c[1] is None for c in client.callbacks] == [False, True]
    assert client.requests[0] == client.requests[1]
    assert mac.ran == [1] and counted() == 0


def test_the_cloud_is_asked_when_the_second_try_fails_too(make_agent, mac) -> None:
    agent = make_agent()
    tiers = iter([RouteTier.LOCAL_FAST] + [RouteTier.CLOUD_FRONTIER] * 9)
    agent.router.route = lambda *a, **kw: RouteDecision(tier=next(tiers), reason="test")
    client = StreamingClient(Reply(DONE, fail=RuntimeError("lost")),
                             Reply(fail=RuntimeError("lost again")), Reply(click(1), DONE))
    asked: list[RouteTier] = []
    route = agent.router.route
    agent.router.route = lambda *a, **kw: (d := route(), asked.append(d.tier))[0]
    assert ending(agent, client) == "ok"
    assert asked == [RouteTier.LOCAL_FAST, RouteTier.CLOUD_FRONTIER]
    assert len(client.requests) == 3 and mac.ran == [1]


def test_failure_with_nothing_handed_over_is_not_asked_again_here(make_agent, mac) -> None:
    client = StreamingClient(Reply(fail=OSError("lost")))     # the client's own retries are over
    with pytest.raises(OSError, match="lost"):
        drive(make_agent(), client)
    assert len(client.requests) == 1


def test_error_of_a_started_call_does_not_send_the_request_again(make_agent, mac) -> None:
    agent = make_agent()
    agent.router.route = lambda *a, **kw: RouteDecision(tier=RouteTier.LOCAL_FAST, reason="test")
    agent.policy.config.careful = True

    async def confirm(text: str) -> bool:
        raise RuntimeError("confirm hook")
    agent.confirm_async = confirm
    client = StreamingClient(Reply(click(1), after={0: quiet}, fail=RuntimeError("lost")))
    with pytest.raises(RuntimeError, match="confirm hook"):
        drive(agent, client)
    assert len(client.requests) == 1


# ---- a reply that ends other than it began ----------------------------------------------------

def _final(*calls: tuple[str, str, dict]) -> list[dict]:
    return [{"id": i, "name": n, "input": a} for i, n, a in calls]


@pytest.mark.parametrize("final", [
    _final(("t1_0", *click(9)), ("t1_1", *click(2))),       # another input
    _final(("other", *click(1)), ("t1_1", *click(2))),      # another id
    _final(("t1_1", *click(2)), ("t1_0", *click(1))),       # another place
    [],                                                     # not there at all
])
def test_what_ran_stands_when_the_final_reply_differs(make_agent, mac, caplog, final) -> None:
    client = StreamingClient(Reply(click(1), after={0: mac.wait_for(1)}, final=final))
    assert drive(make_agent(), client) == "ok"
    assert mac.ran == [1]
    assert "does not begin with the calls" in caplog.text
    assert client.results() == [f"did click 1\n\n{CUT_OFF_NOTE}"]
    assert client.requests[1][1][-2]["content"] == [
        {"type": "tool_use", "id": "t1_0", "name": "click", "input": {"element_index": 1}}]


def test_batch_items_that_ran_are_never_swapped(make_agent, mac) -> None:
    client = StreamingClient(Reply(batch(item(1), item(2)), after={0: mac.wait_for("1", "2")},
                                   final=_final(("t1_0", *batch(item(7), item(2), item(3))))))
    drive(make_agent(), client)
    assert mac.ran == ["1", "2"]


@pytest.mark.parametrize("call", [click(1), batch(item(1), item(2))])
def test_a_call_id_that_ran_does_not_run_again(make_agent, mac, call) -> None:
    final = _final(("t1_0", *call), ("t1_0", *call))
    ran = [1] if call == click(1) else ["1", "2"]
    client = StreamingClient(Reply(call, after={0: mac.wait_for(*ran)}, final=final))
    drive(make_agent(), client)
    assert mac.ran == ran
    first, second = client.results()
    assert "did " in first and second == REPEATED_ID


def test_a_second_call_under_an_id_that_ran_says_it_did_not_run(make_agent, mac) -> None:
    results = {}
    for early in (False, True):
        mac.ran.clear()
        client = StreamingClient(Reply(
            click(1), after={0: mac.wait_for(1) if early else quiet},
            final=_final(("t1_0", *click(1)), ("t1_0", *click(2)), ("t1_2", *click(3)))))
        drive(make_agent(early_actions=early), client)
        results[early] = client.results()
        assert mac.ran == ([1, 3] if early else [1, 2, 3])
    assert results[True][0] == results[False][0] == "did click 1"
    assert results[True][1:] == [REPEATED_ID, "did click 3"]


def test_a_batch_id_that_began_early_is_finished_once(make_agent, mac) -> None:
    whole = batch(item(1), item(2), item(3))
    client = StreamingClient(Reply(whole, streamed={0: _broken(item(1))},
                                   after={0: mac.wait_for("1")},
                                   final=_final(("t1_0", *whole), ("t1_0", *whole))))
    drive(make_agent(), client)
    assert mac.ran == ["1", "2", "3"]


def test_ids_that_repeat_from_step_to_step_run_each_time(make_agent, mac) -> None:
    class SameIds(StreamingClient):
        def step(self, *args, on_tool_call=None, **kw):  # noqa: ANN002, ANN003, ANN202
            n = len(self.requests) + 1
            call = {"id": "call_0", "name": "click", "input": {"element_index": n}}
            if n == 3:
                return super().step(*args, **kw)
            self.requests.append(("", []))
            on_tool_call(call)
            mac.wait_for(*range(1, n + 1))()
            return LLMResponse(text="", tool_calls=[call], stop_reason="tool_use",
                               raw_content=[{"type": "tool_use", **call}])
    drive(make_agent(), SameIds(Reply(DONE)))
    assert mac.ran == [1, 2]


# ---- STOP -----------------------------------------------------------------------------------

@pytest.mark.parametrize("lifted", [False, True])
def test_stop_during_stream_starts_nothing_more(make_agent, mac, lifted) -> None:
    mac.hold[1] = threading.Event()

    def written() -> None:
        mac.wait_for(1)()
        stop_ctl.trigger("test")
        if lifted:
            stop_ctl.reset()
        threading.Timer(QUIET, mac.hold[1].set).start()
    client = StreamingClient(Reply(click(1), click(2), click(3), after={2: written}))
    agent = make_agent()
    assert drive(agent, client) == "Stopped by user."
    assert mac.ran == [1] and len(client.requests) == 1
    assert agent.world.status == "stopped" and counted() == 1


@pytest.mark.parametrize("writing", [0.2, 0])     # cancelled while the reply streams, or after
def test_cancelling_the_run_starts_nothing_more(make_agent, mac, writing) -> None:
    agent = make_agent()
    asked: list[str] = []
    cancelled: list[str] = []

    async def confirm(text: str) -> bool:
        asked.append(text)
        try:
            await asyncio.sleep(WAIT)
        except asyncio.CancelledError:
            cancelled.append(text)
            raise
        return True
    agent.confirm_async = confirm
    agent.policy.config.careful = True
    client = StreamingClient(Reply(click(1), click(2), after={1: lambda: time.sleep(writing)}))
    agent.router.pick_client = lambda decision: client

    async def scenario() -> None:
        run = asyncio.ensure_future(agent.run_async("do it", run_id="t"))
        while not asked:
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        await asyncio.sleep(0.05)
        assert cancelled == asked
    asyncio.run(scenario())
    assert len(asked) == 1 and mac.ran == []


# ---- the switch -----------------------------------------------------------------------------

def test_switch_off_passes_no_callbacks(make_agent, mac) -> None:
    received: list[dict] = []

    class Client(StreamingClient):
        def step(self, system, messages, tools, *, abort_event=None, on_token=None,  # noqa: ANN001
                 on_tool_call=None, on_batch_item=None, **kw):  # noqa: ANN003, ANN202
            received.append({"given": (on_token, on_tool_call, on_batch_item), "more": kw,
                             "tools": copy.deepcopy(tools)})
            return super().step(system, messages, tools)
    off, on = Client(Reply(click(1), click(2))), Client(Reply(click(1), click(2)))
    drive(make_agent(early_actions=False), off)
    assert [r["given"] for r in received] == [(None, None, None)] * 2
    assert not any(r["more"] for r in received)
    assert counted() == 0 and mac.ran == [1, 2]
    drive(make_agent(early_actions=True), on)
    assert received[2]["given"][0] is None and None not in received[2]["given"][1:]
    assert on.requests == off.requests and received[2]["tools"] == received[0]["tools"]


def test_early_actions_is_on_by_default_and_in_the_schema() -> None:
    import yaml

    from aether.core.config import ROOT
    schema = json.loads((ROOT / "configs/config.schema.json").read_text())
    assert schema["properties"]["agent"]["properties"]["early_actions"] == {"type": "boolean"}
    assert yaml.safe_load((ROOT / "config.yaml").read_text())["agent"]["early_actions"] is True


@pytest.mark.parametrize(("value", "on"), [
    ("false", False), ("False", False), ("OFF", False), (False, False),
    ("true", True), ("On", True), (True, True),
    ("sometimes", True), (None, True), (0, True),     # anything else: the default
])
def test_early_actions_as_a_config_that_was_not_validated_may_spell_it(
        make_agent, mac, value, on) -> None:
    client = StreamingClient(Reply(click(1)))
    drive(make_agent(early_actions=value), client)
    assert (client.callbacks[0] != (None, None)) is on


def test_client_that_cannot_stream_runs_as_today(make_agent, mac) -> None:
    class Plain:
        backend = "plain"

        def __init__(self) -> None:
            self.inner = StreamingClient(Reply(click(1), click(2)))

        def step(self, system, messages, tools, *, abort_event=None):  # noqa: ANN001, ANN202
            return self.inner.step(system, messages, tools)
    assert drive(make_agent(), Plain()) == "ok"
    assert mac.ran == [1, 2] and counted() == 0
