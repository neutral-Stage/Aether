"""LiveSession: when a turn answers a waiting confirmation or question, and when it must not."""
from __future__ import annotations

import asyncio

import pytest

from aether.live import session as session_mod
from aether.live.approval import PendingConfirm
from aether.live.brain import Turn
from sidecar import questions

from .test_live_session import Rig, run, settle

WRITE = {"impact": "write"}


def confirm(request_id: str = "c1", *, run_id: str = "run-1", meta: dict | None = None,
            **kind) -> PendingConfirm:
    return PendingConfirm(request_id, run_id, "Send the mail to Sam", meta or WRITE,
                          is_draft=kind.get("is_draft", False), is_grant=False)


async def with_task(rig: Rig) -> None:
    """Have the session start the task "run-1"."""
    await rig.session.on_tool_call("do_task", {"goal": "mail Sam"})


async def ask(rig: Rig, pending: PendingConfirm | None = None, *, prompt_done: bool = True) -> None:
    """A confirmation of the session's own task is waiting."""
    await with_task(rig)
    rig.confirm = pending or confirm()
    if prompt_done:
        await rig.session.confirm_prompt_done(rig.confirm.request_id)


async def say(rig: Rig, turn: Turn | str) -> None:
    """Speak a whole turn: it starts, and is committed."""
    await rig.session.on_speech_start()
    await rig.session.on_turn(Turn(turn) if isinstance(turn, str) else turn)


def answers(rig: Rig) -> list[tuple]:
    return rig.calls("resolve_confirmation")


# ---- a yes or no that counts ---------------------------------------------------------------

@pytest.mark.parametrize("spoken_draft", [False, True])
def test_voice_yes_approves_own_task_after_prompt(spoken_draft) -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, confirm(is_draft=spoken_draft, meta={"impact": "destructive"}))
        await say(rig, "Yes, please.")
        await settle()
        assert answers(rig) == [("c1", True)] and not rig.calls("respond")
        assert rig.calls("add_context") == [("The user approved: Send the mail to Sam", False)]
        assert not s.confirms.prompts_done and s.state == "working"
    run(scenario)


def test_voice_no_declines() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        await say(rig, "no")
        await settle()
        assert answers(rig) == [("c1", False)] and not rig.calls("respond")
        assert rig.calls("add_context") == [("The user declined: Send the mail to Sam", False)]
    run(scenario)


@pytest.mark.parametrize("said, approved", [("yes", True), ("no", False)])
def test_typed_answer_counts_under_the_same_gate(said, approved) -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, prompt_done=False)
        await s.input_text(said)
        assert not answers(rig) and len(rig.calls("respond")) == 1
        await s.confirm_prompt_done("c1")
        await s.input_text(said)
        assert answers(rig) == [("c1", approved)] and len(rig.calls("respond")) == 1
    run(scenario)


def test_answer_that_comes_too_late_is_handled_quietly() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        await s.on_speech_start()
        rig.confirm = None     # clicked while the user was saying it
        await s.on_turn(Turn("yes"))
        await settle()
        assert answers(rig) == [("c1", True)]
        assert not rig.calls("respond") and not rig.calls("add_context") and not rig.of("error")
    run(scenario)


# ---- a yes or no that must not count ----------------------------------------------------------

@pytest.mark.parametrize("said", ["yes", "no"])
def test_voice_yes_ignored_before_prompt_done(said) -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, prompt_done=False)
        await s.confirm_prompt_done("another")
        await say(rig, said)
        assert not answers(rig) and len(rig.calls("respond")) == 1
    run(scenario)


def test_yes_begun_before_the_prompt_was_done_does_not_count() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, prompt_done=False)
        await s.on_speech_start()
        await s.confirm_prompt_done("c1")
        await s.on_turn(Turn("yes"))
        assert not answers(rig) and len(rig.calls("respond")) == 1
        await say(rig, "yes")
        assert answers(rig) == [("c1", True)]
    run(scenario)


def test_yes_held_up_behind_another_turn_does_not_answer_a_later_confirmation() -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        gate = asyncio.Event()

        async def slow_capture() -> None:
            await gate.wait()
        rig.on_capture = slow_capture
        turns = [asyncio.create_task(say(rig, t)) for t in ("what is this", "yes")]
        await settle()
        rig.confirm = confirm()
        await s.confirm_prompt_done("c1")
        gate.set()
        await asyncio.gather(*turns)
        # One reply for both: the first turn was talked over.
        assert not answers(rig) and len(rig.calls("respond")) == 1
    run(scenario)


def test_late_yes_does_not_answer_the_confirmation_that_came_next() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        turn = Turn()
        waiting = asyncio.create_task(say(rig, turn))
        await settle()
        rig.confirm = confirm("c2")
        await s.confirm_prompt_done("c2")
        turn.set_text("yes")
        await waiting
        assert answers(rig) == [("c1", True)]     # the one it was said to, now gone
        assert rig.confirm is not None and not rig.calls("respond")
    run(scenario)


def test_yes_begun_during_the_prompt_does_not_count_when_more_speech_follows() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, prompt_done=False)
        await s.on_speech_start()     # "yes", during the prompt
        await s.confirm_prompt_done("c1")
        await s.on_speech_start()     # something else, before the text of the first is there
        await s.on_turn(Turn("yes"))
        assert not answers(rig)
        await s.on_turn(Turn("yes"))     # this one began after the prompt
        assert answers(rig) == [("c1", True)]
    run(scenario)


def test_each_speech_answers_only_what_was_open_when_it_began() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, prompt_done=False)
        await s.on_speech_start()
        await s.on_speech_start()
        await s.confirm_prompt_done("c1")
        for _ in range(2):
            await s.on_turn(Turn("yes"))
        assert not answers(rig)
    run(scenario)


def test_turn_without_a_speech_start_answers_nothing() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        rig.question = ("q1", "run-1")
        await s.on_turn(Turn("yes"))
        assert not answers(rig) and not rig.calls("resolve_question")
        assert len(rig.calls("respond")) == 1
    run(scenario)


@pytest.mark.parametrize("what", ["confirm", "question"])
@pytest.mark.parametrize("committed", [False, True])
def test_talked_over_answer_does_not_count(what, committed) -> None:
    """"Yes... wait, no", with the text of the "yes" landing after the user went on."""
    async def scenario(rig, s) -> None:
        if what == "confirm":
            await ask(rig)
        else:
            await with_task(rig)
            rig.question = ("q1", "run-1")
        turn = Turn()
        await s.on_speech_start()
        if committed:     # realtime: the turn comes first, then its text
            first = asyncio.create_task(s.on_turn(turn))
            await settle()
            await s.on_speech_start()
            turn.set_text("yes")
            await first
        else:             # pipeline: the turn comes with its text
            await s.on_speech_start()
            await s.on_turn(Turn("yes"))
        assert not answers(rig) and not rig.calls("resolve_question")
        await s.on_turn(Turn("wait, tell me more" if what == "confirm" else "the blue one"))
        assert not answers(rig)
        assert rig.calls("resolve_question") == ([("q1", "the blue one")] if what == "question"
                                                 else [])
    run(scenario)


CLICK_ONLY = [
    ("most", {"impact": "write", "money": True}),
    ("most", {"impact": "write", "injection": True}),
    ("most", {"impact": "write", "rule_of_two": True}),
    ("safe", {"impact": "destructive"}),
    ("most", {"voice_ok": True}),                            # impact unknown
    ("safe", {"impact": "destructive", "voice_ok": True}),   # what an event says is not asked
]


@pytest.mark.parametrize("level, meta", CLICK_ONLY)
@pytest.mark.parametrize("said", ["yes", "no"])
def test_click_only_confirmations_ignore_voice(level, meta, said) -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, confirm(meta=meta))
        await say(rig, said)
        assert not answers(rig) and len(rig.calls("respond")) == 1
    run(scenario, voice_approval=level)


def test_other_sessions_confirmation_is_not_touched() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, confirm(run_id="someone-else"))
        await say(rig, "yes")
        # Not even if the lookup hands over one it was not asked for.
        s.deps.pending_confirmation = lambda _run_ids: rig.confirm
        await say(rig, "yes")
        await s.tick()
        await settle()
        assert not answers(rig) and len(rig.calls("respond")) == 2
        assert not rig.calls("add_context")
    run(scenario)


def test_failing_lookup_means_nothing_is_approved() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)

        def broken(_run_ids):
            raise RuntimeError("lookup broke")
        s.deps.pending_confirmation = broken
        await say(rig, "yes")
        await s.tick()
        assert not answers(rig) and len(rig.calls("respond")) == 1 and not s.ended
    run(scenario)


def test_failing_lookup_is_logged_once_per_streak(caplog) -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        works = s.deps.pending_confirmation

        def broken(_run_ids):
            raise RuntimeError("lookup broke")
        for streak in (1, 2):
            s.deps.pending_confirmation = broken
            for _ in range(3):
                await s.tick()
            assert caplog.text.count("lookup broke") == streak
            s.deps.pending_confirmation = works
            await s.tick()
    run(scenario)


@pytest.mark.parametrize("said", ["read it back to me", "yes but change the title", "I know"])
def test_non_yes_no_is_a_normal_turn_and_keeps_waiting(said) -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        await say(rig, said)
        assert len(rig.calls("respond")) == 1 and not answers(rig)
        await say(rig, "yes")
        assert answers(rig) == [("c1", True)]
    run(scenario)


def test_stop_while_a_confirmation_waits_stops_and_answers_nothing() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        await say(rig, "stop")
        assert len(rig.calls("stop_all")) == 1
        assert not answers(rig) and not rig.calls("respond") and not s.ended
    run(scenario)


# ---- a speech whose turn does not come --------------------------------------------------------

def test_hearing_without_a_turn_ends_after_a_while() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        rig.now += session_mod.HEARING_SECONDS
        await s.tick()
        assert s.state == "hearing"
        rig.now += 1
        await s.tick()
        assert s.state == "listening" and rig.states[-1] == "listening" and not s.ended
        # The idle clock starts here, so that Live does not end on somebody who is talking.
        rig.now += 119
        await s.tick()
        assert not s.ended
        rig.now += 1
        await s.tick()
        assert s.ended
    assert session_mod.HEARING_SECONDS == 90.0
    run(scenario)


def test_a_turn_restarts_the_hearing_clock() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        rig.now += 60
        await s.on_speech_start()
        await s.on_turn(Turn("first"))
        rig.now += 60
        await s.tick()
        assert s.state == "hearing"
        rig.now += 31
        await s.tick()
        assert s.state == "listening"
    run(scenario)


async def give_up_hearing(rig: Rig) -> None:
    """A speech starts, with nothing open to it, and no turn comes for it in time."""
    await rig.session.on_speech_start()
    rig.now += session_mod.HEARING_SECONDS + 1
    await rig.session.tick()


@pytest.mark.parametrize("prompt_done", [False, True])
def test_late_turn_answers_nothing_and_the_next_yes_still_counts(prompt_done) -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, prompt_done=prompt_done)     # done: the lost speech could have answered
        await give_up_hearing(rig)
        await s.confirm_prompt_done("c1")
        await s.on_turn(Turn("yes"))
        assert not answers(rig) and len(rig.calls("respond")) == 1
        await say(rig, "yes")
        assert answers(rig) == [("c1", True)] and len(rig.calls("respond")) == 1
    run(scenario)


@pytest.mark.parametrize("what", ["confirm", "question"])
def test_late_turn_does_not_take_what_newer_speech_may_answer(what) -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        await give_up_hearing(rig)
        if what == "confirm":
            await ask_waiting(rig)
        else:
            rig.question = ("q1", "run-1")
        await s.on_speech_start()       # the answer begins, and only now the old turn comes
        await s.on_turn(Turn("yes"))
        assert not answers(rig) and not rig.calls("resolve_question")
        assert s.state == "hearing" and not rig.calls("respond")
        await s.on_turn(Turn("yes"))
        assert answers(rig) == ([("c1", True)] if what == "confirm" else [])
        assert rig.calls("resolve_question") == ([("q1", "yes")] if what == "question" else [])
    run(scenario)


async def ask_waiting(rig: Rig) -> None:
    """A confirmation is waiting, its prompt spoken, for the task that already runs."""
    rig.confirm = confirm()
    await rig.session.confirm_prompt_done("c1")


def test_typed_turn_is_no_late_turn() -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        await give_up_hearing(rig)
        await ask_waiting(rig)
        await s.input_text("no")
        assert answers(rig) == [("c1", False)]
        await ask_waiting(rig)
        await s.on_turn(Turn("yes"))     # the late one still counts for nothing
        assert len(answers(rig)) == 1
    run(scenario)


# ---- turns whose text comes later --------------------------------------------------------------

def test_realtime_turn_waits_for_text_only_while_confirm_pending() -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        await say(rig, Turn())     # nothing is waiting: answered at once
        assert len(rig.calls("respond")) == 1
        await ask(rig)
        turn = Turn()
        waiting = asyncio.create_task(say(rig, turn))
        await settle()
        assert len(rig.calls("respond")) == 1 and not waiting.done()
        turn.set_text("yes")
        await waiting
        assert answers(rig) == [("c1", True)] and len(rig.calls("respond")) == 1
    assert session_mod.ANSWER_TEXT_SECONDS == 1.5
    run(scenario)


def test_realtime_turn_without_text_in_time_is_a_normal_turn(monkeypatch) -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        turn = Turn()
        await say(rig, turn)
        assert len(rig.calls("respond")) == 1
        turn.set_text("yes")     # too late to count
        await settle()
        assert not answers(rig)
    monkeypatch.setattr(session_mod, "ANSWER_TEXT_SECONDS", 0.01)
    run(scenario)


@pytest.mark.parametrize("pending, prompt_done", [
    (confirm(), False), (confirm(meta={"impact": "write", "money": True}), True)])
def test_realtime_turn_does_not_wait_when_voice_cannot_answer(pending, prompt_done) -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, pending, prompt_done=prompt_done)
        await asyncio.wait_for(say(rig, Turn()), 0.5)
        assert len(rig.calls("respond")) == 1
    run(scenario)


def test_state_is_not_hearing_while_the_text_is_awaited() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        turn = Turn()
        waiting = asyncio.create_task(say(rig, turn))
        await settle()
        assert not waiting.done() and rig.states[-2:] == ["hearing", "working"]
        turn.set_text("yes")
        await waiting
    run(scenario)


def test_yes_whose_text_lands_after_the_end_does_not_count() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        turn = Turn()
        waiting = asyncio.create_task(say(rig, turn))
        await settle()
        await s.end("user")
        turn.set_text("yes")
        await waiting
        assert not answers(rig) and not rig.calls("respond")
    run(scenario)


# ---- telling the brain -------------------------------------------------------------------------

def test_brain_is_told_a_confirmation_is_waiting_once() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, prompt_done=False)
        for _ in range(3):
            await s.tick()
            await settle()
        told = ("A confirmation is waiting for the user: Send the mail to Sam. Do not answer it "
                "for them. They can say yes or no, or use the panel.", False)
        assert rig.calls("add_context") == [told]
        rig.confirm = confirm("c2")
        await s.tick()
        await settle()
        assert rig.calls("add_context") == [told, told] and not rig.calls("respond")
    run(scenario, idle_end_seconds=0)


def test_brain_is_told_when_a_confirmation_needs_a_click() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig, confirm(meta={"impact": "write", "money": True}))
        await s.tick()
        await settle()
        assert rig.calls("add_context") == [
            ("A confirmation is waiting for the user: Send the mail to Sam. Do not answer it for "
             "them. It needs a click on the panel.", False)]
    run(scenario)


def test_brain_is_told_only_once_it_is_quiet() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        await say(rig, "tell me a story")
        await s.tick()
        await settle()
        assert not rig.calls("add_context")
        await s.on_reply_done()
        await s.tick()
        await settle()
        assert len(rig.calls("add_context")) == 1
    run(scenario)


# ---- questions -----------------------------------------------------------------------------------

@pytest.mark.parametrize("late", [False, True])
def test_question_takes_the_turn_as_its_answer(late) -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        rig.question = ("q1", "run-1")
        turn = Turn() if late else Turn(" the blue one ")
        answering = asyncio.create_task(say(rig, turn))
        await settle()
        if late:
            turn.set_text(" the blue one ")
        await answering
        assert rig.calls("resolve_question") == [("q1", "the blue one")]
        assert not rig.calls("respond")
    run(scenario)


@pytest.mark.parametrize("said, stops, ended", [
    ("stop", 1, False), ("goodbye", 0, True), ("  ", 0, False)])
def test_stop_end_and_noise_do_not_answer_a_question(said, stops, ended) -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        rig.question = ("q1", "run-1")
        await say(rig, said)
        assert not rig.calls("resolve_question") and not rig.calls("respond")
        assert len(rig.calls("stop_all")) == stops and s.ended is ended
    run(scenario)


def test_other_sessions_question_is_not_answered() -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        rig.question = ("q1", "someone-else")
        await say(rig, "the blue one")
        assert not rig.calls("resolve_question") and len(rig.calls("respond")) == 1
    run(scenario)


def test_words_for_a_question_that_is_gone_are_a_normal_turn() -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        rig.question = ("q1", "run-1")
        await s.on_speech_start()
        rig.question = None     # answered on the panel meanwhile
        await s.on_turn(Turn("what is the weather"))
        assert len(rig.calls("respond")) == 1
    run(scenario)


def test_confirmation_comes_before_a_question() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        rig.question = ("q1", "run-1")
        await say(rig, "yes")
        assert answers(rig) == [("c1", True)] and not rig.calls("resolve_question")
        await say(rig, "yes")
        assert rig.calls("resolve_question") == [("q1", "yes")]
    run(scenario)


def test_questions_pending_for_matches_run_id() -> None:
    async def scenario() -> None:
        async def send(_event) -> None:
            pass
        asked = [asyncio.create_task(questions.request_answer("Which?", run_id=r, broadcaster=send))
                 for r in ("", "a", "b", "a")]
        await settle()
        assert questions.pending_for({"nope", ""}) is None and questions.pending_for(set()) is None
        first, other = questions.pending_for({"a"}), questions.pending_for({"b"})
        assert first and other and first != other
        assert questions.pending_for({"a", "b"}) == first     # the oldest
        assert questions.resolve_answer(first, "blue")
        assert await asked[1] == "blue"
        second = questions.pending_for({"a"})
        assert second and second != first
        for task in asked:
            task.cancel()
        await asyncio.gather(*asked)
        assert questions.pending_for({"a", "b"}) is None and questions.pending_count() == 0
    asyncio.run(scenario())


# ---- idle and the end ------------------------------------------------------------------------------

@pytest.mark.parametrize("what", ["confirm", "question"])
def test_idle_clock_pauses_while_confirm_waits(what) -> None:
    async def scenario(rig, s) -> None:
        await with_task(rig)
        rig.handles[0].done.set_result("ok")
        await settle()
        await s.on_reply_done()
        assert s.state == "listening"     # so only the waiting request holds the clock
        setattr(rig, what, confirm() if what == "confirm" else ("q1", "run-1"))
        rig.now += 1000
        await s.tick()
        assert not s.ended
        setattr(rig, what, None)
        rig.now += 1000
        await s.tick()     # the first to see it gone: the clock starts again here
        assert not s.ended
        rig.now += 119
        await s.tick()
        assert not s.ended
        rig.now += 1
        await s.tick()
        assert s.ended
    run(scenario)


def test_end_leaves_task_running() -> None:
    async def scenario(rig, s) -> None:
        await ask(rig)
        await s.end("user")
        await settle()
        assert not rig.calls("stop_all") and not rig.handles[0].done.done()
        await say(rig, "yes")
        assert not answers(rig) and rig.confirm is not None     # left to a click
    run(scenario)
