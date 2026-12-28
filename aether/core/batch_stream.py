"""The argument text of a ``batch_actions`` call, read while it streams.

``leading_items`` is the one rule for what a batch runs: its well-formed leading
items, at most ``MAX_BATCH``. ``BatchItems`` finds the same items in text that is still
arriving, so an item that starts early is always one the finished call would run.
"""
from __future__ import annotations

import json
from enum import Enum, auto
from typing import Any

BATCH_TOOL = "batch_actions"
MAX_BATCH = 5

_SPACE = " \t\n\r"
_NOTHING_TO_RUN = ("The batch was malformed and did not run: actions must be a non-empty "
                   "list of {tool, args} objects.")
_MALFORMED_REST = "The rest of the batch was malformed and did not run."


def is_well_formed(item: Any) -> bool:
    """A JSON object with a string ``tool`` and, when present, an object ``args``."""
    return (isinstance(item, dict) and isinstance(item.get("tool"), str)
            and isinstance(item.get("args", {}), dict))


class _At(Enum):
    """What the reader expects next."""

    OBJECT = auto()        # the opening brace
    FIRST_KEY = auto()     # a key, or the end of an empty object
    KEY = auto()
    COLON = auto()
    VALUE = auto()
    AFTER_VALUE = auto()
    FIRST_ITEM = auto()    # an item, or the end of an empty array
    ITEM = auto()
    AFTER_ITEM = auto()
    END = auto()


class BatchItems:
    """Feed the argument JSON of a batch_actions call as it streams.

    ``feed`` returns the well-formed leading items of the top-level ``actions`` array as
    each one closes. The first item that is not well-formed ends the list for good. When
    ``actions`` is written twice, the first one counts.
    """

    def __init__(self) -> None:
        self.count = 0             # array elements that closed, well-formed or not
        self.array_closed = False  # the whole array was read
        self._broken = False
        self._malformed = False
        self._at = _At.OBJECT
        self._key: Any = None
        self._array_seen = False
        # The value being read: its text so far, nesting depth and string state.
        self._value: list[str] = []
        self._depth = 0
        self._in_string = False
        self._escaped = False

    @property
    def broken(self) -> bool:
        """The text can no longer be valid JSON. A mistake inside a nested value shows
        when that value ends."""
        return self._broken

    def feed(self, chunk: str) -> list[dict]:
        """The items completed by ``chunk``, in order."""
        items: list[dict] = []
        for ch in chunk:
            if self._broken:
                break
            if self._value:
                if not self._scalar_ends_before(ch):
                    if self._extend_value(ch):
                        self._finish_value(items)
                    continue
                self._finish_value(items)
                if self._broken:
                    break
            if ch not in _SPACE:
                self._step(ch)
        return items

    # ---- one value -------------------------------------------------------------------

    def _scalar_ends_before(self, ch: str) -> bool:
        """Numbers, true, false and null have no closing character of their own."""
        return self._value[0] not in '"{[' and (ch in _SPACE or ch in ",]}")

    def _extend_value(self, ch: str) -> bool:
        """Add one character to the current value; True when it closed the value."""
        self._value.append(ch)
        if self._in_string:
            if self._escaped:
                self._escaped = False
            elif ch == "\\":
                self._escaped = True
            elif ch == '"':
                self._in_string = False
                return self._depth == 0
            return False
        if ch == '"':
            self._in_string = True
        elif ch in "{[":
            self._depth += 1
        elif ch in "}]":
            self._depth -= 1
            return self._depth == 0
        return False

    def _finish_value(self, items: list[dict]) -> None:
        text = "".join(self._value)
        self._value = []
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            self._broken = True
            return
        if self._at in (_At.FIRST_KEY, _At.KEY):
            self._key = value
            self._at = _At.COLON
        elif self._at is _At.VALUE:
            self._at = _At.AFTER_VALUE
        else:
            self._at = _At.AFTER_ITEM
            self.count += 1
            self._malformed = self._malformed or not is_well_formed(value)
            if not self._malformed:
                items.append(value)

    # ---- between values --------------------------------------------------------------

    def _step(self, ch: str) -> None:
        at = self._at
        if at is _At.OBJECT and ch == "{":
            self._at = _At.FIRST_KEY
        elif at in (_At.FIRST_KEY, _At.AFTER_VALUE) and ch == "}":
            self._at = _At.END
        elif at is _At.AFTER_VALUE and ch == ",":
            self._at = _At.KEY
        elif at is _At.COLON and ch == ":":
            self._at = _At.VALUE
        elif at in (_At.FIRST_ITEM, _At.AFTER_ITEM) and ch == "]":
            self.array_closed = True
            self._at = _At.AFTER_VALUE
        elif at is _At.AFTER_ITEM and ch == ",":
            self._at = _At.ITEM
        elif at is _At.VALUE and self._key == "actions" and not self._array_seen:
            self._array_seen = True
            if ch == "[":
                self._at = _At.FIRST_ITEM
            else:
                self._start_value(ch)
        elif at in (_At.FIRST_KEY, _At.KEY) and ch == '"':
            self._start_value(ch)
        elif at in (_At.VALUE, _At.FIRST_ITEM, _At.ITEM):
            self._start_value(ch)
        else:
            self._broken = True

    def _start_value(self, ch: str) -> None:
        if ch in ",:]}":
            self._broken = True
            return
        self._depth = 0
        self._extend_value(ch)


def leading_items(arguments: str | dict, limit: int = MAX_BATCH) -> tuple[list[dict], str]:
    """What a batch runs: (its well-formed leading items, at most ``limit``; a note for the
    model about what does not run, "" when everything does)."""
    if isinstance(arguments, dict):
        actions = arguments.get("actions")
        actions = actions if isinstance(actions, list) else []
        total, whole = len(actions), True
        items = []
        for item in actions:
            if not is_well_formed(item):
                break
            items.append(item)
    else:
        reader = BatchItems()
        items = reader.feed(arguments)
        total, whole = reader.count, reader.array_closed
    if not items:
        return [], _NOTHING_TO_RUN
    if whole and total > limit and len(items) >= limit:
        rest = total - limit
        what = "action was" if rest == 1 else "actions were"
        return items[:limit], f"{rest} more {what} not run (at most {limit} per batch)."
    if not whole or len(items) < total:
        return items[:limit], _MALFORMED_REST
    return items, ""
