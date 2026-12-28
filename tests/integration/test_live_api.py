"""WS /live and its HTTP endpoints, with a fake brain in place of the real ones."""
from __future__ import annotations

import asyncio
import base64
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from starlette.websockets import WebSocketDisconnect

from aether.core import stop as stop_ctl
from aether.core.config import Config
from aether.core.llm import LLMResponse
from aether.core.metrics import MetricsCollector
from aether.core.policy import Policy, PolicyConfig
from aether.live.audio import pcm_to_wav
from aether.live.brain import Turn
from aether.live.session import LiveBusy, TaskHandle
from aether.screen_memory.privacy import WindowState
from aether.tools.registry import AgentContext
from sidecar import confirmation, live_api, live_frames, live_speech, questions, server, session_store
from sidecar.instant_api import InstantRunner

from tests.unit.test_instant_runner import FakeAudit, FakeRegistry
from tests.unit.test_live_session import FakeBrain

MAKE_BRAIN = live_api._make_brain     # the real one
DRAFT = {"impact": "write"}
MONEY = {"impact": "destructive", "money": True}


class World:
    """The app's side of Live, and everything the sidecar would do for it."""

    def __init__(self, client, monkeypatch, tmp_path) -> None:
        self.client = client
        self.log: list[tuple] = []
        self.audit: list[tuple[str, dict]] = []
        self.brains: list[FakeBrain] = []
        self.busy = False
        self.cfg = Config(raw={"live": {"brain": "realtime"}, "voice": {}})
        self.handles: list[TaskHandle] = []
        monkeypatch.setenv("AETHER_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("OPENAI_API_KEY", "test")
        monkeypatch.setattr(live_api, "load_config", lambda: self.cfg)
        monkeypatch.setattr(live_api, "_make_brain", self._make_brain)
        monkeypatch.setattr(live_api, "TICK_SECONDS", 0.02)
        monkeypatch.setattr(live_api, "AuditLog", self)
        monkeypatch.setattr(live_frames.screen, "try_capture_to_file", lambda: None)
        monkeypatch.setattr(live_api.recorder, "probe_front",
                            lambda: WindowState("Notes", "com.apple.Notes", "Trip"))
        monkeypatch.setattr(live_api, "_server", None)
        live_api.configure(start_task=self._start_task, stop_all=self._stop_all,
                           clear_stop=lambda: self.log.append(("clear_stop",)))

    def _make_brain(self, _cfg, _name, _dests) -> FakeBrain:
        self.brains.append(FakeBrain(self.log))
        return self.brains[-1]

    async def _start_task(self, goal: str, session_id: str) -> TaskHandle:
        if self.busy:
            raise LiveBusy("cap reached")
        self.log.append(("start_task", goal, session_id))
        self.handles.append(TaskHandle(f"run-{len(self.handles) + 1}",
                                       asyncio.get_running_loop().create_future()))
        return self.handles[-1]

    async def _stop_all(self) -> None:
        self.log.append(("stop_all",))

    # AuditLog
    def get(self, **_kwargs) -> World:
        return self

    def record(self, event: str, *, summary: str, extra: dict) -> None:
        self.audit.append((event, extra))

    # what a test does
    def calls(self, name: str) -> list[tuple]:
        return [entry[1:] for entry in self.log if entry[0] == name]

    def status(self) -> dict:
        return self.client.get("/live/status").json()

    def run(self, fn, *args):
        """Call a coroutine function on the sidecar's event loop."""
        return self.client.portal.call(fn, *args)

    def consent(self) -> None:
        assert self.client.post("/live/consent", json={"accept": True}).json() == {"consented": True}

    def connect(self, **kwargs):
        return self.client.websocket_connect("/live", **kwargs)

    def start(self, ws, **extra) -> dict:
        """Start the session, up to the first state."""
        ws.send_json({"type": "start", "source": "menu", **extra})
        ready = ws.receive_json()
        assert ready["type"] == "session.ready", ready
        assert ws.receive_json() == {"type": "live.state", "state": "listening"}
        return ready

    def tasks(self) -> set[str]:
        async def names() -> set[str]:
            return {task.get_name() for task in asyncio.all_tasks()}
        return self.run(names)


def until(condition, seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it did not happen"
        time.sleep(0.01)


@pytest.fixture
def world(sidecar_client, monkeypatch, tmp_path) -> World:
    return World(sidecar_client, monkeypatch, tmp_path)


# ---- starting ------------------------------------------------------------------------------

def test_start_without_consent_ends_with_reason_consent(world) -> None:
    with world.connect() as ws:
        ws.send_json({"type": "start", "source": "menu"})
        assert ws.receive_json() == {"type": "live.ended", "reason": "consent"}
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert not world.brains and not world.audit and not world.status()["active"]
    assert "live_sessions" not in MetricsCollector.get().snapshot()["counters"]


def test_consent_then_start_gets_session_ready_and_listening(world) -> None:
    shown = world.client.get("/live/disclosure").json()
    assert shown == {
        "brain": "realtime", "model": "gpt-realtime",
        "destinations": [{"name": "OpenAI", "gets": ["voice", "screen", "text"], "local": False}],
        "consented": False, "summary": "Mic and screen → OpenAI",
        "key": "OpenAI:screen,text,voice"}
    world.consent()
    assert world.client.get("/live/disclosure").json()["consented"] is True
    with world.connect() as ws:
        assert world.start(ws) == {"type": "session.ready", "brain": "realtime", "model": "fake-1",
                                   "sends_to": ["OpenAI"]}
        status = world.status()
        assert status["active"] and status["brain"] == "realtime"
        assert status["state"] == "listening" and abs(status["since"] - time.time()) < 5
        assert world.calls("clear_stop") == [()]     # a STOP from before must not mute Live


def test_consent_can_be_taken_back(world) -> None:
    world.consent()
    assert world.client.post("/live/consent", json={"accept": False}).json() == {"consented": False}
    assert world.client.get("/live/disclosure").json()["consented"] is False


def test_consent_names_the_destinations_that_were_shown(world) -> None:
    key = world.client.get("/live/disclosure").json()["key"]
    # Another brain since then sends to other services.
    stale = world.client.post("/live/consent", json={"accept": True, "key": "Groq:voice"})
    assert stale.status_code == 409 and "changed" in stale.text
    assert world.client.get("/live/disclosure").json()["consented"] is False
    assert not live_api._consent_path().exists()
    good = world.client.post("/live/consent", json={"accept": True, "key": key})
    assert good.status_code == 200 and good.json() == {"consented": True}
    assert world.client.get("/live/disclosure").json()["consented"] is True
    # Nor can a stale one take back what is there now. (Without a key: see `world.consent`.)
    assert world.client.post("/live/consent",
                             json={"accept": False, "key": "Groq:voice"}).status_code == 409
    assert world.client.get("/live/disclosure").json()["consented"] is True


def test_voice_answer_seconds_comes_from_the_config(world) -> None:
    world.cfg.raw["live"]["voice_answer_seconds"] = 12
    assert world.client.get("/config/live").json()["voice_answer_seconds"] == 12
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        assert live_api._active.session.settings.voice_answer_seconds == 12


def test_start_text_is_the_first_turn(world) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws, text="open my Downloads")
        until(lambda: world.calls("respond"))
        assert world.calls("user_text") == [("open my Downloads",)]


def test_brain_that_cannot_be_chosen_ends_with_an_error(world, monkeypatch) -> None:
    monkeypatch.delenv("OPENAI_API_KEY")
    assert world.client.get("/live/disclosure").status_code == 409
    with world.connect() as ws:
        ws.send_json({"type": "start"})
        ended = ws.receive_json()
        assert (ended["type"], ended["reason"]) == ("live.ended", "error")
        assert "OPENAI_API_KEY" in ended["message"]
    assert not world.status()["active"]


@pytest.mark.parametrize("broken", ["build", "start"])
def test_brain_that_does_not_start_ends_with_an_error(world, monkeypatch, broken) -> None:
    def make(_cfg, _name, _dests) -> FakeBrain:
        if broken == "build":
            raise RuntimeError("start broke")
        brain = FakeBrain(world.log)
        brain.fail = "start"
        return brain
    monkeypatch.setattr(live_api, "_make_brain", make)
    world.consent()
    with world.connect() as ws:
        ws.send_json({"type": "start"})
        events = [ws.receive_json()]
        while events[-1]["type"] != "live.ended":
            events.append(ws.receive_json())
        assert events[-1]["reason"] == "error" and "start broke" in events[-1]["message"]
        assert {e["type"] for e in events} <= {"error", "live.ended"}
    until(lambda: live_api._active is None)
    assert not world.audit and confirmation._voice_ok_provider is None


def test_second_session_is_refused_while_one_is_active(world) -> None:
    world.consent()
    with world.connect() as first:
        world.start(first)
        with world.connect() as second:
            second.send_json({"type": "start"})
            assert second.receive_json() == {
                "type": "live.ended", "reason": "error", "message": "Live is already on."}
        assert world.status()["active"] and len(world.brains) == 1
        first.send_json({"type": "end"})
        assert first.receive_json()["type"] == "live.ended"
        # At once, though the first socket is still open.
        with world.connect() as third:
            world.start(third)


def test_ws_requires_auth_when_token_set(world, monkeypatch) -> None:
    monkeypatch.setenv("AETHER_SIDECAR_TOKEN", "secret")
    with pytest.raises(WebSocketDisconnect) as refused, world.connect():
        pass
    assert refused.value.code == 4401
    for call in (lambda **kw: world.client.post("/live/consent", json={"accept": True}, **kw),
                 lambda **kw: world.client.get("/live/disclosure", **kw),
                 lambda **kw: world.client.get("/live/status", **kw)):
        assert call().status_code == 401
        assert call(headers={"Authorization": "Bearer secret"}).status_code == 200
    with world.connect(headers={"Authorization": "Bearer secret"}) as ws:
        world.start(ws)


def test_live_disabled_closes_with_4403(world) -> None:
    world.cfg.raw["live"]["enabled"] = False
    with pytest.raises(WebSocketDisconnect) as refused, world.connect():
        pass
    assert refused.value.code == 4403
    assert world.client.get("/config/live").json()["enabled"] is False


def test_a_web_page_cannot_connect(world) -> None:
    with pytest.raises(WebSocketDisconnect) as refused, \
            world.connect(headers={"Origin": "https://evil.example"}):
        pass
    assert refused.value.code == 4403
    with world.connect(headers={"Origin": "http://localhost:8765"}) as ws:
        ws.send_json({"type": "start"})
        assert ws.receive_json()["reason"] == "consent"


def test_config_live_returns_the_settings(world) -> None:
    world.cfg = Config(raw={"live": {"brain": "pipeline", "idle_end_seconds": 5}})
    assert world.client.get("/config/live").json() == {
        "enabled": True, "brain": "pipeline", "idle_end_seconds": 5, "end_of_speech_ms": 700,
        "wake_starts_live": True, "screen": "on_turn", "voice_approval": "most",
        "voice_answer_seconds": 30}


def test_secrets_in_errors_do_not_reach_the_app(world) -> None:
    key = "sk-" + "a1" * 15
    world.consent()
    with world.connect() as ws:
        world.start(ws)

        async def refuse(_text: str, *, spoken: bool) -> None:
            raise RuntimeError(f"bad key {key}")
        world.brains[0].user_text = refuse
        ws.send_json({"type": "input_text", "text": "hello"})
        error = ws.receive_json()
        assert error["type"] == "error" and "bad key [REDACTED]" in error["message"]
        world.run(world.brains[0].sink.on_error, f"refused: {key}")
        for kind in ("error", "live.ended"):
            event = ws.receive_json()
            assert event["type"] == kind and event["message"] == "refused: [REDACTED]"


# ---- while it is on ---------------------------------------------------------------------------

def test_input_audio_reaches_brain(world) -> None:
    world.consent()
    audio = {"type": "input_audio", "audio": base64.b64encode(b"\1\2" * 10).decode()}
    with world.connect() as ws:
        ws.send_json({"type": "input_text", "text": "too early"})
        ws.send_json(audio)
        world.start(ws)
        ws.send_json({"type": "input_audio", "audio": "abcde"})     # no harm done
        ws.send_text("not json")
        ws.send_json([1])
        ws.send_json(audio)
        until(lambda: world.calls("feed_audio"))
        assert world.calls("feed_audio") == [(b"\1\2" * 10,)] and not world.calls("user_text")


def test_audio_before_the_session_has_started_is_dropped(world, monkeypatch) -> None:
    gate = asyncio.Event()

    async def slow_start(self, sink) -> None:
        self.sink = sink
        self.log.append(("starting",))
        await gate.wait()
    monkeypatch.setattr(FakeBrain, "start", slow_start)
    world.consent()
    with world.connect() as ws:
        ws.send_json({"type": "start"})
        until(lambda: world.calls("starting"))
        ws.send_json({"type": "input_audio", "audio": base64.b64encode(b"\1\2").decode()})
        ws.send_json({"type": "input_text", "text": "hello"})
        time.sleep(0.05)

        async def go() -> None:
            gate.set()
        world.run(go)
        assert ws.receive_json()["type"] == "session.ready"
        ws.send_json({"type": "input_audio", "audio": base64.b64encode(b"\3\4").decode()})
        until(lambda: world.calls("feed_audio"))
        assert world.calls("feed_audio") == [(b"\3\4",)] and not world.calls("user_text")


def test_text_interrupts_and_prompts_reach_the_session(world) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        ws.send_json({"type": "input_text", "text": "hello"})
        until(lambda: world.calls("respond"))
        world.run(world.brains[0].sink.on_audio, b"\0\0" * 100, "item-1")
        world.run(world.brains[0].sink.on_reply_done)
        ws.send_json({"type": "interrupted", "item_id": "item-1", "audio_end_ms": 40})
        until(lambda: world.calls("interrupt"))
        assert world.calls("interrupt") == [("item-1", 40)]
        ws.send_json({"type": "confirm_prompt_done", "request_id": "c1"})
        until(lambda: live_api._active.session.confirms.prompts_done.keys() == {"c1"})


def test_do_task_runs_through_run_gate(world) -> None:
    world.busy = True
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        output = world.run(world.brains[0].sink.on_tool_call, "do_task", {"goal": "open Notes"})
        assert "busy" in output and not world.handles
        world.busy = False
        output = world.run(world.brains[0].sink.on_tool_call, "do_task", {"goal": "open Notes"})
        assert "started" in output
        assert world.calls("start_task") == [("open Notes", live_api._active.session.session_id)]


# ---- instant commands --------------------------------------------------------------------------

@pytest.fixture
def instant_tools(use_instant_runner) -> FakeRegistry:  # noqa: ANN001
    """The runner on fake tools, with Safari in front."""
    tools = FakeRegistry()
    use_instant_runner(InstantRunner(
        registry=tools, policy=Policy(PolicyConfig()), ctx=AgentContext(), audit=FakeAudit(),
        metrics=MetricsCollector.get(), front_bundle=lambda: "com.apple.Safari",
        front_app=lambda: "Safari", pointer=lambda: (1, 2), busy=lambda: False,
        clear_stop=stop_ctl.reset))
    return tools


def test_a_live_turn_runs_an_instant_command(world, instant_tools) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        ws.send_json({"type": "input_text", "text": "scroll down"})
        assert ws.receive_json() == {
            "type": "live.state", "state": "listening", "detail": "Scrolled down"}
        assert [name for name, _, _ in instant_tools.calls] == ["scroll"]
        until(lambda: world.calls("add_context"))
        assert world.calls("add_context") == [
            ("The user said: scroll down. Done without you: Scrolled down.", False)]
        assert not world.calls("respond") and not world.handles


@pytest.mark.parametrize("text", ["click", "press return", "type hello", "what app is this",
                                  "volume 30", "press control c", "undo?"])
def test_what_is_not_instant_in_live_goes_to_the_brain(world, instant_tools, text) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        ws.send_json({"type": "input_text", "text": text})
        until(lambda: world.calls("respond"))
        assert instant_tools.calls == [] and not world.calls("add_context")


def test_do_task_runs_an_instant_command_without_a_task(world, instant_tools) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        do_task = world.brains[0].sink.on_tool_call
        assert world.run(do_task, "do_task", {"goal": "next tab"}) == "Done: Switched to the next tab."
        instant_tools.on_dispatch = lambda: stop_ctl.trigger("test")
        assert world.run(do_task, "do_task", {"goal": "scroll down 3 pages"}) == "Stopped."
        assert not world.handles and len(instant_tools.calls) == 2


def test_a_command_that_fails_part_way_is_not_done_again(world, instant_tools) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        instant_tools.results = ["ok", "ERROR no"]
        world.run(world.brains[0].user_text, "scroll down 3 pages")
        assert ws.receive_json()["detail"] == "Scrolled down 1 page of 3"
        until(lambda: world.calls("add_context"))
        assert world.calls("add_context") == [(
            "The user said: scroll down 3 pages. Done without you: Scrolled down 1 page of 3. "
            "The rest did not run. Do not do it again unless asked.", False)]
        instant_tools.results = ["ok", "ERROR no"]
        assert world.run(world.brains[0].sink.on_tool_call, "do_task",
                         {"goal": "scroll down 3 pages"}) == (
            "Done: Scrolled down 1 page of 3. The rest did not run. "
            "Do not do it again unless asked.")
        assert not world.calls("respond") and not world.handles
        assert len(instant_tools.calls) == 4


def test_a_command_that_breaks_after_acting_is_not_done_again(
        world, instant_tools, monkeypatch) -> None:
    def broken(_self, event: str, **_kw) -> None:
        if event == "action":
            raise OSError("disk full")
    monkeypatch.setattr(FakeAudit, "record", broken)
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        world.run(world.brains[0].user_text, "scroll down")
        assert len(instant_tools.calls) == 1 and not world.calls("respond")


def test_no_instant_command_once_live_is_over(world, instant_tools) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        instant = live_api._active.session.deps.instant
        assert world.run(instant, "scroll down") == "Scrolled down"
        ws.send_json({"type": "end"})
        assert ws.receive_json()["type"] == "live.ended"
        assert world.run(instant, "scroll down") is None
    assert len(instant_tools.calls) == 1


async def ask(run_id: str, meta: dict) -> dict:
    """The confirm_request event for this confirmation, which stays unanswered."""
    sent: list[dict] = []

    async def send(event: dict) -> None:
        sent.append(event)
    await confirmation.request_confirmation("Do it", run_id=run_id, meta=meta, broadcaster=send,
                                            timeout_sec=0.01)
    return sent[0]


def test_confirm_request_for_live_run_carries_voice_ok(world) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        world.run(world.brains[0].sink.on_tool_call, "do_task", {"goal": "mail Sam"})
        assert world.run(ask, "run-1", DRAFT)["voice_ok"] is True
        assert world.run(ask, "run-1", {"impact": "destructive"})["voice_ok"] is True
        assert world.run(ask, "run-1", MONEY)["voice_ok"] is False
        assert "voice_ok" not in world.run(ask, "someone-elses", DRAFT)
        ws.send_json({"type": "end"})
        while ws.receive_json()["type"] != "live.ended":
            pass
        assert "voice_ok" not in world.run(ask, "run-1", DRAFT)
    until(lambda: confirmation._voice_ok_provider is None)


def test_voice_approval_level_comes_from_the_config(world) -> None:
    world.cfg.raw["live"]["voice_approval"] = "safe"
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        world.run(world.brains[0].sink.on_tool_call, "do_task", {"goal": "mail Sam"})
        assert world.run(ask, "run-1", {"impact": "destructive"})["voice_ok"] is False
        assert world.run(ask, "run-1", DRAFT)["voice_ok"] is True


@pytest.mark.parametrize("said, approved", [("yes", True), ("no", False)])
def test_spoken_answer_resolves_the_real_confirmation(world, said, approved) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        sink = world.brains[0].sink
        world.run(sink.on_tool_call, "do_task", {"goal": "mail Sam"})
        asked: list[dict] = []

        async def send(event: dict) -> None:
            asked.append(event)

        async def confirm() -> asyncio.Task:
            return asyncio.create_task(confirmation.request_confirmation(
                "Send it", run_id="run-1", meta=DRAFT, broadcaster=send))
        answer = world.run(confirm)
        until(lambda: asked)
        ws.send_json({"type": "confirm_prompt_done", "request_id": asked[0]["request_id"]})
        until(lambda: live_api._active.session.confirms.prompts_done)
        world.run(sink.on_speech_start)
        world.run(sink.on_turn, Turn(said))
        until(answer.done)
        assert answer.result() is approved


def test_spoken_question_is_answered_with_the_local_setup(world, monkeypatch) -> None:
    """The real pipeline brain, from microphone audio to reply audio. Only the engines are fake."""
    class LocalModel:
        model = "qwen"
        _base_url = "http://localhost:11434/v1"

        def step(self, _system, messages, _tools, *, abort_event=None) -> LLMResponse:
            world.log.append(("asked", messages[0]["content"], abort_event.is_set()))
            return LLMResponse("It is noon.", [], [{"type": "text", "text": "It is noon."}], "end_turn")
    monkeypatch.setattr(live_api, "_make_brain", MAKE_BRAIN)
    monkeypatch.setattr(live_api.talk_api, "_client", lambda _cfg: LocalModel())
    monkeypatch.setattr(live_speech.LocalSTT, "available", lambda _self: True)
    monkeypatch.setattr(live_speech.STT, "transcribe_file", lambda _self, _path: "what time is it")
    monkeypatch.setattr(live_speech, "_say", lambda _text: pcm_to_wav(b"\1\0" * 240, 24_000))
    world.cfg = Config(raw={"live": {"brain": "pipeline"}, "voice": {"stt": "local", "tts": "macos"}})
    world.consent()
    loud, quiet = b"\0\x40" * 12_000, b"\0\0" * 24_000
    with world.connect() as ws:
        ready = world.start(ws)
        assert (ready["brain"], ready["model"], ready["sends_to"]) == ("pipeline", "qwen", [])
        for audio in (loud, quiet):
            ws.send_json({"type": "input_audio", "audio": base64.b64encode(audio).decode()})
        events = [ws.receive_json()]
        while events[-1] != {"type": "live.state", "state": "listening"}:
            events.append(ws.receive_json())
    assert [e["state"] for e in events if e["type"] == "live.state"] == [
        "hearing", "thinking", "speaking", "listening"]
    assert [(e["role"], e["text"]) for e in events if e["type"] == "live.transcript"] == [
        ("user", "what time is it"), ("assistant", "It is noon.")]
    [reply] = [e for e in events if e["type"] == "response.output_audio.delta"]
    assert base64.b64decode(reply["delta"]) == b"\1\0" * 240
    assert world.calls("asked") == [("what time is it", False)]


# ---- the end --------------------------------------------------------------------------------------

def test_end_message_ends_session_and_status_goes_inactive(world) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        ws.send_json({"type": "end"})
        assert ws.receive_json() == {"type": "live.ended", "reason": "user"}
        assert world.status() == {"active": False, "brain": None, "state": None, "since": None}
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert world.calls("close") == [()]


@pytest.mark.parametrize("starting", [False, True])
def test_socket_close_ends_session_and_stops_idle_loop(world, monkeypatch, starting) -> None:
    async def never(self, sink) -> None:
        self.log.append(("starting",))
        await asyncio.Event().wait()
    if starting:
        monkeypatch.setattr(FakeBrain, "start", never)
        monkeypatch.setattr(live_api, "CLOSE_SECONDS", 0.05)
    world.consent()
    with world.connect() as ws:
        if starting:
            ws.send_json({"type": "start"})
            until(lambda: world.calls("starting"))
        else:
            world.start(ws)
            assert "live-tick" in world.tasks()
            world.run(world.brains[0].sink.on_tool_call, "do_task", {"goal": "mail Sam"})
    until(lambda: not world.tasks() & {"live-tick", "live-work"})
    assert not world.status()["active"] and world.calls("close") == [()]
    assert confirmation._voice_ok_provider is None and live_api._active is None
    if not starting:     # its task goes on
        assert not world.handles[0].done.done() and not world.calls("stop_all")


def test_idle_session_ends_by_itself(world) -> None:
    world.cfg.raw["live"]["idle_end_seconds"] = 0.05
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        assert ws.receive_json() == {"type": "live.ended", "reason": "idle"}
    until(lambda: "live-tick" not in world.tasks())
    assert world.audit[-1][1]["reason"] == "idle"


def test_failing_tick_does_not_stop_the_idle_loop(world, monkeypatch) -> None:
    ticks = []

    async def tick(self) -> None:
        ticks.append(1)
        raise RuntimeError("tick broke")
    monkeypatch.setattr(live_api.LiveSession, "tick", tick)
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        until(lambda: len(ticks) > 2)
        assert world.status()["active"]


def test_stop_button_ends_live(world) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        assert world.client.post("/stop").json()["status"] == "stopped"
        assert ws.receive_json() == {"type": "live.ended", "reason": "stop"}
        assert not world.status()["active"]


def slow_listener(monkeypatch, seconds: float) -> list[float]:
    """Something that takes a while to stop, as the fleet's processes do. When it was told."""
    told: list[float] = []

    def listener() -> None:
        told.append(time.monotonic())
        time.sleep(seconds)
    monkeypatch.setattr(stop_ctl, "_listeners", [listener])
    return told


def test_stop_button_ends_live_before_it_waits_for_anything(world, monkeypatch) -> None:
    told = slow_listener(monkeypatch, 1.0)
    world.consent()
    with world.connect() as ws, ThreadPoolExecutor(1) as pool:
        world.start(ws)
        sink = world.brains[0].sink
        stopping = pool.submit(world.client.post, "/stop")
        until(lambda: told)
        until(lambda: not world.status()["active"], 0.5)
        assert ws.receive_json() == {"type": "live.ended", "reason": "stop"}
        world.run(sink.on_tool_call, "do_task", {"goal": "mail Sam"})
        assert not world.calls("start_task") and stop_ctl.is_set()
        assert not stopping.done()     # all that while the listener was still at it
        assert stopping.result().status_code == 200


def test_nothing_gets_through_once_live_is_told_to_end(world) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        connection, sink = live_api._active, world.brains[0].sink

        async def stop_and_go_on() -> None:
            live_api.end_active("stop")
            # Before anything else on the loop had its turn.
            await connection._handle({"type": "input_audio", "audio": "AAAA"})
            await sink.on_tool_call("do_task", {"goal": "mail Sam"})
        world.run(stop_and_go_on)
        assert not world.calls("feed_audio") and not world.calls("start_task")


def test_live_ends_even_when_the_stop_fails(world, monkeypatch) -> None:
    async def broken(*_args) -> list[str]:
        raise RuntimeError("fleet broke")
    monkeypatch.setattr(server, "_stop_everything", broken)
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        with pytest.raises(RuntimeError, match="fleet broke"):
            world.client.post("/stop")
        until(lambda: not world.status()["active"])
        assert ws.receive_json() == {"type": "live.ended", "reason": "stop"}


def test_audit_records_live_start_and_end(world) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        ws.send_json({"type": "input_text", "text": "my secret words"})
        until(lambda: world.calls("respond"))
        ws.send_json({"type": "end"})
        while ws.receive_json()["type"] != "live.ended":
            pass
    until(lambda: len(world.audit) == 2)
    (start, about), (end, how) = world.audit
    assert (start, about) == ("live_start", {"brain": "realtime"})
    assert end == "live_end" and how["brain"] == "realtime" and how["reason"] == "user"
    assert 0 <= how.pop("duration_s") < 5 and set(how) == {"brain", "reason"}


def test_metrics_count_sessions_and_turns(world) -> None:
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        sink = world.brains[0].sink

        async def turn(text: str, *, audio: bool) -> None:
            await sink.on_speech_start()
            await asyncio.sleep(0.02)
            await sink.on_transcript("user", text, True)
            await sink.on_turn(Turn(text))
            await sink.on_transcript("assistant", "sure", True)
            if audio:
                await sink.on_audio(b"\0\0", text)
                await sink.on_audio(b"\0\0", text)
            await sink.on_reply_done()
        world.run(lambda: turn("one", audio=True))
        world.run(lambda: turn("two", audio=False))
        world.run(lambda: turn(" ", audio=False))     # noise
        ws.send_json({"type": "input_text", "text": "three"})
        until(lambda: len(world.calls("respond")) == 3)
        world.run(sink.on_reply_done)
        # Speaking up by itself, long after the last turn, is no answer to it.
        world.run(lambda: sink.on_tool_call("do_task", {"goal": "mail Sam"}))

        async def finish() -> None:
            world.handles[0].done.set_result("ok")
        world.run(finish)
        until(lambda: world.calls("add_context"))
        world.run(lambda: sink.on_audio(b"\0\0", "three"))
        ws.send_json({"type": "end"})
        while ws.receive_json()["type"] != "live.ended":
            pass
    until(lambda: "live_session_ms" in MetricsCollector.get().snapshot()["histograms"])
    snapshot = MetricsCollector.get().snapshot()
    assert snapshot["counters"]["live_sessions"] == 1 and snapshot["counters"]["live_turns"] == 3
    assert snapshot["histograms"]["live_session_ms"]["count"] == 1
    assert snapshot["histograms"]["live_first_audio_ms"]["count"] == 1


# ---- what server.py does for Live ---------------------------------------------------------------------

@pytest.fixture
def runs(monkeypatch):
    """The run registry, empty, and an agent that does what the test says."""
    registry = server._RunRegistry()
    monkeypatch.setattr(server, "_run_registry", registry)
    monkeypatch.setattr(server, "_unfinished_runs", set())
    monkeypatch.setattr(server, "_clear_stop_when_finished", False)
    monkeypatch.setattr(server, "_persist_run", lambda _state: None)
    monkeypatch.setattr(server, "_max_concurrent_runs", lambda: 1)
    monkeypatch.setattr(server, "STOP_FINISH_SECONDS", 0.1)
    stop_ctl.reset()
    return registry


def agent_that(monkeypatch, work) -> list:
    """Replace the agent's run with ``work(goal)``. Returns the arguments of each run."""
    calls: list = []

    async def run_async(self, goal, **kwargs):
        calls.append((goal, kwargs))
        if kwargs["reset_stop"]:
            stop_ctl.reset()
        return await work(goal)
    monkeypatch.setattr(server.Agent, "run_async", run_async)
    return calls


async def begun(calls: list) -> None:
    """Wait until the agent runs, which takes a while: it is a real one up to there."""
    while not calls:
        await asyncio.sleep(0.005)


def test_live_tasks_share_one_conversation(monkeypatch, runs) -> None:
    async def work(goal: str) -> str:
        if goal == "break":
            raise RuntimeError("no such app")
        return f"did {goal}"
    calls = agent_that(monkeypatch, work)

    async def scenario() -> None:
        first = await server._start_live_task("one", "live-abc")
        assert first.run_id.startswith("live-") and len(first.run_id) == 13
        assert [r.run_id for r in runs.active()] == [first.run_id]
        # The place is taken before the run has done anything.
        with pytest.raises(LiveBusy):
            await server._start_live_task("two", "live-abc")
        assert await first.done == "did one"
        second = await server._start_live_task("two", "live-abc")
        assert await second.done == "did two"
        assert calls[1][1]["history"] == [{"role": "user", "content": "one"},
                                          {"role": "assistant", "content": "did one"}]
        assert await (await server._start_live_task("break", "live-abc")).done \
            == "It failed: no such app"
        assert not runs.active() and not server._unfinished_runs
    asyncio.run(scenario())
    assert len(session_store.get_session("live-abc")["turns"]) == 3


def test_live_task_that_cannot_even_begin_frees_its_place(monkeypatch, runs) -> None:
    def broken(*_args, **_kwargs):
        raise RuntimeError("bad config")
    monkeypatch.setattr(server, "Agent", broken)

    async def scenario() -> None:
        handle = await server._start_live_task("one", "live-abc")
        assert await handle.done == "It failed: bad config"
        assert not runs.active() and not server._unfinished_runs
    asyncio.run(scenario())


def test_stop_for_live_stops_and_the_flag_is_lifted_after_it(monkeypatch, runs) -> None:
    async def work(_goal: str) -> str:
        while not stop_ctl.is_set():
            await asyncio.sleep(0.005)
        return "Stopped"
    calls = agent_that(monkeypatch, work)

    async def scenario() -> None:
        handle = await server._start_live_task("one", "live-abc")
        await begun(calls)
        await server._stop_for_live()
        assert not server._unfinished_runs and stop_ctl.is_set()
        assert runs.get(handle.run_id).finished_at
        server._clear_stop()
        assert not stop_ctl.is_set()
        await handle.done
    asyncio.run(scenario())


def test_slow_run_keeps_the_flag_until_it_is_over(monkeypatch, runs) -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        async def work(_goal: str) -> str:
            await release.wait()
            assert stop_ctl.is_set()     # it still has to see the STOP
            return "Stopped"
        calls = agent_that(monkeypatch, work)
        handle = await server._start_live_task("one", "live-abc")
        await begun(calls)
        began = time.monotonic()
        await server._stop_for_live()
        assert time.monotonic() - began < 2 and not runs.active()
        server._clear_stop()
        assert stop_ctl.is_set()
        release.set()
        assert not (await handle.done).startswith("It failed")
        assert not stop_ctl.is_set()
    asyncio.run(scenario())


def test_stop_does_not_wait_for_a_slow_fleet(monkeypatch, runs) -> None:
    monkeypatch.setattr(server, "STOP_TRIGGER_SECONDS", 0.05)
    slow_listener(monkeypatch, 0.5)

    async def scenario() -> float:
        began = time.monotonic()
        await server._stop_for_live()
        return time.monotonic() - began
    assert asyncio.run(scenario()) < 0.4


def test_stop_needs_no_free_thread(monkeypatch, runs) -> None:
    """The threads may all be busy with the very work that is to be stopped."""
    told = slow_listener(monkeypatch, 0)
    runs.register(server.RunState("a", "one"))

    async def scenario() -> None:
        release = threading.Event()
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(1))
        busy = asyncio.ensure_future(asyncio.to_thread(release.wait))
        try:
            stopping = asyncio.create_task(server._stop_everything("live"))
            await asyncio.sleep(0)     # no more than its first step
            assert stop_ctl.is_set() and not runs.active()
            assert await stopping == ["a"] and told
        finally:
            release.set()
            await busy
    asyncio.run(scenario())


def test_new_task_does_not_revive_one_that_is_still_stopping(monkeypatch, runs) -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        async def work(goal: str) -> str:
            if goal != "one":
                return "did it"
            await release.wait()
            return "stopped in time" if stop_ctl.is_set() else "went on"
        calls = agent_that(monkeypatch, work)
        first = await server._start_live_task("one", "live-abc")
        await begun(calls)
        await server._stop_for_live()
        server._clear_stop()
        # From another session, after the user started Live again.
        with pytest.raises(LiveBusy):
            await server._start_live_task("two", "live-def")
        with pytest.raises(HTTPException) as refused:     # nor through POST /run
            server._run_gate()
        assert refused.value.status_code == 409 and "stopping" in refused.value.detail
        # Nor by a way in that has no gate.
        await server._run_agent_task(
            "rt-1", "two", careful=False, local_only=False, narrate=False, max_steps=None,
            event_queue=asyncio.Queue(), loop=asyncio.get_running_loop())
        assert calls[-1][1]["reset_stop"] is False and stop_ctl.is_set()
        release.set()
        await first.done
        assert runs.get(first.run_id).result == "stopped in time"
        assert await (await server._start_live_task("three", "live-def")).done == "did it"
    asyncio.run(scenario())


async def hung(monkeypatch) -> tuple[TaskHandle, asyncio.Event]:
    """A run that was stopped and does not notice, and what lets it go on."""
    release = asyncio.Event()

    async def work(goal: str) -> str:
        if goal == "one":
            await release.wait()
        return f"did {goal}"
    calls = agent_that(monkeypatch, work)
    handle = await server._start_live_task("one", "live-abc")
    await begun(calls)
    await server._stop_for_live()
    return handle, release


def test_hung_run_blocks_new_ones_for_a_limited_time(monkeypatch, runs, caplog) -> None:
    async def scenario() -> None:
        first, release = await hung(monkeypatch)
        runs.get(first.run_id).finished_at = time.time() - 14
        with pytest.raises(LiveBusy):
            await server._start_live_task("two", "live-def")
        with pytest.raises(HTTPException):
            server._run_gate()
        server._clear_stop()
        assert stop_ctl.is_set() and not caplog.records
        runs.get(first.run_id).finished_at = time.time() - 15.1
        server._clear_stop()
        assert not stop_ctl.is_set()
        stop_ctl.trigger("again")     # which the new run has to lift
        for _ in range(2):
            server._run_gate()
            assert await (await server._start_live_task("two", "live-def")).done == "did two"
        assert not stop_ctl.is_set()
        [warning] = [r for r in caplog.records if r.levelname == "WARNING"]
        assert first.run_id in warning.getMessage()
        release.set()
        await first.done
    assert server.STOP_BLOCKS_SECONDS == 15.0
    asyncio.run(scenario())


def test_flag_is_lifted_by_itself_when_a_run_stays_hung(monkeypatch, runs) -> None:
    """Live asks only once, before the reply that follows a stop."""
    async def scenario() -> None:
        first, release = await hung(monkeypatch)
        monkeypatch.setattr(server, "STOP_BLOCKS_SECONDS", 0.3)
        runs.get(first.run_id).finished_at = time.time()
        server._clear_stop()
        assert stop_ctl.is_set()
        await asyncio.wait_for(lifted(), 2)
        # A newer STOP is not lifted by what was asked before it.
        server._unfinished_runs.add(first.run_id)
        runs.get(first.run_id).finished_at = time.time()
        stop_ctl.trigger("again")
        server._clear_stop()
        await server._stop_everything("again")
        await asyncio.sleep(0.4)
        assert stop_ctl.is_set()
        release.set()
        await first.done

    async def lifted() -> None:
        while stop_ctl.is_set():
            await asyncio.sleep(0.01)
    asyncio.run(scenario())


def test_run_that_ended_by_itself_does_not_hold_up_the_next(monkeypatch, runs) -> None:
    done = server.RunState("a", "one", status="idle")
    runs.register(done)
    server._unfinished_runs.add("a")     # its turn is still being saved
    server._run_gate()


def test_stop_before_a_live_task_began_keeps_it_from_running(monkeypatch, runs) -> None:
    async def work(_goal: str) -> str:
        return "did it"
    calls = agent_that(monkeypatch, work)

    async def scenario() -> None:
        handle = await server._start_live_task("one", "live-abc")
        await server._stop_everything("live")
        assert await handle.done == "Stopped." and not calls and stop_ctl.is_set()
    asyncio.run(scenario())


def test_stop_releases_a_run_that_waits_for_the_user(monkeypatch, runs) -> None:
    async def send(_event: dict) -> None:
        pass

    async def scenario() -> None:
        async def work(_goal: str) -> str:
            run_id = runs.active()[0].run_id
            answer = await questions.request_answer("Which?", run_id=run_id, broadcaster=send)
            approved = await confirmation.request_confirmation("Send it", run_id=run_id,
                                                               broadcaster=send)
            return f"{answer} {approved}"
        agent_that(monkeypatch, work)
        handle = await server._start_live_task("one", "live-abc")
        while not questions.pending_count():
            await asyncio.sleep(0.005)
        await server._stop_everything("live")
        while not confirmation.pending_count():
            await asyncio.sleep(0.005)
        await server._stop_everything("live")
        await asyncio.wait_for(handle.done, 2)
        assert runs.get(handle.run_id).result == "None False"
    asyncio.run(scenario())


def test_live_warms_the_local_model_once_it_may_start(world, monkeypatch) -> None:
    from sidecar import warm

    warmed: list = []
    monkeypatch.setattr(warm, "warm_local", lambda cfg: warmed.append(cfg) or True)
    with world.connect() as ws:
        ws.send_json({"type": "start", "source": "menu"})
        assert ws.receive_json()["reason"] == "consent"
    assert not warmed
    world.consent()
    with world.connect() as ws:
        world.start(ws)
        until(lambda: warmed)
    assert len(warmed) == 1
