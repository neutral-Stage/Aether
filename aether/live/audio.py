"""PCM16 / WAV helpers and clause splitting for Live mode."""
from __future__ import annotations

import io
import re
import wave

import numpy as np

SAMPLE_RATE = 24_000  # the rate of all audio on the Live wire

_CLAUSE_END = re.compile(r"[.!?;:,](?=\s)")
_LONG_CLAUSE = 60  # a comma splits only a clause longer than this


def rms(pcm16: bytes) -> float:
    """Loudness of mono PCM16, from 0 (silence) to 1 (full scale)."""
    samples = np.frombuffer(pcm16, dtype="<i2", count=len(pcm16) // 2)
    if not samples.size:
        return 0.0
    return float(np.sqrt(np.mean(np.square(samples / 32768.0))))


def pcm_to_wav(pcm16: bytes, rate: int) -> bytes:
    """Wrap mono PCM16 in a WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(pcm16)
    return buf.getvalue()


def wav_to_pcm24k(wav: bytes) -> bytes:
    """A 16-bit WAV as mono PCM16 at 24 kHz."""
    with wave.open(io.BytesIO(wav), "rb") as wf:
        channels, width, rate = wf.getnchannels(), wf.getsampwidth(), wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError(f"expected 16-bit WAV, got {width * 8}-bit")
    samples = np.frombuffer(frames, dtype="<i2", count=len(frames) // (2 * channels) * channels)
    mono = samples.reshape(-1, channels).mean(axis=1)
    if rate != SAMPLE_RATE and mono.size:
        count = round(mono.size * SAMPLE_RATE / rate)
        mono = np.interp(np.arange(count) * rate / SAMPLE_RATE, np.arange(mono.size), mono)
    return np.rint(mono).astype("<i2").tobytes()


class ClauseSplitter:
    """Cuts streamed reply text into clauses that can be spoken one at a time."""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, text: str) -> list[str]:
        """Add text and return the clauses it completed."""
        self._pending += text
        clauses: list[str] = []
        start = 0
        for match in _CLAUSE_END.finditer(self._pending):
            clause = self._pending[start:match.end()].strip()
            if match.group() == "," and len(clause) <= _LONG_CLAUSE:
                continue
            clauses.append(clause)
            start = match.end()
        self._pending = self._pending[start:]
        return clauses

    def flush(self) -> str | None:
        """Return what is left once the reply is over, if anything."""
        rest, self._pending = self._pending.strip(), ""
        return rest or None
