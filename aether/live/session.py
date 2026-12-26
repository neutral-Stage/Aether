"""One Live conversation: what each turn means, the tools, stop, and when it ends.

The session is the brain's ``BrainSink``. Everything outside the conversation
(the app, agent runs, the screen) is reached through ``LiveDeps``.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from ..screen_memory.privacy import WindowState
from . import phrases
from .approval import PendingConfirm
from .audio import SAMPLE_RATE
from .brain import Brain, Turn
from .screen_gate import changed, frame_allowed, signature

log = logging.getLogger(__name__)

LATE_TEXT_SECONDS = 10.0   # how long to watch for the text of a turn already being answered


class LiveBusy(Exception):
    """No room for another run right now."""


@dataclass
class TaskHandle:
    run_id: str
    done: asyncio.Future[str]     # resolves to the result text


@dataclass
class LiveDeps:
    emit: Callable[[dict[str, Any]], Awaitable[None]]
    start_task: Callable[[str, str], Awaitable[TaskHandle]]     # (goal, session_id); raises LiveBusy
    stop_all: Callable[[], Awaitable[None]]
    clear_stop: Callable[[], None]
    capture_screen: Callable[[], Awaitable[str | None]]         # PNG path
    front_window: Callable[[], Awaitable[WindowState]]
    pending_confirmation: Callable[[set[str]], PendingConfirm | None]
    resolve_confirmation: Callable[[str, bool], bool]
    pending_question: Callable[[set[str]], str | None]          # request_id
    resolve_question: Callable[[str, str], bool]
    clock: Callable[[], float] = time.monotonic


@dataclass
class LiveSettings:
    idle_end_seconds: float = 120      # 0 = never
    screen: str = "on_turn"            # "on_turn" | "on_request"
    voice_approval: str = "most"


@dataclass(frozen=True)
class _Shot:
    """What a look at the screen gave: a frame, or the reason it was withheld, or neither."""

    png: str | None = None
    signature: bytes = b""
    blocked: str = ""


def _identity(window: WindowState) -> tuple[Any, ...]:
    return window.bundle_id, window.window_title, window.pid, window.window_id


class LiveSession:
    def __init__(self, brain: Brain, deps: LiveDeps, settings: LiveSettings) -> None:
        self.brain = brain
        self.deps = deps
        self.settings = settings
        self.session_id = f"live-{uuid.uuid4().hex[:8]}"
        self.ended = False
        self.run_ids: set[str] = set()
        self.prompts_done: set[str] = set()     # confirmations whose spoken prompt has finished

        self._turn_lock = asyncio.Lock()
        self._helpers: set[asyncio.Task[None]] = set()

        # What `state` is made of.
        self._hearing = False
        self._reply: str | None = None          # None | "thinking" | "speaking"
        self._task: TaskHandle | None = None
        self._shown_state: str | None = None    # the last one emitted

        self._task_starting = False
        self._task_stopped = False              # its result must not make Aether talk
        self._stop_flag_set = False             # clear it before the next reply

        self._speech_starts = 0                 # tells whether the user spoke again meanwhile
        self._turns_open = 0                    # turns waiting or being handled
        self._results: deque[tuple[str, bool]] = deque()     # (text, say it?), held until quiet
        self._delivering = False

        self._item_id: str | None = None        # the reply audio last sent to the app
        self._cut_items: set[str | None] = set()     # interrupted: drop the rest of them
        # How far the reply last cut had come, until the next one begins: None when no reply
        # was cut, "thinking" when none of it was heard, "speaking" otherwise.
        self._cut_at: str | None = None
        self._playing_until = 0.0               # when the app runs out of reply audio

        self._sent_signature: bytes | None = None
        self._tool_image: str | None = None
        self._active_at = deps.clock()

    @property
    def state(self) -> str:
        """listening | hearing | thinking | speaking | working"""
        if self._reply == "speaking":
            return "speaking"
        if self._hearing:
            return "hearing"
        return self._reply or ("working" if self._task else "listening")

    # ---- from the app --------------------------------------------------------------------

    async def start(self, source: str, text: str | None = None) -> None:
        """Start listening. ``text`` is a first request to run."""
        if self.ended:
            return
        log.info("Live session %s started from %s", self.session_id, source)
        self._touch()
        try:
            await self.brain.start(self)
        except Exception as exc:  # noqa: BLE001
            await self.on_error(f"Live could not start: {exc}")
            return
        await self._show_state()
        if text:
            await self.input_text(text)

    async def feed_audio(self, pcm16: bytes) -> None:
        if self.ended:
            return
        try:
            await self.brain.feed_audio(pcm16)
        except Exception as exc:  # noqa: BLE001 - a brain that cannot hear is of no use
            await self.on_error(f"Live stopped hearing you: {exc}")

    async def input_text(self, text: str) -> None:
        """A typed turn."""
        if self.ended:
            return
        self._touch()
        if not text.strip():
            return
        try:
            await self.brain.user_text(text)
        except Exception as exc:  # noqa: BLE001
            await self._report("That could not be sent", exc)

    async def interrupted(self, item_id: str | None, audio_end_ms: int) -> None:
        """The app's answer to `live.interrupt`: how much of the reply was heard."""
        if self.ended:
            return
        try:
            await self.brain.interrupt(item_id, audio_end_ms)
        except Exception as exc:  # noqa: BLE001
            await self._report("The reply could not be cut short", exc)

    async def confirm_prompt_done(self, request_id: str) -> None:
        """The app finished speaking this confirmation's prompt."""
        if not self.ended:
            self.prompts_done.add(request_id)

    async def tick(self) -> None:
        """End the session once nothing has happened for `idle_end_seconds`."""
        limit = self.settings.idle_end_seconds
        if self.ended or limit <= 0 or self.state != "listening":
            return
        quiet_since = max(self._active_at, self._playing_until)
        if self.deps.clock() - quiet_since >= limit:
            await self.end("idle")

    async def end(self, reason: str, message: str = "") -> None:
        """End the conversation. A running task is left to finish by itself."""
        if self.ended:
            return
        self.ended = True
        self._results.clear()
        log.info("Live session %s ended: %s", self.session_id, reason)
        for helper in self._helpers:
            if helper is not asyncio.current_task():
                helper.cancel()
        event = {"type": "live.ended", "reason": reason}
        if message:
            event["message"] = message
        try:
            await self.deps.emit(event)
        except Exception as exc:  # noqa: BLE001 - the app may already be gone
            log.debug("live.ended was not delivered: %s", exc)
        finally:
            try:
                await self.brain.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("Live brain did not close cleanly: %s", exc)

    # ---- from the brain (BrainSink) --------------------------------------------------------

    async def on_speech_start(self) -> None:
        if self.ended:
            return
        self._touch()
        self._hearing = True
        self._speech_starts += 1
        try:
            await self._drop_pending_reply()
        except Exception as exc:  # noqa: BLE001
            await self._report("The reply could not be cancelled", exc)
        await self._cut_speech()
        await self._show_state()

    async def on_turn(self, turn: Turn) -> None:
        if self.ended:
            return
        self._touch()
        self._hearing = False
        speech = self._speech_starts
        self._turns_open += 1
        try:
            async with self._turn_lock:
                if self.ended:
                    return
                try:
                    await self._handle_turn(turn, speech)
                except Exception as exc:  # noqa: BLE001
                    self._reply = None
                    await self._report("That did not work", exc)
                await self._show_state()
        finally:
            self._turns_open -= 1
        self._deliver_when_quiet()

    async def on_audio(self, pcm16: bytes, item_id: str) -> None:
        if self.ended or not pcm16 or item_id in self._cut_items:
            return
        if self._cut_at == "thinking":     # the first audio of a reply cancelled before it
            self._cut_items.add(item_id)
            return
        self._cut_at = None
        self._reply = "speaking"
        self._item_id = item_id
        seconds = len(pcm16) / (2 * SAMPLE_RATE)
        self._playing_until = max(self._playing_until, self.deps.clock()) + seconds
        await self._show_state()
        await self._emit({"type": "response.output_audio.delta", "item_id": item_id,
                          "delta": base64.b64encode(pcm16).decode("ascii")})

    async def on_transcript(self, role: str, text: str, final: bool) -> None:
        await self._emit({"type": "live.transcript", "role": role, "text": text, "final": final})

    async def on_tool_call(self, name: str, args: dict[str, Any]) -> str:
        if self.ended:
            return "The Live session is over."
        try:
            if name == "look_at_screen":
                return await self._look_at_screen()
            if name == "do_task":
                return await self._do_task(" ".join(str(args.get("goal") or "").split()))
            if name == "stop_task":
                await self._stop()
                return "Stopped."
            if name == "end_session":
                await self.end("user")
                return "The Live session is over."
            return f"Unknown tool {name}."
        except Exception as exc:  # noqa: BLE001 - the model hears the failure
            log.warning("Live tool %s failed: %s", name, exc)
            return f"That failed: {exc}"

    def take_tool_image(self) -> str | None:
        """The frame `look_at_screen` just captured. Hands it over once."""
        png, self._tool_image = self._tool_image, None
        return None if self.ended else png

    async def on_reply_done(self) -> None:
        if self.ended or self._cut_at:     # the end of a reply that was cut
            return
        self._touch()
        self._reply = None
        await self._show_state()
        self._deliver_when_quiet()

    async def on_error(self, message: str) -> None:
        await self._emit({"type": "error", "message": message})
        await self.end("error", message)

    # ---- turns -----------------------------------------------------------------------------

    async def _handle_turn(self, turn: Turn, speech: int) -> None:
        """``speech`` is the count of speech starts when the turn was committed. Once the user
        talks again, the reply is left to the turn that follows."""
        # Task 5: a waiting confirmation, then a waiting question, is checked here, before
        # stop and end phrases.
        late = not turn.ready
        if not late and await self._needs_no_reply(turn):
            return
        shot = _Shot()
        if speech == self._speech_starts:
            self._reply = "thinking"
            await self._show_state()
            shot = await self._shot_for_turn()
        # The text may have landed meanwhile, which saves a reply to "stop".
        if late and turn.ready:
            self._reply = None
            if await self._needs_no_reply(turn):
                return
        elif late:
            self._spawn(self._watch_late_text(turn))
        if speech != self._speech_starts or not await self._begin_reply():
            return
        note = f"The screen was not shared: {shot.blocked}." if shot.blocked else ""
        await self.brain.respond(screen_png=shot.png, note=note)
        if shot.png:
            self._sent_signature = shot.signature

    async def _needs_no_reply(self, turn: Turn) -> bool:
        """Whether this turn, whose text is ready, was blank or a command (now carried out)."""
        text = await turn.text(0) or ""
        return not text.strip() or await self._run_command(text)

    async def _run_command(self, text: str) -> bool:
        """Carry out a stop or end phrase. False when it is neither."""
        if phrases.is_stop(text):
            await self._stop(drop_reply=True)
            return True
        if phrases.is_end(text):
            await self.end("user")
            return True
        return False

    async def _watch_late_text(self, turn: Turn) -> None:
        text = await turn.text(LATE_TEXT_SECONDS)
        if text is None or self.ended:
            return
        try:
            await self._run_command(text)
        except Exception as exc:  # noqa: BLE001
            await self._report("That did not work", exc)

    async def _begin_reply(self) -> bool:
        """Get ready to ask the brain for a reply. False when the session is over or the user
        started talking."""
        speech = self._speech_starts
        self._reply = "thinking"
        await self._show_state()
        if self.ended or speech != self._speech_starts:
            return False
        self._cut_at = None
        if self._stop_flag_set:
            self._stop_flag_set = False
            self.deps.clear_stop()
        return True

    async def _stop(self, *, drop_reply: bool = False) -> None:
        """Stop all work and stop talking, but stay on.

        ``drop_reply`` also drops a reply that has not been heard yet. A tool call does
        not: it comes from inside that reply.
        """
        self._task_stopped = True
        self._results = deque((text, False) for text, _ in self._results)
        await self._cut_speech()
        try:
            await self.deps.stop_all()
        finally:
            self._stop_flag_set = True
        if drop_reply and not self.ended:
            await self._drop_pending_reply()
        await self._show_state()
        self._deliver_when_quiet()

    async def _drop_pending_reply(self) -> None:
        """Cancel a reply that was asked for but not heard yet, if there is one."""
        if self._reply == "thinking":
            self._reply = None
            self._cut_at = "thinking"
            await self.brain.interrupt(None, 0)

    async def _cut_speech(self) -> None:
        """If Aether can be heard, have the app stop playback.

        Audio arrives faster than it plays, so a reply can still be playing after it is done.
        """
        if self._reply != "speaking" and self.deps.clock() >= self._playing_until:
            return
        if self._reply == "speaking":
            self._reply = None
            self._cut_at = "speaking"
        self._cut_items.add(self._item_id)
        self._playing_until = 0.0
        await self._emit({"type": "live.interrupt"})

    # ---- the screen --------------------------------------------------------------------------

    async def _shot_for_turn(self) -> _Shot:
        """The frame to attach to a turn. No frame when it is the one the brain already has."""
        if self.settings.screen != "on_turn":
            return _Shot()
        try:
            shot = await self._shoot()
        except Exception as exc:  # noqa: BLE001 - answer without it
            await self._report("The screen could not be captured", exc)
            return _Shot()
        if shot.png and not changed(self._sent_signature, shot.signature):
            return _Shot()
        return shot

    async def _shoot(self) -> _Shot:
        """Capture the screen. The front window has to be fine to share, and the same one,
        before and after, or the frame could show something else than what was checked."""
        before, blocked = await self._check_window()
        if blocked:
            return _Shot(blocked=blocked)
        png = await self.deps.capture_screen()
        if not png:
            return _Shot()
        after, blocked = await self._check_window()
        if not blocked and _identity(before) != _identity(after):
            blocked = "the window changed"
        if blocked:
            return _Shot(blocked=blocked)
        try:
            return _Shot(png, await asyncio.to_thread(signature, png))
        except Exception as exc:  # noqa: BLE001
            log.warning("Unreadable screen capture: %s", exc)
            return _Shot()

    async def _check_window(self) -> tuple[WindowState, str]:
        """The window in front and why it must not be shared ("" when it may be)."""
        try:
            window = await self.deps.front_window()
        except Exception as exc:  # noqa: BLE001
            log.debug("Front window unknown: %s", exc)
            window = WindowState(None, None, None)
        allowed, reason = await asyncio.to_thread(frame_allowed, window)
        return window, "" if allowed else reason

    # ---- tools -------------------------------------------------------------------------------

    async def _look_at_screen(self) -> str:
        self._tool_image = None
        shot = await self._shoot()
        if shot.blocked:
            return f"The screen was not shared: {shot.blocked}."
        if not shot.png:
            return "The screen could not be captured (is Screen Recording allowed?)."
        self._tool_image = shot.png
        self._sent_signature = shot.signature
        return "The current screen is attached."

    async def _do_task(self, goal: str) -> str:
        if not goal:
            return "No goal was given. Ask the user what to do."
        if self._task or self._task_starting:
            return "A task is already running, and only one can run at a time. It was not started."
        self._task_starting = True
        self._task_stopped = False
        try:
            handle = await self.deps.start_task(goal, self.session_id)
        except LiveBusy:
            return "Aether is busy with another task right now, so this one was not started."
        finally:
            self._task_starting = False
        self.run_ids.add(handle.run_id)
        if not self.ended:
            self._task = handle
            self._spawn(self._watch_task(handle))
            await self._show_state()
        return "The task has started. Its result will arrive when it is finished."

    async def _watch_task(self, handle: TaskHandle) -> None:
        # Unlike awaiting the future, wait() leaves it alone when this watcher is cancelled.
        await asyncio.wait({handle.done})
        self._task = None
        self._touch()
        if handle.done.cancelled():
            text = "Task failed: it was cancelled."
        elif error := handle.done.exception():
            text = f"Task failed: {error}"
        else:
            text = f"Task finished: {handle.done.result()}"
        self._results.append((text, not self._task_stopped))
        await self._show_state()
        self._deliver_when_quiet()

    @property
    def _quiet(self) -> bool:
        """Nobody is talking or about to."""
        return not (self.ended or self._hearing or self._reply or self._turns_open)

    def _deliver_when_quiet(self) -> None:
        """Pass on held task results if this is a good moment. Called whenever one may have come."""
        if self._results and self._quiet and not self._delivering:
            self._spawn(self._deliver_results())

    async def _deliver_results(self) -> None:
        if self._delivering:
            return
        self._delivering = True
        try:
            while self._results and self._quiet:     # a spoken one starts a reply: not quiet
                text, speak = self._results.popleft()
                try:
                    if speak and not await self._begin_reply():
                        if not self.ended:     # the user started talking: keep it for later
                            self._results.appendleft((text, speak))
                        return
                    await self.brain.add_context(text, respond=speak)
                except Exception as exc:  # noqa: BLE001
                    if speak:
                        self._reply = None
                    await self._report("The task's result could not be passed on", exc)
                await self._show_state()
        finally:
            self._delivering = False

    # ---- helpers -----------------------------------------------------------------------------

    def _touch(self) -> None:
        """Restart the idle clock."""
        self._active_at = self.deps.clock()

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run a helper that lives no longer than the session."""
        helper = asyncio.create_task(coro)
        self._helpers.add(helper)
        helper.add_done_callback(self._helpers.discard)

    async def _show_state(self) -> None:
        if self.state != self._shown_state:
            self._shown_state = self.state
            await self._emit({"type": "live.state", "state": self.state})

    async def _report(self, what: str, exc: Exception) -> None:
        log.warning("%s: %s", what, exc)
        await self._emit({"type": "error", "message": f"{what}: {exc}"})

    async def _emit(self, event: dict[str, Any]) -> None:
        """Send an event to the app. The session ends if it cannot be reached."""
        if self.ended:
            return
        try:
            await self.deps.emit(event)
        except Exception as exc:  # noqa: BLE001
            log.warning("Live app connection failed: %s", exc)
            await self.end("error", "The connection to the app was lost.")
