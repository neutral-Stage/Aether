"""The suite also runs on a real Mac, with an app in front, a pointer and a user. A Background run
and its borrower read all of that, and a test that sets no fake must not depend on it."""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from aether.core import mode
from aether.effectors import apps, executor, system
from aether.perception import accessibility as ax
from aether.perception import screen

from .test_background_borrow import mac  # noqa: F401 (a fixture)
from .test_background_tools import KEY, bench, doors  # noqa: F401 (bench and doors are fixtures)
from .test_dry_run import BACKGROUND_NOTE, requests_in
from .test_stable_prompt import agent  # noqa: F401 (a fixture)


@pytest.fixture
def machine(monkeypatch) -> None:  # noqa: ANN001
    """The Mac below the functions that the suite replaces: what macOS itself would answer, with
    Finder in front."""
    finder = SimpleNamespace(
        localizedName=lambda: "Finder", bundleIdentifier=lambda: "com.apple.finder",
        processIdentifier=lambda: 4242, activationPolicy=lambda: 0, isActive=lambda: True,
        activateWithOptions_=lambda _options: True)
    workspace = SimpleNamespace(
        frontmostApplication=lambda: finder, runningApplications=lambda: [finder],
        URLForApplicationToOpenURL_=lambda url: url, fullPathForApplication_=lambda name: name)
    shared = SimpleNamespace(sharedWorkspace=lambda: workspace)
    bundle = SimpleNamespace(bundleWithURL_=lambda _url: finder, bundleWithPath_=lambda _p: finder)
    monkeypatch.setattr(ax, "_IMPORT_OK", True)
    monkeypatch.setattr(ax, "NSWorkspace", shared, raising=False)
    monkeypatch.setattr(apps, "_OK", True)
    monkeypatch.setattr(apps, "NSWorkspace", shared, raising=False)
    monkeypatch.setitem(sys.modules, "AppKit", SimpleNamespace(
        NSWorkspace=shared, NSBundle=bundle, NSRunningApplication=SimpleNamespace(
            runningApplicationWithProcessIdentifier_=lambda _pid: finder)))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(NSURL=SimpleNamespace(
        URLWithString_=lambda url: url, fileURLWithPath_=lambda path: path)))
    quartz = SimpleNamespace(
        CGEventCreate=lambda _source: None,
        CGEventGetLocation=lambda _event: SimpleNamespace(x=640.0, y=400.0),
        CGEventSourceSecondsSinceLastEventType=lambda _state, _type: 50.0,
        kCGEventSourceStateHIDSystemState=1, kCGAnyInputEventType=2)
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(executor, "Quartz", quartz, raising=False)
    monkeypatch.setattr(executor, "_QUARTZ_OK", True)


def test_a_background_run_does_not_see_the_real_front_app(machine, agent, monkeypatch) -> None:  # noqa: ANN001, F811
    system_prompt = requests_in(agent, monkeypatch, "background", "off")[0][0]
    assert system_prompt.endswith(BACKGROUND_NOTE)
    assert executor.new_borrower(0).working_app is None


@pytest.mark.parametrize(("read", "nothing"), [
    (lambda: ax.frontmost_app(), {"name": "", "pid": -1, "bundle": ""}),
    (lambda: ax.list_running_apps(), []),
    (lambda: ax.resolve_app("Finder"), None),
    (lambda: screen.cursor_position(), None),
    (lambda: executor.user_idle_seconds(), 0.0),
    (lambda: executor._activate(4242), False),
    (lambda: system.default_app("https://example.com"), ""),
    (lambda: apps.bundle_id("Finder"), ""),
], ids=["front", "running", "resolve", "pointer", "idle", "activate", "default_app", "bundle_id"])
def test_what_a_borrower_reads_is_inert_by_default(machine, read, nothing) -> None:  # noqa: ANN001
    assert read() == nothing


def test_a_real_idle_time_does_not_reach_the_sidecars_doors(machine, bench, doors) -> None:  # noqa: ANN001, F811
    """The Mac has been idle for long with Finder in front. The test's own user is busy."""
    mode.store("background")
    bench.busy()
    doors.mcp("open_app", {"name": "Notes"})
    assert doors.mcp(*KEY) == (executor.BUSY_TEXT, True)
    assert doors.replay(("open_app", {"name": "Notes"}), KEY)["error"] == executor.BUSY_TEXT
    assert [what for what, _borrowed in bench.did] == ["open", "open"]
    assert bench.mac.log == []
