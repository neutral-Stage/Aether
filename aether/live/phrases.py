"""Whole-utterance matching for spoken yes, no, stop and end.

A phrase counts only when it is everything that was said, apart from a few
polite fillers at either end. Nothing matches on a substring or a prefix, so
speech that merely contains "yes" can never approve anything.
"""
from __future__ import annotations

_YES = frozenset({
    "yes", "yeah", "yep", "yup", "go ahead", "do it", "send it", "confirm",
    "yes go ahead", "yes do it", "yes send it",
})
_NO = frozenset({"no", "nope", "don't", "cancel", "don't do it", "don't send it"})
_STOP = frozenset({"stop", "stop it", "stop that", "cancel that"})
_END = frozenset({"that's all", "that is all", "goodbye", "good bye", "stop listening"})

# Word tuples, so a filler never matches part of a word.
_LEADING = tuple(tuple(f.split()) for f in (
    "hey aether", "thank you", "ok", "okay", "um", "uh", "aether", "please", "thanks",
))
_TRAILING = tuple(tuple(f.split()) for f in ("thank you", "please", "thanks", "aether"))


def normalize(text: str) -> str:
    """Lowercase, keeping only letters, digits, apostrophes and single spaces."""
    lowered = text.lower().replace("\u2019", "'")  # STT often writes a curly apostrophe
    kept = "".join(c for c in lowered if c.isalnum() or c == "'" or c.isspace())
    return " ".join(kept.split())


def _core(text: str) -> str:
    """The normalized utterance without its leading and trailing fillers."""
    words = tuple(normalize(text).split())
    while filler := next((f for f in _LEADING if words[:len(f)] == f), None):
        words = words[len(filler):]
    while filler := next((f for f in _TRAILING if words[-len(f):] == f), None):
        words = words[:-len(filler)]
    return " ".join(words)


def is_yes(text: str) -> bool:
    return _core(text) in _YES


def is_no(text: str) -> bool:
    return _core(text) in _NO


def is_stop(text: str) -> bool:
    return _core(text) in _STOP


def is_end(text: str) -> bool:
    return _core(text) in _END
