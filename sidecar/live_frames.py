"""The screenshots of a Live session, as files."""
from __future__ import annotations

import threading
from pathlib import Path

from aether.perception import screen

FRAME_MAX_EDGE = 1568     # pixels, of the screenshots the model gets
_KEPT_FRAMES = 3          # files that may still be about to be read


class Frames:
    """Takes a session's screenshots, and leaves none of them behind."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paths: list[str] = []
        self._closed = False

    def capture(self) -> str | None:
        full = screen.try_capture_to_file()
        if not full:
            return None
        png = screen.resized_copy(full, FRAME_MAX_EDGE)
        if png != full:
            Path(full).unlink(missing_ok=True)
        with self._lock:
            self._paths.append(png)
            self._drop(0 if self._closed else _KEPT_FRAMES)
            return None if self._closed else png

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._drop(0)

    def _drop(self, keep: int) -> None:
        while len(self._paths) > keep:
            Path(self._paths.pop(0)).unlink(missing_ok=True)
