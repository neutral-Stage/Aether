"""Settle pauses: wait_until, the pause in Registry.dispatch, open_app's wait."""
from __future__ import annotations

import functools
from types import SimpleNamespace

import pytest

import aether.tools.desktop_tools as dt
import aether.tools.registry as reg
import aether.tools.targeting_tools as tt
from aether.core import fast_router
from aether.effectors import settle
from aether.tools.registry import AgentContext, Registry, build_default_registry


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def wait(self, check, **kw):  # noqa: ANN001, ANN003
        return settle.wait_until(check, sleep=self.sleep, clock=self.clock, **kw)


def test_wait_until_returns_as_soon_as_check_holds() -> None:
    t = FakeTime()
    assert t.wait(lambda: t.now >= 0.10, timeout=1.0, hold=0.2) is True
    assert 0.30 <= t.now <= 0.30 + 2 * 0.03
    assert all(0 < s <= 0.03 + 1e-9 for s in t.slept)


def test_wait_until_without_hold_returns_on_the_first_true_check() -> None:
    t = FakeTime()
    assert t.wait(lambda: True, timeout=1.0) is True
    assert t.slept == []


def test_wait_until_times_out() -> None:
    t = FakeTime()
    assert t.wait(lambda: False, timeout=1.0) is False
    assert t.now == pytest.approx(1.0)


def test_wait_until_hold_restarts_when_check_flips_back() -> None:
    t = FakeTime()

    def check() -> bool:
        return t.now < 0.10 or t.now >= 0.20

    assert t.wait(check, timeout=1.0, hold=0.2) is True
    assert t.now >= 0.40


def test_wait_until_treats_a_raising_check_as_false() -> None:
    t = FakeTime()

    def check() -> bool:
        raise RuntimeError("no accessibility")

    assert t.wait(check, timeout=0.5) is False
    assert t.now == pytest.approx(0.5)


def _registry_with(result, pause: float = 0.2) -> tuple[Registry, list[float]]:  # noqa: ANN001
    r = Registry()

    def handler(_args, _ctx):  # noqa: ANN001, ANN202
        if isinstance(result, Exception):
            raise result
        return result

    r.register(reg.ToolSpec(name="t", json_schema={}, permission="input",
                            impact="reversible", handler=handler, settle=pause))
    pauses: list[float] = []
    r.settle_sleep = pauses.append
    return r, pauses


def test_dispatch_pauses_after_a_ui_tool() -> None:
    r, pauses = _registry_with("Pressed a.")
    assert r.dispatch("t", {}, AgentContext()) == "Pressed a."
    assert pauses == [0.2]


def test_dispatch_without_settle_does_not_pause() -> None:
    r, pauses = _registry_with("Pressed a.")
    r.dispatch("t", {}, AgentContext(), settle=False)
    assert pauses == []


@pytest.mark.parametrize("result", ["ERROR: x", "Failed to open x", "Unknown tool: x",
                                    RuntimeError("boom")])
def test_dispatch_does_not_pause_after_an_error(result) -> None:  # noqa: ANN001
    r, pauses = _registry_with(result)
    r.dispatch("t", {}, AgentContext())
    assert pauses == []


def test_dynamic_tools_do_not_pause() -> None:
    r = Registry()
    r.register_dynamic(name="d", description="", json_schema={}, permission="none",
                       impact="read", handler=lambda _a, _c: "ok")
    assert r.get("d").settle == 0.0


def test_ui_tools_declare_their_old_pauses() -> None:
    r = build_default_registry()
    declared = {s.name: s.settle for s in r.all_specs() if s.settle}
    assert declared == {
        "press_key": 0.2, "click": 0.3, "scroll": 0.25, "drag": 0.3,
        "menu_item": 0.4, "focus_window": 0.4, "click_element": 0.3,
        "click_text": 0.3, "click_mark": 0.3, "click_described": 0.3,
    }


def test_handlers_no_longer_sleep_themselves(monkeypatch) -> None:  # noqa: ANN001
    def no_sleep(seconds: float) -> None:
        raise AssertionError(f"handler slept {seconds}")

    # The handlers' own ``time``, not the shared module: other threads sleep too.
    for module in (reg, dt):
        monkeypatch.setattr(module, "time", SimpleNamespace(sleep=no_sleep))
    monkeypatch.setattr(reg.kbd, "press_key", lambda *a, **k: None)
    monkeypatch.setattr(reg.kbd, "click", lambda *a, **k: None)
    monkeypatch.setattr(reg.kbd, "scroll", lambda **k: None)
    monkeypatch.setattr(reg.kbd, "drag", lambda *a, **k: None)
    monkeypatch.setattr(reg, "_try_native_effector", lambda tool, args: None)
    monkeypatch.setattr(dt.menus, "press_menu_item", lambda path, app=None: "Pressed menu.")
    monkeypatch.setattr(dt.windows, "focus_window", lambda app, title_contains=None: "Focused.")
    monkeypatch.setattr(tt.targeting, "click_element", lambda name, **k: "Clicked.")
    ctx = AgentContext(marks={1: {"x": 1.0, "y": 2.0, "label": "OK"}})
    point = {"x": 1, "y": 2}

    assert reg._h_press_key({"key": "a"}, ctx) == "Pressed a."  # noqa: SLF001
    assert "Clicked" in reg._h_click(point, ctx)  # noqa: SLF001
    assert "Scrolled" in dt._h_scroll({"direction": "down", **point}, ctx)  # noqa: SLF001
    drag = {"from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4}
    assert "Dragged" in dt._h_drag(drag, ctx)  # noqa: SLF001
    assert dt._h_menu_item({"path": "A > B"}, ctx) == "Pressed menu."  # noqa: SLF001
    assert dt._h_focus_window({"app": "Notes"}, ctx) == "Focused."  # noqa: SLF001
    assert tt._h_click_element({"name": "OK"}, ctx) == "Clicked."  # noqa: SLF001
    assert "Clicked mark 1" in tt._h_click_mark({"mark": 1}, ctx)  # noqa: SLF001


def _fake_open_app(monkeypatch, t: FakeTime) -> None:  # noqa: ANN001
    monkeypatch.setattr(reg.app_ctl, "open_app", lambda name: f"Opened {name}")
    monkeypatch.setattr(reg, "wait_until",
                        functools.partial(settle.wait_until, sleep=t.sleep, clock=t.clock))


def test_open_app_returns_when_the_window_is_there(monkeypatch) -> None:  # noqa: ANN001
    t = FakeTime()
    _fake_open_app(monkeypatch, t)
    asked: list[str] = []
    monkeypatch.setattr(reg, "_app_window_ready", lambda name: asked.append(name) or True)
    assert reg._h_open_app({"name": "Notes"}, AgentContext()) == "Opened Notes"  # noqa: SLF001
    assert set(asked) == {"Notes"}
    assert 0.2 <= t.now <= 0.2 + 0.03


def test_open_app_still_waits_at_most_a_second(monkeypatch) -> None:  # noqa: ANN001
    t = FakeTime()
    _fake_open_app(monkeypatch, t)
    monkeypatch.setattr(reg, "_app_window_ready", lambda name: False)
    reg._h_open_app({"name": "Notes"}, AgentContext())  # noqa: SLF001
    assert t.now == pytest.approx(1.0)


@pytest.mark.parametrize(("asked", "front", "waited"), [
    ("chrome", "Google Chrome", 0.2),     # the app that the spoken name stands for
    ("code", "Code", 0.2),                # a name the app goes by, whatever its file is called
    ("chrome", "Safari", 1.0),
    ("Notes", "Notes", 0.2),              # not in the list of installed apps
])
def test_open_app_knows_the_app_behind_a_spoken_name(
        monkeypatch, asked, front, waited) -> None:  # noqa: ANN001
    t = FakeTime()
    _fake_open_app(monkeypatch, t)
    monkeypatch.setattr(fast_router, "installed_apps", lambda: {
        "google chrome": "Google Chrome", "visual studio code": "Visual Studio Code"})
    monkeypatch.setattr(reg.ax, "frontmost_app", lambda: {"name": front, "pid": 7})
    monkeypatch.setattr(reg.ax, "focused_window_title", lambda pid: "")
    reg._h_open_app({"name": asked}, AgentContext())  # noqa: SLF001
    assert t.now == pytest.approx(waited, abs=0.03)


@pytest.mark.parametrize(("front", "title", "frame", "ready"), [
    ("Notes", "", None, True),                     # untitled window
    ("Notes", None, (0.0, 0.0, 10.0, 10.0), True),  # title unreadable, frame is
    ("Notes", None, None, False),                  # no window yet
    ("Safari", "Start", (0.0, 0.0, 10.0, 10.0), False),  # another app in front
])
def test_app_window_ready(monkeypatch, front, title, frame, ready) -> None:  # noqa: ANN001
    monkeypatch.setattr(reg.ax, "frontmost_app", lambda: {"name": front, "pid": 7})
    monkeypatch.setattr(reg.ax, "focused_window_title", lambda pid: title)
    monkeypatch.setattr(reg.ax, "focused_window_frame", lambda: frame)
    assert reg._app_window_ready("notes") is ready  # noqa: SLF001


# ---- each click path keeps the pause it had -----------------------------------

_ELEMENT = {"idx": 0, "x": 10, "y": 20, "w": 4, "h": 4}


def _click_rig(monkeypatch, *, axpress: bool = False,  # noqa: ANN001
               native: str | None = None) -> tuple[Registry, list[float]]:
    def no_sleep(seconds: float) -> None:
        raise AssertionError(f"handler slept {seconds}")

    r = build_default_registry()
    pauses: list[float] = []
    r.settle_sleep = pauses.append
    monkeypatch.setattr(reg, "time", SimpleNamespace(sleep=no_sleep))     # not the shared module
    monkeypatch.setattr(reg.kbd, "click", lambda *a, **k: None)
    monkeypatch.setattr(reg, "_try_native_effector", lambda tool, args: native)
    monkeypatch.setattr(reg.ax_actions, "can_press", lambda i: axpress)
    monkeypatch.setattr(reg.ax_actions, "press_element", lambda i: "AXPress on element [0].")
    monkeypatch.setattr(reg.ax_actions, "app_handle", lambda app, i: "handle")
    monkeypatch.setattr(reg.ax_actions, "press_handle", lambda h, label="": "AXPress (background).")
    monkeypatch.setattr(reg.ax, "resolve_app", lambda app: {"pid": 7, "name": app})
    monkeypatch.setattr(reg.executor, "focused_action", lambda pid, action: action())
    return r, pauses


@pytest.mark.parametrize(("args", "rig", "said", "paused"), [
    ({"x": 1, "y": 2}, {}, "Clicked at", [0.3]),
    ({"element_index": 0}, {}, "Clicked at", [0.3]),
    ({"element_index": 0}, {"axpress": True}, "AXPress on element", []),
    ({"app": "Mail", "element_index": 3}, {}, "(background)", []),
    ({"app": "Mail", "x": 1, "y": 2}, {}, "focus switch", []),
    ({"x": 1, "y": 2}, {"native": "native ok"}, "native ok", [0.2]),
], ids=["coordinates", "element-center", "axpress-index", "background-axpress",
        "background-focus-switch", "native-effector"])
def test_click_path_keeps_its_old_pause(monkeypatch, args, rig, said, paused) -> None:  # noqa: ANN001
    r, pauses = _click_rig(monkeypatch, **rig)
    out = r.dispatch("click", args, AgentContext(elements=[_ELEMENT]))
    assert said in out
    assert pauses == paused


def test_next_settle_does_not_leak_into_the_next_call(monkeypatch) -> None:  # noqa: ANN001
    r, pauses = _click_rig(monkeypatch, axpress=True)
    ctx = AgentContext(elements=[_ELEMENT])
    r.dispatch("click", {"element_index": 0}, ctx)
    assert ctx.next_settle is None
    r.dispatch("click", {"x": 1, "y": 2}, ctx)
    assert pauses == [0.3]
    ctx.next_settle = 5.0  # a stale value from a direct handler call
    r.dispatch("click", {"x": 1, "y": 2}, ctx)
    assert pauses == [0.3, 0.3]


def test_no_pause_with_settle_false_despite_an_override(monkeypatch) -> None:  # noqa: ANN001
    r, pauses = _click_rig(monkeypatch, native="native ok")
    ctx = AgentContext()
    r.dispatch("click", {"x": 1, "y": 2}, ctx, settle=False)
    assert pauses == []
    assert ctx.next_settle is None


@pytest.mark.parametrize("ctx", [None, object()], ids=["none", "bare-object"])
def test_click_and_dispatch_accept_a_context_without_the_attribute(monkeypatch, ctx) -> None:  # noqa: ANN001
    r, pauses = _click_rig(monkeypatch)
    out = r.dispatch("click", {"app": "Mail", "element_index": 3}, ctx)
    assert "(background)" in out
    assert pauses == [0.3]  # nowhere to record the override, so the tool's own pause
