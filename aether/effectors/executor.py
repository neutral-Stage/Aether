"""Concurrent-action arbitration (Phase 4).

Two invariants when multiple callers act at once (main agent loop + fleet
agents via the MCP server):

1. HID is a single shared device — CGEvent clicks/typing and focus changes
   hold ``HID_LOCK``. AX-handle actions on background apps don't need it and
   may run concurrently.
2. Never steal focus while the user is typing/mousing — ``focused_action``
   requires ``user_idle_seconds() >= idle_threshold`` before focus-juggling,
   and restores the previous frontmost app after.

In Background mode a run has a ``Borrower``, and ``borrow`` is the only way its tools reach the
real pointer and keyboard or change which app is in front: it waits until the user is idle, does
the one action and puts everything back. Without a borrower (Drive) ``borrow`` is just the lock.

# ponytail: global HID lock + idle guard; per-app action queues if concurrent
# same-app AX writers ever contend.
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import suppress
from typing import Any, Callable, TypeVar

from ..core import mode as mode_ctl
from ..core import stop as stop_ctl

log = logging.getLogger(__name__)
T = TypeVar("T")

HID_LOCK = threading.RLock()

IDLE_THRESHOLD_SEC = 2.0
POLL_SEC = 0.1              # how often a borrower looks whether the user is idle
OWN_POST_SLACK_SEC = 0.05   # between when Aether noted a post and when the system saw it
OWN_POST_QUIET_SEC = 0.3    # after a post, before it can be told whether the user did something
SETTLE_SEC = 0.4            # for an app to come to the front
GIVE_BACK_SEC = 0.1         # for posted input to arrive before the front app changes again
POINTER_TOLERANCE_PT = 2.0

BUSY_TEXT = ("ERROR: not done. You were using the Mac, and Background mode does not take the "
             "pointer from you.")
NO_APP_TEXT = "ERROR: not done. Background mode does not know which app this is for."
LOCKED_TEXT = "ERROR: not done. Aether is busy with another action."
NO_BORROWER_TEXT = "ERROR: not done. Background mode has no way to act here."

# The value of ``input.last_post_at`` when the last borrow ended with the user idle, else None.
# While nothing was posted since, the next borrow need not wait for the full threshold
# (``_judge_idle``). Shared by all borrowers.
_idle_through: float | None = None

try:
    import Quartz
    _QUARTZ_OK = True
except Exception:  # pragma: no cover - non-macOS
    _QUARTZ_OK = False


def user_idle_seconds() -> float:
    """Seconds since the user's last keyboard/mouse input (0.0 if unknown)."""
    if not _QUARTZ_OK:
        return 0.0
    try:
        return float(Quartz.CGEventSourceSecondsSinceLastEventType(
            Quartz.kCGEventSourceStateHIDSystemState,
            Quartz.kCGAnyInputEventType,
        ))
    except Exception:
        return 0.0


def _activate(pid: int) -> bool:
    try:
        from AppKit import NSRunningApplication
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is None:
            return False
        app.activateWithOptions_(0)
        return True
    except Exception:
        return False


def focused_action(
    target_pid: int,
    fn: Callable[[], Any],
    idle_threshold: float = IDLE_THRESHOLD_SEC,
    settle_sec: float = 0.4,
) -> Any:
    """Run fn with target_pid frontmost, then restore the previous app.

    Raises RuntimeError if the user is active (don't steal focus mid-keystroke).
    """
    idle = user_idle_seconds()
    if idle < idle_threshold:
        raise RuntimeError(
            f"user is active (idle {idle:.1f}s < {idle_threshold}s) — "
            "not stealing focus; retry shortly or use an AX-handle action"
        )
    from ..perception import accessibility as ax
    prev = ax.frontmost_app()
    with HID_LOCK:
        if not _activate(target_pid):
            raise RuntimeError(f"could not activate pid {target_pid}")
        time.sleep(settle_sec)
        try:
            return fn()
        finally:
            if prev.get("pid", -1) > 0 and prev["pid"] != target_pid:
                _activate(prev["pid"])


class Refused(RuntimeError):
    """Background did not do it. The text is for the model as it is (``Registry.dispatch``), so a
    handler that turns errors into text must let it through."""


class Busy(Refused):
    """The user did not pause for long enough, or another action had the lock. Nothing was
    posted."""

    def __init__(self, text: str = BUSY_TEXT) -> None:
        super().__init__(text)


class NoWorkingApp(Refused):
    """There is no app that the input would be for."""

    def __init__(self) -> None:
        super().__init__(NO_APP_TEXT)


def _judge_idle(now: float, *, borrowed: bool = False) -> bool | None:
    """Whether the user is idle. None: it cannot be told yet, ask again shortly.

    They are after ``IDLE_THRESHOLD_SEC`` without input. The system may count what Aether posts
    as input too, so after a borrow that found them idle they also are as long as the latest
    input was Aether's own. ``borrowed``: asked during a borrow, which found them idle."""
    global _idle_through
    from . import input as kbd

    posted = kbd.last_post_at
    idle = user_idle_seconds()
    if idle >= IDLE_THRESHOLD_SEC:
        return True
    if posted is None or not (borrowed or posted == _idle_through):
        return False
    since = now - posted
    if idle < since - OWN_POST_SLACK_SEC:       # there was input after Aether's
        _idle_through = None
        return False
    return None if since < OWN_POST_QUIET_SEC else True


class Borrower:
    """Lends the user's pointer, keyboard and front app to one action at a time."""

    def __init__(self, *, wait_s: float, notify: Callable[[str, str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.working_app: dict | None = None        # {"name", "pid", "bundle"}
        self.notify = notify
        # Raises when what this borrower works for has been stopped or is over.
        self.check_stop: Callable[[], None] = stop_ctl.check
        self._wait_s = wait_s
        self._clock = clock
        self._sleep = sleep
        self._acting: int | None = None     # the thread that is in a borrow
        self._came_back = False             # the user did something during it

    @property
    def may_wait(self) -> bool:
        return self._wait_s > 0

    def set_working_app(self, app: dict | None) -> None:
        self.working_app = None if app is None else {
            key: app.get(key) for key in ("name", "pid", "bundle")}

    def run(self, fn: Callable[[], T], *, needs_app: bool = True, restore_pointer: bool = True,
            app: dict | None = None, brings: str | None = None) -> T:
        """Wait for the user to pause, run ``fn`` with the working app in front, and put the
        front app and the pointer back.

        ``needs_app=False``: ``fn`` finds its app itself, and ``brings`` is the bundle id of the
        one it brings forward, when known. ``app``: use this one instead of the working app.
        ``restore_pointer=False``: leave the pointer where it is after ``fn``.
        Inside another ``run`` it is part of that one, and posts only if the user is still idle.
        """
        if self._acting == threading.get_ident():
            self.check_still_idle()
            return fn()
        app = (app or self.working_app) if needs_app else None
        if needs_app and app is None:
            raise NoWorkingApp()
        stops = stop_ctl.generation()
        deadline = self._clock() + self._wait_s
        told = False
        while True:
            self._check(stops)
            idle = _judge_idle(self._clock())
            if idle and HID_LOCK.acquire(blocking=False):
                try:
                    # Another action may have come between.
                    self._check(stops)
                    if _judge_idle(self._clock()):
                        done, result = self._borrow(fn, app, brings, restore_pointer, stops)
                        if done:
                            return result
                    idle = False
                finally:
                    HID_LOCK.release()
            # An undecided answer comes within OWN_POST_QUIET_SEC, so that is waited for always.
            if idle is not None:
                if self._clock() >= deadline:
                    raise Busy(LOCKED_TEXT if idle else BUSY_TEXT)
                if not idle and not told:
                    told = True
                    self._tell("paused", "Waiting for you to pause")
            self._sleep(POLL_SEC)

    def check_still_idle(self) -> None:
        """For a borrow that takes long before it posts its input: raise when it was stopped or
        the user has come back meanwhile."""
        self.check_stop()
        if not self._still_idle():
            raise Busy()

    def _borrow(self, fn: Callable[[], T], app: dict | None, brings: str | None,
                restore_pointer: bool, stops: int) -> tuple[bool, T | None]:
        """One try, with the lock held and the user idle. (False, None): they came back before
        ``fn`` ran."""
        from ..perception import accessibility as ax
        from ..perception import screen

        self._tell("working", "Borrowing your pointer")
        front = ax.frontmost_app()
        pointer = screen.cursor_position() if restore_pointer else None
        self._came_back = False
        acted = False
        self._acting = threading.get_ident()
        try:
            if app is not None and app["pid"] != front.get("pid"):
                activated = _activate(app["pid"])
                self._sleep(SETTLE_SEC)
                self._check(stops)
                if not self._still_idle():
                    return False, None
                if not activated or ax.frontmost_app().get("pid") != app["pid"]:
                    raise RuntimeError(f"could not bring {app['name']} to the front")
            acted = True
            return True, fn()
        finally:
            self._acting = None
            self._give_back(front, pointer, app, brings, acted)

    def _check(self, stops: int) -> None:
        self.check_stop()
        if stop_ctl.generation() != stops:      # a STOP that has been lifted again since
            raise stop_ctl.StopRequested()

    def _still_idle(self) -> bool:
        """During a borrow: whether the user has done nothing since it began."""
        while not self._came_back:
            idle = _judge_idle(self._clock(), borrowed=True)
            if idle is not None:
                self._came_back = not idle
                break
            self._sleep(POLL_SEC)
        return not self._came_back

    def _tell(self, state: str, text: str) -> None:
        if self.notify is not None:
            with suppress(Exception):
                self.notify(state, text)

    def _give_back(self, front: dict, pointer: tuple[float, float] | None, app: dict | None,
                   brings: str | None, acted: bool) -> None:
        global _idle_through
        from ..perception import accessibility as ax
        from ..perception import screen
        from . import input as kbd

        _idle_through = None
        try:
            if acted:
                self._sleep(GIVE_BACK_SEC)
            before, now = front.get("pid", -1), ax.frontmost_app()
            changed = before > 0 and now.get("pid", -1) > 0 and now["pid"] != before
            # The app that Aether brought up goes back at once. Another one is the user's choice,
            # unless they did nothing.
            if changed and ((app is not None and now["pid"] == app["pid"])
                            or (brings is not None and now.get("bundle") == brings)):
                _activate(before)
                changed = False
            if not self._still_idle():
                return
            if changed:
                _activate(before)
            if acted and pointer is not None:
                here = screen.cursor_position()
                if here is not None and not _near(here, pointer):
                    kbd.move(*pointer)
            _idle_through = kbd.last_post_at
        except Exception:  # noqa: BLE001 (the action is done, and its result counts)
            log.warning("could not put everything back", exc_info=True)


def _near(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1])) <= POINTER_TOLERANCE_PT


def borrower_of(ctx: Any) -> Borrower | None:
    """The borrower of the Background run that ``ctx`` belongs to, else None."""
    return getattr(ctx, "borrower", None)


def acting_borrower(ctx: Any) -> Borrower | None:
    """``borrower_of`` for what is about to act: None means Drive. Refuses in Background without
    a borrower, which must not act as Drive does. No context at all is a call from Drive."""
    borrower = borrower_of(ctx)
    if (ctx is not None and borrower is None
            and (getattr(ctx, "mode", None) or mode_ctl.current()) == "background"):
        raise Refused(NO_BORROWER_TEXT)
    return borrower


def borrow(ctx: Any, fn: Callable[[], T], **options: Any) -> T:
    """Run ``fn``, which posts real input or brings an app forward. In a Background run through
    its borrower (``options`` are those of ``Borrower.run``), otherwise under the lock."""
    borrower = acting_borrower(ctx)
    if borrower is not None:
        return borrower.run(fn, **options)
    with HID_LOCK:
        return fn()


def borrow_unlocked(ctx: Any, fn: Callable[[], T], **options: Any) -> T:
    """``borrow`` for what takes no lock outside Background: AppleScript, the Swift effector and
    others that can take long."""
    borrower = acting_borrower(ctx)
    return fn() if borrower is None else borrower.run(fn, **options)


def new_borrower(wait_s: float) -> Borrower:
    """A borrower that works in the app now in front. With Aether itself in front it has no
    working app until a tool names one."""
    from ..perception import accessibility as ax
    from ..screen_memory.privacy import AETHER_BUNDLE

    borrower = Borrower(wait_s=wait_s)
    front = ax.frontmost_app()
    if front.get("pid", -1) > 0 and front.get("bundle") != AETHER_BUNDLE \
            and front.get("name") != "Aether":
        borrower.set_working_app(front)
    return borrower
