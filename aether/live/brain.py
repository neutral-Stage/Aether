"""What a Live brain is: the contract between a brain and its session.

A brain hears the user and talks back. The session decides what each turn means
and runs the tools. The brain reports through a ``BrainSink`` (the session) and
does what the session asks through ``Brain``.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class Destination:
    """Somewhere the user's data goes while Live is on."""

    name: str                 # "OpenAI", "Groq", "this Mac", ...
    gets: tuple[str, ...]     # subset of ("voice", "screen", "text")
    local: bool


class Turn:
    """One thing the user said, or ``typed``. Its text may land after the turn itself.

    ``typed`` means that it came as text. ``spoken`` means that the user did not write it with
    the keyboard: words said after "Hey Aether" come as text and are both."""

    def __init__(self, text: str | None = None, *, typed: bool = False,
                 spoken: bool = False) -> None:
        self.typed = typed
        self.spoken = spoken or not typed
        self._text = text
        self._landed = asyncio.Event()
        if text is not None:
            self._landed.set()

    def set_text(self, text: str) -> None:
        self._text = text
        self._landed.set()

    @property
    def ready(self) -> bool:
        return self._landed.is_set()

    async def text(self, timeout: float) -> str | None:
        """The text, waiting up to ``timeout`` seconds for it. None when it did not land."""
        if not self.ready:
            try:
                await asyncio.wait_for(self._landed.wait(), timeout)
            except TimeoutError:
                return None
        return self._text


class BrainSink(Protocol):
    """What the brain tells the session. None of these raise."""

    async def on_speech_start(self) -> None:
        """The user started talking. Always followed by the ``on_turn`` for that speech,
        with blank text if it was only noise."""

    async def on_turn(self, turn: Turn) -> None:
        """The user finished a turn. The brain does not answer until ``respond``.

        Speech gets its turns in the order it started, and a turn may come after newer speech
        has started. Not every turn gets a ``respond``: the brain keeps the text of one that
        does not, so that a later reply can cover it.
        """

    async def on_audio(self, pcm16: bytes, item_id: str) -> None:
        """Reply audio, 24 kHz mono. ``item_id`` is never reused for another reply. After
        an interrupt, everything up to the next ``respond`` is dropped, and so are the items
        it came with."""

    async def on_transcript(self, role: str, text: str, final: bool) -> None:
        """What was said, by "user" or "assistant"."""

    async def on_tool_call(self, name: str, args: dict[str, Any]) -> str:
        """Run a tool and return the text the model gets as its output.

        Right after a ``look_at_screen`` call, the brain calls the session's
        ``take_tool_image() -> str | None`` for the PNG path to attach with that
        output. It hands each image over once, and returns None when the screen was
        not shared (the text says why).

        ``stop_task`` stops the audio playing, not the reply: it goes on, under a new
        ``item_id``, and ends with ``on_reply_done`` as usual.
        """

    async def on_reply_done(self) -> None:
        """A reply is complete, tool calls included. Not sent for one that was interrupted."""

    async def on_error(self, message: str) -> None:
        """The brain cannot go on. Ends the session."""


class Brain(Protocol):
    name: str                          # "realtime" | "pipeline"
    model: str
    destinations: list[Destination]

    async def start(self, sink: BrainSink) -> None:
        """Connect and begin reporting to ``sink``."""

    async def feed_audio(self, pcm16: bytes) -> None:
        """Microphone audio, 24 kHz mono, sent the whole time Live is on."""

    async def user_text(self, text: str, *, spoken: bool = False) -> None:
        """A typed turn. Comes back as ``sink.on_turn(Turn(text, typed=True, spoken=spoken))``,
        without an ``on_speech_start``, and can come during a reply or while the user is
        talking. Pass ``spoken`` on as it is: it keeps speech from raising the mode."""

    async def respond(self, *, screen_png: str | None = None, note: str = "") -> None:
        """Answer the last turn, with a screenshot and a note for the model if given.

        The session has already cut any earlier reply, so drop what is left of it. It may have
        been playing when the user typed, and then its ``interrupt`` is still on its way.

        A turn the user talked on after gets no ``respond`` of its own, whether the newer speech
        started before the turn came or while it was being handled: its words stay in the
        conversation, and the next turn's reply covers both. When that newer speech was only
        noise, ``respond()`` comes after its blank turn, to answer what is still open.

        Returns once the reply is requested, not when it is over: the session handles
        no other turn until then.
        """

    async def add_context(self, text: str, *, respond: bool) -> None:
        """Tell the model something the user did not say, and have it speak up if
        ``respond``. Only comes while the user is quiet and no reply is in progress.
        Returns like ``respond``."""

    async def interrupt(self, item_id: str | None, audio_end_ms: int) -> None:
        """Cut the reply at the last audio the user heard.

        ``item_id=None`` means "cancel the reply being produced, nothing was heard". It can
        come just before the reply was requested, and is then a no-op. An ``item_id`` from an
        earlier reply only corrects what was heard of that one: leave a newer reply alone.
        """

    async def close(self) -> None:
        """Let go of everything. May be called from inside a ``BrainSink`` method."""


TOOLS: list[dict[str, Any]] = [
    {"name": "look_at_screen",
     "description": ("See what is on the user's screen right now. Use before answering anything "
                     "about 'this', 'here' or what they are looking at when no screenshot is "
                     "attached."),
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "do_task",
     "description": ("Have Aether do something on the Mac (open, find, write, change, send). It "
                     "runs in the background, one task at a time, and its result arrives later."),
     "input_schema": {"type": "object", "properties": {
         "goal": {"type": "string", "description": "the request, in the user's words"}},
         "required": ["goal"]}},
    {"name": "stop_task",
     "description": "Stop the running task. Use when the user asks to stop what is being done.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "end_session",
     "description": "End this voice session. Use when the user says they are done.",
     "input_schema": {"type": "object", "properties": {}}},
]

INSTRUCTIONS = """\
You are Aether, a voice assistant on the user's Mac. Everything you write is spoken out loud, so \
answer briefly, in natural spoken language, without lists or formatting.

- When the user asks about something on their screen and no screenshot is attached, use \
look_at_screen first.
- To do anything on the Mac, use do_task, and say in a few words what you are starting. Tasks run \
in the background: keep talking with the user, and tell them the result when it arrives. Never say \
a task is finished before its result has arrived.
- When the user asks you to stop what you are doing, use stop_task.
- When the user is done talking to you, use end_session.
- Never answer a confirmation for the user. When one is waiting, tell them to say yes or no, or to \
use the panel on screen.
"""
