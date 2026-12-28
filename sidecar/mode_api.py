"""The mode switch.

GET /mode   the mode in effect, the four modes and the configured default
PUT /mode   {"mode", "source"}: change it, if the source may

``change_mode`` is the one way to change the mode, for this endpoint and for other callers. The
server hands in what it needs with ``configure``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from aether.core import mode
from aether.core.audit_log import AuditLog

from .auth import require_auth

log = logging.getLogger(__name__)

router = APIRouter()

# What an endpoint that acts answers in a mode that does not.
MODE_409 = "Aether is in {label} mode. Switch to Background or Drive to do this."


@dataclass(frozen=True)
class _Hooks:
    send: Callable[[dict], Awaitable[None]]
    stop_tasks: Callable[[], Awaitable[None]]
    audit: Callable[[], AuditLog]


_hooks: _Hooks | None = None


def configure(*, send: Callable[[dict], Awaitable[None]],
              stop_tasks: Callable[[], Awaitable[None]],
              audit: Callable[[], AuditLog]) -> None:
    """``send(event)`` reaches the listeners of GET /events. ``stop_tasks()`` ends what is
    running, for a mode that does not act. ``audit()`` is the audit log."""
    global _hooks
    _hooks = _Hooks(send, stop_tasks, audit)


def require_acting() -> None:
    """Raise 409 with ``MODE_409`` when the mode in effect does not act."""
    now = mode.current()
    if not mode.acts(now):
        raise HTTPException(409, MODE_409.format(label=mode.LABELS[now]))


async def change_mode(new: str, source: str) -> dict[str, Any]:
    """Change the mode if ``source`` may. ``reply`` is what to tell the user either way.
    ValueError for an unknown mode or source."""
    if new not in mode.MODES or source not in mode.SOURCES:
        raise ValueError(f"unknown mode or source: {new!r}, {source!r}")
    if _hooks is None:
        raise RuntimeError("mode_api.configure was not called")
    old = mode.current()
    if old != new and not mode.may_set(new, source):     # staying in a mode raises nothing
        return {"mode": old, "changed": False, "allowed": False, "reply": mode.refused(new)}
    answer = {"mode": new, "changed": old != new, "allowed": True, "reply": mode.reply(new)}
    if old == new:
        return answer
    try:
        mode.store(new)
    except Exception:
        if not mode.acts(new):     # the user wants it to stop, whether or not this can be kept
            await _hooks.stop_tasks()
        raise
    try:
        _hooks.audit().record("mode_change", extra={"old": old, "new": new, "source": source})
    except Exception:  # noqa: BLE001 — a switch to a mode that does not act must still stop
        log.warning("could not audit the mode change", exc_info=True)
    await _hooks.send({"type": "mode", "mode": new, "source": source})
    if not mode.acts(new):
        await _hooks.stop_tasks()
    return answer


class ModeBody(BaseModel):
    mode: str
    source: str = "api"


@router.get("/mode")
async def get_mode(_auth: None = Depends(require_auth)) -> dict[str, Any]:
    return {"mode": mode.current(), "modes": list(mode.MODES), "default": mode.default_mode()}


@router.put("/mode")
async def put_mode(body: ModeBody, _auth: None = Depends(require_auth)) -> dict[str, Any]:
    try:
        answer = await change_mode(body.mode, body.source)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not answer["allowed"]:
        raise HTTPException(403, answer["reply"])
    return answer
