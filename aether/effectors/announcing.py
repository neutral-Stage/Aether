"""Saying where an action is about to happen, for the companion on screen.

The hook is ``announce`` of a run's context (``tools.registry.AgentContext``). This stands below
the tools so that effectors, which can know the place better than their caller, use it too.
"""
from __future__ import annotations

import contextlib
from typing import Any


def announce(ctx: Any, x: float | None = None, y: float | None = None,
             w: float = 0.0, h: float = 0.0) -> None:
    """Say where a handler is about to act: ``x``, ``y`` is the centre, in global screen points.
    For right before the action (before a borrow), with what the handler knows anyway. Does
    nothing on a context without the hook, and never raises or waits."""
    with contextlib.suppress(Exception):
        hook = getattr(ctx, "announce", None)
        if hook is not None:
            hook(None if x is None or y is None else {
                "x": float(x), "y": float(y), "w": float(w), "h": float(h)})


def element_frame(elements: list | None, index: Any) -> tuple[float, float, float, float] | None:
    """(centre x, centre y, w, h) of the element with this index, as ``announce`` takes it."""
    for el in elements or []:
        if el.get("idx") == int(index):
            return (el["x"] + el["w"] / 2.0, el["y"] + el["h"] / 2.0, el["w"], el["h"])
    return None


def pressable_elements(ctx: Any) -> list:
    """The elements that an index means when it is pressed (``ax_actions.press_element``): those
    of the latest read, which can be newer than ``ctx.elements``."""
    return getattr(getattr(ctx, "world", None), "elements", None) \
        or getattr(ctx, "elements", None) or []


def announce_element(ctx: Any, elements: list | None, index: Any) -> None:
    """``announce`` for one of ``elements``. Nothing when it is not among them."""
    with contextlib.suppress(Exception):
        frame = element_frame(elements, index)
        if frame is not None:
            announce(ctx, *frame)
