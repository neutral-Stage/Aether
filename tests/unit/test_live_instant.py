"""Instant commands in Live: carried out at once, without asking the brain."""
from __future__ import annotations

import asyncio

import pytest

from aether.live.approval import PendingConfirm
from aether.live.brain import Turn
from aether.live.instant import STOPPED

from tests.unit.test_live_session import PASSWORDS, run, settle

TOLD = "The user said: scroll down. Done without you: Scrolled down."


GONE = ("The user said: scroll down 3 pages. It was started and then stopped. "
        "Do not do it again.")


def wire(rig, answer="Scrolled down") -> list[str]:  # noqa: ANN001
    """Give the session instant commands that all end in ``answer``. Returns what they get."""
    asked: list[str] = []

    async def instant(text: str) -> str | None:
        asked.append(text)
        result = answer() if callable(answer) else answer
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, Exception):
            raise result
        return result

    rig.session.deps.instant = instant
    return asked


async def say(s, text: str) -> None:  # noqa: ANN001
    await s.on_speech_start()
    await s.on_turn(Turn(text))
    await settle()


# ---- turns ---------------------------------------------------------------------------------

def test_live_turn_scroll_is_instant() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig)
        await say(s, "scroll down")
        assert asked == ["scroll down"]
        assert not rig.calls("respond") and not rig.calls("capture")
        assert rig.calls("add_context") == [(TOLD, False)]
        assert rig.of("live.state")[-1] == {
            "type": "live.state", "state": "listening", "detail": "Scrolled down"}
        assert rig.states == ["listening", "hearing", "listening"]
        await say(s, "Scroll down.")     # the label goes out each time
        assert rig.states[-2:] == ["hearing", "listening"]
        assert rig.calls("add_context")[1] == (
            "The user said: Scroll down. Done without you: Scrolled down.", False)
        assert s.turns == 2
    run(scenario)


def test_live_turn_click_goes_to_the_brain() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig, None)
        await say(s, "click")
        assert asked == ["click"]
        assert len(rig.calls("respond")) == 1 and not rig.calls("add_context")
        assert all("detail" not in e for e in rig.of("live.state"))
    run(scenario)


def test_not_wired_goes_to_the_brain() -> None:
    async def scenario(rig, s) -> None:
        assert s.deps.instant is None
        await say(s, "scroll down")
        assert len(rig.calls("respond")) == 1
    run(scenario)


def test_an_instant_turn_restarts_the_idle_clock() -> None:
    async def scenario(rig, s) -> None:
        wire(rig)
        rig.now += 100
        await say(s, "scroll down")
        rig.now += 100
        await s.tick()
        assert not s.ended
        rig.now += 20
        await s.tick()
        assert s.ended
    run(scenario, idle_end_seconds=120)


def test_stop_and_end_phrases_win_over_instant() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig)
        await say(s, "stop")
        assert len(rig.calls("stop_all")) == 1
        await say(s, "goodbye")
        assert s.ended and asked == []
    run(scenario)


@pytest.mark.parametrize("waiting", ["confirmation", "question"])
def test_an_answer_wins_over_instant(waiting: str) -> None:
    """Its task is over here, so that nothing but the order keeps the runner out."""
    async def scenario(rig, s) -> None:
        asked = wire(rig)
        s.run_ids.add("r1")
        if waiting == "question":
            rig.question = ("q1", "r1")
            await say(s, "scroll down")
            assert rig.calls("resolve_question") == [("q1", "scroll down")]
        else:
            rig.confirm = PendingConfirm("c1", "r1", "Send it", {"impact": "write"},
                                         is_draft=False, is_grant=False)
            await s.confirm_prompt_done("c1")
            await say(s, "yes")
            assert rig.calls("resolve_confirmation") == [("c1", True)]
        assert asked == [] and not rig.calls("respond")
    run(scenario)


def test_no_instant_while_a_task_runs() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig, None)
        await s.on_tool_call("do_task", {"goal": "open notes"})
        asked.clear()
        await say(s, "scroll down")
        assert asked == [] and len(rig.calls("respond")) == 1
    run(scenario)


def test_blank_or_late_text_turns_do_not_call_instant() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig)
        await say(s, "  ")
        assert not rig.calls("respond")
        turn = Turn()
        await s.on_speech_start()
        await s.on_turn(turn)
        turn.set_text("scroll down")
        await settle()
        assert asked == [] and len(rig.calls("respond")) == 1
    run(scenario)


def test_text_that_lands_during_the_capture_is_late_too() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig)
        turn = Turn()

        async def capture() -> None:
            turn.set_text("scroll down")
        rig.on_capture = capture
        await s.on_turn(turn)
        assert asked == [] and len(rig.calls("respond")) == 1
    run(scenario)


def test_a_turn_that_was_talked_over_is_not_instant() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig)
        await s.on_speech_start()
        await s.on_speech_start()
        await s.on_turn(Turn("scroll down"))
        assert asked == [] and not rig.calls("respond")
        # Nor is the next one: its reply has to cover both.
        await s.on_turn(Turn("scroll down"))
        assert asked == [] and len(rig.calls("respond")) == 1
    run(scenario)


def test_a_command_does_not_swallow_the_question_before_it() -> None:
    async def scenario(rig, s) -> None:
        await say(s, "what is the weather")
        asked = wire(rig)
        await say(s, "scroll down")     # before any of the answer was heard
        assert asked == []
        assert len(rig.calls("respond")) == 2
    run(scenario)


def test_the_brain_is_told_once_nobody_talks() -> None:
    async def scenario(rig, s) -> None:
        gate = asyncio.Event()

        async def slow() -> str:
            await gate.wait()
            return "Scrolled down"
        wire(rig, slow)
        turn = asyncio.create_task(s.on_turn(Turn("scroll down")))
        await settle()
        await s.on_speech_start()
        gate.set()
        await turn
        await settle()
        assert not rig.calls("add_context") and not rig.calls("respond")
        await s.on_turn(Turn(""))
        await settle()
        assert rig.calls("add_context") == [(TOLD, False)] and not rig.calls("respond")
    run(scenario)


def test_a_typed_command_leaves_the_reply_going() -> None:
    async def scenario(rig, s) -> None:
        await say(s, "tell me a story")
        await s.on_audio(b"\0\0" * 2400, "item-1")
        wire(rig)
        await s.input_text("scroll down")
        assert rig.of("live.state")[-1] == {
            "type": "live.state", "state": "speaking", "detail": "Scrolled down"}
        assert not rig.calls("interrupt") and not rig.of("live.interrupt")
        assert not rig.calls("add_context")     # not during a reply
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [(TOLD, False)]
    run(scenario)


def test_a_reply_that_cuts_another_off_comes_with_what_was_held() -> None:
    """Without it "paste" would look unanswered, and the brain might paste again."""
    async def scenario(rig, s) -> None:
        await say(s, "tell me a story")
        await s.on_audio(b"\0\0" * 2400, "item-1")
        wire(rig, "Pasted")
        await s.input_text("paste")
        wire(rig, None)
        await say(s, "what time is it")
        note = "The user said: paste. Done without you: Pasted."
        assert rig.calls("respond") == [(None, ""), (None, note)]
        await s.on_reply_done()
        await settle()
        assert not rig.calls("add_context")     # told once
    run(scenario)


def test_what_is_said_during_a_command_is_answered_with_its_note() -> None:
    async def scenario(rig, s) -> None:
        gate = asyncio.Event()

        async def slow() -> str:
            await gate.wait()
            return "Scrolled down"
        wire(rig, slow)
        rig.window = PASSWORDS     # which has a note of its own
        command = asyncio.create_task(s.on_turn(Turn("scroll down")))
        await settle()
        await s.on_speech_start()
        gate.set()
        await command
        wire(rig, None)
        await s.on_turn(Turn("what time is it"))
        [(_, note)] = rig.calls("respond")
        assert note.startswith(TOLD + "\n") and "password manager" in note
        assert not rig.calls("add_context")
    run(scenario)


def test_noise_that_asks_again_brings_what_was_held() -> None:
    async def scenario(rig, s) -> None:
        await say(s, "what is the weather")
        wire(rig)
        await s.input_text("scroll down")       # the reply to come goes on
        await say(s, "")                        # cuts it, and asks for it again
        assert rig.calls("respond") == [(None, ""), (None, TOLD)]
    run(scenario)


def test_a_task_result_is_not_spoken_before_what_was_held() -> None:
    async def scenario(rig, s) -> None:
        await s.on_tool_call("do_task", {"goal": "open notes"})
        await say(s, "tell me a story")
        rig.handles[0].done.set_result("Notes is open.")
        await settle()
        wire(rig)
        await s.input_text("scroll down")
        assert not rig.calls("add_context")
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [
            (TOLD, False), ("Task finished: Notes is open.", True)]
    run(scenario)


def test_what_was_held_is_kept_when_the_reply_cannot_be_asked_for() -> None:
    async def scenario(rig, s) -> None:
        await say(s, "tell me a story")
        await s.on_audio(b"\0\0" * 2400, "item-1")
        wire(rig)
        await s.input_text("scroll down")
        wire(rig, None)
        rig.brain.fail = "respond"
        await say(s, "what time is it")
        assert rig.calls("add_context") == [(TOLD, False)]
    run(scenario)


def test_a_command_ended_by_stop_is_over_without_a_word() -> None:
    async def scenario(rig, s) -> None:
        wire(rig, STOPPED)
        await say(s, "scroll down 3 pages")
        assert not rig.calls("respond")
        assert rig.calls("add_context") == [(GONE, False)]
        assert s.state == "listening" and rig.states[-1] == "listening"
        assert all("detail" not in e for e in rig.of("live.state"))
    run(scenario)


def test_a_session_that_ends_meanwhile_asks_nothing() -> None:
    async def scenario(rig, s) -> None:
        async def ending() -> None:
            await s.end("stop")
        wire(rig, ending)
        await s.on_turn(Turn("scroll down"))
        assert not rig.calls("respond") and not rig.calls("capture")
    run(scenario)


def test_instant_error_is_no_match(caplog) -> None:  # noqa: ANN001
    async def scenario(rig, s) -> None:
        def warnings() -> int:
            return sum("no display" in r.getMessage() for r in caplog.records)

        results = iter([RuntimeError("no display"), RuntimeError("no display"), None,
                        RuntimeError("no display")])
        wire(rig, lambda: next(results))
        seen = []
        for n in range(1, 5):
            await say(s, "scroll down")
            assert len(rig.calls("respond")) == n
            await s.on_audio(b"\0\0", f"item-{n}")
            await s.on_reply_done()
            seen.append(warnings())
        assert seen == [1, 1, 1, 2] and not rig.of("error")     # once per streak
    run(scenario)


# ---- held notes ride on tool outputs ---------------------------------------------------------

async def paste_during_a_reply(rig, s) -> None:  # noqa: ANN001
    await say(s, "tell me a story")
    await s.on_audio(b"\0\0" * 2400, "item-1")
    wire(rig, "Pasted")
    await s.input_text("paste")
    wire(rig, None)


PASTED = "The user said: paste. Done without you: Pasted."


@pytest.mark.parametrize("name, args, begins", [
    ("look_at_screen", {}, "The screen could not be captured"),
    ("do_task", {"goal": "open notes"}, "The task has started"),
    ("stop_task", {}, "Stopped."),
    ("no_such_tool", {}, "Unknown tool")])
def test_a_tool_output_brings_what_was_held(name: str, args: dict, begins: str) -> None:
    """The brain goes on with its reply after a tool, without another `respond`."""
    async def scenario(rig, s) -> None:
        await paste_during_a_reply(rig, s)
        output = await s.on_tool_call(name, args)
        assert output.startswith(begins) and output.endswith(f"\n[note] {PASTED}")
        assert "[note]" not in await s.on_tool_call("look_at_screen", {})
        await s.on_reply_done()
        await settle()
        await say(s, "what time is it")
        assert rig.calls("respond")[1:] == [(None, "")] and not rig.calls("add_context")
    run(scenario)


def test_a_tool_that_fails_brings_what_was_held_too() -> None:
    async def scenario(rig, s) -> None:
        await paste_during_a_reply(rig, s)
        rig.png = RuntimeError("no display")
        output = await s.on_tool_call("look_at_screen", {})
        assert "no display" in output and output.endswith(f"\n[note] {PASTED}")
    run(scenario)


def test_a_tool_output_has_a_line_for_each_note() -> None:
    async def scenario(rig, s) -> None:
        await paste_during_a_reply(rig, s)
        wire(rig)
        await s.input_text("scroll down")
        output = await s.on_tool_call("look_at_screen", {})
        assert output.splitlines()[1:] == [f"[note] {PASTED}", f"[note] {TOLD}"]
    run(scenario)


def test_a_task_result_waits_for_its_own_reply_and_not_for_a_tool() -> None:
    async def scenario(rig, s) -> None:
        await s.on_tool_call("do_task", {"goal": "open notes"})
        await say(s, "tell me a story")
        rig.handles[0].done.set_result("Notes is open.")
        await settle()
        wire(rig)
        await s.input_text("scroll down")
        output = await s.on_tool_call("look_at_screen", {})
        assert TOLD in output and "Notes is open" not in output
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [("Task finished: Notes is open.", True)]
    run(scenario)


# ---- do_task ---------------------------------------------------------------------------------

def test_do_task_tries_instant_first() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig)
        assert await s.on_tool_call("do_task", {"goal": " scroll  down"}) == "Done: Scrolled down."
        assert asked == ["scroll down"] and not rig.goals and not s.run_ids
        assert s.state == "listening"
        await settle()
        assert not rig.calls("add_context")     # the tool output says it
        assert "Done:" in await s.on_tool_call("do_task", {"goal": "scroll down"})
    run(scenario)


@pytest.mark.parametrize("answer", [None, RuntimeError("no display")])
def test_do_task_falls_back_to_a_task(answer) -> None:  # noqa: ANN001
    async def scenario(rig, s) -> None:
        wire(rig, answer)
        assert "started" in await s.on_tool_call("do_task", {"goal": "open notes"})
        assert [goal for goal, _ in rig.goals] == ["open notes"]
    run(scenario)


def test_do_task_stopped_during_the_command_starts_no_task() -> None:
    async def scenario(rig, s) -> None:
        wire(rig, STOPPED)
        assert await s.on_tool_call("do_task", {"goal": "scroll down 3 pages"}) == "Stopped."
        assert not rig.goals
    run(scenario)


def test_do_task_does_not_try_while_a_task_runs_or_starts() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig, None)
        answers = await asyncio.gather(
            *(s.on_tool_call("do_task", {"goal": g}) for g in ("open notes", "scroll down")))
        assert "started" in answers[0] and "already" in answers[1]
        assert "already" in await s.on_tool_call("do_task", {"goal": "scroll down"})
        assert asked == ["open notes"]
    run(scenario)


def test_do_task_says_why_there_was_no_room() -> None:
    async def scenario(rig, s) -> None:
        rig.busy = True
        output = await s.on_tool_call("do_task", {"goal": "open notes"})
        assert "busy" in output and "not started" in output and "cap reached" in output
    run(scenario)


def test_no_command_runs_while_a_stop_is_under_way() -> None:
    async def scenario(rig, s) -> None:
        asked = wire(rig)
        rig.stop_gate = asyncio.Event()
        stopping = asyncio.create_task(s.on_tool_call("stop_task", {}))
        await settle()
        turn = asyncio.create_task(s.on_turn(Turn("scroll down")))
        await settle()
        assert asked == []
        rig.stop_gate.set()
        await asyncio.gather(stopping, turn)
        assert asked == [] and len(rig.calls("respond")) == 1
    run(scenario)
