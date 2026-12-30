"""Which confirmations a spoken yes may answer, and what a waiting one looks like."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Always a click, whatever the approval level.
_CLICK_ONLY = ("money", "injection", "rule_of_two", "click_only")


@dataclass(frozen=True)
class PendingConfirm:
    """A confirmation still waiting for its answer."""

    request_id: str
    run_id: str
    description: str
    meta: dict[str, Any]      # see Agent.confirm_meta
    is_draft: bool
    is_grant: bool


def voice_ok(meta: dict[str, Any], level: str) -> bool:
    """May a spoken yes approve this confirmation at this `live.voice_approval` level?

    Anything not understood (no impact, an unknown level) needs a click.
    """
    impact = meta.get("impact")
    if not impact or any(meta.get(flag) for flag in _CLICK_ONLY):
        return False
    if level == "most":
        return True
    return level == "safe" and impact != "destructive"
