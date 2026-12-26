"""Which frames Live may attach by itself, and whether the screen changed.

Only automatic frames pass through here. Screen memory's per-app lists are not
consulted: the user turned Live on to share the screen.
"""
from __future__ import annotations

from collections.abc import Callable

from PIL import Image

from ..screen_memory.browsers import check_private, family
from ..screen_memory.privacy import (
    _PRIVATE_WINDOW,
    _SENSITIVE_TITLE,
    PASSWORD_MANAGERS,
    WindowState,
)

_SIDE = 32


def frame_allowed(state: WindowState, *,
                  check: Callable[..., tuple[bool | None, str]] = check_private,
                  ) -> tuple[bool, str]:
    """(allowed?, reason) for sharing the window in front.

    Unlike screen memory this fails open: a window that cannot be read, or
    whose private mode cannot be told, is still the user's screen.
    """
    if state.secure_focus:
        return False, "password field"
    if state.bundle_id in PASSWORD_MANAGERS:
        return False, "password manager"
    title = state.window_title or ""
    if _PRIVATE_WINDOW.search(title):
        return False, "private window"
    if _SENSITIVE_TITLE.search(title):
        return False, "sensitive page"
    if family(state.bundle_id) is not None:
        try:
            private, _ = check(state, {state.bundle_id})
        except Exception:  # could not tell
            private = None
        if private is True:
            return False, "private window"
    return True, "ok"


def signature(png_path: str) -> bytes:
    """A 32x32 grayscale thumbnail of the image, kept in memory."""
    with Image.open(png_path) as image:
        return image.convert("L").resize((_SIDE, _SIDE)).tobytes()


def changed(a: bytes | None, b: bytes, threshold: float = 6.0) -> bool:
    """Whether signature ``b`` differs from ``a``, the last one sent (None: none yet)."""
    if a is None:
        return True
    return sum(abs(x - y) for x, y in zip(a, b, strict=True)) / len(b) > threshold
