"""Desktop tools beyond click/type: scroll, drag, hover, wait, files, menus,
windows, clipboard, open, notify, selected text.

These close the gap between "can click a button" and "can operate any
program": scrolling to find things, dragging, menu commands by name, reading
and writing files, and waiting for the UI instead of guessing sleep times.
Every tool declares a permission (capability toggle) and an impact; the policy
gate refines impact per call (e.g. overwriting a file is destructive).
"""
from __future__ import annotations

import subprocess
import time
from typing import TYPE_CHECKING

from ..core import mode as mode_ctl
from ..effectors import clipboard, executor, files, menus, system, windows
from ..effectors import input as kbd
from ..effectors.announcing import announce, announce_element
from ..perception import accessibility as ax
from . import background

if TYPE_CHECKING:
    from .registry import AgentContext, ToolSpec

MAX_WAIT_SEC = 30.0


def _point(args: dict, ctx: "AgentContext", prefix: str = "") -> tuple[float, float] | None:
    """Resolve {prefix}index / {prefix}x,{prefix}y (or element_index/x/y) to a point."""
    idx = args.get(f"{prefix}index", args.get("element_index") if not prefix else None)
    if idx is not None:
        for el in ctx.elements or []:
            if el.get("idx") == int(idx):
                return (el["x"] + el["w"] / 2.0, el["y"] + el["h"] / 2.0)
        raise ValueError(f"element {idx} not found — call get_screen_context again.")
    x, y = args.get(f"{prefix}x"), args.get(f"{prefix}y")
    if x is not None and y is not None:
        return (float(x), float(y))
    return None


def _announce(point: tuple[float, float], args: dict, ctx: "AgentContext",
              prefix: str = "") -> None:
    """Announce a point that ``_point`` gave, with its element's size when it is one."""
    idx = args.get(f"{prefix}index", args.get("element_index") if not prefix else None)
    if idx is not None:
        announce_element(ctx, ctx.elements, idx)
    else:
        announce(ctx, *point)


def _h_scroll(args: dict, ctx: "AgentContext") -> str:
    direction = str(args.get("direction", "down")).lower()
    amount = max(1, min(int(args.get("amount") or 5), 50))
    dy = {"down": -amount, "up": amount}.get(direction, 0)
    dx = {"left": amount, "right": -amount}.get(direction, 0)
    if not (dx or dy):
        return "ERROR: direction must be up, down, left or right."
    in_background = executor.acting_borrower(ctx) is not None
    if in_background:
        background.check_aim(args, ctx)
    pt = _point(args, ctx)
    known = pt is not None

    def aim_at_window() -> None:
        nonlocal pt
        frame = ax.focused_window_frame() if pt is None else None
        if frame:
            pt = (frame[0] + frame[2] / 2.0, frame[1] + frame[3] / 2.0)

    def scroll() -> None:
        if in_background:       # only now is the right window in front
            aim_at_window()
            if pt and not known:
                _announce(pt, args, ctx)
        kbd.scroll(dx=dx, dy=dy, x=pt[0] if pt else None, y=pt[1] if pt else None)

    if not in_background:
        aim_at_window()
    if pt:
        _announce(pt, args, ctx)
    executor.borrow(ctx, scroll)
    where = f" at ({int(pt[0])},{int(pt[1])})" if pt else ""
    return f"Scrolled {direction} {amount} lines{where}. Call get_screen_context to see the result."


def _h_drag(args: dict, ctx: "AgentContext") -> str:
    if executor.acting_borrower(ctx) is not None:
        background.check_aim(args, ctx, "from_", "to_")
    start = _point(args, ctx, "from_")
    end = _point(args, ctx, "to_")
    if start is None or end is None:
        return "ERROR: drag needs from_index or from_x/from_y, and to_index or to_x/to_y."
    duration = max(0.1, min(float(args.get("duration") or 0.5), 3.0))
    _announce(start, args, ctx, "from_")
    executor.borrow(ctx, lambda: kbd.drag(start[0], start[1], end[0], end[1],
                                          duration=duration))
    return (f"Dragged ({int(start[0])},{int(start[1])}) → ({int(end[0])},{int(end[1])}).")


def _h_hover(args: dict, ctx: "AgentContext") -> str:
    if executor.acting_borrower(ctx) is not None:
        background.check_aim(args, ctx)
    pt = _point(args, ctx)
    if pt is None:
        return "ERROR: hover needs element_index or x, y."
    _announce(pt, args, ctx)
    executor.borrow(ctx, lambda: kbd.hover(pt[0], pt[1]), restore_pointer=False)
    time.sleep(max(0.2, min(float(args.get("seconds") or 0.8), 5.0)))
    return f"Hovering at ({int(pt[0])},{int(pt[1])})."


def _screen_has_text(needle: str) -> bool:
    needle = needle.casefold()
    for el in ax.read_tree(max_elements=250, capture_handles=False):
        if needle in (el.title or "").casefold() or needle in (el.value or "").casefold():
            return True
    return False


def _h_wait(args: dict, ctx: "AgentContext") -> str:
    from ..core import stop as stop_ctl

    for_text = str(args.get("for_text") or "").strip()
    for_app = str(args.get("for_app") or "").strip()
    if not (for_text or for_app):
        secs = max(0.1, min(float(args.get("seconds") or 1.0), MAX_WAIT_SEC))
        end = time.monotonic() + secs
        while time.monotonic() < end:
            stop_ctl.check()
            time.sleep(min(0.25, end - time.monotonic()) if end > time.monotonic() else 0)
        return f"Waited {secs:.1f}s."
    timeout = max(0.5, min(float(args.get("timeout") or 10.0), MAX_WAIT_SEC))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        stop_ctl.check()
        if for_app and for_app.casefold() in ax.frontmost_app().get("name", "").casefold():
            return f"{for_app} is frontmost."
        if for_text and _screen_has_text(for_text):
            return f"'{for_text}' is on screen."
        time.sleep(0.5)
    what = f"'{for_text}'" if for_text else f"{for_app} to come to the front"
    return f"Timed out after {timeout:.0f}s waiting for {what}."


def _h_read_file(args: dict, _ctx: "AgentContext") -> str:
    return files.read_file(args["path"], max_bytes=int(args.get("max_bytes") or files.MAX_READ_BYTES),
                           offset=int(args.get("offset") or 0))


def _h_write_file(args: dict, _ctx: "AgentContext") -> str:
    return files.write_file(args["path"], args.get("content", ""),
                            mode=str(args.get("mode") or "overwrite"))


def _h_list_dir(args: dict, _ctx: "AgentContext") -> str:
    return files.list_dir(args.get("path") or "~", pattern=args.get("pattern"),
                          show_hidden=bool(args.get("show_hidden", False)))


def _h_open_path(args: dict, ctx: "AgentContext") -> str:
    if executor.acting_borrower(ctx) is not None:
        return background.open_path(args["path"], args.get("app"), ctx)
    return system.open_path(args["path"], app=args.get("app"))


def _h_open_url(args: dict, ctx: "AgentContext") -> str:
    if executor.acting_borrower(ctx) is not None:
        return background.open_url(args["url"], ctx)
    return system.open_url(args["url"])


def _h_clipboard_get(_args: dict, _ctx: "AgentContext") -> str:
    text = clipboard.get_text()
    if not text:
        return "The clipboard has no text."
    shown = text if len(text) <= 4000 else text[:4000] + f"\n…({len(text) - 4000} more chars)"
    return f"Clipboard text ({len(text)} chars):\n{shown}"


def _h_clipboard_set(args: dict, _ctx: "AgentContext") -> str:
    clipboard.set_text(str(args.get("text", "")))
    return f"Copied {len(str(args.get('text', '')))} characters to the clipboard."


def _h_menu_item(args: dict, ctx: "AgentContext") -> str:
    if executor.acting_borrower(ctx) is not None:
        return menus.press_menu_item(args["path"], app=background.target_app(args, ctx)["name"],
                                     ctx=ctx)
    return menus.press_menu_item(args["path"], app=args.get("app"))


def _h_list_menus(args: dict, ctx: "AgentContext") -> str:
    app, borrower = args.get("app"), executor.borrower_of(ctx)
    if not app and borrower is not None and borrower.working_app is not None:
        app = borrower.working_app["name"]
    return menus.list_menus(app=app, menu=args.get("menu"),
                            depth=2 if args.get("menu") else 1)


def _h_focus_window(args: dict, ctx: "AgentContext") -> str:
    if executor.acting_borrower(ctx) is None:
        return windows.focus_window(args["app"], title_contains=args.get("title_contains"))
    app = background.running_app(args["app"])
    if app is None:
        return background.open_app(args["app"], ctx)
    return windows.focus_window(app["name"], title_contains=args.get("title_contains"), ctx=ctx)


def _h_set_window_frame(args: dict, _ctx: "AgentContext") -> str:
    return windows.set_window_frame(
        args["app"], x=args.get("x"), y=args.get("y"), width=args.get("width"),
        height=args.get("height"), title_contains=args.get("title_contains"))


def _h_get_selected_text(_args: dict, ctx: "AgentContext") -> str:
    from .registry import mode_of

    # The fallback presses ⌘C, which is acting.
    if executor.acting_borrower(ctx) is None:
        text = system.get_selected_text(copy_fallback=mode_ctl.acts(mode_of(ctx)))
    else:
        text = system.get_selected_text(ctx=ctx, pid=background.target_app({}, ctx)["pid"])
    if not text:
        return "Nothing is selected (or the focused field does not expose a selection)."
    shown = text if len(text) <= 4000 else text[:4000] + "\n…(truncated)"
    return f"Selected text ({len(text)} chars):\n{shown}"


def _h_notify(args: dict, _ctx: "AgentContext") -> str:
    return system.notify(str(args.get("title") or "Aether"), str(args.get("message", "")))


def _h_quit_app(args: dict, ctx: "AgentContext") -> str:
    name = str(args.get("name") or "").strip()
    if not name:
        return "ERROR: name is required."
    # The next app comes forward when the front one quits, and one with unsaved work asks.
    return executor.borrow_unlocked(ctx, lambda: system.quit_app(name), needs_app=False,
                                    restore_pointer=False)


def _h_set_volume(args: dict, _ctx: "AgentContext") -> str:
    muted = args.get("muted")
    level = args.get("level")
    change = args.get("change")
    if muted is None and level is None and change is None:
        return "ERROR: pass level (0-100), change (e.g. -10) or muted."
    return system.set_volume(
        level=int(level) if level is not None else None,
        change=int(change) if change is not None else None,
        muted=bool(muted) if muted is not None else None)


def _h_shortcuts_list(_args: dict, _ctx: "AgentContext") -> str:
    try:
        names = system.list_shortcuts()
    except (RuntimeError, OSError, subprocess.SubprocessError) as e:
        return f"ERROR: {e}"
    if not names:
        return "No Shortcuts found."
    return f"{len(names)} Shortcuts:\n" + "\n".join(names[:200])


def _h_shortcuts_run(args: dict, ctx: "AgentContext") -> str:
    name = str(args.get("name") or "").strip()
    if not name:
        return "ERROR: name is required."
    try:
        # Like a script, it can do anything to the screen.
        return executor.borrow_unlocked(
            ctx, lambda: system.run_shortcut(name, args.get("input")), needs_app=False,
            restore_pointer=False)
    except (OSError, subprocess.SubprocessError) as e:
        return f"ERROR: {e}"


def _h_agent_only(_args: dict, _ctx: "AgentContext") -> str:
    # batch_actions and ask_user are run by the agent loop itself (each batched
    # action goes through the policy gate; questions go to the app's panel).
    return "ERROR: this tool is only available inside an agent run."


START_GUIDE_REFUSED = "ERROR: start_guide only works inside a Guide mode task."


def _h_start_guide(_args: dict, _ctx: "AgentContext") -> str:
    # Run by the agent loop, which has the sidecar's way to start a guide.
    return START_GUIDE_REFUSED


def needs_paste(text: str) -> bool:
    """Long or non-BMP text goes in by paste: faster and exact."""
    return len(text) > 200 or any(ord(c) > 0xFFFF for c in text)


def describe(name: str, args: dict) -> str | None:
    """Step descriptions for the HUD/trace. Never echo file contents or clipboard text."""
    if name == "scroll":
        return f"scroll {args.get('direction', 'down')} {args.get('amount', 5)}"
    if name == "drag":
        return "drag"
    if name == "hover":
        return "hover"
    if name == "wait":
        if args.get("for_text"):
            return f"wait for '{str(args['for_text'])[:40]}'"
        if args.get("for_app"):
            return f"wait for {args['for_app']}"
        return f"wait {args.get('seconds', 1)}s"
    if name == "read_file":
        return f"read {str(args.get('path', ''))[:60]}"
    if name == "write_file":
        return f"write {str(args.get('path', ''))[:60]}"
    if name == "list_dir":
        return f"list {str(args.get('path', '~'))[:60]}"
    if name == "open_path":
        return f"open {str(args.get('path', ''))[:60]}"
    if name == "open_url":
        return f"open {str(args.get('url', ''))[:60]}"
    if name == "clipboard_get":
        return "read the clipboard"
    if name == "clipboard_set":
        return f"copy {len(str(args.get('text', '')))} chars to the clipboard"
    if name == "menu_item":
        return f"menu {' › '.join(menus.split_path(args.get('path', '')))}"
    if name == "list_menus":
        return f"list menus{' ' + str(args['menu']) if args.get('menu') else ''}"
    if name == "focus_window":
        return f"focus {args.get('app', '')}"
    if name == "set_window_frame":
        return f"move/resize {args.get('app', '')} window"
    if name == "get_selected_text":
        return "read the selected text"
    if name == "notify":
        return "show a notification"
    if name == "shortcuts_list":
        return "list Shortcuts"
    if name == "shortcuts_run":
        return f"run the shortcut '{str(args.get('name', ''))[:50]}'"
    if name == "batch_actions":
        from ..core.batch_stream import leading_items
        from ..core.llm import INVALID_ARGS_KEY

        broken_text = args.get(INVALID_ARGS_KEY)
        items, _ = leading_items(args if broken_text is None else str(broken_text))
        return f"{len(items)} actions in a row"
    if name == "ask_user":
        return f"ask: {str(args.get('question', ''))[:60]}"
    if name == "start_guide":
        return f"start a guide: {str(args.get('goal') or '')[:60]}"
    if name == "quit_app":
        return f"quit {args.get('name', '')}"
    if name == "set_volume":
        if args.get("muted") is not None:
            return "mute" if args.get("muted") else "unmute"
        if args.get("change") is not None:
            return f"volume {int(args['change']):+d}"
        return f"volume {args.get('level')}%"
    return None


def specs() -> list["ToolSpec"]:
    from .registry import ToolSpec

    point = {"element_index": {"type": "integer"}, "x": {"type": "number"},
             "y": {"type": "number"}}
    return [
        ToolSpec(
            name="scroll",
            description=("Scroll the view under an element or point (default: the front "
                         "window's center). Scroll before deciding something isn't there."),
            json_schema={"type": "object", "properties": {
                "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                "amount": {"type": "integer", "description": "lines, default 5"},
                **point}, "required": ["direction"]},
            permission="input", impact="reversible", handler=_h_scroll,
            settle=0.25),
        ToolSpec(
            name="drag",
            description=("Drag from one element/point to another (move files, reorder, "
                         "select ranges, sliders)."),
            json_schema={"type": "object", "properties": {
                "from_index": {"type": "integer"}, "from_x": {"type": "number"},
                "from_y": {"type": "number"}, "to_index": {"type": "integer"},
                "to_x": {"type": "number"}, "to_y": {"type": "number"},
                "duration": {"type": "number"}}},
            permission="input", impact="reversible", handler=_h_drag,
            settle=0.3),
        ToolSpec(
            name="hover",
            description="Move the pointer over an element without clicking (tooltips, hover menus).",
            json_schema={"type": "object", "properties": {**point, "seconds": {"type": "number"}}},
            permission="input", impact="reversible", handler=_h_hover),
        ToolSpec(
            name="wait",
            description=("Wait for the UI instead of guessing: until text appears on screen "
                         "(for_text), an app comes to the front (for_app), or a number of "
                         "seconds. Max 30 s."),
            json_schema={"type": "object", "properties": {
                "seconds": {"type": "number"}, "for_text": {"type": "string"},
                "for_app": {"type": "string"}, "timeout": {"type": "number"}}},
            permission="none", impact="read", handler=_h_wait),
        ToolSpec(
            name="read_file",
            description="Read a text file (size-capped; use offset to page through big files).",
            json_schema={"type": "object", "properties": {
                "path": {"type": "string"}, "offset": {"type": "integer"},
                "max_bytes": {"type": "integer"}}, "required": ["path"]},
            permission="files", impact="read", handler=_h_read_file),
        ToolSpec(
            name="write_file",
            description=("Write a text file. mode: create (new file only), append, or "
                         "overwrite (replacing an existing file needs confirmation)."),
            json_schema={"type": "object", "properties": {
                "path": {"type": "string"}, "content": {"type": "string"},
                "mode": {"type": "string", "enum": ["create", "append", "overwrite"]}},
                "required": ["path", "content"]},
            permission="files", impact="reversible", handler=_h_write_file),
        ToolSpec(
            name="list_dir",
            description="List a folder, newest first, optionally filtered by a glob pattern.",
            json_schema={"type": "object", "properties": {
                "path": {"type": "string"}, "pattern": {"type": "string"},
                "show_hidden": {"type": "boolean"}}, "required": ["path"]},
            permission="files", impact="read", handler=_h_list_dir),
        ToolSpec(
            name="open_path",
            description="Open a file or folder in its default app, or in a named app.",
            json_schema={"type": "object", "properties": {
                "path": {"type": "string"}, "app": {"type": "string"}}, "required": ["path"]},
            permission="files", impact="reversible", handler=_h_open_path),
        ToolSpec(
            name="open_url",
            description="Open a URL in the user's default browser.",
            json_schema={"type": "object", "properties": {"url": {"type": "string"}},
                         "required": ["url"]},
            permission="network", impact="reversible", handler=_h_open_url),
        ToolSpec(
            name="clipboard_get",
            description="Read the text on the clipboard.",
            json_schema={"type": "object", "properties": {}},
            permission="screen", impact="read", handler=_h_clipboard_get),
        ToolSpec(
            name="clipboard_set",
            description="Put text on the clipboard.",
            json_schema={"type": "object", "properties": {"text": {"type": "string"}},
                         "required": ["text"]},
            permission="input", impact="reversible", handler=_h_clipboard_set),
        ToolSpec(
            name="menu_item",
            description=("Press a menu command by name, e.g. path='File > Export as PDF…' "
                         "(works in background apps with app=). Prefer this over hunting "
                         "for toolbar buttons."),
            json_schema={"type": "object", "properties": {
                "path": {"type": "string", "description": "'Menu > Item > Subitem'"},
                "app": {"type": "string"}}, "required": ["path"]},
            permission="input", impact="reversible", handler=_h_menu_item,
            settle=0.4),
        ToolSpec(
            name="list_menus",
            description=("List an app's menus, or one menu's items with their keyboard "
                         "shortcuts — the fastest way to learn what an app can do."),
            json_schema={"type": "object", "properties": {
                "app": {"type": "string"}, "menu": {"type": "string"}}},
            permission="screen", impact="read", handler=_h_list_menus),
        ToolSpec(
            name="focus_window",
            description="Bring an app (and optionally a window whose title contains text) to the front.",
            json_schema={"type": "object", "properties": {
                "app": {"type": "string"}, "title_contains": {"type": "string"}},
                "required": ["app"]},
            permission="input", impact="reversible", handler=_h_focus_window,
            settle=0.4),
        ToolSpec(
            name="set_window_frame",
            description="Move and/or resize an app's window (screen points).",
            json_schema={"type": "object", "properties": {
                "app": {"type": "string"}, "x": {"type": "number"}, "y": {"type": "number"},
                "width": {"type": "number"}, "height": {"type": "number"},
                "title_contains": {"type": "string"}}, "required": ["app"]},
            permission="input", impact="reversible", handler=_h_set_window_frame),
        ToolSpec(
            name="get_selected_text",
            description="Read the text the user has selected in the focused app.",
            json_schema={"type": "object", "properties": {}},
            permission="screen", impact="read", handler=_h_get_selected_text),
        ToolSpec(
            name="notify",
            description="Show a macOS notification (e.g. when a long task finishes).",
            json_schema={"type": "object", "properties": {
                "title": {"type": "string"}, "message": {"type": "string"}},
                "required": ["message"]},
            permission="none", impact="reversible", handler=_h_notify),
        ToolSpec(
            name="quit_app",
            description=("Quit an app normally by name (it still asks to save unsaved work). "
                         "Use instead of clicking its menu."),
            json_schema={"type": "object", "properties": {"name": {"type": "string"}},
                         "required": ["name"]},
            permission="input", impact="reversible", handler=_h_quit_app),
        ToolSpec(
            name="set_volume",
            description="Set the sound output volume: level 0-100, change (e.g. -10), or muted.",
            json_schema={"type": "object", "properties": {
                "level": {"type": "integer"}, "change": {"type": "integer"},
                "muted": {"type": "boolean"}}},
            permission="input", impact="reversible", handler=_h_set_volume),
        ToolSpec(
            name="shortcuts_list",
            description="List the user's Shortcuts (Shortcuts app) by name.",
            json_schema={"type": "object", "properties": {}},
            permission="shell", impact="read", handler=_h_shortcuts_list),
        ToolSpec(
            name="shortcuts_run",
            description=("Run one of the user's Shortcuts by exact name, optionally with text "
                         "input; returns its output. A shortcut can do anything, so the user "
                         "confirms unless they listed it in policy.trusted_shortcuts."),
            json_schema={"type": "object", "properties": {
                "name": {"type": "string"}, "input": {"type": "string"}},
                "required": ["name"]},
            permission="shell", impact="destructive", handler=_h_shortcuts_run),
        ToolSpec(
            name="batch_actions",
            description=("Do up to 5 simple UI actions in a row without looking in between, "
                         "e.g. click a field, type, press return. Each action is "
                         "{tool, args} using click, click_element, click_text, click_mark, "
                         "type_text, press_key, scroll, hover, drag, wait, menu_item or "
                         "focus_window. Stops at the first failure. Use only when you are "
                         "sure what each step does."),
            json_schema={"type": "object", "properties": {"actions": {
                "type": "array", "maxItems": 5, "items": {"type": "object", "properties": {
                    "tool": {"type": "string"}, "args": {"type": "object"}},
                    "required": ["tool", "args"]}}}, "required": ["actions"]},
            permission="input", impact="reversible", handler=_h_agent_only),
        ToolSpec(
            name="ask_user",
            description=("Ask the user a short question and wait for the answer, when the "
                         "request is ambiguous and a wrong guess would cost them something. "
                         "Offer options when there are a few obvious choices. Never ask for "
                         "passwords or codes."),
            json_schema={"type": "object", "properties": {
                "question": {"type": "string"},
                "options": {"type": "array", "items": {"type": "string"}, "maxItems": 6}},
                "required": ["question"]},
            permission="none", impact="read", handler=_h_agent_only),
        ToolSpec(
            name="start_guide",
            description=("Guide the user through a task on their own screen: Aether points at "
                         "each step and waits for the user to do it. Use when the user wants "
                         "something done; answer questions yourself. This ends your turn."),
            # The loop checks the goal itself, so that a missing and a blank one get one answer.
            json_schema={"type": "object", "properties": {
                "goal": {"type": "string", "description": "what the user wants done"}}},
            permission="none", impact="read", handler=_h_start_guide),
    ]
