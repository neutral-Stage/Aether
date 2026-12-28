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

from ..core import stop as stop_ctl

log = logging.getLogger(__name__)
T = TypeVar("T")

HID_LOCK = threading.RLock()

IDLE_THRESHOLD_SEC = 2.0
POLL_SEC = 0.1              # how often a borrower looks whether the user is idle
OWN_INPUT_TOLERANCE_SEC = 0.25
SETTLE_SEC = 0.4            # for an app to come to the front
GIVE_BACK_SEC = 0.1         # for posted input to arrive before the front app changes again
POINTER_TOLERANCE_PT = 2.0

BUSY_TEXT = ("ERROR: not done. You were using the Mac, and Background mode does not take the "
             "pointer from you.")
NO_APP_TEXT = "ERROR: not done. Background mode does not know which app this is for."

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


class Busy(RuntimeError):
    """The user did not pause for long enough. Nothing was posted."""

    def __init__(self) -> None:
        super().__init__(BUSY_TEXT)


class NoWorkingApp(RuntimeError):
    """There is no app that the input would be for."""

    def __init__(self) -> None:
        super().__init__(NO_APP_TEXT)


# What a handler that turns errors into text must let through: the texts are for the model as
# they are (``Registry.dispatch``).
REFUSED = (Busy, NoWorkingApp)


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
        # When Aether's own input was last posted. None: never, or the user was active since.
        self._own_input_at: float | None = None

    def set_working_app(self, app: dict | None) -> None:
        self.working_app = None if app is None else {
            key: app.get(key) for key in ("name", "pid", "bundle")}

    def run(self, fn: Callable[[], T], *, needs_app: bool = True,
            restore_pointer: bool = True) -> T:
        """Wait for the user to pause, run ``fn`` with the working app in front, and put the
        front app and the pointer back. ``needs_app=False``: ``fn`` finds its app itself.
        ``restore_pointer=False``: leave the pointer where it is after ``fn``."""
        from ..perception import accessibility as ax
        from ..perception import screen
        from . import input as kbd

        stops = stop_ctl.generation()
        # A caller that must not wait must not wait for the lock either: it can be held for as
        # long as another borrower waits.
        if not HID_LOCK.acquire(blocking=self._wait_s > 0):
            raise Busy()
        try:
            app = self.working_app if needs_app else None
            if needs_app and app is None:
                raise NoWorkingApp()
            deadline = self._clock() + self._wait_s
            while True:
                self._wait_until_idle(deadline, stops)
                self._tell("working", "Borrowing your pointer")
                front = ax.frontmost_app()
                pointer = screen.cursor_position() if restore_pointer else None
                kbd.pointer_put = None
                acted_at: float | None = None
                try:
                    if app is not None and app["pid"] != front.get("pid"):
                        activated = _activate(app["pid"])
                        self._sleep(SETTLE_SEC)
                        self._check(stops)
                        if not self._user_idle():
                            continue        # they are back: give the app back and wait again
                        now = ax.frontmost_app().get("pid", -1)
                        if not activated or (now > 0 and now != app["pid"]):
                            raise RuntimeError(f"could not bring {app['name']} to the front")
                    acted_at = self._clock()
                    try:
                        return fn()
                    finally:
                        acted_at = self._clock()
                finally:
                    if acted_at is not None:
                        self._sleep(GIVE_BACK_SEC)
                    self._give_app_back(front)
                    if acted_at is not None:
                        self._give_pointer_back(pointer, acted_at, restore_pointer)
        finally:
            HID_LOCK.release()

    def check_still_idle(self) -> None:
        """For an action that takes long before it posts its input: raise when it was stopped or
        the user has come back meanwhile."""
        self.check_stop()
        if not self._user_idle():
            raise Busy()

    def _check(self, stops: int) -> None:
        self.check_stop()
        if stop_ctl.generation() != stops:      # a STOP that has been lifted again since
            raise stop_ctl.StopRequested()

    def _user_idle(self) -> bool:
        idle = user_idle_seconds()
        if idle >= IDLE_THRESHOLD_SEC:
            return True
        # The system may count Aether's own input as the user's. The user was idle when it was
        # posted, so they still are if there was nothing after it.
        return (self._own_input_at is not None
                and abs(idle - (self._clock() - self._own_input_at)) <= OWN_INPUT_TOLERANCE_SEC)

    def _wait_until_idle(self, deadline: float, stops: int) -> None:
        told = False
        while True:
            self._check(stops)
            if self._user_idle():
                return
            if self._clock() >= deadline:
                raise Busy()
            if not told:
                told = True
                self._tell("paused", "Waiting for you to pause")
            self._sleep(POLL_SEC)

    def _tell(self, state: str, text: str) -> None:
        if self.notify is not None:
            with suppress(Exception):
                self.notify(state, text)

    def _give_app_back(self, front: dict) -> None:
        from ..perception import accessibility as ax

        try:
            pid = front.get("pid", -1)
            if pid > 0 and ax.frontmost_app().get("pid") != pid:
                _activate(pid)
        except Exception:  # noqa: BLE001 (the action is done, and its result counts)
            log.warning("could not give the front app back", exc_info=True)

    def _give_pointer_back(self, before: tuple[float, float] | None, acted_at: float,
                           wanted: bool) -> None:
        from ..perception import screen
        from . import input as kbd

        try:
            if before is not None:
                here = screen.cursor_position()
                ours = [before] if kbd.pointer_put is None else [before, kbd.pointer_put]
                if here is not None and not any(_near(here, point) for point in ours):
                    self._own_input_at = None       # the user has moved it: it is theirs
                    return
                kbd.move(*before)
                self._own_input_at = self._clock()
            elif wanted or kbd.pointer_put is not None:
                self._own_input_at = acted_at
        except Exception:  # noqa: BLE001
            log.warning("could not put the pointer back", exc_info=True)


def _near(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1])) <= POINTER_TOLERANCE_PT


def borrower_of(ctx: Any) -> Borrower | None:
    """The borrower of the Background run that ``ctx`` belongs to, else None."""
    return getattr(ctx, "borrower", None)


def borrow(ctx: Any, fn: Callable[[], T], *, needs_app: bool = True,
           restore_pointer: bool = True) -> T:
    """Run ``fn``, which posts real input or brings an app forward. In a Background run through
    its borrower, otherwise under the lock."""
    borrower = borrower_of(ctx)
    if borrower is not None:
        return borrower.run(fn, needs_app=needs_app, restore_pointer=restore_pointer)
    with HID_LOCK:
        return fn()


def borrow_unlocked(ctx: Any, fn: Callable[[], T], *, needs_app: bool = True,
                    restore_pointer: bool = True) -> T:
    """``borrow`` for what takes no lock outside Background: AppleScript, the Swift effector and
    others that can take long."""
    if borrower_of(ctx) is None:
        return fn()
    return borrow(ctx, fn, needs_app=needs_app, restore_pointer=restore_pointer)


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
