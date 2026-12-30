"""Energy-based speech endpointer over mono PCM16."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .audio import SAMPLE_RATE, rms

_FRAME_MS = 20
# Quiet longer than this before speech_start means the sound so far was a click
# or a knock, so scattered noises never add up to an utterance.
_ONSET_GAP_MS = 200


@dataclass(frozen=True)
class VadEvent:
    kind: str  # "speech_start" or "speech_end"
    audio: bytes = b""  # the whole utterance, on speech_end


class Endpointer:
    """Finds where each utterance starts and ends in a stream of audio."""

    def __init__(self, sample_rate: int = SAMPLE_RATE, threshold: float = 0.02,
                 end_of_speech_ms: int = 700, min_speech_ms: int = 200,
                 preroll_ms: int = 300, max_utterance_ms: int = 30_000) -> None:
        self.threshold = threshold
        self.end_of_speech_ms = end_of_speech_ms
        self.min_speech_ms = min_speech_ms
        self.max_utterance_ms = max_utterance_ms
        self._frame_bytes = sample_rate * _FRAME_MS // 1000 * 2
        self._preroll: deque[bytes] = deque(maxlen=preroll_ms // _FRAME_MS)
        self.reset()

    def reset(self) -> None:
        """Forget everything heard so far."""
        self._partial = b""
        self._preroll.clear()
        self._idle()

    def feed(self, pcm16: bytes) -> list[VadEvent]:
        """Take the next audio, of any length, and return what it completed."""
        data = self._partial + pcm16
        whole = len(data) - len(data) % self._frame_bytes
        self._partial = data[whole:]
        events: list[VadEvent] = []
        for i in range(0, whole, self._frame_bytes):
            self._frame(data[i:i + self._frame_bytes], events)
        return events

    def _idle(self) -> None:
        self._utterance: list[bytes] = []  # empty while no sound is being tracked
        self._started = False
        self._speech_ms = 0
        self._quiet_ms = 0

    def _frame(self, frame: bytes, events: list[VadEvent]) -> None:
        speech = rms(frame) >= self.threshold
        if not self._utterance:
            if not speech:
                self._preroll.append(frame)
                return
            self._utterance = list(self._preroll)
            self._preroll.clear()
        self._utterance.append(frame)
        if speech:
            self._speech_ms += _FRAME_MS
            self._quiet_ms = 0
        else:
            self._quiet_ms += _FRAME_MS

        if not self._started:
            if self._speech_ms >= self.min_speech_ms:
                self._started = True
                events.append(VadEvent("speech_start"))
            elif self._quiet_ms > _ONSET_GAP_MS:
                self._preroll.extend(self._utterance)
                self._idle()
                return

        if self._started and (self._quiet_ms >= self.end_of_speech_ms
                              or len(self._utterance) * _FRAME_MS >= self.max_utterance_ms):
            events.append(VadEvent("speech_end", b"".join(self._utterance)))
            self._idle()
