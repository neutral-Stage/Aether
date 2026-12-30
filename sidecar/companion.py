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
from dataclasses import dataclass, field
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


@dataclass(frozen=True)
class _Look:
    """What the companion shows."""
    state: str
    label: str = ""
    target: dict[str, float] | None = None
    would: bool = False


@dataclass
class _Run:
    """A run that is active. Or, without a mode, only the questions that belong to no run."""
    mode: str | None = None
    label: str = ""                             # of the call it is at
    target: dict[str, float] | None = None      # of the same call
    look: _Look = _Look("thinking")
    waits: list[str] = field(default_factory=list)      # the labels of its open questions

    def now(self) -> _Look:
        return _Look("waiting", self.waits[-1]) if self.waits else self.look


class CompanionFeed:
    """The last event wins. When what it was about is over, the feed goes back to what still goes
    on: a run that waits for the user, else the run that last did something, else the guide.

    Not thread-safe: call everything on the event loop (``tell`` sees to that)."""

    def __init__(self, *, send: Callable[[dict], None], mode: Callable[[], str]) -> None:
        """``send`` takes each event and must not block. ``mode()`` is the mode in effect, for
        what belongs to no run."""
        self._send = send
        self._mode = mode
        self._runs: dict[str | None, _Run] = {}     # the one that last did something is last
        # By guide id, oldest first: the step each guide is at. The newest guide is the current
        # one. An older one can still be on its way out, and must not show or end anything.
        self._guides: dict[str, _Look | None] = {}
        self._shown_guide: str | None = None        # the guide that the last event is about
        self._seq = 0
        self._last: dict[str, Any] | None = None

    # ---- runs ----

    def run_started(self, run_id: str, mode: str) -> None:
        self._update(run_id, _Run(mode), _Look("thinking"))

    def run_event(self, run_id: str, event: dict) -> None:
        """An event of ``RUN_EVENTS``. Those of a run that is over are ignored: the tool of a
        stopped run can go on in its thread for a while."""
        run = self._runs.get(run_id)
        if run is None or run.mode is None:
            return
        kind, would = event.get("type"), bool(event.get("would"))
        if kind in ("tool_call", "would_action"):
            would = kind == "would_action"
            run.label = label_for(str(event.get("description") or ""), would=would)
            run.target = None
            look = _Look("working", run.label, None, would)
        elif kind == "action_target":
            run.target = _frame(event.get("target"))
            look = _Look("working", run.label, run.target, would)
        elif kind == "tool_result":
            run.label, run.target = "", None
            look = _Look("thinking")
        elif kind == "companion_notice" and event.get("state") in STATES:
            look = _Look(event["state"], str(event.get("label") or ""), run.target)
        elif kind == "pointer" and event.get("targets"):
            look = self._at(event["targets"])
        else:
            return
        self._update(run_id, run, look)

    def waiting(self, run_id: str | None, on: bool, label: str = "") -> None:
        """A confirmation or a question opened, or closed. ``run_id`` None: it is of no run."""
        run = self._runs.get(run_id)
        if on:
            run = run or _Run()
            run.waits.append(label)
            self._update(run_id, run, _Look("thinking"))     # which is what follows
        elif run is not None and run.waits:
            run.waits.pop()
            if run.mode is None and not run.waits:
                del self._runs[run_id]
            self._go_back()

    def run_ended(self, run_id: str, status: str) -> None:
        """``status``: "done", "error" or "stopped". Only the first call for a run counts."""
        run = self._runs.get(run_id)
        if run is None or run.mode is None:
            return
        del self._runs[run_id]
        state = _ENDED[status]
        if not self._runs and (state != "idle" or self._guide() is None):
            self._show(_Look(state), run_id, run.mode)
        self._go_back()

    # ---- what belongs to no run ----

    def instant(self, label: str, target: dict | None = None) -> None:
        """An instant command ran."""
        self._once(label, _frame(target))

    def talk_pointing(self, targets: list[dict]) -> None:
        """A spoken answer points at the first of ``targets``."""
        if targets:
            look = self._at(targets)
            self._once(look.label, look.target)

    def guide_pointing(self, guide_id: str, targets: list[dict]) -> None:
        """A guide is at a step, which points at the first of ``targets``, if any, until the next
        step or ``guide_ended``."""
        self._guides[guide_id] = self._at(targets) if targets else None
        if guide_id != next(reversed(self._guides)):
            return
        if targets:
            self._show_guide()
        elif self._shown_guide is not None:
            self._go_back()

    def guide_ended(self, guide_id: str) -> None:
        """The guide is over. A second call does nothing."""
        self._guides.pop(guide_id, None)
        if self._shown_guide == guide_id:
            self._go_back()

    def snapshot(self) -> dict:
        """The last event, or an idle one (``seq`` 0) when there was none."""
        return dict(self._last) if self._last else self._event(_Look("idle"))

    # ---- showing ----

    @staticmethod
    def _at(targets: list[dict]) -> _Look:
        return _Look("working", str(targets[0].get("label") or ""), _frame(targets[0]))

    def _update(self, run_id: str | None, run: _Run, look: _Look) -> None:
        """The run did something. While it waits for the user, that is what shows."""
        run.look = look
        self._runs.pop(run_id, None)
        self._runs[run_id] = run
        self._show(run.now(), run_id, run.mode)

    def _once(self, label: str, target: dict[str, float] | None) -> None:
        """Something that is over as soon as it is told."""
        for state in ("working", "done"):
            self._show(_Look(state, label, target))
        self._go_back()

    def _guide(self) -> _Look | None:
        """Where the current guide points."""
        return self._guides[next(reversed(self._guides))] if self._guides else None

    def _show_guide(self) -> None:
        look = self._guide()
        if look is not None:
            self._show(look)
            self._shown_guide = next(reversed(self._guides))

    def _go_back(self) -> None:
        """What was shown is over, or may be: show what still goes on, if it does not show
        already. With nothing left, "done" and "error" stay, and all else becomes idle."""
        going = list(reversed(self._runs.items()))
        run_id, run = next((r for r in going if r[1].waits), going[0] if going else (None, None))
        if run is not None:
            look = run.now()
            if self._last != self._event(look, run_id, run.mode):
                self._show(look, run_id, run.mode)
        elif self._guide() is not None:
            if self._shown_guide != next(reversed(self._guides)):
                self._show_guide()
        elif self._last and self._last["state"] not in ("done", "error", "idle"):
            self._show(_Look("idle"))

    def _event(self, look: _Look, run_id: str | None = None,
               mode: str | None = None) -> dict[str, Any]:
        return {"type": "companion", "seq": self._seq, "state": look.state, "label": look.label,
                "target": look.target, "would": look.would, "mode": mode or self._mode(),
                "run_id": run_id}

    def _show(self, look: _Look, run_id: str | None = None, mode: str | None = None) -> None:
        self._seq += 1
        self._shown_guide = None
        self._last = self._event(look, run_id, mode)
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
