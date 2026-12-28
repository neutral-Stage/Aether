"""The Live brain for OpenAI's Realtime API, which hears, thinks and speaks in one model.

The server decides when the user starts and stops talking, but is told not to answer by itself:
the session asks for each reply. A reply is one or more server responses, since the model goes on
in a new response after its tool calls.

Server events are taken in at once, in order, and only then passed on to the session. It may take
its time over a turn, even wait for that turn's text, which is one of the next events.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field, replace
from typing import Any

from ..voice.realtime import SAMPLE_RATE, RealtimeConfig, RealtimeSession
from .brain import INSTRUCTIONS, TOOLS, BrainSink, Destination, Turn

log = logging.getLogger(__name__)

APOLOGY = "Sorry, I couldn't answer that."
NOT_RUN = "Not run: the user started talking first."
CONNECTION_LOST = "The connection to the speech model closed."
NOT_CONFIRMED = "The speech model did not accept the session settings."
CONFIRM_SECONDS = 10.0     # how long the server has to accept the session settings

# Error codes that are to be expected.
_NOTHING_TO_CANCEL = "response_cancel_not_active"     # the response ended before our cancel came
_STILL_RESPONDING = "conversation_already_has_active_response"     # our request came too early


@dataclass(eq=False)
class _Reply:
    open: bool = True     # neither done nor cut: it may still report to the sink


@dataclass(eq=False)
class _Response:
    """One the server was asked for, as a part of ``reply``."""

    reply: _Reply
    request_id: str
    id: str = ""     # known once the server has created it
    cancelled: bool = False
    calls: list[dict[str, Any]] = field(default_factory=list)     # its tool calls, as events


@dataclass
class _Spoken:
    """An output item with audio."""

    reply: _Reply
    ms: float = 0.0     # how much of it there is


class RealtimeBrain:
    """Satisfies ``Brain``."""

    name = "realtime"

    def __init__(self, config: RealtimeConfig, *, ws: Any = None,
                 confirm_seconds: float = CONFIRM_SECONDS) -> None:
        self.model = config.model
        self.destinations = [Destination("OpenAI", ("voice", "screen", "text"), False)]
        tools = [{"type": "function", "name": tool["name"], "description": tool["description"],
                  "parameters": tool["input_schema"]} for tool in TOOLS]
        self._session = RealtimeSession(
            replace(config, live=True, tools=tools, instructions=INSTRUCTIONS),
            tool_handler=self._run_tool, on_disconnect=self._disconnected)
        self._session.on_event(self._on_event)
        self._ws = ws
        self._sink: BrainSink | None = None
        self._closed = False
        self._connected = False
        self._early_texts: list[tuple[str, bool]] = []     # (text, spoken), until connected
        self._confirm_seconds = confirm_seconds
        self._confirmed = asyncio.Event()     # the server accepted the session settings
        self._reports: set[asyncio.Task[None]] = set()     # calls to the sink under way
        self._work: set[asyncio.Task[None]] = set()        # tool calls and requests under way

        # Speech, each by the id of its conversation item.
        self._started: set[str] = set()
        self._untaken: list[str] = []             # those that have had no turn yet, oldest first
        self._turns: dict[str, Turn | None] = {}     # None: a commit that was not speech

        self._reply = _Reply(open=False)     # the latest
        self._requests: deque[_Response] = deque()     # asked for, but not created yet
        self._request_count = 0
        self._active: _Response | None = None          # being produced by the server
        self._refused: _Reply | None = None            # to ask for again after `_active`
        self._spoken: dict[str, _Spoken] = {}          # by item id
        # What replies report, in order: (reply, None for the user's words; the call; its last?)
        self._output: asyncio.Queue[tuple[_Reply | None, Callable[[], Awaitable[None]], bool]] = \
            asyncio.Queue()

    async def start(self, sink: BrainSink) -> None:
        self._sink = sink
        await self._session.connect(self._ws)
        if self._closed:     # meanwhile, so that there was no connection to close yet
            await self._session.close()
            return
        self._report(self._deliver_output())
        self._report(self._expect_confirmation())
        self._connected = True
        for text, spoken in self._early_texts:
            await self.user_text(text, spoken=spoken)

    async def close(self) -> None:
        # This may run in one of our own tasks. Tool calls are left to finish: cutting one off
        # could leave a task that nobody knows of.
        if self._closed:
            return
        self._closed = True
        self._reply.open = False
        for task in self._reports:
            if task is not asyncio.current_task():
                task.cancel()
        await self._session.close()

    # ---- hearing ---------------------------------------------------------------------------

    async def feed_audio(self, pcm16: bytes) -> None:
        if self._connected and not self._closed:
            await self._session.send_audio_chunk(pcm16)

    async def user_text(self, text: str, *, spoken: bool = False) -> None:
        if self._closed:
            return
        if not self._connected:
            self._early_texts.append((text, spoken))
            return
        await self._session.add_user_text(text)
        if not self._closed:
            await self._sink.on_turn(Turn(text, typed=True, spoken=spoken))

    def _speech_started(self, item_id: str) -> None:
        if item_id and item_id in self._started:
            return
        self._started.add(item_id)
        self._untaken.append(item_id)
        # The session cuts the reply now, and the server has cancelled it by itself.
        self._reply.open = False
        self._report(self._sink.on_speech_start())

    def _speech_committed(self, item_id: str) -> None:
        """One turn for each speech start, no more: the session pairs them by order, to tell
        whether a spoken "yes" may approve something. Speech is committed in the order it
        started, so what started before this item and has no turn by now was dropped by the
        server. Its turn is sent blank, or every later one would be taken for the one before."""
        if item_id and item_id in self._turns:
            return
        if not self._untaken:
            log.warning("Live audio was committed that no speech start came for")
            self._turns[item_id] = None
            return
        while item_id in self._untaken and self._untaken[0] != item_id:
            dropped = self._untaken.pop(0)
            log.warning("The speech model dropped speech that it had reported")
            self._turns[dropped] = None
            self._report(self._sink.on_turn(Turn("")))
        self._untaken.pop(0)     # the item, or the oldest if its start had another id
        turn = self._turns[item_id] = Turn()
        self._report(self._sink.on_turn(turn))

    def _transcribed(self, item_id: str, text: str) -> None:
        turn = self._turns.get(item_id)
        if turn is None:
            return
        turn.set_text(text)
        if text.strip():
            self._put(None, lambda: self._sink.on_transcript("user", text, True))

    # ---- asking for replies -------------------------------------------------------------------

    async def respond(self, *, screen_png: str | None = None, note: str = "") -> None:
        if self._closed:
            return
        # At once, so that an interrupt during the sends below finds the new reply.
        reply = self._new_reply()
        await self._cancel()
        # These are sent even if the reply is cut by now: a later one relies on them.
        if screen_png and not self._closed:
            await self._add_image(screen_png)
        if note and not self._closed:
            await self._session.add_system_text(note)
        await self._request(reply)

    async def add_context(self, text: str, *, respond: bool) -> None:
        if self._closed:
            return
        reply = self._new_reply() if respond else None
        if reply:
            await self._cancel()
        if not self._closed:
            await self._session.add_system_text(text)
        if reply:
            await self._request(reply)

    async def interrupt(self, item_id: str | None, audio_end_ms: int) -> None:
        if self._closed:
            return
        spoken = self._spoken.get(item_id) if item_id else None
        if item_id is None or (spoken and spoken.reply is self._reply):
            self._reply.open = False
            await self._cancel()
        if spoken and not self._closed:
            # The server refuses a cut beyond the end, and a second one could be.
            spoken.ms = min(spoken.ms, max(0, audio_end_ms))
            await self._session.truncate(item_id, int(spoken.ms))

    def _new_reply(self) -> _Reply:
        self._reply.open = False
        self._reply = _Reply()
        return self._reply

    async def _request(self, reply: _Reply) -> None:
        """Ask for a response, unless the reply has been cut."""
        if reply.open and not self._closed:
            self._request_count += 1
            request_id = f"reply-{self._request_count}"
            self._requests.append(_Response(reply, request_id))
            await self._session.request_response(request_id)

    async def _cancel(self) -> None:
        """Cancel the response in progress, if there is one."""
        running = [r for r in (self._active, *self._requests) if r and not r.cancelled]
        for response in running:
            response.cancelled = True
        if running:
            await self._session.cancel_response()

    async def _add_image(self, png: str) -> bool:
        try:
            await self._session.add_image(png)
        except OSError as exc:
            log.warning("Live screenshot could not be attached: %s", exc)
            return False
        return True

    # ---- what the server says -------------------------------------------------------------------

    def _on_event(self, event: dict[str, Any]) -> None:
        if self._closed:
            return
        item_id = str(event.get("item_id") or "")
        match event.get("type"):
            case "session.updated":
                self._confirmed.set()
            case "input_audio_buffer.speech_started":
                self._speech_started(item_id)
            case "input_audio_buffer.committed":
                self._speech_committed(item_id)
            case "conversation.item.input_audio_transcription.completed":
                self._transcribed(item_id, str(event.get("transcript") or ""))
            case "conversation.item.input_audio_transcription.failed":
                log.warning("Live speech was not transcribed: %s", event.get("error"))
            case "response.created":
                self._response_created(event["response"])
            case "response.output_audio.delta":
                self._audio(event, item_id)
            case "response.output_audio_transcript.done":
                text = str(event.get("transcript") or "")
                if (response := self._current(event)) and text.strip():
                    self._put(response.reply,
                              lambda: self._sink.on_transcript("assistant", text, True))
            case "response.function_call_arguments.done":
                if response := self._current(event):
                    response.calls.append(event)     # to run once the response is over
            case "response.done":
                self._response_done(event["response"])
            case "error":
                self._error(event.get("error") or {})

    def _current(self, event: dict[str, Any]) -> _Response | None:
        """The response an output event belongs to, if its reply is still wanted."""
        response = self._active
        if response and response.reply.open and event.get("response_id") == response.id:
            return response
        return None

    def _response_created(self, created: dict[str, Any]) -> None:
        if request_id := (created.get("metadata") or {}).get("request_id"):
            request = next((r for r in self._requests if r.request_id == request_id), None)
        else:
            request = self._requests[0] if self._requests else None     # they are taken in order
        if not request:
            log.warning("The speech model started a response that was not asked for")
            return
        # An older request can only have been refused, by an error that did not say which it was.
        while self._requests.popleft() is not request:
            pass
        self._active = request
        request.id = str(created["id"])

    def _audio(self, event: dict[str, Any], item_id: str) -> None:
        if response := self._current(event):
            pcm16 = base64.b64decode(event.get("delta") or "")
            spoken = self._spoken.setdefault(item_id, _Spoken(response.reply))
            spoken.ms += len(pcm16) / (2 * SAMPLE_RATE) * 1000
            self._put(response.reply, lambda: self._sink.on_audio(pcm16, item_id))

    def _response_done(self, ended: dict[str, Any]) -> None:
        response = self._active
        if not response or ended.get("id") != response.id:
            return
        self._active = None
        reply, status = response.reply, ended.get("status")
        if status == "cancelled":
            reply.open = False     # its calls may have been cut off halfway: they do not run
        elif status == "failed" or (response.calls and status != "completed"):
            log.warning("The speech model did not finish: %s", ended.get("status_details"))
            if reply.open:
                self._apologize(reply)
        elif response.calls:
            self._do(self._run_calls(reply, response.calls))
        elif reply.open:
            self._put(reply, self._sink.on_reply_done, last=True)
        if refused := self._refused:
            self._refused = None
            self._do(self._request(refused))

    def _error(self, error: dict[str, Any]) -> None:
        code, message = error.get("code"), str(error.get("message") or "The speech model failed.")
        if not self._confirmed.is_set():
            # The settings may be what was refused, and without them no turn would ever end.
            self._report(self._sink.on_error(message))
            return
        expected = code in (_NOTHING_TO_CANCEL, _STILL_RESPONDING)
        log.log(logging.DEBUG if expected else logging.WARNING,
                "The speech model reported an error (%s): %s", code, message)
        request = next((r for r in self._requests if r.request_id == error.get("event_id")), None)
        if not request and code == _STILL_RESPONDING and self._requests:
            request = self._requests[0]
        if not request:
            return
        self._requests.remove(request)     # no response will be created for it
        if code == _STILL_RESPONDING and self._active:
            # The response that was cancelled for this one is not over yet.
            self._refused = request.reply
        elif request.reply.open:
            self._apologize(request.reply)

    def _apologize(self, reply: _Reply) -> None:
        """End a reply that the model could not give."""
        self._put(reply, lambda: self._sink.on_transcript("assistant", APOLOGY, True))
        self._put(reply, self._sink.on_reply_done, last=True)

    async def _expect_confirmation(self) -> None:
        try:
            await asyncio.wait_for(self._confirmed.wait(), self._confirm_seconds)
        except TimeoutError:
            await self._sink.on_error(NOT_CONFIRMED)

    def _disconnected(self) -> None:
        self._report(self._sink.on_error(CONNECTION_LOST))

    # ---- tools -----------------------------------------------------------------------------

    async def _run_calls(self, reply: _Reply, calls: list[dict[str, Any]]) -> None:
        """Run a response's tool calls in order, then have the model go on with the results."""
        for call in calls:
            if reply.open:
                await self._session.handle_tool_call(call)     # calls `_run_tool`
            elif not self._closed:
                await self._session.send_tool_output(str(call.get("call_id") or ""), NOT_RUN)
        await self._request(reply)

    async def _run_tool(self, name: str, args: dict[str, Any]) -> str:
        output = await self._sink.on_tool_call(name, args)
        if name == "look_at_screen":
            take_image = getattr(self._sink, "take_tool_image", None)
            png = take_image() if take_image else None
            if png and not self._closed and not await self._add_image(png):
                return "The screen could not be captured."
        return output

    # ---- reporting to the session ----------------------------------------------------------------

    def _put(self, reply: _Reply | None, call: Callable[[], Awaitable[None]], *,
             last: bool = False) -> None:
        self._output.put_nowait((reply, call, last))

    async def _deliver_output(self) -> None:
        """Pass on what was said, one thing at a time, minus what is left of a cut reply."""
        while not self._closed:
            reply, call, last = await self._output.get()
            if reply and not reply.open:
                continue
            if last:
                reply.open = False
            await call()

    def _report(self, call: Coroutine[Any, Any, None]) -> None:
        """Call the sink without waiting for it. Calls begin in the order they were made."""
        self._track(call, self._reports)

    def _do(self, work: Coroutine[Any, Any, None]) -> None:
        self._track(self._send_quietly(work), self._work)

    async def _send_quietly(self, work: Coroutine[Any, Any, None]) -> None:
        try:
            await work
        except Exception as exc:  # noqa: BLE001 - a lost connection is reported when it closes
            log.warning("The speech model could not be reached: %s", exc)

    @staticmethod
    def _track(coro: Coroutine[Any, Any, None], tasks: set[asyncio.Task[None]]) -> None:
        task = asyncio.create_task(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
