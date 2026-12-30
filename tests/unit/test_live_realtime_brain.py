"""RealtimeBrain: server events to turns, replies and tools, against a fake WebSocket."""
from __future__ import annotations

import asyncio
import base64
import json

import pytest

from aether.live.brain import INSTRUCTIONS, TOOLS, Destination
from aether.live.realtime_brain import RealtimeBrain
from aether.voice import realtime as rt

from . import test_live_session as live
from .test_live_pipeline_brain import Sink as PipelineSink
from .test_live_pipeline_brain import settle, until
from .test_realtime import FakeWS

MS = b"\x01\x00" * 24     # one millisecond of audio


class Server(FakeWS):
    """The OpenAI end of the socket: a test pushes its events one by one."""

    def __init__(self) -> None:
        super().__init__()
        self.events: asyncio.Queue[str | None] = asyncio.Queue()
        self.answered = 0          # requests for a response, created or refused
        self.echoes = True         # a response carries the metadata of its request

    async def __anext__(self) -> str:
        event = await self.events.get()
        if event is None:
            raise StopAsyncIteration
        return event

    async def send(self, text: str) -> None:
        assert not self.closed, "sent on a closed socket"
        await super().send(text)

    def push(self, kind: str, **fields) -> None:
        self.events.put_nowait(json.dumps({"type": kind, **fields}))

    def hang_up(self) -> None:
        self.events.put_nowait(None)

    def started(self, item: str) -> None:
        self.push("input_audio_buffer.speech_started", item_id=item)

    def committed(self, item: str) -> None:
        self.push("input_audio_buffer.committed", item_id=item)

    def heard(self, item: str, text: str) -> None:
        self.push("conversation.item.input_audio_transcription.completed", item_id=item, transcript=text)

    def _next_request(self) -> dict:
        requests = [m for m in self.sent if m["type"] == "response.create"][self.answered:]
        self.answered += bool(requests)
        return requests[0] if requests else {}

    def created(self, response: str) -> None:
        metadata = self._next_request().get("response", {}).get("metadata") if self.echoes else None
        self.push("response.created",
                  response={"id": response, "status": "in_progress", "metadata": metadata})

    def refuse(self, message: str, code: str, *, named: bool = True) -> None:
        """Answer the oldest request with an error, which may or may not say which it was."""
        event_id = self._next_request().get("event_id")
        self.error(message, code, event_id if named else None)

    def audio(self, response: str, item: str, ms: int = 100) -> None:
        self.push("response.output_audio.delta", response_id=response, item_id=item,
                  delta=base64.b64encode(MS * ms).decode())

    def said(self, response: str, item: str, text: str) -> None:
        self.push("response.output_audio_transcript.done", response_id=response, item_id=item,
                  transcript=text)

    def call(self, response: str, call_id: str, name: str, arguments: str = "{}") -> None:
        self.push("response.function_call_arguments.done", response_id=response, call_id=call_id,
                  name=name, arguments=arguments)

    def done(self, response: str, status: str = "completed", **fields) -> None:
        self.push("response.done", response={"id": response, "status": status, **fields})

    def error(self, message: str, code: str | None = None, event_id: str | None = None) -> None:
        self.push("error", error={"type": "invalid_request_error", "code": code, "message": message,
                                  "event_id": event_id})

    def confirm(self) -> None:
        self.push("session.updated", session={})

    def kinds(self) -> list[str]:
        """What was sent after the session update, items by their kind."""
        out = []
        for message in self.sent[1:]:
            item = message.get("item")
            if item is None:
                out.append(message["type"])
            elif item["type"] == "message":
                out.append(f"{item['role']}:{item['content'][0]['type']}")
            else:
                out.append(item["type"])
        return out

    def outputs(self) -> dict[str, str]:
        return {m["item"]["call_id"]: m["item"]["output"] for m in self.sent
                if m.get("item", {}).get("type") == "function_call_output"}


class Sink(PipelineSink):
    async def on_turn(self, turn) -> None:
        self.turns.append(turn)
        self.log.append(("turn", turn.typed))
        if self.on_turn_hook:
            await self.on_turn_hook()


class Rig:
    def __init__(self, **options) -> None:
        self.server = Server()
        self.sink = Sink()
        self.brain = RealtimeBrain(rt.RealtimeConfig(api_key="k", model="m-1"), ws=self.server, **options)

    async def reply(self, response: str, **respond) -> None:
        """Ask for a reply that the server then begins."""
        await self.brain.respond(**respond)
        self.server.created(response)
        await settle()


def play(scenario, *, confirmed: bool = True, **options) -> Rig:
    async def main() -> Rig:
        rig = Rig(**options)
        if confirmed:
            rig.server.confirm()
        await rig.brain.start(rig.sink)
        try:
            await scenario(rig, rig.server)
            await settle()
        finally:
            await rig.brain.close()
        return rig

    return asyncio.run(main())


@pytest.fixture
def png(tmp_path) -> str:
    path = tmp_path / "s.png"
    path.write_bytes(b"\x89PNG fake")
    return str(path)


# ---- setting up -----------------------------------------------------------------------------


def test_describes_itself_and_sets_up_the_session() -> None:
    async def scenario(rig, server) -> None:
        pass

    rig = play(scenario)
    assert (rig.brain.name, rig.brain.model) == ("realtime", "m-1")
    assert rig.brain.destinations == [Destination("OpenAI", ("voice", "screen", "text"), False)]
    session = rig.server.sent[0]["session"]
    assert session["instructions"] == INSTRUCTIONS
    assert session["audio"]["input"]["turn_detection"] == {
        "type": "server_vad", "create_response": False, "interrupt_response": True}
    assert session["tools"] == [
        {"type": "function", "name": t["name"], "description": t["description"],
         "parameters": t["input_schema"]} for t in TOOLS]
    assert rig.server.closed


def test_audio_is_streamed_and_never_committed() -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.feed_audio(MS)
        await rig.brain.feed_audio(b"")

    assert play(scenario).server.kinds() == ["input_audio_buffer.append"]


# ---- hearing --------------------------------------------------------------------------------


def test_every_speech_start_gets_one_turn_in_order() -> None:
    async def scenario(rig, server) -> None:
        for i in range(3):
            server.started(f"u{i}")
            server.committed(f"u{i}")

    rig = play(scenario)
    assert rig.sink.log == [("speech_start",), ("turn", False)] * 3


def test_speech_can_start_again_before_the_first_is_committed() -> None:
    async def scenario(rig, server) -> None:
        server.started("u1")
        server.started("u1")     # the same speech, reported twice
        server.started("u2")
        server.committed("u1")
        server.committed("u2")
        await settle()
        server.heard("u2", "second")
        server.heard("u1", "first")

    rig = play(scenario)
    assert rig.sink.log[:4] == [("speech_start",)] * 2 + [("turn", False)] * 2
    assert [t._text for t in rig.sink.turns] == ["first", "second"]  # noqa: SLF001


def test_speech_the_server_never_commits_gets_a_blank_turn_once_a_newer_one_is() -> None:
    async def scenario(rig, server) -> None:
        for item in ("a", "b", "c", "d"):
            server.started(item)
        server.committed("c")
        await settle()
        assert [t._text for t in rig.sink.turns] == ["", "", None]  # noqa: SLF001
        server.heard("c", "yes")
        # Whatever still comes for the others, they had their turn.
        server.committed("a")
        server.committed("c")
        server.heard("a", "late")
        server.committed("d")

    rig = play(scenario)
    assert rig.sink.log[:7] == [("speech_start",)] * 4 + [("turn", False)] * 3
    assert [t._text for t in rig.sink.turns] == ["", "", "yes", None]  # noqa: SLF001
    assert not any(t.typed for t in rig.sink.turns)


def test_commit_of_an_unknown_item_takes_only_the_oldest_speech() -> None:
    async def scenario(rig, server) -> None:
        server.started("a")
        server.started("b")
        server.committed("x")
        server.committed("b")

    rig = play(scenario)
    assert rig.sink.log == [("speech_start",)] * 2 + [("turn", False)] * 2
    assert [t._text for t in rig.sink.turns] == [None, None]  # noqa: SLF001


def test_stray_and_repeated_commits_make_no_turn() -> None:
    async def scenario(rig, server) -> None:
        server.committed("stray")
        server.heard("stray", "yes")
        server.started("u1")
        server.committed("stray")
        await settle()
        assert not rig.sink.turns
        server.committed("u1")
        server.committed("u1")
        server.started("u2")
        server.committed("u1")

    rig = play(scenario)
    assert rig.sink.log == [("speech_start",), ("turn", False), ("speech_start",)]


def test_speech_never_committed_gets_nothing_on_close() -> None:
    async def scenario(rig, server) -> None:
        server.started("u1")

    assert play(scenario).sink.log == [("speech_start",)]


def test_commit_then_transcript_resolves_turn() -> None:
    async def scenario(rig, server) -> None:
        server.started("u1")
        server.committed("u1")
        await settle()
        turn = rig.sink.turns[0]
        assert not turn.ready
        server.heard("u1", "open Safari")
        assert await turn.text(1) == "open Safari"

    assert play(scenario).sink.of("transcript") == [("user", "open Safari", True)]


def test_a_turn_being_handled_holds_up_neither_its_text_nor_new_speech() -> None:
    async def scenario(rig, server) -> None:
        async def wait_for_text() -> None:
            texts.append(await rig.sink.turns[0].text(2))

        rig.sink.on_turn_hook = wait_for_text
        server.started("u1")
        server.committed("u1")
        server.started("u2")
        await settle()
        assert rig.sink.log == [("speech_start",), ("turn", False), ("speech_start",)] and not texts
        server.heard("u1", "yes")
        await until(lambda: texts)

    texts: list = []
    play(scenario)
    assert texts == ["yes"]


def test_empty_and_failed_transcripts() -> None:
    async def scenario(rig, server) -> None:
        for item in ("u1", "u2"):
            server.started(item)
            server.committed(item)
        server.heard("u1", "")
        server.push("conversation.item.input_audio_transcription.failed", item_id="u2",
                    error={"message": "no"})
        await settle()
        noise, failed = rig.sink.turns
        assert noise.ready and await noise.text(0) == ""
        assert not failed.ready

    rig = play(scenario)
    assert not rig.sink.of("error") and not rig.sink.of("transcript")


def test_user_text_creates_item_and_turn() -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.user_text("hello")
        assert await rig.sink.turns[0].text(0) == "hello"

    rig = play(scenario)
    assert rig.server.kinds() == ["user:input_text"]
    assert rig.server.sent[1]["item"]["content"][0]["text"] == "hello"
    assert rig.sink.log == [("turn", True)]


# ---- replying -------------------------------------------------------------------------------


def test_respond_attaches_image_then_requests_response(png) -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.respond(screen_png=png)

    rig = play(scenario)
    assert rig.server.kinds() == ["user:input_image", "response.create"]
    assert rig.server.sent[1]["item"]["content"][0]["image_url"].startswith("data:image/png;base64,")


def test_respond_with_note_adds_system_text() -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.respond(note="The screen is private.")

    rig = play(scenario)
    assert rig.server.kinds() == ["system:input_text", "response.create"]
    assert rig.server.sent[1]["item"]["content"][0]["text"] == "The screen is private."


def test_unreadable_screenshot_does_not_cost_the_reply(tmp_path) -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.respond(screen_png=str(tmp_path / "gone.png"))

    assert play(scenario).server.kinds() == ["response.create"]


def test_add_context_respond_false_sends_no_response_create() -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.add_context("Task finished: ok", respond=False)
        assert server.kinds() == ["system:input_text"]
        await rig.brain.add_context("Task finished: ok", respond=True)

    assert play(scenario).server.kinds() == ["system:input_text"] * 2 + ["response.create"]


def test_reply_streams_to_the_sink_and_ends_once() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.audio("r1", "a1", 1)
        server.push("response.audio.delta", response_id="r1", item_id="a1",     # the older name
                    delta=base64.b64encode(MS).decode())
        server.said("r1", "a1", "Hi there.")
        server.done("r1")
        server.done("r1")

    assert play(scenario).sink.log == [
        ("audio", MS, "a1"), ("audio", MS, "a1"), ("transcript", "assistant", "Hi there.", True), ("done",)]


def test_new_reply_cancels_the_old_and_drops_the_rest_of_it() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        await rig.brain.respond()     # r1 is still being produced
        assert server.kinds() == ["response.create", "response.cancel", "response.create"]
        server.audio("r1", "a1")
        server.said("r1", "a1", "Old.")
        server.done("r1", "cancelled")
        server.created("r2")
        server.audio("r1", "a1")
        server.audio("r2", "a2", 1)
        server.done("r2")

    assert play(scenario).sink.log == [("audio", MS, "a2"), ("done",)]


@pytest.mark.parametrize("echoes", [True, False])
def test_reply_replaced_before_it_was_created(echoes) -> None:
    async def scenario(rig, server) -> None:
        server.echoes = echoes
        await rig.brain.respond()
        await rig.brain.interrupt(None, 0)
        await rig.brain.respond()
        assert server.kinds() == ["response.create", "response.cancel", "response.create"]
        server.created("r1")
        server.audio("r1", "a1")
        server.done("r1", "cancelled")
        server.created("r2")
        server.audio("r2", "a2", 1)
        server.done("r2")

    assert play(scenario).sink.log == [("audio", MS, "a2"), ("done",)]


def test_reply_nobody_asked_for_is_not_passed_on() -> None:
    async def scenario(rig, server) -> None:
        server.created("r0")
        server.audio("r0", "a0")
        server.call("r0", "c0", "do_task", '{"goal": "x"}')
        server.done("r0")

    rig = play(scenario)
    assert not rig.sink.log and "response.create" not in rig.server.kinds()


def test_speech_ends_the_reply_at_once() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.started("u1")
        server.audio("r1", "a1")
        server.done("r1", "cancelled", status_details={"reason": "turn_detected"})

    rig = play(scenario)
    assert rig.sink.log == [("speech_start",)]
    assert rig.server.kinds() == ["response.create"]


def test_failed_response_ends_the_reply_with_an_apology() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.done("r1", "failed", status_details={"error": {"message": "overloaded"}})

    log = play(scenario).sink.log
    assert [entry[0] for entry in log] == ["transcript", "done"] and "Sorry" in log[0][2]


# ---- interrupting ---------------------------------------------------------------------------


def test_interrupt_without_item_cancels_only_a_response_in_progress() -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.interrupt(None, 0)
        assert server.kinds() == []
        await rig.reply("r1")
        await rig.brain.interrupt(None, 0)
        await rig.brain.interrupt(None, 0)
        assert server.kinds() == ["response.create", "response.cancel"]
        server.audio("r1", "a1")
        server.done("r1", "cancelled")
        await rig.reply("r2")
        server.done("r2")
        await settle()
        await rig.brain.interrupt(None, 0)

    rig = play(scenario)
    assert rig.server.kinds() == ["response.create", "response.cancel", "response.create"]
    assert rig.sink.log == [("done",)]


def test_interrupt_current_item_cancels_and_truncates() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.audio("r1", "a1", 500)
        await settle()
        await rig.brain.interrupt("a1", 200)
        server.audio("r1", "a1", 500)

    rig = play(scenario)
    assert rig.server.kinds()[1:] == ["response.cancel", "conversation.item.truncate"]
    assert rig.server.sent[-1] == {"type": "conversation.item.truncate", "item_id": "a1",
                                   "content_index": 0, "audio_end_ms": 200}
    assert len(rig.sink.of("audio")) == 1


def test_interrupt_never_truncates_past_the_audio_there_was() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.audio("r1", "a1", 100)
        server.audio("r1", "a1", 50)
        server.done("r1")
        await settle()
        await rig.brain.interrupt("a1", 151)
        await rig.brain.interrupt("unknown", 10)

    rig = play(scenario)
    assert rig.server.kinds()[1:] == ["conversation.item.truncate"]     # nothing left to cancel
    assert rig.server.sent[-1]["audio_end_ms"] == 150


def test_interrupt_of_an_older_item_leaves_the_newer_reply_alone() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.audio("r1", "a1", 500)
        server.done("r1")
        await settle()
        await rig.reply("r2")
        await rig.brain.interrupt("a1", 200)
        server.audio("r2", "a2", 1)
        server.done("r2")

    rig = play(scenario)
    assert rig.server.kinds() == ["response.create", "response.create", "conversation.item.truncate"]
    assert rig.sink.log[-2:] == [("audio", MS, "a2"), ("done",)]


def test_interrupt_of_an_earlier_item_of_the_same_reply_cuts_it() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.audio("r1", "a1", 500)
        server.call("r1", "c1", "do_task", '{"goal": "x"}')
        server.done("r1")
        await settle()
        server.created("r2")
        await settle()
        await rig.brain.interrupt("a1", 200)
        server.audio("r2", "a2")
        server.done("r2", "cancelled")

    rig = play(scenario)
    assert rig.server.kinds()[-2:] == ["response.cancel", "conversation.item.truncate"]
    assert len(rig.sink.of("audio")) == 1 and not rig.sink.of("done")


def test_interrupt_while_the_request_is_going_out_stops_it(png) -> None:
    async def scenario(rig, server) -> None:
        send, gate = server.send, asyncio.Event()

        async def slow(text: str) -> None:
            await gate.wait()
            await send(text)

        server.send = slow
        asking = asyncio.create_task(rig.brain.respond(screen_png=png))
        await settle()
        await rig.brain.interrupt(None, 0)
        gate.set()
        await asking

    # The session counts the screenshot as sent, so it has to go out all the same.
    assert play(scenario).server.kinds() == ["user:input_image"]


# ---- tools ----------------------------------------------------------------------------------


def test_tool_calls_go_to_sink_and_output_is_returned() -> None:
    async def scenario(rig, server) -> None:
        rig.sink.tool_outputs = {"do_task": "Started."}
        await rig.reply("r1")
        server.audio("r1", "a1", 1)
        server.call("r1", "c1", "do_task", '{"goal": "open Safari"}')
        server.call("r1", "c2", "stop_task")
        server.done("r1")
        await settle()
        assert rig.sink.of("tool") == [("do_task", {"goal": "open Safari"}), ("stop_task", {})]
        assert not rig.sink.of("done")
        assert server.kinds()[1:] == ["function_call_output"] * 2 + ["response.create"]
        server.created("r2")
        server.audio("r2", "a2", 1)
        server.done("r2")

    rig = play(scenario)
    assert rig.server.outputs() == {"c1": "Started.", "c2": "stop_task ok"}
    assert rig.sink.log[-2:] == [("audio", MS, "a2"), ("done",)] and len(rig.sink.of("done")) == 1


def test_screen_comes_from_the_session_and_goes_before_the_output(png) -> None:
    async def scenario(rig, server) -> None:
        rig.sink.images = [png]
        for n in (1, 2):     # the second time the session does not share it
            await rig.reply(f"r{n}")
            server.call(f"r{n}", f"c{n}", "look_at_screen")
            server.done(f"r{n}")
            await settle()
            server.created(f"r{n}b")
            server.done(f"r{n}b")
            await settle()

    rig = play(scenario)
    assert rig.server.kinds() == [
        "response.create", "user:input_image", "function_call_output", "response.create",
        "response.create", "function_call_output", "response.create"]
    assert rig.server.outputs()["c2"] == "look_at_screen ok"


def test_the_model_is_told_when_the_screen_could_not_be_attached(tmp_path) -> None:
    async def scenario(rig, server) -> None:
        rig.sink.images = [str(tmp_path / "gone.png")]
        await rig.reply("r1")
        server.call("r1", "c1", "look_at_screen")
        server.done("r1")

    assert play(scenario).server.outputs() == {"c1": "The screen could not be captured."}


def test_calls_of_an_incomplete_response_do_not_run() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.call("r1", "c1", "do_task", '{"goal": "delete')
        server.done("r1", "incomplete", status_details={"reason": "max_output_tokens"})

    rig = play(scenario)
    assert [entry[0] for entry in rig.sink.log] == ["transcript", "done"]
    assert rig.server.kinds() == ["response.create"]


def test_incomplete_speech_still_ends_the_reply() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.audio("r1", "a1", 1)
        server.done("r1", "incomplete")

    assert play(scenario).sink.log == [("audio", MS, "a1"), ("done",)]


def test_calls_of_a_cancelled_response_do_not_run() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.call("r1", "c1", "do_task", '{"goal": "delete')     # sent for a cut call too
        server.done("r1", "cancelled")

    rig = play(scenario)
    assert not rig.sink.log and rig.server.kinds() == ["response.create"]


def test_speech_during_a_tool_call_ends_the_reply_there() -> None:
    async def scenario(rig, server) -> None:
        gate = asyncio.Event()
        rig.sink.on_tool = gate.wait
        await rig.reply("r1")
        server.call("r1", "c1", "do_task", '{"goal": "x"}')
        server.call("r1", "c2", "do_task", '{"goal": "y"}')
        server.done("r1")
        await settle()
        server.started("u1")
        await settle()
        gate.set()

    rig = play(scenario)
    # The model still gets an answer to each call, but the second was not run, and no reply follows.
    assert rig.sink.of("tool") == [("do_task", {"goal": "x"})]
    assert rig.server.outputs()["c1"] == "do_task ok" and "Not run" in rig.server.outputs()["c2"]
    assert rig.server.kinds().count("response.create") == 1 and not rig.sink.of("done")


# ---- errors and closing -----------------------------------------------------------------------


@pytest.mark.parametrize("code", ["invalid_value", "response_cancel_not_active"])
def test_error_event_reaches_sink(code) -> None:
    """Before the session is confirmed: its settings may be what was refused."""
    async def scenario(rig, server) -> None:
        server.push("session.created", session={})
        server.error("Unknown turn detection.", code)

    assert play(scenario, confirmed=False).sink.log == [("error", "Unknown turn detection.")]


def test_error_once_confirmed_is_logged_and_the_session_goes_on(caplog) -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        server.error("Odd item.", "item_odd")
        server.audio("r1", "a1", 1)
        server.done("r1")
        await settle()
        server.started("u1")
        server.committed("u1")

    with caplog.at_level("WARNING"):
        rig = play(scenario)
    assert rig.sink.log == [("audio", MS, "a1"), ("done",), ("speech_start",), ("turn", False)]
    assert "item_odd" in caplog.text and "Odd item." in caplog.text


def test_expected_errors_are_not_warned_about(caplog) -> None:
    async def scenario(rig, server) -> None:
        server.error("Cancellation failed: no active response found", "response_cancel_not_active")

    with caplog.at_level("WARNING"):
        assert not play(scenario).sink.log
    assert not caplog.records


def test_refused_request_ends_its_reply_and_the_next_one_works() -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.respond()
        server.refuse("Too many requests.", "rate_limited")
        await settle()
        assert [entry[0] for entry in rig.sink.log] == ["transcript", "done"]
        await rig.reply("r2")
        server.audio("r2", "a2", 1)
        server.done("r2")

    assert play(scenario).sink.log[2:] == [("audio", MS, "a2"), ("done",)]


def test_refusal_that_names_no_request_costs_only_that_reply() -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.respond()
        server.refuse("Something went wrong.", "odd", named=False)
        for n in (1, 2):
            server.started(f"u{n}")
            server.committed(f"u{n}")
            await settle()
            await rig.reply(f"r{n}")
            server.audio(f"r{n}", f"a{n}", 1)
            server.done(f"r{n}")
            await settle()

    rig = play(scenario)
    assert rig.sink.of("audio") == [(MS, "a1"), (MS, "a2")] and len(rig.sink.of("done")) == 2
    assert rig.server.kinds().count("response.cancel") == 1     # the refused one, for all we know


def test_failure_to_take_in_an_event_is_logged(caplog) -> None:
    async def scenario(rig, server) -> None:
        server.push("response.created")     # without the response
        server.started("u1")

    with caplog.at_level("WARNING"):
        assert play(scenario).sink.log == [("speech_start",)]
    assert caplog.records[0].exc_info


def test_session_never_confirmed_is_an_error() -> None:
    async def scenario(rig, server) -> None:
        await until(lambda: rig.sink.log)

    rig = play(scenario, confirmed=False, confirm_seconds=0.01)
    assert rig.sink.log == [("error", "The speech model did not accept the session settings.")]

    async def wait(rig, server) -> None:
        await settle()

    assert not play(wait, confirm_seconds=0.02).sink.log


def test_close_while_waiting_to_be_confirmed() -> None:
    async def scenario(rig, server) -> None:
        await rig.brain.close()
        await settle()

    rig = play(scenario, confirmed=False, confirm_seconds=0.01)
    assert not rig.sink.log and not rig.server.kinds()


def test_request_refused_while_the_old_response_ends_is_sent_again() -> None:
    async def scenario(rig, server) -> None:
        await rig.reply("r1")
        await rig.brain.respond()
        server.refuse("Conversation already has an active response",
                      "conversation_already_has_active_response")
        await settle()
        assert server.kinds().count("response.create") == 2
        server.done("r1", "cancelled")
        await settle()
        assert server.kinds().count("response.create") == 3
        server.created("r2")
        server.audio("r2", "a2", 1)
        server.done("r2")

    assert play(scenario).sink.log == [("audio", MS, "a2"), ("done",)]


def test_server_hanging_up_is_an_error_unless_closed() -> None:
    async def scenario(rig, server) -> None:
        server.hang_up()

    assert play(scenario).sink.log == [("error", "The connection to the speech model closed.")]

    async def closed_first(rig, server) -> None:
        await rig.brain.close()
        server.hang_up()

    assert not play(closed_first).sink.log


def test_close_from_inside_a_tool_call_sends_nothing_more() -> None:
    async def scenario(rig, server) -> None:
        rig.sink.on_tool = rig.brain.close
        await rig.reply("r1")
        server.call("r1", "c1", "end_session")
        server.call("r1", "c2", "do_task", '{"goal": "x"}')
        server.done("r1")
        await settle()
        assert server.closed
        await rig.brain.close()
        await rig.brain.feed_audio(MS)
        await rig.brain.user_text("hi")
        await rig.brain.respond(note="n")
        await rig.brain.add_context("t", respond=True)
        await rig.brain.interrupt(None, 0)

    rig = play(scenario)
    assert rig.server.kinds() == ["response.create"]
    assert rig.sink.log == [("tool", "end_session", {})]


@pytest.mark.parametrize("method", ["on_speech_start", "on_audio", "on_error"])
def test_close_from_inside_any_report(method) -> None:
    async def scenario(rig, server) -> None:
        async def close(*args) -> None:
            await rig.brain.close()
            closed.append(method)

        await rig.reply("r1")
        setattr(rig.sink, method, close)
        {"on_speech_start": lambda: server.started("u1"),
         "on_audio": lambda: server.audio("r1", "a1"),
         "on_error": server.hang_up}[method]()
        await until(lambda: closed)

    closed: list = []
    assert play(scenario).server.closed and closed == [method]


def connect_slowly(monkeypatch, scenario) -> tuple[Server, Sink]:
    """Run ``scenario(brain)`` while the brain is still connecting, then let it connect."""
    async def main() -> tuple[Server, Sink]:
        server, sink, gate = Server(), Sink(), asyncio.Event()

        async def connect(*args, **kwargs) -> Server:
            await gate.wait()
            return server

        monkeypatch.setattr("websockets.connect", connect)
        brain = RealtimeBrain(rt.RealtimeConfig(api_key="k"))
        starting = asyncio.create_task(brain.start(sink))
        await settle()
        await scenario(brain)
        assert not sink.log
        gate.set()
        await starting
        await settle()
        await brain.close()
        return server, sink

    return asyncio.run(main())


def test_closed_while_connecting(monkeypatch) -> None:
    async def scenario(brain) -> None:
        await brain.user_text("hello")
        await brain.close()

    server, sink = connect_slowly(monkeypatch, scenario)
    assert server.closed and not sink.log and not server.kinds()


def test_early_audio_is_dropped_and_early_text_waits(monkeypatch) -> None:
    async def scenario(brain) -> None:
        await brain.feed_audio(MS)
        await brain.user_text("one")
        await brain.user_text("two")

    server, sink = connect_slowly(monkeypatch, scenario)
    assert server.kinds() == ["user:input_text"] * 2
    assert [t._text for t in sink.turns] == ["one", "two"]  # noqa: SLF001


# ---- with the real session --------------------------------------------------------------------


def converse(scenario) -> tuple[live.Rig, Server]:
    async def main() -> tuple[live.Rig, Server]:
        rig, server = live.Rig(), Server()
        rig.session.brain = RealtimeBrain(rt.RealtimeConfig(api_key="k"), ws=server)
        server.confirm()
        await rig.session.start("menu")
        await scenario(rig, server)
        await settle()
        await rig.session.end("user")
        return rig, server

    return asyncio.run(main())


def test_session_talks_runs_a_task_and_is_talked_over() -> None:
    async def scenario(rig, server) -> None:
        server.started("u1")
        server.committed("u1")
        server.heard("u1", "open Safari")
        await until(lambda: "response.create" in server.kinds())
        server.created("r1")
        server.call("r1", "c1", "do_task", '{"goal": "open Safari"}')
        server.done("r1")
        await until(lambda: server.kinds().count("response.create") == 2)
        server.created("r2")
        server.audio("r2", "a2", 1000)
        server.done("r2")
        await until(lambda: rig.session.state == "working")
        server.started("u2")     # while the last reply is still playing
        await until(lambda: rig.of("live.interrupt"))
        await rig.session.interrupted("a2", 300)
        server.committed("u2")
        server.heard("u2", "thanks")
        await until(lambda: server.kinds().count("response.create") == 3)

    rig, server = converse(scenario)
    assert rig.goals == [("open Safari", rig.session.session_id)]
    truncated = [m for m in server.sent if m["type"] == "conversation.item.truncate"]
    assert [(m["item_id"], m["audio_end_ms"]) for m in truncated] == [("a2", 300)]
    assert not rig.of("error") and server.closed


def test_session_ends_from_the_models_own_tool() -> None:
    async def scenario(rig, server) -> None:
        await rig.session.input_text("I have to go")
        server.created("r1")
        server.call("r1", "c1", "end_session")
        server.done("r1")
        await until(lambda: rig.session.ended)

    rig, server = converse(scenario)
    assert rig.of("live.ended") == [{"type": "live.ended", "reason": "user"}]
    assert server.closed and not server.outputs()


def test_conversation_goes_on_after_a_speech_that_was_never_committed() -> None:
    async def scenario(rig, server) -> None:
        server.started("lost")
        for n in range(1, 4):
            server.started(f"u{n}")
            server.committed(f"u{n}")
            server.heard(f"u{n}", "what is this")
            await until(lambda n=n: server.kinds().count("response.create") == n)
            server.created(f"r{n}")
            server.done(f"r{n}")
            await until(lambda: rig.session.state == "listening")

    rig, _server = converse(scenario)
    assert not rig.of("error")


def test_a_command_typed_during_a_reply_is_known_when_the_reply_goes_on() -> None:
    """The server has the typed words at once. The model must not take them for a request."""
    async def scenario(rig, server) -> None:
        async def instant(text: str) -> str | None:
            return "Pasted" if text == "paste" else None
        rig.session.deps.instant = instant
        server.started("u1")
        server.committed("u1")
        server.heard("u1", "what is on my screen")
        await until(lambda: "response.create" in server.kinds())
        server.created("r1")
        server.audio("r1", "a1", 1000)
        await until(lambda: rig.session.state == "speaking")
        await rig.session.input_text("paste")
        server.call("r1", "c1", "look_at_screen")
        server.done("r1")
        await until(lambda: server.kinds().count("response.create") == 2)

    _rig, server = converse(scenario)
    assert server.kinds() == ["response.create", "user:input_text", "function_call_output",
                              "response.create"]
    assert server.outputs()["c1"].endswith(
        "\n[note] The user said: paste. Done without you: Pasted.")
