"""The mode: its values, where it is stored, and who may change it."""
from __future__ import annotations

import json

import pytest

from aether.core import mode
from aether.core.config import Config


def _config(**agent: object) -> Config:
    return Config(raw={"agent": dict(agent)}, anthropic_api_key=None, openai_api_key=None,
                  api_keys={})


def test_the_values() -> None:
    assert mode.MODES == ("dry_run", "background", "drive", "guide")
    assert mode.ACTING == {"background", "drive"}
    assert [mode.LABELS[m] for m in mode.MODES] == ["Dry-run", "Background", "Drive", "Guide"]
    assert [mode.acts(m) for m in mode.MODES] == [False, True, True, False]


def test_normalize_unknown_is_dry_run() -> None:
    for value in ("Drive", None, 3, "turbo", "", ["drive"], {"mode": "drive"}):
        assert mode.normalize(value) == "dry_run"
    for value in mode.MODES:
        assert mode.normalize(value) == value


def test_missing_file_means_the_configured_default() -> None:
    assert not mode.path().exists()
    assert mode.current(_config(mode="background")) == "background"
    assert mode.current(_config()) == "drive"
    assert mode.current() == "drive"
    assert mode.current(_config(mode="turbo")) == "dry_run"
    assert mode.current(_config(mode=None)) == "dry_run"
    mode.set_default("guide")
    assert (mode.default_mode(), mode.current()) == ("guide", "guide")
    assert mode.current(_config(mode="background")) == "background"
    mode.set_default("turbo")
    assert mode.current() == "dry_run"
    mode.set_default(None)
    assert mode.current() == "drive"


@pytest.mark.parametrize("content", [
    b"", b"{", b'{"mode": "turbo"}', b'{"mode": null}', b"{}", b'["drive"]', b'"drive"',
    b"\xff\xfe\x00"])
def test_damaged_file_means_dry_run(content: bytes) -> None:
    mode.path().write_bytes(content)
    assert mode.current(_config(mode="drive")) == "dry_run"


def test_a_directory_in_place_of_the_file_means_dry_run() -> None:
    mode.path().mkdir()
    assert mode.current(_config(mode="drive")) == "dry_run"


def test_the_file_is_read_every_time() -> None:
    mode.path().write_text('{"mode": "guide"}')
    assert mode.current() == "guide"
    mode.path().write_text('{"mode": "background"}')
    assert mode.current() == "background"


def test_store_replaces_the_file(monkeypatch: pytest.MonkeyPatch) -> None:
    mode.store("guide")
    assert json.loads(mode.path().read_text()) == {"mode": "guide"}
    assert [p.name for p in mode.path().parent.iterdir()] == ["mode.json"]
    with pytest.raises(ValueError):
        mode.store("x")
    assert mode.current() == "guide"

    def broken(*_a: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(mode.os, "replace", broken)
    with pytest.raises(OSError):
        mode.store("drive")
    assert mode.current() == "guide"
    assert [p.name for p in mode.path().parent.iterdir()] == ["mode.json"]


def test_auto_and_voice_cannot_raise() -> None:
    table = {(new, source): mode.may_set(new, source)
             for new in mode.MODES for source in mode.SOURCES}
    refused = {(new, source) for (new, source), ok in table.items() if not ok}
    assert len(table) == 20
    assert refused == {("background", "voice"), ("background", "auto"),
                       ("drive", "voice"), ("drive", "auto")}


@pytest.mark.parametrize("text,expected", [
    ("guide mode", "guide"),
    ("Switch to dry run mode.", "dry_run"),
    ("please turn on background mode", "background"),
    ("drive mode please", "drive"),
    ("dry-run mode", "dry_run"),
    ("dryrun mode", "dry_run"),
    ("go to drive mode", "drive"),
    ("enable guide mode!", "guide"),
    ("  Use  Background Mode  ", "background"),
    ("\"Guide mode.\"", "guide"),
    ("Drive mode, please.", "drive"),
    ("Guide mode, please.", "guide"),
    ("please, drive mode", "drive"),
    ("dry run mode, please", "dry_run"),
    ("drive, mode", None),
    ("guide mode, open safari", None),
    ("guide", None),
    ("drive to work", None),
    ("what is guide mode?", None),
    ("guide mode?", None),
    ("guide mode and open safari", None),
    ("turbo mode", None),
    ("switch guide mode", None),
    ("mode", None),
    ("", None),
    ("guide mode " + "x" * 49, None),
    ("please switch to background mode please.", "background"),   # 40 characters
    ("please switch to background mode please!!", None),          # 41 characters
])
def test_parse_command_table(text: str, expected: str | None) -> None:
    assert mode.parse_command(text) == expected


@pytest.mark.parametrize("name,impact,args,expected", [
    ("click", "reversible", {}, True),
    ("type_text", "destructive", {}, True),
    ("screenshot", "read", {}, False),
    ("mcp_x_search", "read", {}, True),
    ("my_tool", "read", {}, True),
    ("unwatch_app", "read", {}, True),
    ("watch_app", "read", {"then_goal": "x"}, True),
    ("watch_app", "read", {}, False),
    ("watch_app", "read", {"then_goal": ""}, False),
    ("finish", "reversible", {}, False),
    ("ask_user", "reversible", {}, False),
    ("point_at", "reversible", {}, False),
    ("start_guide", "reversible", {}, False),
    ("batch_actions", "reversible", {}, False),
])
def test_is_acting_call_table(name: str, impact: str, args: dict, expected: bool) -> None:
    assert mode.is_acting_call(name, impact, args) is expected


def test_the_replies() -> None:
    assert [mode.reply(m) for m in mode.MODES] == [
        "Dry-run mode. I'll show what I would do and do nothing.",
        "Background mode. I'll work without taking your pointer.",
        "Drive mode. I'll use the pointer and keyboard.",
        "Guide mode. I'll point, you click.",
    ]
    assert mode.refused("drive") == "Use the menu to switch to Drive. I can't do that by voice."
    assert mode.refused("background") == (
        "Use the menu to switch to Background. I can't do that by voice.")


def test_the_shipped_config_and_schema() -> None:
    from aether.core.config import ROOT, load_config, validate_config

    cfg = load_config(ROOT / "config.yaml", validate=False)
    assert cfg.get("agent", "mode") == "drive"
    assert cfg.get("agent", "background_wait_s") == 20
    assert cfg.get("agent", "dry_run_max_steps") == 12
    assert validate_config(cfg.raw, strict=True) == []
    for bad in ({"mode": "turbo"}, {"background_wait_s": -1}, {"dry_run_max_steps": 0}):
        assert validate_config({"agent": bad}), bad


@pytest.mark.parametrize("argv,stored,expected", [
    ([], None, "drive"), ([], "dry_run", "dry_run"),
    (["--mode", "guide"], None, "guide"), (["--mode", "guide"], "drive", "guide")])
def test_the_command_line_sets_the_mode_of_the_run(
        monkeypatch: pytest.MonkeyPatch, argv: list[str], stored: str | None,
        expected: str) -> None:
    """``--mode`` wins for this run; without it the stored mode applies."""
    from aether import app

    built: list[Config] = []

    class FakeAgent:
        def __init__(self, cfg: Config, hud: object = None) -> None:
            built.append(cfg)

        def run(self, goal: str) -> None:
            pass

    class FakeHUD:
        def __init__(self, enabled: bool) -> None:
            pass

        def start(self) -> None:
            pass

    monkeypatch.setattr(app, "Agent", FakeAgent)
    monkeypatch.setattr(app, "HUD", FakeHUD)
    monkeypatch.setattr(app.stop_ctl, "start_hotkey_monitor", lambda **_kw: None)
    if stored:
        mode.store(stored)
    assert app.main(["--text", "hi", "--local-only", "--no-preflight", *argv]) == 0
    assert built[0].get("agent", "mode") == built[0].run_mode == expected
    assert mode.current() == (stored or expected)      # the flag is not stored
