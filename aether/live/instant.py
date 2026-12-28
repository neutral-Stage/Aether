"""Commands that a Live session carries out by itself, without asking its brain."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .session import LiveDeps

log = logging.getLogger(__name__)

STOPPED = "<stopped>"     # in place of a label: the command is over, and nothing is to follow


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
    """What the brain gets to know about a turn it was not asked about."""
    return f"The user said: {text.strip().rstrip('.')}. Done without you: {label}."
