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
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from typing import Any, Callable, TypeVar

from ..core import mode as mode_ctl
from ..core import stop as stop_ctl

log = logging.getLogger(__name__)
T = TypeVar("T")

HID_LOCK = threading.RLock()

IDLE_THRESHOLD_SEC = 2.0
POLL_SEC = 0.1              # how often a borrower looks whether the user is idle
OWN_POST_SLACK_SEC = 0.05   # between when Aether noted a post and when the system saw it
SAME_INPUT_SEC = 0.02       # two readings of when the latest input was are the same one
OWN_POST_QUIET_SEC = 0.3    # after a post, before it can be told whether the user did something
CHAIN_QUIET_SEC = 1.0       # the same before the next borrow: what Aether types can hide a key,
                            # so there has to be time to see the user's next one
SETTLE_SEC = 0.4            # for an app to come to the front
GIVE_BACK_SEC = 0.1         # for posted input to arrive before the front app changes again
POINTER_TOLERANCE_PT = 2.0

BUSY_TEXT = ("ERROR: not done. You were using the Mac, and Background mode does not take the "
             "pointer from you.")
TOO_SOON_TEXT = "ERROR: not done. Aether just acted; wait a second and try again."
NO_APP_TEXT = "ERROR: not done. Background mode does not know which app this is for."
LOCKED_TEXT = "ERROR: not done. Aether is busy with another action."
NO_BORROWER_TEXT = "ERROR: not done. Background mode has no way to act here."

# Set when the last borrow ended with the user idle, else None: the ``input.last_post_at`` of that
# moment, and when the system had seen its latest input (None: not known, something was posted
# after the last look). While nothing was posted since, the next borrow need not wait for the full
# threshold (``_judge_idle``). Shared by all borrowers.
_idle_through: tuple[float | None, float | None] | None = None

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
    with hid_lock():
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


def _judge_idle(now: float) -> bool | None:
    """Whether the user is idle, before a borrow. None: it cannot be told yet, ask again shortly.

    They are after ``IDLE_THRESHOLD_SEC`` without input. The system may count what Aether posts
    as input too, so after a borrow that found them idle they also are as long as there was no
    input after that borrow's own."""
    global _idle_through
    from . import input as kbd

    idle = user_idle_seconds()
    if idle >= IDLE_THRESHOLD_SEC:
        return True
    if _idle_through is None or kbd.last_post_at != _idle_through[0]:
        return False
    posted, latest = _idle_through
    if posted is None:
        return now - idle <= (latest or 0.0) + SAME_INPUT_SEC
    limit = posted + OWN_POST_SLACK_SEC if latest is None else latest + SAME_INPUT_SEC
    if now - idle > limit:
        _idle_through = None
        return False
    return None if now - posted < CHAIN_QUIET_SEC else True


def _is_running(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (OSError, TypeError, ValueError, OverflowError):     # it is another user's, or unknown
        return True
    return True


class Borrower:
    """Lends the user's pointer, keyboard and front app to one action at a time."""

    def __init__(self, *, wait_s: float, notify: Callable[[str, str], None] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self._working_app: dict | None = None       # {"name", "pid", "bundle"}
        self.notify = notify
        # Raises when what this borrower works for has been stopped or is over.
        self.check_stop: Callable[[], None] = stop_ctl.check
        self._wait_s = wait_s
        self._clock = clock
        self._sleep = sleep
        # Of the borrow under way:
        self._acting: int | None = None     # its thread
        self._app: dict | None = None       # the app it is for, which has to stay in front
        self._came_back = False             # the user did something
        self._latest_before = 0.0           # when the latest input was as it began
        self._posted_before: float | None = None    # ``input.last_post_at`` as it began

    @property
    def may_wait(self) -> bool:
        return self._wait_s > 0

    @property
    def working_app(self) -> dict | None:
        """{"name", "pid", "bundle"}. An app that was started again since is found by its bundle
        id. One that is gone is the working app no longer."""
        app = self._working_app
        if app is not None and not _is_running(app["pid"]):
            from ..perception import accessibility as ax

            self.set_working_app(next((a for a in ax.list_running_apps()
                                       if app["bundle"] and a["bundle"] == app["bundle"]), None))
        return self._working_app

    def set_working_app(self, app: dict | None) -> None:
        self._working_app = None if app is None else {
            key: app.get(key) for key in ("name", "pid", "bundle")}

    def run(self, fn: Callable[[], T], *, needs_app: bool = True, restore_pointer: bool = True,
            app: dict | None = None, brings: str | None = None) -> T:
        """Wait for the user to pause, run ``fn`` with the working app in front, and put the
        front app and the pointer back.

        ``needs_app=False``: ``fn`` finds its app itself, and ``brings`` is the bundle id of the
        one it brings forward, when known. ``app``: use this one instead of the working app.
        ``restore_pointer=False``: leave the pointer where it is after ``fn``.
        Inside another ``run`` it is part of that one, and goes through ``check_still_idle``.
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
                        told = False        # it said "working", and now it waits again
                    idle = False
                finally:
                    HID_LOCK.release()
            if idle is None and not self.may_wait:
                raise Busy(TOO_SOON_TEXT)
            # An undecided answer comes within CHAIN_QUIET_SEC, so that is waited for.
            if idle is not None:
                if self._clock() >= deadline:
                    raise Busy(LOCKED_TEXT if idle else BUSY_TEXT)
                if not idle and not told:
                    told = True
                    self._tell("paused", "Waiting for you to pause")
            self._sleep(POLL_SEC)

    def check_still_idle(self) -> None:
        """For right before the input of a borrow that looked at the screen first, which can take
        long. Raises when it was stopped, when the user did anything since the borrow began, or
        when its app is not in front any more."""
        from ..perception import accessibility as ax

        self.check_stop()
        if self._still_idle() and self._app is not None:
            self._came_back = ax.frontmost_app().get("pid") != self._app["pid"]
        if self._came_back:
            raise Busy()

    def _borrow(self, fn: Callable[[], T], app: dict | None, brings: str | None,
                restore_pointer: bool, stops: int) -> tuple[bool, T | None]:
        """One try, with the lock held and the user idle. (False, None): they came back before
        ``fn`` ran."""
        from ..perception import accessibility as ax
        from ..perception import screen
        from . import input as kbd

        self._latest_before, self._posted_before = self._latest_input(), kbd.last_post_at
        self._came_back = False
        self._tell("working", "Borrowing your pointer")
        front = ax.frontmost_app()
        pointer = screen.cursor_position() if restore_pointer else None
        acted = False
        self._acting, self._app = threading.get_ident(), app
        kbd.before_post = self._look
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
            kbd.before_post = None
            self._acting = self._app = None
            if acted:
                # What a script brought up is what is in front as it ends, unless it is known.
                ours = app or ({"bundle": brings} if brings else ax.frontmost_app())
                self._give_back(front, ours, pointer)
            else:
                self._give_app_back(front, app)

    def _check(self, stops: int) -> None:
        self.check_stop()
        if stop_ctl.generation() != stops:      # a STOP that has been lifted again since
            raise stop_ctl.StopRequested()

    def _latest_input(self) -> float:
        """When the system saw its latest input, on this borrower's clock."""
        now = self._clock()
        return now - user_idle_seconds()

    def _look(self) -> None:
        """During a borrow, also right before each event that Aether posts, because that event can
        hide what the user did: note whether they did something since the borrow began."""
        from . import input as kbd

        latest, posted = self._latest_input(), kbd.last_post_at
        if latest <= self._latest_before + SAME_INPUT_SEC:
            return
        if posted == self._posted_before or latest > posted + OWN_POST_SLACK_SEC:
            self._came_back = True
        elif (latest < posted - SAME_INPUT_SEC
                and self._clock() - posted >= OWN_POST_QUIET_SEC):
            # The system does not count what Aether posts, or it would be the latest.
            self._came_back = True

    def _still_idle(self) -> bool:
        """During a borrow: whether the user has done nothing since it began. That they were still
        for a while is not enough: they can have gone to another app before."""
        from . import input as kbd

        while True:
            self._look()
            posted = kbd.last_post_at
            if self._came_back or posted == self._posted_before \
                    or self._clock() - posted >= OWN_POST_QUIET_SEC:
                return not self._came_back
            self._sleep(POLL_SEC)

    def _tell(self, state: str, text: str) -> None:
        if self.notify is not None:
            with suppress(Exception):
                self.notify(state, text)

    def _give_app_back(self, front: dict, app: dict | None) -> None:
        """``fn`` did not run. The app that was brought up for it goes, whoever is active, unless
        the user is in another one by now."""
        from ..perception import accessibility as ax

        global _idle_through
        _idle_through = None
        with suppress(Exception):
            if app is not None and front.get("pid", -1) > 0 \
                    and app["pid"] == ax.frontmost_app().get("pid") != front["pid"]:
                _activate(front["pid"])

    def _give_back(self, front: dict, ours: dict, pointer: tuple[float, float] | None) -> None:
        """After ``fn``. ``ours`` is the app that Aether brought up: while it is in front and the
        user did nothing, the one before it comes back, and the pointer goes back. When they did
        anything, both are theirs."""
        global _idle_through
        from ..perception import accessibility as ax
        from ..perception import screen
        from . import input as kbd

        _idle_through = None
        try:
            self._sleep(GIVE_BACK_SEC)
            if not self._still_idle():
                return
            latest: float | None = self._latest_input()
            before, now = front.get("pid", -1), ax.frontmost_app()
            key = "pid" if ours.get("pid") else "bundle"
            if before > 0 and now.get("pid", -1) not in (-1, before) and now.get(key) == ours[key]:
                _activate(before)
            here = screen.cursor_position() if pointer is not None else None
            if here is not None and not _near(here, pointer):
                kbd.move(*pointer)
                latest = None
            _idle_through = (kbd.last_post_at, latest)
        except Exception:  # noqa: BLE001 (the action is done, and its result counts)
            log.warning("could not put everything back", exc_info=True)


def _near(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1])) <= POINTER_TOLERANCE_PT


@contextmanager
def hid_lock() -> Iterator[None]:
    """``HID_LOCK`` for Drive. A borrow can hold it for long, and a STOP in that time counts."""
    with HID_LOCK:
        stop_ctl.check()
        yield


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
    with hid_lock():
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
