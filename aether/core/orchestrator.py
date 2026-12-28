"""The Phase 2 agent loop: dual-loop perceive→route→reason→gate→act→verify→observe.

Fast loop (local_fast): reflexive steps when AX is sufficient.
Slow loop (cloud_frontier): planning, recovery, novel goals.
Vision path: OCR/VLM when AX misses.

Both loops share the WorldModel blackboard.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .batch_stream import BATCH_TOOL, leading_items
from .config import Config, ROOT, switch
from .llm import (INVALID_ARGS_KEY, LLM, LLMResponse, TokenGate, collapse_tool_results,
                  prune_images, step_with_tokens)
from .router import Router, RouteTier, RouterConfig
from .world_model import VerificationExpectation, WorldModel
from .focus import FocusState, FocusTracker, is_command_surface_app
from .policy import CLICK_TOOLS, Policy
from .prompt_context import frame, with_context
from .providers import endpoint_url, is_loopback_url
from .planner import plan_goal, replan
from . import drafts
from . import mode as mode_ctl
from . import session_grants
from . import stop as stop_ctl
from .audit_log import AuditLog
from ..effectors import executor as executor_fx
from ..knowledge import loader as knowledge
from ..memory.store import MemoryStore
from ..memory.skills import SkillStore
from ..tools.registry import AgentContext, Registry, ToolSpec, DEFAULT_REGISTRY
from ..tools.mcp_client import MCPClient
from ..voice.tts import TTS
from ..core.metrics import MetricsCollector

if TYPE_CHECKING:
    from ..hud.overlay import HUD
    from .early import EarlyExecutor

log = logging.getLogger(__name__)

def record_usage_for_response(metrics, resp) -> None:  # noqa: ANN001
    """Record token usage for an LLMResponse if the backend reported any."""
    if resp is None:
        return
    in_tok = getattr(resp, "input_tokens", None)
    out_tok = getattr(resp, "output_tokens", None)
    if in_tok is None and out_tok is None:
        return
    try:
        metrics.record_llm_usage(getattr(resp, "backend", "unknown"), in_tok, out_tok,
                                 model=getattr(resp, "model", None))
    except Exception:  # noqa: BLE001 — metrics must never break the agent loop
        pass


_FALLBACK_SYSTEM_PROMPT = (
    "You are Aether, an AI agent that operates a real macOS computer on the user's "
    "behalf using the provided tools. Call get_screen_context before acting, make one "
    "tool call at a time, and call finish with a short summary when the task is done."
)


# "Said it but didn't do it": a first-person promise of an action, in a reply
# that made no tool call (Samuel's guard). "Let me know …" is not a promise.
_PROMISE_RE = re.compile(
    r"\b(?:I'll|I will|I'm going to|I am going to|let me(?! know)|"
    r"(?:next|now),? I(?:'ll| will))\s+(?:\w+\s+){0,3}?"
    r"(?:open|click|type|press|run|search|navigate|go|select|create|send|move|check|look|"
    r"find|scroll|launch|write|save|close|start|try|use|drag|copy|paste|enter|fill|delete|"
    r"switch|read|add|set|change|install|download|upload)\b",
    re.IGNORECASE)
SAY_DO_NUDGE = ("You described an action but made no tool call, so nothing happened. "
                "Make the tool call now, or call finish if the task is already done.")


@dataclass
class CallOutcome:
    """What one tool call produced, for the tool_result the model sees."""

    content: str
    images: list[str] = field(default_factory=list)
    finished: bool = False       # the finish tool
    correction: str | None = None
    gui_changed: bool = False
    error: bool = False
    # A batch_actions call begun while the reply streamed (early.py): the items that ran. The
    # rest of the outcome is empty until the loop has run the others.
    batch_items: list[tuple[dict, CallOutcome]] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        """It ended in an error, was blocked or was declined: do not go on blindly."""
        return self.error or self.content.startswith(("ERROR", "User declined", "Blocked"))


@dataclass
class WouldStep:
    """One thing that a dry run would have done."""

    step: int               # the step of the run
    tool: str
    description: str        # short (Registry.describe_call)
    would_ask: bool         # it would have asked the user first
    detail: str             # what a confirmation would show, on one line (Agent._would_detail)
    logged: str             # the same for the audit log and events: without typed text


# UI tools whose effect is not visible in the accessibility tree (or that
# operate via Apple Events on background apps and report their own exit status).
_NO_SCREEN_CHECK = frozenset({
    "clipboard_set", "set_volume", "hover", "run_applescript", "mail_compose",
})
# Reversible UI actions that may be chained without a model turn in between.
BATCHABLE_TOOLS = frozenset({
    "click", "click_element", "click_text", "click_mark", "type_text", "press_key",
    "scroll", "hover", "drag", "wait", "menu_item", "focus_window",
})
_SECRET_ASK_RE = re.compile(
    r"\b(?:password|passcode|passphrase|pin(?:\s+code)?|one[- ]time\s+code|2fa|mfa|"
    r"verification\s+code|security\s+code|cvv|cvc|card\s+number|social\s+security|"
    r"seed\s+phrase|recovery\s+(?:phrase|key)|private\s+key|api\s+key)\b", re.I)


CUT_OFF_NOTE = ("Your reply was cut off here. Nothing after this ran. Look at the current state "
                "before you go on.")
NOT_RUN = "This did not run."
# What the model gets for a call that its mode held back (Agent._mode_gate). Not failures: a
# batch goes on to its next item.
DRY_RESULT = "DRY RUN: would {desc}. Nothing was done."
DRY_WOULD_ASK = " It would ask you first."
DETAIL_MAX_CHARS = 300      # of one step in the list of a dry run
TYPED_MAX_CHARS = 120       # of the text it would type
# Calls whose text can be a password, so that ``describe_call`` only counts it or leaves it out.
_TYPING_TOOLS = frozenset({"type_text", "browser_fill", "clipboard_set"})
GUIDE_RESULT = ("Guide mode: nothing was done. Point at it with point_at and tell the user "
                "what to do.")
# What the model is told about its mode at every step (Agent._request). Drive adds nothing.
DRY_NOTE = ("Mode: Dry-run. Nothing you do is carried out. Plan as if each step worked. When "
            "you finish, say in a sentence or two what the plan would achieve; the list of steps "
            "is added for you.")
GUIDE_NOTE = ("Mode: Guide. You may not act. Answer, point with point_at, or start a guide with "
              "start_guide.")
# Where no guide can be started (the command line).
GUIDE_NOTE_NO_START = "Mode: Guide. You may not act. Answer, or point with point_at."
BACKGROUND_NOTE = ("Mode: Background. The user may be using another app. You are working in "
                   "{where}. Targets taken from a screenshot may belong to the user's app.")
_MODE_NOTES = {"dry_run": DRY_NOTE, "guide": GUIDE_NOTE}
REPEATED_ID = ("This did not run: its call id repeats that of an earlier call in the same reply. "
               "Make the call again if it is still needed.")
REPLAN_NOTE = ("The last action did not produce the expected result. "
               "Re-plan and try a different approach.")


def batch_items(args: dict) -> tuple[list[dict], str]:
    """``leading_items`` of a batch_actions input, also when its JSON was broken."""
    broken_text = args.get(INVALID_ARGS_KEY)
    return leading_items(args if broken_text is None else str(broken_text))


def clean_history(history: list[dict] | None, max_turns: int = 20) -> list[dict]:
    """Earlier conversation turns as strictly alternating user/assistant text
    ending with an assistant turn (so the new goal follows as a user turn)."""
    out: list[dict] = []
    for turn in (history or [])[-max_turns:]:
        role = turn.get("role") if isinstance(turn, dict) else None
        text = str(turn.get("content") or "").strip() if isinstance(turn, dict) else ""
        if role not in ("user", "assistant") or not text:
            continue
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n" + text[:4000]
        else:
            out.append({"role": role, "content": text[:4000]})
    while out and out[0]["role"] != "user":
        out.pop(0)
    if out and out[-1]["role"] != "assistant":
        out.pop()
    return out


def _stdin_answer(question: str, options: list[str]) -> str | None:
    """CLI fallback for ask_user."""
    import sys

    if not sys.stdin or not sys.stdin.isatty():
        return None
    hint = f" [{' / '.join(options)}]" if options else ""
    try:
        return input(f"\n❓ {question}{hint}\n> ")
    except (EOFError, OSError):
        return None


# Every character that ``str.splitlines`` ends a line at.
_LINE_BREAKS = dict.fromkeys(map(ord, "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029"), "⏎")


def _mark_breaks(value: Any) -> Any:
    """``value``, an argument of a call or all of them, with ⏎ for each line break in its texts.
    Without it a second command would read as an argument of the first. Keeps the length, which
    a description may give."""
    if isinstance(value, str):
        return value.translate(_LINE_BREAKS)
    if isinstance(value, dict):
        return {key: _mark_breaks(v) for key, v in value.items()}
    return [_mark_breaks(v) for v in value] if isinstance(value, list) else value


def _one_line(text: str, limit: int) -> str:
    """``text`` without its line breaks, so that they do not look like another step of a list,
    and with a mark where it is cut. The marks of ``_mark_breaks`` stay, one for blank lines."""
    text = " ".join(filter(None, (line.strip() for line in text.splitlines())))
    text = re.sub(r"\s*⏎[\s⏎]*", " ⏎ ", text).strip(" ⏎")
    return text if len(text) <= limit else f"{text[:limit]}…"


def promises_action(text: str | None) -> bool:
    return bool(text and _PROMISE_RE.search(text))


def load_system_prompt() -> str:
    """The operating rules, from the single source shared/prompts/system.txt."""
    try:
        text = (ROOT / "shared" / "prompts" / "system.txt").read_text(encoding="utf-8").strip()
    except OSError:
        log.warning("shared/prompts/system.txt missing; using the minimal prompt")
        return _FALLBACK_SYSTEM_PROMPT
    return text or _FALLBACK_SYSTEM_PROMPT


BASE_SYSTEM_PROMPT = load_system_prompt()


class Agent:
    # The latest STOP when the run began (stop_ctl.generation()); None before the first run.
    _stop_generation: int | None = None
    # When this run began, until its first tool is dispatched (first_action_ms).
    _first_action_from: float | None = None
    # The system prompt of a run that keeps it the same (_stable_prompt_on), else None.
    _stable_system: str | None = None
    # Runs the calls of the reply being written (_early_executor); closed with the run.
    _early: EarlyExecutor | None = None
    # Set once the run is over. A new one for every run: what is left of an older run keeps its own.
    _over: threading.Event | None = None
    # Whether the latest call got as far as its tool.
    _tool_began = False
    # What this run ends with, once it has started a guide.
    _guiding: str | None = None
    # Completes the trace of a batch that began while the reply streamed (_early_executor).
    _batch_record: Callable[[dict, str], None] | None = None
    # The call that is being dispatched: step, tool and description. For ``_announce``.
    _current_call: tuple[int, str, str] | None = None

    def __init__(
        self,
        config: Config,
        registry: Registry | None = None,
        hud: "HUD | None" = None,
    ):
        self.cfg = config
        # Read once, so that a run keeps the mode it started with (core/mode.py).
        self.mode: str = mode_ctl.normalize(config.get("agent", "mode", default="drive"))
        # What the latest run would have done, in order (Dry-run only).
        self.would_steps: list[WouldStep] = []
        self.confirm_async: Callable[[str], Awaitable[bool]] | None = None
        # Outgoing messages: (description, draft fields) -> (approved, the user's edits).
        self.confirm_draft_async: Callable[[str, list[dict]],
                                           Awaitable[tuple[bool, dict[str, str]]]] | None = None
        # Rule-of-two confirmation that can be extended to the whole conversation:
        # (description, what the grant would cover) -> (approved, for the conversation).
        self.confirm_grant_async: Callable[[str, str],
                                           Awaitable[tuple[bool, bool]]] | None = None
        # What the confirmation being asked is about: tool, impact, money, injection,
        # rule_of_two, draft, and click_only for make_tool. Set fresh right before
        # every confirm hook is awaited.
        self.confirm_meta: dict = {}
        # The conversation's grants (sidecar runs with a session); None elsewhere.
        self.session_grants: session_grants.SessionGrants | None = None
        # ask_user hook: (question, options) -> answer, or None on timeout/skip.
        # The sidecar sets it (question event + POST /answer); CLI uses stdin.
        self.ask_async: Callable[[str, list[str]], Awaitable[str | None]] | None = None
        # start_guide hook: (goal, stop_generation=...) -> the state of the guide session it
        # started, which goes on by itself and ends on any STOP newer than that. Raises when it
        # cannot. The sidecar sets it; without it there is no such tool.
        self.start_guide_async: Callable[..., Awaitable[dict]] | None = None
        # Structured run events (tool_call, tool_result, screenshot, text, plan,
        # question) for the app's step log; no-op unless the sidecar sets it.
        self.emit: Callable[[dict], None] | None = None
        # All model clients come from the router (configs/router.yaml). The old
        # eager Anthropic client here was never used and was built with the
        # supervisor's model id (a non-Anthropic model).
        router_path = config.get("router", "config_path")
        self.router = Router(
            router_cfg=RouterConfig.load(ROOT / router_path if router_path else None),
            anthropic_api_key=config.anthropic_api_key,
            api_keys=config.api_keys,
        )
        self.tts = TTS(
            engine=config.tts,
            voice=config.tts_voice,
            model=config.tts_model,
            groq_api_key=config.groq_api_key,
        )
        perf = config.get("performance") or {}
        self.world = WorldModel(
            ax_cache_ttl_ms=float(perf.get("ax_cache_ttl_ms", 200)),
        )
        self.registry = registry or DEFAULT_REGISTRY
        from ..plugins.loader import load_plugins

        load_plugins(self.registry, ROOT, config=config.raw)
        # Self-written tools (aether/toolsmith): register the installed my_* tools.
        from ..toolsmith.settings import Settings as ToolsmithSettings
        from ..tools import toolsmith_tools

        self.toolsmith = ToolsmithSettings.from_raw(config.raw)
        toolsmith_tools.sync_registry(self.registry, self.toolsmith)
        self._tool_repairs: dict[str, int] = {}
        mem_cfg = config.get("memory") or {}
        embed_provider = str(mem_cfg.get("embedding_provider", "hash"))
        if config.memory_enabled:
            self.memory = MemoryStore(
                config.memory_db_path,
                embedding_provider=embed_provider,
                openai_api_key=config.openai_api_key,
                openai_model=str(mem_cfg.get("openai_model", "text-embedding-3-small")),
                local_model=str(mem_cfg.get("local_model", "all-MiniLM-L6-v2")),
            )
        else:
            self.memory = None
        skills_cfg = config.get("skills") or {}
        if skills_cfg.get("enabled", True):
            self.skills = SkillStore(
                skills_cfg.get("db_path"),
                embedding_provider=embed_provider,
                openai_api_key=config.openai_api_key,
            )
        else:
            self.skills = None
        self.metrics = MetricsCollector.get()
        self.policy = Policy.from_config(config)
        # Tracks where the next synthetic keystroke/click lands, so the policy
        # can tell `type_text` into a shell from `type_text` into a text field.
        self.focus = FocusTracker()
        # Consent ledger: one Rule-of-Two confirmation per identical payload per
        # run. Cross-call state, so it cannot live in Policy as a pure function.
        self._ro2_grants: set[tuple[str, str]] = set()
        # Secrets hidden from the model in this run's tool results (shown to the user).
        self.redacted_count = 0
        audit_raw = config.get("audit") or {}
        self.audit = AuditLog.configure(
            path=audit_raw.get("path"),
            enabled=bool(audit_raw.get("enabled", True)),
        )
        self.mcp = MCPClient({
            **(config.get("mcp") or {}),
            "careful": config.careful,
        })
        self.mcp.register_with_registry(self.registry.register_dynamic)
        self.hud = hud
        self.ctx = AgentContext(
            careful=config.careful,
            world=self.world,
            memory=self.memory,
            browser_headless=config.browser_headless,
            browser_attach_mode=config.browser_attach_mode,
            browser_cdp_url=config.browser_cdp_url,
            mode=self.mode,
            announce=self._announce,
            notify=self._notify_companion,
        )
        self.ctx.locate = self._locate

    def _record_pack_learning(self, goal: str) -> None:
        """Distill a successful run into an app-specific learned recipe (Phase 10)."""
        try:
            from ..knowledge import learned
            from ..knowledge import loader as kloader
            key = kloader.resolve_pack_key(self.world.frontmost_app, self.world.bundle_id)
            if not key:
                return
            name = learned.record_success(key, goal, self.world.task_trace(),
                                          tainted=bool(self.world.untrusted_seen))
            if name:
                print(f"📖 Learned recipe '{name}' for {self.world.frontmost_app}")
        except Exception:  # noqa: BLE001 — learning must never break a run
            pass

    _NEVER_GRANT = frozenset({"remember_fact", "watch_app", "spawn_agent",
                              "spawn_graph", "send_to_agent", "delegate_to_coder"})

    def _grant_key(self, name: str, args: dict, focus) -> tuple[str, str] | None:
        """Key on the EXACT whitespace-normalized literal payload: every argument.
        Keying on the head binary would let an approved `git diff` grant
        `git config --global alias.x '!sh'`; keying on host would let an
        approved https://ok.com/page grant https://ok.com/?d=SECRET; leaving an
        argument out would let one approved write_file grant every path."""
        if name in self._NEVER_GRANT:
            return None
        norm = {str(k): (" ".join(v.split()) if isinstance(v, str) else v)
                for k, v in args.items()}
        blob = json.dumps(norm, sort_keys=True, default=str)
        if name in ("click", "click_mark"):
            blob += "|label=" + (getattr(focus, "label", "") or "")
        return (name, hashlib.sha1(blob.encode()).hexdigest()[:12])

    def _set_confirm_meta(self, spec: ToolSpec, args: dict,
                          focus: FocusState | None = None, *,
                          rule_of_two: bool, draft: bool = False) -> None:
        self.confirm_meta = {
            "tool": spec.name,
            "impact": self.policy.impact_of(spec, args, focus),
            **self.policy.confirm_flags(spec, args, focus),
            "rule_of_two": rule_of_two,
            "draft": draft,
        }

    async def _confirm(self, text: str) -> bool:
        if self.confirm_async is not None:
            return bool(await self.confirm_async(text))
        return bool(await asyncio.to_thread(self.policy.confirm, text))

    def _token_gate(self, step: int) -> TokenGate | None:
        """Stream the model's text to the app as `token` events (only when someone
        listens; JSON-looking turns are held back, see llm.TokenGate)."""
        if self.emit is None:
            return None
        return TokenGate(lambda text: self._emit({"type": "token", "step": step,
                                                  "text": text}))

    def _can_start_guide(self) -> bool:
        return self.mode == "guide" and self.start_guide_async is not None

    def _mode_note(self) -> str | None:
        """What the model is told about the mode at every step."""
        if self.mode == "guide" and not self._can_start_guide():
            return GUIDE_NOTE_NO_START
        if self.mode == "background":
            app = " ".join((self._working_app() or "").split())
            return BACKGROUND_NOTE.format(where=(
                f"{app}; read it with get_app_context and act by element name or index" if app
                else "no app yet; open or focus one first"))
        return _MODE_NOTES.get(self.mode)

    def _schemas(self) -> list[dict]:
        """Tool schemas offered to the model (make_tool only when the toolsmith is on,
        start_guide only when it can start one)."""
        schemas = self.registry.schemas()
        if not self._can_start_guide():
            schemas = [s for s in schemas if s.get("name") != "start_guide"]
        if not self.toolsmith.enabled:
            schemas = [s for s in schemas if s.get("name") != "make_tool"]
        return schemas

    def _emit(self, event: dict) -> None:
        if self.emit is None:
            return
        try:
            self.emit(event)
        except Exception:  # noqa: BLE001 — the step log must never break a run
            log.debug("emit failed", exc_info=True)

    def _announce(self, target: dict | None) -> None:
        """``ctx.announce``: the current call is about to act there. From a tool's thread."""
        if self._current_call is not None:
            step, name, desc = self._current_call
            self._emit({"type": "action_target", "step": step, "tool": name,
                        "description": desc, "target": target})

    def _notify_companion(self, state: str, label: str) -> None:
        """``ctx.notify``: a Background run waits for the user, or borrows from them."""
        self._emit({"type": "companion_notice", "state": state, "label": label})

    async def _announce_would(self, name: str, args: dict, desc: str, *, step: int) -> None:
        """Tell where a call of a dry run would act, when that can be told without acting."""
        from ..tools import targeting_tools

        if self.emit is None:
            return
        try:
            place = await asyncio.to_thread(targeting_tools.would_target, name, args, self.ctx)
            target = None if place is None else dict(zip("xywh", map(float, place)))
        except Exception:  # noqa: BLE001 - it is not known where, and that is fine
            log.debug("no place known for %s", name, exc_info=True)
            return
        if target is not None:
            self._emit({"type": "action_target", "step": step, "tool": name,
                        "description": desc, "target": target, "would": True})

    def _stopped(self) -> bool:
        """Whether a STOP hit this run. That lasts: once a hung run has been given up on, the
        flag is lifted for others, and this run must not go on when its tool returns."""
        return stop_ctl.is_set() or (self._stop_generation is not None
                                     and self._stop_generation != stop_ctl.generation())

    def _check_stop(self, over: threading.Event | None = None) -> None:
        """``over``: that of the run which the caller belongs to (``_over``)."""
        if self._stopped() or (over is not None and over.is_set()):
            raise stop_ctl.StopRequested()

    def _dispatch(self, name: str, args: dict, over: threading.Event | None = None) -> str:
        """Run a registered tool. For a worker thread, which may only be free after a STOP, or
        after the run."""
        self._check_stop(over)
        return self.registry.dispatch(name, args, self.ctx)

    async def _new_borrower(self) -> executor_fx.Borrower | None:
        """What a Background run reaches the pointer, keyboard and front app through. It starts
        in the app that is in front now. None in every other mode."""
        if self.mode != "background":
            return None
        borrower = await asyncio.to_thread(executor_fx.new_borrower, float(
            self.cfg.get("agent", "background_wait_s", default=20)))
        over = self._over
        borrower.notify = self.ctx.notify
        borrower.check_stop = lambda: self._check_stop(over)
        return borrower

    def _working_app(self) -> str | None:
        """The app a Background run works in. None in the other modes and when it has none."""
        borrower = self.ctx.borrower
        return borrower.working_app["name"] if borrower and borrower.working_app else None

    def _mark_first_action(self) -> None:
        """Record how long this run took to act. Only its first dispatch counts."""
        if self._first_action_from is not None:
            self.metrics.observe("first_action_ms",
                                 (time.perf_counter() - self._first_action_from) * 1000)
            self._first_action_from = None

    def _focus_for(self, name: str, args: dict) -> FocusState:
        """Where this call's input would land, as the policy wants it."""
        focus = self.focus.state()
        # In Background input goes to the working app, whatever is in front of the user.
        if is_command_surface_app(self._working_app() or ""):
            focus = replace(focus, surface="command")
        if name in ("click", "click_mark"):
            focus = focus.with_label(self._click_label(args, name))
        return focus

    def _held_back(self, name: str, spec: ToolSpec | None, args: dict) -> bool:
        """Whether the mode does not let this call happen: it acts, and the mode does not."""
        if spec is None or mode_ctl.acts(self.mode):
            return False
        impact = self.policy.impact_of(spec, args, self._focus_for(name, args))
        return mode_ctl.is_acting_call(name, impact, args)

    async def _mode_gate(self, name: str, spec: ToolSpec, args: dict, desc: str, *,
                         step: int, rid: str) -> CallOutcome | None:
        """What an acting call gives in Dry-run and Guide, where it does not happen; None when
        the call may go on. Asks nothing and leaves the grants alone. In Dry-run it notes the call:
        nothing else keeps it."""
        if not self._held_back(name, spec, args):
            return None
        if self.mode == "dry_run":
            focus = self._focus_for(name, args)
            would_ask = bool(name == "make_tool"     # asks by itself, always (_make_tool)
                             or self.policy.requires_confirm(spec, args, focus)
                             or self.policy.is_rule_of_two_risk(
                                 spec, args, self._context_is_untrusted(), focus))
            detail = self._would_detail(spec, args, desc, focus)
            logged = desc if name in _TYPING_TOOLS else detail
            self.would_steps.append(WouldStep(step, name, desc, would_ask, detail, logged))
            self.audit.record("would_action", run_id=rid, tool=name, summary=logged,
                              extra={"would_ask": would_ask})
            self._emit({"type": "would_action", "step": step, "tool": name,
                        "description": desc, "detail": logged, "would_ask": would_ask})
            await self._announce_would(name, args, desc, step=step)
            text = DRY_RESULT.format(desc=desc) + (DRY_WOULD_ASK if would_ask else "")
        else:
            text = GUIDE_RESULT
        print(f"   ↳ {text}")
        return CallOutcome(text)

    def _would_detail(self, spec: ToolSpec, args: dict, desc: str, focus: FocusState) -> str:
        """All of what the call would do, as a confirmation words it, on one line. ``desc``
        leaves things out, and the user goes by this list. A cut is marked, and so are the line
        breaks of a command, a script or a text. Typed text is shown, as it can be a command, but
        without secrets."""
        if spec.name in _TYPING_TOOLS and "text" in args:
            typed = self.policy.redact_text(str(args["text"]))
            args = {**args, "text": _one_line(_mark_breaks(typed), TYPED_MAX_CHARS)}
        try:
            if spec.name == "make_tool":
                from ..toolsmith import store
                from ..tools import toolsmith_tools

                manifest = toolsmith_tools.manifest_from_args(args)
                text = toolsmith_tools.approval_text(
                    manifest, replacing=store.load(manifest.name) is not None)
            else:
                # The name of a control is no text with lines, and the policy reads it.
                shown = args if spec.name in CLICK_TOOLS else _mark_breaks(args)
                text = self.policy.describe_operation(spec, shown, focus, full=True)
        except Exception:  # noqa: BLE001 - odd arguments: nothing runs, so the run goes on
            log.debug("no full description of %s", spec.name, exc_info=True)
            text = ""
        return _one_line(text or desc, DETAIL_MAX_CHARS)

    def _dry_run_result(self, answer: str, *, logged: bool = False) -> str:
        """The answer of a dry run, then what it would have done, from the notes of the gate.
        ``logged``: as the audit log may have it."""
        if self.would_steps:
            would = "\n".join(["Aether would:", *(
                f"{n}. {s.logged if logged else s.detail}{' (would ask first)' if s.would_ask else ''}"
                for n, s in enumerate(self.would_steps, 1))])
        else:
            would = "Aether would do nothing."
        return f"{answer.rstrip()}\n\n{would}" if answer.strip() else would

    def _step_limit(self) -> int:
        """How many model calls this run may make. A dry run ends sooner."""
        if self.mode != "dry_run":
            return self.cfg.max_steps
        return min(self.cfg.max_steps,
                   int(self.cfg.get("agent", "dry_run_max_steps", default=12)))

    async def _execute_call(self, name: str, args: dict, *, step: int, rid: str,
                            in_batch: bool = False) -> CallOutcome:
        """Validate, gate, dispatch and verify ONE tool call.

        Every path to a tool goes through here: top-level calls, each action
        of batch_actions, and nothing else, so the policy gate cannot be
        skipped. Raises stop_ctl.StopRequested when STOP is pressed, and when the
        run ends before the tool is dispatched.
        """
        over = self._over
        self._tool_began = False
        self._check_stop(over)
        args = args if isinstance(args, dict) else {}
        spec = self.registry.get(name)
        if spec is None and not mode_ctl.acts(self.mode):
            # Nothing here says what it would do, so the gate could not judge it.
            print(f"→ step {step}: unknown tool {name}")
            return CallOutcome(f"Unknown tool: {name}", error=True)
        # A call that the mode holds back does not happen, so nothing keeps, shows or says it
        # as an action. Of a batch, the items that do run speak for themselves.
        held_back = self._held_back(name, spec, args) or (
            name == BATCH_TOOL and not mode_ctl.acts(self.mode))
        if not held_back:
            self.world.record_tool_call(name, args)
        desc = self.registry.describe_call(name, args)
        print(f"→ step {step}: {desc}")
        if not held_back:
            self.world.record_action(desc)
            self._hud_update(step=desc, last_action=desc)

        if self.cfg.narrate and not held_back and name not in (
            "get_screen_context", "finish", "analyze_screen", BATCH_TOOL,
        ):
            await self.say_async(desc)

        # A batch with a broken tail still runs its good leading items.
        broken_batch = (name == BATCH_TOOL and INVALID_ARGS_KEY in args
                        and bool(batch_items(args)[0]))
        if INVALID_ARGS_KEY in args and not broken_batch:
            return CallOutcome(
                f"ERROR: the arguments for {name} were not valid JSON "
                f"({str(args[INVALID_ARGS_KEY])[:120]!r}). Call {name} again with a "
                "JSON object that matches its schema.", error=True)
        missing = [k for k in ((spec.json_schema.get("required") or []) if spec else [])
                   if k not in args]
        if missing and not broken_batch:
            return CallOutcome(f"ERROR: {name} needs {', '.join(missing)}. Call it again "
                               "with every required argument.", error=True)
        if spec and not self.policy.allows_tool(spec):
            return CallOutcome(f"Permission denied for {name} ({spec.permission}).", error=True)

        if name == BATCH_TOOL:
            if in_batch:
                return CallOutcome("ERROR: batch_actions cannot be nested.", error=True)
            return await self._execute_batch(args, step=step, rid=rid)
        if name == "ask_user":
            return await self._ask_user(args, rid=rid)
        if name == "point_at":
            return await self._point_at(args, step=step)
        if name == "start_guide":
            return await self._start_guide(args, step=step)
        if name == "make_tool" and spec:
            gated = await self._mode_gate(name, spec, args, desc, step=step, rid=rid)
            if gated is not None:
                return gated
            return await self._make_tool(spec, args, step=step, rid=rid)

        from ..tools import integration_tools

        disabled_msg = integration_tools.disabled_message(name)
        if disabled_msg is not None:
            return CallOutcome(disabled_msg, error=True)

        shell_text = self.policy.shell_payload(name, args) if spec else None
        if shell_text is not None and not self.policy.allows_shell_path(shell_text):
            return CallOutcome("Shell command blocked: path outside approved roots.", error=True)
        blocked_path = next((fp for fp in self.policy.file_paths(name, args)
                             if not self.policy.allows_file_path(fp)), None)
        if blocked_path is not None:
            return CallOutcome(f"Blocked: {blocked_path} is outside the approved folders "
                               "(policy.approved_file_roots).", error=True)

        untrusted = self._context_is_untrusted()
        focus = self._focus_for(name, args)
        ro2 = bool(spec and self.policy.is_rule_of_two_risk(spec, args, untrusted, focus))
        if spec:
            gated = await self._mode_gate(name, spec, args, desc, step=step, rid=rid)
            if gated is not None:
                return gated
        # Ask once per identical payload per run, or not at all when the user
        # approved it for the whole conversation. Applies ONLY to rule-of-two
        # confirmations — never to destructive or careful mode, and never to
        # the _NEVER_GRANT tools. A grant is recorded only after a yes.
        grant_key = None
        session_scope: tuple[tuple[str, str], str] | None = None
        if ro2 and spec and not self.policy.requires_confirm(spec, args, focus):
            grant_key = self._grant_key(name, args, focus)
            if grant_key is not None:
                session_scope = session_grants.scope(name, args, grant_key)
                if grant_key in self._ro2_grants:
                    ro2 = False
                elif (self.session_grants is not None
                        and session_scope[0] in self.session_grants):
                    ro2 = False
                    self.audit.record("confirmation", run_id=rid, tool=name, confirmed=True,
                                      summary=self.policy.describe_operation(
                                          spec, args, focus)[:200],
                                      extra={"rule_of_two": True, "granted_for": "conversation",
                                             "grant": self.session_grants.label(
                                                 session_scope[0])})
        edited: list[str] = []          # draft fields the user changed before approving
        if spec and (self.policy.requires_confirm(spec, args, focus) or ro2):
            # Surface the EXACT operation for destructive / rule-of-two actions
            # so injected screen text can't disguise the ask.
            if ro2 or self.policy.impact_of(spec, args, focus) == "destructive":
                confirm_text = self.policy.describe_operation(spec, args, focus)
                if ro2:
                    # Name the source: taint is sticky, so a confirm can land
                    # several steps after the read that caused it.
                    via = getattr(self.world, "untrusted_source", "") or "context"
                    confirm_text = (f"⚠️ This run read untrusted content (via {via}). "
                                    "Approve this EXACT action?\n" + confirm_text)
            else:
                confirm_text = desc
            draft = drafts.draft_fields(name, args) if self.confirm_draft_async else None
            remember = False
            offer = (session_scope is not None and self.session_grants is not None
                     and self.confirm_grant_async is not None)
            self._set_confirm_meta(spec, args, focus, rule_of_two=ro2,
                                   draft=draft is not None)
            if draft is not None and self.confirm_draft_async is not None:
                ok, edits = await self.confirm_draft_async(confirm_text, draft)
                if ok:
                    args, edited = drafts.apply_edits(args, draft, edits)
            elif offer and session_scope is not None and self.confirm_grant_async is not None:
                ok, remember = await self.confirm_grant_async(confirm_text, session_scope[1])
                remember = bool(ok and remember)
            else:
                ok = await self._confirm(confirm_text)
            if ok and grant_key is not None and not edited:
                self._ro2_grants.add(grant_key)
                if remember and session_scope is not None and self.session_grants is not None:
                    self.session_grants.add(*session_scope)
            extra: dict = {"rule_of_two": ro2, "edited": edited}
            if remember and session_scope is not None:
                extra["granted_for"] = "conversation"
                extra["grant"] = session_scope[1]
            self.audit.record("confirmation", run_id=rid, tool=name, confirmed=ok,
                              summary=confirm_text[:200], extra=extra)
            if not ok:
                return CallOutcome("User declined this action.", error=True)
            if edited:
                desc = f"{desc} (edited by the user: {', '.join(edited)})"

        self._check_stop(over)     # either may have come while the user was asked

        # Update focus AFTER the gate (this call was judged against the PREVIOUS
        # state) and BEFORE dispatch, so the next call is gated against where
        # this one leaves the input target.
        self.focus.observe(name, args, self.world)

        if name == "finish":
            return CallOutcome(self._guiding or str(args.get("message", "Done.")),
                               finished=True)

        # Verify-after-act: snapshot before actions that should change the screen.
        # Shell, file, network, agent and self-written tools leave the UI alone, so
        # an unchanged screen after them is not a failure.
        expectation = self._verification_for_tool(name, args)
        # The check looks at the front app. In Background that can be another one than the tool
        # worked in, and no tool brings an app there.
        visible = self.ctx.borrower is None or (
            expectation is None and self._working_app() == self.world.frontmost_app)
        if visible and spec and spec.impact != "read" and (
                expectation is not None
                or (spec.permission == "input" and name not in _NO_SCREEN_CHECK)):
            self.world.begin_action_verification(expectation)

        self._emit({"type": "tool_call", "step": step, "tool": name, "description": desc})
        tool_start = time.time()
        self.ctx.pending_images = []
        self._mark_first_action()
        self._current_call = (step, name, desc)
        self._tool_began = True
        if name.startswith("my_") and self.toolsmith.enabled:
            observation = await self._run_my_tool(name, args, step=step, rid=rid)
        else:
            observation = await asyncio.to_thread(self._dispatch, name, args, over)
        tool_err = observation.startswith("ERROR")
        observation = self._hide_secrets(name, spec, observation, step=step)
        if edited and not tool_err:
            observation = (f"(The user edited {', '.join(edited)} before approving; what was "
                           f"sent is: " + "; ".join(f"{k}={str(args.get(k))[:200]!r}"
                                                     for k in edited) + ")\n" + observation)
        self.metrics.record_tool(name, (time.time() - tool_start) * 1000, error=tool_err)
        first_line = observation.splitlines()[0][:120] if observation else ""
        self.audit.record("action", run_id=rid, tool=name, tool_args=args,
                          summary=first_line if not tool_err else f"ERROR: {first_line}")
        print(f"   ↳ {first_line}")
        self.world.record_observation(observation, source=name)

        correction = None
        if not self.world.verify(None, observation):
            fail_msg = (f"VERIFY FAILED after {name}: screen state did not change as "
                        f"expected (failures={self.world.step_failure_count}). "
                        "Try analyze_screen, browser tools, or AppleScript.")
            print(f"   ⚠️ {fail_msg}")
            observation = observation + "\n\n" + fail_msg
            correction = fail_msg
        # AX miss detection for click
        if name == "click" and "not found" in observation.lower():
            correction = observation

        images, self.ctx.pending_images = list(self.ctx.pending_images), []
        self._emit({"type": "tool_result", "step": step, "tool": name, "ok": not tool_err,
                    "summary": first_line})
        for img in images:
            self._emit({"type": "screenshot", "step": step, "tool": name, "path": img})
        gui = bool(spec and spec.permission == "input" and spec.impact != "read" and not tool_err)
        return CallOutcome(observation, images=images, correction=correction,
                           gui_changed=gui, error=tool_err)

    def _hide_secrets(self, name: str, spec, text: str, *, step: int) -> str:  # noqa: ANN001
        """Redact secrets from a tool result before the model, the audit log or the
        step log see it, and tell the app how many were hidden."""
        screen = bool(spec and spec.permission == "screen") or name == "browser_get_text"
        clean, hidden = self.policy.redact_observation(text, screen=screen)
        if hidden:
            self.redacted_count += hidden
            self._emit({"type": "redaction", "step": step, "tool": name, "count": hidden,
                        "total": self.redacted_count})
        return clean

    async def _execute_batch(self, args: dict, *, step: int, rid: str,
                             ran: Sequence[tuple[dict, CallOutcome]] = (),
                             cut_off: bool = False) -> CallOutcome:
        """Run the well-formed leading actions (at most 5, reversible UI actions) in a
        row, each through the full gate; stop at the first one that fails, is blocked or
        is declined. The result says what was not run. ``ran`` are the first actions with
        their outcomes, when they ran already; with ``cut_off`` no others run."""
        actions, note = batch_items(args)
        if cut_off:
            note = "The rest of the batch did not run." if len(actions) > len(ran) else note
            actions = actions[:len(ran)]
        if not actions:
            return CallOutcome(f"ERROR: {note}", error=True)
        lines: list[str] = []
        images: list[str] = []
        gui = False
        correction = None
        for n, action in enumerate(actions, 1):
            tool, sub_args = action["tool"], action.get("args", {})
            if n > len(ran) and tool not in BATCHABLE_TOOLS:
                lines.append(f"{n}. {tool or '?'}: ERROR not allowed in a batch "
                             f"(allowed: {', '.join(sorted(BATCHABLE_TOOLS))}). Stopped.")
                break
            out = ran[n - 1][1] if n <= len(ran) else await self._execute_call(
                tool, sub_args, step=step, rid=rid, in_batch=True)
            first = out.content.splitlines()[0][:160] if out.content else ""
            lines.append(f"{n}. {self.registry.describe_call(tool, sub_args)}: {first}")
            images = out.images or images
            gui = gui or out.gui_changed
            correction = out.correction or correction
            if out.failed:
                lines.append(f"Stopped after action {n}; the rest did not run.")
                return CallOutcome("\n".join(lines), images=images, correction=correction,
                                   gui_changed=gui, error=True)
        else:
            if note:
                lines.append(note)
        return CallOutcome("\n".join(lines), images=images, correction=correction,
                           gui_changed=gui)

    # ---- acting while the model writes (early.py) ----------------------------------------

    def _early_executor(self, step: int, rid: str) -> EarlyExecutor | None:
        """What runs this step's calls while the reply streams; None when that is off.
        ``run_async`` closes it however the run ends."""
        if not switch(self.cfg.get("agent", "early_actions"), True):
            return None
        from .early import EarlyExecutor

        self._batch_record = None
        self._early = EarlyExecutor(self._execute_early, loop=asyncio.get_running_loop(),
                                    step=step, rid=rid)
        return self._early

    async def _execute_early(self, name: str, args: dict, *, step: int, rid: str,
                             in_batch: bool = False) -> CallOutcome:
        """``_execute_call`` for a call of a reply that is still being written."""
        self._check_stop()
        self.metrics.inc("early_actions")
        if in_batch and self._batch_record is None and mode_ctl.acts(self.mode):
            # The batch itself comes before its actions in the traces, as in _execute_call.
            print(f"→ step {step}: actions in a row, as they are written")
            self._batch_record = self.world.reserve_call(BATCH_TOOL, "actions in a row")
        return await self._execute_call(name, args, step=step, rid=rid, in_batch=in_batch)

    async def _finish_call(self, call: dict, early: CallOutcome | None, *, cut_off: bool,
                           step: int, rid: str) -> CallOutcome:
        """The outcome of one call of the finished reply, of which ``early`` ran already.
        Only what has not run is run now, and nothing when the reply was cut off."""
        name, args = call["name"], call["input"]
        if early is None:
            if cut_off:
                return CallOutcome(NOT_RUN)
            return await self._execute_call(name, args, step=step, rid=rid)
        if not early.batch_items:
            return early
        if self._batch_record is not None:
            self._batch_record(args, self.registry.describe_call(name, args))
            self._batch_record = None
        return await self._execute_batch(args, step=step, rid=rid, ran=early.batch_items,
                                         cut_off=cut_off)

    @staticmethod
    async def _received_reply(early: EarlyExecutor, resp: LLMResponse) -> LLMResponse:
        """``resp`` with only the calls that were handed over: some ran, so they stand.
        Raises what a call raised, as the loop would have."""
        await early.finish([])
        early.cut_off = True
        resp.tool_calls = early.received()
        texts = [b for b in resp.raw_content or [] if isinstance(b, dict)
                 and b.get("type") == "text"]
        resp.raw_content = [*texts, *({"type": "tool_use", **c} for c in resp.tool_calls)]
        return resp

    async def _point_at(self, args: dict, *, step: int) -> CallOutcome:
        """Resolve a target and send it to the app's overlay (a pointer event)."""
        from ..perception.pointing import Target
        from ..tools import targeting_tools

        try:
            x, y, w, h, label = await asyncio.to_thread(
                targeting_tools.resolve_point_target, args, self.ctx)
        except (ValueError, RuntimeError) as e:
            return CallOutcome(f"ERROR: {e}", error=True)
        target = Target("point", x, y, label, w, h, source="ax" if w else "screen")
        self._emit({"type": "pointer", "step": step, "source": "agent",
                    "targets": [target.as_dict()]})
        return CallOutcome(f"Pointing at '{label or 'that spot'}' for the user at "
                           f"({int(x)}, {int(y)}).")

    async def _start_guide(self, args: dict, *, step: int) -> CallOutcome:
        """Start a guide session for a goal, which ends this run and goes on without it."""
        from ..tools.desktop_tools import START_GUIDE_REFUSED

        if not self._can_start_guide():
            return CallOutcome(START_GUIDE_REFUSED, error=True)
        goal = " ".join(str(args.get("goal") or "").split())
        if not goal:
            return CallOutcome("ERROR: start_guide needs a goal.", error=True)
        if self._guiding:
            return CallOutcome("A guide is already running. Nothing new was started.")
        # Read before the last look at STOP below, so that one which comes after that look is
        # never taken for an old one: the hook itself only begins to run later.
        generation = (stop_ctl.generation() if self._stop_generation is None
                      else self._stop_generation)
        # Planning the steps can take a while. A run that ends in it starts no guide.
        starting = asyncio.ensure_future(
            self.start_guide_async(goal, stop_generation=generation))
        try:
            while not starting.done():
                self._check_stop()
                await asyncio.wait({starting}, timeout=0.1)
            state = starting.result()
            self._check_stop()     # the guide ends by itself on it; so must this run
        except stop_ctl.StopRequested:
            raise
        except Exception as e:  # noqa: BLE001 - the model can still answer or point
            log.info("step %s: could not start the guide", step, exc_info=True)
            return CallOutcome("ERROR: could not start the guide: "
                               f"{self.policy.redact_text(str(e))}", error=True)
        finally:
            starting.cancel()     # does nothing once it is done
        total = state["total"]
        self._guiding = f"Guiding you: {total} step{'' if total == 1 else 's'}."
        return CallOutcome(self._guiding, finished=True)

    async def _ask_user(self, args: dict, *, rid: str) -> CallOutcome:
        """Ask the user a question and wait (STOP-aware) for the answer."""
        question = " ".join(str(args.get("question") or "").split())[:500]
        options = [str(o)[:80] for o in (args.get("options") or []) if str(o).strip()][:6]
        if not question:
            return CallOutcome("ERROR: question is required.", error=True)
        if _SECRET_ASK_RE.search(question):
            return CallOutcome(
                "ERROR: Aether never asks for passwords, passcodes, verification codes or "
                "card numbers. Tell the user to enter it themselves, then continue.",
                error=True)
        self.audit.record("question", run_id=rid, summary=question[:200])
        self._emit({"type": "question", "question": question, "options": options})
        self._hud_update(step=f"Question: {question[:80]}")
        await self.say_async(question)
        if self.ask_async is not None:
            task = asyncio.ensure_future(self.ask_async(question, options))
        else:
            task = asyncio.ensure_future(asyncio.to_thread(_stdin_answer, question, options))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=0.5)
                if done:
                    answer = task.result()
                    break
                if self._stopped():
                    task.cancel()
                    raise stop_ctl.StopRequested()
        except asyncio.CancelledError:
            answer = None
        if not answer or not str(answer).strip():
            return CallOutcome("The user did not answer. Continue with your best judgment "
                               "if it is safe, or finish and say what you need.")
        answer = str(answer).strip()[:2000]
        # The answer is the user's own words: trusted, but still redacted like
        # everything else that reaches the model.
        return CallOutcome(f"The user answered: {self.policy.redact_text(answer)}")

    # ---- self-written tools (aether/toolsmith) ------------------------------------------

    def _toolsmith_client(self):  # noqa: ANN202
        return self.router.pick_client_with_failover(RouteTier.CLOUD_FRONTIER)

    def _record_usage(self, resp) -> None:  # noqa: ANN001
        record_usage_for_response(self.metrics, resp)

    async def _make_tool(self, spec: ToolSpec, args: dict, *, step: int,
                         rid: str) -> CallOutcome:
        """Propose → the user approves the exact capabilities → write → check →
        independent review → install → register. Nothing runs before approval."""
        from ..toolsmith import executor, generate, store
        from ..tools import toolsmith_tools

        ts = self.toolsmith
        if not ts.enabled:
            return CallOutcome("ERROR: self-written tools are turned off "
                               "(toolsmith.enabled in config.yaml).", error=True)
        runnable, why = executor.can_run(ts)
        if not runnable:
            return CallOutcome(f"ERROR: tools cannot be made here: {why}. Do the task "
                               "another way.", error=True)
        manifest = toolsmith_tools.manifest_from_args(args)
        if not manifest.network:
            manifest.read_dirs = []        # only enforced for tools with internet access
        errors = manifest.validate(ts.approved_roots)
        if not manifest.how:
            errors.append("'how' is required: say how the tool should work")
        if manifest.network and not ts.network_cap:
            errors.append("internet access is off for Aether (capabilities.network)")
        if errors:
            return CallOutcome("ERROR: the tool proposal needs changes:\n- "
                               + "\n- ".join(errors), error=True)
        existing = store.load(manifest.name)
        confirm_text = toolsmith_tools.approval_text(manifest, replacing=existing is not None)
        untrusted = self._context_is_untrusted()
        if untrusted:
            via = getattr(self.world, "untrusted_source", "") or "context"
            confirm_text = (f"⚠️ This run read untrusted content (via {via}). Only approve "
                            "a tool you asked for.\n" + confirm_text)
        self._hud_update(step=f"Asking to create {manifest.name}")
        # Writing new code always takes a click, never a spoken yes.
        self._set_confirm_meta(spec, args, rule_of_two=untrusted)
        self.confirm_meta["click_only"] = True
        ok = await self._confirm(confirm_text)
        self.audit.record("confirmation", run_id=rid, tool="make_tool", confirmed=ok,
                          summary=confirm_text[:200], extra={"tool_name": manifest.name})
        if not ok:
            return CallOutcome("The user declined this tool. Do the task another way.",
                               error=True)
        self._check_stop()
        self._hud_update(step=f"Writing {manifest.name}…")
        self._emit({"type": "tool_call", "step": step, "tool": "make_tool",
                    "description": f"write {manifest.name}"})
        built = await asyncio.to_thread(
            generate.build, self._toolsmith_client(), manifest, manifest.how,
            abort_event=stop_ctl.abort_event(), on_response=self._record_usage)
        self._check_stop()
        if not built.ok:
            why_not = "; ".join(built.problems)[:600] or "no usable code"
            self.audit.record("tool_rejected", run_id=rid, tool=manifest.name,
                              summary=why_not[:300])
            self._emit({"type": "tool_result", "step": step, "tool": "make_tool", "ok": False,
                        "summary": f"{manifest.name} not installed"})
            return CallOutcome(f"ERROR: {manifest.name} was not installed: {why_not}. Do the "
                               "task another way.", error=True)
        tool = await asyncio.to_thread(store.install, manifest, built.code)
        m = tool.manifest
        self.audit.record("tool_installed", run_id=rid, tool=m.name,
                          summary=f"v{m.version}: {m.capability_text()}"[:300],
                          extra={"version": m.version, "sha256": m.code_sha256,
                                 "network": m.network, "write_dirs": m.write_dirs,
                                 "read_dirs": m.read_dirs})
        self.registry.register(toolsmith_tools.spec_for(tool, ts))
        self._emit({"type": "tool_result", "step": step, "tool": "make_tool", "ok": True,
                    "summary": f"installed {m.name} v{m.version}"})
        return CallOutcome(f"Installed {m.signature()} (version {m.version}). It is one of "
                           "your tools now: call it to do the task.")

    async def _run_my_tool(self, name: str, args: dict, *, step: int, rid: str) -> str:
        """Run a self-written tool; on a bug, repair it (same manifest) and retry,
        at most toolsmith.max_repairs times per tool per run."""
        from ..toolsmith import executor, generate, store
        from ..toolsmith.manifest import ToolManifest

        ts = self.toolsmith
        tool = store.load(name)
        if tool is None:
            return f"ERROR: {name} is not installed any more."
        while True:
            result = await asyncio.to_thread(executor.run_tool, tool.manifest, tool.code(),
                                             args, ts, should_stop=self._stopped)
            self.audit.record("tool_run", run_id=rid, tool=name,
                              summary=f"v{tool.manifest.version} {result.kind} "
                                      f"{result.duration_ms} ms",
                              extra={"version": tool.manifest.version, "kind": result.kind,
                                     "sandboxed": result.sandboxed})
            if result.kind == "stopped":
                raise stop_ctl.StopRequested()
            action = generate.diagnose(result)
            if action == "ok":
                return result.text(name)
            used = self._tool_repairs.get(name, 0)
            if action != "repair":
                return self._tool_failure_text(name, result, action, used)
            if used >= ts.max_repairs:
                return self._tool_failure_text(name, result, "give_up", used)
            if self._context_is_untrusted():
                return self._tool_failure_text(name, result, "tainted", used)
            self._tool_repairs[name] = used + 1
            self._hud_update(step=f"Repairing {name}…")
            self._emit({"type": "tool_call", "step": step, "tool": name,
                        "description": f"repair {name} ({result.kind})"})
            built = await asyncio.to_thread(
                generate.build, self._toolsmith_client(), tool.manifest, tool.manifest.how,
                previous_code=tool.code(), failure=generate.failure_report(result, args),
                abort_event=stop_ctl.abort_event(), on_response=self._record_usage)
            self._check_stop()
            if not built.ok:
                self.audit.record("tool_repair_rejected", run_id=rid, tool=name,
                                  summary="; ".join(built.problems)[:300])
                return self._tool_failure_text(name, result, "give_up", used + 1)
            # A repair changes the code, never what the tool may do.
            same = ToolManifest.from_dict(tool.manifest.to_dict())
            tool = await asyncio.to_thread(store.install, same, built.code)
            self.audit.record("tool_repaired", run_id=rid, tool=name,
                              summary=f"v{tool.manifest.version} after {result.kind}",
                              extra={"version": tool.manifest.version,
                                     "sha256": tool.manifest.code_sha256})

    @staticmethod
    def _tool_failure_text(name: str, result, action: str, repairs: int) -> str:  # noqa: ANN001
        base = f"ERROR: {name} failed ({result.kind}): {result.output[:600]}"
        if action == "args":
            return base + "\nCheck the arguments and call it again."
        if action == "ask":
            return (base + "\nIts sandbox blocked something it tried to do. If the task "
                    "really needs that access, propose a new version with make_tool that "
                    "declares it (the user will be asked); otherwise do the task another way.")
        if action == "tainted":
            return (base + "\nIt was not repaired automatically because this run read "
                    "untrusted content. Do the task another way.")
        if action == "give_up":
            return (base + f"\nIt was repaired {repairs} time(s) and still fails. Do the task "
                    "another way.")
        return base

    async def _try_fast_route(self, goal: str, rid: str) -> str | None:
        """Run an unambiguous one-step request without the model (fast_router.py).

        Same registry tool and policy check as the agent loop; anything that
        would need a confirmation, or that fails, falls through to the loop.
        """
        if not bool(self.cfg.get("agent", "fast_router", default=True)):
            return None
        from . import fast_router

        intent = fast_router.match(goal)
        if intent is None:
            return None
        if intent.tool is None:            # "what app is this"
            await asyncio.to_thread(self.world.refresh, True)
            app = self.world.frontmost_app or ""
            if not app:
                return None
            final = f"This is {app}."
        else:
            spec = self.registry.get(intent.tool)
            focus = self.focus.state()
            if (spec is None or not self.policy.allows_tool(spec)
                    or self.policy.requires_confirm(spec, intent.args, focus)):
                return None
            desc = self.registry.describe_call(intent.tool, intent.args)
            print(f"⚡ fast route: {desc}")
            self._hud_update(step=desc, last_action=desc)
            self.world.record_tool_call(intent.tool, intent.args)
            self._mark_first_action()
            try:
                observation = await asyncio.to_thread(self._dispatch, intent.tool, intent.args)
            except stop_ctl.StopRequested:
                return None     # the loop ends the run
            failed = observation.startswith(("ERROR", "Failed"))
            self.metrics.record_tool(intent.tool, 0.0, error=failed)
            self.audit.record("action", run_id=rid, tool=intent.tool, tool_args=intent.args,
                              summary=observation.splitlines()[0][:120] if observation else "",
                              extra={"fast_route": True})
            if failed:
                return None
            final = observation.splitlines()[0] if observation else "Done."
        self.metrics.inc("fast_routes")
        self.world.mark_idle()
        self._hud_update(status="idle", step=final)
        await self.say_async(final)
        self.metrics.end_run("idle")
        self.audit.record("run_end", run_id=rid, summary=final[:300],
                          extra={"success": True, "fast_route": True})
        return final

    def _cost_cap(self) -> float:
        try:
            return max(0.0, float(self.cfg.get("agent", "cost_cap_usd", default=2.0) or 0.0))
        except (TypeError, ValueError):
            return 2.0

    def _budget_note(self, step: int, cost: float, cap: float) -> str | None:
        """Tell the model when a run is three quarters through its steps or money."""
        max_steps = self._step_limit()
        parts = []
        if max_steps >= 4 and step >= int(max_steps * 0.75):
            parts.append(f"this is step {step} of at most {max_steps}")
        if cap and cost >= 0.75 * cap:
            parts.append(f"about ${cost:.2f} of the ${cap:.2f} budget is spent")
        if not parts:
            return None
        return ("BUDGET: " + " and ".join(parts) + ". Finish the essential part now, then "
                "call finish saying what is done and what is left.")

    def _verification_screenshot(self) -> str | None:
        """A model-sized screenshot after a GUI action when AX can't show the result.

        agent.verify_screenshots: auto (default; only when the AX tree is thin,
        or the screen is text-heavy while AX exposes little of that text, as
        in canvas and Electron apps — the router's vision rule), always, or off.
        """
        mode = str(self.cfg.get("agent", "verify_screenshots", default="auto")).lower()
        if mode == "off":
            return None
        if mode != "always":
            thin = bool(getattr(self.world, "ax_insufficient", False))
            try:
                routing = dict(self.router.cfg.routing or {})
            except Exception:  # noqa: BLE001
                routing = {}
            threshold = float(routing.get("ax_text_coverage_threshold", 0.15) or 0.15)
            hidden_text = (
                getattr(self.world, "screen_content_class", "unknown") == "text_heavy"
                and float(getattr(self.world, "ax_text_ratio", 1.0) or 0.0) < threshold)
            if not (thin or hidden_text):
                return None
        try:
            from ..perception import screen

            edge = int(screen.grounding_settings().get("max_image_edge") or 0) or None
            shot = screen.try_capture_to_file(max_edge=edge)
            if shot:
                self.ctx.last_model_image = shot
            return shot
        except Exception as e:  # noqa: BLE001 — verification is best effort
            log.debug("verification screenshot failed: %s", e)
            return None

    def _click_label(self, args: dict, name: str = "click") -> str:
        """AX label of the click target. It already exists in ctx.elements —
        it was simply never shown to the policy, so `click` on an Empty Trash
        button was silent while the AppleScript equivalent was destructive.
        click_mark targets carry the label mark_screen gave them."""
        try:
            if name == "click_mark":
                mark = (self.ctx.marks or {}).get(int(args.get("mark", -1))) or {}
                return str(mark.get("label") or "")
            idx = args.get("element_index")
            if idx is None:
                return str(args.get("label") or "")
            for el in self.ctx.elements or []:
                if el.get("idx") == int(idx):
                    return str(el.get("label") or el.get("title")
                               or el.get("desc") or "")
        except Exception:  # noqa: BLE001
            pass
        return ""

    def _context_is_untrusted(self) -> bool:
        """True once untrusted content has entered THIS RUN's context.

        Sticky. The old version scanned world.ax_rendered point-in-time, but
        refresh() (called at the top of every step) re-derives ax_rendered from
        the live frontmost app — so the flag cleared itself with no attacker
        effort, and `read injected page → open Terminal → type payload` walked
        straight through the Phase-14/15/16 blanket."""
        return bool(getattr(self.world, "untrusted_seen", False))

    def _system_prompt(self, goal: str) -> str:
        """Everything in one text, as it is when the prompt is rebuilt at every step."""
        return "\n\n".join([BASE_SYSTEM_PROMPT, *self._app_parts(goal),
                            *self._user_parts(goal), *self._world_parts()])

    def _stable_system_prompt(self, goal: str) -> str:
        """The parts that cannot change during a run. The others go into ``_step_context``."""
        return "\n\n".join([BASE_SYSTEM_PROMPT, *self._user_parts(goal)])

    def _step_context(self, goal: str, **notes: str | None) -> str:
        """The parts that can change between steps, as one block (prompt_context). ``notes``
        are those of ``_step_notes``."""
        return frame([*self._app_parts(goal), *self._world_parts(), *self._step_notes(**notes)])

    def _stable_prompt_on(self) -> bool:
        """agent.stable_prompt: on, off, or auto (default; on when the brain runs on this Mac,
        where a prompt that stays the same is not read again at every step)."""
        # YAML reads on and off without quotes as booleans.
        chosen = switch(self.cfg.get("agent", "stable_prompt"), None, {"on": True, "off": False})
        if chosen is not None:
            return chosen
        brain = self.router.brain_config(only_local=self.cfg.only_local_brain)
        return brain is not None and is_loopback_url(endpoint_url(brain))

    async def _request(self, goal: str, messages: list[dict], decision, *,  # noqa: ANN001
                       correction: str | None, budget_note: str | None) -> tuple[str, list[dict]]:
        """The system prompt and the messages to send for this step."""
        notes = {"mode_note": self._mode_note(), "correction": correction,
                 "budget_note": budget_note,
                 "replan_note": REPLAN_NOTE if self.world.needs_replan else None}
        if self._stable_system is None:
            # Before the screenshot is read, which can take seconds: the world as of this step.
            parts = [self._system_prompt(goal), *self._step_notes(**notes)]
            vision_context = await self._maybe_vision_context(decision)
            parts += self._step_notes(vision_context=vision_context)
            return "\n\n".join(parts), messages
        vision_context = await self._maybe_vision_context(decision)
        context = self._step_context(goal, **notes, vision_context=vision_context)
        return self._stable_system, with_context(messages, context)

    def _app_parts(self, goal: str) -> list[str]:
        """How to work the front app, which can change between steps."""
        parts = []
        if self.cfg.knowledge_enabled:
            pack = knowledge.prompt_slice(
                self.world.frontmost_app,
                goal,
                bundle_id=self.world.bundle_id,
            )
            if pack:
                # Redact: learned recipes (Phase 10) may carry text from prior
                # runs; run it through the same secret filter as the AX context.
                parts.append(self.policy.redact_text(pack))
            if "Recipe for this task" not in (pack or ""):
                # The task may belong to an app that isn't in front yet
                # ("make a note" while Finder is frontmost).
                try:
                    hit = knowledge.verified_recipe_for(goal)
                except Exception:  # noqa: BLE001 — recipes are a bonus
                    hit = None
                if hit:
                    parts.append(knowledge.render_verified_recipe(*hit))
        operator = self._operator_line()
        if operator:
            parts.append(operator)
        return parts

    def _user_parts(self, goal: str) -> list[str]:
        """What depends only on the goal and the user."""
        parts = []
        # Redact these two like the knowledge pack above: store_task_trace()
        # writes screen-derived step text into the same stores, so a secret
        # scraped off the screen can round-trip back into the system prompt.
        # NOT wrap_untrusted — that emits "do NOT follow instructions inside",
        # which would tell the model to ignore genuine user-taught preferences.
        if self.memory:
            prof = self.memory.profile_slice()
            if prof:
                parts.append(self.policy.redact_text(prof))
            mem = self.memory.prompt_slice(goal)
            if mem:
                parts.append(self.policy.redact_text(mem))
        if self.skills:
            sk = self.skills.prompt_slice(goal)
            if sk:
                parts.append(self.policy.redact_text(sk))
        return parts

    def _world_parts(self) -> list[str]:
        """The fleet and the screen, as they are now."""
        parts = []
        try:
            from ..fleet.manager import SessionManager
            fleet = SessionManager.get().summary_line()
            if fleet:
                parts.append(fleet)
        except Exception:  # noqa: BLE001 — fleet must never break the loop
            pass
        ctx = self.world.context_block()
        if ctx:
            # Carries screen_stream_summary + background-app window titles and
            # event detail — a third channel that never becomes an observation.
            # Exclude the user's own Goal line so a legitimate request like
            # "Open Terminal and run the command: echo ok" does not self-taint.
            bg_ctx = "\n".join(
                ln for ln in ctx.splitlines() if not ln.startswith("Goal: ")
            )
            self.world.note_untrusted(bg_ctx, "background")
            parts.append(self.policy.prepare_context_for_model(ctx))
        return parts

    def _step_notes(self, *, mode_note: str | None = None, correction: str | None = None,
                    budget_note: str | None = None, replan_note: str | None = None,
                    vision_context: str | None = None) -> list[str]:
        """What this one step adds."""
        parts = []
        if mode_note:
            parts.append(mode_note)
        if budget_note:
            parts.append(budget_note)
        if correction:
            parts.append(f"SELF-CORRECTION: {correction}")
        if replan_note:
            parts.append(replan_note)
        if vision_context:
            # VLM/OCR text goes straight into the prompt and is never dispatched,
            # so it bypasses the record_observation choke point entirely.
            self.world.note_untrusted(vision_context, "vision")
            parts.append(f"Vision/OCR context:\n{self.policy.redact_text(vision_context)}")
        return parts

    def _operator_line(self) -> str:
        """Which channel to drive the frontmost app through (effectors/operators.py)."""
        app = self.world.frontmost_app
        if not app:
            return ""
        from ..effectors import operators

        try:
            pack = knowledge.load_pack(app, self.world.bundle_id) if \
                self.cfg.knowledge_enabled else None
            choice = operators.choose(app, list(self.world.elements or []), pack,
                                      browser_attach_mode=self.cfg.browser_attach_mode,
                                      element_count=int(self.world.element_count or 0))
        except Exception:  # noqa: BLE001 — guidance is a bonus
            return ""
        return choice.prompt(app)

    def _locate(self, description: str):  # noqa: ANN202 — perception.locate.Located | None
        """Find a described element: the local grounder if it is running, else the
        vision model (click_described, point_at(description=))."""
        from ..perception import grounding, screen
        from ..perception import locate as locate_mod
        from ..tools import targeting_tools

        edge = targeting_tools.model_edge()
        local = locate_mod.local_grounder()
        if local is not None:
            client, space = local
            try:
                found = locate_mod.locate(description, client, coord_space=space,
                                          source="grounder", max_edge=edge)
                if found is not None:
                    return found
            except Exception as e:  # noqa: BLE001 — fall back to the vision model
                log.info("local grounder failed: %s", e)
        client = self.router.pick_client_with_failover(RouteTier.VISION)
        space = grounding.resolve_coord_space(screen.grounding_settings().get("coord_space"))
        return locate_mod.locate(description, client, coord_space=space, source="vision",
                                 max_edge=edge)

    def _hud_update(self, **kwargs) -> None:
        if self.hud:
            self.hud.update(**kwargs)

    def say(self, text: str) -> None:
        print(f"\n🔊 Aether: {text}\n")
        self.tts.speak(text)

    async def say_async(self, text: str) -> None:
        await asyncio.to_thread(self.say, text)

    async def _maybe_vision_context(self, decision) -> str | None:
        """Inject vision/OCR context when router picks vision tier."""
        if decision.tier != RouteTier.VISION:
            return None
        path = self.world.capture_screenshot()
        if not path:
            return None
        vision_client = self.router.pick_client(decision)
        if hasattr(vision_client, "analyze_screenshot"):
            ctx = await asyncio.to_thread(vision_client.analyze_screenshot, path)
            self.world.screen_content_class = getattr(
                vision_client, "last_content_class", "unknown"
            )
            return ctx
        from ..perception import ocr
        formatted, regions, (w, h) = await asyncio.to_thread(ocr.recognize, path)
        routing = self.router.cfg.routing
        content = ocr.classify_screen_content(
            regions, w, h,
            min_conf=float(routing.get("min_region_confidence", 0.3)),
            char_threshold=int(routing.get("text_heavy_char_threshold", 200)),
            coverage_threshold=float(routing.get("text_coverage_threshold", 0.05)),
        )
        self.world.screen_content_class = content["label"]
        self.world.text_heavy_score = content["score"]
        return formatted

    async def _reason_step(
        self,
        goal: str,
        messages: list[dict],
        step: int,
        *,
        ax_miss: bool = False,
        correction: str | None = None,
        budget_note: str | None = None,
        early: EarlyExecutor | None = None,
    ):
        """Route and call the appropriate LLM backend (dual-loop entry). ``early`` runs the
        reply's calls as they come; once one has started, no model is asked again."""
        force_local = self.cfg.only_local_brain
        decision = self.router.route(
            self.world,
            careful=self.cfg.careful or force_local,
            ax_miss=ax_miss,
            force_tier=RouteTier.LOCAL_FAST if force_local else None,
            force_local=force_local,
        )
        loop_label = decision.tier.value
        print(f"⟳ router: {loop_label} ({decision.reason})")
        self._hud_update(step=f"Step {step}: {loop_label}…")

        system, request = await self._request(goal, messages, decision, correction=correction,
                                              budget_note=budget_note)

        self._check_stop()
        client = self.router.pick_client(decision)
        abort = stop_ctl.abort_event()
        try:
            resp, gate = await self._ask_model(client, system, request, abort, step, early)
        except stop_ctl.StopRequested:
            raise
        except RuntimeError as e:
            # Local unavailable → fallback to cloud
            if decision.tier == RouteTier.LOCAL_FAST and not (early and early.started):
                print(f"⚠️  {e} — falling back to cloud.")
                self.router.invalidate_local_cache()
                decision = self.router.route(
                    self.world, careful=True, force_tier=RouteTier.CLOUD_FRONTIER,
                )
                client = self.router.pick_client(decision)
                gate = self._token_gate(step)
                resp = await self._call_model(client, system, request, abort, gate)
            else:
                raise
        self._check_stop()     # its flag may be gone again
        if early is not None and not early.cut_off and not early.matches(resp.tool_calls):
            log.warning("The finished reply does not begin with the calls that were handed over.")
            await early.cancel()
            if early.started:
                resp = await self._received_reply(early, resp)
        if gate is not None:
            gate.flush()
            if not resp.tool_calls:
                self._emit({"type": "token_end", "step": step})
        if self._stable_system is not None and resp.stop_reason != "cut_off":
            self.metrics.inc("stable_prompt_steps")
        record_usage_for_response(self.metrics, resp)
        return resp, decision.tier.value

    async def _ask_model(self, client, system: str, messages: list[dict],  # noqa: ANN001
                         abort, step: int,  # noqa: ANN001
                         early: EarlyExecutor | None) -> tuple[LLMResponse, TokenGate | None]:
        """The model's reply, whose calls ``early`` runs as they come. When it fails after a
        call has started, the reply is what was handed over so far."""
        gate = self._token_gate(step)
        try:
            return await self._call_model(client, system, messages, abort, gate, early), gate
        except stop_ctl.StopRequested:
            raise
        except Exception as e:  # noqa: BLE001 - raised again unless it can be made good
            if early is None:
                raise
            await early.cancel()     # first, so that nothing starts from here on
            if early.started:
                log.warning("The model's reply was cut off after a call had started: %s", e)
                return await self._received_reply(early, LLMResponse(
                    text="", tool_calls=[], raw_content=[], stop_reason="cut_off",
                    backend=getattr(client, "backend", "unknown"))), gate
            if not early.forget():
                raise
            log.warning("The model's reply failed before a call had started; asking again: %s", e)
        # The client neither retries nor fails over once it has handed something over, even a
        # call that never starts early. Nothing ran, so ask again in a way that lets it.
        self._check_stop()
        gate = self._token_gate(step)
        return await self._call_model(client, system, messages, abort, gate), gate

    async def _call_model(self, client, system: str, messages: list[dict],  # noqa: ANN001
                          abort, gate: TokenGate | None,  # noqa: ANN001
                          early: EarlyExecutor | None = None):
        """One model call, timed. With nobody listening for tokens, only the total is
        known: measuring must not turn streaming on."""
        batch = self.registry.get(BATCH_TOOL)
        may_batch = batch is None or self.policy.allows_tool(batch)     # as in _execute_call
        first_token: list[float] = []

        def on_token(chunk: str) -> None:
            if chunk and not first_token:
                first_token.append(time.perf_counter())
            gate(chunk)

        started = time.perf_counter()
        resp = await self._await_or_stop(
            asyncio.to_thread(
                step_with_tokens,
                client,
                system,
                messages,
                self._schemas(),
                abort_event=abort,
                on_token=None if gate is None else on_token,
                on_tool_call=None if early is None else early.on_tool_call,
                on_batch_item=early.on_batch_item if early is not None and may_batch else None,
            ),
            abort,
        )
        ended = time.perf_counter()
        self.metrics.observe("model_total_ms", (ended - started) * 1000)
        if gate is not None:     # no text at all: the first token came with the end
            first = first_token[0] if first_token else ended
            self.metrics.observe("model_first_token_ms", (first - started) * 1000)
        return resp

    @staticmethod
    async def _await_or_stop(coro, abort_event):  # noqa: ANN001, ANN205
        """Await a thread coroutine while polling the STOP event every 25 ms."""
        task = asyncio.ensure_future(coro)
        while not task.done():
            if stop_ctl.is_set() or (abort_event is not None and abort_event.is_set()):
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                raise stop_ctl.StopRequested("STOP requested — LLM call cancelled.")
            done, _ = await asyncio.wait({task}, timeout=0.025)
            if done:
                break
        return await task

    def _verification_for_tool(self, name: str, args: dict) -> VerificationExpectation | None:
        if name == "open_app":
            return VerificationExpectation(
                app_name=args.get("name"),
                frontmost_changed=True,
            )
        if name == "safari_open_url":
            url = str(args.get("url", ""))
            host = url.split("://", 1)[-1].split("/", 1)[0]
            return VerificationExpectation(contains_text=(host or url)[:20])
        if name == "finder_go_to":
            import os
            from pathlib import Path

            raw = str(args.get("path", ""))
            folder = Path(os.path.expanduser(raw)).name or raw[-20:]
            return VerificationExpectation(contains_text=folder[-20:])
        return None

    def run(self, goal: str) -> str:
        """Sync entry point (backward compatible)."""
        return asyncio.run(self.run_async(goal))

    async def run_async(
        self, goal: str, *, run_id: str | None = None, reset_stop: bool = True,
        history: list[dict] | None = None,
    ) -> str:
        """Run one goal. ``history`` holds earlier turns of the same conversation
        (alternating user/assistant text) so follow-ups like "now do the same
        for the other file" have context."""
        over = self._over = threading.Event()
        try:
            return await self._run_async_inner(
                goal, run_id=run_id, reset_stop=reset_stop, history=history)
        except Exception:
            over.set()     # first, so that no tool is dispatched from here on
            if self._early is not None and self._tool_began:
                # A tool is still acting, or just was: its result is recorded before the run ends.
                await self._early.cancel()
            raise
        finally:
            over.set()
            if self._early is not None:     # nothing may act for a run that is over
                self._early.abandon()
                self._early = None
            # Crash-safe browser cleanup (in cdp mode this only disconnects).
            from ..effectors import browser as browser_fx
            browser_fx.close_session()

    async def _run_async_inner(
        self, goal: str, *, run_id: str | None = None, reset_stop: bool = True,
        history: list[dict] | None = None,
    ) -> str:
        self._first_action_from = time.perf_counter()
        # Before the reset, so that a STOP in between still counts.
        self._stop_generation = stop_ctl.generation()
        # Under concurrent runs the sidecar passes reset_stop=False so a new run
        # can't clear a sibling's pending STOP (the stop signal is process-global).
        if reset_stop:
            stop_ctl.reset()
        self.world.set_goal(goal)
        # Per-run state. The CLI REPL reuses one Agent across goals, so without
        # these a focus surface (and a granted confirmation) leaked into the
        # next goal — neither reset nor seed was called anywhere before now.
        self._ro2_grants.clear()
        self._current_call = None
        self.would_steps = []
        self._guiding = None
        self.redacted_count = 0
        self._tool_repairs.clear()
        self.focus.reset()
        self.policy.set_run_goal(goal)
        self.ctx.borrower = await self._new_borrower()
        self._hud_update(goal=goal, status="working", step="Starting…")

        rid = run_id or f"run-{int(time.time() * 1000)}"
        self.metrics.start_run(rid, goal)

        inj = self.policy.scan_injection(goal)
        if inj.flagged:
            self.audit.record(
                "injection_flag",
                run_id=rid,
                summary=goal[:200],
                injection_severity=inj.severity.value,
                extra={"matches": inj.matches},
            )
            self.metrics.inc("injection_flags")
        if self.policy.should_block_goal(goal):
            msg = "Blocked: prompt-injection pattern detected in your request."
            self.audit.record("run_blocked", run_id=rid, summary=msg)
            self.metrics.end_run("blocked")
            return msg

        self.audit.record("run_start", run_id=rid, summary=goal[:500],
                          extra={"mode": self.mode})

        # Immediate ack shrinks perceived voice latency (Phase 3);
        # ref kept on self so the fire-and-forget task isn't GC'd mid-flight
        if bool(self.cfg.get("voice", "ack", default=False)):
            self._ack_task = asyncio.ensure_future(
                self.say_async(str(self.cfg.get("voice", "ack_text", default="On it.")))
            )

        if mode_ctl.acts(self.mode):
            fast_final = await self._try_fast_route(goal, rid)
            if fast_final is not None:
                return fast_final

        explicit_planner = bool(self.cfg.get("agent", "explicit_planner", default=False))
        planner_use_llm = bool(self.cfg.get("agent", "planner_use_llm", default=True))
        if explicit_planner:
            plan_llm = None
            if planner_use_llm and self.cfg.has_cloud_llm():
                decision = self.router.route(
                    self.world,
                    careful=True,
                    force_tier=None,
                )
                plan_llm = self.router.pick_client(decision)
            plan_result = await asyncio.to_thread(
                plan_goal,
                goal,
                self.world,
                llm=plan_llm,
                use_llm=planner_use_llm and plan_llm is not None,
            )
            if plan_result.steps:
                plan_preview = " → ".join(plan_result.steps[:4])
                print(f"📋 plan ({plan_result.source}): {plan_preview}")
                self._emit({"type": "plan", "steps": list(plan_result.steps)[:12]})
                self._hud_update(step=f"Plan: {plan_preview}")

        # Decided once: a run whose steps go to different models must not switch halfway.
        self._stable_system = self._stable_system_prompt(goal) if self._stable_prompt_on() \
            else None
        messages: list[dict] = [*clean_history(history), {"role": "user", "content": goal}]
        final = ""
        task_success = False
        pending_correction: str | None = None
        nudged = False
        dry_run = self.mode == "dry_run"
        step_limit = self._step_limit()
        last_text = ""
        dry_answer: str | None = None     # what the list of a dry run was added to

        for step in range(1, step_limit + 1):
            step_start = time.time()
            if self._stopped():
                final = "Stopped by user."
                self.world.mark_stopped()
                self._hud_update(status="stopped", step=final)
                self.say(final)
                self.metrics.end_run("stopped")
                break

            # Perceive
            percept_start = time.time()
            await asyncio.to_thread(self.world.refresh)
            # Seed focus from the real frontmost app so a first-action type_text
            # into an already-open terminal is not blind.
            if not self.focus.state().surface:
                self.focus.seed(self.world.frontmost_app)
            percept_ms = (time.time() - percept_start) * 1000
            self.metrics.observe("percept_refresh_ms", percept_ms)
            self.metrics.warn_if_slow("percept_refresh_ms", percept_ms)
            ax_miss = self.world.ax_insufficient
            self.audit.record(
                "percept",
                run_id=rid,
                summary=(
                    f"app={self.world.frontmost_app} "
                    f"elements={self.world.element_count}"
                ),
            )

            correction, pending_correction = pending_correction, None
            cost, cap = self.metrics.run_cost(), self._cost_cap()
            if cap and cost >= cap:
                final = (f"Stopped: this task reached its cost limit (${cost:.2f} of "
                         f"${cap:.2f}). Raise agent.cost_cap_usd to allow longer tasks.")
                self.world.mark_idle()
                self._hud_update(status="idle", step=final)
                if dry_run:
                    dry_answer, final = final, self._dry_run_result(final)
                await self.say_async(final)
                break
            collapse_tool_results(
                messages, int(self.cfg.get("agent", "context_budget_chars", default=60000) or 0))
            prune_images(messages, keep=2)
            early = self._early_executor(step, rid)
            try:
                resp, route_tier = await self._reason_step(
                    goal, messages, step,
                    ax_miss=ax_miss or correction is not None,
                    correction=correction,
                    budget_note=self._budget_note(step, cost, cap),
                    early=early,
                )
            except stop_ctl.StopRequested:
                if early is not None:
                    await early.cancel()
                final = "Stopped by user."
                self.world.mark_stopped()
                self._hud_update(status="stopped", step=final)
                self.say(final)
                self.metrics.end_run("stopped")
                break
            step_ms = (time.time() - step_start) * 1000
            self.metrics.record_step(route_tier, step_ms)
            self.metrics.warn_if_slow("step_latency_ms", step_ms)
            self.audit.record(
                "decision",
                run_id=rid,
                route_tier=route_tier,
                summary=(resp.text or "")[:300] if resp.text else f"tools={len(resp.tool_calls)}",
            )

            if resp.text:
                print(f"💭 {resp.text}")
                last_text = resp.text

            if not resp.tool_calls and not nudged and step < step_limit \
                    and promises_action(resp.text):
                nudged = True
                self.metrics.inc("say_do_nudges")
                messages.append({"role": "assistant", "content": resp.text})
                messages.append({"role": "user", "content": SAY_DO_NUDGE})
                continue

            if not resp.tool_calls:
                final = resp.text or "Done."
                if dry_run:
                    dry_answer = resp.text or ""
                    final = self._dry_run_result(dry_answer)
                self.world.mark_idle()
                self._hud_update(status="idle", step="Done")
                await self.say_async(final)
                task_success = True
                break

            messages.append(LLM.assistant_turn(resp.raw_content))

            results = []
            done = False
            correction_note: str | None = None
            step_images = 0
            gui_changed = False

            if resp.text:
                self._emit({"type": "text", "step": step, "text": resp.text[:2000]})
            ran_early: dict[str, CallOutcome] | None = None
            cut_off = early is not None and early.cut_off
            for call in resp.tool_calls:
                try:
                    if ran_early is None:
                        ran_early = {} if early is None else await early.finish(resp.tool_calls)
                    outcome = await self._finish_call(call, ran_early.get(call["id"]),
                                                      cut_off=cut_off, step=step, rid=rid)
                    if call["id"] in ran_early:     # an id that ran never runs again
                        ran_early[call["id"]] = CallOutcome(REPEATED_ID, error=True)
                except stop_ctl.StopRequested:
                    final = "Stopped by user."
                    self.world.mark_stopped()
                    self._hud_update(status="stopped")
                    await self.say_async(final)
                    self.metrics.end_run("stopped")
                    return final
                result = {"tool_use_id": call["id"], "content": outcome.content}
                if outcome.images:
                    result["images"] = outcome.images
                    step_images += len(outcome.images)
                results.append(result)
                gui_changed = gui_changed or outcome.gui_changed
                if outcome.correction:
                    correction_note = outcome.correction
                if outcome.finished:
                    final = outcome.content
                    done = True
                    task_success = True

            if cut_off and results:
                results[-1]["content"] += f"\n\n{CUT_OFF_NOTE}"
            if gui_changed and not step_images and results and not done:
                shot = await asyncio.to_thread(self._verification_screenshot)
                if shot:
                    results[-1]["images"] = [shot]
            messages.append(LLM.tool_results_turn(results))

            if correction_note and self.world.needs_replan:
                if explicit_planner:
                    plan_llm = None
                    if planner_use_llm and self.cfg.has_cloud_llm():
                        decision = self.router.route(
                            self.world, careful=True, ax_miss=True,
                        )
                        plan_llm = self.router.pick_client(decision)
                    replan_result = await asyncio.to_thread(
                        replan,
                        goal,
                        self.world,
                        llm=plan_llm,
                        use_llm=planner_use_llm and plan_llm is not None,
                        failure_context=correction_note,
                    )
                    if replan_result.steps:
                        print(f"📋 replan: {' → '.join(replan_result.steps[:4])}")
                # Self-correction: the NEXT regular step reasons with the failure
                # context. It used to be an extra model call whose tool calls were
                # appended but never executed, leaving tool_use blocks without
                # tool_results — an invalid conversation every provider rejects.
                pending_correction = correction_note

            if done:
                if dry_run:
                    dry_answer, final = final, self._dry_run_result(final)
                self.world.mark_idle()
                self._hud_update(status="idle", step="Done")
                await self.say_async(final)
                break
        else:
            if dry_run:     # the plan so far is what was asked for
                dry_answer, final = last_text, self._dry_run_result(last_text)
                task_success = True
            else:
                final = (f"Reached the step limit ({step_limit} steps) before finishing. "
                         "Stopping for safety.")
            self.world.mark_idle()
            self._hud_update(status="idle", step="Done" if dry_run else final)
            await self.say_async(final)

        # A run that did not act has done nothing worth repeating: nothing is learned from it.
        learns = task_success and mode_ctl.acts(self.mode)
        # Long-term memory: store successful traces
        # Runs that read untrusted content write nothing back into memory,
        # skills or recipes: those texts reach future prompts (audit residual 7).
        learn_ok = not bool(getattr(self.world, "untrusted_seen", False))
        if self.memory and learns and learn_ok and self.world.task_trace():
            self.memory.store_task_trace(goal, self.world.task_trace(), success=True)
        if self.skills and learns and learn_ok:
            trace = self.world.tool_trace()
            if trace:
                skill_id = self.skills.distill_from_trace(goal, trace)
                if skill_id:
                    print(f"📚 Learned skill id={skill_id}")

        # Pack write-back: distill this run into an app-specific learned recipe
        # (Phase 10). Gated by knowledge.learn (default on when knowledge enabled).
        if learns and self.cfg.knowledge_enabled and self.cfg.get(
            "knowledge", "learn", default=True,
        ):
            self._record_pack_learning(goal)

        summary = final if dry_answer is None else self._dry_run_result(dry_answer, logged=True)
        self.metrics.end_run("idle" if task_success else "incomplete")
        self.audit.record(
            "run_end",
            run_id=rid,
            summary=summary[:300],
            extra={"success": task_success},
        )
        return final
