"""The frames Live shares: captured, gated, and compared with the last one sent."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from ..screen_memory.privacy import WindowState
from .screen_gate import changed, frame_allowed, signature

log = logging.getLogger(__name__)


class ScreenSource:
    """Both ways to get a frame return ``(png path, note)``. The note says why a frame was
    withheld. Without a frame or a note there was nothing (new) to share."""

    def __init__(self, capture_screen: Callable[[], Awaitable[str | None]],
                 front_window: Callable[[], Awaitable[WindowState]]) -> None:
        self._capture_screen = capture_screen
        self._front_window = front_window
        self._sent: bytes | None = None        # signature of the last frame the brain got
        self._offered: bytes | None = None     # the same for the last one `for_turn` gave

    async def for_turn(self) -> tuple[str | None, str]:
        """The frame to attach to a turn, if the brain does not have it yet.

        Call ``mark_sent`` once it is attached: a turn may still turn out to need no reply.
        """
        png, seen, note = await self._shoot()
        if png and not changed(self._sent, seen):
            return None, ""
        self._offered = seen
        return png, note

    def mark_sent(self) -> None:
        """The brain got the frame `for_turn` last returned."""
        self._sent = self._offered

    async def for_tool(self) -> tuple[str | None, str]:
        """The frame for `look_at_screen`: the user asked, so it need not have changed."""
        png, seen, note = await self._shoot()
        if png:
            self._sent = seen
        return png, note

    async def _shoot(self) -> tuple[str | None, bytes, str]:
        """(png path, signature, note). The front window has to be fine to share, and the
        same one, before and after the capture, or the frame could show something else than
        what was checked."""
        before, blocked = await self._check_window()
        if blocked:
            return _withheld(blocked)
        png = await self._capture_screen()
        if not png:
            return None, b"", ""
        after, blocked = await self._check_window()
        if blocked or not _same_window(before, after):
            return _withheld(blocked or "the window changed")
        try:
            return png, await asyncio.to_thread(signature, png), ""
        except Exception as exc:  # noqa: BLE001
            log.warning("Unreadable screen capture: %s", exc)
            return None, b"", ""

    async def _check_window(self) -> tuple[WindowState, str]:
        """The window in front and why it must not be shared ("" when it may be)."""
        try:
            window = await self._front_window()
        except Exception as exc:  # noqa: BLE001
            log.debug("Front window unknown: %s", exc)
            window = WindowState(None, None, None)
        allowed, reason = await asyncio.to_thread(frame_allowed, window)
        return window, "" if allowed else reason


def _withheld(reason: str) -> tuple[None, bytes, str]:
    return None, b"", f"The screen was not shared: {reason}."


def _same_window(a: WindowState, b: WindowState) -> bool:
    if (a.bundle_id, a.pid) != (b.bundle_id, b.pid):
        return False
    if a.window_id >= 0 and b.window_id >= 0:
        return a.window_id == b.window_id     # its title may change by itself
    return a.window_title == b.window_title
