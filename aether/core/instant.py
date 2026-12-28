"""Instant commands: text → tool calls, with no model call.

"Scroll down", "next tab", "press command T", "type hello": their meaning is
certain, so they can become calls to the ordinary tools directly. This module
only recognizes them; it runs nothing and does no I/O.

It is also a safety boundary. Every pattern must match the whole utterance, so
a command inside a longer sentence goes to the model, and so does anything in
doubt: falling through is safe, a wrong keystroke is not.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from ..screen_memory import browsers
from ..screen_memory.privacy import AETHER_BUNDLE
from .fast_router import normalize

MAX_COMMAND_CHARS = 60
MAX_TYPE_CHARS = 80
REPEAT_WINDOW_S = 15.0

_DEFAULT_LINES = 10
_BIT_LINES = 3
_HALF_PAGE_LINES = 15
_PAGE_LINES = 30
_MAX_LINES = 50
_MAX_PAGES = 5


@dataclass(frozen=True)
class Instant:
    kind: str                                   # "scroll" | "key" | "click" | "type"
    actions: tuple[tuple[str, dict], ...]       # (tool name, args) in order
    label: str                                  # HUD line, e.g. "Scrolled down"
    at_pointer: bool = False                    # the runner adds x, y, space="screen"


@dataclass(frozen=True)
class LastScroll:
    direction: str
    amount: int
    at: float                                   # monotonic seconds


# Polite lead words as speech-to-text punctuates them ("Hey, Aether. …"), which
# fast_router.normalize leaves in place.
_LEAD_RE = re.compile(r"^(?:(?:(?:hey|ok|okay),?\s+aether\b[,.!]?|"
                      r"(?:please|can you|could you|would you|will you)\b,?)\s*)+", re.I)
_TAIL_COMMA_RE = re.compile(r",(?= (?:please|for me|now|thanks|thank you)\b)", re.I)

# phrase → (key, modifiers, label); these work in any app.
_KEYS_ANYWHERE: dict[str, tuple[str, tuple[str, ...], str]] = {
    "scroll to the top": ("up", ("cmd",), "Scrolled to the top"),
    "scroll to top": ("up", ("cmd",), "Scrolled to the top"),
    "scroll to the bottom": ("down", ("cmd",), "Scrolled to the bottom"),
    "scroll to bottom": ("down", ("cmd",), "Scrolled to the bottom"),
    "next tab": ("tab", ("ctrl",), "Switched to the next tab"),
    "previous tab": ("tab", ("ctrl", "shift"), "Switched to the previous tab"),
    "zoom in": ("=", ("cmd",), "Zoomed in"),
    "zoom out": ("-", ("cmd",), "Zoomed out"),
    "undo": ("z", ("cmd",), "Undid"),
    "redo": ("z", ("cmd", "shift"), "Redid"),
    "copy": ("c", ("cmd",), "Copied"),
    "paste": ("v", ("cmd",), "Pasted"),
    "select all": ("a", ("cmd",), "Selected all"),
}
# The same, only when the front app is a known browser.
_KEYS_IN_BROWSER: dict[str, tuple[str, tuple[str, ...], str]] = {
    "new tab": ("t", ("cmd",), "Opened a new tab"),
    "go back": ("[", ("cmd",), "Went back"),
    "go forward": ("]", ("cmd",), "Went forward"),
    "reload": ("r", ("cmd",), "Reloaded"),
    "refresh": ("r", ("cmd",), "Reloaded"),
    "find": ("f", ("cmd",), "Opened find"),
}

# phrase → (button, double, label)
_CLICKS: dict[str, tuple[str, bool, str]] = {
    "click": ("left", False, "Clicked"),
    "double click": ("left", True, "Double-clicked"),
    "double-click": ("left", True, "Double-clicked"),
    "right click": ("right", False, "Right-clicked"),
    "right-click": ("right", False, "Right-clicked"),
}

_NUMBERS = {word: n for n, word in enumerate(
    ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), 1)}
_NUMBER = r"[0-9]{1,3}|" + "|".join(_NUMBERS)
_SCROLL_RE = re.compile(
    r"scroll (?P<direction>up|down)(?: (?:"
    r"(?P<bit>a bit|a little(?: bit)?)|(?P<half>half a page)|(?P<page>a page)|"
    rf"(?P<pages>{_NUMBER}) pages?|(?P<steps>{_NUMBER})))?")
_PAGE_RE = re.compile(r"page (?P<direction>up|down)")

# spoken or written modifier → the name press_key takes, in the order sent
_MODIFIERS = {"command": "cmd", "cmd": "cmd", "control": "ctrl", "ctrl": "ctrl",
              "option": "option", "alt": "option", "shift": "shift"}
_MODIFIER_ORDER = ("cmd", "ctrl", "option", "shift")
_SPOKEN_KEYS = {
    "return": "return", "enter": "return", "escape": "escape", "esc": "escape",
    "tab": "tab", "space": "space", "up": "up", "down": "down", "left": "left",
    "right": "right", "up arrow": "up", "down arrow": "down", "left arrow": "left",
    "right arrow": "right",
}
_MODIFIER = "|".join(_MODIFIERS)
_JOIN = r"(?:\s*\+\s*| plus |-| )"
_PRESS_RE = re.compile(
    rf"press (?P<mods>(?:(?:{_MODIFIER}){_JOIN})*)"
    rf"(?P<key>{'|'.join(_SPOKEN_KEYS)}|[a-z0-9])")
_MODIFIER_RE = re.compile(rf"\b(?:{_MODIFIER})\b")
_SYMBOLS = {"ctrl": "⌃", "option": "⌥", "shift": "⇧", "cmd": "⌘"}

_TYPE_RE = re.compile(r"type (?P<text>.+)", re.I)
_QUOTED_RE = re.compile(r'"(?P<straight>[^"“”]*)"|“(?P<curly>[^"“”]*)”')
# Unquoted text with any of these reads like a task ("type a reply to Anna",
# "type me an email", "type hello in the search box"), not like dictation.
_TASKY_RE = re.compile(
    r"^(?:a|an|the|my|your|our|their|his|her|its|me|it|this|that|what|"
    r"some|something|everything|in|out|up)\b|"
    r"\b(?:and|then|to|for|with|into|about)\b|\b(?:in|on) (?:the|my|this|that)\b|"
    r'[,?"“”]', re.I)
# A second command said in the same breath: a pause becomes a full stop ("type
# hello. Press enter."), or the words simply follow ("type hello send it").
_SECOND_COMMAND_RE = re.compile(
    r"[.!;:]\s|\b(?:press|hit|click)\b|\b(?:enter|return|send|send it)$", re.I)


def chord_refused(key: str, modifiers: list[str]) -> bool:
    """A chord that closes, quits, deletes, locks or sends: never instant.

    Extra modifiers do not make one of these safe (cmd+option+shift+q logs out
    without asking), so each rule covers every chord that contains it.
    """
    key = str(key).lower()
    key = {"enter": "return", "esc": "escape", "backspace": "delete"}.get(key, key)
    mods = {_MODIFIERS.get(str(m).lower(), str(m).lower()) for m in modifiers}
    if key in ("delete", "forward_delete"):
        return bool(mods)
    if "cmd" not in mods:
        return False
    return (key in ("q", "w", "return")
            or (key == "d" and "shift" in mods)
            or (key == "escape" and "option" in mods))


def match(text: str, *, source: str = "run", front_bundle: str | None = None,
          last: LastScroll | None = None, now: float = 0.0) -> Instant | None:
    """The command ``text`` is, or None to leave it to the model.

    ``source`` is "run" for a deliberate request; anything else is treated as
    "live" (an open microphone), where clicks, typing and keys that send,
    activate or type are refused.
    """
    if front_bundle == AETHER_BUNDLE:
        return None
    live = source != "run"
    utterance = " ".join(str(text or "").split())
    spoken = _LEAD_RE.sub("", utterance)

    if spoken[:5].lower() == "type ":
        return None if live else _type(spoken, normalize(spoken))
    # "Undo?" asks, or was heard wrong.
    if len(utterance) > MAX_COMMAND_CHARS or "?" in utterance:
        return None
    command = normalize(_TAIL_COMMA_RE.sub("", spoken)).rstrip(" ,.!?").lower()

    if command in _CLICKS:
        if live:
            return None
        button, double, label = _CLICKS[command]
        return Instant("click", (("click", {"button": button, "double": double}),),
                       label, at_pointer=True)
    if command in _KEYS_ANYWHERE:
        return _key(*_KEYS_ANYWHERE[command])
    if command in _KEYS_IN_BROWSER:
        return _key(*_KEYS_IN_BROWSER[command]) if browsers.family(front_bundle) else None
    if m := _PRESS_RE.fullmatch(command):
        return _press(m, live)
    return _scroll(command, last, now)


def _key(key: str, modifiers: tuple[str, ...], label: str) -> Instant:
    return Instant("key", (("press_key", {"key": key, "modifiers": list(modifiers)}),), label)


def _press(m: re.Match, live: bool) -> Instant | None:
    key = _SPOKEN_KEYS.get(m["key"], m["key"])
    spoken = {_MODIFIERS[word] for word in _MODIFIER_RE.findall(m["mods"])}
    modifiers = tuple(mod for mod in _MODIFIER_ORDER if mod in spoken)
    if chord_refused(key, list(modifiers)) or (live and _refused_in_live(key, modifiers)):
        return None
    symbols = "".join(symbol for mod, symbol in _SYMBOLS.items() if mod in modifiers)
    name = key.upper() if len(key) == 1 else key.capitalize()
    return _key(key, modifiers, f"Pressed {symbols}{name}")


def _refused_in_live(key: str, modifiers: tuple[str, ...]) -> bool:
    """What a stray voice must not press: keys that send, activate, type, delete or
    end what runs in a terminal."""
    # Several apps send on ctrl or shift+return; space presses a focused button.
    if key in ("return", "space"):
        return True
    # A terminal reads ctrl+m and ctrl+j as return and newline.
    if "ctrl" in modifiers and key in ("m", "j"):
        return True
    # Without cmd a letter or digit types itself, with option it types a symbol, and with ctrl
    # it can end a job or a shell (ctrl+c, ctrl+d) or delete text (ctrl+h, ctrl+k).
    return len(key) == 1 and "cmd" not in modifiers


def _scroll(command: str, last: LastScroll | None, now: float) -> Instant | None:
    pages = 1
    if command in ("again", "a little more"):
        if last is None or not 0.0 <= now - last.at <= REPEAT_WINDOW_S:
            return None
        direction = last.direction
        amount = min(last.amount, _MAX_LINES)
        if command != "again":
            amount = max(1, amount // 2)
    elif m := _PAGE_RE.fullmatch(command):
        direction, amount = m["direction"], _PAGE_LINES
    elif m := _SCROLL_RE.fullmatch(command):
        direction, amount = m["direction"], _DEFAULT_LINES
        if m["bit"]:
            amount = _BIT_LINES
        elif m["half"]:
            amount = _HALF_PAGE_LINES
        elif m["page"]:
            amount = _PAGE_LINES
        elif m["pages"]:
            amount, pages = _PAGE_LINES, min(_number(m["pages"]), _MAX_PAGES)
        elif m["steps"]:
            amount = min(_number(m["steps"]) * 5, _MAX_LINES)
    else:
        return None
    if amount < 1 or pages < 1:
        return None
    actions = tuple(("scroll", {"direction": direction, "amount": amount})
                    for _ in range(pages))
    return Instant("scroll", actions, f"Scrolled {direction}", at_pointer=True)


def _number(word: str) -> int:
    return _NUMBERS.get(word) or int(word)


def _type(spoken: str, command: str) -> Instant | None:
    """``spoken`` keeps the words normalize() drops from the end of ``command``."""
    m = _TYPE_RE.fullmatch(command)
    if not m:
        return None
    if quoted := _QUOTED_RE.fullmatch(m["text"]):
        text = quoted["straight"] if quoted["straight"] is not None else quoted["curly"]
    else:
        # A dropped tail ("type see you now") would silently change the text.
        whole = spoken.rstrip(".!?").strip()
        # normalize() drops final punctuation: speech-to-text adds a full stop
        # nobody dictated, at the cost of "type 5 p.m." typing "5 p.m".
        text = m["text"]
        if (command != whole or "?" in spoken or _TASKY_RE.search(text)
                or _SECOND_COMMAND_RE.search(text)):
            return None
    if not text.strip() or len(text) > MAX_TYPE_CHARS or not text.isprintable():
        return None
    unit = "character" if len(text) == 1 else "characters"
    return Instant("type", (("type_text", {"text": text}),), f"Typed {len(text)} {unit}")
