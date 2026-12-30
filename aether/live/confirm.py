"""Which waiting confirmation or question a turn may answer, and whether it does.

The microphone is always open, so a confirmation is answered only by a turn that is as a
whole a yes or a no, and only when, as the user began to speak:

- it was waiting, for a task this session started,
- `voice_ok` allowed a spoken answer to it, and
- the app had finished speaking its prompt, no more than `voice_answer_seconds` before.

It does not count either when the user went on talking before it was acted on.
Anything unclear leaves it waiting, for a click.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

from ..core import mode
from . import phrases
from .approval import PendingConfirm, voice_ok

if TYPE_CHECKING:
    from .session import LiveDeps, LiveSettings

log = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True)
class Open:
    """What a turn may answer. Taken when the user begins, so that words meant for something
    else never answer what came up after them."""

    confirm: PendingConfirm | None = None
    question: str | None = None     # request id
    speech: int | None = None       # the number of the speech it is for, None when typed

    def __bool__(self) -> bool:
        return self.confirm is not None or self.question is not None


def _is_command(words: str) -> bool:
    """Whether the words are for Live itself, and so never the answer to a question. "Guide mode"
    is one way to stop the task that asks."""
    return (phrases.is_stop(words) or phrases.is_end(words)
            or mode.parse_command(words) is not None)


class ConfirmGate:
    def __init__(self, deps: LiveDeps, settings: LiveSettings, run_ids: set[str]) -> None:
        self._deps = deps
        self._settings = settings
        self._run_ids = run_ids                 # the session's own set, which grows
        self.prompts_done: dict[str, float] = {}     # when a confirmation's prompt had been spoken
        self._told: set[str] = set()            # confirmations the brain knows about
        self._closed: set[str] = set()          # those it knows to need a click by now
        self._failing: set[str] = set()         # lookups that failed the last time

    @property
    def waiting(self) -> bool:
        """Whether this session's runs wait for the user, by voice or by click."""
        return self._confirm() is not None or self._question() is not None

    def prompt_done(self, request_id: str) -> None:
        """The prompt has been spoken. From here on an answer counts, for a while."""
        self.prompts_done.setdefault(request_id, self._deps.clock())

    def open_now(self, speech: int | None = None) -> Open:
        """What a turn that begins now may answer."""
        confirm = self._confirm()
        if confirm and not (confirm.request_id in self.prompts_done and self._voice_ok(confirm)
                            and not self._too_late(confirm)):
            confirm = None
        return Open(confirm, self._question(), speech)

    def answer(self, open_: Open, text: str) -> tuple[bool, str]:
        """Let a turn answer what was open to it. Returns whether it did, and what to tell the
        brain about it, if anything."""
        if open_.confirm and (phrases.is_yes(text) or phrases.is_no(text)):
            return True, self._resolve(open_.confirm, approved=phrases.is_yes(text))
        words = text.strip()
        if open_.question is None or not words or _is_command(words):
            return False, ""
        # When it is no longer waiting, the words are a turn like any other.
        return self._deps.resolve_question(open_.question, words), ""

    def notice(self) -> str:
        """What to tell the brain about a waiting confirmation. Empty when it knows."""
        confirm = self._confirm()
        if confirm is None:
            return ""
        request_id = confirm.request_id
        by_voice = self._voice_ok(confirm)
        too_late = by_voice and self._too_late(confirm)
        if request_id in self._told:
            if not too_late or request_id in self._closed:
                return ""
            self._closed.add(request_id)
            return "That confirmation now needs a click on the panel."
        self._told.add(request_id)
        if too_late:
            self._closed.add(request_id)
        how = ("They can say yes or no, or use the panel." if by_voice and not too_late
               else "It needs a click on the panel.")
        return (f"A confirmation is waiting for the user: {confirm.description}. "
                f"Do not answer it for them. {how}")

    def _resolve(self, confirm: PendingConfirm, *, approved: bool) -> str:
        self.prompts_done.pop(confirm.request_id, None)
        if not self._deps.resolve_confirmation(confirm.request_id, approved):
            return ""     # clicked meanwhile, or timed out
        return f"The user {'approved' if approved else 'declined'}: {confirm.description}"

    def _voice_ok(self, confirm: PendingConfirm) -> bool:
        return voice_ok(confirm.meta, self._settings.voice_approval)

    def _too_late(self, confirm: PendingConfirm) -> bool:
        """Whether its time for a spoken or typed answer has passed. Not before the prompt."""
        done = self.prompts_done.get(confirm.request_id)
        return done is not None and self._deps.clock() - done > self._settings.voice_answer_seconds

    def _confirm(self) -> PendingConfirm | None:
        confirm = self._look_up("confirmation", self._deps.pending_confirmation)
        return confirm if confirm and confirm.run_id in self._run_ids else None

    def _question(self) -> str | None:
        return self._look_up("question", self._deps.pending_question)

    def _look_up(self, what: str, pending: Callable[[set[str]], T | None]) -> T | None:
        try:
            found = pending(self._run_ids)
        except Exception as exc:  # noqa: BLE001 - what cannot be seen cannot be answered
            if what not in self._failing:     # looked up on every tick: say it once
                self._failing.add(what)
                log.warning("Live could not look up a waiting %s: %s", what, exc)
            return None
        self._failing.discard(what)
        return found
