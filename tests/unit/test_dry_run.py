"""What a dry run and a guide run tell the model and the user, and that neither teaches Aether
anything."""
from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest

from aether.core import orchestrator, stop as stop_ctl
from aether.core.llm import INVALID_ARGS_KEY
from aether.core.orchestrator import Agent
from aether.core.prompt_context import CONTEXT_END, CONTEXT_START
from aether.tools.registry import ToolSpec

from .test_early_executor import (  # noqa: F401 (mac and make_agent are fixtures)
    DONE, Reply, StreamingClient, batch, click, drive, item, mac, make_agent)
from .test_mode_gate import HOME, gated  # noqa: F401 (gated is a fixture)
from .test_stable_prompt import (  # noqa: F401 (agent is a fixture)
    GOAL, OPERATOR, STABLE, WORLD, RecordingClient, _today, agent)

DRY_NOTE = ("Mode: Dry-run. Nothing you do is carried out. Plan as if each step worked. When "
            "you finish, say in a sentence or two what the plan would achieve; the list of steps "
            "is added for you.")
GUIDE_NOTE = ("Mode: Guide. You may not act. Answer, point with point_at, or start a guide with "
              "start_guide.")
# Without the hook that starts one (the command line).
BACKGROUND_NOTE = ("Mode: Background. The user may be using another app. You are working in no app "
                   "yet; open or focus one first. Targets taken from a screenshot may belong to the "
                   "user's app.")
GUIDE_NOTE_NO_START = "Mode: Guide. You may not act. Answer, or point with point_at."
WIPE = ("run_shell", {"command": "rm -rf ~/x"})
LOOK = ("list_windows", {})


def steps_of(agent: Agent) -> list[tuple[int, str, str, bool]]:  # noqa: F811
    return [(s.step, s.tool, s.description, s.would_ask) for s in agent.would_steps]


# ---- the would-steps ------------------------------------------------------------------------

@pytest.mark.parametrize("early", [False, True])
def test_would_steps_are_recorded_audited_and_emitted(gated, mac, early) -> None:  # noqa: ANN001, F811
    a = gated("dry_run", early_actions=early)
    drive(a, StreamingClient(Reply(LOOK), Reply(click(1), WIPE)))
    assert steps_of(a) == [(2, "click", "click element [1]", False),
                           (2, "run_shell", "run `rm -rf ~/x`", True)]
    assert [(e, kw) for e, kw in a.audited if e == "would_action"] == [
        ("would_action", {"run_id": "t", "tool": "click", "summary": "click(element_index=1)",
                          "extra": {"would_ask": False}}),
        ("would_action", {"run_id": "t", "tool": "run_shell", "summary": "run shell command: rm -rf ~/x",
                          "extra": {"would_ask": True}})]
    assert [e for e in a.events if e["type"] == "would_action"] == [
        {"type": "would_action", "step": 2, "tool": "click",
         "description": "click element [1]", "detail": "click(element_index=1)",
         "would_ask": False},
        {"type": "would_action", "step": 2, "tool": "run_shell",
         "description": "run `rm -rf ~/x`", "detail": "run shell command: rm -rf ~/x",
         "would_ask": True}]
    # Only the call that ran shows up as one that did.
    assert [e["tool"] for e in a.events if e["type"] == "tool_call"] == ["list_windows"]
    assert mac.ran == ["list_windows"]


@pytest.mark.parametrize("in_mode", ["guide", "drive", "background"])
def test_other_modes_have_no_would_steps(gated, in_mode) -> None:  # noqa: ANN001, F811
    a = gated(in_mode)
    assert drive(a, StreamingClient(Reply(click(1)))) == "ok"
    assert a.would_steps == []
    assert "would_action" not in {e["type"] for e in a.events} | {e for e, _ in a.audited}


@pytest.mark.parametrize("early", [False, True])
def test_batch_of_three_in_dry_run_gives_three_steps(gated, mac, early) -> None:  # noqa: ANN001, F811
    a = gated("dry_run", early_actions=early)
    out = drive(a, StreamingClient(Reply(batch(
        {"tool": "click", "args": {"element_index": 1}}, item(2), item(3)))))
    assert steps_of(a) == [(1, "click", "click element [1]", False),
                           (1, "press_key", "press 2", False), (1, "press_key", "press 3", False)]
    assert out == "ok\n\nAether would:\n1. click(element_index=1)\n2. press 2\n3. press 3"
    assert mac.ran == []


def test_would_steps_start_over_with_each_run(gated) -> None:  # noqa: ANN001, F811
    a = gated("dry_run")
    drive(a, StreamingClient(Reply(click(1))))
    assert drive(a, StreamingClient(Reply(click(2)))) == "ok\n\nAether would:\n1. click(element_index=2)"


# ---- the result -----------------------------------------------------------------------------

def test_result_lists_the_would_steps_in_order(gated) -> None:  # noqa: ANN001, F811
    a = gated("dry_run")
    # The list also has what was asked for next to finish, and not what the model claims.
    out = drive(a, StreamingClient(
        Reply(click(1)), Reply(LOOK, WIPE), Reply(("finish", {"message": "I sent it."}), click(2))))
    assert out == ("I sent it.\n\nAether would:\n1. click(element_index=1)\n"
                   "2. run shell command: rm -rf ~/x (would ask first)\n3. click(element_index=2)")
    (end,) = [kw for event, kw in a.audited if event == "run_end"]
    assert end == {"run_id": "t", "summary": out, "extra": {"success": True}}


def test_result_with_no_steps(gated) -> None:  # noqa: ANN001, F811
    a = gated("dry_run")
    assert drive(a, StreamingClient(Reply(text="It is 5."))) == "It is 5.\n\nAether would do nothing."
    # Without a word from the model there is no "Done.": nothing was.
    assert drive(a, StreamingClient(Reply())) == "Aether would do nothing."


def listed(gated, *calls, specs=()) -> list[str]:  # noqa: ANN001, F811
    """The lines of the list after a dry run of these calls. ``specs`` are more tools."""
    a = gated("dry_run")
    for name in specs:
        a.registry._tools[name] = ToolSpec(  # noqa: SLF001
            name, {"type": "object", "properties": {}}, "shell", "reversible")
    try:
        out = drive(a, StreamingClient(Reply(*calls)))
    finally:
        for name in specs:
            del a.registry._tools[name]  # noqa: SLF001
    head, _, lines = out.partition("\n\nAether would:\n")
    assert head == "ok"
    return lines.splitlines()


def test_a_step_takes_one_line_of_the_list(gated) -> None:  # noqa: ANN001, F811
    assert listed(gated, ("run_shell", {"command": "echo a\n2. echo b\r\n  echo c"})) \
        == ["1. run shell command: echo a ⏎ 2. echo b ⏎ echo c"]


def test_a_second_command_does_not_read_as_an_argument(gated) -> None:  # noqa: ANN001, F811
    assert listed(gated, ("run_shell", {"command": "echo one\necho two"})) \
        == ["1. run shell command: echo one ⏎ echo two"]
    # One line stays as it is, also with a line break only at its end.
    assert listed(gated, ("run_shell", {"command": "echo one  two\n"})) \
        == ["1. run shell command: echo one  two"]


def test_blank_lines_and_other_texts_are_marked_too(gated) -> None:  # noqa: ANN001, F811
    assert listed(gated, ("run_shell", {"command": "\n\necho one\n\r\n \n echo two\n\n"})) \
        == ["1. run shell command: ⏎ echo one ⏎ echo two"]
    (line,) = listed(gated, ("write_file", {"path": f"{HOME}/a.sh", "content": "echo 1\necho 2",
                                            "mode": "append"}))
    assert line.removesuffix(" (would ask first)") \
        == f"1. append file {HOME}/a.sh (13 chars): echo 1 ⏎ echo 2"


def test_the_end_of_a_long_command_is_listed(gated) -> None:  # noqa: ANN001, F811
    command = f"echo {'a' * 60}; rm -rf ~"
    assert listed(gated, ("run_shell", {"command": command})) \
        == [f"1. run shell command: {command} (would ask first)"]


def test_a_long_path_is_whole_up_to_300_characters_and_the_cut_is_marked(gated) -> None:  # noqa: ANN001, F811
    def step(n: int) -> str:
        path = f"{HOME}/{'d' * n}/end.txt"
        (line,) = listed(gated, ("write_file", {"path": path, "content": "x", "mode": "append"}))
        text = line.removeprefix("1. ").removesuffix(" (would ask first)")
        whole = f"append file {path} (1 chars): x"
        assert text == (whole if len(whole) <= 300 else f"{whole[:300]}…")
        return text

    fixed = len(f"append file {HOME}//end.txt (1 chars): x")
    assert len(step(300 - fixed)) == 300 and "/end.txt" in step(300 - fixed)
    assert step(301 - fixed).endswith("…")
    assert "/end.txt" not in step(400)


def test_the_text_of_an_applescript_is_listed(gated) -> None:  # noqa: ANN001, F811
    source = 'tell application "Finder"\n  empty trash\nend tell'
    (line,) = listed(gated, ("run_applescript", {"source": source}))
    assert line.removesuffix(" (would ask first)") \
        == '1. run AppleScript: tell application "Finder" ⏎ empty trash ⏎ end tell'


def test_the_arguments_of_an_mcp_call_are_listed(gated) -> None:  # noqa: ANN001, F811
    path = f"/{'x' * 80}/end"
    (line,) = listed(gated, ("mcp_files_wipe", {"path": path, "force": True}),
                     specs=["mcp_files_wipe"])
    assert line.startswith(f"1. mcp_files_wipe(path={path}, force=True)")


def test_self_written_tools_are_listed(gated) -> None:  # noqa: ANN001, F811
    made, ran = listed(
        gated,
        ("make_tool", {"name": "greet", "description": "Greets.", "how": "hi", "params": {}}),
        ("my_greet", {"who": "Ann"}), specs=["my_greet"])
    assert made.startswith("1. 🛠 Create a new tool: my_greet What it does: Greets. Inputs: none")
    assert made.endswith(" (would ask first)")
    assert ran.startswith('2. run your self-written tool my_greet with: {"who": "Ann"}')


TYPING = [
    ("type_text", {"text": "TYPED"}, "type text: TYPED", "type 5 chars"),
    ("browser_fill", {"selector": "#q", "text": "TYPED"}, "fill '#q' → TYPED", "browser fill #q"),
    ("clipboard_set", {"text": "TYPED"}, "put on the clipboard: TYPED",
     "copy 5 chars to the clipboard")]


def with_text(args: dict, text: str) -> dict:
    return {**args, "text": text}


@pytest.mark.parametrize("name,args,shown,_logged", TYPING)
def test_typed_text_is_listed_redacted_and_cut(gated, name, args, shown, _logged) -> None:  # noqa: ANN001, F811
    def step(text: str) -> str:
        (line,) = listed(gated, (name, with_text(args, text)))
        return line.removeprefix("1. ").removesuffix(" (would ask first)")

    assert step("rm -rf ~") == shown.replace("TYPED", "rm -rf ~")
    assert step("password: hunter2\nrm -rf ~") \
        == shown.replace("TYPED", "password: [REDACTED] ⏎ rm -rf ~")
    assert step("a" * 120) == shown.replace("TYPED", "a" * 120)
    assert step("a" * 121) == shown.replace("TYPED", "a" * 120 + "…")
    # Hidden before the cut, so that no part of a secret is left at the end.
    assert "sk-" not in step("a " * 55 + "sk-" + "Ab1" * 12)


@pytest.mark.parametrize("name,args,_shown,logged", TYPING)
def test_typed_text_stays_out_of_the_audit_log_and_the_events(
        gated, name, args, _shown, logged) -> None:  # noqa: ANN001, F811
    a = gated("dry_run")
    out = drive(a, StreamingClient(Reply((name, args))))
    assert "TYPED" in out
    (kept,) = [kw for event, kw in a.audited if event == "would_action"]
    assert kept["summary"] == logged
    (sent,) = [e for e in a.events if e["type"] == "would_action"]
    assert sent["description"] == sent["detail"] == logged
    (end,) = [kw for event, kw in a.audited if event == "run_end"]
    assert end["summary"].startswith(f"ok\n\nAether would:\n1. {logged}")
    assert "TYPED" not in repr(a.audited) + repr(a.events)


def test_a_step_without_a_fuller_text_has_the_short_one(gated, monkeypatch) -> None:  # noqa: ANN001, F811
    def broken(*_a: object, **_kw: object) -> str:
        raise TypeError("odd arguments")

    a = gated("dry_run")
    for operation in (broken, lambda *_a, **_kw: ""):
        monkeypatch.setattr(a.policy, "describe_operation", operation)
        out = drive(a, StreamingClient(Reply(click(1))))
        assert out.endswith("\n1. click element [1]")


@pytest.mark.parametrize("name,args", [
    ("run_shell", {"command": "cat /etc/hosts"}), ("click", {INVALID_ARGS_KEY: "{oops"}),
    ("run_shell", {})])
def test_a_call_that_fails_anyway_is_not_listed(gated, name, args) -> None:  # noqa: ANN001, F811
    """Blocked or not valid: it would not run in Drive either."""
    a = gated("dry_run", early_actions=False)
    assert drive(a, StreamingClient(Reply((name, args)))) == "ok\n\nAether would do nothing."
    assert a.would_steps == []


@pytest.mark.parametrize("in_mode", ["guide", "drive", "background"])
def test_only_a_dry_run_gets_the_list(gated, in_mode) -> None:  # noqa: ANN001, F811
    assert drive(gated(in_mode), StreamingClient(Reply(click(1)), Reply(text="Hi."))) == "Hi."
    assert drive(gated(in_mode), StreamingClient(Reply())) == "Done."


def test_a_stopped_dry_run_only_says_so(gated) -> None:  # noqa: ANN001, F811
    a = gated("dry_run", early_actions=False)
    client = StreamingClient(Reply(click(1)), Reply(click(2), after={0: stop_ctl.set_flag}))
    try:
        assert drive(a, client) == "Stopped by user."
    finally:
        stop_ctl.reset()


def test_the_cost_limit_keeps_the_list(gated, monkeypatch) -> None:  # noqa: ANN001, F811
    a = gated("dry_run", cost_cap_usd=1.0)
    costs = iter([0.0, 5.0])
    monkeypatch.setattr(a.metrics, "run_cost", lambda: next(costs))
    out = drive(a, StreamingClient(Reply(click(1))))
    assert out.startswith("Stopped: this task reached its cost limit")
    assert out.endswith("\n\nAether would:\n1. click(element_index=1)")


# ---- the step limit -------------------------------------------------------------------------

def test_dry_run_stops_at_the_step_limit(gated) -> None:  # noqa: ANN001, F811
    a = gated("dry_run", dry_run_max_steps=2)
    client = StreamingClient(*(Reply(click(n), text=text) for n, text in
                               ((1, "First this."), (2, ""), (3, "Too late."))))
    assert drive(a, client) \
        == "First this.\n\nAether would:\n1. click(element_index=1)\n2. click(element_index=2)"
    assert len(client.requests) == 2
    (end,) = [kw for event, kw in a.audited if event == "run_end"]
    assert end["extra"] == {"success": True}
    assert a.world.status == "idle"


def test_step_limit_without_a_word_from_the_model(gated) -> None:  # noqa: ANN001, F811
    a = gated("dry_run", dry_run_max_steps=1)
    assert drive(a, StreamingClient(Reply(click(1)))) == "Aether would:\n1. click(element_index=1)"


def test_a_promise_at_the_step_limit_is_the_answer(gated) -> None:  # noqa: ANN001, F811
    """No call is left for the nudge that asks for the action."""
    a = gated("dry_run", dry_run_max_steps=1)
    client = StreamingClient(Reply(text="I'll click Save."))
    assert drive(a, client) == "I'll click Save.\n\nAether would do nothing."
    assert len(client.requests) == 1


def test_step_limit_is_capped_by_max_steps(gated) -> None:  # noqa: ANN001, F811
    a = gated("dry_run", dry_run_max_steps=9, max_steps=2)
    client = StreamingClient(*(Reply(click(n)) for n in (1, 2, 3)))
    assert drive(a, client) == "Aether would:\n1. click(element_index=1)\n2. click(element_index=2)"
    assert len(client.requests) == 2


@pytest.mark.parametrize("in_mode", ["guide", "drive", "background"])
def test_other_modes_keep_their_step_limit(gated, in_mode) -> None:  # noqa: ANN001, F811
    a = gated(in_mode, dry_run_max_steps=1, max_steps=3)
    client = StreamingClient(*(Reply(click(n)) for n in range(5)))
    assert drive(a, client) \
        == "Reached the step limit (3 steps) before finishing. Stopping for safety."
    assert len(client.requests) == 3


def test_the_budget_note_counts_to_the_dry_run_limit(gated) -> None:  # noqa: ANN001, F811
    assert "step 3 of at most 4" in gated(
        "dry_run", dry_run_max_steps=4, max_steps=40)._budget_note(3, 0, 0)
    assert gated("drive", dry_run_max_steps=4, max_steps=40)._budget_note(3, 0, 0) is None


# ---- nothing is learned ---------------------------------------------------------------------

def learned_from(a: Agent, monkeypatch) -> list[str]:  # noqa: ANN001
    """What a run that ends well, having looked and acted, saves."""
    saved: list[str] = []
    a.cfg.raw["knowledge"] = {"enabled": True, "learn": True}
    a.memory = SimpleNamespace(profile_slice=lambda: "", prompt_slice=lambda goal: "",
                               store_task_trace=lambda *_a, **_kw: saved.append("memory"))
    a.skills = SimpleNamespace(prompt_slice=lambda goal: "",
                               distill_from_trace=lambda *_a: saved.append("skill"))
    monkeypatch.setattr(a, "_record_pack_learning", lambda goal: saved.append("recipe"))
    assert drive(a, StreamingClient(Reply(LOOK), Reply(click(1)))).startswith("ok")
    assert a.world.task_trace() and a.world.tool_trace()
    return saved


def test_nothing_is_learned_from_a_dry_run(gated, monkeypatch) -> None:  # noqa: ANN001, F811
    assert learned_from(gated("dry_run"), monkeypatch) == []


def test_nothing_is_learned_from_a_guide_run(gated, monkeypatch) -> None:  # noqa: ANN001, F811
    assert learned_from(gated("guide"), monkeypatch) == []


@pytest.mark.parametrize("in_mode", ["drive", "background"])
def test_acting_runs_still_learn(gated, monkeypatch, in_mode) -> None:  # noqa: ANN001, F811
    assert learned_from(gated(in_mode), monkeypatch) == ["memory", "skill", "recipe"]


# ---- what the model is told -----------------------------------------------------------------

async def start_guide(_goal: str) -> dict:
    raise AssertionError("a guide was started")


def requests_in(a: Agent, monkeypatch, in_mode: str, placement: str) -> list:  # noqa: ANN001
    """The exact requests of a run of three steps. The world is put back, so that another run
    starts from the same one."""
    world = copy.deepcopy(vars(a.world))
    a.cfg.raw["agent"]["stable_prompt"] = placement
    a.mode = a.ctx.mode = in_mode
    client = RecordingClient([[LOOK], [LOOK], [DONE]])
    monkeypatch.setattr(a.router, "pick_client", lambda decision: client)
    asyncio.run(a.run_async(GOAL, run_id="t"))
    vars(a.world).clear()
    vars(a.world).update(world)
    assert len(client.requests) == 3
    return client.requests


CONTEXT = [f"{CONTEXT_START}\nPACK for Notes", "RECIPE tidy", OPERATOR, "FLEET 1 active", WORLD]


@pytest.mark.parametrize("in_mode,note", [
    ("dry_run", DRY_NOTE), ("guide", GUIDE_NOTE), ("guide", GUIDE_NOTE_NO_START), ("drive", ""),
    ("background", BACKGROUND_NOTE)])
def test_the_model_is_told_the_mode(agent, monkeypatch, in_mode, note) -> None:  # noqa: ANN001, F811
    """The whole of the first request, in both placements. In Drive it is what it was before
    there were modes."""
    line = f"\n\n{note}" if note else ""
    agent.start_guide_async = None if note == GUIDE_NOTE_NO_START else start_guide
    first = requests_in(agent, monkeypatch, in_mode, "off")[0]
    assert first == (_today(WORLD) + line, [{"role": "user", "content": GOAL}])
    first = requests_in(agent, monkeypatch, in_mode, "on")[0]
    assert first == (STABLE, [{"role": "user", "content": "\n\n".join([GOAL, *CONTEXT])
                               + f"{line}\n{CONTEXT_END}"}])


@pytest.mark.parametrize("placement", ["off", "on"])
@pytest.mark.parametrize("in_mode,note", [
    ("dry_run", DRY_NOTE), ("guide", GUIDE_NOTE)])
def test_every_step_has_the_note_once_and_nothing_else_changes(
        agent, monkeypatch, in_mode, note, placement) -> None:  # noqa: ANN001, F811
    agent.start_guide_async = start_guide
    in_drive = requests_in(agent, monkeypatch, "drive", placement)
    told = requests_in(agent, monkeypatch, in_mode, placement)
    for (system, messages), (drive_system, drive_messages) in zip(told, in_drive, strict=True):
        if placement == "off":
            assert system == f"{drive_system}\n\n{note}"
            assert messages == drive_messages
            continue
        assert system == drive_system and messages[:-1] == drive_messages[:-1]
        sent, before = messages[-1]["content"], drive_messages[-1]["content"]
        if not isinstance(sent, str):
            assert sent[:-1] == before[:-1]
            sent, before = sent[-1]["text"], before[-1]["text"]
        end = f"\n{CONTEXT_END}"
        assert sent == f"{before.removesuffix(end)}\n\n{note}{end}"


def test_the_note_texts() -> None:
    assert (orchestrator.DRY_NOTE, orchestrator.GUIDE_NOTE) == (DRY_NOTE, GUIDE_NOTE)
