"""What tools do differently in a Background run, where the user may be using another app.

The run works in one app (``Borrower.working_app``). What is on the user's screen belongs to them,
so a target only counts when it was read from the app it is for. Real input goes through
``executor.borrow``. Handlers come here when the context has a borrower; Drive never does.
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from ..core import fast_router
from ..effectors import apps, ax_actions, executor, system, targeting
from ..effectors import input as kbd
from ..effectors.announcing import announce, announce_element
from ..effectors.settle import wait_until
from ..perception import accessibility as ax

if TYPE_CHECKING:
    from .registry import AgentContext

WRONG_APP = ("ERROR: not done. That target was read from {source}, not from {app}. "
             "Read {app} with get_app_context first.")
RESTARTED = ("ERROR: not done. {app} was started again since that target was read. "
             "Read {app} with get_app_context again.")
STARTING = "{opened}. It is still starting: name it with app= or open it again before you type."
NEEDS_FRONT = ("ERROR: not done. In Background a target by coordinates needs {app} in front. "
               "Use click_element with a name, or an element index from get_app_context.")
NOT_RUNNING = "ERROR: app not running: {app}"
OPEN_WAIT_SEC = 3.0


# ---- the working app -----------------------------------------------------------------------

def running_app(name: str) -> dict | None:
    """The running app with this name, as people say it or as its file is called, or with this
    bundle id. Only exact matches count: "Code" is not Xcode."""
    file_name = os.path.basename(name.rstrip("/")).removesuffix(".app")
    installed = fast_router.resolve_app(name)
    wanted = {n.casefold() for n in (name, file_name, installed, apps.bundle_id(installed or name))
              if n}
    for app in ax.list_running_apps():
        if {app["bundle"].casefold(), app["name"].casefold()} & wanted:
            return app
    return None


def target_app(args: dict, ctx: "AgentContext") -> dict:
    """The app a call is for: the one it names, else the working app. Refuses without one."""
    named = str(args.get("app") or "").strip()
    app = running_app(named) if named else ctx.borrower.working_app
    if app is None:
        raise executor.Refused(NOT_RUNNING.format(app=named)) if named \
            else executor.NoWorkingApp()
    return app


def follow_app(name: str, impact: str, args: Any, ctx: Any) -> None:
    """After a call that worked: the app it named with ``app=`` is the working app. Reading or
    watching one does not count: the user's text would go to an app that was only looked at."""
    borrower = executor.borrower_of(ctx)
    if borrower is None or impact == "read" or name.startswith(("mcp_", "my_")):
        return
    app = args.get("app") if isinstance(args, dict) else None
    info = running_app(app) if app and isinstance(app, str) else None
    if info is not None:
        borrower.set_working_app(info)


def work_in_opened(name: str, res: str, ctx: "AgentContext") -> str:
    """The app that was just opened becomes the working app, once it runs. One that cannot be
    found leaves none, so that nothing goes to the wrong app, and the result says what to do.
    ``name`` is '' when it is not known what opened."""
    if name and ctx.borrower.may_wait:      # else this is the sidecar's event loop
        wait_until(lambda: running_app(name) is not None, timeout=OPEN_WAIT_SEC)
    ctx.borrower.set_working_app(running_app(name) if name else None)
    if name and ctx.borrower.working_app is None:
        return STARTING.format(opened=res.removesuffix("."))
    return res


def open_app(name: str, ctx: "AgentContext") -> str:
    res = apps.open_app(name, activate=False)
    return res if res.startswith("Failed") else work_in_opened(name, res, ctx)


def open_path(path: str, app: str | None, ctx: "AgentContext") -> str:
    res = system.open_path(path, app=app, activate=False)
    if res.startswith("ERROR"):
        return res
    return work_in_opened(app or system.default_app(os.path.expanduser(path)), res, ctx)


def open_url(url: str, ctx: "AgentContext") -> str:
    res = system.open_url(url, activate=False)
    if res.startswith("ERROR"):
        return res
    return work_in_opened(system.default_app(url), res, ctx)


# ---- targets -------------------------------------------------------------------------------

def check_source(source: dict | None, app: dict) -> None:
    """Refuse a target that was read from another app than the one it is for."""
    if source is not None and source.get("pid") == app["pid"]:
        return
    if source is not None and source.get("bundle") and source["bundle"] == app.get("bundle"):
        # The same app, started again: what was read is gone with the old one.
        raise executor.Refused(RESTARTED.format(app=app["name"]))
    raise executor.Refused(WRONG_APP.format(
        source=(source or {}).get("name") or "another app", app=app["name"]))


def check_point(app: dict) -> None:
    """Refuse bare coordinates unless the app they are for is the one on the user's screen."""
    if ax.frontmost_app().get("pid") != app["pid"]:
        raise executor.Refused(NEEDS_FRONT.format(app=app["name"]))


def check_aim(args: dict, ctx: "AgentContext", *prefixes: str) -> None:
    """The two checks for the arguments that ``desktop_tools._point`` reads. A call without a
    target passes."""
    for prefix in prefixes or ("",):
        index = args.get(f"{prefix}index", args.get("element_index") if not prefix else None)
        if index is not None:
            check_source(ctx.elements_app, target_app({}, ctx))
        elif args.get(f"{prefix}x") is not None and args.get(f"{prefix}y") is not None:
            check_point(target_app({}, ctx))


def _element(ctx: "AgentContext", index: int, app: dict) -> dict:
    check_source(ctx.elements_app, app)
    for el in ctx.elements:
        if el.get("idx") == index:
            return el
    raise ValueError(f"element_index {index} not found. Call get_app_context again.")


# ---- reading -------------------------------------------------------------------------------

def remember_elements(data: dict, ctx: "AgentContext") -> None:
    """The element indexes of ``ax.app_context`` are what the next calls can point at."""
    ctx.elements = data.get("elements") or []
    ctx.elements_app = {"name": data["app"], "pid": data.get("pid"),
                        "bundle": data.get("bundle_id") or ""}


def screen_context(ctx: "AgentContext") -> str:
    """get_screen_context of the working app, wherever its windows are."""
    data = ax.app_context(target_app({}, ctx)["name"])
    if data.get("error"):
        return f"ERROR: {data['error']}"
    remember_elements(data, ctx)
    return f"Working app: {data['app']} ({data['element_count']} elements)\n{data['rendered']}"


# ---- acting --------------------------------------------------------------------------------

def click(args: dict, ctx: "AgentContext") -> str:
    """By index through accessibility, else a real click in the app it is for."""
    from . import registry

    app = target_app(args, ctx)
    button, count = args.get("button", "left"), 2 if args.get("double") else 1
    plain = button == "left" and count == 1
    if args.get("element_index") is not None:
        index = int(args["element_index"])
        el = _element(ctx, index, app)
        handle = ax_actions.app_handle(app["name"], index)
        label = str(args.get("label") or "").strip()
        current = ax.handle_label(handle) or str(
            el.get("title") or el.get("value") or el.get("identifier") or "")
        if label and not targeting.label_consistent(current, label):
            return (f"ERROR: element [{index}] is now '{current[:60]}', not '{label}'. The "
                    f"screen changed or the index is wrong. Use click_element(name='{label}') "
                    "or call get_app_context again.")
        x, y = el["x"] + el["w"] / 2.0, el["y"] + el["h"] / 2.0
        announce(ctx, x, y, el["w"], el["h"])
        if plain and handle is not None:
            try:
                res = ax_actions.press_handle(handle, label=f"[{index}] in {app['name']}")
                registry._set_next_settle(ctx, 0.0)  # noqa: SLF001 (nothing on screen to wait for)
                return res
            except RuntimeError:
                pass        # a real click then
    elif "x" in args and "y" in args:
        check_point(app)
        x, y = float(args["x"]), float(args["y"])
        announce(ctx, x, y)
    else:
        raise ValueError("click needs element_index or (x, y).")

    def act() -> str:
        if plain:
            native = _native("click", {"x": x, "y": y})
            if native:
                registry._set_next_settle(ctx, 0.2)  # noqa: SLF001
                return native
        kbd.click(x, y, button=button, count=count)
        return f"Clicked at ({int(x)}, {int(y)}) in {app['name']}."

    return executor.borrow(ctx, act, app=app)


def type_text(args: dict, ctx: "AgentContext") -> str:
    """Into an element by index through accessibility, else with the real keyboard."""
    from ..effectors import clipboard
    from . import desktop_tools

    text = str(args["text"])
    if args.get("element_index") is not None:
        index, app = int(args["element_index"]), target_app(args, ctx)
        _element(ctx, index, app)
        handle = ax_actions.app_handle(app["name"], index)
        if handle is None:
            return (f"ERROR: no element [{index}] cached for '{app['name']}'. "
                    "Call get_app_context first.")
        announce_element(ctx, ctx.elements, index)
        return ax_actions.set_value_handle(handle, text, label=f"[{index}] in {app['name']}")
    if str(args.get("app") or "").strip():
        return "ERROR: typing into a background app needs element_index (AXSetValue)."

    def act() -> str:
        if desktop_tools.needs_paste(text):
            return clipboard.paste_text(text)
        native = _native("type_text", args)
        if native:
            return native
        kbd.type_text(text)
        return f"Typed {len(text)} characters."

    return executor.borrow(ctx, act)


def _native(tool: str, args: dict) -> str | None:
    """The Swift effector, when it is on. It posts its input before it answers."""
    from . import registry

    kbd.about_to_post()
    res = registry._try_native_effector(tool, args)  # noqa: SLF001
    if res:
        kbd.note_post()
    return res
