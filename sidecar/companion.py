"""The companion feed: what Aether does and where, as one stream of ``companion`` events.

The app draws a small marker from them. An event says what state Aether is in now:

    {"type": "companion", "seq": 41, "state": "working", "label": "Click 'Save' (button)",
     "target": {"x": 812.0, "y": 440.0, "w": 64.0, "h": 22.0}, "would": false,
     "mode": "drive", "run_id": "3f2a..."}

``x``, ``y`` is the centre of the target in global screen points. The feed is told by those who
know: where a run starts and ends, by the run's own events, where a confirmation or a question
opens and closes, by the instant runner, and by what points. It never reads the events that go to
the app, which can repeat or go missing. Nothing waits for it, and an error in it stays in it: use
``tell``.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from aether.core import mode as mode_ctl

log = logging.getLogger(__name__)

STATES = ("idle", "thinking", "working", "waiting", "paused", "error", "done")
# The events of a run that the feed understands.
RUN_EVENTS = frozenset({"tool_call", "action_target", "would_action", "tool_result", "pointer",
                        "companion_notice"})
_ENDED = {"done": "done", "error": "error", "stopped": "idle"}


def label_for(description: str, *, would: bool = False) -> str:
    """What the companion says for a call that ``Registry.describe_call`` describes."""
    if not description:
        return ""
    return f"Would {description}" if would else description[0].upper() + description[1:]


def _frame(target: Any) -> dict[str, float] | None:
    """The part of a target that the companion needs. None when it has no usable place."""
    try:
        frame = {key: float(target.get(key) or 0.0) for key in ("w", "h")}
        frame = {"x": float(target["x"]), "y": float(target["y"]), **frame}
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return frame if all(map(math.isfinite, frame.values())) else None


@dataclass
class _Run:
    mode: str
    label: str = ""                             # of the call it is at
    target: dict[str, float] | None = None      # of the same call


class CompanionFeed:
    """Not thread-safe: call everything on the event loop (``tell`` sees to that)."""

    def __init__(self, *, send: Callable[[dict], None], mode: Callable[[], str]) -> None:
        """``send`` takes each event and must not block. ``mode()`` is the mode in effect, for
        what belongs to no run."""
        self._send = send
        self._mode = mode
        self._runs: dict[str, _Run] = {}        # those that are active, oldest first
        self._seq = 0
        self._last: dict[str, Any] | None = None
        self._pointing = False                  # the last event is one of ``pointing``

    # ---- runs ----

    def run_started(self, run_id: str, mode: str) -> None:
        self._runs[run_id] = _Run(mode)
        self._show("thinking", run_id=run_id)

    def run_event(self, run_id: str, event: dict) -> None:
        """An event of ``RUN_EVENTS``. Those of a run that is over are ignored: the tool of a
        stopped run can go on in its thread for a while."""
        run = self._runs.get(run_id)
        if run is None:
            return
        kind, would = event.get("type"), bool(event.get("would"))
        if kind in ("tool_call", "would_action"):
            would = kind == "would_action"
            run.label = label_for(str(event.get("description") or ""), would=would)
            run.target = None
            self._show("working", run.label, would=would, run_id=run_id)
        elif kind == "action_target":
            run.target = _frame(event.get("target"))
            self._show("working", run.label, run.target, would=would, run_id=run_id)
        elif kind == "tool_result":
            run.label, run.target = "", None
            self._show("thinking", run_id=run_id)
        elif kind == "companion_notice" and event.get("state") in STATES:
            self._show(event["state"], str(event.get("label") or ""), run.target, run_id=run_id)
        elif kind == "pointer":
            self._point(event.get("targets") or [], run_id)

    def waiting(self, run_id: str | None, on: bool, label: str = "") -> None:
        """A confirmation or a question opened, or closed. ``run_id`` None: it is of no run."""
        if on:
            self._show("waiting", label, run_id=run_id)
        elif run_id in self._runs:
            self._show("thinking", run_id=run_id)
        elif self._last and (self._last["state"], self._last["run_id"]) == ("waiting", run_id):
            self._rest()                        # no end of a run will take it back

    def run_ended(self, run_id: str, status: str) -> None:
        """``status``: "done", "error" or "stopped". Only the first call for a run counts."""
        run = self._runs.pop(run_id, None)
        if run is None or self._runs:
            return
        pointing = self._last if self._pointing else None
        self._show(_ENDED[status], run_id=run_id, mode=run.mode)
        if pointing is not None:                # a guide goes on after the run that started it
            self._show("working", pointing["label"], pointing["target"])
            self._pointing = True

    # ---- what belongs to no run ----

    def instant(self, label: str, target: dict | None = None) -> None:
        """An instant command ran."""
        for state in ("working", "done"):
            self._show(state, label, _frame(target))

    def pointing(self, targets: list[dict]) -> None:
        """Something points at the first of ``targets``. With none, what pointed before is
        over."""
        if targets:
            self._point(targets, None)
            self._pointing = True
        elif self._pointing:
            self._rest()

    def snapshot(self) -> dict:
        """The last event, or an idle one (``seq`` 0) when there was none."""
        return dict(self._last) if self._last else self._event("idle")

    # ---- sending ----

    def _point(self, targets: list[dict], run_id: str | None) -> None:
        first = targets[0] if targets else {}
        self._show("working", str(first.get("label") or ""), _frame(first), run_id=run_id)

    def _rest(self) -> None:
        """Back to what is still going on."""
        latest = next(reversed(self._runs), None)
        self._show("idle" if latest is None else "thinking", run_id=latest)

    def _event(self, state: str, label: str = "", target: dict | None = None, *,
               would: bool = False, run_id: str | None = None,
               mode: str | None = None) -> dict[str, Any]:
        if mode is None:
            run = self._runs.get(run_id) if run_id else None
            mode = run.mode if run else self._mode()
        return {"type": "companion", "seq": self._seq, "state": state, "label": label,
                "target": target, "would": would, "mode": mode, "run_id": run_id}

    def _show(self, state: str, *args: Any, **kwargs: Any) -> None:
        self._seq += 1
        self._pointing = False
        self._last = self._event(state, *args, **kwargs)
        self._send(dict(self._last))


# ---- the sidecar's feed ----------------------------------------------------------------------

_feed = CompanionFeed(send=lambda _event: None, mode=mode_ctl.current)
_loop: asyncio.AbstractEventLoop | None = None
_told: deque[Callable[[CompanionFeed], None]] = deque()      # what ``tell`` still has to do


def configure(*, send: Callable[[dict], None]) -> None:
    """Start over with a feed that sends through ``send``, which is called on the event loop."""
    global _feed
    _feed = CompanionFeed(send=send, mode=mode_ctl.current)


def set_loop(loop: asyncio.AbstractEventLoop) -> None:
    """The sidecar's event loop, for ``tell`` from other threads."""
    global _loop
    _loop = loop


def feed() -> CompanionFeed:
    return _feed


def tell(use: Callable[[CompanionFeed], None],
         loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Run ``use(feed())`` on the event loop: at once when this is its thread, else as soon as
    the loop is free. Everything runs in the order it was told in, whatever the thread: the loop
    can go on with the result of a tool before it got to what the tool's thread told. Never
    raises and never waits. ``loop``: by default the one that runs here, or that of
    ``set_loop``."""
    try:
        here = asyncio.get_running_loop()
    except RuntimeError:
        here = None
    loop = loop or here or _loop
    if loop is None:
        log.debug("no event loop to tell the companion on")
        return
    _told.append(use)
    if loop is here:
        _catch_up()
        return
    try:
        loop.call_soon_threadsafe(_catch_up)
    except RuntimeError:        # the loop is closed: nobody listens any more
        with contextlib.suppress(ValueError):
            _told.remove(use)


def _catch_up() -> None:
    """Do all that was told so far. On the event loop."""
    while _told:
        use = _told.popleft()
        try:
            use(_feed)
        except Exception:  # noqa: BLE001 - it only shows what happens, and must not get in its way
            log.warning("the companion feed failed", exc_info=True)
