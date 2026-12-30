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

from ..core import mode
from ..screen_memory.privacy import WindowState
from . import phrases
from .approval import PendingConfirm
from .brain import Brain, Turn
from .confirm import ConfirmGate, Open
from .instant import STOPPED, InstantCommands, mode_note, task_output, told
from .reply import ReplyTracker
from .screen_source import ScreenSource

log = logging.getLogger(__name__)

ANSWER_TEXT_SECONDS = 1.5   # how long a turn that may be an answer is held for its text
HEARING_SECONDS = 90.0      # after this long without the turn of a speech, it got lost
LATE_TEXT_SECONDS = 10.0   # how long to watch for the text of a turn already being answered
ANSWER_SECONDS = 60.0       # after this long with nothing new or playing, a reply is given up on
NO_ANSWER = "No answer came back. Try again."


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
    # Runs an instant command and returns its HUD label or `instant.STOPPED`; None: it is not one
    instant: Callable[[str], Awaitable[str | None]] | None = None
    # (mode, source) -> what the sidecar's `change_mode` answers. It decides whether the source
    # may, and has stopped the running tasks when the new mode does not act.
    set_mode: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None


@dataclass
class LiveSettings:
    idle_end_seconds: float = 120      # 0 = never
    screen: str = "on_turn"            # "on_turn" | "on_request"
    voice_approval: str = "most"
    voice_answer_seconds: float = 30   # how long a confirmation takes a spoken or typed answer


class LiveSession:
    def __init__(self, brain: Brain, deps: LiveDeps, settings: LiveSettings) -> None:
        self.brain = brain
        self.deps = deps
        self.settings = settings
        self.session_id = f"live-{uuid.uuid4().hex[:8]}"
        self.ended = False
        self.run_ids: set[str] = set()
        self.confirms = ConfirmGate(deps, settings, self.run_ids)
        self._instants = InstantCommands(deps)

        self._turn_lock = asyncio.Lock()
        self._helpers: set[asyncio.Task[None]] = set()

        # What `state` is made of.
        self._hearing = False
        self._reply = ReplyTracker(deps.clock)
        self._task: TaskHandle | None = None
        self._shown_state: str | None = None    # the last one emitted

        self._task_starting = False
        self._task_stopped = False              # its result must not make Aether talk
        self._stop_flag_set = False             # clear it before the next reply
        self._stops: set[asyncio.Future[Any]] = set()      # `stop_all` and `set_mode` under way

        self._speeches: deque[Open] = deque()   # what each speech without its turn yet may answer
        self._heard_at = 0.0                    # since when `_hearing` waits for a turn
        self._was_waiting = False               # for the user's answer, at the last tick
        self._speech_starts = 0                 # tells whether the user spoke again meanwhile
        self.turns = 0                          # not counting the blank ones
        self._turns_open = 0                    # turns waiting or being handled
        # What to tell the brain, as (text, say it?). Held until quiet.
        self._updates: deque[tuple[str, bool]] = deque()
        self._delivering = False

        self._screen = ScreenSource(deps.capture_screen, deps.front_window)
        self._tool_image: str | None = None
        self._active_at = deps.clock()

    @property
    def state(self) -> str:
        """listening | hearing | thinking | speaking | working"""
        if self._hearing and self._reply.phase != "speaking":
            return "hearing"
        return self._reply.phase or ("working" if self._task else "listening")

    # ---- from the app --------------------------------------------------------------------

    async def start(self, source: str, text: str | None = None) -> None:
        """Start listening. ``text`` is a first request to run. It counts as spoken: it is what
        followed "Hey Aether"."""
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
            await self.input_text(text, spoken=True)

    async def feed_audio(self, pcm16: bytes) -> None:
        if self.ended:
            return
        try:
            await self.brain.feed_audio(pcm16)
        except Exception as exc:  # noqa: BLE001 - a brain that cannot hear is of no use
            await self.on_error(f"Live stopped hearing you: {exc}")

    async def input_text(self, text: str, *, spoken: bool = False) -> None:
        """A typed turn. ``spoken`` when the user did not write it with the keyboard."""
        if self.ended:
            return
        self._touch()
        if not text.strip():
            return
        try:
            await self.brain.user_text(text, spoken=spoken)
        except Exception as exc:  # noqa: BLE001
            await self._report("That could not be sent", exc)

    async def interrupted(self, item_id: str | None, audio_end_ms: int) -> None:
        """The app's answer to `live.interrupt`: how much of the reply was heard."""
        if self.ended or not self._reply.ends_at(item_id):
            return
        try:
            await self.brain.interrupt(item_id, audio_end_ms)
        except Exception as exc:  # noqa: BLE001
            await self._report("The reply could not be cut short", exc)

    async def confirm_prompt_done(self, request_id: str) -> None:
        """The app finished speaking this confirmation's prompt."""
        if not self.ended:
            self.confirms.prompt_done(request_id)

    async def tick(self) -> None:
        """Tell the brain about a waiting confirmation, and end the session once nothing has
        happened for `idle_end_seconds`. A request waiting for the user holds that clock.
        So does an open reply, until nothing has come of it for `ANSWER_SECONDS`.

        Also end it when a turn got lost: without it nothing would be answered any more, and
        what the user says next could not be told from what they said then."""
        if self.ended:
            return
        if self._hearing and self.deps.clock() - self._heard_at > HEARING_SECONDS:
            await self.end("error", "Lost track of the conversation. Start Live again.")
            return
        if self._reply.phase and self._reply.silent_for() > ANSWER_SECONDS:
            await self._give_up_on_reply()
            return
        # With updates still held, the notice could be out of date once its turn came.
        if self._quiet and not self._updates and (notice := self.confirms.notice()):
            self._updates.append((notice, False))
            self._deliver_when_quiet()
        waiting = self.confirms.waiting
        if waiting or self._was_waiting:
            self._touch()
        self._was_waiting = waiting
        limit = self.settings.idle_end_seconds
        if limit <= 0 or self.state != "listening":
            return
        quiet_since = max(self._active_at, self._reply.playing_until)
        if self.deps.clock() - quiet_since >= limit:
            await self.end("idle")

    async def end(self, reason: str, message: str = "") -> None:
        """End the conversation. A running task is left to finish by itself."""
        if self.ended:
            return
        self.ended = True
        self._updates.clear()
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
        if not self._hearing:
            self._hearing = True
            self._heard_at = self.deps.clock()
        self._speech_starts += 1
        self._speeches.append(self.confirms.open_now(speech=self._speech_starts))
        try:
            await self._cut_reply()
        except Exception as exc:  # noqa: BLE001
            await self._report("The reply could not be cancelled", exc)
        await self._show_state()

    async def on_turn(self, turn: Turn) -> None:
        if self.ended:
            return
        self._touch()
        if turn.typed:
            open_ = self.confirms.open_now()
        else:
            # Speech that was never reported to start may answer nothing.
            open_ = self._speeches.popleft() if self._speeches else Open()
            self._hearing = bool(self._speeches)     # newer speech may be under way already
            self._heard_at = self.deps.clock()
        speech = self._speech_starts
        if not turn.ready or (await turn.text(0) or "").strip():     # a ready one does not wait
            self.turns += 1
        self._turns_open += 1
        try:
            async with self._turn_lock:
                if self.ended:
                    return
                try:
                    await self._handle_turn(turn, speech, open_)
                except Exception as exc:  # noqa: BLE001
                    self._reply.close()
                    await self._report("That did not work", exc)
                await self._show_state()
        finally:
            self._turns_open -= 1
        self._deliver_when_quiet()

    async def on_audio(self, pcm16: bytes, item_id: str) -> None:
        if self.ended or not pcm16 or not self._reply.audio(pcm16, item_id):
            return
        await self._show_state()
        await self._emit({"type": "response.output_audio.delta", "item_id": item_id,
                          "delta": base64.b64encode(pcm16).decode("ascii")})

    async def on_transcript(self, role: str, text: str, final: bool) -> None:
        if role == "assistant":
            self._reply.progress()
        await self._emit({"type": "live.transcript", "role": role, "text": text, "final": final})

    async def on_tool_call(self, name: str, args: dict[str, Any]) -> str:
        if self.ended:
            return "The Live session is over."
        self._reply.progress()
        output = await self._run_tool(name, args)
        self._reply.progress()
        # The brain goes on with its reply by itself, so this is the way to tell it now.
        return "\n".join([output, *(f"[note] {text}" for text, _ in self._take_silent())])

    async def _run_tool(self, name: str, args: dict[str, Any]) -> str:
        try:
            if name == "look_at_screen":
                return await self._look_at_screen()
            if name == "do_task":
                return await self._do_task(" ".join(str(args.get("goal") or "").split()))
            if name == "stop_task":
                await self._stop(self._silence_reply)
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
        if self.ended or not self._reply.done():
            return
        self._touch()
        await self._show_state()
        self._deliver_when_quiet()

    async def on_error(self, message: str) -> None:
        await self._emit({"type": "error", "message": message})
        await self.end("error", message)

    # ---- turns -----------------------------------------------------------------------------

    async def _handle_turn(self, turn: Turn, speech: int, open_: Open) -> None:
        """``speech`` is the count of speech starts when the turn was committed,
        ``open_`` what the turn may answer."""
        if open_:
            if not turn.ready:
                await self._show_state()     # the user is done talking, whatever this turn is
            if await self._answered(turn, open_) or self.ended:
                return
        late = not turn.ready
        if not late and (await self._needs_no_reply(turn, speech)
                         or await self._was_mode_command(turn, speech)
                         or await self._was_instant(turn, speech)):
            return
        png, note, number = None, "", None
        if not self._talked_over(speech):
            await self._cut_reply()     # still going when this turn was typed
            number = self._reply.expect()
            await self._show_state()
            png, note = await self._screen_for_turn()
        # The text may have landed meanwhile, which saves a reply to "stop".
        if late and turn.ready:
            self._reply.close()
            if (await self._needs_no_reply(turn, speech)
                    or await self._was_mode_command(turn, speech)):
                return
        elif late and not self.ended:
            self._spawn(self._watch_late_text(turn, number))
        if self._talked_over(speech):
            self._reply.close()
            self._reply.unanswered = True
            return
        if not await self._begin_reply():
            return
        await self._respond(png, note)
        if png:
            self._screen.mark_sent()

    async def _respond(self, png: str | None = None, note: str = "") -> None:
        """Ask the brain for a reply, and tell it what is still held for it to know. With the
        request, as `add_context` may not come while an earlier reply is still being cut."""
        held = self._take_silent()
        notes = [text for text, _ in held] + ([note] if note else [])
        try:
            await self.brain.respond(screen_png=png, note="\n".join(notes))
        except Exception:
            self._updates.extendleft(reversed(held))
            raise

    def _take_silent(self) -> list[tuple[str, bool]]:
        """The held updates that start no reply. The caller passes them on."""
        silent = [update for update in self._updates if not update[1]]
        self._updates = deque(update for update in self._updates if update[1])
        return silent

    async def _answered(self, turn: Turn, open_: Open) -> bool:
        """Whether the turn was the answer to a waiting confirmation or question. Not once the
        session is over, nor when the user went on talking: "yes... wait, no"."""
        text = await turn.text(ANSWER_TEXT_SECONDS)
        if self.ended or open_.speech not in (None, self._speech_starts):
            return False
        answered, news = self.confirms.answer(open_, text or "")
        if news:
            self._updates.append((news, False))
        return answered

    def _talked_over(self, speech: int) -> bool:
        """Whether the user is talking, or did since: the reply is left to what they say."""
        return self._hearing or speech != self._speech_starts

    async def _screen_for_turn(self) -> tuple[str | None, str]:
        """The frame to attach to a turn and a note for the brain, if any."""
        if self.settings.screen != "on_turn":
            return None, ""
        try:
            return await self._screen.for_turn()
        except Exception as exc:  # noqa: BLE001 - answer without it
            await self._report("The screen could not be captured", exc)
            return None, ""

    async def _needs_no_reply(self, turn: Turn, speech: int) -> bool:
        """Whether this turn, whose text is ready, was blank or a command (now carried out)."""
        text = await turn.text(0) or ""
        if text.strip():
            return await self._run_command(text)
        # Only noise. If it cost an earlier turn its reply, ask for that one again.
        if self._reply.unanswered and not self._talked_over(speech) and await self._begin_reply():
            await self._respond()
        return True

    async def _run_command(self, text: str, *, cut_reply: bool = True) -> bool:
        """Carry out a stop or end phrase. False when it is neither."""
        if phrases.is_stop(text):
            await self._stop(self._cut_reply if cut_reply else None)
            return True
        if phrases.is_end(text):
            await self.end("user")
            return True
        return False

    async def _was_mode_command(self, turn: Turn, speech: int) -> bool:
        """Whether this turn, whose text is ready, asked for another mode. Then the brain only
        gets to tell the user how that went."""
        asked = mode.parse_command(await turn.text(0) or "")
        if asked is None or self.deps.set_mode is None:
            return False
        try:
            answer = await self._set_mode(asked, "voice" if turn.spoken else "typed")
        except Exception as exc:  # noqa: BLE001 - the brain takes it like any other turn
            await self._report("The mode could not be changed", exc)
            return self.ended
        if self.ended:
            return True
        # Held, so that it is not lost when the user talks on: then the next reply knows.
        self._updates.append((mode_note(asked, answer), False))
        talked_over = self._talked_over(speech)
        if talked_over:
            self._reply.unanswered = True
        else:
            await self._cut_reply()     # still going when this turn was typed
            self._reply.expect()
        await self._show_state(mode.LABELS[answer["mode"]])
        if not talked_over and await self._begin_reply():
            await self._respond()
        return True

    async def _set_mode(self, new: str, source: str) -> dict[str, Any]:
        """`deps.set_mode`, which has to be there. A switch to a mode that does not act ends the
        running task, so its result is then treated as after a stop."""
        was_stopped, changed = self._task_stopped, True
        ends_task = not mode.acts(new)
        if ends_task:
            self._task_stopped = True     # before the task can report that it was stopped
        try:
            answer = await asyncio.shield(self._start(self.deps.set_mode(new, source)))
            changed = answer["changed"]
            return answer
        finally:     # one that failed may have stopped the task all the same
            if ends_task and changed:
                self._silence_results()
            elif ends_task:
                self._task_stopped = was_stopped

    async def _was_instant(self, turn: Turn, speech: int) -> bool:
        """Whether nothing is left to do for this turn, whose text is ready, because it was an
        instant command, now carried out. An earlier turn that still waits for its reply needs
        the brain, and then the brain gets this one as well."""
        if (self._task or self._task_starting or self._stops or self._reply.unanswered
                or self._talked_over(speech)):
            return False
        text = await turn.text(0) or ""
        label = await self._instants.run(text)
        if label is None:
            return self.ended
        self._updates.append((told(text, label), False))
        if label != STOPPED:
            await self._show_state(label)
        return True

    async def _watch_late_text(self, turn: Turn, number: int | None) -> None:
        """Carry out a command whose text comes late. ``number`` is the reply to that turn: a
        newer one is left alone. Only speech gets its text late, so it cannot raise the mode."""
        text = await turn.text(LATE_TEXT_SECONDS)
        if text is None or self.ended:
            return
        try:
            if await self._run_command(text, cut_reply=number == self._reply.number):
                return
            asked = mode.parse_command(text)
            if asked is None or self.deps.set_mode is None:
                return
            answer = await self._set_mode(asked, "voice")
            # The brain is answering those words already. Its next reply gets to know.
            self._updates.append((mode_note(asked, answer, say_so=False), False))
            await self._show_state(mode.LABELS[answer["mode"]])
            self._deliver_when_quiet()
        except Exception as exc:  # noqa: BLE001
            await self._report("That did not work", exc)

    async def _begin_reply(self) -> bool:
        """Get ready to ask the brain for a reply. False when the session is over or the reply
        was cut before it began."""
        number = self._reply.expect()
        await self._show_state()
        while self._stops:     # or the stop would hit this reply, with its flag left set
            await asyncio.wait(self._stops)
        if self.ended or self._reply.phase != "thinking" or number != self._reply.number:
            return False
        self._reply.requested()
        if self._stop_flag_set:
            self._stop_flag_set = False
            self.deps.clear_stop()
        return True

    async def _stop(self, quiet_reply: Callable[[], Awaitable[None]] | None) -> None:
        """Stop all work, but stay on. ``quiet_reply`` is what to do about the reply, if anything."""
        self._silence_results()
        stopping = self._start_stop()
        try:
            if quiet_reply:
                await quiet_reply()
                self._reply.unanswered = False
        finally:
            await asyncio.shield(stopping)
        await self._show_state()
        self._deliver_when_quiet()

    def _silence_results(self) -> None:
        """What the task did, and will still report, is for the brain to know and not to say."""
        self._task_stopped = True
        self._updates = deque((text, False) for text, _ in self._updates)

    def _start_stop(self) -> asyncio.Future[None]:
        self._stop_flag_set = True
        return self._start(self.deps.stop_all())

    def _start(self, stop: Awaitable[Any]) -> asyncio.Future[Any]:
        """Run `stop_all` or `set_mode`. It is not one of the helpers: a stop outlives the
        session."""
        stopping = asyncio.ensure_future(stop)
        self._stops.add(stopping)
        stopping.add_done_callback(self._stops.discard)
        return stopping

    async def _cut_reply(self) -> None:
        """End the reply, whether still to come or playing."""
        pending, audible = self._reply.cut()
        try:
            if pending:
                await self.brain.interrupt(None, 0)
        finally:
            if audible:     # the app answers with how much was heard, see `interrupted`
                await self._emit({"type": "live.interrupt"})

    async def _give_up_on_reply(self) -> None:
        """The brain does not answer, or not to the end. Have the user ask again, or the
        microphone would stay open for good."""
        log.warning("Live got nothing of a reply for %.0f s", ANSWER_SECONDS)
        self._touch()
        self._reply.cut()     # what was sent has been played, so the app has nothing to stop
        try:
            await self.brain.interrupt(None, 0)
        except Exception as exc:  # noqa: BLE001
            log.warning("The missing reply could not be cancelled: %s", exc)
        self._reply.unanswered = False     # noise must not ask for it again
        await self._emit({"type": "error", "message": NO_ANSWER})
        await self._show_state()
        self._deliver_when_quiet()

    async def _silence_reply(self) -> None:
        """Stop playback for a tool call, which comes from inside a reply that goes on."""
        if self._reply.silence():
            await self._emit({"type": "live.interrupt"})

    # ---- tools -------------------------------------------------------------------------------

    async def _look_at_screen(self) -> str:
        self._tool_image = None
        png, note = await self._screen.for_tool()
        if not png:
            return note or "The screen could not be captured (is Screen Recording allowed?)."
        self._tool_image = png
        return "The current screen is attached."

    async def _do_task(self, goal: str) -> str:
        if not goal:
            return "No goal was given. Ask the user what to do."
        if asked := mode.parse_command(goal):
            # The model wrote this goal, whatever led it to, so it cannot raise the mode.
            if self.deps.set_mode is None:
                return "The mode cannot be changed from here. Tell the user to use the menu."
            return (await self._set_mode(asked, "auto"))["reply"]
        if self._task or self._task_starting:
            return "A task is already running, and only one can run at a time. It was not started."
        self._task_starting = True
        self._task_stopped = False
        try:
            label = None if self._stops else await self._instants.run(goal)
            if label:
                return task_output(label)
            handle = await self.deps.start_task(goal, self.session_id)
        except LiveBusy as exc:
            return f"Aether is busy, so the task was not started: {exc}"
        finally:
            self._task_starting = False
        self.run_ids.add(handle.run_id)
        if not self.ended:
            self._task = handle
            self._spawn(self._watch_task(handle))
            await self._show_state()
        if self._task_stopped:     # while it was starting, so that stop missed it
            await asyncio.shield(self._start_stop())
            return "The task was stopped before it got going."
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
        self._updates.append((text, not self._task_stopped))
        await self._show_state()
        self._deliver_when_quiet()

    @property
    def _quiet(self) -> bool:
        """Nobody is talking or about to."""
        return not (self.ended or self._hearing or self._reply.phase or self._turns_open)

    def _deliver_when_quiet(self) -> None:
        """Pass on held updates if this is a good moment. Called whenever one may have come."""
        if self._updates and self._quiet and not self._delivering:
            self._spawn(self._deliver_updates())

    async def _deliver_updates(self) -> None:
        if self._delivering:
            return
        self._delivering = True
        try:
            while self._updates and self._quiet:     # a spoken one starts a reply: not quiet
                # The silent ones first: a reply should know all of them.
                update = next((u for u in self._updates if not u[1]), self._updates[0])
                self._updates.remove(update)
                text, speak = update
                try:
                    if speak and not await self._begin_reply():
                        if not self.ended:     # the user started talking: keep it for later
                            self._updates.appendleft((text, speak))
                            self._reply.unanswered = False     # it was no turn's reply
                        return
                    await self.brain.add_context(text, respond=speak)
                except Exception as exc:  # noqa: BLE001
                    if speak:
                        self._reply.close()
                    await self._report("The assistant could not be told what happened", exc)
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

    async def _show_state(self, detail: str = "") -> None:
        """Tell the app the state if it changed, or if there is a ``detail`` to show with it."""
        if detail or self.state != self._shown_state:
            self._shown_state = self.state
            event = {"type": "live.state", "state": self.state}
            await self._emit({**event, "detail": detail} if detail else event)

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
