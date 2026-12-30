"""Commands that a Live session carries out by itself, without asking its brain."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ..core import mode

if TYPE_CHECKING:
    from .session import LiveDeps

log = logging.getLogger(__name__)

STOPPED = "<stopped>"     # in place of a label: it was begun and then ended, by STOP or an error


class Partial(str):
    """The label of a command of which only the first part ran."""


class InstantCommands:
    def __init__(self, deps: LiveDeps) -> None:
        self._deps = deps
        self._failing = False     # whether the last try raised

    async def run(self, text: str) -> str | None:
        """Carry out ``text`` if it is an instant command. Returns what was done, for the HUD,
        or ``STOPPED``. None when it is not one, and the brain has to take it."""
        if self._deps.instant is None:
            return None
        try:
            label = await self._deps.instant(text)
        except Exception as exc:  # noqa: BLE001 - the brain can still take it
            if not self._failing:
                self._failing = True
                log.warning("Live could not try an instant command: %s", exc)
            return None
        self._failing = False
        return label or None


def told(text: str, label: str) -> str:
    """What the brain gets to know about a turn it was not asked about. Its history has the
    user's words, which without this would look like something still to do."""
    said = f"The user said: {text.strip().rstrip('.')}."
    if label == STOPPED:
        return f"{said} It was started and then stopped. Do not do it again."
    return f"{said} Done without you: {_outcome(label)}"


def task_output(label: str) -> str:
    """What `do_task` answers when the goal was an instant command."""
    return "Stopped." if label == STOPPED else f"Done: {_outcome(label)}"


def mode_note(asked: str, answer: dict[str, Any], *, say_so: bool = True) -> str:
    """What the brain gets to know about a mode command, from what ``LiveDeps.set_mode``
    answered. Without ``say_so`` it is not asked to tell the user about a switch."""
    label = mode.LABELS[asked]
    if not answer["allowed"]:
        return (f"Switching to {label} mode is not allowed by voice. "
                "Tell the user to use the menu.")
    note = f"Aether is {'now' if answer['changed'] else 'already'} in {label} mode."
    return f"{note} Say so in one short sentence." if say_so else note


def _outcome(label: str) -> str:
    rest = " The rest did not run. Do not do it again unless asked."
    return f"{label}.{rest if isinstance(label, Partial) else ''}"
