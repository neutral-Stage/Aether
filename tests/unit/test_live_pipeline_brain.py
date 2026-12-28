"""PipelineBrain: speech to turns, streamed replies, tools, interrupts and history."""
from __future__ import annotations

import asyncio
import copy
import io
import json
import threading
import time
import wave

import numpy as np
import pytest

from aether.core import stop
from aether.core.llm import LLMResponse, _anthropic_messages_to_openai
from aether.live import LiveSession, pipeline_brain
from aether.live.brain import INSTRUCTIONS, TOOLS, Destination
from aether.live.pipeline_brain import PipelineBrain
from aether.live.session import LiveDeps, LiveSettings
from aether.screen_memory.privacy import WindowState

RATE = 24_000
CLAUSE_PCM = b"\x01\x00" * (RATE // 10)     # every clause is 100 ms of audio
SORRY = "Sorry, I couldn't answer that."


def quiet(ms: int) -> bytes:
    return b"\x00\x00" * (RATE * ms // 1000)


def tone(ms: int, level: float = 0.3) -> bytes:
    t = np.arange(RATE * ms // 1000) / RATE
    return (np.sin(2 * np.pi * 220 * t) * level * 32767).astype("<i2").tobytes()


def utterance(ms: int = 400) -> bytes:
    return quiet(200) + tone(ms) + quiet(800)


def seconds(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav)) as wf:
        assert (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) == (RATE, 1, 2)
        return wf.getnframes() / RATE


def says(text: str) -> LLMResponse:
    return LLMResponse(text=text, tool_calls=[], stop_reason="end_turn",
                       raw_content=[{"type": "text", "text": text}] if text else [])


def calls(*names: str, text: str = "", goal: str = "open Safari") -> LLMResponse:
    made = [{"id": f"t-{name}-{i}", "name": name, "input": {"goal": goal} if name == "do_task" else {}}
            for i, name in enumerate(names)]
    return LLMResponse(text=text, tool_calls=made, stop_reason="tool_use",
                       raw_content=([{"type": "text", "text": text}] if text else [])
                       + [{"type": "tool_use", **call} for call in made])


class FakeClient:
    """Plays a script of responses. An exception is raised, a function is called for its result."""

    def __init__(self, *script) -> None:
        self.script = list(script)
        self.requests: list[list[dict]] = []
        self.seen: list[tuple] = []

    def step(self, system, messages, tools, *, abort_event=None):
        self.requests.append(copy.deepcopy(messages))
        self.seen.append((system, tools, abort_event))
        item = self.script.pop(0) if self.script else says("Fine.")
        if callable(item):
            item = item()
        if isinstance(item, Exception):
            raise item
        return item


class StreamingClient(FakeClient):
    """Streams each text in small pieces, then waits for ``gate`` before it returns."""

    gate: threading.Event | None = None

    def step(self, system, messages, tools, *, abort_event=None, on_token=None):
        resp = super().step(system, messages, tools, abort_event=abort_event)
        text = "".join(b["text"] for b in resp.raw_content if b["type"] == "text")
        for i in range(0, len(text), 3):
            on_token(text[i:i + 3])
        if self.gate:
            self.gate.wait(5)
        return resp


class Sink:
    def __init__(self) -> None:
        self.log: list[tuple] = []
        self.turns: list = []
        self.tool_outputs: dict[str, str] = {}
        self.images: list[str] = []
        self.on_tool = None         # an async function to run during a tool call
        self.on_turn_hook = None    # the same for a turn

    def of(self, kind: str) -> list[tuple]:
        return [entry[1:] for entry in self.log if entry[0] == kind]

    async def on_speech_start(self) -> None:
        self.log.append(("speech_start",))

    async def on_turn(self, turn) -> None:
        assert turn.ready
        self.turns.append(turn)
        self.log.append(("turn", await turn.text(0), turn.typed))
        if self.on_turn_hook:
            await self.on_turn_hook()

    async def on_audio(self, pcm16, item_id) -> None:
        self.log.append(("audio", pcm16, item_id))

    async def on_transcript(self, role, text, final) -> None:
        self.log.append(("transcript", role, text, final))

    async def on_tool_call(self, name, args) -> str:
        self.log.append(("tool", name, args))
        if self.on_tool:
            await self.on_tool()
        return self.tool_outputs.get(name, f"{name} ok")

    def take_tool_image(self):
        return self.images.pop(0) if self.images else None

    async def on_reply_done(self) -> None:
        self.log.append(("done",))

    async def on_error(self, message) -> None:
        self.log.append(("error", message))


class Rig:
    def __init__(self, client=None, *, transcribe=None, synthesize=None, sink=None, **options) -> None:
        self.client = client or FakeClient()
        self.sink = sink or Sink()
        self.spoken: list[str] = []
        self.synth_gates: dict[str, threading.Event] = {}     # holds up one clause
        self.synth_fails = False
        self.brain = PipelineBrain(
            client=self.client, model="m-1", transcribe=transcribe or (lambda wav: "hello"),
            synthesize=synthesize or self._synthesize,
            destinations=[Destination("this Mac", ("voice", "text"), True)], **options)

    def _synthesize(self, clause: str) -> bytes:
        self.spoken.append(clause)
        if gate := self.synth_gates.get(clause):
            gate.wait(5)
        if self.synth_fails:
            raise RuntimeError("no voice")
        return CLAUSE_PCM

    async def ask(self, text: str, **respond) -> None:
        await self.brain.user_text(text)
        await self.brain.respond(**respond)

    async def ask_and_wait(self, text: str, **respond) -> None:
        done = len(self.sink.of("done"))
        await self.ask(text, **respond)
        await until(lambda: len(self.sink.of("done")) > done)

    async def next_request(self) -> list[dict]:
        """What the model is sent for a new turn, "next"."""
        count = len(self.client.requests)
        await self.ask("next")
        await until(lambda: len(self.client.requests) > count)
        return self.client.requests[count]


async def until(condition, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.002)


async def settle() -> None:
    """Long enough for anything wrongly on its way to arrive."""
    await asyncio.sleep(0.05)


def play(scenario, *args, **kwargs) -> Rig:
    """Run ``scenario(rig)`` on a started brain, close it, and return the rig."""
    rig = Rig(*args, **kwargs)

    async def main() -> None:
        await rig.brain.start(rig.sink)
        try:
            await scenario(rig)
        finally:
            for gate in rig.synth_gates.values():
                gate.set()
            await rig.brain.close()

    asyncio.run(main())
    return rig


def texts(messages: list[dict], role: str) -> list[str]:
    """Every piece of text by ``role``, tool results left out."""
    out = []
    for message in messages:
        if message["role"] == role:
            content = message["content"]
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            out += [b["text"] for b in blocks if b["type"] == "text"]
    return out


def blocks(messages: list[dict], kind: str) -> list[dict]:
    return [b for m in messages if isinstance(m["content"], list)
            for b in m["content"] if b["type"] == kind]


def images(messages: list[dict]) -> int:
    return json.dumps(messages).count('"type": "image"')


def assert_valid(messages: list[dict]) -> None:
    """Roles alternate from a user message on, nothing is empty, every call has its result."""
    assert [m["role"] for m in messages] == \
        [("user", "assistant")[i % 2] for i in range(len(messages))]
    assert all(m["content"] for m in messages)
    assert [b["id"] for b in blocks(messages, "tool_use")] == \
        [b["tool_use_id"] for b in blocks(messages, "tool_result")]


# ---- hearing ------------------------------------------------------------------------------


def test_describes_itself() -> None:
    brain = Rig().brain
    assert (brain.name, brain.model) == ("pipeline", "m-1")
    assert brain.destinations[0].name == "this Mac"


def test_speech_becomes_a_turn_with_text() -> None:
    heard: list[float] = []

    def transcribe(wav: bytes) -> str:
        heard.append(seconds(wav))
        return " hello "

    async def scenario(rig: Rig) -> None:
        audio = utterance()
        for i in range(0, len(audio), 1000):
            await rig.brain.feed_audio(audio[i:i + 1000])
        await until(lambda: rig.sink.turns)
        await settle()

    rig = play(scenario, transcribe=transcribe)
    assert rig.sink.log == [("speech_start",), ("transcript", "user", "hello", True),
                            ("turn", "hello", False)]
    assert len(heard) == 1 and 0.4 < heard[0] < 1.6


@pytest.mark.parametrize("text", ["", "  \n"])
def test_empty_transcript_is_one_blank_turn(text) -> None:
    async def scenario(rig: Rig) -> None:
        await rig.brain.feed_audio(utterance())
        await until(lambda: rig.sink.turns)
        await settle()
        assert rig.sink.log == [("speech_start",), ("turn", "", False)]
        assert texts(await rig.next_request(), "user") == ["next"]

    play(scenario, transcribe=lambda wav: text)


def test_transcribe_failure_is_a_blank_turn_and_keeps_listening() -> None:
    script = [RuntimeError("no network"), "hello"]

    def transcribe(wav: bytes) -> str:
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def scenario(rig: Rig) -> None:
        await rig.brain.feed_audio(utterance())
        await until(lambda: len(rig.sink.turns) == 1)
        await rig.brain.feed_audio(utterance())
        await until(lambda: len(rig.sink.turns) == 2)
        await settle()

    rig = play(scenario, transcribe=transcribe)
    assert rig.sink.of("turn") == [("", False), ("hello", False)]
    assert len(rig.sink.of("speech_start")) == 2 and not rig.sink.of("error")


def test_transcription_that_hangs_is_a_blank_turn(monkeypatch) -> None:
    monkeypatch.setattr(pipeline_brain, "TRANSCRIBE_SECONDS", 0.05)
    gate = threading.Event()

    async def scenario(rig: Rig) -> None:
        await rig.brain.feed_audio(utterance())
        await until(lambda: rig.sink.turns)
        gate.set()
        await settle()

    rig = play(scenario, transcribe=lambda wav: gate.wait(5) and "too late")
    assert rig.sink.of("turn") == [("", False)]


@pytest.mark.parametrize("why", ["error", "hangs"])
def test_two_failed_transcriptions_in_a_row_end_live(monkeypatch, why) -> None:
    gate = threading.Event()

    def transcribe(wav: bytes) -> str:
        if why == "error":
            raise RuntimeError("401 invalid key\nmore about it")
        gate.wait(5)
        return "too late"

    async def scenario(rig: Rig) -> None:
        for n in (1, 2):
            await rig.brain.feed_audio(utterance())
            await until(lambda n=n: len(rig.sink.turns) == n)
            assert len(rig.sink.of("error")) == 0 or n == 2
        await until(lambda: rig.sink.of("error"))
        gate.set()
        await settle()

    if why == "hangs":
        monkeypatch.setattr(pipeline_brain, "TRANSCRIBE_SECONDS", 0.05)
    rig = play(scenario, transcribe=transcribe)
    reason = "401 invalid key" if why == "error" else "it takes too long"
    assert rig.sink.log[-2:] == [
        ("turn", "", False), ("error", f"Speech recognition is not working: {reason}")]
    assert rig.sink.of("turn") == [("", False)] * 2 and len(rig.sink.of("error")) == 1


@pytest.mark.parametrize("between", ["hello", ""])     # nothing understood is no failure
def test_transcription_that_works_in_between_starts_the_count_again(between) -> None:
    script = [RuntimeError("no network"), between, RuntimeError("no network"), between]

    def transcribe(wav: bytes) -> str:
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def scenario(rig: Rig) -> None:
        for n in range(1, 5):
            await rig.brain.feed_audio(utterance())
            await until(lambda n=n: len(rig.sink.turns) == n)
        await settle()

    rig = play(scenario, transcribe=transcribe)
    assert [text for text, _ in rig.sink.of("turn")] == ["", between] * 2
    assert not rig.sink.of("error")


def test_turns_come_in_speech_order_whichever_text_is_first() -> None:
    first = threading.Event()
    finished: list[str] = []

    def transcribe(wav: bytes) -> str:
        text = "long" if seconds(wav) > 1.8 else "short"
        if text == "long":
            first.wait(5)
        finished.append(text)
        return text

    async def scenario(rig: Rig) -> None:
        await rig.brain.feed_audio(utterance(1200))
        await rig.brain.feed_audio(utterance(300))
        await until(lambda: finished == ["short"])
        await settle()
        assert not rig.sink.turns
        first.set()
        await until(lambda: len(rig.sink.turns) == 2)

    rig = play(scenario, transcribe=transcribe)
    assert rig.sink.of("turn") == [("long", False), ("short", False)]


def test_every_speech_start_gets_exactly_one_turn() -> None:
    outcomes = ["a", "", RuntimeError("x"), "b", " ", "c"]
    lock = threading.Lock()

    def transcribe(wav: bytes) -> str:
        # The utterance's length says which one it is, as the calls overlap.
        n = round((seconds(wav) - 1.0) / 0.2) - 1
        with lock:
            item = outcomes[n]
        time.sleep(0.01 * (len(outcomes) - n))
        if isinstance(item, Exception):
            raise item
        return item

    async def scenario(rig: Rig) -> None:
        # All in one piece: several events come out of one call.
        audio = b"".join(utterance(200 * (n + 1)) for n in range(len(outcomes)))
        await rig.brain.feed_audio(quiet(200) + audio)
        await until(lambda: len(rig.sink.turns) >= len(outcomes))
        await settle()

    rig = play(scenario, transcribe=transcribe)
    assert len(rig.sink.of("speech_start")) == len(outcomes)
    assert [text for text, _ in rig.sink.of("turn")] == ["a", "", "", "b", "", "c"]


def test_a_slow_turn_does_not_hold_up_hearing() -> None:
    async def scenario(rig: Rig) -> None:
        release = asyncio.Event()
        rig.sink.on_turn_hook = release.wait
        await rig.brain.feed_audio(utterance())
        await until(lambda: rig.sink.turns)
        await asyncio.wait_for(rig.brain.feed_audio(utterance()), 2)
        assert len(rig.sink.of("speech_start")) == 2
        assert len(rig.sink.turns) == 1
        release.set()
        await until(lambda: len(rig.sink.turns) == 2)

    play(scenario)


def test_typed_turn_has_no_speech_start() -> None:
    async def scenario(rig: Rig) -> None:
        await rig.brain.user_text("open Safari")
        await settle()

    rig = play(scenario)
    assert rig.sink.log == [("turn", "open Safari", True)]


def test_turns_without_a_respond_are_covered_by_the_next_reply() -> None:
    said = ["what is", "the time"]

    async def scenario(rig: Rig) -> None:
        for n in (1, 2):
            await rig.brain.feed_audio(utterance())
            await until(lambda n=n: len(rig.sink.turns) == n)
        assert not rig.client.requests     # nothing is answered before `respond`
        await rig.brain.respond()
        await until(lambda: rig.sink.of("done"))

    rig = play(scenario, transcribe=lambda wav: said.pop(0))
    assert texts(rig.client.requests[0], "user") == ["what is", "the time"]
    assert_valid(rig.client.requests[0])


def test_no_barge_in_from_silence_frames() -> None:
    async def scenario(rig: Rig) -> None:
        rig.synth_gates["One."] = threading.Event()
        await rig.ask("hi")
        await until(lambda: rig.spoken)
        for _ in range(100):
            await rig.brain.feed_audio(quiet(20))
            await rig.brain.feed_audio(tone(20, 0.005))
        assert not rig.sink.of("speech_start")
        await rig.brain.feed_audio(tone(300))     # a real voice does get through
        assert len(rig.sink.of("speech_start")) == 1

    play(scenario, FakeClient(says("One.")))


# ---- replying -----------------------------------------------------------------------------


@pytest.mark.parametrize("client", [FakeClient, StreamingClient])
def test_respond_streams_clauses_as_audio_in_order(client) -> None:
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("hi")
        await rig.ask_and_wait("again")

    rig = play(scenario, client(says("One. Two."), says("Three.")))
    assert rig.spoken == ["One.", "Two.", "Three."]
    assert [entry for entry in rig.sink.log if entry[0] != "turn"] == [
        ("audio", CLAUSE_PCM, "p-1"), ("audio", CLAUSE_PCM, "p-1"),
        ("transcript", "assistant", "One. Two.", True), ("done",),
        ("audio", CLAUSE_PCM, "p-2"), ("transcript", "assistant", "Three.", True), ("done",)]
    system, tools, abort = rig.client.seen[0]
    assert system == INSTRUCTIONS and tools == TOOLS and abort is stop.abort_event()
    assert rig.client.requests[1] == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "text", "text": "One. Two."}]},
        {"role": "user", "content": "again"}]


def test_first_clause_is_spoken_while_the_model_still_writes() -> None:
    client = StreamingClient(says("One is here. Two"))
    client.gate = threading.Event()

    async def scenario(rig: Rig) -> None:
        await asyncio.wait_for(rig.ask("hi"), 1)     # returns before the reply is over
        try:
            await until(lambda: rig.sink.of("audio"))
            assert rig.spoken == ["One is here."] and not rig.sink.of("done")
        finally:
            client.gate.set()
        await until(lambda: rig.sink.of("done"))
        assert rig.spoken == ["One is here.", "Two"]

    play(scenario, client)


def test_a_tool_call_written_as_text_is_not_spoken() -> None:
    text = '{"name": "do_task", "arguments": {"goal": "open Safari"}}'
    call = {"id": "c1", "name": "do_task", "input": {"goal": "open Safari"}}
    as_text = LLMResponse(text="", tool_calls=[call], stop_reason="tool_use",
                          raw_content=[{"type": "text", "text": text}])

    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("open Safari")

    rig = play(scenario, StreamingClient(as_text, says("On it.")))
    assert rig.spoken == ["On it."]
    assert rig.sink.of("tool") == [("do_task", {"goal": "open Safari"})]
    assert_valid(rig.client.requests[1])
    assert texts(rig.client.requests[1], "assistant") == [text]


def test_synthesize_failure_still_sends_transcript() -> None:
    async def scenario(rig: Rig) -> None:
        rig.synth_fails = True
        await rig.ask_and_wait("hi")

    rig = play(scenario, FakeClient(says("One. Two.")))
    assert rig.spoken == ["One.", "Two."] and not rig.sink.of("audio")
    assert rig.sink.log[-2:] == [("transcript", "assistant", "One. Two.", True), ("done",)]


def test_a_clause_without_audio_is_skipped() -> None:
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("hi")

    rig = play(scenario, FakeClient(says("One. Two.")),
               synthesize=lambda clause: b"" if clause == "One." else CLAUSE_PCM)
    assert rig.sink.of("audio") == [(CLAUSE_PCM, "p-1")]
    assert rig.sink.of("transcript") == [("assistant", "One. Two.", True)]


def test_model_failure_is_spoken_and_the_next_reply_works() -> None:
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("hi")
        await rig.ask_and_wait("again")

    rig = play(scenario, FakeClient(RuntimeError("overloaded"), says("Better.")))
    assert rig.spoken == [SORRY, "Better."]
    assert rig.sink.of("transcript")[0] == ("assistant", SORRY, True)
    assert len(rig.sink.of("done")) == 2 and not rig.sink.of("error")
    assert_valid(rig.client.requests[1])


def test_a_stopped_model_call_ends_the_reply_without_a_word(caplog) -> None:
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("hi")

    caplog.set_level("INFO", logger="aether.live.pipeline_reply")
    rig = play(scenario, FakeClient(stop.StopRequested()))
    assert not rig.spoken and not rig.sink.of("transcript")
    assert [r.getMessage() for r in caplog.records] == ["reply ended: stop is set"]


# ---- screenshots, notes and history -------------------------------------------------------


@pytest.fixture
def png(tmp_path):
    path = tmp_path / "s.png"
    path.write_bytes(b"\x89PNG fake")
    return str(path)


def test_screen_png_is_attached_as_image_block(png) -> None:
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("what is this", screen_png=png, note="The window is Notes.")

    message, = play(scenario).client.requests[0]
    kinds = [block["type"] for block in message["content"]]
    assert message["role"] == "user" and kinds == ["text", "image", "text"]
    assert message["content"][0]["text"] == "what is this"
    assert message["content"][1]["source"]["media_type"] == "image/png"
    assert "The window is Notes." in message["content"][2]["text"]


def test_only_the_latest_screenshot_stays(png) -> None:
    async def scenario(rig: Rig) -> None:
        for n in range(3):
            await rig.ask_and_wait(f"q{n}", screen_png=png)
        await rig.ask_and_wait("and now")     # not sent again while the screen is the same

    requests = play(scenario).client.requests
    assert [images(request) for request in requests] == [1, 1, 1, 1]
    for request in requests:
        assert_valid(request)


def test_an_unreadable_screenshot_does_not_cost_the_reply(tmp_path) -> None:
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("hi", screen_png=str(tmp_path / "gone.png"))

    rig = play(scenario, FakeClient(says("Hello.")))
    assert rig.spoken == ["Hello."] and images(rig.client.requests[0]) == 0


def test_add_context_respond_true_triggers_a_reply() -> None:
    async def scenario(rig: Rig) -> None:
        await rig.brain.add_context("A task is waiting for a yes.", respond=False)
        await settle()
        assert not rig.client.requests
        await rig.brain.add_context("Task finished: done", respond=True)
        await until(lambda: rig.sink.of("done"))

    rig = play(scenario, FakeClient(says("It is done.")))
    assert texts(rig.client.requests[0], "user") == \
        ["[note] A task is waiting for a yes.", "[note] Task finished: done"]
    assert rig.spoken == ["It is done."] and not rig.sink.turns


def test_history_is_capped() -> None:
    async def scenario(rig: Rig) -> None:
        for n in range(5):
            await rig.ask_and_wait(f"q{n}")

    script = [r for n in range(5) for r in (calls("do_task"), says(f"a{n}."))]
    rig = play(scenario, FakeClient(*script), history_turns=2)
    last = rig.client.requests[-1]
    assert texts(last, "user") == ["q3", "q4"] and texts(last, "assistant") == ["a3."]
    for request in rig.client.requests:
        assert_valid(request)


def test_turns_that_are_never_answered_do_not_pile_up() -> None:
    async def scenario(rig: Rig) -> None:
        for n in range(200):
            await rig.brain.user_text(f"q{n}")
        await rig.brain.respond()
        await until(lambda: rig.sink.of("done"))

    asked = texts(play(scenario, history_turns=2).client.requests[0], "user")
    assert len(asked) < 40 and asked[-1] == "q199"


# ---- tools --------------------------------------------------------------------------------


def test_tool_call_round_trip() -> None:
    async def scenario(rig: Rig) -> None:
        rig.sink.tool_outputs["do_task"] = "The task has started."
        await rig.ask_and_wait("open Safari")

    rig = play(scenario, FakeClient(calls("do_task", text="Opening it."), says("It is on its way.")))
    assert rig.sink.of("tool") == [("do_task", {"goal": "open Safari"})]
    result, = blocks(rig.client.requests[1], "tool_result")
    assert result["content"] == "The task has started."
    assert_valid(rig.client.requests[1])
    assert rig.spoken == ["Opening it.", "It is on its way."]
    assert {item for _, item in rig.sink.of("audio")} == {"p-1"}
    assert rig.sink.of("transcript") == [("assistant", "Opening it. It is on its way.", True)]
    assert len(rig.sink.of("done")) == 1


def test_at_most_four_tool_rounds() -> None:
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("look")
        assert_valid(await rig.next_request())

    rig = play(scenario, FakeClient(*[calls("look_at_screen")] * 5))
    assert len(rig.sink.of("tool")) == 4
    assert rig.spoken[0] == SORRY     # rather than nothing at all


def test_look_at_screen_image_goes_with_its_result(png) -> None:
    async def scenario(rig: Rig) -> None:
        rig.sink.images = [png]
        await rig.ask_and_wait("what is this", screen_png=png)

    rig = play(scenario, FakeClient(calls("look_at_screen"), says("A note.")))
    result, = blocks(rig.client.requests[1], "tool_result")
    assert [b["type"] for b in result["content"]] == ["text", "image"]
    assert result["content"][0]["text"] == "look_at_screen ok"
    assert images(rig.client.requests[1]) == 1     # it replaces the one sent with the turn


@pytest.mark.parametrize("sees", [True, False])
def test_words_after_a_reply_cut_at_its_screenshot_keep_their_place(png, sees) -> None:
    """The tool's result and the user's next words are one turn then. What an OpenAI-compatible
    server gets for it: the result, the words, and the screenshot last."""
    release = threading.Event()

    def writing() -> LLMResponse:
        release.wait(5)
        return says("Too late.")

    async def scenario(rig: Rig) -> None:
        rig.sink.images = [png]
        await rig.ask("what is this")
        await until(lambda: len(rig.client.requests) == 2)     # the look is over, no answer yet
        try:
            messages = await rig.next_request()
        finally:
            release.set()
        assert_valid(messages)
        assert [b["type"] for b in messages[-1]["content"]] == ["tool_result", "text"]
        result, words, screenshot = _anthropic_messages_to_openai("", messages, images=sees)[-3:]
        assert result == {"role": "tool", "tool_call_id": "t-look_at_screen-0",
                          "content": "look_at_screen ok"}
        assert words == {"role": "user", "content": "next"}
        assert screenshot["role"] == "user"
        if sees:
            assert [p["type"] for p in screenshot["content"]] == ["text", "image_url"]
            assert screenshot["content"][0]["text"] == "Images returned by the tool calls above:"
        else:
            assert screenshot["content"].startswith("[1 screenshot(s) omitted:")

    play(scenario, FakeClient(calls("look_at_screen"), writing))


def test_look_at_screen_without_an_image() -> None:
    class PlainSink(Sink):
        take_tool_image = None

    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("what is this")

    for sink in (Sink(), PlainSink()):
        rig = play(scenario, FakeClient(calls("look_at_screen"), says("No idea.")), sink=sink)
        result, = blocks(rig.client.requests[1], "tool_result")
        assert result["content"] == "look_at_screen ok"


@pytest.mark.parametrize("tool", ["stop_task", "end_session"])
def test_no_model_call_after_stop_or_end(tool) -> None:
    async def scenario(rig: Rig) -> None:
        rig.synth_gates["Okay."] = threading.Event()     # still to be spoken when the tool runs
        await rig.ask("stop that")
        await until(lambda: rig.sink.of("tool"))
        rig.synth_gates["Okay."].set()
        await until(lambda: rig.sink.of("done"))
        await settle()
        assert len(rig.client.requests) == 1 and len(rig.sink.of("done")) == 1
        assert not rig.sink.of("audio")     # the item was silenced
        request = await rig.next_request()
        assert_valid(request)
        assert blocks(request, "tool_use")[0]["name"] == tool
        assert not texts(request, "assistant")

    play(scenario, FakeClient(calls(tool, text="Okay."), says("Never said.")))


# ---- cutting a reply ----------------------------------------------------------------------


async def _playing_one(rig: Rig) -> None:
    """A reply of three clauses: the first was sent, the second is being synthesized."""
    rig.synth_gates["Two."] = threading.Event()
    await rig.ask("count")
    await until(lambda: rig.spoken == ["One.", "Two."])
    assert len(rig.sink.of("audio")) == 1


def test_interrupt_stops_remaining_clauses_and_trims_history() -> None:
    async def scenario(rig: Rig) -> None:
        await _playing_one(rig)
        await rig.brain.interrupt("p-1", 60)
        rig.synth_gates["Two."].set()
        await settle()
        assert rig.spoken == ["One.", "Two."]
        assert len(rig.sink.of("audio")) == 1
        assert not rig.sink.of("done") and not rig.sink.of("transcript")
        assert texts(await rig.next_request(), "assistant") == ["One."]

    play(scenario, FakeClient(says("One. Two. Three.")))


@pytest.mark.parametrize("heard_ms, kept", [(0, []), (100, ["One."]), (150, ["One. Two."]),
                                            (900, ["One. Two. Three."])])
def test_interrupt_after_the_reply_is_done_trims_it(heard_ms, kept) -> None:
    """Audio is sent faster than it plays, so this is the usual case."""
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("count")
        await rig.brain.interrupt("p-1", heard_ms)
        request = await rig.next_request()
        assert texts(request, "assistant") == kept
        assert_valid(request)

    play(scenario, FakeClient(says("One. Two. Three.")))


def test_interrupt_with_nothing_heard_drops_the_reply() -> None:
    async def scenario(rig: Rig) -> None:
        await _playing_one(rig)
        await rig.brain.interrupt(None, 0)
        rig.synth_gates["Two."].set()
        await settle()
        assert not rig.sink.of("done") and len(rig.sink.of("audio")) == 1
        request = await rig.next_request()
        assert request == [{"role": "user", "content": [{"type": "text", "text": "count"},
                                                        {"type": "text", "text": "next"}]}]

    play(scenario, FakeClient(says("One. Two. Three.")))


def test_interrupt_without_a_reply_does_nothing() -> None:
    async def scenario(rig: Rig) -> None:
        await rig.brain.interrupt(None, 0)
        await rig.brain.interrupt("p-9", 100)
        await rig.ask_and_wait("hi")
        await rig.brain.interrupt(None, 0)     # it is over: nothing is being produced
        assert texts(await rig.next_request(), "assistant") == ["Hello."]

    play(scenario, FakeClient(says("Hello.")))


def test_finished_tool_calls_survive_an_interrupt(png) -> None:
    second = threading.Event()

    async def scenario(rig: Rig) -> None:
        await rig.ask("open Safari", screen_png=png)
        await until(lambda: len(rig.client.requests) == 2)
        await rig.brain.interrupt(None, 0)
        await rig.brain.respond()     # only noise: the same turn is answered after all
        await until(lambda: rig.sink.of("done"))
        second.set()

    rig = play(scenario, FakeClient(calls("do_task", text="Opening it."),
                                    lambda: second.wait(5) and says("Dropped."), says("On it.")))
    request = rig.client.requests[2]
    assert [b["name"] for b in blocks(request, "tool_use")] == ["do_task"]
    assert not texts(request, "assistant") and images(request) == 1
    assert_valid(request)
    assert rig.sink.of("transcript") == [("assistant", "On it.", True)]


def test_a_tool_call_under_way_is_finished_and_remembered() -> None:
    """Half a do_task would leave a run that neither the session nor the model knows of."""
    async def scenario(rig: Rig) -> None:
        release, finished = asyncio.Event(), []

        async def slow() -> None:
            await release.wait()
            finished.append(True)

        rig.sink.on_tool = slow
        await rig.ask("open Safari")
        await until(lambda: rig.sink.of("tool"))
        await rig.brain.interrupt(None, 0)
        release.set()
        await until(lambda: finished)
        await settle()
        assert len(rig.client.requests) == 1 and not rig.sink.of("done")
        request = await rig.next_request()
        # Only the first of the two calls was made.
        assert [b["id"] for b in blocks(request, "tool_use")] == ["t-do_task-0"]
        assert_valid(request)

    play(scenario, FakeClient(calls("do_task", "look_at_screen")))


def test_a_new_respond_silences_the_old_reply() -> None:
    async def scenario(rig: Rig) -> None:
        await _playing_one(rig)
        await rig.ask("something else")
        rig.synth_gates["Two."].set()
        await until(lambda: rig.sink.of("done"))
        await settle()

    rig = play(scenario, FakeClient(says("One. Two. Three."), says("Else.")))
    assert [item for _, item in rig.sink.of("audio")] == ["p-1", "p-2"]
    assert rig.sink.of("transcript") == [("assistant", "Else.", True)]
    assert len(rig.sink.of("done")) == 1
    # The old one keeps its place, before the turn that cut it.
    assert [m["role"] for m in rig.client.requests[1]] == ["user", "assistant", "user"]
    assert texts(rig.client.requests[1], "assistant") == ["One."]


def test_a_replaced_model_call_is_dropped() -> None:
    first = threading.Event()

    async def scenario(rig: Rig) -> None:
        await rig.ask("one")
        await until(lambda: rig.client.requests)
        await rig.ask_and_wait("two")
        first.set()
        await settle()

    rig = play(scenario, FakeClient(lambda: first.wait(5) and says("Late."), says("Now.")))
    assert rig.spoken == ["Now."] and len(rig.sink.of("done")) == 1


def test_interrupt_of_an_older_reply_leaves_the_newer_one_alone() -> None:
    async def scenario(rig: Rig) -> None:
        await rig.ask_and_wait("count")
        rig.synth_gates["Else."] = threading.Event()
        await rig.ask("something else")
        await until(lambda: "Else." in rig.spoken)
        await rig.brain.interrupt("p-1", 50)
        rig.synth_gates["Else."].set()
        await until(lambda: len(rig.sink.of("done")) == 2)
        assert texts(await rig.next_request(), "assistant") == ["One.", "Else."]

    play(scenario, FakeClient(says("One. Two."), says("Else.")))


# ---- closing ------------------------------------------------------------------------------


def test_close_drops_everything_and_is_safe_twice() -> None:
    gate = threading.Event()

    async def scenario(rig: Rig) -> None:
        await _playing_one(rig)
        await rig.brain.feed_audio(utterance())     # its text is still on its way
        await rig.brain.close()
        await rig.brain.close()
        gate.set()
        rig.synth_gates["Two."].set()
        before = list(rig.sink.log)
        await rig.brain.feed_audio(utterance())
        await rig.brain.respond()
        await rig.brain.user_text("hi")
        await rig.brain.add_context("x", respond=True)
        await rig.brain.interrupt("p-1", 0)
        await settle()
        assert rig.sink.log == before
        assert len(asyncio.all_tasks()) == 1

    play(scenario, FakeClient(says("One. Two. Three.")), transcribe=lambda wav: gate.wait(5) and "hi")


@pytest.mark.parametrize("method", ["on_speech_start", "on_turn", "on_audio", "on_transcript",
                                    "on_tool_call", "on_reply_done"])
def test_close_from_inside_a_sink_method(method) -> None:
    after: list[str] = []

    class ClosingSink(Sink):
        brain = None

    async def scenario(rig: Rig) -> None:
        original = getattr(rig.sink, method)

        async def closing(*args):
            result = await original(*args)
            await rig.brain.close()
            await asyncio.sleep(0)     # the caller is not cancelled under the sink's feet
            after.append(method)
            rig.sink.log.append(("closed",))
            return result

        setattr(rig.sink, method, closing)
        if method in ("on_speech_start", "on_turn"):
            await rig.brain.feed_audio(utterance() + utterance())
        else:
            await rig.ask("hi")
        await until(lambda: after)
        await settle()
        assert after == [method] and rig.sink.log[-1] == ("closed",)
        assert len(asyncio.all_tasks()) == 1

    play(scenario, FakeClient(calls("end_session"), says("x")) if method == "on_tool_call"
         else FakeClient(says("One. Two.")), sink=ClosingSink())


def test_with_a_real_session() -> None:
    """Speech in, a spoken reply out, then the model ends the session."""
    said = ["hi there", "that is all"]
    events: list[dict] = []

    async def nothing(*_args) -> None:
        return None

    async def emit(event: dict) -> None:
        events.append(event)

    async def front() -> WindowState:
        return WindowState("Notes", "com.apple.Notes", "Trip")

    rig = Rig(FakeClient(says("Hello."), calls("end_session")), transcribe=lambda wav: said.pop(0))

    async def main() -> None:
        session = LiveSession(rig.brain, LiveDeps(
            emit=emit, start_task=nothing, stop_all=nothing, clear_stop=lambda: None,
            capture_screen=nothing, front_window=front, pending_confirmation=lambda runs: None,
            resolve_confirmation=lambda rid, ok: False, pending_question=lambda runs: None,
            resolve_question=lambda rid, text: False), LiveSettings())
        await session.start("test")
        await session.feed_audio(utterance())
        await until(lambda: {"type": "live.state", "state": "listening"} in events[1:])
        await session.feed_audio(utterance())
        await until(lambda: session.ended)
        await settle()
        assert len(asyncio.all_tasks()) == 1

    asyncio.run(main())
    states = [e["state"] for e in events if e["type"] == "live.state"]
    assert states[:5] == ["listening", "hearing", "thinking", "speaking", "listening"]
    assert events[-1] == {"type": "live.ended", "reason": "user"}
    assert not [e for e in events if e["type"] == "error"]
