"""The companion feed: what happens, as one stream of states."""
from __future__ import annotations

import asyncio
import threading

import pytest

from sidecar import companion
from sidecar.companion import CompanionFeed, label_for

CLICK = "click 'Save' (button)"
SPOT = {"x": 812.0, "y": 440.0, "w": 64.0, "h": 22.0}
OTHER = {"x": 10.0, "y": 20.0, "w": 0.0, "h": 0.0}
IDLE = {"type": "companion", "seq": 0, "state": "idle", "label": "", "target": None,
        "would": False, "mode": "drive", "run_id": None}


class Feed(CompanionFeed):
    """A feed that keeps what it sent. ``stored`` is the mode in effect."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.stored = "drive"
        super().__init__(send=self.sent.append, mode=lambda: self.stored)

    def states(self) -> list[str]:
        return [e["state"] for e in self.sent]

    def last(self, *keys: str) -> tuple:
        return tuple(self.sent[-1][k] for k in keys)

    def call(self, run_id: str = "r1", description: str = CLICK) -> None:
        self.run_event(run_id, {"type": "tool_call", "step": 1, "tool": "click",
                                "description": description})

    def aim(self, run_id: str = "r1", target: dict | None = SPOT, **more: object) -> None:
        self.run_event(run_id, {"type": "action_target", "step": 1, "tool": "click",
                                "description": CLICK, "target": target, **more})

    def result(self, run_id: str = "r1") -> None:
        self.run_event(run_id, {"type": "tool_result", "step": 1, "tool": "click", "ok": True})


@pytest.fixture
def feed() -> Feed:
    return Feed()


def test_a_run_goes_thinking_working_thinking_done(feed: Feed) -> None:
    feed.run_started("r1", "background")
    feed.call()
    assert feed.sent[-1] == {
        "type": "companion", "seq": 2, "state": "working", "label": "Click 'Save' (button)",
        "target": None, "would": False, "mode": "background", "run_id": "r1"}
    feed.result()
    feed.run_ended("r1", "done")
    assert feed.states() == ["thinking", "working", "thinking", "done"]
    assert {e["mode"] for e in feed.sent} == {"background"}      # the run's, not the stored one


def test_action_target_carries_the_centre_and_size(feed: Feed) -> None:
    feed.run_started("r1", "drive")
    feed.call()
    feed.aim(target={**SPOT, "kind": "point"})
    assert feed.last("state", "label", "target", "would") == (
        "working", "Click 'Save' (button)", SPOT, False)
    feed.result()
    assert feed.last("state", "target") == ("thinking", None)
    feed.call(description="press return")      # the next step does not inherit the place
    assert feed.last("label", "target") == ("Press return", None)


@pytest.mark.parametrize("bad", [None, {}, "x", {"x": None, "y": 1}, {"x": float("nan"), "y": 1}])
def test_a_target_that_is_none_only_leaves_the_label(feed: Feed, bad: object) -> None:
    feed.run_started("r1", "drive")
    feed.call()
    feed.aim(target=bad)
    assert feed.last("state", "label", "target") == ("working", "Click 'Save' (button)", None)


def test_would_events_are_marked_and_labelled(feed: Feed) -> None:
    feed.run_started("r1", "dry_run")
    feed.run_event("r1", {"type": "would_action", "step": 1, "tool": "click_element",
                          "description": CLICK, "detail": "x", "would_ask": False})
    assert feed.last("state", "label", "target", "would") == (
        "working", "Would click 'Save' (button)", None, True)
    feed.aim(would=True)
    assert feed.last("state", "label", "target", "would", "mode") == (
        "working", "Would click 'Save' (button)", SPOT, True, "dry_run")


def test_waiting_opens_and_closes(feed: Feed) -> None:
    feed.run_started("r1", "drive")
    feed.waiting("r1", True, "Waiting for your OK")
    assert feed.last("state", "label", "run_id") == ("waiting", "Waiting for your OK", "r1")
    feed.waiting("r1", False)
    assert feed.last("state", "label") == ("thinking", "")
    feed.waiting("r1", True, "Waiting for your answer")
    feed.run_ended("r1", "stopped")
    before = list(feed.sent)
    feed.waiting("r1", False)
    assert feed.sent == before and feed.last("state") == ("idle",)


@pytest.mark.parametrize("run_id", [None, "replay"])
def test_a_confirmation_without_a_run_does_not_wait_for_ever(feed: Feed, run_id) -> None:  # noqa: ANN001
    """The direct replay of a skill asks too, and no run ends after it."""
    feed.waiting(run_id, True, "Waiting for your OK")
    feed.waiting(run_id, False)
    assert feed.states() == ["waiting", "idle"]
    feed.run_started("r1", "drive")
    feed.waiting(run_id, True, "Waiting for your OK")
    feed.waiting(run_id, False)
    assert feed.last("state", "run_id") == ("thinking", "r1")


def test_paused_notice_from_background(feed: Feed) -> None:
    feed.run_started("r1", "background")
    feed.call()
    feed.aim()
    for state, label in (("paused", "Waiting for you to pause"),
                         ("working", "Borrowing your pointer")):
        feed.run_event("r1", {"type": "companion_notice", "state": state, "label": label})
        assert feed.last("state", "label", "target", "would") == (state, label, SPOT, False)
    before = len(feed.sent)
    feed.run_event("r1", {"type": "companion_notice", "state": "dancing", "label": "x"})
    assert len(feed.sent) == before


def test_stopped_run_goes_idle_error_run_goes_error(feed: Feed) -> None:
    for run_id, status in (("a", "stopped"), ("b", "error"), ("c", "done")):
        feed.run_started(run_id, "drive")
        feed.run_ended(run_id, status)
        feed.run_ended(run_id, status)      # once
    assert feed.states() == ["thinking", "idle", "thinking", "error", "thinking", "done"]


def test_two_runs_last_event_wins_and_idle_only_when_both_ended(feed: Feed) -> None:
    feed.run_started("a", "drive")
    feed.run_started("b", "background")
    feed.call("a")
    assert feed.last("run_id", "mode") == ("a", "drive")
    feed.call("b")
    assert feed.last("run_id", "mode") == ("b", "background")
    feed.run_ended("a", "stopped")
    assert feed.last("state", "run_id") == ("working", "b")
    feed.run_ended("b", "stopped")
    assert feed.last("state", "run_id") == ("idle", "b")


def test_a_run_that_is_over_says_nothing_more(feed: Feed) -> None:
    """The tool of a stopped run can still be going in its thread."""
    feed.run_started("r1", "drive")
    feed.run_ended("r1", "stopped")
    before = list(feed.sent)
    feed.aim()
    feed.call()
    feed.run_event("r1", {"type": "companion_notice", "state": "paused", "label": "x"})
    feed.run_event("never", {"type": "tool_call", "description": "x"})
    feed.run_ended("never", "stopped")
    assert feed.sent == before


def test_instant_is_working_then_done(feed: Feed) -> None:
    feed.stored = "background"
    feed.instant("Scrolled down", {"x": 1, "y": 2})
    assert [(e["state"], e["label"], e["target"], e["mode"], e["run_id"]) for e in feed.sent] == [
        (state, "Scrolled down", {"x": 1, "y": 2, "w": 0, "h": 0}, "background", None)
        for state in ("working", "done")]
    feed.instant("Opened Safari")
    assert feed.states()[2:] == ["working", "done"] and feed.last("target") == (None,)


def test_pointing_uses_the_first_target(feed: Feed) -> None:
    feed.guide_pointing("g1", [{**SPOT, "kind": "point", "label": "Bluetooth"},
                               {**OTHER, "label": "no"}])
    assert feed.last("state", "label", "target", "would", "run_id") == (
        "working", "Bluetooth", SPOT, False, None)


def test_a_pointer_event_of_a_run_points_for_that_run(feed: Feed) -> None:
    feed.run_started("r1", "guide")
    feed.run_event("r1", {"type": "pointer", "targets": [{**SPOT, "label": "Save"}]})
    assert feed.last("state", "label", "target", "mode", "run_id") == (
        "working", "Save", SPOT, "guide", "r1")


# ---- pointing: a talk points once, a guide until it is over ---------------------------------

def test_a_talk_answer_points_once(feed: Feed) -> None:
    feed.talk_pointing([{**SPOT, "label": "Bluetooth"}, {**OTHER, "label": "no"}])
    assert [(e["state"], e["label"], e["target"], e["run_id"]) for e in feed.sent] == [
        ("working", "Bluetooth", SPOT, None), ("done", "Bluetooth", SPOT, None)]
    assert feed.snapshot()["state"] == "done"
    feed.talk_pointing([])
    assert len(feed.sent) == 2


def test_a_talk_during_a_run_is_over_with_it(feed: Feed) -> None:
    feed.run_started("r1", "drive")
    feed.call()
    feed.aim()
    feed.talk_pointing([{**OTHER, "label": "Bluetooth"}])
    assert feed.states()[-3:] == ["working", "done", "working"]
    assert feed.last("label", "target", "run_id") == ("Click 'Save' (button)", SPOT, "r1")
    feed.run_ended("r1", "done")
    assert feed.last("state", "run_id") == ("done", "r1")


def test_after_a_talk_the_guide_points_again(feed: Feed) -> None:
    feed.guide_pointing("g1", [{**SPOT, "label": "Save"}])
    feed.talk_pointing([{**OTHER, "label": "Bluetooth"}])
    feed.instant("Scrolled down")
    for sent in (feed.sent[3], feed.sent[-1]):
        assert (sent["state"], sent["label"], sent["target"]) == ("working", "Save", SPOT)
    assert len(feed.sent) == 7


def test_an_old_guide_does_not_end_or_replace_the_new_one(feed: Feed) -> None:
    feed.guide_pointing("old", [{**OTHER, "label": "Add"}])
    feed.guide_pointing("new", [{**SPOT, "label": "Save"}])
    before = list(feed.sent)
    feed.guide_pointing("old", [{**OTHER, "label": "Late"}])     # it was still looking for it
    feed.guide_ended("old")
    feed.guide_ended("old")
    assert feed.sent == before and feed.last("label") == ("Save",)
    feed.guide_ended("new")
    assert feed.last("state", "target") == ("idle", None)


def test_a_guide_step_without_a_target_ends_the_last_pointing(feed: Feed) -> None:
    feed.guide_pointing("g1", [])
    feed.guide_ended("g1")
    assert feed.sent == []
    feed.guide_pointing("g1", [{**SPOT, "label": "Save"}])
    feed.guide_pointing("g1", [])
    assert feed.states() == ["working", "idle"]
    feed.guide_ended("g1")
    assert len(feed.sent) == 2


def test_the_end_of_a_guide_leaves_a_run_alone(feed: Feed) -> None:
    feed.guide_pointing("g1", [{**SPOT, "label": "Save"}])
    feed.run_started("r1", "drive")
    feed.call()
    before = list(feed.sent)
    feed.guide_ended("g1")
    assert feed.sent == before


@pytest.mark.parametrize("status,states", [
    ("done", ["done", "working"]), ("error", ["error", "working"]), ("stopped", [])])
def test_a_guide_keeps_pointing_after_a_run(feed: Feed, status: str, states: list[str]) -> None:
    """The first step can come just before the run that started the guide is over."""
    feed.run_started("r1", "guide")
    feed.guide_pointing("g1", [{**SPOT, "label": "Save"}])
    feed.run_ended("r1", status)
    assert feed.states() == ["thinking", "working", *states]      # never idle
    assert feed.last("label", "target", "run_id") == ("Save", SPOT, None)


# ---- what shows when something is over ------------------------------------------------------

def test_a_run_that_ends_beside_another_gives_way_to_it(feed: Feed) -> None:
    feed.run_started("a", "background")
    feed.waiting("a", True, "Waiting for your OK")
    feed.run_started("b", "drive")
    feed.call("b")
    feed.aim("b")
    feed.run_ended("b", "done")
    assert feed.last("state", "label", "target", "mode", "run_id") == (
        "waiting", "Waiting for your OK", None, "background", "a")
    feed.waiting("a", False)
    feed.run_ended("a", "done")
    assert feed.states()[-2:] == ["thinking", "done"]


def test_the_other_run_comes_back_where_it_was(feed: Feed) -> None:
    feed.run_started("a", "dry_run")
    feed.run_event("a", {"type": "would_action", "description": CLICK})
    feed.aim("a", would=True)
    shown = feed.last("state", "label", "target", "would", "mode", "run_id")
    feed.run_started("b", "drive")
    feed.run_ended("b", "error")
    assert feed.last("state", "label", "target", "would", "mode", "run_id") == shown


@pytest.mark.parametrize("first,second", [("a", "b"), ("b", "a"), (None, "a"), ("a", None)])
def test_the_other_open_confirmation_still_waits(feed: Feed, first, second) -> None:  # noqa: ANN001
    feed.run_started("a", "drive")
    feed.run_started("b", "drive")
    for run_id in ("a", "b", None):
        if run_id in (first, second):
            feed.waiting(run_id, True, f"OK for {run_id}")
    feed.waiting(first, False)
    assert feed.last("state", "label", "run_id") == ("waiting", f"OK for {second}", second)
    feed.waiting(second, False)
    assert feed.last("state") == ("thinking",)


def test_two_questions_of_one_run(feed: Feed) -> None:
    feed.run_started("a", "drive")
    feed.waiting("a", True, "one")
    feed.waiting("a", True, "two")
    feed.waiting("a", False)
    assert feed.last("state") == ("waiting",)
    feed.waiting("a", False)
    assert feed.last("state") == ("thinking",)


def test_a_wait_stays_while_its_run_says_something(feed: Feed) -> None:
    feed.run_started("a", "drive")
    feed.waiting("a", True, "Waiting for your OK")
    feed.result("a")
    assert feed.last("state") == ("waiting",)


def test_after_a_one_off_an_open_confirmation_shows_again(feed: Feed) -> None:
    feed.run_started("a", "drive")
    feed.waiting("a", True, "Waiting for your OK")
    feed.talk_pointing([{**SPOT, "label": "Bluetooth"}])
    assert feed.states()[-3:] == ["working", "done", "waiting"]
    assert feed.last("label", "run_id") == ("Waiting for your OK", "a")


def test_nothing_is_sent_twice_when_something_unseen_ends(feed: Feed) -> None:
    feed.run_started("a", "drive")
    feed.run_started("b", "drive")
    feed.call("b")
    before = list(feed.sent)
    feed.run_ended("a", "done")
    assert feed.sent == before


def test_seq_rises_by_one_and_snapshot_is_the_last_event(feed: Feed) -> None:
    assert feed.snapshot() == IDLE
    feed.stored = "guide"
    assert feed.snapshot() == {**IDLE, "mode": "guide"}
    feed.run_started("r1", "drive")
    feed.call()
    feed.aim()
    feed.run_ended("r1", "done")
    assert [e["seq"] for e in feed.sent] == [1, 2, 3, 4]
    assert feed.snapshot() == feed.sent[-1]


def test_label_for() -> None:
    assert label_for("click 'Save'") == "Click 'Save'"
    assert label_for("click 'Save'", would=True) == "Would click 'Save'"
    assert label_for("type 12 chars") == "Type 12 chars"
    assert label_for("Finder → ~/Downloads", would=True) == "Would Finder → ~/Downloads"
    assert label_for("") == "" == label_for("", would=True)


# ---- telling it -----------------------------------------------------------------------------

@pytest.fixture
def shared(monkeypatch: pytest.MonkeyPatch) -> Feed:
    fake = Feed()
    monkeypatch.setattr(companion, "_feed", fake)
    monkeypatch.setattr(companion, "_loop", None)
    return fake


def test_a_feed_that_fails_does_not_fail_its_caller(shared: Feed, monkeypatch) -> None:  # noqa: ANN001
    def broken(_event: dict) -> None:
        raise RuntimeError("no loop")

    monkeypatch.setattr(shared, "_send", broken)

    async def scenario() -> None:
        companion.tell(lambda f: f.instant("x"))
        companion.tell(lambda f: f.no_such_method())
    asyncio.run(scenario())
    companion.tell(lambda f: f.instant("x"))       # no loop at all: dropped


def test_what_a_tool_said_comes_before_what_the_loop_says_after_it(shared: Feed) -> None:
    """The result of a quick tool can be there before the loop got to what its thread said."""
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        thread = threading.Thread(target=lambda: companion.tell(lambda f: f.instant("tool"), loop))
        thread.start()
        thread.join()
        companion.tell(lambda f: f.instant("loop"))
        assert [e["label"] for e in shared.sent] == ["tool", "tool", "loop", "loop"]
        await asyncio.sleep(0)
        assert len(shared.sent) == 4        # and once
    asyncio.run(scenario())


def test_other_threads_hop_to_the_loop_in_order(shared: Feed) -> None:
    async def scenario() -> list[int]:
        companion.set_loop(asyncio.get_running_loop())
        threads: list[int] = []

        def use(f: CompanionFeed, label: str) -> None:
            threads.append(threading.get_ident())
            f.instant(label)

        def other() -> None:
            companion.tell(lambda f: use(f, "one"))
            companion.tell(lambda f: use(f, "two"))
            assert shared.sent == []        # nothing ran here

        thread = threading.Thread(target=other)
        thread.start()
        thread.join()
        await asyncio.sleep(0)
        companion.tell(lambda f: use(f, "three"))       # on the loop: at once
        return threads
    assert set(asyncio.run(scenario())) == {threading.get_ident()}
    assert [e["label"] for e in shared.sent if e["state"] == "done"] == ["one", "two", "three"]
    companion.tell(lambda f: f.instant("late"))     # that loop is closed
    assert len(shared.sent) == 6
