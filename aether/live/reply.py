"""Where Aether's reply stands. No I/O: the session acts on what this says."""
from __future__ import annotations

from collections.abc import Callable

from .audio import SAMPLE_RATE


class ReplyTracker:
    """Whether a reply is open, and which reply audio may still be played.

    The two are separate. A reply the user *cut* is over, and whatever the brain still sends
    of it is ignored until the next request. A reply that was only *silenced* stays open: what
    was playing is dropped, but it may go on with new audio.
    """

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self.phase: str | None = None     # None (no reply open) | "thinking" | "speaking"
        self.number = 0                   # tells replies apart
        self.unanswered = False           # a turn lost its reply before any of it was heard
        self.playing_until = 0.0          # when the app runs out of reply audio
        self._progress_at = 0.0           # the last sign that the reply is being worked on
        self._heard = False               # some of the open reply was played
        self._muted = False               # after a cut, until the next request
        self._item_id: str | None = None        # the audio last let through
        self._dropped: set[str] = set()         # items to drop the rest of
        self._silenced: set[str] = set()        # those whose reply went on

    def expect(self) -> int:
        """A reply is about to be asked for. Returns its number."""
        if self.phase != "thinking":
            self.phase = "thinking"
            self.number += 1
            self._heard = False
            self.progress()
        return self.number

    def requested(self) -> None:
        """The brain is being asked: what it sends from here on belongs to this reply."""
        self._muted = False
        self.unanswered = False
        self.progress()

    def progress(self) -> None:
        """The brain was asked for the reply, or did something for it."""
        self._progress_at = self._clock()

    def silent_for(self) -> float:
        """Seconds without progress, and with nothing playing."""
        return self._clock() - max(self._progress_at, self.playing_until)

    def audio(self, pcm16: bytes, item_id: str) -> bool:
        """Reply audio arrived. Whether to play it."""
        if self._muted:
            self._dropped.add(item_id)
        if item_id in self._dropped:
            return False
        self.phase = "speaking"
        self.progress()
        self._heard = True
        self._item_id = item_id
        seconds = len(pcm16) / (2 * SAMPLE_RATE)
        self.playing_until = max(self.playing_until, self._clock()) + seconds
        return True

    def done(self) -> bool:
        """The brain finished a reply. False when it was one that had been cut."""
        if self._muted:
            return False
        self.phase = None
        return True

    def close(self) -> None:
        """No reply is coming after all."""
        self.phase = None

    def cut(self) -> tuple[bool, bool]:
        """End the reply here. Returns (it was still to be heard, some is playing now)."""
        pending, audible = self.phase == "thinking", self._audible
        if pending and not self._heard:
            self.unanswered = True
        if pending or audible:
            self._muted = True
        if audible:
            self._drop_playing()
        self.phase = None
        return pending, audible

    def silence(self) -> bool:
        """Drop what is playing but leave the reply open. False when nothing is playing."""
        if not self._audible:
            return False
        if self._item_id is not None:
            self._silenced.add(self._item_id)
        self._drop_playing()
        if self.phase == "speaking":
            self.phase = "thinking"
        return True

    def ends_at(self, item_id: str | None) -> bool:
        """Whether the app's report of where it stopped playing means the brain has to cut a
        reply: not for one that goes on, nor, without an item, once another reply is open."""
        return self.phase is None if item_id is None else item_id not in self._silenced

    @property
    def _audible(self) -> bool:
        # Audio arrives faster than it plays, so a reply can still be playing after it is done.
        return self.phase == "speaking" or self._clock() < self.playing_until

    def _drop_playing(self) -> None:
        if self._item_id is not None:
            self._dropped.add(self._item_id)
        self.playing_until = 0.0
