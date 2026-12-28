"""Background's borrow helper: wait until the user is idle, act, put everything back."""
from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest

import aether.effectors.executor as ex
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

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        while self.activity and self.activity[0] <= self.now + 1e-9:
            self.last_input = self.activity.pop(0)
        self.on_sleep()

    def idle(self) -> float:
        return self.now - self.last_input

    def activate(self, pid: int) -> bool:
        self.log.append(("activate", APPS[pid]["name"]))
        self.front = dict(APPS[pid])
        return True

    def move(self, x: float, y: float) -> None:
        self.log.append(("move", x, y))
        self.pointer = (x, y)
        self.last_input = self.now      # the system counts Aether's input too

    def act(self) -> str:
        self.log.append("act")
        return "did it"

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
    monkeypatch.setattr(ax, "frontmost_app", lambda: dict(m.front))
    monkeypatch.setattr(screen, "cursor_position", lambda: m.pointer)
    monkeypatch.setattr(kbd, "move", m.move)
    monkeypatch.setattr(kbd, "pointer_put", None)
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
    mac.last_input = 0.0
    mac.activity = [mac.now + 0.2]
    with pytest.raises(ex.Busy):
        mac.borrower(wait_s=0).run(mac.act)
    assert mac.log == [("activate", "Notes"), ("activate", "Safari")]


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


def test_own_input_does_not_count_as_the_user(mac) -> None:  # noqa: ANN001
    b = mac.borrower()
    b.run(mac.act)
    mac.now += 0.5
    assert mac.idle() == pytest.approx(0.5)     # the pointer move of the first one
    started = mac.now
    mac.said.clear()
    b.run(lambda: mac.log.append(mac.now))
    assert mac.log[-3] == pytest.approx(started + ex.SETTLE_SEC)
    assert mac.said == [WORKING]


def test_real_activity_after_own_input_still_waits(mac) -> None:  # noqa: ANN001
    b = mac.borrower()
    b.run(mac.act)
    mac.now += 1.0
    mac.last_input = mac.now - 0.2
    mac.said.clear()
    b.run(mac.act)
    assert mac.said == [PAUSED, WORKING]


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


def test_the_pointer_goes_back_from_where_the_action_put_it(mac) -> None:  # noqa: ANN001
    def click() -> None:
        mac.pointer = kbd.pointer_put = (300.0, 400.0)

    mac.borrower(app=SAFARI).run(click)
    assert mac.log == [("move", 5.0, 6.0)]


def test_a_pointer_that_the_user_moved_stays(mac) -> None:  # noqa: ANN001
    def slow() -> None:
        mac.pointer = kbd.pointer_put = (300.0, 400.0)
        mac.pointer = (350.0, 400.0)        # the user took it
        mac.last_input = mac.now

    b = mac.borrower(app=SAFARI)
    b.run(slow)
    assert mac.log == [] and mac.pointer == (350.0, 400.0)
    mac.now += 0.1                          # and that was no input of Aether's
    mac.said.clear()
    b.run(mac.act)
    assert mac.said == [PAUSED, WORKING]


def test_wait_zero_refuses_at_once(mac) -> None:  # noqa: ANN001
    mac.last_input = mac.now
    with pytest.raises(ex.Busy):
        mac.borrower(wait_s=0).run(mac.act)
    assert mac.now == 100.0 and mac.log == [] and mac.said == []


def test_wait_zero_does_not_wait_for_another_borrow_either(mac) -> None:  # noqa: ANN001
    """The sidecar's event loop calls it, and a run can hold the lock for 20 seconds."""
    held, done = threading.Event(), threading.Event()

    def hold() -> None:
        with ex.HID_LOCK:
            held.set()
            done.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    held.wait(5)
    try:
        with pytest.raises(ex.Busy):
            mac.borrower(wait_s=0).run(mac.act)
    finally:
        done.set()
        t.join()
    assert mac.log == []


def test_a_broken_notify_does_not_matter(mac) -> None:  # noqa: ANN001
    def broken(_state: str, _text: str) -> None:
        raise RuntimeError("no companion")

    b = mac.borrower()
    b.notify = broken
    assert b.run(mac.act) == "did it"
    b.notify = None
    assert b.run(mac.act) == "did it"


def test_check_still_idle(mac) -> None:  # noqa: ANN001
    b = mac.borrower()
    b.check_still_idle()
    mac.last_input = mac.now
    with pytest.raises(ex.Busy):
        b.check_still_idle()


def test_new_borrower_works_in_the_front_app_unless_it_is_aether(mac) -> None:  # noqa: ANN001
    assert ex.new_borrower(3).working_app == SAFARI
    for front in ({"name": "Aether", "pid": 9, "bundle": "dev.aether.macos"},
                  {"name": "", "pid": -1, "bundle": ""}):
        mac.front = front
        assert ex.new_borrower(3).working_app is None
