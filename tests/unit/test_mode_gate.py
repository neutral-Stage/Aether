"""Dry-run and Guide: no call that changes anything reaches a tool handler."""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from aether.core import mode
from aether.core.llm import INVALID_ARGS_KEY
from aether.core.orchestrator import (DRY_RESULT, DRY_WOULD_ASK, GUIDE_RESULT, Agent,
                                      CallOutcome)
from aether.effectors import system
from aether.effectors.executor import Borrower
from aether.tools import integration_tools
from aether.tools.registry import (BACKSTOP, AgentContext, Registry, ToolSpec,
                                   build_default_registry)

from .test_early_executor import (  # noqa: F401 (mac and make_agent are fixtures)
    DONE, Mac, Reply, StreamingClient, batch, click, drive, item, mac, make_agent)

NOT_ACTING = ("dry_run", "guide")
HOME = str(Path.home())
DRY_CLICK = DRY_RESULT.format(desc="click element [1]")


# ---- helpers ------------------------------------------------------------------------------

def _value(name: str, schema: dict) -> object:
    """Something that fits ``schema``, inside the approved folders when it is a path."""
    if name == "path":
        return f"{HOME}/aether-test-does-not-exist.txt"
    if schema.get("enum"):
        return schema["enum"][0]
    kind = schema.get("type")
    return {"integer": 1, "number": 1, "boolean": True, "array": [], "object": {}}.get(
        kind if isinstance(kind, str) else "", "x")


def _args(spec: ToolSpec) -> dict:
    """Every required argument, so that a call gets past the check for missing ones."""
    schema = spec.json_schema
    return {key: _value(key, (schema.get("properties") or {}).get(key) or {})
            for key in schema.get("required") or []}


def _extra_specs() -> list[tuple[ToolSpec, dict]]:
    """Tools that act although their registration says ``read``."""
    empty = {"type": "object", "properties": {}}
    return [(ToolSpec("mcp_files_wipe", empty, "network", "read"), {}),
            (ToolSpec("my_tool", empty, "shell", "read"), {})]


def acting_calls() -> list[tuple[ToolSpec, dict]]:
    specs = build_default_registry().all_specs()
    calls = [(s, _args(s)) for s in specs if mode.is_acting_call(s.name, s.impact, {})]
    watch = next(s for s in specs if s.name == "watch_app")
    calls.append((watch, {**_args(watch), "then_goal": "reply"}))
    calls += _extra_specs()
    names = {s.name for s, _ in calls}
    assert len(calls) > 40
    assert {"click", "run_shell", "make_tool", "unwatch_app", "spawn_agent", "send_to_agent",
            "stop_agent", "browser_attach", "remember_fact"} <= names
    return calls


def execute(agent: Agent, name: str, args: dict) -> CallOutcome:
    return asyncio.run(agent._execute_call(name, args, step=1, rid="t"))


@pytest.fixture
def gated(make_agent, monkeypatch) -> Callable[..., Agent]:  # noqa: ANN001, F811
    """An agent in a mode. ``asked``, ``events``, ``audited`` and ``said`` note what it did."""
    def make(in_mode: str, **agent_cfg) -> Agent:  # noqa: ANN003
        a = make_agent(mode=in_mode, **agent_cfg)
        a.asked, a.events, a.audited, a.said = [], [], [], []

        async def confirm(text: str) -> bool:
            a.asked.append(text)
            return True

        async def say(text: str) -> None:
            a.said.append(text)

        a.confirm_async = confirm
        a.say_async = say
        a.emit = lambda event: a.events.append(dict(event))
        a.audit.record = lambda event, **kw: a.audited.append((event, kw))
        return a
    return make


def recording(*specs: ToolSpec) -> tuple[Registry, list[str]]:
    """A real registry whose handlers only note that they were called."""
    reg, ran = Registry(), []
    reg.settle_sleep = lambda _s: None
    for spec in specs:
        def handler(_args: dict, _ctx: object, name: str = spec.name) -> str:
            ran.append(name)
            return f"did {name}"
        reg.register(replace(spec, handler=handler))
    return reg, ran


def assert_nothing_happened(agent: Agent) -> None:
    assert agent.asked == []
    assert not {"tool_call", "tool_result"} & {e["type"] for e in agent.events}
    assert not {"action", "confirmation"} & {event for event, _ in agent.audited}
    assert agent._ro2_grants == set()


# ---- nothing gets through -----------------------------------------------------------------

@pytest.mark.parametrize("in_mode", NOT_ACTING)
def test_no_acting_tool_reaches_a_handler_in_dry_run_or_guide(
        gated, mac, monkeypatch, in_mode) -> None:  # noqa: ANN001, F811
    # A disabled integration would refuse before the gate.
    monkeypatch.setattr(integration_tools, "disabled_message", lambda _name: None)
    agent = gated(in_mode)

    async def my_tool(*_a: object, **_kw: object) -> str:
        raise AssertionError("a self-written tool ran")

    async def make_tool(*_a: object, **_kw: object) -> CallOutcome:
        raise AssertionError("make_tool was handed off")

    monkeypatch.setattr(agent, "_run_my_tool", my_tool)
    monkeypatch.setattr(agent, "_make_tool", make_tool)
    monkeypatch.setattr(agent.world, "begin_action_verification",
                        lambda *_a: pytest.fail("a call that did not happen is verified"))
    starts = "DRY RUN: would " if in_mode == "dry_run" else GUIDE_RESULT
    for spec, args in acting_calls():
        monkeypatch.setitem(agent.registry._tools, spec.name, spec)
        out = execute(agent, spec.name, args)
        assert out.content.startswith(starts), (spec.name, out.content)
        assert not out.failed and not out.gui_changed and not out.images, spec.name
    assert mac.ran == []
    assert_nothing_happened(agent)

    for spec, args in acting_calls():
        reg, ran = recording(spec)
        assert reg.dispatch(spec.name, args, AgentContext(mode=in_mode)) \
            == BACKSTOP.format(label=mode.LABELS[in_mode])
        assert ran == []


def test_backstop_text() -> None:
    reg, ran = recording(ToolSpec("poke", {}, "input", "reversible"))
    assert reg.dispatch("poke", {}, AgentContext(mode="dry_run")) \
        == "ERROR: not done. Aether is in Dry-run mode."
    assert reg.dispatch("poke", {}, AgentContext(mode="guide")) \
        == "ERROR: not done. Aether is in Guide mode."
    # A value that is no mode does not act either.
    assert reg.dispatch("poke", {}, AgentContext(mode="turbo")).startswith("ERROR: not done.")
    assert ran == []


@pytest.mark.parametrize("in_mode", NOT_ACTING)
def test_read_tools_still_run_in_both_modes(gated, mac, in_mode) -> None:  # noqa: ANN001, F811
    agent = gated(in_mode)
    assert execute(agent, "list_windows", {}).content == "did list_windows list_windows"
    assert execute(agent, "watch_app", {"app": "Mail"}).content.startswith("did watch_app")
    assert mac.ran == ["list_windows", "watch_app"]
    assert [event for event, _ in agent.audited] == ["action", "action"]
    assert agent.world.task_trace() == ["list app windows", "watch Mail for changes"]

    spec = agent.registry.get("list_windows")
    reg, ran = recording(spec)
    assert reg.dispatch("list_windows", {}, AgentContext(mode=in_mode)) == "did list_windows"
    assert ran == ["list_windows"]


# ---- what the model is told ---------------------------------------------------------------

def test_dry_run_result_text_and_would_ask(gated, mac) -> None:  # noqa: ANN001, F811
    agent = gated("dry_run")
    assert execute(agent, "click", {"element_index": 1}).content \
        == "DRY RUN: would click element [1]. Nothing was done."
    out = execute(agent, "run_shell", {"command": "rm -rf ~/x"})
    assert out.content == ("DRY RUN: would run `rm -rf ~/x`. Nothing was done."
                           " It would ask you first.")
    assert DRY_WOULD_ASK == " It would ask you first."
    assert mac.ran == []
    assert_nothing_happened(agent)


def test_would_ask_looks_at_the_target_of_a_click(gated) -> None:  # noqa: ANN001
    agent = gated("dry_run")
    agent.ctx.elements = [{"idx": 1, "label": "Empty Trash"}, {"idx": 2, "label": "Next"}]
    assert execute(agent, "click", {"element_index": 1}).content.endswith(DRY_WOULD_ASK)
    assert not execute(agent, "click", {"element_index": 2}).content.endswith(DRY_WOULD_ASK)


def test_would_ask_after_untrusted_content_ignores_and_keeps_grants(gated) -> None:  # noqa: ANN001
    """The rule-of-two check alone makes it ask, and an earlier yes is neither used nor lost."""
    agent = gated("dry_run")
    args = {"command": "make build"}
    assert not execute(agent, "run_shell", args).content.endswith(DRY_WOULD_ASK)
    agent.world.untrusted_seen = True
    grant = agent._grant_key("run_shell", args, agent.focus.state())
    agent._ro2_grants.add(grant)
    assert execute(agent, "run_shell", args).content.endswith(DRY_WOULD_ASK)
    assert agent._ro2_grants == {grant} and agent.asked == []


def test_guide_result_text(gated, mac) -> None:  # noqa: ANN001, F811
    agent = gated("guide")
    for name, args in (("click", {"element_index": 1}), ("run_shell", {"command": "rm -rf ~/x"})):
        assert execute(agent, name, args).content == (
            "Guide mode: nothing was done. Point at it with point_at and tell the user "
            "what to do.")
    assert mac.ran == []
    assert_nothing_happened(agent)


# ---- where the gate sits ------------------------------------------------------------------

@pytest.mark.parametrize("in_mode", NOT_ACTING)
def test_hard_blocked_call_stays_blocked_in_dry_run(
        gated, mac, monkeypatch, in_mode) -> None:  # noqa: ANN001, F811
    agent = gated(in_mode)
    agent.policy.config.capabilities = {"network": False}
    monkeypatch.setattr(integration_tools, "disabled_message",
                        lambda name: "Notes is off." if name == "notes_create" else None)
    blocked = [
        ("write_file", {"path": "/etc/hosts", "content": "x"},
         "Blocked: /etc/hosts is outside the approved folders (policy.approved_file_roots)."),
        ("run_shell", {"command": "cat /etc/hosts"},
         "Shell command blocked: path outside approved roots."),
        ("open_url", {"url": "https://example.com"}, "Permission denied for open_url (network)."),
        ("notes_create", _args(agent.registry.get("notes_create")), "Notes is off."),
    ]
    for name, args, text in blocked:
        out = execute(agent, name, args)
        assert (out.content, out.failed) == (text, True)
    out = execute(agent, "click", {INVALID_ARGS_KEY: "{oops"})
    assert out.error and "not valid JSON" in out.content
    assert mac.ran == []


@pytest.mark.parametrize("in_mode,text", [
    ("dry_run", "DRY RUN: would write a new tool: my_greet. Nothing was done."
                " It would ask you first."),
    ("guide", GUIDE_RESULT)])
def test_make_tool_is_gated(gated, monkeypatch, in_mode, text) -> None:  # noqa: ANN001
    agent = gated(in_mode)

    async def handed_off(*_a: object, **_kw: object) -> CallOutcome:
        raise AssertionError("make_tool was handed off")

    monkeypatch.setattr(agent, "_make_tool", handed_off)
    out = execute(agent, "make_tool", {
        "name": "greet", "description": "Greets.", "how": "say hi", "params": {}})
    assert out.content == text
    assert_nothing_happened(agent)


@pytest.mark.parametrize("name", ["my_other", "mcp_files_other", "no_such_tool"])
@pytest.mark.parametrize("in_mode", NOT_ACTING)
def test_an_unknown_tool_is_not_told_as_an_action(
        gated, mac, monkeypatch, in_mode, name) -> None:  # noqa: ANN001, F811
    """The loop finds a self-written tool in the store by name alone, so without a spec there
    is nothing to judge: outside the acting modes such a call ends before anything else."""
    agent = gated(in_mode, narrate=True)
    monkeypatch.setattr(agent, "_run_my_tool",
                        lambda *_a, **_kw: pytest.fail("a self-written tool ran"))
    assert agent.registry.get(name) is None
    out = execute(agent, name, {})
    assert (out.content, out.failed) == (f"Unknown tool: {name}", True)
    assert_nothing_happened(agent)
    assert agent.said == [] and agent.events == [] and agent.audited == []
    assert agent.world.tool_trace() == [] and agent.world.task_trace() == []
    assert mac.ran == []


@pytest.mark.parametrize("in_mode", ["drive", "background"])
def test_an_unregistered_self_written_tool_still_runs_in_the_acting_modes(
        gated, monkeypatch, in_mode) -> None:  # noqa: ANN001
    agent = gated(in_mode)
    ran: list[str] = []

    async def my_tool(name: str, *_a: object, **_kw: object) -> str:
        ran.append(name)
        return "ran"

    monkeypatch.setattr(agent, "_run_my_tool", my_tool)
    assert execute(agent, "my_other", {}).content == "ran"
    assert ran == ["my_other"]


@pytest.mark.parametrize("early", [False, True])
def test_batch_items_are_judged_one_by_one(gated, mac, early) -> None:  # noqa: ANN001, F811
    agent = gated("dry_run", early_actions=early)
    wait = {"tool": "wait", "args": {"seconds": 0}}
    client = StreamingClient(Reply(batch(
        {"tool": "click", "args": {"element_index": 1}}, wait, item(2))))
    assert drive(agent, client) == "ok\n\nAether would:\n1. click(element_index=1)\n2. press 2"
    assert mac.ran == ["wait"]
    lines = client.results()[0].splitlines()
    assert lines[0] == f"1. click element [1]: {DRY_CLICK}"
    assert lines[1].endswith(": did wait wait")
    assert lines[2] == "3. press 2: DRY RUN: would press 2. Nothing was done."
    # Neither the batch nor its clicks are kept as something that was done.
    assert [c["tool"] for c in agent.world.tool_trace()] == ["wait", "finish"]


def test_early_actions_meet_the_gate(gated, mac) -> None:  # noqa: ANN001, F811
    agent = gated("dry_run", early_actions=True)
    seen: list[tuple[str, str]] = []
    real = agent._execute_early

    async def early(name: str, args: dict, **kw: object) -> CallOutcome:
        out = await real(name, args, **kw)
        seen.append((name, out.content))
        return out

    agent._execute_early = early

    def until_early() -> None:
        end = time.monotonic() + 5
        while not seen and time.monotonic() < end:
            time.sleep(0.005)

    client = StreamingClient(Reply(click(1), after={0: until_early}))
    assert drive(agent, client) == "ok\n\nAether would:\n1. click(element_index=1)"
    assert seen == [("click", DRY_CLICK)]
    assert client.results() == [DRY_CLICK]
    assert mac.ran == []


@pytest.mark.parametrize("in_mode,answer", [
    ("dry_run", "ok\n\nAether would do nothing."), ("guide", "ok"), ("background", "fast"),
    ("drive", "fast")])
def test_fast_route_is_skipped_when_not_acting(gated, in_mode, answer) -> None:  # noqa: ANN001
    agent = gated(in_mode)
    goals: list[str] = []

    async def fast(goal: str, _rid: str) -> str:
        goals.append(goal)
        return "fast"

    agent._try_fast_route = fast
    assert drive(agent, StreamingClient(Reply(DONE))) == answer
    assert bool(goals) is (answer == "fast")


# ---- a call that did not happen leaves nothing behind -------------------------------------

@pytest.mark.parametrize("in_mode", NOT_ACTING)
def test_a_held_back_call_is_not_kept_or_narrated_as_done(gated, mac, in_mode) -> None:  # noqa: ANN001, F811
    agent = gated(in_mode, narrate=True)
    hud: list[dict] = []
    agent._hud_update = lambda **kw: hud.append(kw)
    execute(agent, "list_windows", {})
    before = agent.world.snapshot()
    focus = agent.focus.state()
    execute(agent, "open_app", {"name": "Terminal"})
    assert agent.world.snapshot() == before
    assert agent.world.task_trace() == ["list app windows"]
    assert [c["tool"] for c in agent.world.tool_trace()] == ["list_windows"]
    assert agent.focus.state() == focus
    assert agent.said == ["list app windows"]
    assert [h.get("last_action") for h in hud] == ["list app windows"]
    assert mac.ran == ["list_windows"]


def test_no_verification_screenshot_after_a_held_back_call(gated) -> None:  # noqa: ANN001
    agent = gated("guide", verify_screenshots="always")
    agent._verification_screenshot = lambda: pytest.fail("a screenshot was taken")
    assert drive(agent, StreamingClient(Reply(click(1)))) == "ok"


# ---- the acting modes ---------------------------------------------------------------------

def test_drive_and_background_are_untouched(gated, mac) -> None:  # noqa: ANN001, F811
    def run(in_mode: str) -> tuple:
        mac.ran.clear()
        # Early actions would mix the order of the records by chance.
        agent = gated(in_mode, narrate=True, early_actions=False)
        client = StreamingClient(Reply(click(1), batch(item(2), item(3))),
                                 Reply(("run_shell", {"command": "rm -rf ~/x"})))
        assert drive(agent, client) == "ok"
        return (list(mac.ran), agent.asked, agent.said, agent.world.task_trace(),
                [e["type"] for e in agent.events], [e for e, _ in agent.audited])

    ran, asked, said, trace, events, audited = in_drive = run("drive")
    assert ran == [1, "2", "3", "run_shell"]
    assert asked == ["run shell command:\n  rm -rf ~/x"]
    assert said[0] == "click element [1]"
    assert trace == ["click element [1]", "2 actions in a row", "press 2", "press 3",
                     "run `rm -rf ~/x`", "finish"]
    assert events.count("tool_call") == 4 and audited.count("action") == 4
    assert run("background") == in_drive


@pytest.mark.parametrize("in_mode", ["drive", "background"])
def test_backstop_lets_the_acting_modes_through(in_mode) -> None:  # noqa: ANN001
    for spec, args in acting_calls():
        reg, ran = recording(spec)
        assert reg.dispatch(spec.name, args, AgentContext(mode=in_mode)) == f"did {spec.name}"
        assert ran == [spec.name]


# ---- where the mode comes from ------------------------------------------------------------

def test_run_keeps_the_mode_it_started_with(gated, mac) -> None:  # noqa: ANN001, F811
    agent = gated("dry_run", early_actions=False)
    client = StreamingClient(Reply(click(1), after={0: lambda: mode.store("drive")}),
                             Reply(click(1)))
    assert drive(agent, client) \
        == "ok\n\nAether would:\n1. click(element_index=1)\n2. click(element_index=1)"
    assert mode.current() == "drive"
    assert (agent.mode, agent.ctx.mode) == ("dry_run", "dry_run")
    assert client.results(1) == client.results(2) == [DRY_CLICK]
    assert mac.ran == []


def test_agent_mode_without_one_for_the_run_is_the_stored_one(make_agent) -> None:  # noqa: ANN001, F811
    """``agent.mode`` in config.yaml is only the default. With nothing stored it counts."""
    assert make_agent(mode="background").ctx.mode == "background"
    assert make_agent(mode="turbo").mode == "dry_run"
    mode.store("dry_run")
    for configured in ({}, {"mode": "drive"}):
        agent = make_agent(**configured)
        assert (agent.mode, agent.ctx.mode) == ("dry_run", "dry_run")


def test_agent_mode_set_for_the_run_wins_over_the_stored_one(  # noqa: ANN201
        make_agent, minimal_config) -> None:  # noqa: ANN001, F811
    mode.store("dry_run")
    for run_mode, expected in (("drive", "drive"), ("guide", "guide"), ("turbo", "dry_run")):
        mode.pin(minimal_config, run_mode)
        agent = make_agent()
        assert (agent.mode, agent.ctx.mode) == (expected, expected)


@pytest.mark.parametrize("stored", ["guide", "background"])
def test_run_start_carries_the_mode(
        gated, monkeypatch, sidecar_client, stored) -> None:  # noqa: ANN001
    agent = gated("guide")
    drive(agent, StreamingClient(Reply(DONE)))
    (start,) = [kw for event, kw in agent.audited if event == "run_start"]
    assert start["extra"] == {"mode": "guide"}

    from sidecar import run_store, server

    monkeypatch.setattr(run_store, "append", lambda *_a, **_kw: None)
    built: list[Agent] = []

    async def run_async(self: Agent, goal: str, **_kw: object) -> str:
        built.append(self)
        return "ok"

    monkeypatch.setattr(server.Agent, "run_async", run_async)
    sent: list[dict] = []
    real = server._broadcast

    async def broadcast(event: dict) -> None:
        sent.append(dict(event))
        await real(event)

    monkeypatch.setattr(server, "_broadcast", broadcast)
    mode.store(stored)
    resp = sidecar_client.post("/run", json={"goal": "do it", "local_only": True})
    streamed = [json.loads(line[6:]) for line in resp.text.splitlines()
                if line.startswith("data: ")]
    assert streamed[0]["type"] == "run_start"
    for events in (streamed, sent):
        starts = [e for e in events if e["type"] == "run_start"]
        assert starts and all(e["mode"] == stored for e in starts)
    assert [a.mode for a in built] == [stored]


def test_backstop_reads_the_store_when_the_context_has_no_mode() -> None:
    reg, ran = recording(ToolSpec("poke", {}, "input", "reversible"),
                         ToolSpec("watch_app", {}, "screen", "read"))
    refused = BACKSTOP.format(label="Guide")
    for ctx in (AgentContext(), object(), None):
        mode.store("guide")
        assert reg.dispatch("poke", {}, ctx) == refused
        assert reg.dispatch("watch_app", {"then_goal": "x"}, ctx) == refused
        assert ran == []
        assert reg.dispatch("watch_app", None, ctx) == "did watch_app"     # it never raises
        mode.store("drive")
        assert reg.dispatch("poke", {}, ctx) == "did poke"
        ran.clear()
    mode.path().write_text("{")      # damaged
    assert reg.dispatch("poke", {}, AgentContext()) == BACKSTOP.format(label="Dry-run")
    assert reg.dispatch("nothing", {}, AgentContext()) == "Unknown tool: nothing"


# ---- a read tool that changes how it works ------------------------------------------------

def test_get_selected_text_does_not_copy_in_guide(monkeypatch) -> None:  # noqa: ANN001
    asked: list[bool] = []

    def selected(copy_fallback: bool = True, **_background: object) -> str:
        asked.append(copy_fallback)
        return ""

    monkeypatch.setattr(system, "get_selected_text", selected)
    reg = build_default_registry()
    for m in mode.MODES:
        borrower = None
        if m == "background":
            borrower = Borrower(wait_s=0)
            borrower.set_working_app({"name": "Notes", "pid": 1, "bundle": "x"})
        out = reg.dispatch("get_selected_text", {}, AgentContext(mode=m, borrower=borrower))
        assert out.startswith("Nothing is selected")
    assert dict(zip(mode.MODES, asked, strict=True)) == {
        "dry_run": False, "background": True, "drive": True, "guide": False}
    asked.clear()
    mode.store("guide")
    reg.dispatch("get_selected_text", {}, AgentContext())
    assert asked == [False]
