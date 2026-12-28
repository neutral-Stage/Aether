"""Instant commands in the sidecar: run them with no ``Agent`` and no model.

``InstantRunner`` recognizes a command (aether/core/instant.py, and the older one-step requests
of aether/core/fast_router.py) and runs it through the same tools, policy and audit log as the
agent, without the pause that lets the screen settle. It answers None for everything that is not
certainly a command, that the policy would ask about, or that failed: the caller then takes the
normal path. ``server.py`` hands over what only it knows through ``configure``.

A command that acts is left to the normal path in Dry-run and Guide, which answers in the way of
the mode. In Background it acts at once, as in Drive: the user just told Aether to.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from aether.core import fast_router, instant
from aether.core import mode as mode_ctl
from aether.core import stop as stop_ctl
from aether.core.audit_log import AuditLog
from aether.core.config import Config, config_path, load_config
from aether.core.focus import FocusTracker
from aether.core.metrics import MetricsCollector
from aether.core.policy import Policy
from aether.core.world_model import WorldModel
from aether.tools.registry import DEFAULT_REGISTRY, AgentContext

from . import companion

log = logging.getLogger(__name__)

T = TypeVar("T")

_MAX_CHARS = 200      # far beyond any command; the grammar has the exact limits
_FAILED = ("ERROR", "Failed", "Unknown tool")

_run_lock = threading.Lock()       # the actions of two commands must not interleave
_executing = threading.Event()     # set only by the command that holds the lock


def executing() -> bool:
    """Whether a command is acting right now. No run may start in the middle of it."""
    return _executing.is_set()


@dataclass
class InstantResult:
    result: str            # "" for the new action commands; the tool's first line for the others
    label: str             # HUD line
    silent: bool           # True for the new action commands
    tools: list[str] = field(default_factory=list)
    stopped: bool = False  # a STOP ended it; the caller must not go on to the normal path
    partial: bool = False  # a later action failed; the label says how far it got


@dataclass(frozen=True)
class _Command:
    actions: tuple[tuple[str, dict], ...]
    label: str
    silent: bool
    at_pointer: bool = False
    is_scroll: bool = False
    answer: str = ""       # what to say when there is nothing to run


class InstantRunner:
    def __init__(self, *, registry: Any, policy: Policy, ctx: Any, audit: Any,
                 metrics: MetricsCollector,
                 front_bundle: Callable[[], str | None],
                 pointer: Callable[[], tuple[float, float] | None],
                 busy: Callable[[], bool],
                 clear_stop: Callable[[], None],
                 clock: Callable[[], float] = time.monotonic,
                 front_app: Callable[[], str | None] = lambda: None) -> None:
        """``busy``: a run is active, or a stopped one is winding down. ``front_app`` is the front
        app's name, by which the policy knows a terminal or an editor. All are called from whatever
        thread ``try_run`` runs in."""
        self._registry = registry
        self._policy = policy
        self._ctx = ctx
        self._audit = audit
        self._metrics = metrics
        self._front_bundle = front_bundle
        self._front_app = front_app
        self._pointer = pointer
        self._busy = busy
        self._clear_stop = clear_stop
        self._clock = clock
        self._focus = FocusTracker()
        self._last: instant.LastScroll | None = None

    def try_run(self, text: str, *, source: str = "run",
                run_id: str | None = None) -> InstantResult | None:
        """Run ``text`` if it is an instant command. Blocks; call it in a thread.

        None means that the normal path has to take it: nothing was done. It raises only once an action was begun:
        do not run the text again then. ``run_id`` is for the audit log, which gets one of its own
        without it.
        """
        started = time.perf_counter()
        run_id = run_id or f"instant-{uuid.uuid4().hex[:8]}"
        generation = stop_ctl.generation()     # a STOP from here on is meant for this command
        text = (text or "").strip()
        if not text or len(text) > _MAX_CHARS:
            return None
        if not _run_lock.acquire(blocking=False):
            if self._deciding(self._match, text, source) is None:
                return None                    # a task does not wait for the command that runs
            _run_lock.acquire()
        try:
            plan = self._deciding(self._plan, text, source)
            if plan is None:
                return None
            _executing.set()
            try:
                if not (self._deciding(self._may_start, generation)
                        and self._deciding(self._record_said, text, source, run_id)):
                    return None
                return self._run(*plan, generation, started, run_id)
            finally:
                _executing.clear()
        finally:
            _run_lock.release()

    @staticmethod
    def _deciding(step: Callable[..., T], *args: Any) -> T | None:
        """What ``step`` returns, or None when it raises: nothing has been done yet, so the
        normal path can take over. From the first action on that would do it twice."""
        try:
            return step(*args)
        except Exception:  # noqa: BLE001
            log.warning("an instant command could not be decided on", exc_info=True)
            return None

    def _plan(self, text: str, source: str) -> tuple[_Command, list[tuple[str, dict]]] | None:
        """The command and its actions. None when it is not one, or may not run now."""
        if self._busy() or self._policy.should_block_goal(text):
            return None
        command = self._match(text, source)
        if command is None or not self._allowed(command):
            return None
        actions = self._placed(command)
        return None if actions is None else (command, actions)

    def _may_start(self, generation: int) -> bool:
        """The last check, once no new run can start. Lifts a STOP that is over."""
        if self._busy():                       # a run got in before the gate was closed
            return False
        if stop_ctl.is_set() and stop_ctl.generation() == generation:
            self._clear_stop()                 # left over from before, as when a run starts
            return not stop_ctl.is_set() or stop_ctl.generation() != generation
        return True

    def _record_said(self, text: str, source: str, run_id: str) -> bool:
        """What was said, for the audit log, as a run records its goal when it starts."""
        self._audit.record("instant_command", run_id=run_id, summary=text[:500],
                           extra={"instant": True, "source": source})
        return True

    def _match(self, text: str, source: str) -> _Command | None:
        found = instant.match(text, source=source, front_bundle=self._front_bundle(),
                              last=self._last, now=self._clock())
        if found is not None:
            return _Command(found.actions, found.label, silent=True,
                            at_pointer=found.at_pointer, is_scroll=found.kind == "scroll")
        intent = fast_router.match(text) if source == "run" else None
        if intent is None:
            return None
        if intent.tool is None:                # "what app is this"
            app = self._front_app()
            answer = f"This is {app}."
            return _Command((), answer, silent=False, answer=answer) if app else None
        return _Command(((intent.tool, intent.args),),
                        self._registry.describe_call(intent.tool, intent.args), silent=False)

    def _allowed(self, command: _Command) -> bool:
        """Whether the mode lets every action run, and the policy does without asking."""
        acts = mode_ctl.acts(mode_ctl.current())
        self._focus.reset()
        self._focus.seed(self._front_app())
        focus = self._focus.state()
        for name, args in command.actions:
            spec = self._registry.get(name)
            if (spec is None
                    or (not acts and mode_ctl.is_acting_call(name, spec.impact, args))
                    or not self._policy.allows_tool(spec)
                    or self._policy.requires_confirm(spec, args, focus)):
                return False
        return True

    def _placed(self, command: _Command) -> list[tuple[str, dict]] | None:
        """The actions, at the pointer where they need it. None when it cannot be read."""
        if not command.at_pointer:
            return list(command.actions)
        point = self._pointer()
        if point is None:
            return None
        at = {"x": point[0], "y": point[1], "space": "screen"}
        return [(name, {**args, **at}) for name, args in command.actions]

    def _run(self, command: _Command, actions: list[tuple[str, dict]], generation: int,
             started: float, run_id: str) -> InstantResult | None:
        done: list[str] = []
        observation = command.answer

        def stopped() -> bool:
            return stop_ctl.is_set() or stop_ctl.generation() != generation

        def stopped_result() -> InstantResult:
            return InstantResult("Stopped by user.", "Stopped", silent=False, tools=done,
                                 stopped=True)

        for name, args in actions:
            if stopped():
                return stopped_result()
            # Read for each action: the context lives on, and the mode can change in between.
            stored = mode_ctl.current()
            self._ctx.mode = "drive" if mode_ctl.acts(stored) else stored
            tool_started = time.perf_counter()
            try:
                observation = self._registry.dispatch(name, args, self._ctx, settle=False)
            except stop_ctl.StopRequested:
                return stopped_result()
            finished = time.perf_counter()
            failed = observation.startswith(_FAILED)
            self._metrics.record_tool(name, (finished - tool_started) * 1000, error=failed)
            self._audit.record("action", run_id=run_id, tool=name, tool_args=args,
                               summary=_first_line(observation)[:120], extra={"instant": True})
            if failed:
                if stopped():
                    return stopped_result()
                if not done:
                    return None
                break                          # what ran must not run again
            done.append(name)

        ms = ((finished if actions else time.perf_counter()) - started) * 1000
        self._metrics.observe("instant_ms", ms)
        self._metrics.inc("instant_commands")
        if command.silent:                     # opening an app waits for its window
            self._metrics.warn_if_slow("instant_ms", ms)
        if command.is_scroll:
            args = actions[-1][1]
            self._last = instant.LastScroll(args["direction"], args["amount"], self._clock())
        result = "" if command.silent else _first_line(observation) or "Done."
        partial = len(done) < len(actions)
        label = command.label
        if partial:                            # only scrolling by pages has several actions
            label += f" {len(done)} page{'s' * (len(done) > 1)} of {len(actions)}"
        if done:                               # and not only an answer
            place = actions[0][1] if command.at_pointer else None
            companion.tell(lambda feed: feed.instant(label, place))
        return InstantResult(result, label, command.silent, done, partial=partial)


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


# ---- the sidecar's runner -------------------------------------------------------------------

@dataclass(frozen=True)
class _Hooks:
    busy: Callable[[], bool]
    clear_stop: Callable[[], None]


_hooks: _Hooks | None = None
_built: tuple[dict, InstantRunner] | None = None      # with the config it was built from
_build_lock = threading.Lock()


def configure(*, busy: Callable[[], bool], clear_stop: Callable[[], None]) -> None:
    """``busy()``: a run is active or a stopped one is winding down. ``clear_stop()`` lifts a
    STOP that is over, and leaves any other alone. Both have to work from any thread."""
    global _hooks, _built
    _hooks, _built = _Hooks(busy, clear_stop), None


_loaded: tuple[tuple, Config] | None = None      # with the state of the file it came from


def _config() -> Config:
    """``load_config()``, but the file is only read again once it has changed."""
    global _loaded
    path = config_path()
    try:
        stat = path.stat()     # before reading, so that a change meanwhile is seen next time
    except OSError:
        return load_config()
    state = (path, stat.st_mtime_ns, stat.st_size, stat.st_ino)
    if _loaded is None or _loaded[0] != state:
        _loaded = (state, load_config())
    return _loaded[1]


def runner() -> InstantRunner | None:
    """The warm runner; None when ``agent.fast_router`` is off. Looks at the config file each time,
    so that careful mode or a capability switched off counts at once, as it does for an agent
    run."""
    global _built
    if _hooks is None:
        return None
    cfg = _config()
    if not bool(cfg.get("agent", "fast_router", default=True)):
        return None
    with _build_lock:
        if _built is None or _built[0] != cfg.raw:
            _built = (cfg.raw, _build(cfg, _hooks))
        return _built[1]


def _build(cfg: Config, hooks: _Hooks) -> InstantRunner:
    return InstantRunner(
        registry=DEFAULT_REGISTRY,
        policy=Policy.from_config(cfg),
        ctx=AgentContext(
            careful=cfg.careful,
            world=WorldModel(),
            browser_headless=cfg.browser_headless,
            browser_attach_mode=cfg.browser_attach_mode,
            browser_cdp_url=cfg.browser_cdp_url,
        ),
        audit=_CurrentAuditLog(cfg),
        metrics=MetricsCollector.get(),
        front_bundle=lambda: _front("bundle"),
        front_app=lambda: _front("name"),
        pointer=_pointer,
        busy=hooks.busy,
        clear_stop=hooks.clear_stop,
    )


class _CurrentAuditLog:
    """Every agent run replaces the audit log object. Writing to an old one would break the
    hash chain, so the current one is looked up for each record."""

    def __init__(self, cfg: Config) -> None:
        audit = cfg.get("audit") or {}
        self._settings = {"path": audit.get("path"), "enabled": bool(audit.get("enabled", True))}

    def record(self, event_type: str, **fields: Any) -> str | None:
        return AuditLog.get(**self._settings).record(event_type, **fields)


def _front(key: str) -> str | None:
    from aether.perception import accessibility

    return accessibility.frontmost_app().get(key) or None


def _pointer() -> tuple[float, float] | None:
    from aether.perception import screen

    return screen.cursor_position()
