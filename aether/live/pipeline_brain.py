"""The Live brain for any model: endpointer, speech to text, chat model, text to speech.

Speech in and replies out run side by side, so the user can talk over a reply. This file has the
hearing, the conversation so far and the control of replies; producing one is `pipeline_reply`.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .audio import SAMPLE_RATE, pcm_to_wav
from .brain import BrainSink, Destination, Turn
from .pipeline_reply import Reply, load_image, text_block
from .vad import Endpointer

log = logging.getLogger(__name__)

TRANSCRIBE_SECONDS = 20.0     # after this an utterance counts as not understood
MAX_FAILURES = 2              # this many failed transcriptions in a row, and Live is deaf
_ENTRIES_PER_EXCHANGE = 8     # bounds a history full of turns that got no reply


@dataclass(frozen=True)
class _Heard:
    text: str = ""
    failure: str = ""     # why it could not be transcribed


class PipelineBrain:
    """Satisfies ``Brain``. ``transcribe`` (WAV to text) and ``synthesize`` (text to PCM16 at
    24 kHz) block, so they run in threads, as do the model calls."""

    name = "pipeline"

    def __init__(self, *, client: Any, model: str,
                 transcribe: Callable[[bytes], str],
                 synthesize: Callable[[str], bytes],
                 destinations: list[Destination],
                 end_of_speech_ms: int = 700, threshold: float = 0.02,
                 history_turns: int = 12) -> None:
        self.model = model
        self.destinations = destinations
        self._client = client
        self._transcribe = transcribe
        self._synthesize = synthesize
        self._history_turns = max(1, history_turns)
        self._endpointer = Endpointer(SAMPLE_RATE, threshold, end_of_speech_ms)
        self._sink: BrainSink | None = None
        self._closed = False

        # Transcriptions run at the same time, but are delivered in the order of the speech.
        self._utterances: asyncio.Queue[asyncio.Task[_Heard]] = asyncio.Queue()
        self._transcribing: set[asyncio.Task[_Heard]] = set()
        self._deliverer: asyncio.Task[None] | None = None

        self._history: list[dict[str, Any] | Reply] = []     # user messages and replies
        self._reply: Reply | None = None     # the latest
        self._replies = 0

    async def start(self, sink: BrainSink) -> None:
        self._sink = sink
        self._deliverer = asyncio.create_task(self._deliver_turns(sink))

    async def close(self) -> None:
        # This may run in one of our own tasks, so nothing is awaited here.
        self._closed = True
        if self._reply and self._reply.open:
            self._reply.cut()
        for task in (*self._transcribing, self._deliverer):
            if task and task is not asyncio.current_task():
                task.cancel()

    # ---- hearing ---------------------------------------------------------------------------

    async def feed_audio(self, pcm16: bytes) -> None:
        if self._closed or not self._sink:
            return
        for event in self._endpointer.feed(pcm16):
            if event.kind == "speech_start":
                await self._sink.on_speech_start()
                if self._closed:
                    return
            else:
                task = asyncio.create_task(self._text_of(event.audio))
                self._transcribing.add(task)
                task.add_done_callback(self._transcribing.discard)
                self._utterances.put_nowait(task)

    async def _text_of(self, pcm16: bytes) -> _Heard:
        """What was said, blank when that cannot be told. Never raises: the session counts on
        a turn for every speech start."""
        try:
            wav = pcm_to_wav(pcm16, SAMPLE_RATE)
            text = await asyncio.wait_for(asyncio.to_thread(self._transcribe, wav), TRANSCRIBE_SECONDS)
            return _Heard((text or "").strip())
        except Exception as exc:  # noqa: BLE001
            reason = str(exc).strip() or ("it takes too long" if isinstance(exc, TimeoutError)
                                          else type(exc).__name__)
            log.warning("Live speech was not transcribed: %s", reason)
            return _Heard(failure=reason.splitlines()[0][:200])

    async def _deliver_turns(self, sink: BrainSink) -> None:
        """Send one turn for each utterance, in order. Give up when none can be understood."""
        failures = 0
        while not self._closed:
            heard = await (await self._utterances.get())
            if heard.text:
                self._remember(heard.text)
                await sink.on_transcript("user", heard.text, True)
            if not self._closed:
                await sink.on_turn(Turn(heard.text))
            failures = failures + 1 if heard.failure else 0
            if failures >= MAX_FAILURES and not self._closed:
                await sink.on_error(f"Speech recognition is not working: {heard.failure}")
                return

    async def user_text(self, text: str, *, spoken: bool = False) -> None:
        if self._closed or not self._sink:
            return
        if text.strip():
            self._remember(text)
        await self._sink.on_turn(Turn(text, typed=True, spoken=spoken))

    # ---- replying --------------------------------------------------------------------------

    async def respond(self, *, screen_png: str | None = None, note: str = "") -> None:
        prompt = []
        if screen_png and (image := load_image(screen_png)):
            prompt.append(image)
        if note:
            prompt.append(text_block(f"[note] {note}"))
        self._start_reply(prompt)

    async def add_context(self, text: str, *, respond: bool) -> None:
        self._remember(f"[note] {text}")
        if respond:
            self._start_reply([])

    async def interrupt(self, item_id: str | None, audio_end_ms: int) -> None:
        if item_id is None:
            if self._reply and self._reply.open:
                self._reply.cut(heard_ms=0)
            return
        for entry in self._history:
            if isinstance(entry, Reply) and entry.item_id == item_id:
                entry.cut(audio_end_ms)

    def _start_reply(self, prompt: list[dict[str, Any]]) -> None:
        # Without an await, so an interrupt comes either before the reply or once it can be cut.
        if self._closed or not self._sink:
            return
        if self._reply and self._reply.open:
            self._reply.cut()
        self._replies += 1
        reply = Reply(f"p-{self._replies}", client=self._client, synthesize=self._synthesize,
                      sink=self._sink, prompt=prompt)
        reply.start(list(self._history))
        self._reply = reply
        self._history.append(reply)

    # ---- the conversation so far -------------------------------------------------------------

    def _remember(self, text: str) -> None:
        """Add a user message, and forget the oldest exchanges when there are too many. An
        exchange is one or more user messages and the reply to them, so tool calls and their
        results, which are part of a reply, stay together."""
        history = self._history
        history.append({"role": "user", "content": text})
        starts = [i for i, entry in enumerate(history) if not isinstance(entry, Reply)
                  and (i == 0 or isinstance(history[i - 1], Reply))]
        first = starts[-self._history_turns] if len(starts) > self._history_turns else 0
        first = max(first, len(history) - self._history_turns * _ENTRIES_PER_EXCHANGE)
        while isinstance(history[first], Reply):
            first += 1
        del history[:first]
