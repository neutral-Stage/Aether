"""Which frames Live gets to share: the gate around the capture and the change check."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from PIL import Image

from aether.live.screen_source import ScreenSource
from aether.screen_memory.privacy import WindowState

NOTES = WindowState("Notes", "com.apple.Notes", "Trip", pid=1, window_id=5)
UNNUMBERED = replace(NOTES, window_id=-1)
PASSWORDS = WindowState("1Password", "com.1password.1password", "Vault", pid=2, window_id=6)
CHANGED = "The screen was not shared: the window changed."


class Mac:
    """A fake screen: what a capture gives, and the front window at each probe."""

    def __init__(self, png: str | None, *windows: WindowState | Exception) -> None:
        self.png = png
        self.windows = list(windows) or [NOTES]
        self.captures = 0
        self.source = ScreenSource(self._capture, self._front)

    async def _capture(self) -> str | None:
        self.captures += 1
        return self.png

    async def _front(self) -> WindowState:
        window = self.windows.pop(0) if len(self.windows) > 1 else self.windows[0]
        if isinstance(window, Exception):
            raise window
        return window


def picture(path, gray: int = 0) -> str:
    Image.new("L", (64, 64), gray).save(path)
    return str(path)


def both(png: str | None, *windows) -> tuple[str | None, str]:
    """What a turn gets, after checking that look_at_screen gets the same."""
    turn = asyncio.run(Mac(png, *windows).source.for_turn())
    assert asyncio.run(Mac(png, *windows).source.for_tool()) == turn
    return turn


def test_allowed_window_is_shared(tmp_path) -> None:
    png = picture(tmp_path / "a.png")
    assert both(png) == (png, "")


def test_blocked_window_is_not_even_captured(tmp_path) -> None:
    mac = Mac(picture(tmp_path / "a.png"), PASSWORDS)
    withheld = (None, "The screen was not shared: password manager.")
    assert asyncio.run(mac.source.for_turn()) == withheld
    assert asyncio.run(mac.source.for_tool()) == withheld
    assert mac.captures == 0


@pytest.mark.parametrize(("second", "note"), [
    (PASSWORDS, "The screen was not shared: password manager."),
    (replace(NOTES, bundle_id="com.apple.mail"), CHANGED),
    (replace(NOTES, pid=7), CHANGED),
    (replace(NOTES, window_id=7), CHANGED),
    (RuntimeError("no accessibility"), CHANGED),
    # The same window, now on a page that must not be shared.
    (replace(NOTES, window_title="Sign in - Example Bank"),
     "The screen was not shared: sensitive page."),
])
def test_window_that_changes_during_the_capture_withholds_the_frame(tmp_path, second, note) -> None:
    assert both(picture(tmp_path / "a.png"), NOTES, second) == (None, note)


def test_title_may_change_in_the_same_window(tmp_path) -> None:
    png = picture(tmp_path / "a.png")
    assert both(png, NOTES, replace(NOTES, window_title="Trip (2)")) == (png, "")


@pytest.mark.parametrize(("first", "second"), [
    (UNNUMBERED, UNNUMBERED), (UNNUMBERED, NOTES), (NOTES, UNNUMBERED)])
def test_title_tells_windows_apart_without_a_number(tmp_path, first, second) -> None:
    png = picture(tmp_path / "a.png")
    assert both(png, first, second) == (png, "")
    assert both(png, first, replace(second, window_title="Packing")) == (None, CHANGED)


def test_unreadable_front_window_is_an_unknown_window(tmp_path) -> None:
    png = picture(tmp_path / "a.png")
    assert both(png, RuntimeError("no accessibility")) == (png, "")


def test_missing_or_unreadable_capture_is_no_frame_and_no_note(tmp_path) -> None:
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"not a picture")
    assert both(None) == (None, "")
    assert both(str(broken)) == (None, "")


def test_turn_frame_is_skipped_only_when_the_same_one_was_sent(tmp_path) -> None:
    async def scenario() -> None:
        mac = Mac(picture(tmp_path / "a.png"))
        assert await mac.source.for_turn() == (mac.png, "")
        assert await mac.source.for_turn() == (mac.png, "")     # it was never sent
        mac.source.mark_sent()
        assert await mac.source.for_turn() == (None, "")
        assert await mac.source.for_tool() == (mac.png, "")     # asked for: no change check
        mac.png = picture(tmp_path / "b.png", 200)
        assert await mac.source.for_turn() == (mac.png, "")
    asyncio.run(scenario())


def test_frame_for_the_tool_counts_as_sent(tmp_path) -> None:
    async def scenario() -> None:
        mac = Mac(picture(tmp_path / "a.png"))
        await mac.source.for_tool()
        assert await mac.source.for_turn() == (None, "")
    asyncio.run(scenario())
