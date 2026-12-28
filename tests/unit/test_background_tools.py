"""Every tool in a Background run: quiet where it can be, else through the borrower. The Mac is a
fake, and each way to the real pointer, keyboard or front app notes whether it was borrowed."""
from __future__ import annotations

import asyncio
import functools
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

import aether.effectors.executor as ex
import aether.tools.desktop_tools as dt
import aether.tools.registry as reg
from aether.core import mode
from aether.core import stop as stop_ctl
from aether.core.config import Config
from aether.core.orchestrator import Agent
from aether.core.router import RouteDecision, RouteTier
from aether.effectors import (apps, applescript, ax_actions, browser, chrome_launcher, clipboard,
                              computer_use, menus, settle, system, targeting, windows)
from aether.effectors import input as kbd
from aether.perception import accessibility as ax
from aether.memory.skills import SkillStore
from aether.perception import ocr, screen
from aether.tools import background
from aether.tools.registry import AgentContext, build_default_registry
from sidecar import mcp_server, server

from .test_background_borrow import (APPS, MAIL, NOTES, SAFARI, FakeMac,  # noqa: F401
                                     mac)
from .test_early_executor import DONE, Reply, StreamingClient, drive

FINDER = {"name": "Finder", "pid": 40, "bundle": "com.apple.finder"}


class Watched(ex.Borrower):
    """A borrower that knows whether something runs inside it, and how often it was used."""

    inside = False
    runs = 0
    options: dict = {}

    def run(self, fn, **options):  # noqa: ANN001, ANN003, ANN201
        def watched():  # noqa: ANN202
            self.inside = True
            try:
                return fn()
            finally:
                self.inside = False

        self.runs += 1
        self.options = options
        return super().run(watched, **options)


class Bench:
    """The tools, a Background context and what they did: ``did`` has (what, borrowed)."""

    def __init__(self, mac: FakeMac) -> None:  # noqa: F811
        self.mac = mac
        self.borrower = Watched(wait_s=5, clock=mac.clock, sleep=mac.sleep)
        self.borrower.set_working_app(NOTES)
        self.ctx = AgentContext(
            mode="background", borrower=self.borrower, elements_app=NOTES, marks_app=NOTES,
            elements=[{"idx": 1, "x": 0, "y": 0, "w": 20, "h": 20, "title": "OK"}],
            marks={1: {"x": 1.0, "y": 2.0, "label": "OK"}})
        self.did: list[tuple[str, bool]] = []
        self.commands: list[list[str]] = []
        self.registry = build_default_registry()
        self.registry.settle_sleep = lambda _s: None
        self.registry.register(reg.ToolSpec(
            "computer_use_step", {}, "input", "reversible",
            handler=reg._h_computer_use_step))  # noqa: SLF001

    def note(self, what: str, result: Any = None):  # noqa: ANN201
        def act(*_a: Any, **_kw: Any) -> Any:
            self.did.append((what, self.borrower.inside))
            if what in ("click", "drag", "scroll", "hover", "native"):
                self.mac.pointer = (300.0, 400.0)
            if what not in ("script", "chrome", "model"):
                self.mac.post()
            return result
        return act

    def call(self, tool: str, args: dict) -> str:
        return self.registry.dispatch(tool, args, self.ctx)

    def still(self) -> None:
        """The user has been still for long."""
        self.mac.activity = []
        self.mac.sleep(10)

    def busy(self) -> None:
        """The user does something every half second from now on."""
        self.mac.last_input = self.mac.now
        self.mac.activity = [self.mac.now + i / 2 for i in range(1, 100)]


def _with_run(run: Any) -> SimpleNamespace:
    """The ``subprocess`` module with another ``run``."""
    return SimpleNamespace(**{**vars(subprocess), "run": run})


@pytest.fixture
def bench(mac, monkeypatch, tmp_path) -> Bench:  # noqa: ANN001, F811
    b = Bench(mac)
    monkeypatch.setitem(APPS, 40, FINDER)
    for what in ("click", "type_text", "press_key", "scroll", "drag", "hover"):
        monkeypatch.setattr(kbd, what, b.note(what))
    monkeypatch.setattr(clipboard, "paste_text", b.note("paste", "Pasted."))
    monkeypatch.setattr(reg, "_try_native_effector", lambda _tool, _args: None)
    monkeypatch.setattr(applescript, "run_applescript",
                        b.note("script", applescript.AppleScriptResult(0, "done", "")))
    monkeypatch.setattr(chrome_launcher, "launch_with_debug_port", b.note("chrome", "Relaunched."))

    def run_command(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess:
        b.commands.append(argv)
        b.did.append((argv[0], b.borrower.inside))
        return subprocess.CompletedProcess(argv, 0, "", "")

    # The effectors' own ``subprocess``, not the shared module: another thread that runs a command
    # would land in ``did``.
    for module in (apps, clipboard, system):
        monkeypatch.setattr(module, "subprocess", _with_run(run_command))
    # The handlers' own ``time``, not the shared module: another thread that sleeps (the fleet's
    # watchdog) would move the fake clock.
    for module in (dt, system, clipboard):
        monkeypatch.setattr(module, "time", SimpleNamespace(sleep=mac.sleep))
    monkeypatch.setattr(system, "_OK", False)       # else a Mac reads what is selected right now
    monkeypatch.setattr(background, "wait_until",
                        functools.partial(settle.wait_until, sleep=mac.sleep, clock=mac.clock))
    monkeypatch.setattr(background.fast_router, "installed_apps", lambda: {
        "notes": "Notes", "visual studio code": "Visual Studio Code"})
    monkeypatch.setattr(ax, "list_running_apps", lambda: [dict(a) for a in APPS.values()])
    monkeypatch.setattr(ax, "focused_window_frame", lambda: (0.0, 0.0, 100.0, 50.0))
    shot = tmp_path / "s.png"
    shot.write_bytes(b"png")
    cap = screen.Capture(str(shot), screen.DisplayInfo(1, 1, 0.0, 0.0, 100.0, 100.0, 1.0, True),
                         100, 100)
    monkeypatch.setattr(screen, "capture", lambda *_a, **_kw: cap)
    return b


def _model_takes(bench: Bench, monkeypatch, seconds: float, mail_at: float | None) -> list[str]:  # noqa: ANN001
    """The model's answer takes ``seconds``. The user goes to Mail ``mail_at`` seconds into it and
    then only reads. Returns the app that the model was shown."""
    seen: list[str] = []

    def look() -> None:
        seen.append(bench.mac.front["name"])
        if mail_at is not None:
            bench.mac.sleep(mail_at)
            bench.mac.front, bench.mac.pointer = dict(MAIL), (77.0, 77.0)
            bench.mac.last_input = bench.mac.now
        bench.mac.sleep(seconds - (mail_at or 0))

    _site_computer_use(bench, monkeypatch)
    monkeypatch.setattr(computer_use, "_call", lambda *_a: look() or (
        {"action": "left_click", "coordinate": [1, 2]}, ""))
    bench.ctx.locate = lambda _d: look() or SimpleNamespace(
        x=1.0, y=2.0, element_label="", source="grounder", element=None)
    return seen


@pytest.mark.parametrize(("tool", "args"), [
    ("computer_use_step", {"instruction": "go"}), ("click_described", {"description": "OK"})])
def test_no_click_when_the_user_went_elsewhere_during_the_model_call(
        bench, monkeypatch, tool, args) -> None:  # noqa: ANN001
    seen = _model_takes(bench, monkeypatch, 5, mail_at=1)
    assert bench.call(tool, args) == ex.BUSY_TEXT
    assert seen == ["Notes"] and bench.did == []
    assert bench.mac.log == [("activate", "Notes")]
    assert bench.mac.front == MAIL and bench.mac.pointer == (77.0, 77.0)


@pytest.mark.parametrize(("tool", "args"), [
    ("computer_use_step", {"instruction": "go"}), ("click_described", {"description": "OK"})])
def test_a_long_model_call_with_a_still_user_ends_in_the_click(
        bench, monkeypatch, tool, args) -> None:  # noqa: ANN001
    seen = _model_takes(bench, monkeypatch, 5, mail_at=None)
    assert not bench.call(tool, args).startswith("ERROR")
    assert seen == ["Notes"] and bench.did == [("click", True)]
    assert bench.mac.log == [("activate", "Notes"), ("activate", "Safari"), ("move", 5.0, 6.0)]


def test_a_long_script_leaves_a_user_who_went_elsewhere(bench, monkeypatch) -> None:  # noqa: ANN001
    def script(*_a: object, **_kw: object) -> applescript.AppleScriptResult:
        bench.mac.front = dict(NOTES)
        bench.mac.sleep(1)
        bench.mac.front, bench.mac.pointer = dict(MAIL), (77.0, 77.0)
        bench.mac.last_input = bench.mac.now
        bench.mac.sleep(4)
        return applescript.AppleScriptResult(0, "done", "")

    monkeypatch.setattr(applescript, "run_applescript", script)
    assert bench.call("run_applescript", {"source": "beep"}) == "done"
    assert bench.mac.log == [] and bench.mac.front == MAIL
    assert bench.mac.pointer == (77.0, 77.0)


def test_the_sleep_of_another_thread_does_not_move_the_clock(bench) -> None:  # noqa: ANN001
    """The fleet's watchdog sleeps too. It made a busy user look idle on macOS CI."""
    before = bench.mac.now
    t = threading.Thread(target=lambda: time.sleep(0.001))
    t.start()
    t.join()
    assert bench.mac.now == before


def test_a_command_of_another_thread_is_not_noted(bench) -> None:  # noqa: ANN001
    ran: list[int] = []
    t = threading.Thread(target=lambda: ran.append(
        subprocess.run([sys.executable, "-c", "raise SystemExit(3)"]).returncode))  # noqa: S603
    t.start()
    t.join()
    assert ran == [3] and bench.did == [] and bench.commands == []


def _site_native(b: Bench, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(reg, "_try_native_effector", b.note("native", "Native did it."))


def _site_text(_b: Bench, monkeypatch) -> None:  # noqa: ANN001
    region = SimpleNamespace(x=0.0, y=0.0, w=10.0, h=10.0)
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "find_text", lambda _p, _t: [
        SimpleNamespace(line="Save", start=0, match="Save", region=region)])
    monkeypatch.setattr(ocr, "regions_to_points", lambda regions, _p: regions)


def _site_described(b: Bench, _monkeypatch) -> None:  # noqa: ANN001
    b.ctx.locate = lambda _d: SimpleNamespace(x=1.0, y=2.0, element_label="", source="grounder")


def _site_element(_b: Bench, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(ax, "read_tree", lambda **_kw: [
        ax.Element(idx=0, role="AXButton", title="Save", value="", enabled=True, x=0, y=0, w=10, h=10)])


def _site_app_click(b: Bench, monkeypatch) -> None:  # noqa: ANN001
    b.ctx.elements_app = MAIL
    def fails(*_a: object, **_kw: object) -> str:
        raise RuntimeError("AXPress failed")

    monkeypatch.setattr(ax_actions, "app_handle", lambda _app, _idx: "handle")
    monkeypatch.setattr(ax_actions, "press_handle", fails)


def _site_computer_use(b: Bench, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr("aether.core.config.load_config",
                        lambda **_kw: SimpleNamespace(anthropic_api_key="k"))
    monkeypatch.setattr(computer_use, "_call", b.note(
        "model", ({"action": "left_click", "coordinate": [1, 2]}, "")))


POINT = {"x": 1, "y": 2}
SITES = [
    ("click", POINT, "click", None),
    ("click", {"element_index": 1, "double": True}, "click", None),
    ("click", POINT, "native", _site_native),
    ("click", {"app": "Mail", "element_index": 1}, "click", _site_app_click),
    ("type_text", {"text": "hi"}, "type_text", None),
    ("type_text", {"text": "x" * 300}, "paste", None),
    ("type_text", {"text": "hi"}, "native", _site_native),
    ("press_key", {"key": "a"}, "press_key", None),
    ("scroll", {"direction": "down"}, "scroll", None),
    ("scroll", {"direction": "down", **POINT}, "scroll", None),
    ("drag", {"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4}, "drag", None),
    ("hover", POINT, "hover", None),
    ("click_text", {"text": "Save"}, "click", _site_text),
    ("click_mark", {"mark": 1}, "click", None),
    ("click_described", {"description": "the button"}, "click", _site_described),
    ("click_element", {"name": "Save"}, "click", _site_element),
    ("click_element", {"name": "Save", "app": "Mail"}, "click", _site_element),
    ("computer_use_step", {"instruction": "go"}, "model", _site_computer_use),
    ("get_selected_text", {}, "press_key", None),
]


@pytest.mark.parametrize(("tool", "args", "what", "prepare"), SITES)
def test_every_hid_site_goes_through_borrow(
        bench, monkeypatch, tool, args, what, prepare) -> None:  # noqa: ANN001
    if prepare is not None:
        prepare(bench, monkeypatch)
    if "x" in args or "from_x" in args:     # coordinates need the app on the screen
        bench.mac.front = dict(NOTES)
        front = NOTES
    else:
        front = SAFARI
    monkeypatch.setattr(clipboard, "snapshot", lambda: [])
    monkeypatch.setattr(clipboard, "restore", lambda _items: None)
    bench.busy()
    assert bench.call(tool, args) == ex.BUSY_TEXT
    assert bench.did == [] and bench.mac.log == []

    bench.still()
    out = bench.call(tool, args)
    assert not out.startswith("ERROR"), out
    assert bench.did[0] == (what, True)
    assert all(borrowed for _what, borrowed in bench.did)
    assert bench.mac.front == front         # the user's app is back
    # The pointer too, except after a hover, which is there to leave it.
    moved = bench.did[-1][0] in ("click", "drag", "scroll", "native")
    assert [e[0] for e in bench.mac.log].count("move") == (1 if moved else 0)
    app = args.get("app") or "Notes"
    assert (("activate", app) in bench.mac.log) == (app != front["name"])


def test_scroll_finds_the_window_of_the_working_app(bench, monkeypatch) -> None:  # noqa: ANN001
    seen: list[str] = []
    monkeypatch.setattr(ax, "focused_window_frame", lambda: seen.append(
        bench.mac.front["name"]) or (0.0, 0.0, 100.0, 50.0))
    assert "at (50,25)" in bench.call("scroll", {"direction": "down"})
    assert seen == ["Notes"]


def test_ax_routes_do_not_borrow(bench, monkeypatch) -> None:  # noqa: ANN001
    bench.busy()
    monkeypatch.setattr(ax_actions, "can_press", lambda _i: True)
    monkeypatch.setattr(ax_actions, "press_element", lambda i: f"AXPress on element [{i}].")
    monkeypatch.setattr(ax_actions, "app_handle", lambda _app, _idx: "handle")
    monkeypatch.setattr(ax_actions, "press_handle", lambda _h, label="": f"AXPress {label}")
    monkeypatch.setattr(ax_actions, "set_value_handle", lambda _h, _v, label="": f"Set {label}")
    assert bench.call("click", {"element_index": 1}) == "AXPress [1] in Notes"
    assert bench.call("type_text", {"text": "x", "element_index": 1}) == "Set [1] in Notes"
    bench.ctx.elements_app = MAIL
    assert bench.call("click", {"element_index": 1, "app": "Mail"}) == "AXPress [1] in Mail"
    assert bench.call("type_text", {"text": "x", "app": "Mail", "element_index": 1}) \
        == "Set [1] in Mail"
    monkeypatch.setattr(targeting, "find", lambda name, role, app: (targeting.Match(
        ax.Element(idx=0, role="AXButton", title=name, value="", enabled=True, x=0, y=0, w=10, h=10),
        "handle", 1000), [], app))
    assert "via AXPress" in bench.call("click_element", {"name": "Save"})

    monkeypatch.setattr(menus, "_OK", True)
    monkeypatch.setattr(menus, "AX", SimpleNamespace(
        AXUIElementPerformAction=lambda _el, _action: 0), raising=False)
    asked: list[int] = []
    monkeypatch.setattr(menus, "_menu_bar_items", lambda pid: asked.append(pid) or ["File"])
    monkeypatch.setattr(menus, "_submenu_items", lambda _el: ["Save"])
    monkeypatch.setattr(menus, "_title", lambda el: el)
    assert bench.call("menu_item", {"path": "File > Save"}) == "Pressed menu File › Save in Mail."
    assert asked == [MAIL["pid"]]       # the working app by now, not the one in front
    assert bench.borrower.runs == 0 and bench.did == [] and bench.mac.log == []


def test_an_element_click_without_app_is_for_the_working_app(bench, monkeypatch) -> None:  # noqa: ANN001
    pids: list[int] = []
    monkeypatch.setattr(ax, "read_tree", lambda **kw: pids.append(kw["pid"]) or [])
    assert "no element named 'Save' in Notes" in bench.call("click_element", {"name": "Save"})
    assert pids == [NOTES["pid"]]


def test_busy_text_reaches_the_model_unchanged(bench) -> None:  # noqa: ANN001
    pauses: list[float] = []
    bench.registry.settle_sleep = pauses.append
    bench.busy()
    for tool, args in (("press_key", {"key": "a"}), ("click", {"element_index": 1}),
                       ("click", {"app": "Safari", **POINT})):
        assert bench.call(tool, args) == ex.BUSY_TEXT
    bench.borrower.set_working_app(None)
    assert bench.call("press_key", {"key": "a"}) == ex.NO_APP_TEXT
    assert pauses == []


@pytest.mark.parametrize("every", [0.1, 0.2, 0.3, 0.45])
def test_a_batch_does_not_type_along_with_the_user(bench, every) -> None:  # noqa: ANN001
    bench.registry.settle_sleep = bench.mac.sleep
    bench.ctx.borrower = Watched(wait_s=0, clock=bench.mac.clock, sleep=bench.mac.sleep)
    bench.ctx.borrower.set_working_app(SAFARI)
    bench.mac.types_every(every)
    results = [bench.call(*(("type_text", {"text": "a"}) if i % 2 else ("press_key", {"key": "a"})))
               for i in range(20)]
    assert len(bench.did) <= 1
    assert results[1:] == [ex.BUSY_TEXT] * 19


def test_stop_in_a_wait_ends_the_call(bench, monkeypatch) -> None:  # noqa: ANN001
    _site_computer_use(bench, monkeypatch)
    for tool, args in (("press_key", {"key": "a"}), ("click", {"app": "Safari", **POINT}),
                       ("computer_use_step", {"instruction": "go"})):
        stop_ctl.reset()
        bench.busy()
        bench.mac.on_sleep = stop_ctl.set_flag
        with pytest.raises(stop_ctl.StopRequested):
            bench.call(tool, args)
    assert bench.did == []


def test_open_app_does_not_activate_in_background_and_sets_the_working_app(
        bench, monkeypatch) -> None:  # noqa: ANN001
    bench.busy()        # opening behind the user's app takes nothing from them
    assert bench.call("open_app", {"name": "Mail"}) == "Opened Mail in the background"
    assert bench.commands == [["open", "-g", "-a", "Mail"]]
    assert bench.borrower.working_app == MAIL
    assert bench.borrower.runs == 0 and bench.mac.log == []

    # The app runs under another name than that of its file.
    code = {"name": "Code", "pid": 50, "bundle": "com.microsoft.VSCode"}
    monkeypatch.setitem(APPS, 50, code)
    monkeypatch.setattr(apps, "bundle_id", lambda name: {
        "Visual Studio Code": "com.microsoft.VSCode"}.get(name, ""))
    bench.call("open_app", {"name": "visual studio code"})
    assert bench.borrower.working_app == code

    # An app that never shows up leaves none, rather than the one before.
    started = bench.mac.now
    assert bench.call("open_app", {"name": "Ghost"}) == (
        "Opened Ghost in the background. It is still starting: name it with app= or open it again "
        "before you type.")
    assert bench.borrower.working_app is None
    assert 0 < bench.mac.now - started <= 5

    def fails(*_a: object, **_kw: object) -> None:
        raise subprocess.CalledProcessError(1, "open", stderr="no such app")

    bench.borrower.set_working_app(NOTES)
    monkeypatch.setattr(apps, "subprocess", _with_run(fails))
    assert bench.call("open_app", {"name": "Mail"}).startswith("Failed to open")
    assert bench.borrower.working_app == NOTES


def test_opening_files_and_addresses_does_not_activate(bench, tmp_path) -> None:  # noqa: ANN001
    bench.busy()
    path = str(tmp_path)
    assert bench.call("open_path", {"path": path}).startswith("Opened")
    assert bench.call("open_url", {"url": "https://example.com"}).startswith("Opened")
    assert bench.call("open_path", {"path": path, "app": "Mail"}).startswith("Opened")
    assert bench.commands == [["open", "-g", path], ["open", "-g", "https://example.com"],
                              ["open", "-g", "-a", "Mail", path]]
    assert bench.borrower.working_app == MAIL
    assert bench.borrower.runs == 0


def test_app_argument_sets_the_working_app(bench, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(ax_actions, "app_handle", lambda _app, _idx: "handle")
    monkeypatch.setattr(ax_actions, "press_handle", lambda _h, label="": "Pressed.")
    monkeypatch.setattr(ex, "user_idle_seconds", lambda: 0.0)
    assert bench.call("click", {"app": "Safari", **POINT}) == ex.BUSY_TEXT
    assert bench.borrower.working_app == NOTES      # it did not work
    monkeypatch.setattr(ex, "user_idle_seconds", bench.mac.idle)
    bench.ctx.elements_app = MAIL
    bench.call("click", {"app": "mail", "element_index": 1})
    assert bench.borrower.working_app == MAIL
    bench.call("click", {"app": "Ghost", "element_index": 1})
    assert bench.borrower.working_app == MAIL
    # Looking at an app is not working in it.
    monkeypatch.setattr(ax, "app_context", lambda _app: {
        "app": "Safari", "pid": 20, "element_count": 0, "elements": [], "rendered": ""})
    bench.call("get_app_context", {"app": "Safari"})
    assert bench.borrower.working_app == MAIL
    bench.call("press_key", {"key": "a"})
    assert bench.mac.log[0] == ("activate", "Mail")


def test_focus_window_raises_without_activating(bench, monkeypatch) -> None:  # noqa: ANN001
    def activating(_pid: int) -> None:
        raise AssertionError("activated the app")

    raised: list[str] = []
    monkeypatch.setattr(windows, "_OK", True)
    monkeypatch.setitem(__import__("sys").modules, "AppKit", SimpleNamespace(
        NSApplicationActivateIgnoringOtherApps=2, NSRunningApplication=SimpleNamespace(
            runningApplicationWithProcessIdentifier_=activating)))
    monkeypatch.setattr(windows, "_windows", lambda pid: [f"window of {pid}"])
    monkeypatch.setattr(windows, "AX", SimpleNamespace(
        AXUIElementPerformAction=lambda win, action: raised.append(f"{action} {win}"),
        AXUIElementSetAttributeValue=lambda *_a: 0), raising=False)
    monkeypatch.setattr(ax, "_copy", lambda _el, _attr: "Inbox")
    bench.busy()
    assert bench.call("focus_window", {"app": "Mail"}) == "Raised the window 'Inbox' of Mail."
    assert raised == ["AXRaise window of 30"]
    assert bench.borrower.working_app == MAIL and bench.borrower.runs == 0

    # Without accessibility only the script is left, and that activates.
    monkeypatch.setattr(windows, "_OK", False)
    assert bench.call("focus_window", {"app": "Mail"}) == ex.BUSY_TEXT
    assert bench.did == []
    bench.still()
    assert bench.call("focus_window", {"app": "Mail"}) == "Focused Mail."
    assert bench.did == [("script", True)]

    # An app that is not running is opened behind the front one.
    monkeypatch.delitem(APPS, 30)
    assert "in the background" in bench.call("focus_window", {"app": "Mail"})
    assert bench.commands == [["open", "-g", "-a", "Mail"]]


@pytest.mark.parametrize(("tool", "args", "what", "working"), [
    ("finder_go_to", {"path": "/tmp"}, "script", FINDER),
    ("safari_open_url", {"url": "https://example.com"}, "script", SAFARI),
    ("mail_compose", {"to": "a@example.com"}, "script", MAIL),
    ("run_applescript", {"source": "beep"}, "script", NOTES),
    ("menu_item", {"path": "File > Save"}, "script", NOTES),
    ("browser_attach", {}, "chrome", NOTES),
    ("quit_app", {"name": "Mail"}, "osascript", NOTES),
    ("shortcuts_run", {"name": "Morning"}, "shortcuts", NOTES),
])
def test_scripts_that_activate_borrow_as_one_action(
        bench, tool, args, what, working) -> None:  # noqa: ANN001
    bench.busy()
    assert bench.call(tool, args) == ex.BUSY_TEXT
    assert bench.did == []
    bench.still()
    assert not bench.call(tool, args).startswith("ERROR")
    assert bench.did == [(what, True)]
    assert bench.borrower.options["needs_app"] is False
    assert bench.borrower.working_app == working
    assert bench.mac.log == []      # nothing was activated for it, and the pointer was not used


def test_computer_use_checks_the_user_again_before_it_acts(bench, monkeypatch) -> None:  # noqa: ANN001
    """The model takes seconds, and the user can come back in them."""
    _site_computer_use(bench, monkeypatch)
    ask = computer_use._call

    def slow(*a: object, **kw: object):  # noqa: ANN202
        bench.mac.now += 5
        bench.mac.last_input = bench.mac.now
        return ask(*a, **kw)

    monkeypatch.setattr(computer_use, "_call", slow)
    assert bench.call("computer_use_step", {"instruction": "go"}) == ex.BUSY_TEXT
    assert bench.did == [("model", True)]       # and no click
    assert bench.mac.front == NOTES             # what is in front is up to the user now


# ---- the browser --------------------------------------------------------------------------

class Page:
    def __init__(self, name: str, log: list) -> None:
        self.name, self.log, self.url = name, log, "https://example.com"

    def is_closed(self) -> bool:
        return False

    def title(self) -> str:
        return self.name

    def bring_to_front(self) -> None:
        self.log.append(f"front {self.name}")

    def goto(self, *_a: object, **_kw: object) -> None:
        self.log.append(f"goto {self.name}")

    def click(self, *_a: object, **_kw: object) -> None:
        self.log.append(f"click {self.name}")

    def fill(self, *_a: object, **_kw: object) -> None:
        self.log.append(f"fill {self.name}")


@pytest.fixture
def chrome(bench, monkeypatch) -> SimpleNamespace:  # noqa: ANN001
    """The user's own Chrome, attached, with two tabs."""
    log: list[tuple[str, bool]] = []

    class Log:
        @staticmethod
        def append(what: str) -> None:
            log.append((what, bench.borrower.inside))

    pages = [Page("zero", Log), Page("one", Log)]

    def new_page() -> Page:
        Log.append("new tab")
        pages.append(Page("new", Log))
        return pages[-1]

    session = browser.BrowserSession(attach_mode="cdp")
    session._browser = SimpleNamespace(contexts=[SimpleNamespace(pages=pages, new_page=new_page)])
    monkeypatch.setattr(browser, "_PLAYWRIGHT_OK", True)
    monkeypatch.setattr(browser, "_session", session)
    return SimpleNamespace(log=log, pages=pages, session=session)


def test_working_in_a_tab_leaves_the_browser_where_it_is(bench, chrome) -> None:  # noqa: ANN001
    bench.busy()
    for tool, args in (("browser_navigate", {"url": "https://example.com"}),
                       ("browser_click", {"selector": "a"}),
                       ("browser_fill", {"selector": "a", "text": "x"})):
        assert not bench.call(tool, {**args, "tab_id": 0}).startswith("ERROR")
    assert chrome.log == [("goto zero", False), ("click zero", False), ("fill zero", False)]
    assert bench.borrower.runs == 0


def test_showing_or_opening_a_tab_borrows(bench, chrome) -> None:  # noqa: ANN001
    calls = [("browser_activate_tab", {"tab_id": 0}), ("browser_new_tab", {})]
    bench.busy()
    assert {bench.call(tool, args) for tool, args in calls} == {ex.BUSY_TEXT}
    chrome.pages.clear()
    assert bench.call("browser_navigate", {"url": "https://example.com"}) == ex.BUSY_TEXT
    assert chrome.log == []
    bench.still()
    bench.call("browser_navigate", {"url": "https://example.com"})
    for tool, args in calls:
        bench.call(tool, args)
    assert chrome.log == [("new tab", True), ("goto new", True), ("front new", True),
                          ("new tab", True)]


def test_a_browser_that_nobody_sees_needs_no_borrow(bench, chrome) -> None:  # noqa: ANN001
    chrome.session.attach_mode = "headless"
    bench.busy()
    assert not bench.call("browser_activate_tab", {"tab_id": 1}).startswith("ERROR")
    assert not bench.call("browser_new_tab", {}).startswith("ERROR")
    assert bench.borrower.runs == 0


# ---- Drive --------------------------------------------------------------------------------

def test_drive_takes_the_lock_where_it_did_before(bench, monkeypatch) -> None:  # noqa: ANN001
    """The Swift effector, the copy fallback and the scripts still run without it."""
    ctx = AgentContext(mode="drive", elements=bench.ctx.elements, marks=bench.ctx.marks)
    bench.busy()        # Drive does not ask
    depth = 0

    class Lock:
        def __enter__(self) -> None:
            nonlocal depth
            depth += 1

        def __exit__(self, *_a: object) -> None:
            nonlocal depth
            depth -= 1

    monkeypatch.setattr(ex, "HID_LOCK", Lock())
    locked: list[bool] = []
    for name in ("click", "type_text", "press_key", "scroll", "drag", "hover"):
        monkeypatch.setattr(kbd, name, lambda *_a, **_kw: locked.append(depth > 0))
    monkeypatch.setattr(applescript, "run_applescript", lambda *_a, **_kw: locked.append(
        depth > 0) or applescript.AppleScriptResult(0, "", ""))

    def run(tool: str, args: dict) -> list[bool]:
        locked.clear()
        assert not bench.registry.dispatch(tool, args, ctx).startswith("ERROR")
        return list(locked)

    for tool, args in (("click", POINT), ("type_text", {"text": "a"}), ("press_key", {"key": "a"}),
                       ("scroll", {"direction": "up"}), ("hover", POINT),
                       ("click_mark", {"mark": 1}),
                       ("drag", {"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4})):
        assert run(tool, args) == [True], tool
    for tool, args in (("run_applescript", {"source": "beep"}), ("finder_go_to", {"path": "/"}),
                       ("menu_item", {"path": "A > B"})):
        assert run(tool, args) == [False], tool
    monkeypatch.setattr(clipboard, "snapshot", lambda: [])
    monkeypatch.setattr(clipboard, "restore", lambda _items: None)
    assert run("get_selected_text", {}) == [False]
    monkeypatch.setattr(reg, "_try_native_effector",
                        lambda _t, _a: locked.append(depth > 0) or "Native.")
    assert run("click", POINT) == [False]
    assert run("type_text", {"text": "a"}) == [False]
    assert bench.mac.log == []


def test_drive_opens_things_in_front_as_before(bench, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    ctx = AgentContext(mode="drive")
    monkeypatch.setattr(reg, "_app_window_ready", lambda *_names: True)
    path = str(tmp_path)
    assert bench.registry.dispatch("open_app", {"name": "Mail"}, ctx) == "Opened Mail"
    bench.registry.dispatch("open_path", {"path": path}, ctx)
    bench.registry.dispatch("open_path", {"path": path, "app": "Mail"}, ctx)
    bench.registry.dispatch("open_url", {"url": "https://example.com"}, ctx)
    assert bench.commands == [["open", "-a", "Mail"], ["open", path],
                              ["open", "-a", "Mail", path], ["open", "https://example.com"]]


# ---- the ways in --------------------------------------------------------------------------

@pytest.fixture
def agent_in(minimal_config, mac, monkeypatch):  # noqa: ANN001, ANN201, F811
    """An agent in a mode. ``had`` is the borrower that each call had."""
    def make(in_mode: str, **cfg):  # noqa: ANN003, ANN202
        minimal_config.raw["agent"].update(
            {"max_steps": 6, "narrate": False, "verify_screenshots": "off", "mode": in_mode, **cfg})
        agent = Agent(minimal_config, hud=None)
        agent.had = []

        def dispatch(name: str, _args: dict, ctx: AgentContext, **_kw: object) -> str:
            agent.had.append(ctx.borrower)
            return f"did {name}"

        monkeypatch.setattr(agent.registry, "dispatch", dispatch)
        agent.world.refresh = lambda force=False: {}
        agent.world.verify = lambda expected, observation: True
        agent.say = lambda text: None
        agent.router.route = lambda *_a, **_kw: RouteDecision(
            tier=RouteTier.CLOUD_FRONTIER, reason="test")
        return agent
    return make


def _one_key(agent) -> str:  # noqa: ANN001
    return drive(agent, StreamingClient(Reply(("press_key", {"key": "a"})), Reply(DONE)))


def test_drive_run_has_no_borrower(agent_in) -> None:  # noqa: ANN001
    agent = agent_in("drive")
    _one_key(agent)
    assert agent.had == [None]
    assert AgentContext().borrower is None


def test_background_run_has_a_borrower_for_the_front_app(agent_in, mac) -> None:  # noqa: ANN001, F811
    agent = agent_in("background", background_wait_s=7)
    _one_key(agent)
    first = agent.had[0]
    assert isinstance(first, ex.Borrower) and first.working_app == SAFARI
    assert first._wait_s == 7 and first.notify == agent.ctx.notify
    mac.front = {"name": "Aether", "pid": 9, "bundle": "dev.aether.macos"}
    _one_key(agent)
    assert agent.had[1] is not first and agent.had[1].working_app is None


def test_a_borrow_ends_with_its_run(agent_in, mac) -> None:  # noqa: ANN001, F811
    """A tool that still waits when the run is over must not act for it."""
    agent = agent_in("background")
    _one_key(agent)
    with pytest.raises(stop_ctl.StopRequested):
        agent.had[0].run(mac.act)
    assert mac.log == []


def test_typing_is_judged_by_the_working_app(agent_in, mac, monkeypatch) -> None:  # noqa: ANN001, F811
    """What is typed lands in the working app, whatever is in front of the user."""
    monkeypatch.setitem(APPS, 60, {"name": "Terminal", "pid": 60, "bundle": "x"})
    agent = agent_in("background")
    agent.ctx.borrower = ex.new_borrower(1)
    agent.focus.seed("Safari")
    assert agent._focus_for("type_text", {}).surface == "other"
    agent.ctx.borrower.set_working_app({"name": "Terminal", "pid": 60, "bundle": "x"})
    assert agent._focus_for("type_text", {}).surface == "command"


def test_background_is_not_judged_by_the_users_screen(agent_in) -> None:  # noqa: ANN001
    """The app is not in front, so an unchanged screen says nothing."""
    began: list[object] = []
    for in_mode, front, expected in (("drive", "Safari", 2), ("background", "Safari", 0),
                                     ("background", "Notes", 1)):
        agent = agent_in(in_mode)
        agent.world.frontmost_app = front
        if in_mode == "background":
            agent.ctx.borrower = ex.Borrower(wait_s=1)
            agent.ctx.borrower.set_working_app(NOTES)
        began.clear()
        agent.world.begin_action_verification = began.append
        for name, args in (("press_key", {"key": "a"}), ("open_app", {"name": "Mail"})):
            asyncio.run(agent._execute_call(name, args, step=1, rid="t"))
        assert len(began) == expected, (in_mode, front)


@pytest.fixture
def doors(bench, sidecar_client, monkeypatch, tmp_path):  # noqa: ANN001, ANN201
    """``mcp(tool, args)`` and ``replay(*steps)`` over HTTP, with the real handlers."""
    cfg = Config(raw={"mcp_server": {"enabled": True, "expose_tools": [
        "press_key", "open_app", "type_text", "click", "get_screen_context"]},
                      "agent": {}})
    ctx = AgentContext()
    monkeypatch.setattr(mcp_server, "load_config", lambda **_kw: cfg)
    monkeypatch.setattr(mcp_server, "_registry", lambda: bench.registry)
    monkeypatch.setattr(mcp_server, "_ctx", ctx)
    monkeypatch.setattr(mcp_server, "_working_app", None)
    monkeypatch.setattr(mcp_server.AuditLog, "get", lambda **_kw: SimpleNamespace(
        record=lambda *_a, **_kw: None))
    monkeypatch.setattr(server, "load_config", lambda **_kw: cfg)
    monkeypatch.setattr(reg, "DEFAULT_REGISTRY", bench.registry)
    monkeypatch.setattr(server, "_skill_store", lambda: SkillStore(tmp_path / "skills.db"))
    # The borrowers that the doors make run on the fake clock.
    monkeypatch.setattr(ex, "Borrower", functools.partial(
        ex.Borrower, clock=bench.mac.clock, sleep=bench.mac.sleep))

    def mcp(tool: str, args: dict) -> tuple[str, bool]:
        result = sidecar_client.post("/mcp", json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": args}}).json()["result"]
        return result["content"][0]["text"], result["isError"]

    def replay(*steps: tuple[str, dict]) -> dict:
        store = SkillStore(tmp_path / "skills.db")
        skill = store.distill_from_trace(
            f"skill with {len(steps)} steps",
            [*({"tool": t, "args": a} for t, a in steps), {"tool": "finish", "args": {}}])
        store.close()
        return sidecar_client.post(f"/skills/{skill}/replay",
                                   json={"via_orchestrator": False,
                                         "args": {"param1": "Notes"}}).json()

    return SimpleNamespace(mcp=mcp, replay=replay, ctx=ctx)


KEY = ("press_key", {"key": "a"})


def test_mcp_and_replay_never_wait(bench, doors) -> None:  # noqa: ANN001
    mode.store("background")
    bench.busy()
    now = bench.mac.now
    assert not doors.mcp("open_app", {"name": "Notes"})[1]
    assert doors.mcp(*KEY) == (ex.BUSY_TEXT, True)
    body = doors.replay(("open_app", {"name": "Notes"}), KEY)
    assert (body["success"], body["error"]) == (False, ex.BUSY_TEXT)
    assert bench.did == [("open", False)] * 2 and bench.mac.now == now


def test_mcp_keeps_its_working_app_between_calls(bench, doors, monkeypatch) -> None:  # noqa: ANN001
    mode.store("background")
    typed: list[str] = []
    monkeypatch.setattr(kbd, "type_text", lambda text: typed.append(
        f"{text} in {bench.mac.front['name']}"))
    hello = ("type_text", {"text": "hello"})
    # What the user has in front is never taken for it.
    assert doors.mcp(*hello) == (ex.NO_APP_TEXT, True)
    assert doors.mcp("open_app", {"name": "Notes"}) == ("Opened Notes in the background", False)
    assert doors.mcp(*hello) == ("Typed 5 characters.", False)
    assert doors.ctx.borrower is None
    bench.mac.front = dict(MAIL)
    doors.mcp(*hello)
    assert typed == ["hello in Notes"] * 2 and bench.mac.front == MAIL

    # Acting on another app replaces it, looking and Drive do not.
    _reads(monkeypatch, bench)
    assert "Working app: Notes" in doors.mcp("get_screen_context", {})[0]
    mode.store("drive")
    monkeypatch.setattr(ax, "screen_context", lambda **_kw: {
        "frontmost_app": "Mail", "elements": [], "element_count": 0, "rendered": ""})
    doors.mcp("get_screen_context", {})
    mode.store("background")
    doors.mcp(*hello)
    assert typed[-1] == "hello in Notes"
    bench.mac.front = dict(SAFARI)
    assert not doors.mcp("click", {"app": "Safari", **POINT})[1]
    assert doors.mcp(*hello) == (ex.BUSY_TEXT, True)    # too soon after the click to know
    bench.mac.sleep(1)
    doors.mcp(*hello)
    assert typed[-1] == "hello in Safari"

    # One that is gone is not replaced by what is in front.
    monkeypatch.delitem(APPS, SAFARI["pid"])
    bench.mac.front = dict(MAIL)
    assert doors.mcp(*hello) == (ex.NO_APP_TEXT, True)


def test_a_new_mcp_client_starts_without_an_app(bench, doors, sidecar_client) -> None:  # noqa: ANN001
    mode.store("background")
    doors.mcp("open_app", {"name": "Notes"})
    assert doors.mcp(*KEY) == ("Pressed a.", False)
    sidecar_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                      "params": {}})
    bench.still()
    assert doors.mcp(*KEY) == (ex.NO_APP_TEXT, True)


def test_a_failure_leaves_no_borrower_for_a_later_drive_call(doors, monkeypatch) -> None:  # noqa: ANN001
    def broken(_pid: int) -> bool:
        raise OSError("no process list")

    mode.store("background")
    doors.mcp("open_app", {"name": "Notes"})
    monkeypatch.setattr(ex, "_is_running", broken)
    with pytest.raises(OSError, match="no process list"):
        doors.mcp("open_app", {"name": "Notes"})
    assert doors.ctx.borrower is None


def test_replay_keeps_its_working_app_for_all_steps(bench, doors, monkeypatch) -> None:  # noqa: ANN001
    mode.store("background")
    typed: list[str] = []
    monkeypatch.setattr(kbd, "press_key", lambda key, modifiers=None: typed.append(
        f"{key} in {bench.mac.front['name']}"))
    assert doors.replay(KEY)["error"] == ex.NO_APP_TEXT
    body = doors.replay(("open_app", {"name": "Notes"}), KEY, KEY)
    assert body["error"] is None
    assert bench.commands[-1] == ["open", "-g", "-a", "Notes"]
    assert typed == ["a in Notes"] * 2 and bench.mac.front == SAFARI
    assert doors.replay(KEY)["error"] == ex.NO_APP_TEXT     # the next replay starts anew


def test_mcp_and_replay_in_drive_do_not_borrow(bench, doors) -> None:  # noqa: ANN001
    mode.store("drive")
    bench.busy()
    assert doors.mcp(*KEY) == ("Pressed a.", False)
    assert doors.replay(KEY)["success"]
    assert bench.mac.log == []


def test_an_instant_command_never_borrows() -> None:
    """Its context has none, and none is made for it: in Background it acts at once."""
    from sidecar import instant_api

    runner = instant_api._build(Config(raw={}), instant_api._Hooks(lambda: False, lambda: None))
    assert runner._ctx.borrower is None


# ---- whose target is it -------------------------------------------------------------------------

def _reads(monkeypatch, bench: Bench) -> list[str]:  # noqa: ANN001
    """``ax.app_context`` with one element, called by the app's name. Returns what was read."""
    read: list[str] = []

    def app_context(name: str) -> dict:
        read.append(name)
        app = next(a for a in APPS.values() if a["name"] == name)
        return {"app": name, "pid": app["pid"], "bundle_id": app["bundle"], "active": False, "element_count": 1,
                "rendered": f"[1] {name} button",
                "elements": [{"idx": 1, "x": 0, "y": 0, "w": 20, "h": 20, "title": f"{name} OK"}]}

    monkeypatch.setattr(ax, "app_context", app_context)
    monkeypatch.setattr(ax_actions, "app_handle", lambda app, _idx: f"handle of {app}")
    monkeypatch.setattr(ax_actions, "press_handle", lambda h, label="": f"Pressed the {h}")
    monkeypatch.setattr(ax_actions, "set_value_handle", lambda h, _v, label="": f"Set the {h}")
    return read


@pytest.mark.parametrize(("tool", "args"), [
    ("click", {"element_index": 1}), ("click", {"element_index": 1, "double": True}),
    ("type_text", {"text": "a", "element_index": 1}), ("hover", {"element_index": 1}),
    ("scroll", {"direction": "down", "element_index": 1}), ("click_mark", {"mark": 1}),
    ("drag", {"from_index": 1, "to_x": 3, "to_y": 4}),
])
def test_a_target_from_another_app_is_refused(bench, monkeypatch, tool, args) -> None:  # noqa: ANN001
    _reads(monkeypatch, bench)
    bench.ctx.elements_app = bench.ctx.marks_app = SAFARI
    assert bench.call(tool, args) == (
        "ERROR: not done. That target was read from Safari, not from Notes. "
        "Read Notes with get_app_context first.")
    bench.ctx.elements_app = bench.ctx.marks_app = None
    assert "read from another app, not from Notes" in bench.call(tool, args)
    assert bench.did == [] and bench.mac.log == []


def test_reading_the_working_app_makes_its_indexes_good(bench, monkeypatch) -> None:  # noqa: ANN001
    _reads(monkeypatch, bench)
    bench.call("get_app_context", {"app": "Mail"})
    assert "read from Mail, not from Notes" in bench.call("click", {"element_index": 1})
    assert bench.call("click", {"element_index": 1, "app": "Mail"}) == "Pressed the handle of Mail"
    bench.call("get_app_context", {"app": "Notes"})
    bench.borrower.set_working_app(NOTES)
    assert bench.call("click", {"element_index": 1}) == "Pressed the handle of Notes"
    out = bench.call("click", {"element_index": 1, "label": "Delete"})
    assert out.startswith("ERROR: element [1] is now 'Notes OK', not 'Delete'")
    assert "get_app_context" in out
    assert bench.call("click", {"element_index": 9}).startswith("ERROR")


def test_indexes_after_the_app_was_started_again(bench, monkeypatch) -> None:  # noqa: ANN001
    _reads(monkeypatch, bench)
    bench.call("get_app_context", {"app": "Notes"})
    monkeypatch.setitem(APPS, 11, {**NOTES, "pid": 11})
    monkeypatch.delitem(APPS, 10)
    # What was read from the old one is gone. After one new read it works.
    assert bench.call("click", {"element_index": 1}) == (
        "ERROR: not done. Notes was started again since that target was read. "
        "Read Notes with get_app_context again.")
    bench.call("get_app_context", {"app": "Notes"})
    assert bench.call("click", {"element_index": 1}) == "Pressed the handle of Notes"
    assert bench.borrower.working_app["pid"] == 11


def test_marks_remember_the_app_they_were_drawn_on(bench, monkeypatch) -> None:  # noqa: ANN001
    mark = background.ax.Element(idx=0, role="AXButton", title="Reload", value="", enabled=True,
                                 x=1, y=1, w=20, h=20)
    monkeypatch.setattr(ax, "read_tree", lambda **_kw: [mark])
    monkeypatch.setattr("aether.tools.targeting_tools.draw_marks", lambda *_a: "marks.png")
    assert "Numbered 1" in bench.call("mark_screen", {"include_text": False})
    assert "read from Safari, not from Notes" in bench.call("click_mark", {"mark": 1})
    bench.mac.front = dict(NOTES)
    bench.call("mark_screen", {"include_text": False})
    assert bench.call("click_mark", {"mark": 1}).startswith("Clicked mark 1")


@pytest.mark.parametrize(("tool", "args"), [
    ("click", POINT), ("hover", POINT), ("scroll", {"direction": "down", **POINT}),
    ("drag", {"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4}),
    ("drag", {"from_index": 1, "to_x": 3, "to_y": 4}),
])
def test_coordinates_need_the_working_app_in_front(bench, tool, args) -> None:  # noqa: ANN001
    assert bench.call(tool, args) == (
        "ERROR: not done. In Background a target by coordinates needs Notes in front. "
        "Use click_element with a name, or an element index from get_app_context.")
    assert bench.did == [] and bench.mac.log == []
    bench.mac.front = dict(NOTES)
    assert not bench.call(tool, args).startswith("ERROR")


def test_coordinates_with_an_app_are_for_that_app(bench) -> None:  # noqa: ANN001
    assert "needs Mail in front" in bench.call("click", {"app": "Mail", **POINT})
    bench.mac.front = dict(MAIL)
    assert bench.call("click", {"app": "Mail", **POINT}) == "Clicked at (1, 2) in Mail."


def _seen_in_front(bench: Bench, monkeypatch) -> list[str]:  # noqa: ANN001
    """The app that was in front at each look."""
    seen: list[str] = []
    cap = screen.capture()
    monkeypatch.setattr(screen, "capture", lambda *_a, **_kw: seen.append(
        bench.mac.front["name"]) or cap)
    return seen


def test_click_text_looks_and_clicks_in_one_borrow(bench, monkeypatch) -> None:  # noqa: ANN001
    _site_text(bench, monkeypatch)
    seen = _seen_in_front(bench, monkeypatch)
    bench.busy()
    assert bench.call("click_text", {"text": "Save"}) == ex.BUSY_TEXT
    assert seen == []
    bench.still()
    assert bench.call("click_text", {"text": "Save"}).startswith("Clicked 'Save'")
    assert seen == ["Notes"] and bench.did == [("click", True)]
    assert bench.mac.log == [("activate", "Notes"), ("activate", "Safari"), ("move", 5.0, 6.0)]

    # The guard judges what is in the working app, and then nothing is clicked.
    bench.did.clear()
    region = SimpleNamespace(x=0.0, y=0.0, w=10.0, h=10.0)
    monkeypatch.setattr(ocr, "find_text", lambda _p, _t: [
        SimpleNamespace(line="Empty Trash", start=0, match="Trash", region=region)])
    assert "needs confirmation" in bench.call("click_text", {"text": "Trash"})
    assert bench.did == [] and bench.mac.front == SAFARI


@pytest.mark.parametrize(("tool", "args"), [
    ("click_text", {"text": "Save"}), ("click_described", {"description": "the button"})])
def test_a_user_who_comes_back_during_the_look_stops_the_click(
        bench, monkeypatch, tool, args) -> None:  # noqa: ANN001
    _site_text(bench, monkeypatch)
    seen: list[str] = []

    def look() -> None:
        seen.append(bench.mac.front["name"])
        bench.mac.sleep(2)
        bench.mac.last_input = bench.mac.now

    cap = screen.capture()
    monkeypatch.setattr(screen, "capture", lambda *_a, **_kw: look() or cap)
    bench.ctx.locate = lambda _d: look() or SimpleNamespace(
        x=1.0, y=2.0, element_label="", source="grounder")
    assert bench.call(tool, args) == ex.BUSY_TEXT
    assert seen == ["Notes"] and bench.did == []
    assert bench.mac.log == [("activate", "Notes")]


def test_the_screen_is_that_of_the_working_app(bench, monkeypatch) -> None:  # noqa: ANN001
    read = _reads(monkeypatch, bench)
    bench.ctx.elements_app = None
    assert bench.call("get_screen_context", {}) \
        == "Working app: Notes (1 elements)\n[1] Notes button"
    assert read == ["Notes"]
    assert bench.ctx.elements_app == NOTES
    assert bench.call("click", {"element_index": 1}) == "Pressed the handle of Notes"
    # Without a working app it is what is in front, to look at only.
    bench.borrower.set_working_app(None)
    monkeypatch.setattr(ax, "screen_context", lambda **_kw: {
        "frontmost_app": "Safari", "elements": [{"idx": 1}], "element_count": 1, "rendered": "x"})
    assert bench.call("get_screen_context", {}).startswith("Frontmost app: Safari")
    for tool, args in (("click", {"element_index": 1}), ("click_element", {"name": "OK"}),
                       ("menu_item", {"path": "A > B"}), ("get_selected_text", {})):
        assert bench.call(tool, args) == ex.NO_APP_TEXT, tool


def test_the_selection_is_that_of_the_working_app(bench, monkeypatch) -> None:  # noqa: ANN001
    def system_wide() -> None:
        raise AssertionError("read the user's app")

    monkeypatch.setattr(system, "_OK", True)
    monkeypatch.setattr(system, "AX", SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: f"app {pid}",
        AXUIElementCreateSystemWide=system_wide), raising=False)
    monkeypatch.setattr(ax, "_copy", lambda el, attr: {
        "AXFocusedUIElement": f"field of {el}", "AXSelectedText": f"text in {el}"}.get(attr, ""))
    bench.busy()
    assert "text in field of app 10" in bench.call("get_selected_text", {})


# ---- which app it is ---------------------------------------------------------------------------

def test_the_working_app_is_matched_exactly(bench, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setitem(APPS, 50, {"name": "Xcode", "pid": 50, "bundle": "com.apple.dt.Xcode"})
    bench.call("open_app", {"name": "Code"})
    assert bench.borrower.working_app is None
    bench.borrower.set_working_app(NOTES)
    assert bench.call("click", {"app": "Code", **POINT}) == "ERROR: app not running: Code"
    assert bench.call("click_element", {"app": "Code", "name": "x"}) \
        == "ERROR: app not running: Code"
    assert bench.borrower.working_app == NOTES
    bench.call("open_app", {"name": "com.apple.dt.xcode"})
    assert bench.borrower.working_app["name"] == "Xcode"


def test_what_opens_a_url_or_file_is_the_working_app(bench, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    opens = {"https://example.com": SAFARI["bundle"], str(tmp_path): FINDER["bundle"]}
    monkeypatch.setattr(system, "default_app", lambda target: opens.get(target, ""))
    bench.call("open_url", {"url": "https://example.com"})
    assert bench.borrower.working_app == SAFARI
    bench.call("open_path", {"path": str(tmp_path)})
    assert bench.borrower.working_app == FINDER
    bench.call("open_url", {"url": "strange:thing"})        # not known: none, not the one before
    assert bench.borrower.working_app is None
    assert bench.call("press_key", {"key": "a"}) == ex.NO_APP_TEXT
    bench.borrower.set_working_app(NOTES)
    assert bench.call("open_path", {"path": "/no/such/file"}).startswith("ERROR")
    assert bench.borrower.working_app == NOTES


def test_a_slow_launch_says_what_to_do(bench, monkeypatch, tmp_path) -> None:  # noqa: ANN001
    hint = " It is still starting: name it with app= or open it again before you type."
    monkeypatch.setattr(system, "default_app", lambda target: "com.example.slow")
    path = str(tmp_path)
    assert bench.call("open_path", {"path": path}) == f"Opened {path}." + hint
    assert bench.call("open_path", {"path": path, "app": "Slow"}) == f"Opened {path} in Slow." + hint
    assert bench.call("open_url", {"url": "https://a.b"}) == "Opened https://a.b." + hint
    monkeypatch.setattr(system, "default_app", lambda target: "")     # not known what opened it
    assert bench.call("open_url", {"url": "https://a.b"}) == "Opened https://a.b."


def test_the_event_loop_does_not_wait_for_an_app(bench, monkeypatch) -> None:  # noqa: ANN001
    def waits(*_a: object, **_kw: object) -> None:
        raise AssertionError("waited on the event loop")

    monkeypatch.setattr(background, "wait_until", waits)
    monkeypatch.setattr(reg, "wait_until", waits)
    b = ex.Borrower(wait_s=0, clock=bench.mac.clock, sleep=bench.mac.sleep)
    bench.ctx.borrower, now = b, bench.mac.now
    bench.call("open_app", {"name": "Mail"})
    assert b.working_app == MAIL
    bench.call("open_app", {"name": "Ghost"})
    assert b.working_app is None and bench.mac.now == now


def test_no_handler_acts_in_background_without_a_borrower(bench, monkeypatch) -> None:  # noqa: ANN001
    bench.ctx.borrower = None
    monkeypatch.setattr(ax_actions, "can_press", lambda _i: True)
    monkeypatch.setattr(ax_actions, "press_element", bench.note("press"))
    for tool, args in (("click", {"element_index": 1}), ("type_text", {"text": "a"}),
                       ("press_key", {"key": "a"}), ("scroll", {"direction": "down"}),
                       ("click_element", {"name": "OK"}), ("menu_item", {"path": "A > B"}),
                       ("open_app", {"name": "Mail"}), ("open_url", {"url": "https://a.b"}),
                       ("open_path", {"path": "/"}), ("focus_window", {"app": "Mail"}),
                       ("finder_go_to", {"path": "/"}), ("get_selected_text", {})):
        assert bench.call(tool, args) == ex.NO_BORROWER_TEXT, tool
    assert bench.did == [] and bench.commands == []


def test_a_drive_run_goes_on_after_a_switch_to_background(bench, monkeypatch) -> None:  # noqa: ANN001
    mode.store("background")
    ctx = AgentContext(mode="drive", elements=bench.ctx.elements)
    monkeypatch.setattr(clipboard, "snapshot", lambda: [])
    monkeypatch.setattr(clipboard, "restore", lambda _items: None)
    for tool, args in (("press_key", {"key": "a"}), ("menu_item", {"path": "A > B"}),
                       ("get_selected_text", {}), ("click", POINT)):
        assert not bench.registry.dispatch(tool, args, ctx).startswith("ERROR"), tool
    assert len(bench.did) == 4


def test_drive_scroll_reads_the_window_once(bench, monkeypatch) -> None:  # noqa: ANN001
    reads: list[int] = []
    monkeypatch.setattr(ax, "focused_window_frame", lambda: reads.append(1))
    bench.registry.dispatch("scroll", {"direction": "down"}, AgentContext(mode="drive"))
    assert len(reads) == 1


# ---- what the model is told -----------------------------------------------------------------

NOTE = ("Mode: Background. The user may be using another app. You are working in {where}. "
        "Targets taken from a screenshot may belong to the user's app.")
IN_NOTES = NOTE.format(
    where="Notes; read it with get_app_context and act by element name or index")
NOWHERE = NOTE.format(where="no app yet; open or focus one first")


@pytest.mark.parametrize("stable", ["on", "off"])
def test_the_model_is_told_the_working_app_at_every_step(
        agent_in, mac, monkeypatch, stable) -> None:  # noqa: ANN001, F811
    mac.front = {"name": "Aether", "pid": 9, "bundle": "dev.aether.macos"}
    agent = agent_in("background", stable_prompt=stable)

    def dispatch(_name: str, _args: dict, ctx: AgentContext, **_kw: object) -> str:
        ctx.borrower.set_working_app(NOTES)
        return "did it"

    monkeypatch.setattr(agent.registry, "dispatch", dispatch)
    sent: list[str] = []
    real = agent._request

    async def request(*a: object, **kw: object):  # noqa: ANN202
        system, messages = await real(*a, **kw)
        sent.append(system + str(messages))
        return system, messages

    monkeypatch.setattr(agent, "_request", request)
    drive(agent, StreamingClient(Reply(("press_key", {"key": "a"})),
                                 Reply(("press_key", {"key": "b"})), Reply(DONE)))
    assert [NOWHERE in s.replace("\\'", "'") for s in sent] == [True, False, False]
    assert [IN_NOTES in s.replace("\\'", "'") for s in sent] == [False, True, True]

    sent.clear()
    agent = agent_in("drive", stable_prompt=stable)
    monkeypatch.setattr(agent.registry, "dispatch", lambda *_a, **_kw: "did it")
    real = agent._request
    monkeypatch.setattr(agent, "_request", request)
    _one_key(agent)
    assert sent and not any("Mode:" in s for s in sent)
