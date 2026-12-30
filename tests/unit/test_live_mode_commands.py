"""The mode, changed by what is said or typed in Live. Speech and the model can only lower it."""
from __future__ import annotations

import asyncio

import pytest

from aether.core import mode
from aether.live.approval import PendingConfirm
from aether.live.brain import Turn

from . import test_live_pipeline_brain as pipeline
from . import test_live_realtime_brain as realtime
from .test_live_session import picture, run, settle

NOW_GUIDE = "Aether is now in Guide mode. Say so in one short sentence."
NOT_DRIVE = "Switching to Drive mode is not allowed by voice. Tell the user to use the menu."


class Modes:
    """``LiveDeps.set_mode`` with the real rule. Like the sidecar's, it stops the running tasks
    on a switch to a mode that does not act, and they have ended when it returns."""

    def __init__(self, rig, now: str = "guide") -> None:  # noqa: ANN001
        self.rig = rig
        self.now = now
        self.asked: list[tuple[str, str]] = []
        self.error: Exception | None = None
        self.gate: asyncio.Event | None = None     # holds up the stop
        self.slow_task = False     # the task has not ended when the switch is over
        self.finished = 0
        rig.session.deps.set_mode = self.set_mode

    async def set_mode(self, new: str, source: str) -> dict:
        self.asked.append((new, source))
        if self.error:
            raise self.error
        old = self.now
        if old != new and not mode.may_set(new, source):
            return {"mode": old, "changed": False, "allowed": False, "reply": mode.refused(new)}
        self.now = new
        if old != new and not mode.acts(new):
            for handle in self.rig.handles:
                if not (self.slow_task or handle.done.done()):
                    handle.done.set_result("Stopped.")
            if self.gate:
                await self.gate.wait()
        self.finished += 1
        return {"mode": new, "changed": old != new, "allowed": True, "reply": mode.reply(new)}


async def say(s, text: str) -> None:  # noqa: ANN001
    await s.on_speech_start()
    await s.on_turn(Turn(text))
    await settle()


def details(rig) -> list[str]:  # noqa: ANN001
    return [e["detail"] for e in rig.of("live.state") if "detail" in e]


# ---- turns ---------------------------------------------------------------------------------

def test_spoken_guide_mode_switches_and_tells_the_brain(tmp_path) -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        rig.png = picture(tmp_path / "a.png", 0)
        await say(s, "Switch to guide mode.")
        assert modes.asked == [("guide", "voice")] and modes.now == "guide"
        assert rig.calls("respond") == [(None, NOW_GUIDE)] and not rig.calls("capture")
        assert rig.of("live.state")[-1] == {
            "type": "live.state", "state": "thinking", "detail": "Guide"}
        assert not rig.calls("stop_all") and not rig.goals
        await s.on_reply_done()
        assert s.state == "listening"
    run(scenario)


def test_the_mode_that_is_on_already() -> None:
    async def scenario(rig, s) -> None:
        Modes(rig, "guide")
        await say(s, "guide mode")
        assert rig.calls("respond") == [
            (None, "Aether is already in Guide mode. Say so in one short sentence.")]
        assert details(rig) == ["Guide"]
    run(scenario)


@pytest.mark.parametrize("task", [False, True])
def test_drive_mode_said_in_drive(task) -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        if task:
            await s.on_tool_call("do_task", {"goal": "open notes"})
        await say(s, "drive mode")
        assert rig.calls("respond") == [
            (None, "Aether is already in Drive mode. Say so in one short sentence.")]
        assert modes.now == "drive" and details(rig) == ["Drive"]
        assert not any(h.done.done() for h in rig.handles)
    run(scenario)


@pytest.mark.parametrize("said, label", [("drive mode", "Drive"),
                                         ("background mode please", "Background")])
def test_spoken_drive_mode_is_refused_and_the_brain_is_told(said, label) -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "guide")
        await say(s, said)
        assert modes.asked == [(label.lower(), "voice")] and modes.now == "guide"
        assert rig.calls("respond") == [(None, NOT_DRIVE.replace("Drive", label))]
        assert details(rig) == ["Guide"]     # the mode in effect, not the one asked for
    run(scenario)


def test_typed_drive_mode_in_live_is_allowed() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "guide")
        await s.input_text("drive mode")
        assert modes.asked == [("drive", "typed")] and modes.now == "drive"
        assert rig.calls("respond") == [
            (None, "Aether is now in Drive mode. Say so in one short sentence.")]
        assert details(rig) == ["Drive"]
    run(scenario)


@pytest.mark.parametrize("source", ["wake", "menu", "something new"])
def test_wake_words_count_as_spoken(source) -> None:
    """Nobody types the first words, so no source makes them typed."""
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "guide")
        await s.start(source, "drive mode")
        assert modes.asked == [("drive", "voice")] and modes.now == "guide"
        assert rig.calls("respond") == [(None, NOT_DRIVE)]
        await s.input_text("drive mode")     # what is typed after them is typed
        assert modes.asked[-1] == ("drive", "typed") and modes.now == "drive"
    run(scenario)


def test_the_brains_keep_first_words_apart_from_typed_ones(monkeypatch) -> None:
    async def realtime_early(brain) -> None:
        await brain.user_text("drive mode", spoken=True)     # still connecting
        await brain.user_text("typed")

    async def both(rig, *_server) -> None:
        await rig.brain.user_text("drive mode", spoken=True)
        await rig.brain.user_text("typed")

    with monkeypatch.context() as patch:     # not `undo`, which drops the guards of conftest too
        _server, early = realtime.connect_slowly(patch, realtime_early)
    for sink in (early, realtime.play(both).sink, pipeline.play(both).sink):
        assert [(t.typed, t.spoken) for t in sink.turns] == [(True, True), (True, False)]
    assert Turn("said").spoken and not Turn("said").typed


@pytest.mark.parametrize("said, new", [("Guide mode.", "guide"), ("dry run mode", "dry_run")])
@pytest.mark.parametrize("typed", [False, True])
def test_a_mode_command_is_not_an_answer(said, new, typed) -> None:
    """Saying it during a task is how the user stops the task. The sidecar's stop closes the
    question (tests/integration/test_mode_commands.py)."""
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        await s.on_tool_call("do_task", {"goal": "open notes"})
        rig.question = ("q1", rig.handles[0].run_id)
        await (s.input_text(said) if typed else say(s, said))
        assert not rig.calls("resolve_question")
        assert modes.asked == [(new, "typed" if typed else "voice")] and modes.now == new
        assert rig.handles[0].done.result() == "Stopped."
        assert f"now in {mode.LABELS[new]} mode" in rig.calls("respond")[0][1]
    run(scenario)


def test_drive_mode_said_to_a_question_is_refused_and_leaves_it_open() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "background")
        s.run_ids.add("r1")
        rig.question = ("q1", "r1")
        await say(s, "drive mode")
        assert not rig.calls("resolve_question") and rig.question == ("q1", "r1")
        assert modes.asked == [("drive", "voice")] and modes.now == "background"
        assert rig.calls("respond") == [(None, NOT_DRIVE)]
        await say(s, "the blue one")     # which it still takes
        assert rig.calls("resolve_question") == [("q1", "the blue one")]
    run(scenario)


def test_a_confirmation_is_not_answered_by_a_mode_command() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        s.run_ids.add("r1")
        rig.confirm = PendingConfirm("c1", "r1", "Send it", {"impact": "write"},
                                     is_draft=False, is_grant=False)
        await s.confirm_prompt_done("c1")
        await say(s, "guide mode")
        assert not rig.calls("resolve_confirmation") and modes.now == "guide"
    run(scenario)


@pytest.mark.parametrize("broken", [False, True])
def test_a_mode_that_cannot_be_changed_leaves_an_ordinary_turn(broken) -> None:
    async def scenario(rig, s) -> None:
        if broken:
            Modes(rig).error = OSError("disk full")
        await say(s, "guide mode")
        assert rig.calls("respond") == [(None, "")] and rig.calls("capture")
        assert not details(rig) and not s.ended
        assert ["disk full" in e["message"] for e in rig.of("error")] == [True] * broken
    run(scenario)


def test_an_ordinary_turn_does_not_touch_the_mode() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        for text in ("what is guide mode?", "turn on dark mode", "is it in drive mode"):
            await say(s, text)
        assert modes.asked == [] and [n for _, n in rig.calls("respond")] == [""] * 3
    run(scenario)


def test_a_command_the_user_talked_on_after_counts_and_the_next_reply_knows() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        await s.on_speech_start()
        await s.on_speech_start()
        await s.on_turn(Turn("guide mode"))
        assert modes.now == "guide" and not rig.calls("respond")
        assert rig.of("live.state")[-1] == {
            "type": "live.state", "state": "hearing", "detail": "Guide"}
        await s.on_turn(Turn(""))     # only noise
        assert rig.calls("respond") == [(None, NOW_GUIDE)]
    run(scenario)


def test_talking_during_the_switch_keeps_the_note() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        modes.gate = asyncio.Event()
        turn = asyncio.create_task(say(s, "guide mode"))
        await settle()
        await s.on_speech_start()
        modes.gate.set()
        await turn
        assert not rig.calls("respond")
        await s.on_turn(Turn("what is this"))
        assert rig.calls("respond") == [(None, NOW_GUIDE)]
    run(scenario)


# ---- while a task runs -----------------------------------------------------------------------

@pytest.mark.parametrize("slow", [False, True])
def test_mode_command_during_a_running_task(slow) -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        modes.slow_task = slow
        await s.on_tool_call("do_task", {"goal": "open notes"})
        assert s.state == "working"
        await say(s, "guide mode")
        assert modes.asked == [("guide", "voice")]
        # The brain gets to know how the task ended, but does not speak up about it.
        [(_, note)] = rig.calls("respond")
        assert note.splitlines() == ["Task finished: Stopped."] * (not slow) + [NOW_GUIDE]
        await s.on_reply_done()
        if slow:
            assert not rig.calls("add_context")
            rig.handles[0].done.set_result("Stopped.")
        await settle()
        assert s._task is None and s.state == "listening"
        assert rig.calls("add_context") == [("Task finished: Stopped.", False)] * slow
        await s.on_tool_call("do_task", {"goal": "what is this"})     # the next one speaks again
        rig.handles[1].done.set_result("A note.")
        await settle()
        assert rig.calls("add_context")[-1] == ("Task finished: A note.", True)
    run(scenario)


def test_a_result_that_waited_is_not_spoken_after_the_switch() -> None:
    async def scenario(rig, s) -> None:
        Modes(rig, "drive")
        await s.on_tool_call("do_task", {"goal": "open notes"})
        await s.on_speech_start()
        rig.handles[0].done.set_result("Opened.")
        await settle()
        await s.on_turn(Turn("guide mode"))
        [(_, note)] = rig.calls("respond")
        assert note.splitlines() == ["Task finished: Opened.", NOW_GUIDE]
        await s.on_reply_done()
        await settle()
        assert not rig.calls("add_context")
    run(scenario)


@pytest.mark.parametrize("now, said", [("guide", "guide mode"), ("guide", "drive mode")])
def test_a_command_that_changes_nothing_leaves_the_task_alone(now, said) -> None:
    async def scenario(rig, s) -> None:
        Modes(rig, now)
        await s.on_tool_call("do_task", {"goal": "what is this"})
        await say(s, said)
        await s.on_reply_done()
        assert s.state == "working"
        rig.handles[0].done.set_result("A note.")
        await settle()
        assert rig.calls("add_context") == [("Task finished: A note.", True)]
    run(scenario)


def test_a_result_that_waited_is_still_spoken_when_nothing_changed() -> None:
    async def scenario(rig, s) -> None:
        Modes(rig, "guide")
        await s.on_tool_call("do_task", {"goal": "what is this"})
        await s.on_speech_start()
        rig.handles[0].done.set_result("A note.")
        await settle()
        await s.on_turn(Turn("guide mode"))
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [("Task finished: A note.", True)]
    run(scenario)


def test_a_switch_that_fails_half_way_does_not_have_the_stopped_task_spoken() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        modes.error = OSError("disk full")
        await s.on_tool_call("do_task", {"goal": "open notes"})
        await say(s, "guide mode")
        rig.handles[0].done.set_result("Stopped.")
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [("Task finished: Stopped.", False)]
    run(scenario)


def test_a_switch_while_a_task_is_starting_stops_it_too() -> None:
    async def scenario(rig, s) -> None:
        Modes(rig, "drive")
        start, gate = s.deps.start_task, asyncio.Event()

        async def slow_start(goal: str, session_id: str):  # noqa: ANN202
            await gate.wait()
            return await start(goal, session_id)
        s.deps.start_task = slow_start
        call = asyncio.create_task(s.on_tool_call("do_task", {"goal": "open notes"}))
        await settle()
        await say(s, "guide mode")
        gate.set()
        assert "stopped" in await call and len(rig.calls("stop_all")) == 1
    run(scenario)


# ---- late text -------------------------------------------------------------------------------

def test_late_text_mode_command() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        await s.on_tool_call("do_task", {"goal": "open notes"})
        turn = Turn()
        await s.on_speech_start()
        await s.on_turn(turn)
        turn.set_text("dry run mode")
        await settle()
        assert modes.asked == [("dry_run", "voice")] and modes.now == "dry_run"
        assert details(rig) == ["Dry-run"]
        # The model is answering those words already, so its next reply gets to know.
        assert rig.calls("respond") == [(None, "")] and not rig.calls("interrupt")
        assert not rig.calls("add_context") and s.state == "thinking"
        await s.on_reply_done()
        await settle()
        assert sorted(rig.calls("add_context")) == [
            ("Aether is now in Dry-run mode.", False), ("Task finished: Stopped.", False)]
        assert s.state == "listening"
    run(scenario)


def test_late_text_cannot_raise_the_mode() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "guide")
        turn = Turn()
        await s.on_turn(turn)
        turn.set_text("drive mode")
        await settle()
        await s.on_reply_done()
        await settle()
        assert modes.asked == [("drive", "voice")] and modes.now == "guide"
        assert rig.calls("add_context") == [(NOT_DRIVE, False)] and details(rig) == ["Guide"]
    run(scenario)


def test_text_that_lands_during_the_capture_is_a_command_too() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        turn = Turn()

        async def capture() -> None:
            turn.set_text("guide mode")
        rig.on_capture = capture
        await s.on_turn(turn)
        assert modes.asked == [("guide", "voice")]
        assert rig.calls("respond") == [(None, NOW_GUIDE)] and s.state == "thinking"
    run(scenario)


def test_ending_live_does_not_lose_a_switch_under_way() -> None:
    """Cut off between the two, the mode would be stored and the task go on acting."""
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        modes.gate = asyncio.Event()
        turn = Turn()
        await s.on_turn(turn)
        turn.set_text("guide mode")
        await settle()
        await s.end("user")
        await settle()
        modes.gate.set()
        await settle()
        assert modes.finished == 1
    run(scenario)


# ---- do_task ---------------------------------------------------------------------------------

def test_do_task_goal_cannot_raise_the_mode() -> None:
    async def scenario(rig, s) -> None:
        modes, instants = Modes(rig, "guide"), []

        async def instant(text: str) -> str:
            instants.append(text)
            return "Done"
        s.deps.instant = instant
        await s.input_text("hello")     # even in the reply to something typed
        instants.clear()
        for goal in ("drive mode", " Switch to  background mode. "):
            asked = mode.parse_command(goal)
            assert await s.on_tool_call("do_task", {"goal": goal}) == mode.refused(asked)
            assert modes.asked[-1] == (asked, "auto")
        assert modes.now == "guide" and not rig.goals and not instants
    run(scenario)


def test_do_task_goal_can_lower_the_mode() -> None:
    async def scenario(rig, s) -> None:
        modes = Modes(rig, "drive")
        await s.on_tool_call("do_task", {"goal": "open notes"})     # is no reason to refuse
        answer = await s.on_tool_call("do_task", {"goal": "guide mode"})
        # The output of a tool call always brings along what the brain does not know yet.
        assert answer.splitlines() == [mode.reply("guide"), "[note] Task finished: Stopped."]
        assert modes.asked == [("guide", "auto")]
        assert modes.now == "guide" and len(rig.goals) == 1
        await settle()
        assert not rig.calls("add_context") and s.state == "listening"
    run(scenario)


@pytest.mark.parametrize("broken", [False, True])
def test_do_task_starts_nothing_when_the_mode_cannot_be_changed(broken) -> None:
    async def scenario(rig, s) -> None:
        if broken:
            Modes(rig).error = OSError("disk full")
        answer = await s.on_tool_call("do_task", {"goal": "guide mode"})
        assert ("disk full" if broken else "menu") in answer and not rig.goals
    run(scenario)
