"""Tools say where they are about to act, before they act, and only what they know."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import aether.tools.registry as reg
from aether.effectors import ax_actions, computer_use, executor, targeting
from aether.effectors import input as kbd
from aether.perception import accessibility as ax
from aether.perception import ocr, screen
from aether.tools import targeting_tools
from aether.tools.registry import AgentContext, announce, build_default_registry

from .test_early_executor import (  # noqa: F401 (mac and make_agent are fixtures)
    Reply, StreamingClient, drive, mac, make_agent)
from .test_mode_gate import gated  # noqa: F401 (a fixture)

NOTES = {"name": "Notes", "pid": 10, "bundle": "com.apple.Notes"}
OK = {"idx": 1, "title": "OK", "x": 100, "y": 200, "w": 40, "h": 20}
OK_FRAME = {"x": 120.0, "y": 210.0, "w": 40.0, "h": 20.0}


def at(x: float, y: float, w: float = 0.0, h: float = 0.0) -> dict:
    return {"x": x, "y": y, "w": w, "h": h}


class Desk:
    """The tools on fake input. ``log`` has what was announced, borrowed and posted, in order."""

    def __init__(self) -> None:
        self.log: list = []
        self.registry = build_default_registry()
        self.registry.settle_sleep = lambda _s: None
        self.ctx = AgentContext(mode="drive", elements=[dict(OK)],
                                marks={3: {"x": 7.0, "y": 8.0, "w": 4.0, "h": 2.0, "label": "Go"}},
                                announce=self.log.append)

    def borrows(self) -> None:
        """From here on a Background run in Notes, whose user is idle."""
        def run(fn, **_options):  # noqa: ANN001, ANN003, ANN202
            self.log.append("borrow")
            return fn()
        self.ctx.mode = "background"
        self.ctx.elements_app = self.ctx.marks_app = NOTES
        self.ctx.borrower = SimpleNamespace(working_app=NOTES, may_wait=True, run=run,
                                            set_working_app=lambda _app: None)

    def call(self, tool: str, **args: object) -> list:
        """What the call did, in order."""
        self.log.clear()
        result = self.registry.dispatch(tool, args, self.ctx)
        assert not result.startswith("ERROR"), result
        return list(self.log)


@pytest.fixture
def desk(monkeypatch) -> Desk:  # noqa: ANN001
    d = Desk()

    def noting(what: str, result: object = None):  # noqa: ANN202
        def act(*_a: object, **_kw: object) -> object:
            d.log.append(what)
            return result
        return act

    for what in ("click", "type_text", "press_key", "scroll", "drag", "hover"):
        monkeypatch.setattr(kbd, what, noting(what))
    monkeypatch.setattr(ax_actions, "can_press", lambda _i: False)
    monkeypatch.setattr(ax_actions, "press_element", noting("press", "AXPress."))
    monkeypatch.setattr(ax_actions, "press_handle", noting("press", "AXPress."))
    monkeypatch.setattr(ax_actions, "set_value_handle", noting("set", "Set value."))
    monkeypatch.setattr(ax_actions, "app_handle", lambda _app, _i: "handle")
    monkeypatch.setattr(ax, "frontmost_app", lambda: dict(NOTES))
    monkeypatch.setattr(ax, "list_running_apps", lambda: [dict(NOTES)])
    monkeypatch.setattr(ax, "resolve_app", lambda _name: dict(NOTES))
    monkeypatch.setattr(ax, "focused_window_frame", lambda: (0.0, 0.0, 100.0, 50.0))
    monkeypatch.setattr(ax, "read_tree", lambda **_kw: [ax.Element(
        idx=0, role="AXButton", title="Save", value="", enabled=True, x=10, y=20, w=60, h=30)])
    monkeypatch.setattr(reg, "_try_native_effector", lambda _tool, _args: None)
    monkeypatch.setattr("aether.tools.desktop_tools.time.sleep", lambda _s: None)
    return d


SAVE_FRAME = at(40.0, 35.0, 60.0, 30.0)


# ---- the helper -----------------------------------------------------------------------------

def test_announce_is_safe_without_a_hook() -> None:
    def broken(_target: dict | None) -> None:
        raise RuntimeError("the app is gone")

    for ctx in (object(), None, AgentContext(), SimpleNamespace(announce=broken)):
        announce(ctx, 1, 2)
    seen: list = []
    ctx = AgentContext(announce=seen.append)
    announce(ctx, 1, 2, 3, 4)
    announce(ctx)
    announce(ctx, "a", "b")
    assert seen == [at(1.0, 2.0, 3.0, 4.0), None]


def test_tools_work_on_a_context_that_takes_nothing(desk: Desk) -> None:
    assert reg._h_click({"x": 1, "y": 2}, object()) == "Clicked at (1, 2)."  # noqa: SLF001
    assert desk.log == ["click"]


# ---- announce, then act ---------------------------------------------------------------------

def test_click_announces_before_it_posts(desk: Desk) -> None:
    assert desk.call("click", x=5, y=6) == [at(5.0, 6.0), "click"]
    assert desk.call("click", x=5, y=6, double=True) == [at(5.0, 6.0), "click"]


def test_the_swift_effector_posts_after_the_announcement(desk: Desk, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(reg, "_try_native_effector",
                        lambda tool, _args: desk.log.append(tool) or "did it")
    assert desk.call("click", x=5, y=6) == [at(5.0, 6.0), "click"]


def test_element_click_announces_the_frame(desk: Desk, monkeypatch) -> None:  # noqa: ANN001
    assert desk.call("click", element_index=1) == [OK_FRAME, "click"]
    monkeypatch.setattr(ax_actions, "can_press", lambda _i: True)
    assert desk.call("click", element_index=1) == [OK_FRAME, "press"]
    desk.ctx.elements = []
    assert desk.call("click", element_index=1) == ["press"]      # it does not know where


def test_a_press_announces_the_element_that_is_pressed(desk: Desk, monkeypatch) -> None:  # noqa: ANN001
    """The handles are those of the latest read of the screen, which the world model has."""
    monkeypatch.setattr(ax_actions, "can_press", lambda _i: True)
    desk.ctx.world = SimpleNamespace(elements=[{**OK, "x": 300}])
    assert desk.call("click", element_index=1) == [at(320.0, 210.0, 40.0, 20.0), "press"]


def test_click_element_announces_before_a_press_and_before_a_click(desk: Desk, monkeypatch) -> None:  # noqa: ANN001
    assert desk.call("click_element", name="Save") == [SAVE_FRAME, "click"]
    real = targeting.find

    def with_handle(*args: object, **kw: object):  # noqa: ANN202
        match, *rest = real(*args, **kw)
        match.handle = "handle"
        return match, *rest

    monkeypatch.setattr(targeting, "find", with_handle)
    assert desk.call("click_element", name="Save") == [SAVE_FRAME, "press"]


def test_what_is_refused_is_not_announced(desk: Desk) -> None:
    for name, args in (("click_element", {"name": "Nope"}), ("click", {"element_index": 9}),
                       ("click_mark", {"mark": 9}), ("drag", {"from_x": 1, "from_y": 2}),
                       ("hover", {})):
        assert desk.registry.dispatch(name, args, desk.ctx).startswith("ERROR"), name
    assert desk.log == []


def test_click_mark_text_and_described_announce_what_was_found(desk: Desk, monkeypatch) -> None:  # noqa: ANN001
    assert desk.call("click_mark", mark=3) == [at(7.0, 8.0, 4.0, 2.0), "click"]

    region = SimpleNamespace(x=10.0, y=20.0, w=6.0, h=4.0)
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(screen, "capture", lambda *_a, **_kw: SimpleNamespace(path="s.png"))
    monkeypatch.setattr(ocr, "find_text", lambda _p, _t: [
        SimpleNamespace(line="Save", start=0, match="Save", region=region)])
    monkeypatch.setattr(ocr, "regions_to_points", lambda regions, _p: regions)
    assert desk.call("click_text", text="Save") == [at(13.0, 22.0, 6.0, 4.0), "click"]

    desk.ctx.locate = lambda _d: SimpleNamespace(
        x=30.0, y=40.0, element=SimpleNamespace(w=8, h=6), element_label="", source="grounder")
    assert desk.call("click_described", description="the gear") == [at(30.0, 40.0, 8.0, 6.0), "click"]


def test_drag_announces_its_start(desk: Desk) -> None:
    assert desk.call("drag", from_x=1, from_y=2, to_x=3, to_y=4) == [at(1.0, 2.0), "drag"]
    assert desk.call("drag", from_index=1, to_x=3, to_y=4) == [OK_FRAME, "drag"]


def test_scroll_and_hover_announce_their_point(desk: Desk, monkeypatch) -> None:  # noqa: ANN001
    assert desk.call("scroll", x=1, y=2) == [at(1.0, 2.0), "scroll"]
    assert desk.call("scroll", element_index=1) == [OK_FRAME, "scroll"]
    assert desk.call("scroll") == [at(50.0, 25.0), "scroll"]       # the middle of the window
    assert desk.call("hover", x=1, y=2) == [at(1.0, 2.0), "hover"]
    monkeypatch.setattr(ax, "focused_window_frame", lambda: None)
    assert desk.call("scroll") == ["scroll"]


@pytest.mark.parametrize("action,did,place", [
    ({"action": "left_click", "coordinate": [30, 40]}, "click", at(30.0, 40.0)),
    ({"action": "scroll", "coordinate": [30, 40]}, "scroll", at(30.0, 40.0)),
    ({"action": "mouse_move", "coordinate": [30, 40]}, "move", at(30.0, 40.0)),
    ({"action": "left_click_drag", "start_coordinate": [1, 2], "coordinate": [30, 40]}, "drag",
     at(1.0, 2.0)),
    ({"action": "type", "text": "hi"}, "type_text", None)])
def test_computer_use_announces_the_point_it_was_given(
        desk: Desk, monkeypatch, action, did, place) -> None:  # noqa: ANN001
    monkeypatch.setattr("aether.core.config.load_config",
                        lambda **_kw: SimpleNamespace(anthropic_api_key="k"))
    monkeypatch.setattr(kbd, "move", lambda *_a: desk.log.append("move"))
    monkeypatch.setattr(computer_use, "_screenshot",
                        lambda: SimpleNamespace(to_points=lambda x, y: (x, y)))
    monkeypatch.setattr(computer_use, "_call", lambda *_a: (action, ""))
    desk.registry.register(reg.ToolSpec("computer_use_step", {}, "input", "reversible",
                                        handler=reg._h_computer_use_step))  # noqa: SLF001
    acts = [did] if place is None else [place, did]
    assert desk.call("computer_use_step", instruction="go") == acts
    desk.borrows()
    desk.ctx.borrower.check_still_idle = lambda: None
    assert desk.call("computer_use_step", instruction="go") == ["borrow", *acts]


def test_the_helpers_belong_to_the_lower_layer() -> None:
    """Effectors announce too, and must not import the tools for it."""
    from aether.effectors import announcing

    assert announce is announcing.announce
    assert "tools" not in Path(targeting.__file__).read_text(encoding="utf-8")


def test_typing_without_a_known_field_announces_nothing(desk: Desk) -> None:
    assert desk.call("type_text", text="hello") == ["type_text"]
    assert desk.call("press_key", key="return") == ["press_key"]
    assert desk.call("type_text", text="hello", app="Notes", element_index=1) == ["set"]
    desk.borrows()
    assert desk.call("type_text", text="hello") == ["borrow", "type_text"]
    assert desk.call("press_key", key="return") == ["borrow", "press_key"]


def test_background_announces_before_it_borrows(desk: Desk, monkeypatch) -> None:  # noqa: ANN001
    """So that a wait for the user shows what it is for."""
    desk.borrows()
    assert desk.call("click", x=5, y=6) == [at(5.0, 6.0), "borrow", "click"]
    assert desk.call("click", element_index=1, double=True) == [OK_FRAME, "borrow", "click"]
    assert desk.call("click", element_index=1) == [OK_FRAME, "press"]
    assert desk.call("type_text", text="hi", element_index=1) == [OK_FRAME, "set"]
    assert desk.call("click_element", name="Save") == [SAVE_FRAME, "borrow", "click"]
    assert desk.call("click_mark", mark=3) == [at(7.0, 8.0, 4.0, 2.0), "borrow", "click"]
    assert desk.call("drag", from_x=1, from_y=2, to_x=3, to_y=4) == [at(1.0, 2.0), "borrow", "drag"]
    assert desk.call("hover", x=1, y=2) == [at(1.0, 2.0), "borrow", "hover"]
    assert desk.call("scroll", x=1, y=2) == [at(1.0, 2.0), "borrow", "scroll"]
    # Which window is in front is only known inside the borrow.
    assert desk.call("scroll") == ["borrow", at(50.0, 25.0), "scroll"]


def test_a_background_target_of_another_app_is_not_announced(desk: Desk) -> None:
    desk.borrows()
    desk.ctx.elements_app = desk.ctx.marks_app = {"name": "Mail", "pid": 30}
    for name, args in (("click", {"element_index": 1}), ("click_mark", {"mark": 3}),
                       ("type_text", {"text": "x", "element_index": 1})):
        assert desk.registry.dispatch(name, args, desk.ctx).startswith("ERROR"), name
    assert desk.log == []


def test_marks_keep_their_size(monkeypatch) -> None:  # noqa: ANN001
    cap = screen.Capture("s.png", screen.DisplayInfo(1, 1, 0.0, 0.0, 1000.0, 1000.0, 1.0, True),
                         1000, 1000)
    monkeypatch.setattr(screen, "capture", lambda *_a, **_kw: cap)
    monkeypatch.setattr(ax, "read_tree", lambda **_kw: [ax.Element(
        idx=0, role="AXButton", title="Save", value="", enabled=True, x=10, y=20, w=60, h=30)])
    monkeypatch.setattr(targeting_tools, "draw_marks", lambda *_a: "/tmp/m.png")
    ctx = AgentContext()
    targeting_tools._h_mark_screen({"include_text": False}, ctx)  # noqa: SLF001
    assert ctx.marks[1] == {"x": 40.0, "y": 35.0, "w": 60, "h": 30, "label": "Save",
                            "kind": "Button"}


# ---- the agent passes it on -----------------------------------------------------------------

def test_the_agent_emits_the_target_with_its_call(gated, monkeypatch) -> None:  # noqa: ANN001, F811
    a = gated("drive", early_actions=False)

    def dispatch(_name: str, _args: dict, ctx: AgentContext) -> str:
        announce(ctx, 5, 6)
        ctx.notify("paused", "Waiting for you to pause")
        return "ok"

    monkeypatch.setattr(a.registry, "dispatch", dispatch)
    drive(a, StreamingClient(Reply(("click", {"x": 5, "y": 6}))))
    seen = [e for e in a.events if e["type"] in (
        "tool_call", "action_target", "companion_notice", "tool_result")]
    assert [e["type"] for e in seen] == ["tool_call", "action_target", "companion_notice",
                                         "tool_result"]
    assert seen[1] == {"type": "action_target", "step": 1, "tool": "click",
                       "description": seen[0]["description"], "target": at(5.0, 6.0)}
    assert seen[2] == {"type": "companion_notice", "state": "paused",
                       "label": "Waiting for you to pause"}


def test_a_background_run_tells_when_its_borrower_waits(gated, monkeypatch) -> None:  # noqa: ANN001, F811
    a = gated("background")
    monkeypatch.setattr(executor, "new_borrower", lambda wait_s: executor.Borrower(wait_s=wait_s))
    drive(a, StreamingClient())
    a.ctx.borrower._tell("working", "Borrowing your pointer")  # noqa: SLF001
    assert a.events[-1] == {"type": "companion_notice", "state": "working",
                            "label": "Borrowing your pointer"}


# ---- a dry run ------------------------------------------------------------------------------

@pytest.fixture
def dry(gated, desk, monkeypatch):  # noqa: ANN001, ANN201, F811
    """What a dry run of one call emits. Looking with a model or acting is an error."""
    def run(name: str, args: dict) -> list[dict]:
        a = gated("dry_run", early_actions=False)
        a.ctx.elements, a.ctx.marks = [dict(OK)], desk.ctx.marks

        def forbidden(*_a: object, **_kw: object) -> None:
            raise AssertionError("a dry run looked or acted")

        a.ctx.locate = forbidden
        for module, what in ((screen, "capture"), (ocr, "find_text")):
            monkeypatch.setattr(module, what, forbidden)
        drive(a, StreamingClient(Reply((name, args))))
        assert desk.log == []
        return [e for e in a.events if e["type"] in ("would_action", "action_target")]
    return run


@pytest.mark.parametrize("name,args,target", [
    ("click", {"x": 5, "y": 6}, at(5.0, 6.0)),
    ("click", {"x": 5, "y": 6, "app": "Notes"}, at(5.0, 6.0)),
    ("click", {"element_index": 1}, OK_FRAME),
    ("click_element", {"name": "Save"}, SAVE_FRAME),
    ("click_mark", {"mark": 3}, at(7.0, 8.0, 4.0, 2.0)),
    ("scroll", {"direction": "down", "x": 1, "y": 2}, at(1.0, 2.0)),
    ("hover", {"element_index": 1}, OK_FRAME),
    ("drag", {"from_index": 1, "to_x": 3, "to_y": 4}, OK_FRAME),
])
def test_dry_run_announces_a_would_target_without_acting(dry, name, args, target) -> None:  # noqa: ANN001
    would, aimed = dry(name, args)
    assert would["type"] == "would_action"
    assert aimed == {"type": "action_target", "step": 1, "tool": name,
                     "description": would["description"], "target": target, "would": True}


@pytest.mark.parametrize("name,args", [
    ("click", {"element_index": 9}), ("click", {"element_index": 1, "app": "Notes"}),
    ("click", {}), ("click", {"x": "left", "y": 1}), ("click_element", {"name": "Nope"}),
    ("click_mark", {"mark": "x"}), ("click_text", {"text": "Save"}), ("press_key", {"key": "a"}),
    ("type_text", {"text": "hello"}), ("quit_app", {"name": "Save"}), ("scroll", {"direction": "down"}),
])
def test_a_dry_run_that_does_not_know_where_says_only_what(dry, name, args) -> None:  # noqa: ANN001
    assert [e["type"] for e in dry(name, args)] == ["would_action"]


@pytest.mark.parametrize("name", ["click_described", "click", "click_element"])
def test_dry_run_never_calls_the_vision_locator(dry, name) -> None:  # noqa: ANN001
    args = {"description": "the gear icon", **({"name": "Nope"} if name == "click_element" else {})}
    assert [e["type"] for e in dry(name, args)] == ["would_action"]


def test_guide_announces_nothing(gated) -> None:  # noqa: ANN001, F811
    a = gated("guide")
    drive(a, StreamingClient(Reply(("click", {"x": 5, "y": 6}))))
    assert not {"action_target", "would_action"} & {e["type"] for e in a.events}


def test_the_hooks_are_off_by_default() -> None:
    assert (AgentContext().announce, AgentContext().notify) == (None, None)
