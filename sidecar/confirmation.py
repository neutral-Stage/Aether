"""Async confirmation bridge for destructive actions (Phase 7, FR-23).

When the native Swift shell is connected via SSE, confirmations are emitted as
``confirm_request`` events and resolved via POST /confirm. Falls back to stdin
when no broadcaster is bound (CLI path).
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Awaitable, Callable

from aether.live.approval import PendingConfirm

from . import companion

log = logging.getLogger(__name__)

BroadcastFn = Callable[[dict[str, Any]], Awaitable[None]]
# (run_id, meta) -> may a spoken yes answer it; None when no Live session owns the run.
VoiceOkFn = Callable[[str, dict[str, Any]], "bool | None"]

_broadcaster: BroadcastFn | None = None
_voice_ok_provider: VoiceOkFn | None = None
# Each pending request resolves to (approved, the user's edits to a draft,
# whether to approve the same thing for the rest of the conversation).
_Answer = tuple[bool, dict[str, str], bool]
# Insertion order is the order they were asked in.
_pending: dict[str, tuple[PendingConfirm, asyncio.Future[_Answer]]] = {}


def set_broadcaster(fn: BroadcastFn | None) -> None:
    global _broadcaster
    _broadcaster = fn


def set_voice_ok_provider(fn: VoiceOkFn | None) -> None:
    """Who decides the `voice_ok` key of a confirm_request event."""
    global _voice_ok_provider
    _voice_ok_provider = fn


def _voice_ok(run_id: str, meta: dict[str, Any]) -> bool | None:
    if _voice_ok_provider is None:
        return None
    try:
        answer = _voice_ok_provider(run_id, dict(meta))
        return None if answer is None else bool(answer)
    except Exception:  # noqa: BLE001 — a click must still be able to answer
        log.exception("voice_ok provider failed; leaving voice_ok out of the event")
        return None


async def request_confirmation(
    description: str,
    *,
    run_id: str = "",
    tool: str = "",
    meta: dict[str, Any] | None = None,
    broadcaster: BroadcastFn | None = None,
    timeout_sec: float = 120.0,
) -> bool:
    """Request user confirmation; returns False on decline or timeout."""
    approved, _edits = await request_draft_confirmation(
        description, None, run_id=run_id, tool=tool, meta=meta,
        broadcaster=broadcaster, timeout_sec=timeout_sec)
    return approved


async def request_draft_confirmation(
    description: str,
    draft: list[dict] | None,
    *,
    run_id: str = "",
    tool: str = "",
    meta: dict[str, Any] | None = None,
    broadcaster: BroadcastFn | None = None,
    timeout_sec: float = 300.0,
) -> tuple[bool, dict[str, str]]:
    """Confirmation that may carry an editable draft; returns (approved, edits)."""
    approved, edits, _remember = await _request(description, run_id=run_id, tool=tool,
                                                meta=meta, broadcaster=broadcaster,
                                                timeout_sec=timeout_sec, draft=draft)
    return approved, edits


async def request_grant_confirmation(
    description: str,
    grant: str,
    *,
    run_id: str = "",
    tool: str = "",
    meta: dict[str, Any] | None = None,
    broadcaster: BroadcastFn | None = None,
    timeout_sec: float = 120.0,
) -> tuple[bool, bool]:
    """A rule-of-two confirmation that also offers approving `grant` (what it
    would cover, e.g. "open pages on example.com") for the rest of the
    conversation. Returns (approved, for the conversation)."""
    approved, _edits, remember = await _request(description, run_id=run_id, tool=tool,
                                                meta=meta, broadcaster=broadcaster,
                                                timeout_sec=timeout_sec, grant=grant)
    return approved, bool(approved and remember)


async def _request(description: str, *, run_id: str, tool: str,
                   meta: dict[str, Any] | None, broadcaster: BroadcastFn | None,
                   timeout_sec: float,
                   draft: list[dict] | None = None, grant: str = "") -> _Answer:
    # A run passes its own; the global is the fallback for callers without one.
    send = broadcaster or _broadcaster
    if send is None:
        return False, {}, False

    request_id = uuid.uuid4().hex[:12]
    loop = asyncio.get_running_loop()
    future: asyncio.Future[_Answer] = loop.create_future()
    meta = dict(meta or {})
    _pending[request_id] = (
        PendingConfirm(request_id, run_id, description, meta,
                       is_draft=bool(draft), is_grant=bool(grant)), future)

    event = {
        "type": "confirm_request",
        "request_id": request_id,
        "description": description,
        "tool": tool,
        "run_id": run_id,
        "impact": meta.get("impact", ""),
        "meta": meta,
    }
    voice_ok = _voice_ok(run_id, meta)
    if voice_ok is not None:
        event["voice_ok"] = voice_ok
    if draft:
        event["draft"] = draft
    if grant:
        event["grant"] = grant
    try:
        # Inside the try, so a send that fails (or a cancelled run) still
        # clears the pending entry.
        companion.tell(lambda feed: feed.waiting(run_id or None, True, "Waiting for your OK"))
        await send(event)
        return await asyncio.wait_for(future, timeout=timeout_sec)
    except asyncio.TimeoutError:
        return False, {}, False
    finally:
        _pending.pop(request_id, None)
        companion.tell(lambda feed: feed.waiting(run_id or None, False))


def resolve_confirmation(request_id: str, approved: bool,
                         edits: dict[str, str] | None = None,
                         remember: bool = False) -> bool:
    """Resolve a pending confirmation. Returns True if request_id was valid."""
    entry = _pending.pop(request_id, None)
    if entry is None:
        return False
    _confirm, future = entry
    if not future.done():
        clean = {str(k): str(v) for k, v in (edits or {}).items()} if approved else {}
        future.set_result((approved, clean, bool(approved and remember)))
    return True


def pending_for(run_ids: set[str]) -> PendingConfirm | None:
    """The oldest confirmation still waiting for one of these runs."""
    for confirm, future in _pending.values():
        if confirm.run_id and confirm.run_id in run_ids and not future.done():
            return confirm
    return None


def pending_count() -> int:
    return len(_pending)
