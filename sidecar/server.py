"""HTTP sidecar for the native Aether shell (Phase 4).

Endpoints:
  GET  /health          liveness
  GET  /status          current run + world snapshot
  GET  /metrics         JSON observability snapshot
  GET  /dashboard       local HTML metrics dashboard (with nightly eval history)
  GET  /eval/history    nightly VM evaluation results
  GET  /tools/schemas   exported tool contracts
  POST /run             start agent (JSON body; optional SSE stream)
  POST /stop            global STOP
  POST /stt             transcribe base64 WAV (Groq Whisper or OpenAI)
  POST /tts             synthesize speech (Groq Orpheus TTS)
  POST /tts/stream      chunked/streaming TTS (Phase 10)
  GET  /mode            the mode in effect; PUT /mode changes it (dry_run, background,
                        drive, guide)
  GET  /config/voice    voice engine settings from config.yaml
  GET  /config/mcp      sanitized MCP server list (Phase 10)
  POST /config/mcp/reload  reload MCP sessions (Phase 10)
  GET  /skills          list learned skills (Phase 11)
  GET  /skills/{id}     skill detail (Phase 11)
  POST /skills/{id}/replay  parameterized skill replay (Phase 11)
  POST /metrics/stop    STOP latency from Swift (Phase 12)
  POST /crash-report    opt-in crash reports (Phase 12)
  WS   /voice/realtime  OpenAI Realtime API bridge (Phase 10 beta)
  WS   /live            hands-free Live session (docs/LIVE.md), with
                        /live/status, /live/disclosure, /live/consent, /config/live
"""
from __future__ import annotations

import asyncio
import base64
import functools
import json
import logging
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from aether.core.config import load_config
from aether.core import mode as mode_ctl
from aether.core import stop as stop_ctl
from aether.core.orchestrator import Agent
from aether.core.metrics import MetricsCollector
from aether.core.audit_log import AuditLog
from aether.core.paths import data_dir, resolve_data_path
from aether.voice.stt import STT
from aether.voice.tts import TTS
from aether.tools.mcp_client import MCPClient, get_active_mcp_client, set_active_mcp_client

from .auth import cors_origins, require_auth
from .errors import redact_error_message, structured_error
from .hud_bridge import StreamingHUD, patch_agent_for_sidecar
from . import companion
from . import confirmation
from . import percept_store
from .rate_limit import get_limiter

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
_START_TIME = time.time()


def _read_version() -> str:
    for candidate in (ROOT / "VERSION", ROOT / "aether" / "__init__.py"):
        if candidate.name == "VERSION" and candidate.exists():
            return candidate.read_text(encoding="utf-8").strip()
        if candidate.name == "__init__.py" and candidate.exists():
            for line in candidate.read_text(encoding="utf-8").splitlines():
                if line.startswith("__version__"):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "0.5.0-beta.1"


_VERSION = _read_version()


app = FastAPI(title="Aether Sidecar", version=_VERSION)
app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)

from . import run_store  # noqa: E402
from .apps_api import register_sink as _register_apps_sink  # noqa: E402
from .apps_api import router as _apps_router  # noqa: E402
from .fleet_api import register_sink as _register_fleet_sink  # noqa: E402
from .fleet_api import router as _fleet_router  # noqa: E402
from .mcp_server import router as _mcp_router  # noqa: E402
from .sessions_api import router as _sessions_router  # noqa: E402
from .talk_api import router as _talk_router  # noqa: E402
from . import talk_api  # noqa: E402
from .guide_api import router as _guide_router  # noqa: E402
from . import guide_api  # noqa: E402
from .toolsmith_api import router as _toolsmith_router  # noqa: E402
from .onboarding_api import router as _onboarding_router  # noqa: E402
from .dictation_api import router as _dictation_router  # noqa: E402
from .quick_skills_api import router as _quick_skills_router  # noqa: E402
from .chips_api import router as _chips_router  # noqa: E402
from .screen_memory_api import router as _screen_memory_router  # noqa: E402
from .hints_api import router as _hints_router  # noqa: E402
from .meetings_api import router as _meetings_router  # noqa: E402
from .integrations_api import router as _integrations_router  # noqa: E402
from .live_api import router as _live_router  # noqa: E402
from . import live_api  # noqa: E402
from .mode_api import router as _mode_router  # noqa: E402
from . import mode_api  # noqa: E402
from . import instant_api  # noqa: E402
from . import screen_memory_api  # noqa: E402
from . import questions  # noqa: E402
from . import warm  # noqa: E402
from aether.core import session_grants  # noqa: E402
from aether.live.session import LiveBusy, TaskHandle  # noqa: E402
from aether.core import cost_history  # noqa: E402
from . import session_store  # noqa: E402

app.include_router(_fleet_router)
app.include_router(_sessions_router)
app.include_router(_talk_router)
app.include_router(_guide_router)
app.include_router(_mcp_router)
app.include_router(_apps_router)
app.include_router(_toolsmith_router)
app.include_router(_onboarding_router)
app.include_router(_dictation_router)
app.include_router(_quick_skills_router)
app.include_router(_chips_router)
app.include_router(_screen_memory_router)
app.include_router(_hints_router)
app.include_router(_meetings_router)
app.include_router(_integrations_router)
app.include_router(_live_router)
app.include_router(_mode_router)


@app.on_event("startup")
async def _fleet_startup() -> None:
    companion.set_loop(asyncio.get_running_loop())
    _register_fleet_sink(asyncio.get_running_loop(), _broadcast)
    _register_apps_sink(asyncio.get_running_loop(), _broadcast)
    _reconcile_persisted_state()
    _set_default_mode()
    MetricsCollector.get().on_run_end = cost_history.record
    try:
        if screen_memory_api.start_if_enabled():
            log.info("screen memory is recording (screen_memory.enabled)")
    except Exception:  # noqa: BLE001 — never block startup
        log.warning("screen memory did not start", exc_info=True)
    asyncio.get_running_loop().run_in_executor(None, _warm_up)     # not waited for


def _set_default_mode() -> None:
    """Tell the mode module the configured ``agent.mode``, once."""
    try:
        mode_ctl.set_default(mode_ctl.default_mode(load_config(validate=False)))
    except Exception:  # noqa: BLE001 — a broken setting must not make Aether act more
        log.warning("could not read agent.mode; the default is Dry-run", exc_info=True)
        mode_ctl.set_default("dry_run")


def _warm_up() -> None:
    try:
        warm.warm_local(load_config(validate=False))
    except Exception:  # noqa: BLE001 — a config that cannot be read shows up elsewhere
        log.debug("no warm-up at startup", exc_info=True)


def _reconcile_persisted_state() -> None:
    """On boot, flip any run/graph the store left mid-flight to 'interrupted' so
    a crashed/killed sidecar never leaves a phantom 'running' record, and /runs
    reports it honestly instead of silently dropping it (Phase 9)."""
    for ev in run_store.non_terminal():
        kind, rid = ev.get("kind"), str(ev.get("id"))
        run_store.append(kind, rid, "interrupted", reason="sidecar restarted")
        if kind == "run":
            state = RunState(run_id=rid, goal=str(ev.get("goal", "")))
            state.status = "interrupted"
            state.finished_at = time.time()
            state.result = "Interrupted by a sidecar restart."
            _run_registry.register(state)


def _client_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _check_rate_limit(request: Request, bucket: str) -> None:
    ok, retry_after = get_limiter().allow(bucket, _client_key(request))
    if not ok:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded for {bucket}. Retry after {retry_after:.1f}s.",
            headers={"Retry-After": str(int(retry_after) + 1)},
        )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=structured_error(
            code=f"http_{exc.status_code}",
            message=str(exc.detail),
            status_code=exc.status_code,
        ),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("Unhandled sidecar error on %s", request.url.path)
    return JSONResponse(
        status_code=500,
        content=structured_error(
            code="internal_error",
            message=redact_error_message(str(exc) or type(exc).__name__),
            status_code=500,
        ),
    )


class RunRequest(BaseModel):
    goal: str
    careful: bool = False
    local_only: bool = False
    narrate: bool = False
    stream: bool = True
    max_steps: int | None = None
    # Continue this conversation; omitted → a new session is started.
    session_id: str | None = None
    # Where the goal came from. Only a typed one can switch to a mode that acts.
    origin: Literal["typed", "spoken", "auto"] = "typed"


# A run's origin as the source of a mode change.
ORIGIN_SOURCE = {"typed": "typed", "spoken": "voice", "auto": "auto"}


class STTRequest(BaseModel):
    audio_base64: str = Field(..., description="WAV audio, base64-encoded")
    engine: str | None = None
    # Dictation: bias recognition toward the user's vocabulary (names, jargon).
    use_vocabulary: bool = False


class TTSRequest(BaseModel):
    text: str
    engine: str | None = None


class ConfirmRequest(BaseModel):
    request_id: str
    approved: bool
    # The user's edits to an outgoing draft (field → new value).
    edits: dict[str, str] | None = None
    # Approve the same thing for the rest of the conversation (rule-of-two only;
    # ignored unless the request offered it).
    remember: bool = False


class AnswerRequest(BaseModel):
    request_id: str
    answer: str | None = None     # None or empty = the user skipped the question


class VoiceMetricsRequest(BaseModel):
    stt_ms: float | None = None
    tts_ms: float | None = None
    voice_rtt_ms: float | None = None
    first_audio_ms: float | None = None
    run_id: str | None = None


class ScreenPerceptRequest(BaseModel):
    width: int = 0
    height: int = 0
    fps: float = 0.0
    frontmost_app: str = ""
    note: str = ""
    frame_hash: str | None = None


class FeedbackRequest(BaseModel):
    message: str
    category: str = "general"
    email: str | None = None
    app_version: str | None = None


class StopMetricsRequest(BaseModel):
    stop_latency_ms: float
    source: str = "swift"


class StopRequest(BaseModel):
    run_id: str | None = None  # None → mark all active runs stopped


class CrashReportRequest(BaseModel):
    message: str
    stack: str | None = None
    app_version: str | None = None
    fatal: bool = False


class SkillReplayRequest(BaseModel):
    args: dict[str, Any] = Field(default_factory=dict)
    via_orchestrator: bool = True
    goal_override: str | None = None


@dataclass
class RunState:
    run_id: str
    goal: str
    status: str = "running"  # running | idle | stopped | error
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    result: str | None = None
    error: str | None = None
    last_hud: dict[str, Any] = field(default_factory=dict)
    world_snapshot: dict[str, Any] = field(default_factory=dict)


_run_lock = threading.Lock()
_event_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
# The listeners of GET /events also stand here. Companion and mode events go only to these.
_events_only_subscribers: list[asyncio.Queue[dict[str, Any]]] = []
_subscribers_lock = asyncio.Lock()

# Default concurrency cap (overridable via config sidecar.max_concurrent_runs).
# 1 preserves the historical single-run behaviour exactly.
_DEFAULT_MAX_RUNS = 1
_DEFAULT_RUN_HISTORY = 20


class _RunRegistry:
    """Thread-safe registry of agent runs, replacing the single `_current` global.

    Keeps every active run plus a bounded tail of finished ones (for `/runs`
    history). STOP remains global (a panic button) — see `/stop`.
    """

    def __init__(self, history: int = _DEFAULT_RUN_HISTORY) -> None:
        self._runs: "OrderedDict[str, RunState]" = OrderedDict()
        self._order: list[str] = []  # insertion order (newest last)
        self.history = history

    def register(self, state: RunState) -> None:
        with _run_lock:
            self._runs[state.run_id] = state
            self._order.append(state.run_id)
            self._prune_locked()

    def get(self, run_id: str) -> RunState | None:
        with _run_lock:
            return self._runs.get(run_id)

    def latest(self) -> RunState | None:
        with _run_lock:
            for rid in reversed(self._order):
                st = self._runs.get(rid)
                if st is not None:
                    return st
            return None

    def active(self) -> list[RunState]:
        with _run_lock:
            return [s for s in self._runs.values() if s.status == "running"]

    def all(self) -> list[RunState]:
        with _run_lock:
            return list(self._runs.values())

    def _prune_locked(self) -> None:
        # Drop oldest FINISHED runs beyond the history cap; never drop active.
        finished = [rid for rid in self._order
                    if (s := self._runs.get(rid)) is not None and s.status != "running"]
        excess = len(self._runs) - self.history
        for rid in finished:
            if excess <= 0:
                break
            self._runs.pop(rid, None)
            excess -= 1
        self._order = [rid for rid in self._order if rid in self._runs]


_run_registry = _RunRegistry()


def _get_current() -> RunState | None:
    """Most-recent run (back-compat for /status and single-run return values)."""
    return _run_registry.latest()


def _max_concurrent_runs() -> int:
    cfg = load_config(validate=False)
    sc = cfg.get("sidecar") or {}
    try:
        return max(1, int(sc.get("max_concurrent_runs", _DEFAULT_MAX_RUNS)))
    except (TypeError, ValueError):
        return _DEFAULT_MAX_RUNS


def _run_gate() -> None:
    """Raise 409 when the concurrency cap is reached, while a STOP still takes effect, or in the
    middle of an instant command."""
    if _still_stopping():
        raise HTTPException(409, "The last task is still stopping; try again shortly.")
    if instant_api.executing():
        raise HTTPException(409, "Aether is finishing a quick command; try again in a moment.")
    if len(_run_registry.active()) >= _max_concurrent_runs():
        raise HTTPException(409, "Max concurrent runs reached; try again shortly.")


def _persist_run(state: RunState) -> None:
    """Durably record a run's current status (Phase 9 — survives restart)."""
    run_store.append("run", state.run_id, state.status, goal=state.goal[:200])


def _run_state_dict(st: RunState) -> dict[str, Any]:
    return {
        "id": st.run_id,
        "goal": st.goal,
        "status": st.status,
        "started_at": st.started_at,
        "finished_at": st.finished_at,
        "result": st.result,
        "error": st.error,
        "hud": st.last_hud,
        "world": st.world_snapshot,
    }


def _put_or_evict(queues: list[asyncio.Queue[dict[str, Any]]], event: dict[str, Any]) -> None:
    """Put ``event`` on each queue. A full one is dropped from both lists, so that its stream
    ends and the client subscribes again. Call with ``_subscribers_lock`` held."""
    dead: list[asyncio.Queue] = []
    for q in queues:
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        for listed in (_event_subscribers, _events_only_subscribers):
            if q in listed:
                listed.remove(q)


async def _broadcast(event: dict[str, Any]) -> None:
    async with _subscribers_lock:
        _put_or_evict(_event_subscribers, event)


async def _send_events_only(event: dict[str, Any]) -> None:
    """To the listeners of GET /events, and not into the stream of a run."""
    async with _subscribers_lock:
        _put_or_evict(_events_only_subscribers, event)


_companion_sends: set[asyncio.Task[None]] = set()     # so that none is lost while it runs


def _send_companion(event: dict[str, Any]) -> None:
    """``CompanionFeed``'s way out. Called on the event loop; tasks run in the order made."""
    task = asyncio.get_running_loop().create_task(_send_events_only(event))
    _companion_sends.add(task)
    task.add_done_callback(_companion_sends.discard)


companion.configure(send=_send_companion)
talk_api.set_broadcaster(_broadcast)
guide_api.set_broadcaster(_broadcast)


# Runs that have not returned yet. A stopped run is marked at once, and so is no longer
# `active()`, but it goes on until it next checks the STOP flag.
_unfinished_runs: set[str] = set()
_clear_stop_when_finished = False
STOP_BLOCKS_SECONDS = 15.0     # a stopped run that takes longer to return is given up on


def _still_stopping() -> bool:
    """Whether a stopped run is still winding down. A new one would lift its STOP."""
    stopping = False
    for state in map(_run_registry.get, list(_unfinished_runs)):
        if state is None or state.status != "stopped":
            continue
        if time.time() - (state.finished_at or 0) < STOP_BLOCKS_SECONDS:
            stopping = True
        else:
            # It hangs. Better that it may wake up one day than that nothing can run until then.
            _unfinished_runs.discard(state.run_id)
            _tell_companion_ended(state.run_id, "stopped")
            log.warning("run %s has not returned since it was stopped; no longer waiting for it",
                        state.run_id)
    return stopping


def _tracks_unfinished(run):  # noqa: ANN001, ANN202
    @functools.wraps(run)
    async def tracked(run_id: str, *args: Any, **kwargs: Any) -> None:
        _unfinished_runs.add(run_id)
        try:
            await run(run_id, *args, **kwargs)
        finally:
            _unfinished_runs.discard(run_id)
            _clear_stop_if_waiting()
    return tracked


def _tell_companion_ended(run_id: str, status: str) -> None:
    companion.tell(lambda feed: feed.run_ended(run_id, status))


def _tells_the_companion_when_over(run):  # noqa: ANN001, ANN202
    """However the run ends, also before or without its agent."""
    @functools.wraps(run)
    async def told(run_id: str, *args: Any, **kwargs: Any) -> None:
        ended = "stopped"     # when it is cancelled
        try:
            await run(run_id, *args, **kwargs)
            state = _run_registry.get(run_id)
            ended = state.status if state and state.status in ("error", "stopped") else "done"
        except Exception:
            ended = "error"
            raise
        finally:
            _tell_companion_ended(run_id, ended)
    return told


@_tracks_unfinished
@_tells_the_companion_when_over
async def _run_agent_task(
    run_id: str,
    goal: str,
    *,
    careful: bool,
    local_only: bool,
    narrate: bool,
    max_steps: int | None,
    event_queue: asyncio.Queue[dict[str, Any]],
    loop: asyncio.AbstractEventLoop,
    session_id: str | None = None,
) -> None:
    state = _run_registry.get(run_id)
    if state is None:     # a Live task is registered before it gets here
        state = RunState(run_id=run_id, goal=goal)
        _run_registry.register(state)
    _persist_run(state)

    cfg = load_config()
    if careful:
        cfg.raw.setdefault("agent", {})["careful"] = True
    if local_only:
        cfg.raw.setdefault("agent", {})["local_only"] = True
    if max_steps is not None:
        cfg.raw.setdefault("agent", {})["max_steps"] = max_steps
    cfg.raw.setdefault("hud", {})["enabled"] = False
    if narrate:
        cfg.raw.setdefault("agent", {})["narrate"] = True
    # Read once the run is registered: a switch from here on finds the run and stops it.
    run_mode = mode_ctl.current(cfg)
    mode_ctl.pin(cfg, run_mode)
    companion.tell(lambda feed: feed.run_started(run_id, run_mode))
    # Before the agent is built, so that a stream has its first event at once.
    await _broadcast({"type": "run_start", "run_id": run_id, "goal": goal,
                      "session_id": session_id, "mode": run_mode})

    stream_summary = percept_store.summary_for_context()
    # Per-run HUD so concurrent runs don't fight over one bound queue.
    hud = StreamingHUD()
    init_started = time.perf_counter()
    agent = Agent(cfg, hud=hud)
    MetricsCollector.get().observe("agent_init_ms", (time.perf_counter() - init_started) * 1000)
    if stream_summary:
        agent.world.set_screen_stream(stream_summary)
    patch_agent_for_sidecar(agent, hud, event_queue, loop, run_id=run_id)
    agent.start_guide_async = guide_api.begin_guide
    if session_id:
        agent.session_grants = session_grants.for_session(session_id)
    history: list[dict[str, str]] = []
    if session_id:
        try:
            history = await asyncio.to_thread(session_store.history, session_id)
        except Exception:  # noqa: BLE001 — a broken store must not block the run
            log.warning("could not load session %s", session_id, exc_info=True)
    if not narrate:
        agent.cfg.raw.setdefault("agent", {})["narrate"] = False

    # Global STOP is a panic button: only reset it when starting a run with no
    # other run in flight, so a new run can't clear a sibling's pending STOP.
    # The reset itself happens inside agent.run_async (single source of truth).
    reset_stop = (len(_run_registry.active()) <= 1  # this run is already registered
                  and not _still_stopping())

    async def pump_events() -> None:
        """The run's one way to its listeners: each event once, in the order it was handed
        over, up to and with the run's last one."""
        while True:
            event = await event_queue.get()
            try:
                if event.get("type") == "hud":
                    state.last_hud = {k: v for k, v in event.items() if k != "type"}
                    try:
                        state.world_snapshot = agent.world.snapshot()
                    except Exception:
                        pass
                # Each says whose it is, also what is said and the HUD, so a stream knows its own.
                await _broadcast(event if "run_id" in event else {**event, "run_id": run_id})
            except Exception:  # noqa: BLE001 (one event that cannot be sent must not end the rest)
                log.warning("could not send an event of run %s", run_id, exc_info=True)
            if event.get("type") in {"done", "error"}:
                break

    pump_task = asyncio.create_task(pump_events())

    async def send_last(event: dict[str, Any]) -> None:
        """The run's ``done`` or ``error``, behind all that the run has sent. Its threads hand
        their events to the loop, so this one takes the same way and stands after them, and the
        run waits here until the pump has sent it."""
        if pump_task.done():        # it ended before its time and can take nothing more
            await _broadcast(event)
            return
        loop.call_soon(event_queue.put_nowait, event)
        await pump_task

    try:
        if state.status == "running":
            result = await agent.run_async(goal, run_id=run_id, reset_stop=reset_stop,
                                           history=history)
            state.status = "stopped" if getattr(agent.world, "status", "") == "stopped" else "idle"
        else:     # stopped before it began: starting now would lift that STOP
            result = state.result or "Stopped by user."
        state.result = result
        state.finished_at = time.time()
        _persist_run(state)
        try:
            state.world_snapshot = agent.world.snapshot()
        except Exception:
            pass
        done_event = {
            "type": "done",
            "run_id": run_id,
            "result": result,
            "world": state.world_snapshot,
            "session_id": session_id,
        }
        await send_last(done_event)
    except Exception as exc:  # noqa: BLE001
        state.status = "error"
        state.error = str(exc)
        state.finished_at = time.time()
        _persist_run(state)
        err_event = {"type": "error", "run_id": run_id, "message": str(exc)}
        await send_last(err_event)
    finally:
        hud.unbind()
        pump_task.cancel()
        try:
            await pump_task
        except asyncio.CancelledError:
            pass
        if state.status == "running":
            state.status = "stopped"
            state.finished_at = time.time()
            _persist_run(state)
        if session_id:
            try:
                await asyncio.to_thread(
                    session_store.add_turn, session_id, run_id, goal,
                    state.result or state.error or "", agent.world.task_trace(), state.status)
            except Exception:  # noqa: BLE001
                log.warning("could not save turn to session %s", session_id, exc_info=True)


def _skill_store():
    from aether.memory.skills import SkillStore

    cfg = load_config(validate=False)
    skills_cfg = cfg.get("skills") or {}
    if not skills_cfg.get("enabled", True):
        raise HTTPException(503, "Skills are disabled in config")
    mem_cfg = cfg.get("memory") or {}
    return SkillStore(
        skills_cfg.get("db_path"),
        embedding_provider=str(mem_cfg.get("embedding_provider", "hash")),
        openai_api_key=cfg.openai_api_key,
    )


def _skill_to_dict(skill) -> dict[str, Any]:
    return {
        "id": skill.id,
        "name": skill.name,
        "description": skill.description,
        "goal_pattern": skill.goal_pattern,
        "parameters": skill.parameters,
        "steps": skill.steps,
        "success_count": skill.success_count,
        "created_at": skill.created_at,
        "updated_at": skill.updated_at,
    }


@app.get("/skills")
async def list_skills() -> dict[str, Any]:
    """List learned skills (Phase 11, FR-25)."""
    store = _skill_store()
    try:
        skills = store.list_skills()
        return {"skills": [_skill_to_dict(s) for s in skills]}
    finally:
        store.close()


@app.get("/skills/{skill_id}")
async def get_skill(skill_id: int) -> dict[str, Any]:
    store = _skill_store()
    try:
        skill = store.get_skill(skill_id)
        if not skill:
            raise HTTPException(404, f"Skill {skill_id} not found")
        return {"skill": _skill_to_dict(skill)}
    finally:
        store.close()


@app.post("/skills/{skill_id}/replay")
async def replay_skill(
    skill_id: int,
    body: SkillReplayRequest,
    _auth: None = Depends(require_auth),
) -> dict[str, Any]:
    """Replay a skill with substituted parameters (Phase 11, FR-25)."""
    if not body.via_orchestrator:     # an agent run has the mode by itself
        mode_api.require_acting()
    store = _skill_store()
    try:
        skill = store.get_skill(skill_id)
        if not skill:
            raise HTTPException(404, f"Skill {skill_id} not found")

        if body.via_orchestrator:
            _run_gate()
            goal = body.goal_override or store.build_replay_goal(skill, body.args)
            run_id = uuid.uuid4().hex[:12]
            queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            loop = asyncio.get_running_loop()
            await _run_agent_task(
                run_id,
                goal,
                careful=False,
                local_only=False,
                narrate=False,
                max_steps=None,
                event_queue=queue,
                loop=loop,
            )
            done = _run_registry.get(run_id)
            return {
                "mode": "orchestrator",
                "run_id": run_id,
                "goal": goal,
                "status": done.status if done else "idle",
                "result": done.result if done else None,
            }

        from aether.effectors.executor import Borrower
        from aether.tools.registry import DEFAULT_REGISTRY, AgentContext, mode_of
        from aether.core.world_model import WorldModel
        from aether.core.policy import Policy, PolicyConfig, normalize_file_roots

        cfg = load_config(validate=False)
        policy_cfg = cfg.get("policy") or {}
        policy = Policy(PolicyConfig(
            careful=cfg.careful,
            capabilities=cfg.get("capabilities"),
            approved_file_roots=normalize_file_roots(
                policy_cfg.get("approved_file_roots")
            ),
            network_allowlist=list(policy_cfg.get("network_allowlist") or []),
        ))
        ctx = AgentContext(
            careful=cfg.careful,
            world=WorldModel(),
            memory=None,
            browser_headless=cfg.browser_headless,
        )

        async def _confirm(tool: str, desc: str, _args: dict[str, Any]) -> bool:
            return await confirmation.request_confirmation(
                desc,
                tool=tool,
            )

        # For Background. On the event loop, so it never waits: a step borrows from a user who is
        # idle right now, or is refused. It works in what an earlier step opened, focused or acted
        # on, never just in what the user has in front.
        borrower = Borrower(wait_s=0)

        def _dispatch(tool: str, args: dict[str, Any], step_ctx: AgentContext) -> str:
            # The mode can change while a step is confirmed.
            step_ctx.borrower = borrower if mode_of(step_ctx) == "background" else None
            return DEFAULT_REGISTRY.dispatch(tool, args, step_ctx)

        result = await store.replay_async(
            skill_id,
            body.args,
            dispatch=_dispatch,
            ctx=ctx,
            policy=policy,
            registry=DEFAULT_REGISTRY,
            confirm=_confirm,
        )
        return {
            "mode": "direct",
            "skill_id": result.skill_id,
            "success": result.success,
            "steps_executed": result.steps_executed,
            "observations": result.observations,
            "error": result.error,
        }
    finally:
        store.close()


@app.get("/doctor")
async def doctor(online: bool = False, _auth: None = Depends(require_auth)) -> dict[str, Any]:
    """Preflight checks for the app's onboarding screen (same as `aether doctor`)."""
    import os

    from aether.core import doctor as doc

    prev = os.environ.get("AETHER_DOCTOR_ONLINE")
    if online:
        os.environ["AETHER_DOCTOR_ONLINE"] = "1"
    try:
        checks = await asyncio.to_thread(doc.run_checks)
    finally:
        if online:
            if prev is None:
                os.environ.pop("AETHER_DOCTOR_ONLINE", None)
            else:
                os.environ["AETHER_DOCTOR_ONLINE"] = prev
    return {"verdict": doc.verdict(checks), "checks": doc.as_dicts(checks)}


@app.get("/health")
async def health() -> dict[str, Any]:
    from aether.perception import accessibility as ax

    cfg = load_config()
    audit_cfg = cfg.get("audit") or {}
    audit = AuditLog.get(
        path=audit_cfg.get("path"),
        enabled=bool(audit_cfg.get("enabled", True)),
    )
    chain_ok, chain_msg = audit.verify_chain(max_records=50)
    return {
        "ok": True,
        "service": "aether-sidecar",
        "version": _VERSION,
        "uptime_sec": round(time.time() - _START_TIME, 1),
        "timestamp": time.time(),
        "permissions": {
            "accessibility_pyobjc": ax.available(),
            "cloud_llm": cfg.has_cloud_llm(),
            "anthropic_api_key": bool(cfg.anthropic_api_key),
            "openai_api_key": bool(cfg.openai_api_key),
            "configured_providers": {
                k: bool(v) for k, v in (cfg.api_keys or {}).items() if v
            },
        },
        "audit": {
            "enabled": audit.enabled,
            "path": str(audit.path),
            "key_source": audit.key_source,
            "chain_ok": chain_ok,
            "chain_status": chain_msg,
        },
        "beta_flags": cfg.get("beta") or {},
    }


def _audit() -> AuditLog:
    audit_cfg = load_config().get("audit") or {}
    return AuditLog.get(path=audit_cfg.get("path"),
                        enabled=bool(audit_cfg.get("enabled", True)))


@app.get("/audit/verify")
async def audit_verify() -> dict[str, Any]:
    """Check the whole log's signatures and hash chain (reveals no entries)."""
    audit = _audit()
    ok, msg = await asyncio.to_thread(audit.verify_chain)
    return {"ok": ok, "message": msg, "path": str(audit.path)}


@app.get("/audit")
async def audit_entries(limit: int = 200, q: str = "", event: str = "", run_id: str = "",
                        _auth: None = Depends(require_auth)) -> dict[str, Any]:
    """Recent audit entries, newest first (the activity log in the app)."""
    entries = await asyncio.to_thread(_audit().recent, max(1, min(limit, 1000)),
                                      query=q, event=event, run_id=run_id)
    return {"entries": entries}


@app.get("/estimate")
async def estimate(_auth: None = Depends(require_auth)) -> dict[str, Any]:
    """What tasks usually cost (recent runs) and the per-task cost limit."""
    cap = float((load_config().get("agent") or {}).get("cost_cap_usd", 2.0) or 0.0)
    est = await asyncio.to_thread(cost_history.estimate, cap)
    return {**est, "summary": cost_history.summary(est)}


@app.get("/metrics")
async def metrics(_auth: None = Depends(require_auth)) -> dict[str, Any]:
    return MetricsCollector.get().snapshot()


@app.get("/eval/history")
async def eval_history_endpoint(limit: int = 60,
                                _auth: None = Depends(require_auth)) -> dict[str, Any]:
    """Nightly VM evaluation results (scripts/nightly_eval.py), oldest first."""
    from aether.core import eval_history

    entries = eval_history.load(max(1, min(limit, 365)))
    return {"entries": entries, "trend": eval_history.trend(entries)}


def _eval_section() -> str:
    from aether.core import eval_history

    entries = eval_history.load(30)
    if not entries:
        return ("<h2>Nightly evaluation</h2><p class=\"meta\">No runs yet. Install it with "
                "scripts/vm/install_nightly.sh (see docs/BENCHMARK_VM.md).</p>")
    t = eval_history.trend(entries)
    meta = "no completed runs yet"
    if t.get("runs"):
        last = t["last"]
        meta = (f"last: {last.get('passed')}/{last.get('total')} "
                f"({last.get('pass_rate_pct')}%, bar {last.get('bar_pct')}%) · "
                f"7-night average {t['avg_last_7_pct']}% · best {t['best_pct']}% · "
                f"{t['nights_meeting_bar_in_a_row']} night(s) in a row at the bar")
    rows = "".join(
        "<tr>" + "".join(f"<td>{_esc(v)}</td>" for v in (
            e.get("date", ""), e.get("status", ""),
            f"{e.get('passed')}/{e.get('total')}" if e.get("status") == "ok" else "",
            f"{e.get('pass_rate_pct')}%" if e.get("status") == "ok" else "",
            e.get("commit", ""),
            ", ".join(e.get("failed") or []) or e.get("reason", ""))) + "</tr>"
        for e in reversed(entries))
    return (f"<h2>Nightly evaluation</h2><p class=\"meta\">{_esc(meta)}</p>"
            f"{eval_history.sparkline_svg(entries)}"
            "<table><tr><th>Night</th><th>Status</th><th>Passed</th><th>Rate</th>"
            f"<th>Commit</th><th>Failed / note</th></tr>{rows}</table>")


def _esc(value: Any) -> str:
    import html

    return html.escape(str(value if value is not None else ""))


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(_auth: None = Depends(require_auth)) -> str:
    snap = MetricsCollector.get().snapshot()
    counters = snap.get("counters", {})
    histograms = snap.get("histograms", {})
    runs = snap.get("recent_runs", [])
    # Goals and names can carry text from anywhere (web pages, watched apps):
    # escape every value that goes into the page.
    rows = "".join(
        f"<tr><td>{_esc(r.get('goal', ''))}</td><td>{_esc(r.get('status'))}</td>"
        f"<td>{_esc(r.get('steps'))}</td><td>{_esc(r.get('tool_calls'))}</td>"
        f"<td>{_esc(r.get('duration_ms'))}</td></tr>"
        for r in runs
    )
    hist_rows = "".join(
        f"<tr><td>{_esc(name)}</td><td>{_esc(h.get('count'))}</td>"
        f"<td>{_esc(h.get('p50'))}</td><td>{_esc(h.get('p95'))}</td></tr>"
        for name, h in histograms.items()
    )
    counter_rows = "".join(
        f"<tr><td>{_esc(k)}</td><td>{_esc(v)}</td></tr>" for k, v in sorted(counters.items())
    )
    speed_rows = "".join(
        f"<tr><td>{_esc(name)}</td><td>{_esc(row['count'])}</td>"
        f"<td>{_esc(row['p50'])}</td><td>{_esc(row['p95'])}</td></tr>"
        for name, row in snap["speed"].items()
    )
    provider_costs = snap.get("provider_costs", {})
    total_cost = snap.get("total_cost_usd", 0.0)
    cost_rows = "".join(
        f"<tr><td>{_esc(p)}</td><td>{_esc(c.get('tokens_in'))}</td>"
        f"<td>{_esc(c.get('tokens_out'))}</td><td>{_esc(c.get('calls'))}</td>"
        f"<td>${c.get('cost_usd', 0.0):.4f}</td></tr>"
        for p, c in sorted(provider_costs.items())
    )
    cost_rows += (
        f"<tr><td><b>TOTAL</b></td><td></td><td></td><td></td>"
        f"<td><b>${total_cost:.4f}</b></td></tr>"
    )
    fleet = snap.get("fleet", {})
    fleet_agent_rows = "".join(
        f"<tr><td>{_esc(a)}</td><td>${c:.4f}</td></tr>"
        for a, c in sorted((fleet.get("cost_usd_by_agent") or {}).items())
    ) or "<tr><td colspan=2>—</td></tr>"
    fleet_meta = (
        f"active: {fleet.get('active_sessions', 0)} · "
        f"spawned: {fleet.get('spawned_total', 0)} · "
        f"total: ${fleet.get('total_cost_usd', 0.0):.4f}"
    )
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Aether Metrics</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 24px; background: #0d1117; color: #e6edf3; }}
h1 {{ font-size: 1.25rem; }}
table {{ border-collapse: collapse; width: 100%; margin: 16px 0; font-size: 13px; }}
th, td {{ border: 1px solid #30363d; padding: 8px; text-align: left; }}
th {{ background: #161b22; }}
.meta {{ color: #8b949e; font-size: 12px; }}
</style></head><body>
<h1>Aether Observability</h1>
<p class="meta">Local-only dashboard — 127.0.0.1 · refresh to update</p>
<h2>Speed</h2>
<p class="meta">Times in ms over the last 200 samples; counters show a count only. See docs/SPEED.md.</p>
<table><tr><th>Name</th><th>Count</th><th>p50</th><th>p95</th></tr>{speed_rows}</table>
<h2>Counters</h2><table><tr><th>Metric</th><th>Value</th></tr>{counter_rows}</table>
<h2>Latency histograms (ms)</h2><table><tr><th>Name</th><th>Count</th><th>p50</th><th>p95</th></tr>{hist_rows}</table>
<h2>Cost &amp; tokens (estimated)</h2>
<p class="meta">Estimates from provider token counts — not billing-accurate.</p>
<table><tr><th>Provider</th><th>Tokens in</th><th>Tokens out</th><th>Calls</th><th>Cost USD</th></tr>{cost_rows}</table>
<h2>Agent fleet</h2>
<p class="meta">{fleet_meta}</p>
<table><tr><th>Agent</th><th>Cost USD</th></tr>{fleet_agent_rows}</table>
<h2>Recent runs</h2><table><tr><th>Goal</th><th>Status</th><th>Steps</th><th>Tools</th><th>Duration ms</th></tr>{rows}</table>
{_eval_section()}
</body></html>"""


@app.get("/status")
async def status() -> dict[str, Any]:
    cur = _get_current()
    if cur is None:
        return {"status": "idle", "run": None}
    run = _run_state_dict(cur)
    return {
        "status": cur.status,
        "run": run,
        "active_runs": len(_run_registry.active()),
        "max_concurrent_runs": _max_concurrent_runs(),
    }


@app.get("/runs")
async def list_runs() -> dict[str, Any]:
    """All tracked runs (active + bounded history), newest last."""
    runs = _run_registry.all()
    return {
        "runs": [_run_state_dict(s) for s in runs],
        "active": len([s for s in runs if s.status == "running"]),
        "max_concurrent_runs": _max_concurrent_runs(),
    }


@app.get("/runs/{run_id}")
async def get_run(run_id: str) -> dict[str, Any]:
    st = _run_registry.get(run_id)
    if st is None:
        raise HTTPException(404, f"no run {run_id!r}")
    return _run_state_dict(st)


@app.get("/catalog")
async def catalog() -> dict[str, Any]:
    """What Aether can do: supported apps (knowledge packs) + available tools.
    Powers the in-app discoverability surface."""
    from aether.knowledge import loader as kloader
    from aether.tools.registry import DEFAULT_REGISTRY

    tools = [
        {"name": s.name, "description": s.description,
         "impact": s.impact, "permission": s.permission}
        for s in DEFAULT_REGISTRY._tools.values()
    ]
    return {
        "apps": kloader.catalog_apps(),
        "tools": sorted(tools, key=lambda t: t["name"]),
        "tool_count": len(tools),
    }


@app.get("/tools/schemas")
async def tool_schemas() -> JSONResponse:
    manifest = ROOT / "shared" / "tool_schemas" / "manifest.json"
    if not manifest.exists():
        raise HTTPException(404, "Tool schemas not exported. Run scripts/export_tool_schemas.py")
    return JSONResponse(content=json.loads(manifest.read_text()))


@app.get("/tools/schemas/{name}")
async def tool_schema(name: str) -> JSONResponse:
    path = ROOT / "shared" / "tool_schemas" / f"{name}.json"
    if not path.exists():
        raise HTTPException(404, f"Unknown tool: {name}")
    return JSONResponse(content=json.loads(path.read_text()))


STOP_TRIGGER_SECONDS = 3.0     # for the fleet's processes to exit; they are stopped regardless
_stop_threads = ThreadPoolExecutor(2, "stop")     # the usual ones may be busy with what is to stop
STOP_FINISH_SECONDS = 2.0      # for the runs to notice, when Live asks


async def _stop_everything(reason: str, run_id: str | None = None) -> list[str]:
    """STOP is a global panic button: it always halts ALL in-flight runs (the stop signal is
    process-global). ``run_id`` only narrows which run rows are marked. Returns those.

    All that keeps work from going on is done before the first await."""
    global _clear_stop_when_finished
    _clear_stop_when_finished = False
    telling = None
    if stop_ctl.set_flag():
        # Off the event loop: the fleet bridge does blocking per-session proc.wait().
        telling = asyncio.get_running_loop().run_in_executor(
            _stop_threads, stop_ctl.tell_listeners, reason)
    talk_api.cancel_all()
    # A run that waits for the user would not notice the STOP until that times out.
    while confirm := confirmation.pending_for(_unfinished_runs):
        confirmation.resolve_confirmation(confirm.request_id, False)
    while question := questions.pending_for(_unfinished_runs):
        questions.resolve_answer(question, None)
    targets = ([_run_registry.get(run_id)] if run_id
               else _run_registry.active())
    stopped_ids = []
    for st in targets:
        if st and st.status == "running":
            st.status = "stopped"
            st.finished_at = time.time()
            st.result = "Stopped by user."
            _persist_run(st)
            stopped_ids.append(st.run_id)
    if telling:
        await asyncio.wait({telling}, timeout=STOP_TRIGGER_SECONDS)
    await _broadcast({"type": "stopped", "reason": "user", "run_ids": stopped_ids})
    return stopped_ids


# ---- what Live needs from here ----

_live_tasks: set[asyncio.Task[str]] = set()     # a task outlives its session


async def _start_live_task(goal: str, session_id: str) -> TaskHandle:
    try:
        _run_gate()
    except HTTPException as exc:
        raise LiveBusy(str(exc.detail)) from exc
    # Registered with no await since the gate, so that nothing else can take the place.
    run_id = f"live-{uuid.uuid4().hex[:8]}"
    state = RunState(run_id=run_id, goal=goal)
    _run_registry.register(state)
    task = asyncio.create_task(_run_live_task(state, session_id))
    _live_tasks.add(task)
    task.add_done_callback(_live_tasks.discard)
    return TaskHandle(run_id, task)


async def _run_live_task(state: RunState, session_id: str) -> str:
    """Run it, and say how it went."""
    try:
        # The tasks of one Live session are one conversation, so follow-ups have context.
        await asyncio.to_thread(session_store.ensure_session, session_id, state.goal)
    except Exception:  # noqa: BLE001 — a broken store must not block the run
        log.warning("could not create session %s", session_id, exc_info=True)
    try:
        await _run_agent_task(state.run_id, state.goal, careful=False, local_only=False,
                              narrate=False, max_steps=None, event_queue=asyncio.Queue(),
                              loop=asyncio.get_running_loop(), session_id=session_id)
    except Exception as exc:  # noqa: BLE001 — it broke before the agent took over
        log.exception("Live task %s could not run", state.run_id)
        state.status, state.error = "error", str(exc)
        state.finished_at = time.time()
        _persist_run(state)
    if state.status == "error":
        return f"It failed: {state.error}"
    return "Stopped." if state.status == "stopped" else state.result or "Done."


async def _stop_for_live() -> None:
    """The global STOP, and a moment for the runs to wind down."""
    await _stop_everything("live")
    deadline = time.monotonic() + STOP_FINISH_SECONDS
    while _unfinished_runs and time.monotonic() < deadline:
        await asyncio.sleep(0.05)


def _clear_stop() -> None:
    """Lift a STOP, so that Live can talk again. While runs are still winding down they need
    it, so then it is lifted once the last of them has returned or is given up on."""
    global _clear_stop_when_finished
    if _still_stopping():     # may give up on some
        asyncio.get_running_loop().call_later(STOP_BLOCKS_SECONDS, _clear_stop_if_waiting)
    _clear_stop_when_finished = bool(_unfinished_runs or _run_registry.active())
    if not _clear_stop_when_finished and stop_ctl.is_set():
        stop_ctl.reset()


def _clear_stop_if_waiting() -> None:
    if _clear_stop_when_finished:     # not lifted yet, and no newer STOP
        _clear_stop()


live_api.configure(start_task=_start_live_task, stop_all=_stop_for_live, clear_stop=_clear_stop)


# ---- instant commands ----

def _busy() -> bool:
    """Whether an instant command could get in the way of a run, or of a STOP."""
    return bool(_run_registry.active()) or _still_stopping()


def _clear_stop_if_idle() -> None:
    """Lift a STOP that nothing needs any more. Unlike `_clear_stop`, it works from any thread,
    and does not see to it that the STOP is lifted later."""
    if not (_unfinished_runs or _run_registry.active()) and stop_ctl.is_set():
        stop_ctl.reset()


instant_api.configure(busy=_busy, clear_stop=_clear_stop_if_idle)


# ---- the mode ----

async def _stop_for_mode() -> None:
    """The new mode does not act: end what is running, as a spoken "stop" in Live does, and
    lift the STOP so that a guide can start right after. With nothing running, leave it all."""
    if not _busy():
        return
    await _stop_for_live()
    _clear_stop()     # at once, or when the runs that are still winding down have returned


mode_api.configure(send=_send_events_only, stop_tasks=_stop_for_mode, audit=lambda: _audit())


async def _run_mode_command(goal: str, new: str, source: str, streams: bool) -> Any:
    """Answer POST /run for a goal that is a mode command, like a finished run. The events go to
    this caller only: a "done" for all would end the stream of a run that goes on."""
    answer = await mode_api.change_mode(new, source)
    run_id = uuid.uuid4().hex[:12]
    state = {key: answer[key] for key in ("mode", "allowed", "changed")}
    if not streams:
        return {"run_id": run_id, "session_id": None, "status": "idle",
                "result": answer["reply"], "error": None, **state}
    about = {"run_id": run_id, "instant": True, "label": mode_ctl.LABELS[answer["mode"]]}
    events = ({"type": "run_start", "goal": goal, "mode": answer["mode"], **about},
              {"type": "done", "result": answer["reply"], **state, **about})
    return StreamingResponse((f"data: {json.dumps(event)}\n\n" for event in events),
                             media_type="text/event-stream")


def _try_instant(goal: str) -> tuple[RunState, instant_api.InstantResult] | None:
    """Run ``goal`` with no agent if it is an instant command. Blocks. The run it returns is over
    and is not registered yet."""
    runner = instant_api.runner()
    if runner is None:
        return None
    state = RunState(run_id=uuid.uuid4().hex[:12], goal=goal)
    instant = runner.try_run(goal, run_id=state.run_id)
    if instant is None:
        return None
    state.status = "stopped" if instant.stopped else "idle"
    state.finished_at = time.time()
    state.result = instant.result or instant.label     # the history says what a silent one did
    state.last_hud = {"step": instant.label, "last_action": instant.label}
    state.world_snapshot = {"current_step": instant.label, "last_action": instant.label,
                            "status": state.status}
    return state, instant


async def _keep_instant_turn(state: RunState, session_id: str | None) -> str | None:
    """Add the command to its conversation, so that a follow-up there knows of it. Without a
    ``session_id`` it is the first message of a new one. Returns the id."""
    try:
        if session_id is None:
            session_id = await asyncio.to_thread(session_store.create_session, state.goal)
        await asyncio.to_thread(session_store.add_turn, session_id, state.run_id, state.goal,
                                state.result, status=state.status)
    except Exception:  # noqa: BLE001 — the command has run
        log.warning("could not save turn to session %s", session_id, exc_info=True)
    return session_id


async def _broadcast_instant(state: RunState, instant: instant_api.InstantResult,
                             session_id: str | None) -> None:
    """The events of a run. The app speaks the result, so that of a silent command is empty; the
    label in ``world`` is what its HUD goes on showing."""
    about = {"run_id": state.run_id, "instant": True, "label": instant.label}
    if session_id:
        about["session_id"] = session_id
    await _broadcast({"type": "run_start", "goal": state.goal, "mode": mode_ctl.current(),
                      **about})
    await _broadcast({"type": "hud", **state.last_hud})
    await _broadcast({"type": "done", "result": instant.result,
                      "world": state.world_snapshot, **about})


@app.post("/stop")
async def stop(
    request: Request,
    body: StopRequest | None = None,
    _auth: None = Depends(require_auth),
) -> dict[str, Any]:
    started = time.perf_counter()
    # The panic button also turns the microphone off. First, or Live could start something new.
    live_api.end_active("stop")
    stopped_ids = await _stop_everything("sidecar", body.run_id if body else None)
    latency_ms = (time.perf_counter() - started) * 1000
    m = MetricsCollector.get()
    m.observe("stop_latency_ms", latency_ms)
    m.warn_if_slow("stop_latency_ms", latency_ms)
    m.inc("stop_requests")
    return {"status": "stopped", "run_ids": stopped_ids,
            "stop_latency_ms": round(latency_ms, 2)}


@app.get("/config/voice")
async def voice_config() -> dict[str, Any]:
    cfg = load_config()
    beta = cfg.get("beta") or {}
    return {
        "stt": cfg.stt,
        "stt_model": cfg.stt_model,
        "tts": cfg.tts,
        "tts_model": cfg.tts_model,
        "tts_voice": cfg.tts_voice,
        "tts_stream": bool(cfg.get("voice", "tts_stream", default=True)),
        "mode": str(cfg.get("voice", "mode", default="pipeline")),
        "realtime_provider": str(cfg.get("voice", "realtime_provider", default="openai")),
        "realtime_voice": bool(beta.get("realtime_voice", False)),
        "barge_in": bool(cfg.get("voice", "barge_in", default=True)),
        "vad_energy_threshold": float(cfg.get("voice", "vad_energy_threshold", default=0.02)),
        "speculative_talk": bool(cfg.get("voice", "speculative_talk", default=True)),
    }


@app.get("/config/mcp")
async def mcp_config() -> dict[str, Any]:
    """Sanitized MCP server list for Swift settings UI (Phase 10)."""
    cfg = load_config()
    mcp_cfg = {
        **(cfg.get("mcp") or {}),
        "careful": cfg.careful,
    }
    active = get_active_mcp_client()
    if active is not None:
        servers = active.server_status()
    else:
        client = MCPClient(mcp_cfg)
        servers = client.server_status()
    return {
        "enabled": bool(mcp_cfg.get("enabled", False)),
        "servers": servers,
        "reload_note": "POST /config/mcp/reload closes sessions; new tools load on next agent run.",
    }


@app.post("/config/mcp/reload")
async def mcp_reload(_auth: None = Depends(require_auth)) -> dict[str, Any]:
    """Reload MCP sessions without full sidecar restart (Phase 10)."""
    cfg = load_config()
    active = get_active_mcp_client()
    if active is not None:
        result = active.reload()
    else:
        client = MCPClient({
            **(cfg.get("mcp") or {}),
            "careful": cfg.careful,
        })
        set_active_mcp_client(client)
        result = client.reload()
    return result


@app.get("/config/beta")
async def beta_config() -> dict[str, Any]:
    cfg = load_config()
    beta = cfg.get("beta") or {}
    return {
        "continuous_screen_stream": bool(beta.get("continuous_screen_stream", False)),
        "ambient_listening": bool(beta.get("ambient_listening", False)),
        "wake_word": bool(beta.get("wake_word", False)),
        "wake_word_engine": str(beta.get("wake_word_engine", "energy")),
        "screen_stream_fps": float(beta.get("screen_stream_fps", 0.5)),
        "native_effectors": bool(beta.get("native_effectors", False)),
        "realtime_voice": bool(beta.get("realtime_voice", False)),
        "auto_update_check": bool(beta.get("auto_update_check", True)),
        "update_feed_url": str(beta.get("update_feed_url", "")),
        "sparkle_appcast_url": str(beta.get("sparkle_appcast_url", "")),
        "crash_reporting": bool(beta.get("crash_reporting", False)),
        "plugins_enabled": bool(beta.get("plugins_enabled", False)),
    }


@app.post("/stt")
async def stt(body: STTRequest, _auth: None = Depends(require_auth)) -> dict[str, str]:
    metrics = MetricsCollector.get()
    t0 = time.perf_counter()
    cfg = load_config()
    engine = body.engine or cfg.stt
    stt_engine = STT(
        engine=engine,
        model=cfg.stt_model,
        openai_api_key=cfg.openai_api_key,
        groq_api_key=cfg.groq_api_key,
    )
    if engine == "none":
        raise HTTPException(501, "STT disabled (voice.stt=none).")
    if engine == "groq" and not cfg.groq_api_key:
        raise HTTPException(
            501,
            "STT unavailable: set voice.stt=groq and GROQ_API_KEY in .env.",
        )
    if engine == "openai" and not cfg.openai_api_key:
        raise HTTPException(
            501,
            "STT unavailable: set voice.stt=openai and OPENAI_API_KEY in .env.",
        )
    if engine == "local":
        from aether.voice.stt_local import LocalSTT
        if not LocalSTT().available():
            raise HTTPException(
                501,
                "Local STT unavailable: pip install mlx-whisper or pywhispercpp.",
            )
    try:
        raw = base64.b64decode(body.audio_base64)
    except Exception as exc:
        raise HTTPException(400, f"Invalid base64 audio: {exc}") from exc

    path = Path(tempfile.gettempdir()) / f"aether-stt-{uuid.uuid4().hex}.wav"
    path.write_bytes(raw)
    prompt = ""
    if body.use_vocabulary:
        from aether import dictation

        prompt = dictation.load_settings().stt_prompt()
    try:
        text = stt_engine.transcribe_file(path, prompt=prompt)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"STT failed: {exc}") from exc
    finally:
        path.unlink(missing_ok=True)

    elapsed_ms = (time.perf_counter() - t0) * 1000
    metrics.observe("stt_ms", elapsed_ms)
    metrics.inc("voice_stt_requests")
    log.info("voice /stt completed in %.0f ms", elapsed_ms)
    return {"text": text}


@app.post("/tts")
async def tts(body: TTSRequest, _auth: None = Depends(require_auth)) -> StreamingResponse:
    metrics = MetricsCollector.get()
    t0 = time.perf_counter()
    cfg = load_config()
    engine = body.engine or cfg.tts
    tts_engine = TTS(
        engine=engine,
        voice=cfg.tts_voice,
        model=cfg.tts_model,
        groq_api_key=cfg.groq_api_key,
    )
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "text is required")
    if engine == "none":
        raise HTTPException(501, "TTS disabled (voice.tts=none).")
    if engine == "groq" and not cfg.groq_api_key:
        raise HTTPException(
            501,
            "TTS unavailable: set voice.tts=groq and GROQ_API_KEY in .env.",
        )
    if engine == "kokoro":
        from aether.voice.tts_local import LocalTTS
        if not LocalTTS().available():
            raise HTTPException(
                501, "Kokoro TTS unavailable: pip install kokoro (needs espeak-ng).",
            )
    elif engine not in {"groq"}:
        raise HTTPException(
            501,
            f"TTS engine {engine!r} is not available via sidecar (use macOS AVSpeech locally).",
        )
    try:
        audio = tts_engine.synthesize_bytes(text)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"TTS failed: {exc}") from exc
    elapsed_ms = (time.perf_counter() - t0) * 1000
    metrics.observe("tts_ms", elapsed_ms)
    metrics.inc("voice_tts_requests")
    log.info("voice /tts completed in %.0f ms", elapsed_ms)
    return StreamingResponse(iter([audio]), media_type="audio/wav")


@app.post("/tts/stream")
async def tts_stream(body: TTSRequest, _auth: None = Depends(require_auth)) -> StreamingResponse:
    """Chunked TTS stream for lower-latency Swift playback (Phase 10, FR-21)."""
    metrics = MetricsCollector.get()
    t0 = time.perf_counter()
    cfg = load_config()
    engine = body.engine or cfg.tts
    tts_engine = TTS(
        engine=engine,
        voice=cfg.tts_voice,
        model=cfg.tts_model,
        groq_api_key=cfg.groq_api_key,
    )
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "text is required")
    if engine == "none":
        raise HTTPException(501, "TTS disabled (voice.tts=none).")
    if engine == "groq" and not cfg.groq_api_key:
        raise HTTPException(
            501,
            "TTS unavailable: set voice.tts=groq and GROQ_API_KEY in .env.",
        )
    if engine == "kokoro":
        from aether.voice.tts_local import LocalTTS
        if not LocalTTS().available():
            raise HTTPException(
                501, "Kokoro TTS unavailable: pip install kokoro (needs espeak-ng).",
            )
    elif engine not in {"groq"}:
        raise HTTPException(
            501,
            f"TTS engine {engine!r} streaming not available via sidecar.",
        )

    def _chunks():
        try:
            for chunk in tts_engine.synthesize_stream(text):
                yield chunk
        finally:
            elapsed_ms = (time.perf_counter() - t0) * 1000
            metrics.observe("tts_stream_ms", elapsed_ms)
            metrics.inc("voice_tts_stream_requests")
            log.info("voice /tts/stream completed in %.0f ms", elapsed_ms)

    return StreamingResponse(_chunks(), media_type="audio/wav")


@app.websocket("/voice/realtime")
async def voice_realtime_bridge(websocket: WebSocket) -> None:
    """WebSocket bridge to OpenAI Realtime API (Phase 10 beta)."""
    from .auth import ws_auth_ok

    if not ws_auth_ok(websocket.headers.get("authorization")):
        await websocket.close(code=4401, reason="Unauthorized")
        return

    cfg = load_config()
    beta = cfg.get("beta") or {}
    if not bool(beta.get("realtime_voice", False)):
        await websocket.close(code=4403, reason="realtime_voice beta flag disabled")
        return
    if str(cfg.get("voice", "mode", default="pipeline")) != "realtime":
        await websocket.close(code=4403, reason="voice.mode is not realtime")
        return

    from aether.voice.realtime import RealtimeConfig, RealtimeSession

    rt_cfg = RealtimeConfig.from_env(
        model=str(cfg.get("voice", "realtime_model", default="") or "") or None,
        voice=str(cfg.get("voice", "realtime_speaker", default="") or "") or None,
    )
    if rt_cfg is None:
        await websocket.close(code=4401, reason="OPENAI_API_KEY not configured")
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()

    async def screen() -> str | None:
        from aether.perception import screen as screen_mod

        return await asyncio.to_thread(screen_mod.try_capture_to_file)

    async def do_task(goal: str) -> str:
        # A normal agent run: same policy gate, confirmations and audit log.
        run_id = f"rt-{uuid.uuid4().hex[:8]}"
        await _run_agent_task(run_id, goal, careful=False, local_only=False, narrate=False,
                              max_steps=None, event_queue=asyncio.Queue(), loop=loop)
        state = _run_registry.get(run_id)
        if state is None:
            return "The task did not start."
        if state.status == "error":
            return f"It failed: {state.error}"
        return state.result or "Done."

    session = RealtimeSession(config=rt_cfg, screen_fn=screen, task_fn=do_task)
    metrics = MetricsCollector.get()
    session_t0 = time.perf_counter()
    metrics.inc("voice_realtime_sessions")

    async def _forward_to_client(event: dict[str, Any]) -> None:
        try:
            await websocket.send_json(event)
        except Exception:  # noqa: BLE001
            pass

    session.on_event(lambda ev: asyncio.create_task(_forward_to_client(ev)))

    try:
        await session.connect()
        await websocket.send_json({"type": "session.ready", "model": rt_cfg.model})
        while True:
            msg = await websocket.receive_json()
            mtype = msg.get("type", "")
            if mtype == "input_audio":
                import base64

                raw = base64.b64decode(msg.get("audio", ""))
                await session.send_audio_chunk(raw)
            elif mtype == "input_audio.commit":
                await session.commit_audio()
            elif mtype == "input_audio.clear":
                await session.clear_audio()
            elif mtype == "interrupt":
                await session.interrupt(msg.get("item_id"), int(msg.get("audio_end_ms") or 0))
            elif mtype == "input_text":
                await session.send_text(str(msg.get("text", "")))
            elif mtype == "close":
                break
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        try:
            await websocket.send_json({"type": "error", "message": str(exc)})
        except Exception:  # noqa: BLE001
            pass
    finally:
        session_ms = (time.perf_counter() - session_t0) * 1000
        metrics.observe("voice_realtime_session_ms", session_ms)
        log.info("voice /voice/realtime session ended after %.0f ms", session_ms)
        await session.close()


@app.post("/confirm")
async def confirm_action(
    body: ConfirmRequest,
    _auth: None = Depends(require_auth),
) -> dict[str, Any]:
    ok = confirmation.resolve_confirmation(body.request_id, body.approved, body.edits,
                                           body.remember)
    if not ok:
        raise HTTPException(404, "Unknown or expired confirmation request")
    return {"status": "ok", "approved": body.approved}


@app.post("/answer")
async def answer_question(
    body: AnswerRequest,
    _auth: None = Depends(require_auth),
) -> dict[str, Any]:
    """The user's answer to an ask_user question (empty = skipped)."""
    if not questions.resolve_answer(body.request_id, body.answer):
        raise HTTPException(404, "Unknown or expired question")
    return {"status": "ok"}


@app.post("/metrics/voice")
async def voice_metrics(
    body: VoiceMetricsRequest,
    _auth: None = Depends(require_auth),
) -> dict[str, str]:
    m = MetricsCollector.get()
    if body.stt_ms is not None:
        m.observe("stt_ms", body.stt_ms)
    if body.tts_ms is not None:
        m.observe("tts_ms", body.tts_ms)
    if body.voice_rtt_ms is not None:
        m.observe("voice_rtt_ms", body.voice_rtt_ms)
        m.warn_if_slow("voice_rtt_ms", body.voice_rtt_ms)
        m.inc("voice_roundtrips")
    if body.first_audio_ms is not None:
        m.observe("first_audio_ms", body.first_audio_ms)
        m.warn_if_slow("first_audio_ms", body.first_audio_ms)
    return {"status": "ok"}


@app.post("/percept/screen")
async def percept_screen(
    body: ScreenPerceptRequest,
    _auth: None = Depends(require_auth),
) -> dict[str, str]:
    percept_store.update(body.model_dump())
    summary = percept_store.summary_for_context()
    # Screen percept is global; fan it out to every active run's world snapshot
    # (under cap=1 that's the single run, as before).
    for st in _run_registry.active():
        if st.world_snapshot is not None:
            st.world_snapshot["screen_stream"] = summary
    return {"status": "ok", "summary": summary}


@app.get("/percept/screen")
async def percept_screen_latest() -> dict[str, Any]:
    return percept_store.latest()


@app.post("/metrics/stop")
async def stop_metrics(
    body: StopMetricsRequest,
    _auth: None = Depends(require_auth),
) -> dict[str, str]:
    m = MetricsCollector.get()
    m.observe("stop_latency_ms", body.stop_latency_ms)
    m.warn_if_slow("stop_latency_ms", body.stop_latency_ms)
    m.inc("stop_client_reports")
    return {"status": "ok"}


@app.post("/crash-report")
async def crash_report(body: CrashReportRequest) -> dict[str, str]:
    cfg = load_config()
    beta = cfg.get("beta") or {}
    if not bool(beta.get("crash_reporting", False)):
        raise HTTPException(503, "Crash reporting is disabled (beta.crash_reporting)")
    store = data_dir() / "crash_reports.jsonl"
    store.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.time(),
        "message": redact_error_message((body.message or "")[:2000]),
        "stack": redact_error_message((body.stack or "")[:8000]),
        "app_version": body.app_version or _VERSION,
        "fatal": body.fatal,
    }
    with store.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    MetricsCollector.get().inc("crash_reports")
    return {"status": "ok"}


@app.post("/feedback")
async def submit_feedback(
    body: FeedbackRequest,
    request: Request,
    _auth: None = Depends(require_auth),
) -> dict[str, str]:
    _check_rate_limit(request, "feedback")
    cfg = load_config()
    fb_cfg = cfg.get("feedback") or {}
    if not bool(fb_cfg.get("enabled", True)):
        raise HTTPException(503, "Feedback collection is disabled")
    message = (body.message or "").strip()
    if not message:
        raise HTTPException(400, "message is required")
    if len(message) > 2000:
        raise HTTPException(400, "message too long (max 2000 characters)")
    category = (body.category or "general")[:64]
    email = (body.email or "")[:254] if body.email else None
    store = resolve_data_path(fb_cfg.get("store_path"), "feedback.jsonl")
    store.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.time(),
        "category": category,
        "message": message,
        "email": email,
        "app_version": (body.app_version or _VERSION)[:64],
    }
    with store.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    MetricsCollector.get().inc("feedback_submissions")
    return {"status": "ok"}


def _on_stream_of(run_id: str, event: dict[str, Any]) -> bool:
    """Whether a broadcast goes on the stream of run ``run_id``: its own events and those of no
    run, and a STOP only when it stopped this run. Another run's ``done`` would end this one in
    the app."""
    if event.get("type") == "stopped":
        return run_id in (event.get("run_ids") or [])
    return event.get("run_id") in (None, run_id)


async def _sse_stream(run_coro, run_id: str) -> AsyncIterator[str]:
    """What ``run_coro()`` broadcasts as run ``run_id``, and what belongs to no run, as
    server-sent events, until that run's ``done`` or ``error`` or a STOP of it.
    This stream is a listener like any other. It must not hand its queue to the run: a run
    forwards what is on its own queue to every listener, and would read its own events back."""
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
    async with _subscribers_lock:
        _event_subscribers.append(queue)
    try:
        task = asyncio.create_task(run_coro())
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=30.0)
            except asyncio.TimeoutError:
                yield f"data: {json.dumps({'type': 'ping'})}\n\n"
                if task.done():
                    break
                continue
            if not _on_stream_of(run_id, event):
                continue
            yield f"data: {json.dumps(event)}\n\n"
            if event.get("type") in {"done", "error", "stopped"}:
                break
        await task
    finally:
        async with _subscribers_lock:
            if queue in _event_subscribers:
                _event_subscribers.remove(queue)


_EVENTS_PING_SEC = 30.0  # keep-alive interval for the subscribe-only stream


async def _events_stream() -> AsyncIterator[str]:
    """Subscribe-only SSE: broadcasts (fleet, app_event, run_request, say) with no
    run attached, so proactive triggers reach an idle client (Phase 11), and the mode and
    companion events, which no other stream has. Starts with the mode and the last companion
    event."""
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
    async with _subscribers_lock:
        _event_subscribers.append(queue)
        _events_only_subscribers.append(queue)
        # What a new listener has missed. Read here, so that all that comes later is on the queue.
        now = ({"type": "mode", "mode": mode_ctl.current(), "source": "api"},
               companion.feed().snapshot())
    try:
        for event in now:
            yield f"data: {json.dumps(event)}\n\n"
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=_EVENTS_PING_SEC)
            except asyncio.TimeoutError:
                # If _broadcast or _send_events_only evicted us on QueueFull, this queue is now dead
                # (nothing will ever put to it) — end the stream so the client
                # reconnects with a fresh subscription instead of ping-forever.
                if queue not in _event_subscribers:
                    break
                yield f"data: {json.dumps({'type': 'ping'})}\n\n"
                continue
            yield f"data: {json.dumps(event)}\n\n"
    finally:
        async with _subscribers_lock:
            for listed in (_event_subscribers, _events_only_subscribers):
                if queue in listed:
                    listed.remove(queue)


@app.get("/events")
async def events(_auth: None = Depends(require_auth)) -> StreamingResponse:
    return StreamingResponse(_events_stream(), media_type="text/event-stream")


@app.post("/run")
async def run_agent(
    body: RunRequest,
    request: Request,
    _auth: None = Depends(require_auth),
):
    goal = (body.goal or "").strip()
    if not goal:
        raise HTTPException(400, "goal is required")
    streams = body.stream or "text/event-stream" in request.headers.get("accept", "")

    # Before anything that can turn a goal away: "guide mode" is also how to stop a run.
    if new_mode := mode_ctl.parse_command(goal):
        return await _run_mode_command(goal, new_mode, ORIGIN_SOURCE[body.origin], streams)

    session_id = (body.session_id or "").strip() or None
    if session_id and not await asyncio.to_thread(session_store.exists, session_id):
        raise HTTPException(404, "Unknown session")

    # Instant commands have their own limit; over it, the request is a run like any other.
    # Careful for this run only: the runner's policy does not know, and it asks about everything.
    ran = None
    if not body.careful and get_limiter().allow("instant", _client_key(request))[0]:
        ran = await asyncio.to_thread(_try_instant, goal)
    if ran is not None:
        state, instant = ran
        _run_registry.register(state)
        _persist_run(state)
        # A silent command starts no conversation, nor does one that a STOP ended.
        if session_id or not (instant.silent or instant.stopped):
            session_id = await _keep_instant_turn(state, session_id)
        if streams:
            return StreamingResponse(
                _sse_stream(lambda: _broadcast_instant(state, instant, session_id),
                            state.run_id),
                media_type="text/event-stream")
        await _broadcast_instant(state, instant, session_id)
        return _run_response(state.run_id, session_id)

    _check_rate_limit(request, "run")
    _run_gate()

    cfg = load_config()
    if not cfg.has_cloud_llm() and not body.local_only:
        raise HTTPException(
            400,
            "No cloud LLM API key set. Pass local_only=true or configure .env "
            "(see configs/router.yaml).",
        )

    if session_id is None:
        session_id = await asyncio.to_thread(session_store.create_session, goal)

    run_id = uuid.uuid4().hex[:12]
    loop = asyncio.get_running_loop()

    async def run_coro() -> None:
        await _run_agent_task(
            run_id,
            goal,
            careful=body.careful,
            local_only=body.local_only,
            narrate=body.narrate,
            max_steps=body.max_steps,
            event_queue=asyncio.Queue(),
            loop=loop,
            session_id=session_id,
        )

    if streams:
        return StreamingResponse(_sse_stream(run_coro, run_id), media_type="text/event-stream")

    await run_coro()
    return _run_response(run_id, session_id)


def _run_response(run_id: str, session_id: str | None) -> dict[str, Any]:
    """What POST /run answers without streaming, once the run is over."""
    done = _run_registry.get(run_id)
    return {
        "run_id": run_id,
        "session_id": session_id,
        "status": done.status if done else "idle",
        "result": done.result if done else None,
        "error": done.error if done else None,
    }


def main() -> None:
    import uvicorn

    uvicorn.run(
        "sidecar.server:app",
        host=DEFAULT_HOST,
        port=DEFAULT_PORT,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
