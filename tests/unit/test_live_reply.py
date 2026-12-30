"""ReplyTracker: open replies and cut audio are separate things."""
from __future__ import annotations

from aether.live.reply import ReplyTracker

SECOND = bytes(48_000)


class Clock:
    now = 100.0

    def __call__(self) -> float:
        return self.now


def asked() -> tuple[ReplyTracker, Clock]:
    clock = Clock()
    reply = ReplyTracker(clock)
    reply.expect()
    reply.requested()
    return reply, clock


def test_a_reply_from_request_to_end() -> None:
    reply, _ = asked()
    assert reply.phase == "thinking"
    assert reply.audio(SECOND, "i1") and reply.phase == "speaking"
    assert reply.playing_until == 101.0
    assert reply.audio(SECOND, "i1") and reply.playing_until == 102.0
    assert reply.done() and reply.phase is None


def test_cut_closes_the_reply_and_mutes_it_until_the_next_request() -> None:
    reply, _ = asked()
    reply.audio(SECOND, "i1")
    assert reply.cut() == (False, True)
    assert reply.phase is None and reply.playing_until == 0
    assert not reply.audio(SECOND, "i2") and not reply.done()
    reply.expect()
    assert not reply.audio(SECOND, "i3") and not reply.done() and reply.phase == "thinking"
    reply.requested()
    assert not any(reply.audio(SECOND, item) for item in ("i1", "i2", "i3"))
    assert reply.audio(SECOND, "i4")


def test_cut_tells_pending_and_audible_apart() -> None:
    reply, clock = asked()
    assert reply.cut() == (True, False) and reply.unanswered
    assert reply.cut() == (False, False)
    reply, clock = asked()
    reply.audio(SECOND, "i1")
    reply.done()
    clock.now += 0.5
    assert reply.cut() == (False, True) and not reply.unanswered
    reply, clock = asked()
    reply.audio(SECOND, "i1")
    reply.done()
    clock.now += 2
    assert reply.cut() == (False, False)


def test_silence_keeps_the_reply_open() -> None:
    reply, _ = asked()
    assert not reply.silence()
    reply.audio(SECOND, "i1")
    assert reply.silence() and reply.phase == "thinking"
    assert not reply.audio(SECOND, "i1") and reply.audio(SECOND, "i2")
    assert reply.done()


def test_cut_after_silence_is_not_unanswered() -> None:
    reply, _ = asked()
    reply.audio(SECOND, "i1")
    reply.silence()
    assert reply.cut() == (True, False) and not reply.unanswered


def test_number_changes_with_each_reply() -> None:
    reply, _ = asked()
    first = reply.number
    assert reply.expect() == first     # still the same one
    reply.done()
    assert reply.expect() != first
