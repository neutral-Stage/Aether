"""The mode: how much Aether may do on its own.

- ``dry_run``: plan and show, do nothing.
- ``background``: act without taking the pointer from the user.
- ``drive``: act with the real pointer and keyboard.
- ``guide``: never act, only point and tell.

The current mode is kept in ``mode.json`` in the data dir. A missing file means the configured
``agent.mode``. A file or a value that cannot be read means ``dry_run``, so a broken setting can
never make Aether act more.

Light on purpose: the tool registry reads the mode on every dispatch.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from .paths import data_dir

if TYPE_CHECKING:
    from .config import Config

MODES = ("dry_run", "background", "drive", "guide")
ACTING = frozenset({"background", "drive"})
LABELS = {"dry_run": "Dry-run", "background": "Background", "drive": "Drive", "guide": "Guide"}
RAISING_SOURCES = frozenset({"menu", "typed", "api"})
SOURCES = frozenset({"menu", "typed", "voice", "auto", "api"})
NEVER_ACTING = frozenset({"finish", "ask_user", "point_at", "start_guide", "batch_actions"})

_REPLIES = {
    "dry_run": "Dry-run mode. I'll show what I would do and do nothing.",
    "background": "Background mode. I'll work without taking your pointer.",
    "drive": "Drive mode. I'll use the pointer and keyboard.",
    "guide": "Guide mode. I'll point, you click.",
}

_COMMAND_MAX_CHARS = 40
_COMMAND = re.compile(
    r"(?:please,? )?(?:(?:switch to|go to|turn on|enable|use) )?(?:please,? )?"
    r"(?P<name>dry run|dry-run|dryrun|background|drive|guide) mode(?:,? please)?")
_OUTER = " \t\r\n.,;:!\"'()[]-\u2026\u201c\u201d\u2018\u2019"

# The configured ``agent.mode`` of this process, told once at start.
_default: str | None = None


def normalize(value: object) -> str:
    """``value`` if it is one of the four modes, else ``dry_run``."""
    return value if isinstance(value, str) and value in MODES else "dry_run"


def acts(mode: str) -> bool:
    return mode in ACTING


def set_default(mode: str | None) -> None:
    """Tell this module the configured ``agent.mode``. None forgets it."""
    global _default
    _default = None if mode is None else normalize(mode)


def default_mode(config: "Config | None" = None) -> str:
    """The mode when none is stored: ``agent.mode`` of ``config``, or without one what
    ``set_default`` was told. ``drive`` when nothing says otherwise."""
    if config is None:
        return _default or "drive"
    return normalize(config.get("agent", "mode", default="drive"))


def path() -> Path:
    return data_dir() / "mode.json"


def current(config: "Config | None" = None) -> str:
    """The mode in effect. Reads the file each time and never raises."""
    try:
        try:
            text = path().read_text(encoding="utf-8")
        except FileNotFoundError:
            return default_mode(config)
        return normalize(json.loads(text)["mode"])
    except Exception:  # noqa: BLE001 — whatever is wrong, do not act
        return "dry_run"


def pin(config: "Config", mode: str) -> None:
    """Make ``mode`` the one of the run that ``config`` is for, whatever is stored. A value of
    ``agent.mode`` alone does not say that: config.yaml has one too, and it is only the default."""
    config.raw.setdefault("agent", {})["mode"] = mode
    config.run_mode = mode


def of_run(config: "Config") -> str:
    """The mode of a run with ``config``: the one that was set for it, else the one in effect."""
    return current(config) if config.run_mode is None else normalize(config.run_mode)


def store(mode: str) -> None:
    """Keep ``mode``. The file is replaced, so a reader never sees half of it."""
    if mode not in MODES:
        raise ValueError(f"unknown mode: {mode!r}")
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix="mode.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"mode": mode}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def may_set(new: str, source: str) -> bool:
    """Whether ``source`` may set ``new``. Voice and automatic goals can only lower the mode."""
    return source in RAISING_SOURCES or new not in ACTING


def parse_command(text: str) -> str | None:
    """The mode that ``text`` asks for, when the whole of it is a mode command."""
    text = text.strip()
    if len(text) > _COMMAND_MAX_CHARS or "?" in text:
        return None
    match = _COMMAND.fullmatch(" ".join(text.strip(_OUTER).lower().split()))
    if match is None:
        return None
    name = match["name"]
    return "dry_run" if name.startswith("dry") else name


def is_acting_call(name: str, impact: str, args: dict) -> bool:
    """Whether a tool call does something, and so is held back outside the acting modes.
    ``batch_actions`` is not: each of its items is judged by itself."""
    if name in NEVER_ACTING:
        return False
    # What these really do is not known here, whatever they are registered as.
    if name.startswith(("mcp_", "my_")) or name == "unwatch_app":
        return True
    if name == "watch_app" and args.get("then_goal"):
        return True
    return impact != "read"


def reply(mode: str) -> str:
    """What Aether says once ``mode`` is in effect."""
    return _REPLIES[mode]


def refused(mode: str) -> str:
    """What Aether says when voice or an automatic goal asks for an acting mode."""
    return f"Use the menu to switch to {LABELS[mode]}. I can't do that by voice."
