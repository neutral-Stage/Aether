"""Live mode (see docs/LIVE.md): ``WS /live``, consent, and what a session is made of.

``LiveSession`` (aether/live/session.py) runs the conversation. This module picks the brain, says
where the user's voice and screen go and asks for consent to it, and connects the session to the
app's socket, agent runs, confirmations and the screen. ``server.py`` hands over what only it can
do through ``configure``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
import wave
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from aether.core.audit_log import AuditLog
from aether.core.config import Config, load_config
from aether.core.metrics import MetricsCollector
from aether.core.paths import data_dir
from aether.core.providers import is_loopback_url
from aether.live.approval import voice_ok
from aether.live.audio import SAMPLE_RATE, wav_to_pcm24k
from aether.live.brain import Brain, Destination
from aether.live.pipeline_brain import PipelineBrain
from aether.live.realtime_brain import RealtimeBrain
from aether.live.session import LiveBusy, LiveDeps, LiveSession, LiveSettings, TaskHandle
from aether.perception import screen
from aether.screen_memory import recorder
from aether.voice.realtime import RealtimeConfig
from aether.voice.stt import STT
from aether.voice.stt_local import LocalSTT
from aether.voice.tts import TTS
from aether.voice.tts_local import LocalTTS

from . import confirmation, questions, talk_api
from .auth import cors_origins, require_auth, ws_auth_ok
from .errors import redact_error_message

log = logging.getLogger(__name__)
router = APIRouter()

TICK_SECONDS = 1.0
SEND_SECONDS = 10.0       # an app that does not read for this long is gone
CLOSE_SECONDS = 5.0       # what a session's own tasks get to finish once it is over
SAY_SECONDS = 60.0        # for one clause
FRAME_MAX_EDGE = 1568     # pixels, of the screenshots the model gets
_KEPT_FRAMES = 3          # screenshot files that may still be about to be read

THIS_MAC = "this Mac"
_GETS = ("voice", "screen", "text")
_SERVICES = {             # where a model client sends to, by host
    "api.openai.com": "OpenAI",
    "api.groq.com": "Groq",
    "api.z.ai": "Z.ai",
    "openrouter.ai": "OpenRouter",
    "api.fireworks.ai": "Fireworks",
    "api.kilo.ai": "Kilo",
    "api.kie.ai": "Kie",
    "generativelanguage.googleapis.com": "Google",
}


# ---- what server.py provides ----------------------------------------------------------------

@dataclass
class _Server:
    start_task: Callable[[str, str], Awaitable[TaskHandle]]
    stop_all: Callable[[], Awaitable[None]]
    clear_stop: Callable[[], None]


_server: _Server | None = None


def configure(*, start_task: Callable[[str, str], Awaitable[TaskHandle]],
              stop_all: Callable[[], Awaitable[None]],
              clear_stop: Callable[[], None]) -> None:
    """``start_task(goal, session_id)`` starts an agent run, or raises LiveBusy. ``stop_all`` is
    the global STOP. ``clear_stop`` lifts it, unless something is still being stopped."""
    global _server
    _server = _Server(start_task, stop_all, clear_stop)


# ---- settings, brain and destinations ----------------------------------------------------------

def live_settings(cfg: Config) -> dict[str, Any]:
    """The ``live:`` block, with the defaults for what an older config.yaml leaves out."""
    live = cfg.get("live") or {}
    return {
        "enabled": bool(live.get("enabled", True)),
        "brain": str(live.get("brain", "auto")),
        "idle_end_seconds": float(live.get("idle_end_seconds", 120)),
        "end_of_speech_ms": int(live.get("end_of_speech_ms", 700)),
        "wake_starts_live": bool(live.get("wake_starts_live", True)),
        "screen": str(live.get("screen", "on_turn")),
        "voice_approval": str(live.get("voice_approval", "most")),
    }


def select_brain(cfg: Config, env: Mapping[str, str]) -> str:
    """"realtime" or "pipeline". Raises ValueError when the one to use cannot run."""
    brain = live_settings(cfg)["brain"]
    has_key = bool((env.get("OPENAI_API_KEY") or "").strip())
    if brain == "auto":
        brain = "realtime" if has_key else "pipeline"
    if brain not in ("realtime", "pipeline"):
        raise ValueError(f"live.brain is {brain!r}. It has to be auto, realtime or pipeline.")
    if brain == "realtime" and not has_key:
        raise ValueError("live.brain is set to realtime, which needs OPENAI_API_KEY in .env.")
    if brain == "pipeline" and cfg.stt == "none":
        raise ValueError("Live cannot hear you while voice.stt is none. Set it to groq, openai "
                         "or local, or add an OpenAI key.")
    return brain


def _model_client(cfg: Config) -> tuple[Any, list[Any]]:
    """The configured model's client, and every backend it may send to."""
    client = talk_api._client(cfg)
    backends = [backend for _, backend in getattr(client, "_clients", ())] or [client]
    if _is_local(backends[0]):
        # Without its cloud failovers: a hiccup of the local model must not send the
        # microphone's words and the screen off this Mac.
        return backends[0], backends[:1]
    return client, backends


def _url(backend: Any) -> str:
    return str(getattr(backend, "_base_url", "") or getattr(backend, "endpoint", "") or "")


def _is_local(backend: Any) -> bool:
    return is_loopback_url(_url(backend))


def _service(backend: Any) -> str:
    if _is_local(backend):
        return THIS_MAC
    host = urlparse(_url(backend)).hostname
    return _SERVICES.get(host, host) if host else "Anthropic"     # whose client has no URL


def destinations(cfg: Config, brain_name: str) -> list[Destination]:
    """Where the user's data goes with this brain: one entry for each service."""
    gets: dict[str, set[str]] = {}
    if brain_name == "realtime":
        gets["OpenAI"] = set(_GETS)
    else:
        speech = {"groq": "Groq", "openai": "OpenAI"}     # others run here
        gets.setdefault(speech.get(cfg.stt, THIS_MAC), set()).add("voice")
        for backend in _model_client(cfg)[1]:
            sees = getattr(backend, "supports_images", True)
            gets.setdefault(_service(backend), set()).update(("text", "screen") if sees else ("text",))
        if cfg.tts != "none":
            gets.setdefault(speech.get(cfg.tts, THIS_MAC), set()).add("text")
    return [Destination(name, tuple(g for g in _GETS if g in got), name == THIS_MAC)
            for name, got in gets.items()]


def summary(dests: list[Destination]) -> str:
    """One line for the app to show."""
    away = [d for d in dests if not d.local]
    if not away:
        return "Stays on this Mac"
    what = "Mic and screen" if any("screen" in d.gets for d in away) else "Mic"
    return f"{what} → {', '.join(d.name for d in away)}"


def _plan(cfg: Config) -> tuple[str, list[Destination]]:
    """The brain to use and where it sends to. Raises ValueError or RuntimeError when Live
    cannot run with this config."""
    name = select_brain(cfg, os.environ)
    return name, destinations(cfg, name)


# ---- consent -----------------------------------------------------------------------------------

def consent_key(dests: list[Destination]) -> str:
    """Names a set of destinations, in whatever order it comes."""
    return "|".join(sorted(f"{d.name}:{','.join(sorted(d.gets))}" for d in dests))


def _consent_path() -> Path:
    return data_dir() / "live_consent.json"


def _accepted() -> set[str]:
    try:
        keys = json.loads(_consent_path().read_text(encoding="utf-8"))["accepted"]
        return {key for key in keys if isinstance(key, str)}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        log.warning("Live consent could not be read, so it will be asked for again: %s", exc)
        return set()


def consented(dests: list[Destination]) -> bool:
    return consent_key(dests) in _accepted()


def _set_consent(dests: list[Destination], accept: bool) -> None:
    keys = _accepted()
    (keys.add if accept else keys.discard)(consent_key(dests))
    path = _consent_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    draft = path.with_suffix(".tmp")
    draft.write_text(json.dumps({"accepted": sorted(keys)}, indent=2), encoding="utf-8")
    draft.replace(path)


# ---- the brains ----------------------------------------------------------------------------------

class _Speech:
    """Speech to text and back for the pipeline brain, with the engines from ``voice:``. Both
    directions block, and are called from several threads."""

    def __init__(self, cfg: Config) -> None:
        self._stt = STT(engine=cfg.stt, model=cfg.stt_model, openai_api_key=cfg.openai_api_key,
                        groq_api_key=cfg.groq_api_key)
        self._tts = TTS(engine=cfg.tts, voice=cfg.tts_voice, model=cfg.tts_model,
                        groq_api_key=cfg.groq_api_key)
        # Models that run in this process take one call at a time.
        self._hearing = threading.Lock()
        self._speaking = threading.Lock()

    @staticmethod
    def check(cfg: Config) -> None:
        """Say what is missing now, rather than fail at every sentence."""
        keys = {"groq": ("GROQ_API_KEY", cfg.groq_api_key),
                "openai": ("OPENAI_API_KEY", cfg.openai_api_key)}
        for role, engine in (("stt", cfg.stt), ("tts", cfg.tts)):
            env, key = keys.get(engine, ("", "none needed"))
            if not key:
                raise ValueError(f"voice.{role} is {engine}, which needs {env} in .env.")
        if cfg.stt == "local" and not LocalSTT().available():
            raise ValueError("Local speech to text is not installed "
                             "(pip install mlx-whisper or pywhispercpp).")
        if cfg.tts == "kokoro" and not LocalTTS().available():
            raise ValueError("Kokoro speech is not installed (pip install kokoro; needs espeak-ng).")

    def transcribe(self, wav: bytes) -> str:
        fd, path = tempfile.mkstemp(suffix=".wav", prefix="aether-live-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(wav)
            if self._stt.engine != "local":
                return self._stt.transcribe_file(path)
            with self._hearing:
                return self._stt.transcribe_file(path)
        finally:
            Path(path).unlink(missing_ok=True)

    def synthesize(self, text: str) -> bytes:
        """PCM16 at 24 kHz."""
        engine = self._tts.engine
        if engine == "none" or not text.strip():
            return b""
        if engine == "macos":
            wav = _say(text)
        elif engine == "kokoro":
            with self._speaking:
                wav = self._tts.synthesize_bytes(text)
        else:
            wav = self._tts.synthesize_bytes(text)
        if not wav:
            return b""
        try:
            return wav_to_pcm24k(wav)
        except (ValueError, EOFError, wave.Error) as exc:
            raise RuntimeError(f"The audio from voice.tts {engine} is not 16-bit WAV: {exc}") from exc


def _say(text: str) -> bytes:
    """A WAV by the Mac's own voice."""
    # Text that starts with a dash would be taken for an option.
    text = f" {text}" if text.startswith("-") else text
    fd, path = tempfile.mkstemp(suffix=".wav", prefix="aether-live-")
    os.close(fd)
    try:
        subprocess.run(["say", "-o", path, f"--data-format=LEI16@{SAMPLE_RATE}", text],  # noqa: S603, S607
                       check=True, capture_output=True, timeout=SAY_SECONDS)
        return Path(path).read_bytes()
    except FileNotFoundError as exc:
        raise RuntimeError("voice.tts macos needs the `say` command, which only macOS has.") from exc
    except subprocess.CalledProcessError as exc:
        said = exc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"The `say` command failed: {said or exc.returncode}") from exc
    finally:
        Path(path).unlink(missing_ok=True)


def _make_brain(cfg: Config, name: str, dests: list[Destination]) -> Brain:
    """Raises ValueError or RuntimeError when something it needs is missing."""
    if name == "realtime":
        config = RealtimeConfig.from_env(
            model=str(cfg.get("voice", "realtime_model", default="") or "") or None,
            voice=str(cfg.get("voice", "realtime_speaker", default="") or "") or None)
        if config is None:
            raise ValueError("OPENAI_API_KEY is not set.")
        return RealtimeBrain(config)
    _Speech.check(cfg)
    speech = _Speech(cfg)
    client, backends = _model_client(cfg)
    return PipelineBrain(
        client=client, model=str(getattr(backends[0], "model", "")),
        transcribe=speech.transcribe, synthesize=speech.synthesize, destinations=dests,
        end_of_speech_ms=live_settings(cfg)["end_of_speech_ms"],
        threshold=float(cfg.get("voice", "vad_energy_threshold", default=0.02)))


class _Frames:
    """Takes a session's screenshots, and leaves none of them behind."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paths: list[str] = []
        self._closed = False

    def capture(self) -> str | None:
        full = screen.try_capture_to_file()
        if not full:
            return None
        png = screen.resized_copy(full, FRAME_MAX_EDGE)
        if png != full:
            Path(full).unlink(missing_ok=True)
        with self._lock:
            self._paths.append(png)
            self._drop(0 if self._closed else _KEPT_FRAMES)
            return None if self._closed else png

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._drop(0)

    def _drop(self, keep: int) -> None:
        while len(self._paths) > keep:
            Path(self._paths.pop(0)).unlink(missing_ok=True)


# ---- a session and its socket ----------------------------------------------------------------------

class _Connection:
    """One app socket, and the session it starts."""

    def __init__(self, websocket: WebSocket, cfg: Config) -> None:
        self._ws = websocket
        self._cfg = cfg
        self._settings = live_settings(cfg)
        self.brain_name: str | None = None
        self.session: LiveSession | None = None
        self.since: float | None = None      # when the session was ready
        self.over = asyncio.Event()          # `live.ended` went out, or the socket closed
        self._ending = False                 # told to end, which may take a moment
        self._reason = ""
        self._begun = False
        self._sending = asyncio.Lock()
        # What the session emitted before the app got `session.ready`. None once it did.
        self._held: list[dict[str, Any]] | None = []
        self._tasks: set[asyncio.Task[None]] = set()
        self._frames = _Frames()
        self._was_hearing = False
        self._turn_at: float | None = None     # end of the speech that waits for a spoken reply

    @property
    def active(self) -> bool:
        return not (self._ending or self.over.is_set() or self.session and self.session.ended)

    async def run(self) -> None:
        """Handle the app's messages until the session is over or the socket closes."""
        try:
            while (message := await self._receive()) is not None:
                try:
                    await self._handle(message)
                except (TypeError, ValueError) as exc:
                    log.warning("Live got a malformed %r message: %s", message.get("type"), exc)
        finally:
            # Finished even if the server gives up on this request.
            closing = asyncio.create_task(self._clean_up())
            _closing.add(closing)
            closing.add_done_callback(_closing.discard)
            await asyncio.shield(closing)

    async def _receive(self) -> dict[str, Any] | None:
        """The next message, or None when there is nothing more to wait for."""
        receiving = asyncio.ensure_future(self._ws.receive_json())
        over = asyncio.ensure_future(self.over.wait())
        try:
            await asyncio.wait({receiving, over}, return_when=asyncio.FIRST_COMPLETED)
            if self.over.is_set():
                return None
            message = receiving.result()
            return message if isinstance(message, dict) else {}
        except (WebSocketDisconnect, RuntimeError):
            return None
        except (ValueError, KeyError) as exc:     # not JSON, or not a text frame
            log.warning("Live got a message it cannot read: %s", exc)
            return {}
        finally:
            for waiter in (receiving, over):
                waiter.cancel()
            await asyncio.wait({receiving, over})
            if not receiving.cancelled():
                receiving.exception()     # seen

    async def _handle(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "start":
            if not self._begun:
                self._begun = True
                self._spawn(self._begin(str(message.get("source") or "menu"),
                                        str(message.get("text") or "")))
            return
        if kind == "end":
            if self._begun:
                await self.end("user")
            return
        session = self.session
        if session is None or self.since is None or not self.active:
            return     # not listening yet, or not any more
        if kind == "input_audio":
            await session.feed_audio(base64.b64decode(message.get("audio") or ""))
        elif kind == "input_text":
            # It returns once the turn is handled, and the microphone must not wait for that.
            self._spawn(session.input_text(str(message.get("text") or "")))
        elif kind == "interrupted":
            await session.interrupted(message.get("item_id") or None,
                                      int(message.get("audio_end_ms") or 0))
        elif kind == "confirm_prompt_done":
            await session.confirm_prompt_done(str(message.get("request_id") or ""))

    async def _begin(self, source: str, text: str) -> None:
        global _active
        if _active and _active.active:
            await self._finish("error", "Live is already on.")
            return
        _active = self
        try:
            await self._start(source, text)
        except Exception as exc:  # noqa: BLE001
            log.warning("Live could not start: %s", exc)
            await self.end("error", str(exc) or type(exc).__name__)

    async def _start(self, source: str, text: str) -> None:
        # In threads: loading a model client or a local voice takes a while.
        name, dests = await asyncio.to_thread(_plan, self._cfg)
        if not self.active:
            return
        if not consented(dests):
            await self._finish("consent")
            return
        brain = await asyncio.to_thread(_make_brain, self._cfg, name, dests)
        if not self.active:
            return
        if _server is None:
            raise RuntimeError("Live is not connected to the sidecar.")
        # A STOP from before this session would silence every reply.
        _server.clear_stop()
        self.brain_name = name
        self.session = session = LiveSession(brain, self._deps(_server), LiveSettings(
            self._settings["idle_end_seconds"], self._settings["screen"],
            self._settings["voice_approval"]))
        confirmation.set_voice_ok_provider(self._voice_ok)
        await session.start(source)
        if session.ended:
            return
        await self._ready(brain, dests)
        self._spawn(self._tick(session), name="live-tick")
        if text:
            await session.input_text(text)

    def _deps(self, server: _Server) -> LiveDeps:
        async def start_task(goal: str, session_id: str) -> TaskHandle:
            if not self.active:
                raise LiveBusy("Live is over.")
            return await server.start_task(goal, session_id)

        return LiveDeps(
            emit=self._emit,
            start_task=start_task, stop_all=server.stop_all, clear_stop=server.clear_stop,
            capture_screen=lambda: asyncio.to_thread(self._frames.capture),
            front_window=lambda: asyncio.to_thread(recorder.probe_front),
            pending_confirmation=confirmation.pending_for,
            resolve_confirmation=lambda rid, ok: confirmation.resolve_confirmation(rid, ok),
            pending_question=questions.pending_for,
            resolve_question=questions.resolve_answer)

    async def _ready(self, brain: Brain, dests: list[Destination]) -> None:
        async with self._sending:
            await self._send({"type": "session.ready", "brain": self.brain_name,
                              "model": brain.model,
                              "sends_to": [d.name for d in dests if not d.local]})
            while self._held:
                await self._send(self._held.pop(0))
            self._held = None
        self.since = time.time()
        MetricsCollector.get().inc("live_sessions")
        self._audit("live_start", f"Live started with the {self.brain_name} brain.")

    async def _tick(self, session: LiveSession) -> None:
        while not self.over.is_set():
            try:
                await asyncio.wait_for(self.over.wait(), TICK_SECONDS)
            except TimeoutError:
                try:
                    await session.tick()
                except Exception:  # noqa: BLE001 - the next one may work
                    log.exception("Live tick failed")

    async def end(self, reason: str, message: str = "") -> None:
        if self.session:
            await self.session.end(reason, message)
        else:
            await self._finish(reason, message)

    async def _finish(self, reason: str, message: str = "") -> None:
        """End before there was a session."""
        if self.over.is_set():
            return
        event = {"type": "live.ended", "reason": reason}
        if message:
            event["message"] = message
        try:
            await self._emit(event)
        except Exception as exc:  # noqa: BLE001 - the app may be gone
            log.debug("live.ended was not delivered: %s", exc)

    def end_soon(self, reason: str) -> None:
        """Nothing gets through from here on, though the end itself is still to come."""
        self._ending = True
        self._spawn(self.end(reason))

    def _voice_ok(self, run_id: str, meta: dict[str, Any]) -> bool | None:
        session = self.session
        if session is None or not self.active or run_id not in session.run_ids:
            return None
        return voice_ok(meta, self._settings["voice_approval"])

    # ---- to the app -----------------------------------------------------------------------------

    async def _emit(self, event: dict[str, Any]) -> None:
        kind = event["type"]
        self._measure(event)
        if kind in ("error", "live.ended") and event.get("message"):
            event = {**event, "message": redact_error_message(event["message"])}
        if self._held is not None and kind not in ("error", "live.ended"):
            self._held.append(event)
            return
        try:
            async with self._sending:
                await self._send(event)
        finally:
            if kind == "live.ended":
                self._reason = event["reason"]
                self.over.set()

    async def _send(self, event: dict[str, Any]) -> None:
        await asyncio.wait_for(self._ws.send_json(event), SEND_SECONDS)

    def _measure(self, event: dict[str, Any]) -> None:
        """Time each reply, from the end of the user's speech to the first audio."""
        kind = event["type"]
        if kind == "live.state" and event["state"] != "speaking":     # which comes just before audio
            answering = event["state"] == "thinking" and self._was_hearing
            self._turn_at = time.perf_counter() if answering else None
            self._was_hearing = event["state"] == "hearing"
        elif kind == "response.output_audio.delta" and self._turn_at is not None:
            MetricsCollector.get().observe("live_first_audio_ms", (time.perf_counter() - self._turn_at) * 1000)
            self._turn_at = None

    def _audit(self, event: str, text: str, **extra: Any) -> None:
        try:
            cfg = self._cfg.get("audit") or {}
            AuditLog.get(path=cfg.get("path"), enabled=bool(cfg.get("enabled", True))).record(
                event, summary=text, extra={"brain": self.brain_name, **extra})
        except Exception:  # noqa: BLE001 - it must not end the conversation
            log.warning("%s was not audited", event, exc_info=True)

    # ---- the end -------------------------------------------------------------------------------

    def _spawn(self, coro: Coroutine[Any, Any, None], *, name: str = "live-work") -> None:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _clean_up(self) -> None:
        global _active
        self.over.set()
        try:
            if self.session:
                await self.session.end("user")     # only the socket closed, if it is not over
        finally:
            if _active is self:
                _active = None
                confirmation.set_voice_ok_provider(None)
            if self.since is not None:
                seconds = time.time() - self.since
                metrics = MetricsCollector.get()
                metrics.inc("live_turns", self.session.turns)
                metrics.observe("live_session_ms", seconds * 1000)
                self._audit("live_end", f"Live ended ({self._reason or 'user'}) after {seconds:.0f} s.",
                            reason=self._reason or "user", duration_s=round(seconds, 1))
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001 - closed already
                pass
            # One of them may be what ended the session, and still be closing the brain.
            if self._tasks:
                await asyncio.wait(set(self._tasks), timeout=CLOSE_SECONDS)
            for task in self._tasks:
                task.cancel()
            self._frames.close()


_active: _Connection | None = None
_closing: set[asyncio.Task[None]] = set()


def end_active(reason: str) -> None:
    """End the session that is on, if any."""
    if _active and _active.active:
        _active.end_soon(reason)


@router.websocket("/live")
async def live_socket(websocket: WebSocket) -> None:
    """One Live session. The messages are in docs/LIVE.md."""
    if not ws_auth_ok(websocket.headers.get("authorization")):
        await websocket.close(code=4401, reason="Unauthorized")
        return
    # CORS does not cover sockets: without this, any web page the user opens could connect.
    origin, allowed = websocket.headers.get("origin"), cors_origins()
    if origin and origin not in allowed and "*" not in allowed:
        await websocket.close(code=4403, reason="Origin not allowed")
        return
    cfg = load_config()
    if not live_settings(cfg)["enabled"]:
        await websocket.close(code=4403, reason="live.enabled is off")
        return
    await websocket.accept()
    await _Connection(websocket, cfg).run()


# ---- HTTP ------------------------------------------------------------------------------------------

@router.get("/live/status")
async def live_status(_auth: None = Depends(require_auth)) -> dict[str, Any]:
    now = _active if _active and _active.active else None
    session = now.session if now else None
    return {"active": session is not None, "brain": now.brain_name if session else None,
            "state": session.state if session else None, "since": now.since if session else None}


async def _current_plan(cfg: Config) -> tuple[str, list[Destination]]:
    try:
        return await asyncio.to_thread(_plan, cfg)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(409, redact_error_message(str(exc))) from exc


@router.get("/live/disclosure")
async def live_disclosure(_auth: None = Depends(require_auth)) -> dict[str, Any]:
    """What a session started now would send, and to whom."""
    cfg = load_config()
    name, dests = await _current_plan(cfg)
    if name == "realtime":
        model = str(cfg.get("voice", "realtime_model", default="") or RealtimeConfig.model)
    else:
        model = str(getattr((await asyncio.to_thread(_model_client, cfg))[1][0], "model", ""))
    return {"brain": name, "model": model,
            "destinations": [{"name": d.name, "gets": list(d.gets), "local": d.local}
                             for d in dests],
            "consented": consented(dests), "summary": summary(dests)}


class ConsentRequest(BaseModel):
    accept: bool


@router.post("/live/consent")
async def live_consent(body: ConsentRequest, _auth: None = Depends(require_auth)) -> dict[str, Any]:
    """The user's answer to the disclosure, for the destinations it lists now."""
    _name, dests = await _current_plan(load_config())
    _set_consent(dests, body.accept)
    return {"consented": body.accept}


@router.get("/config/live")
async def live_config() -> dict[str, Any]:
    return live_settings(load_config())
