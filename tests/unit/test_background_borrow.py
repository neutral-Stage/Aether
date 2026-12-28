"""Background's borrow helper: wait until the user is idle, act, put everything back."""
from __future__ import annotations

import contextlib
import itertools
import random
import threading
from types import SimpleNamespace
from typing import Any

import pytest

import aether.effectors.executor as ex
from aether.core import mode
from aether.core import stop as stop_ctl
from aether.effectors import input as kbd
from aether.perception import accessibility as ax
from aether.perception import screen

NOTES = {"name": "Notes", "pid": 10, "bundle": "com.apple.Notes"}
SAFARI = {"name": "Safari", "pid": 20, "bundle": "com.apple.Safari"}
MAIL = {"name": "Mail", "pid": 30, "bundle": "com.apple.mail"}
APPS = {a["pid"]: a for a in (NOTES, SAFARI, MAIL)}


class FakeMac:
    """A Mac with a clock, a user, a front app and a pointer. ``log`` is what was done to it."""

    def __init__(self) -> None:
        self.now = 100.0
        self.last_input = 0.0           # when the system last saw any input
        self.front = dict(SAFARI)       # the user's app
        self.pointer: tuple[float, float] | None = (5.0, 6.0)
        self.log: list[Any] = []
        self.said: list[tuple[str, str]] = []
        self.activity: list[float] = []     # when the user does something
        self.on_sleep = lambda: None
        self.counts = True
        self.user_input = 0.0           # when the user last did something
        self.posts: list[tuple[float, float]] = []      # when, and how long the user was still

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        while self.activity and self.activity[0] <= self.now + 1e-9:
            self.last_input = self.user_input = self.activity.pop(0)
        self.on_sleep()

    def idle(self) -> float:
        return self.now - self.last_input

    def activate(self, pid: int) -> bool:
        self.log.append(("activate", APPS[pid]["name"]))
        self.front = dict(APPS[pid])
        return True

    def post(self) -> None:
        """Aether posts input. The system counts it like the user's, or not (``counts``)."""
        kbd.about_to_post()
        self.posts.append((self.now, self.now - self.user_input))
        kbd.note_post()
        if self.counts:
            self.last_input = self.now

    def move(self, x: float, y: float) -> None:
        self.log.append(("move", x, y))
        self.pointer = (x, y)
        self.post()

    def act(self) -> str:
        """A click."""
        self.log.append("act")
        if self.pointer is not None:
            self.pointer = (300.0, 400.0)
        self.post()
        return "did it"

    def key(self) -> None:
        """A key press: the pointer stays."""
        self.log.append("key")
        self.post()

    def types_every(self, seconds: float) -> None:
        """The user types from shortly after now on."""
        self.activity = [self.now + 0.1 + i * seconds for i in range(1000)]

    def borrower(self, wait_s: float = 20.0, app: dict | None = NOTES) -> ex.Borrower:
        b = ex.Borrower(wait_s=wait_s, clock=self.clock, sleep=self.sleep,
                        notify=lambda state, text: self.said.append((state, text)))
        b.set_working_app(app)
        return b


@pytest.fixture
def mac(monkeypatch) -> FakeMac:  # noqa: ANN001
    m = FakeMac()
    monkeypatch.setattr(ex, "user_idle_seconds", m.idle)
    monkeypatch.setattr(ex, "_activate", m.activate)
    monkeypatch.setattr(ex, "_is_running", lambda pid: pid in APPS)
    monkeypatch.setattr(kbd, "before_post", None)
    monkeypatch.setattr(ax, "frontmost_app", lambda: dict(m.front))
    monkeypatch.setattr(screen, "cursor_position", lambda: m.pointer)
    monkeypatch.setattr(kbd, "move", m.move)
    monkeypatch.setattr(kbd, "_clock", m.clock)
    monkeypatch.setattr(kbd, "last_post_at", None)
    monkeypatch.setattr(ex, "_idle_through", None)
    return m


PUT_BACK = [("activate", "Notes"), "act", ("activate", "Safari"), ("move", 5.0, 6.0)]
PAUSED = ("paused", "Waiting for you to pause")
WORKING = ("working", "Borrowing your pointer")


def test_no_borrower_is_todays_path(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now            # nobody asks whether the user is idle

    def act() -> str:
        # The lock is held: another thread cannot have it.
        got: list[bool] = []
        t = threading.Thread(target=lambda: got.append(ex.HID_LOCK.acquire(blocking=False)))
        t.start()
        t.join()
        assert got == [False]
        return mac.act()

    for ctx in (SimpleNamespace(borrower=None), object(), None):
        mac.log.clear()
        assert ex.borrow(ctx, act) == "did it"
        assert mac.log == ["act"]
    assert mac.said == []


def test_borrow_unlocked_takes_no_lock_without_a_borrower(mac) -> None:  # noqa: ANN001
    held: list[bool] = []

    def act() -> None:
        def take() -> None:
            held.append(ex.HID_LOCK.acquire(blocking=False))
            if held[-1]:
                ex.HID_LOCK.release()
        t = threading.Thread(target=take)
        t.start()
        t.join()

    ex.borrow_unlocked(None, act)
    assert held == [True]
    ex.borrow_unlocked(SimpleNamespace(borrower=mac.borrower()), act)
    assert held == [True, False]
    assert mac.said == [WORKING]


def test_idle_user_is_borrowed_at_once_and_everything_is_put_back(mac) -> None:  # noqa: ANN001
    assert ex.borrow(SimpleNamespace(borrower=mac.borrower()), mac.act) == "did it"
    assert mac.log == PUT_BACK
    assert mac.said == [WORKING]
    assert mac.front == SAFARI and mac.pointer == (5.0, 6.0)


def test_nothing_is_activated_when_the_working_app_is_in_front(mac) -> None:  # noqa: ANN001
    mac.borrower(app=SAFARI).run(mac.act)
    assert mac.log == ["act", ("move", 5.0, 6.0)]
    mac.last_input = 0.0
    mac.log.clear()
    mac.borrower(app=SAFARI).run(mac.key)       # and no pointer move when it did not move
    assert mac.log == ["key"]


def test_an_app_that_the_action_brought_forward_goes_back(mac) -> None:  # noqa: ANN001
    def act() -> None:
        mac.front = dict(MAIL)

    mac.borrower(app=None).run(act, needs_app=False, restore_pointer=False)
    assert mac.log == [("activate", "Safari")]


def test_wait_then_borrow(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now
    mac.activity = [101.0]              # and so idle at 103
    mac.borrower().run(lambda: mac.log.append(mac.now))
    acted = mac.log[1]
    assert 103.0 <= acted <= 103.0 + 0.1 + ex.SETTLE_SEC + 1e-6
    assert mac.said == [PAUSED, WORKING]


def test_wait_restarts_when_the_user_moves(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now
    mac.activity = [101.5]
    seen: list[tuple[float, int]] = []
    mac.on_sleep = lambda: seen.append((mac.now, len(mac.log)))
    mac.borrower().run(mac.act)
    assert mac.log == PUT_BACK
    assert all(done == 0 for at, done in seen if at < 103.5 - 1e-6)
    assert mac.said == [PAUSED, WORKING]


def test_a_user_who_comes_back_while_the_app_comes_forward(mac) -> None:  # noqa: ANN001
    """The app is given back at once, nothing is posted, and the wait starts over."""
    mac.activity = [100.2]
    mac.borrower().run(mac.act)
    assert mac.log == [("activate", "Notes"), ("activate", "Safari"), *PUT_BACK]
    assert mac.said == [WORKING, PAUSED, WORKING]

    mac.log.clear()
    mac.last_input, kbd.last_post_at = 0.0, None
    mac.activity = [mac.now + 0.2]
    with pytest.raises(ex.Busy):
        mac.borrower(wait_s=0).run(mac.act)
    assert mac.log == [("activate", "Notes"), ("activate", "Safari")]


@pytest.mark.parametrize("waits_first", [True, False])
def test_the_notices_say_what_is_going_on(mac, waits_first) -> None:  # noqa: ANN001
    """The user comes back during each of two app switches, then is still."""
    if waits_first:
        mac.last_input = mac.now
    backs = [True, True]

    def user() -> None:
        if mac.front == NOTES and backs:
            backs.pop()
            mac.last_input = mac.now

    mac.on_sleep = user
    mac.borrower().run(lambda: mac.said.append(("ran", "")))
    first = [PAUSED] if waits_first else []
    assert mac.said == [*first, WORKING, PAUSED, WORKING, PAUSED, WORKING, ("ran", "")]

    # The same while it gives up in the end.
    mac.said.clear()
    mac.sleep(5)
    mac.on_sleep = lambda: setattr(mac, "last_input", mac.now) if mac.front == NOTES else None
    with pytest.raises(ex.Busy):
        mac.borrower(wait_s=5).run(mac.act)
    assert len(mac.said) >= 3
    assert all(a != b for a, b in itertools.pairwise(mac.said))


def test_gives_up_after_wait_s(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now
    mac.activity = [100.0 + i for i in range(1, 60)]
    with pytest.raises(ex.Busy) as e:
        mac.borrower(wait_s=20).run(mac.act)
    assert str(e.value) == ex.BUSY_TEXT == (
        "ERROR: not done. You were using the Mac, and Background mode does not take the "
        "pointer from you.")
    assert mac.log == [] and mac.said == [PAUSED]
    assert mac.now == pytest.approx(120.0, abs=0.11)


def test_stop_ends_a_wait(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now
    mac.activity = [100.0 + i for i in range(1, 60)]

    def stop() -> None:
        if mac.now >= 101.0:
            stop_ctl.set_flag()

    mac.on_sleep = stop
    with pytest.raises(stop_ctl.StopRequested):
        mac.borrower().run(mac.act)
    assert mac.log == []
    assert mac.now == pytest.approx(101.0, abs=0.11)


def test_a_stop_that_was_lifted_again_still_ends_a_wait(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now

    def stop() -> None:
        if not stop_ctl.is_set() and mac.now < 100.15:
            stop_ctl.set_flag()
            stop_ctl.reset()

    mac.on_sleep = stop
    with pytest.raises(stop_ctl.StopRequested):
        mac.borrower().run(mac.act)
    assert mac.log == []


def test_the_run_can_end_a_wait(mac) -> None:  # noqa: ANN001
    b = mac.borrower()
    mac.last_input = mac.now

    def over() -> None:
        if mac.now > 101:
            raise stop_ctl.StopRequested()

    b.check_stop = over
    with pytest.raises(stop_ctl.StopRequested):
        b.run(mac.act)
    assert mac.log == []


def test_no_working_app_is_refused(mac) -> None:  # noqa: ANN001
    with pytest.raises(ex.NoWorkingApp) as e:
        mac.borrower(app=None).run(mac.act)
    assert str(e.value) == ex.NO_APP_TEXT == (
        "ERROR: not done. Background mode does not know which app this is for.")
    assert mac.log == [] and mac.said == []


def test_an_app_that_does_not_come_forward_gets_no_input(mac, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(ex, "_activate", lambda pid: True)      # macOS ignored it
    with pytest.raises(RuntimeError, match="could not bring Notes to the front"):
        mac.borrower().run(mac.act)
    monkeypatch.setattr(ex, "_activate", lambda pid: False)     # it has quit
    with pytest.raises(RuntimeError, match="could not bring Notes to the front"):
        mac.borrower().run(mac.act)
    assert mac.log == []


def test_restore_runs_when_fn_raises(mac) -> None:  # noqa: ANN001
    def boom() -> None:
        mac.act()
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        mac.borrower().run(boom)
    assert mac.log == PUT_BACK
    assert ex.HID_LOCK.acquire(blocking=False)
    ex.HID_LOCK.release()


def test_a_failing_restore_does_not_hide_the_result(mac, monkeypatch) -> None:  # noqa: ANN001
    def broken(*_a: object) -> None:
        raise OSError("no window server")

    monkeypatch.setattr(kbd, "move", broken)
    assert mac.borrower().run(mac.act) == "did it"
    assert mac.front == SAFARI


def test_hover_leaves_the_pointer(mac) -> None:  # noqa: ANN001
    mac.borrower().run(mac.act, restore_pointer=False)
    assert mac.log == PUT_BACK[:-1]


def test_wait_zero_refuses_at_once(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now
    with pytest.raises(ex.Busy):
        mac.borrower(wait_s=0).run(mac.act)
    assert mac.now == 100.0 and mac.log == [] and mac.said == []


def test_a_broken_notify_does_not_matter(mac) -> None:  # noqa: ANN001
    def broken(_state: str, _text: str) -> None:
        raise RuntimeError("no companion")

    b = mac.borrower()
    b.notify = broken
    assert b.run(mac.act) == "did it"
    b.notify = None
    assert b.run(mac.act) == "did it"


def test_new_borrower_works_in_the_front_app_unless_it_is_aether(mac) -> None:  # noqa: ANN001
    assert ex.new_borrower(3).working_app == SAFARI
    for front in ({"name": "Aether", "pid": 9, "bundle": "dev.aether.macos"},
                  {"name": "", "pid": -1, "bundle": ""}):
        mac.front = front
        assert ex.new_borrower(3).working_app is None


# ---- whose input was it ------------------------------------------------------------------------

def chain(mac: FakeMac, b: ex.Borrower, action, times: int = 20, pause: float = 0.0) -> int:  # noqa: ANN001
    """How many of ``times`` borrows in a row were not refused."""
    done = 0
    for _ in range(times):
        try:
            b.run(action)
            done += 1
        except ex.Busy:
            pass
        if pause:
            mac.sleep(pause)
    return done


@pytest.mark.parametrize("pause", [0.0, 0.2, 0.3])
@pytest.mark.parametrize("every", [0.1, 0.2, 0.3, 0.45])
@pytest.mark.parametrize("app", [SAFARI, NOTES])
def test_a_typing_user_stops_a_chain_after_the_first_action(mac, every, pause, app) -> None:  # noqa: ANN001
    """The first may get through: until it, the user was still."""
    mac.types_every(every)
    assert chain(mac, mac.borrower(wait_s=0, app=app), mac.key, pause=pause) <= 1
    assert mac.log.count("key") <= 1
    assert mac.front == SAFARI
    assert sum(1 for entry in mac.log if entry == ("activate", "Notes")) <= 1      # no flicker


def _held_keys(dice: random.Random, first: float, every: float, until: float) -> list[float]:
    """When a user presses and lets go of keys, about ``every`` seconds."""
    events, at = [], first
    while at < until:
        events += [at, at + dice.uniform(0.05, 0.12)]
        at += every * dice.uniform(0.8, 1.2)
    return events


@pytest.mark.parametrize("counts", [True, False])
@pytest.mark.parametrize("every", [0.45, 0.8, 1.5])
@pytest.mark.parametrize("mix", ["short", "long", "keys"])
def test_slow_typing_stops_a_chain_too(mac, mix, every, counts) -> None:  # noqa: ANN001
    """20 actions in a row, 60 times with another rhythm. ``type_text`` posts about every 5 ms, and
    where macOS counts that as input it hides what the user presses in the same time."""
    def typed(chars: int) -> Any:
        def burst() -> None:
            for _ in range(chars):
                mac.post()
                mac.sleep(0.005)
        return burst

    def click() -> None:
        mac.act()
        mac.sleep(0.02)

    actions = {"short": (typed(5), mac.key, click), "long": (typed(150), mac.key),
               "keys": (mac.key,)}[mix]
    mac.counts = counts
    dice = random.Random(7)
    for _ in range(60):
        mac.activity = []
        mac.sleep(10)
        kbd.last_post_at = ex._idle_through = None
        mac.user_input = mac.last_input = 0.0
        # They begin during the first action or right after it: until then more could follow, as
        # the user is still. (An action takes 0.3 s where the 2 s are not disturbed by it.)
        first = mac.now + dice.uniform(0.01, 1.0 if counts else 0.3)
        mac.activity = _held_keys(dice, first, every, mac.now + 100)
        b = mac.borrower(wait_s=3, app=SAFARI)
        starts = []
        for i in range(20):
            before = len(mac.posts)
            with contextlib.suppress(ex.Busy):
                b.run(actions[i % len(actions)])
            if len(mac.posts) > before:
                starts.append(mac.posts[before][0])
        assert 1 <= len(starts) <= 2, (first, starts)


@pytest.mark.parametrize("counts", [True, False])
def test_a_key_between_two_own_events_breaks_the_chain(mac, counts) -> None:  # noqa: ANN001
    mac.counts = counts

    def two_events() -> None:
        mac.post()
        mac.sleep(0.2)
        mac.post()

    mac.activity = [100.1]
    b = mac.borrower(wait_s=0, app=SAFARI)
    b.run(two_events)
    mac.sleep(1)
    with pytest.raises(ex.Busy):
        b.run(mac.key)
    assert len(mac.posts) == 2
    mac.sleep(1)                # two seconds after the key it goes on
    b.run(mac.key)
    assert kbd.before_post is None


def test_a_still_user_where_own_input_does_not_count(mac) -> None:  # noqa: ANN001
    mac.counts = False
    assert chain(mac, mac.borrower(wait_s=0), mac.act, times=10) == 10
    assert mac.now - 100.0 < 10 * 1.1


def test_a_waiting_chain_posts_nothing_more_while_the_user_types(mac) -> None:  # noqa: ANN001
    mac.types_every(0.2)
    assert chain(mac, mac.borrower(wait_s=3, app=SAFARI), mac.key, times=5) == 1
    assert mac.log == ["key"]


@pytest.mark.parametrize("action", ["key", "act"])
def test_a_still_user_does_not_hold_up_a_chain(mac, action) -> None:  # noqa: ANN001
    """No 2 s waits. Each next action costs the quiet second, and what putting back takes."""
    b = mac.borrower(app=SAFARI)
    assert chain(mac, b, getattr(mac, action), times=10) == 10
    assert 9 * ex.CHAIN_QUIET_SEC <= mac.now - 100.0 <= 10 * 1.6
    assert ex.CHAIN_QUIET_SEC == 1.0
    assert "paused" not in {state for state, _text in mac.said}
    # Another borrower of this process knows it too.
    started = mac.now
    mac.borrower(app=SAFARI).run(mac.key)
    assert mac.now - started < 1.6


def test_a_chain_never_waits_on_the_event_loop(mac) -> None:  # noqa: ANN001
    """With a zero wait an action that comes too soon is refused, and works a second later."""
    b = mac.borrower(wait_s=0, app=SAFARI)
    b.run(mac.key)
    for pause in (0.0, 0.3):
        mac.sleep(pause)
        started = mac.now
        with pytest.raises(ex.Busy) as e:
            b.run(mac.key)
        assert str(e.value) == ex.TOO_SOON_TEXT and mac.now == started
    mac.sleep(0.5)
    b.run(mac.key)
    assert mac.log == ["key", "key"]


def test_a_refusal_at_once_says_who_was_busy(mac) -> None:  # noqa: ANN001
    b = mac.borrower(wait_s=0, app=SAFARI)
    b.run(mac.key)
    with pytest.raises(ex.Busy) as e:
        b.run(mac.key)
    assert str(e.value) == ex.TOO_SOON_TEXT == (
        "ERROR: not done. Aether just acted; wait a second and try again.")
    mac.sleep(0.5)
    mac.last_input = mac.now     # and now the user did something
    with pytest.raises(ex.Busy) as e:
        b.run(mac.key)
    assert str(e.value) == ex.BUSY_TEXT
    assert mac.log == ["key"]


def test_own_input_from_outside_a_borrow_proves_nothing(mac) -> None:  # noqa: ANN001
    """Drive does not look whether the user is idle, so what it posts can hide their input."""
    b = mac.borrower(wait_s=0, app=SAFARI)
    b.run(mac.key)
    mac.sleep(0.5)
    mac.post()
    mac.sleep(0.5)
    with pytest.raises(ex.Busy):
        b.run(mac.key)


def test_a_broken_chain_needs_the_full_pause_again(mac) -> None:  # noqa: ANN001
    b = mac.borrower(app=SAFARI)
    b.run(mac.key)
    mac.sleep(0.5)
    mac.last_input = mac.now
    came_back = mac.now
    b.run(lambda: mac.log.append(mac.now))
    assert mac.log[-1] >= came_back + ex.IDLE_THRESHOLD_SEC - 1e-6


@pytest.mark.parametrize("after", [0.06, 0.1, 0.2, 0.29])
def test_a_key_right_after_own_input_is_noticed(mac, after) -> None:  # noqa: ANN001
    mac.activity = [100.0 + after]
    b = mac.borrower(wait_s=0, app=SAFARI)
    b.run(mac.act)
    assert mac.log == ["act"]       # the pointer is theirs now
    with pytest.raises(ex.Busy):
        b.run(mac.key)
    mac.last_input, mac.activity = 0.0, [mac.now + after]
    mac.log.clear()
    b.run(mac.key)
    with pytest.raises(ex.Busy):
        b.run(mac.key)
    assert mac.log == ["key"]


def test_a_key_at_the_end_of_a_long_action_breaks_the_chain(mac) -> None:  # noqa: ANN001
    def slow() -> None:
        mac.key()
        mac.sleep(3)
        mac.last_input = mac.now        # the pointer stays where it is

    b = mac.borrower(wait_s=0, app=SAFARI)
    b.run(slow)
    assert mac.log == ["key"]
    mac.sleep(0.5)
    with pytest.raises(ex.Busy):
        b.run(mac.key)
    assert mac.log == ["key"]


def test_nothing_is_posted_after_a_busy(mac) -> None:  # noqa: ANN001
    b = mac.borrower(wait_s=0, app=SAFARI)

    def long_look() -> None:
        mac.sleep(3)
        mac.last_input = mac.now
        b.check_still_idle()
        mac.act()

    with pytest.raises(ex.Busy):
        b.run(long_look)
    assert mac.log == []
    mac.sleep(0.5)
    with pytest.raises(ex.Busy):
        b.run(mac.act)
    assert mac.log == []


def test_an_unreadable_pointer_is_left_alone(mac) -> None:  # noqa: ANN001
    mac.pointer = None
    b = mac.borrower(app=SAFARI)
    b.run(mac.act)

    def loses_it() -> None:
        mac.pointer = None

    mac.sleep(5)
    mac.pointer = (1.0, 1.0)
    b.run(loses_it)
    assert mac.log == ["act"]


# ---- the front app is the user's ----------------------------------------------------------------

def _user_goes_to_mail(mac: FakeMac) -> None:
    mac.front = dict(MAIL)
    mac.last_input = mac.now


@pytest.mark.parametrize("counts", [True, False])
@pytest.mark.parametrize("still_after", [0, 1, 4])
@pytest.mark.parametrize("options", [{}, {"needs_app": False}])
def test_a_user_who_went_to_a_third_app_stays_there(mac, options, still_after, counts) -> None:  # noqa: ANN001
    """Also when they only read there for the rest of a long script."""
    mac.counts = counts

    def slow() -> None:
        mac.front = dict(NOTES)
        mac.sleep(1)
        _user_goes_to_mail(mac)
        mac.pointer = (77.0, 77.0)
        mac.sleep(still_after)

    b = mac.borrower(wait_s=0)
    b.run(slow, **options)
    assert mac.front == MAIL and mac.pointer == (77.0, 77.0)
    assert mac.log == ([] if options else [("activate", "Notes")])
    if still_after < 2:
        with pytest.raises(ex.Busy):        # and the next one waits for the full pause
            b.run(mac.act)


@pytest.mark.parametrize("options", [{}, {"needs_app": False},
                                     {"needs_app": False, "brings": NOTES["bundle"]}])
def test_an_app_that_came_forward_by_itself_stays(mac, options) -> None:  # noqa: ANN001
    """The user did nothing, but it is not the app that Aether brought up either."""
    def action() -> None:
        mac.front = dict(NOTES)
        mac.on_sleep = lambda: setattr(mac, "front", dict(MAIL))

    mac.borrower().run(action, **options)
    assert mac.front == MAIL and ("activate", "Safari") not in mac.log


@pytest.mark.parametrize("options", [{}, {"brings": NOTES["bundle"]}])
def test_the_app_that_a_script_brought_up_goes_back(mac, options) -> None:  # noqa: ANN001
    mac.borrower().run(lambda: setattr(mac, "front", dict(NOTES)), needs_app=False, **options)
    assert mac.log == [("activate", "Safari")]


@pytest.mark.parametrize("typed", [False, True])
def test_a_long_look_ends_without_a_click_when_the_user_came_back(mac, typed) -> None:  # noqa: ANN001
    """They went to another app, or typed, and sat still for longer than the pause since."""
    b = mac.borrower(wait_s=0)

    def look_then_click() -> None:
        mac.sleep(1)
        mac.last_input = mac.now
        if not typed:
            _user_goes_to_mail(mac)
        mac.sleep(4)
        b.run(mac.act)

    with pytest.raises(ex.Busy) as e:
        b.run(look_then_click)
    assert str(e.value) == ex.BUSY_TEXT
    assert mac.log == [("activate", "Notes")] and mac.pointer == (5.0, 6.0)


def test_a_click_needs_its_app_in_front(mac) -> None:  # noqa: ANN001
    """Whoever changed it: a notification or another program can, without any input."""
    b = mac.borrower(wait_s=0)

    def look_then_click() -> None:
        mac.front = dict(MAIL)
        b.run(mac.act)

    with pytest.raises(ex.Busy):
        b.run(look_then_click)
    assert mac.log == [("activate", "Notes")] and mac.front == MAIL


def test_a_user_who_goes_to_a_third_app_while_the_app_comes_forward(mac) -> None:  # noqa: ANN001
    def user() -> None:
        if mac.front == NOTES:
            _user_goes_to_mail(mac)

    mac.on_sleep = user
    with pytest.raises(ex.Busy):
        mac.borrower(wait_s=0).run(mac.act)
    assert mac.log == [("activate", "Notes")] and mac.front == MAIL


def test_an_app_that_a_script_brought_up_stays_when_the_user_is_active(mac) -> None:  # noqa: ANN001
    """They may be working in it by now."""
    def script() -> None:
        mac.front = dict(NOTES)
        mac.sleep(1)
        mac.last_input = mac.now

    mac.borrower().run(script, needs_app=False, restore_pointer=False)
    assert mac.log == [] and mac.front == NOTES


def test_an_unreadable_front_app_gets_no_input(mac, monkeypatch) -> None:  # noqa: ANN001
    def unreadable(pid: int) -> bool:
        mac.activate(pid)
        monkeypatch.setattr(ax, "frontmost_app", lambda: {"name": "", "pid": -1, "bundle": ""})
        return True

    monkeypatch.setattr(ex, "_activate", unreadable)
    with pytest.raises(RuntimeError, match="could not bring Notes to the front"):
        mac.borrower().run(mac.act)
    assert "act" not in mac.log


# ---- the lock -----------------------------------------------------------------------------------

def _lock_is_free() -> bool:
    got: list[bool] = []

    def take() -> None:
        got.append(ex.HID_LOCK.acquire(blocking=False))
        if got[0]:
            ex.HID_LOCK.release()

    t = threading.Thread(target=take)
    t.start()
    t.join()
    return got[0]


@pytest.fixture
def lock_held():  # noqa: ANN201
    """Another thread has the lock until ``let_go()``."""
    held, done = threading.Event(), threading.Event()

    def hold() -> None:
        with ex.HID_LOCK:
            held.set()
            done.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    assert held.wait(5)

    def let_go() -> None:
        done.set()
        t.join()

    yield let_go
    let_go()


def test_a_wait_does_not_hold_the_lock(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now
    free: list[bool] = []
    mac.on_sleep = lambda: free.append(_lock_is_free()) if not mac.log else None
    mac.borrower(app=SAFARI).run(lambda: mac.log.append(_lock_is_free()))
    assert len(free) >= 19 and all(free)
    assert mac.log == [False]


@pytest.mark.parametrize("wait_s", [0, 3])
def test_a_lock_that_stays_taken_is_its_own_refusal(mac, lock_held, wait_s) -> None:  # noqa: ANN001
    with pytest.raises(ex.Busy) as e:
        mac.borrower(wait_s=wait_s).run(mac.act)
    assert str(e.value) == ex.LOCKED_TEXT \
        == "ERROR: not done. Aether is busy with another action."
    assert mac.now == pytest.approx(100.0 + wait_s, abs=0.11)
    assert mac.log == [] and mac.said == []


def test_waiting_for_the_lock_looks_at_stop_and_shares_the_deadline(mac, lock_held) -> None:  # noqa: ANN001
    mac.on_sleep = lambda: stop_ctl.set_flag() if mac.now > 101 else None
    with pytest.raises(stop_ctl.StopRequested):
        mac.borrower().run(mac.act)
    assert mac.now == pytest.approx(101.0, abs=0.21) and mac.log == []

    stop_ctl.reset()
    mac.on_sleep = lambda: None
    started = mac.last_input = mac.now      # 2 s for the user, and the rest for the lock
    with pytest.raises(ex.Busy) as e:
        mac.borrower(wait_s=5).run(mac.act)
    assert str(e.value) == ex.LOCKED_TEXT
    assert mac.now == pytest.approx(started + 5, abs=0.11)


def test_a_user_who_comes_back_while_the_lock_is_taken(mac, lock_held) -> None:  # noqa: ANN001
    def later() -> None:
        if mac.now > 101 and mac.last_input < 100:
            mac.last_input = mac.now
            lock_held()

    mac.on_sleep = later
    mac.borrower(app=SAFARI).run(lambda: mac.log.append(mac.now))
    assert mac.log[0] >= 103.0


def test_a_borrow_inside_a_borrow_is_part_of_it(mac) -> None:  # noqa: ANN001
    b = mac.borrower()
    b.run(lambda: b.run(mac.act))
    assert mac.log == PUT_BACK

    def look_then_click() -> None:
        mac.sleep(1)
        mac.last_input = mac.now
        b.run(mac.act)

    mac.sleep(5)
    mac.log.clear()
    with pytest.raises(ex.Busy):
        b.run(look_then_click)
    assert "act" not in mac.log


def test_background_without_a_borrower_is_refused(mac) -> None:  # noqa: ANN001
    for borrow in (ex.borrow, ex.borrow_unlocked):
        with pytest.raises(ex.Refused) as e:
            borrow(SimpleNamespace(mode="background", borrower=None), mac.act)
        assert str(e.value) == ex.NO_BORROWER_TEXT and str(e.value).startswith("ERROR")
        mode.store("background")        # a context without a mode has the stored one
        with pytest.raises(ex.Refused):
            borrow(SimpleNamespace(mode=None), mac.act)
        assert borrow(SimpleNamespace(mode="drive"), mac.act) == "did it"
        assert mac.log.pop() == "act" and mac.log == []


def test_drive_looks_at_stop_once_it_has_the_lock(mac, lock_held) -> None:  # noqa: ANN001
    """A Drive key that waited behind a long borrow must not come after a STOP."""
    ended: list[str] = []

    def press() -> None:
        try:
            ex.borrow(SimpleNamespace(mode="drive"), mac.act)
        except stop_ctl.StopRequested:
            ended.append("stopped")

    t = threading.Thread(target=press)
    t.start()
    stop_ctl.set_flag()
    lock_held()
    t.join(5)
    assert ended == ["stopped"] and mac.log == []
    with pytest.raises(stop_ctl.StopRequested), ex.hid_lock():
        mac.act()
    assert mac.log == [] and _lock_is_free()


def test_a_working_app_that_was_started_again_is_found_again(mac, monkeypatch) -> None:  # noqa: ANN001
    b = mac.borrower()
    again = {**NOTES, "pid": 11}
    monkeypatch.setitem(APPS, 11, again)
    monkeypatch.setattr(ax, "list_running_apps", lambda: list(APPS.values()))
    monkeypatch.delitem(APPS, 10)
    assert b.working_app == again
    b.run(mac.act)
    assert mac.log[0] == ("activate", "Notes") and mac.log[1] == "act"
    monkeypatch.delitem(APPS, 11)
    assert b.working_app is None        # it is gone
    with pytest.raises(ex.NoWorkingApp):
        b.run(mac.act)


def test_a_post_is_noted_where_it_is_posted(monkeypatch) -> None:  # noqa: ANN001
    posted: list[object] = []
    monkeypatch.setattr(kbd, "CGEventPost", lambda _tap, ev: posted.append(ev), raising=False)
    monkeypatch.setattr(kbd, "kCGHIDEventTap", 0, raising=False)
    monkeypatch.setattr(kbd, "_clock", lambda: 42.0)
    monkeypatch.setattr(kbd, "last_post_at", None)
    monkeypatch.setattr(kbd, "before_post", lambda: posted.append("looked"))
    kbd._post(None)
    assert kbd.last_post_at is None and posted == []
    kbd._post("event")
    assert posted == ["looked", "event"] and kbd.last_post_at == 42.0
