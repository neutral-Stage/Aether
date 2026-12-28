"""LiveSession: turns, screen frames, tools, stop and the ways a session ends."""
from __future__ import annotations

import asyncio
import base64

import pytest
from PIL import Image

from aether.live import LiveSession
from aether.live import session as session_mod
from aether.live.approval import PendingConfirm
from aether.live.brain import INSTRUCTIONS, TOOLS, Turn
from aether.live.session import LiveBusy, LiveDeps, LiveSettings, TaskHandle
from aether.screen_memory.privacy import WindowState

NOTES = WindowState("Notes", "com.apple.Notes", "Trip")
PASSWORDS = WindowState("1Password", "com.1password.1password", "Vault")


class FakeBrain:
    name = "fake"
    model = "fake-1"
    destinations: list = []

    def __init__(self, log: list) -> None:
        self.log = log
        self.sink = None
        self.fail: str | None = None   # name of a method that raises

    def _did(self, name: str, *details) -> None:
        self.log.append((name, *details))
        if self.fail == name:
            raise RuntimeError(f"{name} broke")

    async def start(self, sink) -> None:
        self.sink = sink
        self._did("start")

    async def feed_audio(self, pcm16: bytes) -> None:
        self._did("feed_audio", pcm16)

    async def user_text(self, text: str, *, spoken: bool = False) -> None:
        self._did("user_text", text)
        await self.sink.on_turn(Turn(text, typed=True, spoken=spoken))

    async def respond(self, *, screen_png: str | None = None, note: str = "") -> None:
        self._did("respond", screen_png, note)

    async def add_context(self, text: str, *, respond: bool) -> None:
        self._did("add_context", text, respond)

    async def interrupt(self, item_id: str | None, audio_end_ms: int) -> None:
        self._did("interrupt", item_id, audio_end_ms)

    async def close(self) -> None:
        self._did("close")


class Rig:
    """A started session with a fake brain and fake deps, all writing to one log."""

    def __init__(self, **settings) -> None:
        self.log: list[tuple] = []
        self.events: list[dict] = []
        self.now = 1000.0
        self.window = NOTES
        self.png: str | Exception | None = None
        self.on_capture = None     # an async function to run in place of the capture
        self.stop_gate: asyncio.Event | None = None     # holds up stop_all
        self.busy = False
        self.confirm: PendingConfirm | None = None          # the one waiting
        self.question: tuple[str, str] | None = None        # (request_id, run_id) waiting
        self.emit_fails = False
        self.handles: list[TaskHandle] = []
        self.goals: list[tuple[str, str]] = []
        self.brain = FakeBrain(self.log)
        deps = LiveDeps(
            emit=self._emit, start_task=self._start_task, stop_all=self._stop_all,
            clear_stop=lambda: self.log.append(("clear_stop",)),
            capture_screen=self._capture, front_window=self._front,
            pending_confirmation=self._pending_confirmation,
            resolve_confirmation=self._resolve_confirmation,
            pending_question=self._pending_question, resolve_question=self._resolve_question,
            clock=lambda: self.now)
        self.session = LiveSession(self.brain, deps, LiveSettings(**settings))

    async def _emit(self, event: dict) -> None:
        if self.emit_fails:
            raise ConnectionError("socket gone")
        self.events.append(event)

    async def _start_task(self, goal: str, session_id: str) -> TaskHandle:
        if self.busy:
            raise LiveBusy("cap reached")
        self.goals.append((goal, session_id))
        handle = TaskHandle(f"run-{len(self.handles) + 1}", asyncio.get_running_loop().create_future())
        self.handles.append(handle)
        return handle

    async def _stop_all(self) -> None:
        self.log.append(("stop_all",))
        if self.stop_gate:
            await self.stop_gate.wait()
        self.log.append(("stopped",))

    async def _capture(self) -> str | None:
        if self.on_capture:
            return await self.on_capture()
        self.log.append(("capture",))
        if isinstance(self.png, Exception):
            raise self.png
        return self.png

    async def _front(self) -> WindowState:
        return self.window

    def _pending_confirmation(self, run_ids: set[str]) -> PendingConfirm | None:
        return self.confirm if self.confirm and self.confirm.run_id in run_ids else None

    def _resolve_confirmation(self, request_id: str, approved: bool) -> bool:
        self.log.append(("resolve_confirmation", request_id, approved))
        known = self.confirm is not None and self.confirm.request_id == request_id
        if known:
            self.confirm = None
        return known

    def _pending_question(self, run_ids: set[str]) -> str | None:
        return self.question[0] if self.question and self.question[1] in run_ids else None

    def _resolve_question(self, request_id: str, answer: str) -> bool:
        self.log.append(("resolve_question", request_id, answer))
        known = self.question is not None and self.question[0] == request_id
        if known:
            self.question = None
        return known

    def calls(self, name: str) -> list[tuple]:
        return [entry[1:] for entry in self.log if entry[0] == name]

    def of(self, kind: str) -> list[dict]:
        return [e for e in self.events if e["type"] == kind]

    @property
    def states(self) -> list[str]:
        return [e["state"] for e in self.of("live.state")]


def run(scenario, **settings) -> Rig:
    """Start a session, run ``scenario(rig, session)`` and return the rig."""
    async def main() -> Rig:
        rig = Rig(**settings)
        await rig.session.start("menu")
        await scenario(rig, rig.session)
        return rig
    return asyncio.run(main())


async def settle() -> None:
    """Let helper tasks run."""
    for _ in range(10):
        await asyncio.sleep(0)


def picture(path, gray: int) -> str:
    Image.new("L", (64, 64), gray).save(path)
    return str(path)


# ---- the contract ------------------------------------------------------------------------

def test_tools_are_exactly_four_and_none_answers_a_confirmation() -> None:
    assert [t["name"] for t in TOOLS] == ["look_at_screen", "do_task", "stop_task", "end_session"]
    schemas = {t["name"]: t["input_schema"] for t in TOOLS}
    assert schemas["do_task"]["required"] == ["goal"]
    assert schemas["do_task"]["properties"]["goal"]["type"] == "string"
    assert all(t["description"] for t in TOOLS)
    assert all(name in INSTRUCTIONS for name in schemas)
    assert "never answer a confirmation" in INSTRUCTIONS.lower()


def test_turn_text_is_ready_late_or_times_out() -> None:
    async def scenario() -> None:
        assert Turn("hi").ready and await Turn("hi").text(0) == "hi"
        turn = Turn()
        assert not turn.ready and await turn.text(0.01) is None
        waiting = asyncio.create_task(turn.text(5))
        await asyncio.sleep(0)
        turn.set_text("late")
        assert await waiting == "late" and turn.ready
    asyncio.run(scenario())


# ---- turns and the screen ------------------------------------------------------------------

def test_normal_turn_attaches_changed_screen_then_responds(tmp_path) -> None:
    async def scenario(rig, s) -> None:
        rig.png = first = picture(tmp_path / "a.png", 0)
        await s.on_turn(Turn("what is this"))
        assert rig.calls("respond") == [(first, "")]
        rig.png = picture(tmp_path / "b.png", 0)
        await s.on_turn(Turn("and now"))
        assert rig.calls("respond")[1] == (None, "")
        rig.png = changed = picture(tmp_path / "c.png", 200)
        await s.on_turn(Turn("and now"))
        assert rig.calls("respond")[2] == (changed, "")
    run(scenario)


def test_gated_front_window_sends_note_not_frame(tmp_path) -> None:
    async def scenario(rig, s) -> None:
        rig.png = picture(tmp_path / "a.png", 0)
        rig.window = PASSWORDS
        await s.on_turn(Turn("what is this"))
        [(png, note)] = rig.calls("respond")
        assert png is None and "password manager" in note
        assert not rig.calls("capture")     # not even looked at
        # The withheld frame was never sent, so it still counts as new.
        rig.window = NOTES
        await s.on_turn(Turn("and now"))
        assert rig.calls("respond")[1] == (rig.png, "")
    run(scenario)


def test_screen_on_request_never_attaches(tmp_path) -> None:
    async def scenario(rig, s) -> None:
        rig.png = picture(tmp_path / "a.png", 0)
        await s.on_turn(Turn("what is this"))
        assert rig.calls("respond") == [(None, "")] and not rig.calls("capture")
    run(scenario, screen="on_request")


def test_failing_capture_is_reported_and_the_turn_still_answered() -> None:
    async def scenario(rig, s) -> None:
        rig.png = RuntimeError("no display")
        await s.on_turn(Turn("what is this"))
        assert "no display" in rig.of("error")[0]["message"]
        assert rig.calls("respond") == [(None, "")] and not s.ended
    run(scenario)


def test_failing_reply_is_reported_and_live_goes_on() -> None:
    async def scenario(rig, s) -> None:
        rig.brain.fail = "respond"
        await s.on_turn(Turn("hello"))
        assert len(rig.of("error")) == 1
        assert s.state == "listening" and not s.ended
        rig.brain.fail = None
        await s.on_turn(Turn("hello again"))
        assert len(rig.calls("respond")) == 2
    run(scenario)


def test_blank_turn_is_ignored() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await s.on_turn(Turn("  \n"))
        assert not rig.calls("respond") and not rig.calls("capture")
        assert s.state == "listening"
    run(scenario)


def test_turns_do_not_interleave() -> None:
    async def scenario(rig, s) -> None:
        gate = asyncio.Event()

        async def slow_capture() -> None:
            rig.log.append(("capture",))
            await gate.wait()
        rig.on_capture = slow_capture
        turns = [asyncio.create_task(s.on_turn(Turn(t))) for t in ("one", "two")]
        await settle()
        assert len(rig.calls("capture")) == 1
        await s.tick()     # does not wait for the slow turn
        gate.set()
        await asyncio.gather(*turns)
        assert [e[0] for e in rig.log if e[0] in ("capture", "respond")] \
            == ["capture", "respond"] * 2
    run(scenario)


@pytest.mark.parametrize("closing, late", [("and tomorrow", False), ("", False), ("", True)])
def test_turn_that_comes_while_newer_speech_is_under_way_waits_for_it(tmp_path, closing, late) -> None:
    async def scenario(rig, s) -> None:
        rig.png = picture(tmp_path / "a.png", 0)
        await s.on_speech_start()
        await s.on_speech_start()     # talking again before the first turn is there
        first = Turn() if late else Turn("what is the weather")
        await s.on_turn(first)
        if late:
            first.set_text("what is the weather")
            await settle()
        assert not rig.calls("respond") and not rig.calls("capture")
        assert s.state == "hearing" and rig.states[-1] == "hearing"
        await s.on_turn(Turn(closing))     # one reply for both, or for the first after noise
        assert len(rig.calls("respond")) == 1 and s.state == "thinking"
        await s.on_reply_done()
        await s.on_speech_start()
        await s.on_turn(Turn(""))
        assert len(rig.calls("respond")) == 1     # nothing is left to answer
    run(scenario)


def test_noise_between_two_speeches_does_not_ask_while_the_user_talks() -> None:
    async def scenario(rig, s) -> None:
        for _ in range(3):
            await s.on_speech_start()
        await s.on_turn(Turn("what is the weather"))
        await s.on_turn(Turn(""))
        assert not rig.calls("respond") and s.state == "hearing"
        await s.on_turn(Turn(""))
        assert len(rig.calls("respond")) == 1
    run(scenario)


@pytest.mark.parametrize("said, stops, ended", [("stop", 1, False), ("goodbye", 0, True)])
def test_commands_count_while_newer_speech_is_under_way(said, stops, ended) -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await s.on_speech_start()
        await s.on_turn(Turn(said))
        assert len(rig.calls("stop_all")) == stops and s.ended is ended
        assert not rig.calls("respond") and s.state == "hearing"
        await s.on_turn(Turn(""))
        assert not rig.calls("respond")     # a command leaves nothing to answer
    run(scenario)


# ---- speech, audio and states -------------------------------------------------------------

def test_speech_start_while_speaking_emits_interrupt() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        assert not rig.of("live.interrupt")
        await s.on_audio(b"\x01\x02", "i1")
        assert s.state == "speaking"
        await s.on_speech_start()
        assert rig.of("live.interrupt") == [{"type": "live.interrupt"}]
        assert s.state == "hearing"
        await s.interrupted("i1", 800)
        assert rig.calls("interrupt") == [("i1", 800)]
    run(scenario)


def test_rest_of_an_interrupted_reply_is_not_played() -> None:
    async def scenario(rig, s) -> None:
        await s.on_audio(b"\x01\x02", "i1")
        await s.on_speech_start()
        await s.on_audio(b"\x03\x04", "i1")
        assert len(rig.of("response.output_audio.delta")) == 1 and s.state == "hearing"
        # Not even what the same reply says next, until a new reply is asked for.
        await s.on_audio(b"\x05\x06", "i2")
        assert len(rig.of("response.output_audio.delta")) == 1 and s.state == "hearing"
        await s.on_turn(Turn("hello"))
        await s.on_audio(b"\x05\x06", "i2")
        assert len(rig.of("response.output_audio.delta")) == 1 and s.state == "thinking"
        await s.on_audio(b"\x05\x06", "i3")
        assert len(rig.of("response.output_audio.delta")) == 2 and s.state == "speaking"
        assert "speaking" not in rig.states[2:-1]
    run(scenario)


def test_typing_while_speaking_cuts_the_reply() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("one"))
        await s.on_audio(b"\x00\x00", "i1")
        await s.input_text("two")
        assert len(rig.of("live.interrupt")) == 1 and len(rig.calls("respond")) == 2
        await s.on_audio(b"\x00\x00", "i1")
        assert s.state == "thinking"
        await s.on_audio(b"\x00\x00", "i2")
        await s.on_reply_done()
        assert s.state == "listening"
    run(scenario)


def test_typing_while_thinking_cancels_the_reply() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("one"))
        await s.input_text("two")
        assert [e[0] for e in rig.log if e[0] in ("respond", "interrupt")] \
            == ["respond", "interrupt", "respond"]
        assert rig.calls("interrupt") == [(None, 0)] and not rig.of("live.interrupt")
        assert s.state == "thinking"
    run(scenario)


@pytest.mark.parametrize("said", ["and tomorrow", ""])
def test_typing_while_the_user_talks_is_answered_after_they_finish(said) -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await s.input_text("what time is it")
        assert not rig.calls("respond") and s.state == "hearing"
        await s.on_turn(Turn(said))
        assert len(rig.calls("respond")) == 1 and s.state == "thinking"
    run(scenario)


def test_typed_stop_works_while_the_user_talks() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await s.input_text("stop")
        assert rig.calls("stop_all") == [()] and s.state == "hearing"
    run(scenario)


def test_late_answer_about_an_old_reply_does_not_cancel_the_new_one() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("one"))
        await s.on_audio(b"\x00\x00", "i1")
        await s.input_text("two")
        await s.interrupted(None, 0)     # the app had not played anything of the old one
        assert not rig.calls("interrupt")
        await s.interrupted("i1", 300)     # names the old one: the brain can tell
        assert rig.calls("interrupt") == [("i1", 300)]
    run(scenario)


def test_reply_still_playing_after_it_was_generated_can_be_interrupted() -> None:
    async def scenario(rig, s) -> None:
        await s.on_audio(bytes(48_000 * 3), "i1")      # three seconds, delivered at once
        await s.on_reply_done()
        rig.now += 1
        await s.on_speech_start()
        assert len(rig.of("live.interrupt")) == 1
        await s.on_turn(Turn("hello"))
        await s.on_audio(bytes(48_000 * 3), "i2")
        await s.on_reply_done()
        rig.now += 4
        await s.on_speech_start()
        assert len(rig.of("live.interrupt")) == 1
    run(scenario)


def test_audio_and_transcript_events() -> None:
    async def scenario(rig, s) -> None:
        await s.on_audio(b"\x01\x02\x03\x04", "i1")
        await s.on_transcript("assistant", "Hi", False)
        assert rig.of("response.output_audio.delta") == [
            {"type": "response.output_audio.delta", "item_id": "i1",
             "delta": base64.b64encode(b"\x01\x02\x03\x04").decode()}]
        assert rig.of("live.transcript") == [
            {"type": "live.transcript", "role": "assistant", "text": "Hi", "final": False}]
    run(scenario)


def test_state_events() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await s.on_turn(Turn("hello"))
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_reply_done()
        assert rig.states == ["listening", "hearing", "thinking", "speaking", "listening"]
        assert rig.events[0] == {"type": "live.state", "state": "listening"}
    run(scenario)


def test_reply_done_does_not_hide_that_the_user_is_talking() -> None:
    async def scenario(rig, s) -> None:
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_speech_start()
        await s.on_reply_done()
        assert s.state == "hearing"
    run(scenario)


def test_speech_while_thinking_cancels_the_pending_reply() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("open the"))
        await s.on_speech_start()
        assert rig.calls("interrupt") == [(None, 0)] and not rig.of("live.interrupt")
        assert s.state == "hearing"
        # What is left of the cancelled reply changes nothing.
        await s.on_audio(b"\x00\x00", "old")
        await s.on_reply_done()
        assert s.state == "hearing"
        await s.on_turn(Turn("notes app"))
        assert len(rig.calls("respond")) == 2 and s.state == "thinking"
        await s.on_audio(b"\x00\x00", "old")
        assert s.state == "thinking" and not rig.of("response.output_audio.delta")
        await s.on_audio(b"\x00\x00", "new")
        assert s.state == "speaking"
        await s.on_reply_done()
        assert s.state == "listening"
    run(scenario)


def test_speech_during_the_capture_leaves_the_answer_to_the_next_turn() -> None:
    async def scenario(rig, s) -> None:
        gate = asyncio.Event()

        async def slow_capture() -> None:
            await gate.wait()
        rig.on_capture = slow_capture
        first, queued = Turn(), Turn()
        turns = [asyncio.create_task(s.on_turn(t)) for t in (first, queued)]
        await settle()
        await s.on_speech_start()
        gate.set()
        await asyncio.gather(*turns)
        assert not rig.calls("respond") and s.state == "hearing"
        first.set_text("stop")     # still obeyed
        await settle()
        assert rig.calls("stop_all") == [()] and s.state == "hearing"
        await s.on_turn(Turn("hello"))
        assert len(rig.calls("respond")) == 1
    run(scenario)


def test_late_end_of_a_cancelled_reply_during_the_next_capture() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("one"))
        await s.on_speech_start()

        async def capture() -> None:
            await s.on_audio(b"\x00\x00", "old")
            await s.on_reply_done()
            assert s.state == "thinking"
        rig.on_capture = capture
        await s.on_turn(Turn("two"))
        assert s.state == "thinking" and len(rig.calls("respond")) == 2
        assert not rig.of("error")
    run(scenario)


def test_noise_that_cancelled_a_reply_does_not_lose_the_answer(tmp_path) -> None:
    async def scenario(rig, s) -> None:
        rig.png = picture(tmp_path / "a.png", 0)
        await s.on_turn(Turn("what is this"))
        rig.png = picture(tmp_path / "b.png", 200)
        for coughs in (1, 2):
            await s.on_speech_start()
            await s.on_turn(Turn(" "))
            assert rig.calls("respond")[1:] == [(None, "")] * coughs and s.state == "thinking"
        await s.on_turn(Turn(""))     # nothing was cancelled this time
        assert len(rig.calls("respond")) == 3
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_reply_done()
        await s.on_speech_start()
        await s.on_turn(Turn(""))
        assert len(rig.calls("respond")) == 3 and s.state == "listening"
    run(scenario)


def test_noise_whose_text_comes_late_also_gets_the_answer_back() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("what time is it"))
        await s.on_speech_start()
        noise = Turn()

        async def capture() -> None:
            noise.set_text("")
        rig.on_capture = capture
        await s.on_turn(noise)
        assert len(rig.calls("respond")) == 2 and s.state == "thinking"
    run(scenario)


def test_reply_interrupted_while_speaking_is_not_asked_for_again() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("what is this"))
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_speech_start()
        await s.on_turn(Turn(""))
        assert len(rig.calls("respond")) == 1 and s.state == "listening"
    run(scenario)


def test_answered_or_stopped_question_is_not_asked_again() -> None:
    async def scenario(rig, s) -> None:
        for words, replies in (("and tomorrow", 2), ("stop", 3)):
            await s.on_turn(Turn("what time is it"))
            await s.on_speech_start()
            await s.on_turn(Turn(words))
            await s.on_reply_done()
            await s.on_speech_start()
            await s.on_turn(Turn(""))
            assert len(rig.calls("respond")) == replies
    run(scenario)


def test_reply_goes_on_after_the_stop_tool_cut_its_first_words() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("quit doing that"))
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_tool_call("stop_task", {})
        assert len(rig.of("live.interrupt")) == 1 and s.state == "thinking"
        await s.on_audio(b"\x00\x00", "i1")
        assert s.state == "thinking"
        await s.interrupted("i1", 100)     # the app's answer must not end the reply
        assert not rig.calls("interrupt")
        await s.on_audio(b"\x00\x00", "i2")
        assert s.state == "speaking"
        await s.on_reply_done()
        assert s.state == "listening"
    run(scenario)


def test_results_wait_for_a_reply_the_stop_tool_silenced() -> None:
    async def scenario(rig, s) -> None:
        await s.on_tool_call("do_task", {"goal": "open notes"})
        await s.on_turn(Turn("quit doing that and open mail"))
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_tool_call("stop_task", {})
        rig.handles[0].done.set_result("Stopped")
        await settle()
        # The silent one comes with the next tool output, the other waits for its own reply.
        output = await s.on_tool_call("do_task", {"goal": "open mail"})
        assert "started" in output and output.endswith("\n[note] Task finished: Stopped")
        rig.handles[1].done.set_result("Opened")
        await settle()
        assert not rig.calls("add_context")
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [("Task finished: Opened", True)]
    run(scenario)


def test_noise_after_a_silenced_reply_does_not_ask_again() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("quit doing that"))
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_tool_call("stop_task", {})
        await s.on_speech_start()
        await s.on_turn(Turn(""))
        assert len(rig.calls("respond")) == 1 and s.state == "listening"
    run(scenario)


# ---- stop and end phrases -----------------------------------------------------------------

def test_stop_phrase_calls_stop_all_and_keeps_live_on() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await s.on_turn(Turn("stop"))
        assert rig.calls("stop_all") == [()] and not rig.calls("respond")
        assert not s.ended and s.state == "listening"
        assert not rig.of("live.interrupt")
    run(scenario)


def test_stop_while_speaking_stops_playback() -> None:
    async def scenario(rig, s) -> None:
        await s.on_audio(b"\x00\x00", "i1")
        await s.input_text("stop")
        assert len(rig.of("live.interrupt")) == 1 and s.state == "listening"
    run(scenario)


def test_stop_clears_flag_before_next_reply() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("stop"))
        assert not rig.calls("clear_stop")
        await s.on_turn(Turn("what time is it"))
        order = [e[0] for e in rig.log if e[0] in ("stop_all", "clear_stop", "respond")]
        assert order == ["stop_all", "clear_stop", "respond"]
        await s.on_turn(Turn("and tomorrow"))
        assert len(rig.calls("clear_stop")) == 1
    run(scenario)


def test_end_phrase_ends_session() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("that's all"))
        assert rig.of("live.ended") == [{"type": "live.ended", "reason": "user"}]
        assert rig.calls("close") == [()] and not rig.calls("respond") and s.ended
    run(scenario)


def test_late_text_applies_stop_and_end() -> None:
    async def scenario(rig, s) -> None:
        turn = Turn()
        await s.on_turn(turn)
        assert len(rig.calls("respond")) == 1 and s.state == "thinking"
        turn.set_text("stop")
        await settle()
        assert rig.calls("stop_all") == [()] and not s.ended
        # The reply to "stop" itself is dropped.
        assert rig.calls("interrupt") == [(None, 0)] and s.state == "listening"

        turn = Turn()
        await s.on_turn(turn)
        turn.set_text("that's all")
        await settle()
        assert rig.of("live.ended")[0]["reason"] == "user"
    run(scenario)


def test_reply_waits_for_a_slow_stop_and_then_clears_the_flag() -> None:
    async def scenario(rig, s) -> None:
        rig.stop_gate = asyncio.Event()
        late = Turn()
        await s.on_turn(late)
        late.set_text("stop")
        await settle()
        question = asyncio.create_task(s.on_turn(Turn("what time is it")))
        await settle()
        rig.stop_gate.set()
        await question
        await settle()
        order = [e[0] for e in rig.log if e[0] not in ("start", "capture")]
        assert order == ["respond", "interrupt", "stop_all", "stopped", "clear_stop", "respond"]
        assert s.state == "thinking"
    run(scenario)


def test_late_stop_leaves_the_reply_to_a_newer_turn_alone() -> None:
    async def scenario(rig, s) -> None:
        late = Turn()
        await s.on_turn(late)
        await s.on_speech_start()
        await s.on_turn(Turn("what time is it"))
        await s.on_audio(b"\x00\x00", "i2")
        late.set_text("stop")
        await settle()
        assert rig.calls("stop_all") == [()] and s.state == "speaking"
        assert rig.calls("interrupt") == [(None, 0)] and not rig.of("live.interrupt")
    run(scenario)


def test_late_stop_is_not_answered_when_noise_follows() -> None:
    async def scenario(rig, s) -> None:
        late = Turn()
        await s.on_turn(late)
        await s.on_speech_start()
        late.set_text("stop")
        await settle()
        await s.on_turn(Turn(""))
        assert len(rig.calls("respond")) == 1
    run(scenario)


def test_ending_live_does_not_lose_a_stop_under_way() -> None:
    async def scenario(rig, s) -> None:
        rig.stop_gate = asyncio.Event()
        late = Turn()
        await s.on_turn(late)
        late.set_text("stop")
        await settle()
        await s.end("user")
        await settle()
        rig.stop_gate.set()
        await settle()
        assert rig.calls("stopped") == [()]
    run(scenario)


def test_ending_during_the_capture_of_a_late_turn_leaves_no_watcher() -> None:
    async def scenario(rig, s) -> None:
        async def capture() -> None:
            await s.end("user")
        rig.on_capture = capture
        await s.on_turn(Turn())
        assert not s._helpers and not rig.calls("respond")
    run(scenario)


def test_late_text_that_is_not_a_command_changes_nothing() -> None:
    async def scenario(rig, s) -> None:
        turn = Turn()
        await s.on_turn(turn)
        turn.set_text("what time is it")
        await settle()
        assert len(rig.calls("respond")) == 1 and not rig.calls("stop_all") and not s.ended
    run(scenario)


def test_text_that_lands_during_the_capture_needs_no_reply() -> None:
    async def scenario(rig, s) -> None:
        turn = Turn()

        async def capture() -> None:
            turn.set_text("stop")
        rig.on_capture = capture
        await s.on_turn(turn)
        await settle()
        assert rig.calls("stop_all") == [()] and not rig.calls("respond")
        assert s.state == "listening"
    run(scenario)


def test_late_text_that_never_lands_is_given_up(monkeypatch) -> None:
    monkeypatch.setattr(session_mod, "LATE_TEXT_SECONDS", 0.01)

    async def scenario(rig, s) -> None:
        await s.on_turn(Turn())
        await asyncio.sleep(0.05)
        assert not s.ended and not s._helpers
    run(scenario)


# ---- tools ---------------------------------------------------------------------------------

def test_do_task_returns_at_once_and_reports_result() -> None:
    async def scenario(rig, s) -> None:
        answer = await s.on_tool_call("do_task", {"goal": " open  notes "})
        assert "started" in answer.lower() and not rig.handles[0].done.done()
        assert rig.goals == [("open notes", s.session_id)] and s.run_ids == {"run-1"}
        assert s.state == "working"
        rig.handles[0].done.set_result("Opened.")
        await settle()
        [(text, respond)] = rig.calls("add_context")
        assert "Opened." in text and respond is True
        assert s.state == "thinking"
        await s.on_reply_done()
        assert s.state == "listening"
    run(scenario)


def test_failed_task_is_reported_the_same_way() -> None:
    async def scenario(rig, s) -> None:
        await s.on_tool_call("do_task", {"goal": "open notes"})
        rig.handles[0].done.set_exception(RuntimeError("no such app"))
        await settle()
        [(text, respond)] = rig.calls("add_context")
        assert "no such app" in text and respond is True
        await s.on_reply_done()
        await s.on_tool_call("do_task", {"goal": "open notes"})
        rig.handles[1].done.cancel()
        await settle()
        assert "cancelled" in rig.calls("add_context")[1][0]
    run(scenario)


def test_reply_finishing_while_a_task_runs_shows_working() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("open notes"))
        await s.on_tool_call("do_task", {"goal": "open notes"})
        assert s.state == "thinking"
        await s.on_audio(b"\x00\x00", "i1")
        await s.on_reply_done()
        assert s.state == "working"
    run(scenario)


def test_stopped_task_does_not_make_aether_talk() -> None:
    async def scenario(rig, s) -> None:
        await s.on_tool_call("do_task", {"goal": "open notes"})
        await s.on_turn(Turn("stop"))
        await s.on_turn(Turn("what time is it"))     # already clears the stop flag
        rig.handles[0].done.set_result("Stopped by the user.")
        await s.on_reply_done()
        await settle()
        [(text, respond)] = rig.calls("add_context")
        assert "Stopped by the user." in text and respond is False
        # The next task speaks again.
        await s.on_tool_call("do_task", {"goal": "open notes"})
        rig.handles[1].done.set_result("Opened.")
        await settle()
        assert rig.calls("add_context")[1][1] is True
    run(scenario)


def test_stop_while_a_task_is_starting_stops_it_too() -> None:
    async def scenario(rig, s) -> None:
        start, gate = s.deps.start_task, asyncio.Event()

        async def slow_start(goal: str, session_id: str) -> TaskHandle:
            await gate.wait()
            return await start(goal, session_id)
        s.deps.start_task = slow_start
        call = asyncio.create_task(s.on_tool_call("do_task", {"goal": "open notes"}))
        await settle()
        await s.on_turn(Turn("stop"))
        gate.set()
        assert "stopped" in await call
        assert len(rig.calls("stop_all")) == 2 and s.run_ids == {"run-1"}
        rig.handles[0].done.set_result("Stopped.")
        await settle()
        assert rig.calls("add_context") == [("Task finished: Stopped.", False)]
    run(scenario)


def test_task_result_reply_clears_the_stop_flag_first() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("stop"))
        await s.on_tool_call("do_task", {"goal": "open notes"})
        rig.handles[0].done.set_result("Opened.")
        await settle()
        assert [e[0] for e in rig.log][-2:] == ["clear_stop", "add_context"]
    run(scenario)


async def finish_task(rig, s, result: str) -> None:
    """Run a task to its end without letting the conversation move on."""
    await s.on_tool_call("do_task", {"goal": "open notes"})
    rig.handles[-1].done.set_result(result)
    await settle()


def test_result_waits_for_the_reply_to_finish() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("open notes"))
        await finish_task(rig, s, "Opened.")
        assert s.state == "thinking" and not rig.calls("add_context")
        await s.on_audio(b"\x00\x00", "i1")
        await settle()
        assert s.state == "speaking" and not rig.calls("add_context")
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [("Task finished: Opened.", True)]
    run(scenario)


def test_result_waits_for_the_user_and_their_answer() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await finish_task(rig, s, "Opened.")
        await s.on_turn(Turn("what time is it"))
        await settle()
        assert len(rig.calls("respond")) == 1 and not rig.calls("add_context")
        await s.on_reply_done()
        await settle()
        assert len(rig.calls("add_context")) == 1
    run(scenario)


def test_result_is_told_when_the_user_said_nothing_after_all() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await finish_task(rig, s, "Opened.")
        await s.on_turn(Turn(""))
        await settle()
        assert len(rig.calls("add_context")) == 1
    run(scenario)


def test_held_results_come_one_at_a_time_in_order() -> None:
    async def scenario(rig, s) -> None:
        await s.on_audio(b"\x00\x00", "i1")
        await finish_task(rig, s, "one")
        await finish_task(rig, s, "two")
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [("Task finished: one", True)]
        await s.on_reply_done()
        await settle()
        assert rig.calls("add_context")[1:] == [("Task finished: two", True)]
    run(scenario)


def test_stop_makes_held_results_silent() -> None:
    async def scenario(rig, s) -> None:
        await s.on_audio(b"\x00\x00", "i1")
        await finish_task(rig, s, "one")
        await finish_task(rig, s, "two")
        await s.on_turn(Turn("stop"))
        await settle()
        assert rig.calls("add_context") == [("Task finished: one", False), ("Task finished: two", False)]
        assert s.state == "listening"
    run(scenario)


@pytest.mark.parametrize("said", ["hello", ""])
def test_result_is_kept_when_the_user_starts_talking_as_it_is_delivered(said) -> None:
    async def scenario(rig, s) -> None:
        emit = s.deps.emit

        async def talk_over(event: dict) -> None:
            await emit(event)
            if event.get("state") == "thinking" and not rig.calls("respond"):
                await s.on_speech_start()
        s.deps.emit = talk_over
        await finish_task(rig, s, "Opened.")
        assert s.state == "hearing" and not rig.calls("add_context")
        s.deps.emit = emit
        await s.on_turn(Turn(said))
        assert len(rig.calls("respond")) == (1 if said else 0)
        if said:
            await s.on_reply_done()
        await settle()
        assert rig.calls("add_context") == [("Task finished: Opened.", True)]
    run(scenario)


def test_end_drops_held_results() -> None:
    async def scenario(rig, s) -> None:
        await s.on_audio(b"\x00\x00", "i1")
        await finish_task(rig, s, "Opened.")
        await s.end("user")
        await s.on_reply_done()
        await settle()
        assert not rig.calls("add_context")
    run(scenario)


def test_second_task_while_one_runs_is_refused() -> None:
    async def scenario(rig, s) -> None:
        answers = await asyncio.gather(*(s.on_tool_call("do_task", {"goal": g}) for g in "ab"))
        assert "started" in answers[0].lower() and "already" in answers[1]
        assert len(rig.goals) == 1
        rig.handles[0].done.set_result("Done.")
        await settle()
        assert "started" in (await s.on_tool_call("do_task", {"goal": "c"})).lower()
    run(scenario)


def test_busy_run_cap_is_spoken_not_raised() -> None:
    async def scenario(rig, s) -> None:
        rig.busy = True
        assert "busy" in await s.on_tool_call("do_task", {"goal": "open notes"})
        assert s.state == "listening" and not s.run_ids
        rig.busy = False
        assert "started" in (await s.on_tool_call("do_task", {"goal": "open notes"})).lower()
    run(scenario)


def test_empty_goal_and_unknown_tool_get_an_answer() -> None:
    async def scenario(rig, s) -> None:
        assert "what" in (await s.on_tool_call("do_task", {"goal": " "})).lower()
        assert not rig.goals
        assert "approve" in await s.on_tool_call("approve", {})
    run(scenario)


def test_tool_stop_task_and_end_session() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("could you quit doing that"))
        assert await s.on_tool_call("stop_task", {})
        assert rig.calls("stop_all") == [()] and not s.ended
        assert not rig.calls("interrupt")     # the reply that made the call goes on
        await s.on_tool_call("end_session", {})
        assert rig.of("live.ended")[0]["reason"] == "user" and rig.calls("close") == [()]
    run(scenario)


def test_look_at_screen_hands_over_the_frame_once(tmp_path) -> None:
    async def scenario(rig, s) -> None:
        rig.png = picture(tmp_path / "a.png", 0)
        await s.on_turn(Turn("hello"))
        # The same screen again: the user asked, so it is attached anyway.
        await s.on_tool_call("look_at_screen", {})
        assert s.take_tool_image() == rig.png and s.take_tool_image() is None
        assert len(rig.calls("respond")) == 1
    run(scenario)


def test_look_at_screen_is_gated(tmp_path) -> None:
    async def scenario(rig, s) -> None:
        rig.png = picture(tmp_path / "a.png", 0)
        await s.on_tool_call("look_at_screen", {})
        rig.window = PASSWORDS
        answer = await s.on_tool_call("look_at_screen", {})
        assert "not shared" in answer and "password manager" in answer
        assert len(rig.calls("capture")) == 1
        assert s.take_tool_image() is None
        rig.window, rig.png = NOTES, None
        assert "could not" in await s.on_tool_call("look_at_screen", {})
        assert s.take_tool_image() is None
    run(scenario)


def test_failing_tool_is_told_to_the_brain() -> None:
    async def scenario(rig, s) -> None:
        rig.png = RuntimeError("no display")
        assert "no display" in await s.on_tool_call("look_at_screen", {})
        assert not s.ended
    run(scenario)


# ---- idle ------------------------------------------------------------------------------------

def test_idle_end_only_when_nothing_in_flight() -> None:
    async def scenario(rig, s) -> None:
        await s.on_tool_call("do_task", {"goal": "open notes"})
        rig.now += 121
        await s.tick()
        assert not s.ended
        rig.handles[0].done.set_result("Opened.")
        await settle()
        await s.on_reply_done()
        await s.tick()
        assert not s.ended
        rig.now += 121
        await s.tick()
        assert rig.of("live.ended") == [{"type": "live.ended", "reason": "idle"}]
    run(scenario)


def test_anything_said_or_typed_restarts_the_idle_clock() -> None:
    async def scenario(rig, s) -> None:
        for act in (lambda: s.on_turn(Turn("")), lambda: s.input_text(" "), s.on_reply_done):
            rig.now += 100
            await act()
            await s.tick()
            assert not s.ended
        rig.now += 119
        await s.tick()
        assert not s.ended
    run(scenario)


def test_idle_does_not_cut_off_the_user_or_a_reply() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        rig.now += 90
        await s.tick()
        assert not s.ended
        await s.on_turn(Turn("hello"))
        rig.now += 90
        await s.tick()
        assert not s.ended
    run(scenario, idle_end_seconds=60)


def test_idle_zero_never_ends() -> None:
    async def scenario(rig, s) -> None:
        rig.now += 1e6
        await s.tick()
        assert not s.ended
    run(scenario, idle_end_seconds=0)


# ---- start, errors and the end -----------------------------------------------------------------

def test_start_with_text_runs_it_as_first_turn() -> None:
    async def scenario() -> None:
        rig = Rig()
        await rig.session.start("wake", "open my downloads")
        assert rig.calls("user_text") == [("open my downloads",)]
        assert [e[0] for e in rig.log if e[0] in ("start", "respond")] == ["start", "respond"]
        assert rig.session.session_id.startswith("live-") and len(rig.session.session_id) == 13
    asyncio.run(scenario())


def test_brain_that_cannot_start_ends_the_session() -> None:
    async def scenario() -> None:
        rig = Rig()
        rig.brain.fail = "start"
        await rig.session.start("menu", "hello")
        assert rig.of("live.ended")[0]["reason"] == "error" and not rig.calls("user_text")
    asyncio.run(scenario())


def test_audio_goes_to_the_brain() -> None:
    async def scenario(rig, s) -> None:
        await s.feed_audio(b"\x01\x02")
        assert rig.calls("feed_audio") == [(b"\x01\x02",)]
    run(scenario)


def test_brain_error_ends_session_with_reason_error() -> None:
    async def scenario(rig, s) -> None:
        await s.on_error("connection lost")
        assert rig.events[-2:] == [
            {"type": "error", "message": "connection lost"},
            {"type": "live.ended", "reason": "error", "message": "connection lost"}]
        assert rig.calls("close") == [()]
    run(scenario)


def test_failing_emit_ends_session_without_raising() -> None:
    async def scenario(rig, s) -> None:
        rig.emit_fails = True
        await s.on_turn(Turn("hello"))
        assert s.ended and rig.calls("close") == [()] and not rig.calls("respond")
    run(scenario)


def test_end_is_idempotent() -> None:
    async def scenario(rig, s) -> None:
        rig.brain.fail = "close"     # a brain that fails to close is not the caller's problem
        await asyncio.gather(s.end("user"), s.end("idle"))
        await s.end("error", "late")
        assert rig.of("live.ended") == [{"type": "live.ended", "reason": "user"}]
        assert rig.calls("close") == [()]
    run(scenario)


def test_end_leaves_the_task_running_and_cancels_helpers() -> None:
    async def scenario(rig, s) -> None:
        await s.on_tool_call("do_task", {"goal": "open notes"})
        await s.on_turn(Turn())
        await settle()
        helpers = list(s._helpers)
        assert len(helpers) == 2
        await s.end("user")
        await settle()
        assert all(h.cancelled() for h in helpers)
        assert not rig.handles[0].done.done() and not rig.calls("stop_all")
        rig.handles[0].done.set_result("Opened.")
        await settle()
        assert not rig.calls("add_context")
    run(scenario)


@pytest.mark.parametrize("act", [
    lambda s: s.start("menu", "hi"), lambda s: s.feed_audio(b"\x00\x00"),
    lambda s: s.input_text("hi"), lambda s: s.interrupted("i1", 5),
    lambda s: s.confirm_prompt_done("c1"), lambda s: s.tick(), lambda s: s.on_speech_start(),
    lambda s: s.on_turn(Turn("stop")), lambda s: s.on_audio(b"\x00\x00", "i1"),
    lambda s: s.on_transcript("user", "hi", True), lambda s: s.on_reply_done(),
    lambda s: s.on_error("x"), lambda s: s.on_tool_call("do_task", {"goal": "x"}),
])
def test_nothing_happens_after_the_end(act) -> None:
    async def scenario(rig, s) -> None:
        await s.end("user")
        rig.log.clear()
        rig.events.clear()
        rig.now += 1000
        await act(s)
        assert not rig.log and not rig.events and not rig.goals
        assert s.take_tool_image() is None and not s.confirms.prompts_done
    run(scenario)


def test_confirm_prompt_done_is_remembered() -> None:
    async def scenario(rig, s) -> None:
        await s.confirm_prompt_done("c1")
        assert s.confirms.prompts_done.keys() == {"c1"}
    run(scenario)


# ---- a speech whose turn does not come --------------------------------------------------------

def test_lost_turn_ends_the_session() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        rig.now += 90
        await s.tick()
        assert not s.ended and s.state == "hearing"
        rig.now += 1
        await s.tick()
        assert rig.of("live.ended") == [{
            "type": "live.ended", "reason": "error",
            "message": "Lost track of the conversation. Start Live again."}]
        assert rig.calls("close") == [()]
    run(scenario)


def test_session_goes_on_while_turns_keep_arriving() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        for _ in range(5):     # always one speech ahead, so never done hearing
            await s.on_speech_start()
            rig.now += 60
            await s.on_turn(Turn("go on"))
            await s.tick()
            assert s.state == "hearing" and not s.ended
        rig.now += 91
        await s.tick()
        assert s.ended
    run(scenario)


def test_long_utterance_is_no_lost_turn() -> None:
    async def scenario(rig, s) -> None:
        for _ in range(2):
            await s.on_speech_start()
            rig.now += 50
            await s.tick()
            await s.on_turn(Turn("a long story"))
            await s.on_reply_done()
            rig.now += 50     # quiet, which is not hearing
            await s.tick()
        assert not s.ended and len(rig.calls("respond")) == 2
    run(scenario)


# ---- counting ------------------------------------------------------------------------------------

def test_turns_are_counted_unless_blank() -> None:
    async def scenario(rig, s) -> None:
        await s.input_text("typed")
        for turn in (Turn("spoken"), Turn("  "), Turn()):     # the last: no words, or not yet
            await s.on_speech_start()
            await s.on_turn(turn)
        assert s.turns == 3
        await s.end("user")
        await s.on_turn(Turn("too late"))
        assert s.turns == 3
    run(scenario)


# ---- a reply that does not come ----------------------------------------------------------------

NO_ANSWER = "No answer came back. Try again."


def test_reply_that_never_comes_is_given_up_on() -> None:
    async def scenario(rig, s) -> None:
        await s.on_speech_start()
        await s.on_turn(Turn("what is the weather"))
        rig.now += 60
        await s.tick()
        assert s.state == "thinking" and not rig.of("error") and not rig.calls("interrupt")
        rig.now += 1
        await s.tick()
        assert rig.calls("interrupt") == [(None, 0)]
        assert [e["message"] for e in rig.of("error")] == [NO_ANSWER]
        assert s.state == rig.states[-1] == "listening" and not s.ended
        await s.tick()
        assert len(rig.of("error")) == 1
        # What still comes of it is not played, and noise does not ask for it again.
        await s.on_audio(b"\0\0" * 100, "late")
        assert not rig.of("response.output_audio.delta") and not rig.of("live.interrupt")
        await s.on_speech_start()
        await s.on_turn(Turn(""))
        assert len(rig.calls("respond")) == 1
        rig.now += 121     # the idle clock runs again
        await s.tick()
        assert rig.of("live.ended") == [{"type": "live.ended", "reason": "idle"}]
    run(scenario)


def test_giving_up_does_not_end_a_session_with_a_short_idle_time_at_once() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("hello"))
        rig.now += 61
        await s.tick()
        await s.tick()
        assert s.state == "listening" and not s.ended
        rig.now += 30
        await s.tick()
        assert s.ended
    run(scenario, idle_end_seconds=30)


@pytest.mark.parametrize("sign", ["audio", "tool", "transcript"])
def test_sign_of_life_restarts_the_wait_for_an_answer(sign) -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("what is this"))
        rig.now += 50
        if sign == "audio":
            await s.on_audio(b"\0\0" * 24_000, "one")
            rig.now += 1     # it plays for a second
        elif sign == "tool":
            await s.on_tool_call("look_at_screen", {})
        else:
            await s.on_transcript("assistant", "It is a map.", True)
        rig.now += 60
        await s.tick()
        assert not rig.of("error") and not rig.calls("interrupt")
        rig.now += 1
        await s.tick()
        assert [e["message"] for e in rig.of("error")] == [NO_ANSWER]
    run(scenario)


def test_what_the_user_says_is_no_sign_of_a_reply() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("what is this"))
        rig.now += 50
        await s.on_transcript("user", "what is this", True)
        rig.now += 11
        await s.tick()
        assert [e["message"] for e in rig.of("error")] == [NO_ANSWER]
    run(scenario)


def test_reply_that_goes_quiet_after_a_tool_call_is_closed() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("what is this"))
        await s.on_audio(b"\0\0" * 24_000 * 10, "one")     # ten seconds, "Let me look"
        await s.on_tool_call("look_at_screen", {})
        assert s.state == "speaking"
        rig.now += 70     # 60 s after the end of the audio
        await s.tick()
        assert s.state == "speaking" and not rig.of("error")
        rig.now += 1
        await s.tick()
        assert rig.calls("interrupt") == [(None, 0)] and not rig.of("live.interrupt")
        assert [e["message"] for e in rig.of("error")] == [NO_ANSWER]
        assert s.state == rig.states[-1] == "listening" and not s.ended
        await s.on_audio(b"\0\0" * 100, "late")
        await s.on_reply_done()
        assert len(rig.of("response.output_audio.delta")) == 1 and s.state == "listening"
        await s.on_turn(Turn("and now"))     # the next one is answered
        await s.on_audio(b"\0\0" * 100, "two")
        assert len(rig.of("response.output_audio.delta")) == 2
        await s.on_reply_done()
        rig.now += 121
        await s.tick()
        assert rig.of("live.ended") == [{"type": "live.ended", "reason": "idle"}]
    run(scenario)


def test_long_spoken_answer_is_not_cut() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("tell me a story"))
        # All at once, long before it has been played.
        await s.on_audio(b"\0\0" * 24_000 * 200, "one")
        for _ in range(4):
            rig.now += 50
            await s.tick()
        # Then piece by piece.
        for _ in range(10):
            await s.on_audio(b"\0\0" * 24_000 * 20, "one")
            rig.now += 20
            await s.tick()
        assert s.state == "speaking"
        assert not rig.of("error") and not rig.calls("interrupt") and not rig.of("live.interrupt")
    run(scenario)


def test_long_task_is_not_a_missing_answer() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("mail Sam"))
        await s.on_tool_call("do_task", {"goal": "mail Sam"})
        await s.on_audio(b"\0\0" * 100, "one")
        await s.on_reply_done()
        rig.now += 1000
        await s.tick()
        assert s.state == "working" and not rig.of("error") and not rig.calls("interrupt")
        # One that is asked meanwhile and not answered is, and the task goes on.
        await s.on_turn(Turn("how is it going"))
        rig.now += 61
        await s.tick()
        assert [e["message"] for e in rig.of("error")] == [NO_ANSWER]
        assert s.state == rig.states[-1] == "working" and not rig.calls("stop_all")
    run(scenario)


def test_giving_up_on_a_reply_survives_a_brain_that_cannot_cancel() -> None:
    async def scenario(rig, s) -> None:
        await s.on_turn(Turn("hello"))
        rig.brain.fail = "interrupt"
        rig.now += 61
        await s.tick()
        assert rig.of("error")[-1]["message"] == NO_ANSWER and s.state == "listening"
    run(scenario)
