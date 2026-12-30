"""Shared pytest fixtures for Aether Phase 6 test foundation."""
from __future__ import annotations

from typing import Any, Callable, Generator

import pytest

from aether.core.config import Config
from aether.core import stop as stop_ctl
from aether.core.world_model import WorldModel


@pytest.fixture(autouse=True)
def _reset_stop() -> Generator[None, None, None]:
    """Ensure STOP flag does not leak between tests."""
    stop_ctl.reset()
    yield
    stop_ctl.reset()


@pytest.fixture(autouse=True)
def _reset_mcp_active_client() -> Generator[None, None, None]:
    """Prevent MCP global client from leaking across tests (avoids lock/thread hangs)."""
    from aether.tools import mcp_client as mc

    with mc._mcp_lock:
        mc._active_mcp_client = None
    yield
    with mc._mcp_lock:
        client = mc._active_mcp_client
        mc._active_mcp_client = None
    if client is not None:
        client.close()


@pytest.fixture(autouse=True)
def _isolated_sessions(tmp_path_factory: pytest.TempPathFactory,
                       monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the conversation store out of the repo's data dir."""
    from sidecar import session_store

    monkeypatch.setattr(session_store, "_PATH",
                        tmp_path_factory.mktemp("sessions") / "sessions.db")
    from aether.core import cost_history

    monkeypatch.setattr(cost_history, "PATH",
                        tmp_path_factory.mktemp("costs") / "run_costs.jsonl")


@pytest.fixture(autouse=True)
def _reset_voice_ok_provider() -> Generator[None, None, None]:
    """The Live hook on confirmations is module state; keep it out of other tests."""
    from sidecar import confirmation

    confirmation.set_voice_ok_provider(None)
    yield
    confirmation.set_voice_ok_provider(None)


class _RefusingRegistry:
    """The real tools, to look at only: running one would act on the machine under test."""

    def __getattr__(self, name: str) -> Any:
        from aether.tools.registry import DEFAULT_REGISTRY

        return getattr(DEFAULT_REGISTRY, name)

    def dispatch(self, name: str, *_args: Any, **_kwargs: Any) -> str:
        raise AssertionError(f"a test tried to run the real tool {name} as an instant command")


@pytest.fixture(autouse=True)
def _no_instant_runner(monkeypatch: pytest.MonkeyPatch) -> Callable[[], Any]:
    """A goal like "open safari" would really open Safari on a Mac. So there is no instant
    runner unless a test asks for ``use_instant_runner``, and even the sidecar's own cannot
    run a real tool. Returns the sidecar's own ``runner``."""
    from sidecar import instant_api

    monkeypatch.setattr(instant_api, "DEFAULT_REGISTRY", _RefusingRegistry())
    monkeypatch.setattr(instant_api, "_built", None)
    real = instant_api.runner
    monkeypatch.setattr(instant_api, "runner", lambda: None)
    return real


@pytest.fixture
def use_instant_runner(monkeypatch: pytest.MonkeyPatch,
                       _no_instant_runner: Callable[[], Any]) -> Callable[..., None]:
    """Opt in: ``use_instant_runner(runner)`` with one built on fakes, or without an argument
    for the sidecar's own ``runner()``, whose tools refuse to run."""
    from aether.tools.registry import Registry
    from sidecar import instant_api

    def use(runner: Any = None) -> None:
        if runner is None:
            monkeypatch.setattr(instant_api, "runner", _no_instant_runner)
            return
        assert not isinstance(runner._registry, Registry), "give it a fake registry"
        monkeypatch.setattr(instant_api, "runner", lambda: runner)

    return use


@pytest.fixture(autouse=True)
def _no_warm_up(monkeypatch: pytest.MonkeyPatch) -> Callable[[Any], bool]:
    """Starting the sidecar or Live must not send a request to a model server on the machine
    under test. Returns the real ``warm_local``."""
    from sidecar import warm

    real = warm.warm_local
    monkeypatch.setattr(warm, "warm_local", lambda cfg: False)
    return real


@pytest.fixture(autouse=True)
def _reset_metrics() -> Generator[None, None, None]:
    """Reset the MetricsCollector singleton so counters don't leak across tests."""
    from aether.core.metrics import MetricsCollector

    MetricsCollector._instance = None  # noqa: SLF001
    yield
    MetricsCollector._instance = None  # noqa: SLF001


@pytest.fixture(autouse=True)
def _no_provider_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests see router.yaml's own providers, not a developer's .env choice
    (e.g. AETHER_CLOUD_FRONTIER_PROVIDER=ollama_local on their Mac)."""
    import os
    from aether.core import config as cfg_mod

    monkeypatch.setattr(cfg_mod, "load_dotenv", lambda *a, **kw: False)
    for name in list(os.environ):
        if name.startswith("AETHER_") and name.endswith("_PROVIDER"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def minimal_config() -> Config:
    """Config without secrets — safe for unit tests."""
    return Config(
        raw={
            # local_only without a key is a local brain, which moves the changing part of the
            # prompt into the messages; tests look for it in the system prompt.
            "agent": {"max_steps": 3, "careful": False, "local_only": True,
                      "stable_prompt": "off"},
            "router": {"enabled": True, "config_path": "configs/router.yaml"},
            "mcp": {"enabled": False, "servers": []},
            "memory": {"enabled": False},
            "skills": {"enabled": False},
            "audit": {"enabled": False},
            "voice": {"tts": "none", "stt": "none"},
            "hud": {"enabled": False},
        },
        anthropic_api_key=None,
        openai_api_key=None,
        api_keys={},
    )


@pytest.fixture
def world() -> WorldModel:
    """Fresh world model with synthetic AX state (no pyobjc)."""
    w = WorldModel(ax_cache_ttl_ms=0)
    w.set_goal("test goal")
    w.frontmost_app = "Finder"
    w.bundle_id = "com.apple.finder"
    w.elements = [{"idx": 1, "role": "button", "title": "OK"}]
    w.element_count = 5
    w.ax_rendered = "Finder window with OK button"
    w.ax_insufficient = False
    w.is_novel_goal = False
    w.screen_content_class = "unknown"
    w.text_heavy_score = 0.0
    w.ax_text_ratio = 1.0
    return w


@pytest.fixture
def mock_ax_screen(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch accessibility.screen_context for world_model.verify tests."""
    data: dict[str, Any] = {
        "frontmost_app": "Safari",
        "bundle_id": "com.apple.Safari",
        "elements": [{"idx": 1, "role": "button", "title": "Go"}],
        "rendered": "Safari toolbar Go button",
        "element_count": 8,
    }

    def _screen_context(**_kwargs: Any) -> dict[str, Any]:
        return dict(data)

    monkeypatch.setattr(
        "aether.perception.accessibility.screen_context",
        _screen_context,
    )
    return data


@pytest.fixture
def sidecar_client(monkeypatch: pytest.MonkeyPatch) -> Generator[Any, None, None]:
    """FastAPI TestClient with optional auth token disabled."""
    monkeypatch.delenv("AETHER_SIDECAR_TOKEN", raising=False)
    from fastapi.testclient import TestClient
    from sidecar import server

    with TestClient(server.app) as client:
        yield client


@pytest.fixture(autouse=True)
def _isolated_mode(tmp_path_factory: pytest.TempPathFactory,
                   monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    """Each test has its own mode file and no configured default, so none reads the repo's data
    dir or what an earlier test left."""
    from aether.core import mode

    path = tmp_path_factory.mktemp("mode") / "mode.json"
    monkeypatch.setattr(mode, "path", lambda: path)
    mode.set_default(None)
    yield
    mode.set_default(None)


@pytest.fixture(autouse=True)
def _no_real_mac(monkeypatch: pytest.MonkeyPatch) -> None:
    """What a Background run and its borrower read from the machine (the front app, the running
    apps, the pointer, the idle time, which app opens a file) is by default what it is without a
    Mac. Nothing is brought to the front and no input is posted, also when a test forgets to
    replace the keyboard. A test that needs a value sets its own fake."""
    from aether.effectors import apps, executor, system
    from aether.effectors import input as kbd
    from aether.perception import accessibility, screen

    monkeypatch.setattr(accessibility, "frontmost_app",
                        lambda: {"name": "", "pid": -1, "bundle": ""})
    monkeypatch.setattr(accessibility, "list_running_apps", lambda: [])     # and resolve_app
    monkeypatch.setattr(screen, "cursor_position", lambda: None)
    monkeypatch.setattr(executor, "user_idle_seconds", lambda: 0.0)
    monkeypatch.setattr(executor, "_activate", lambda _pid: False)
    monkeypatch.setattr(kbd, "CGEventPost", lambda *_event: None, raising=False)
    monkeypatch.setattr(system, "default_app", lambda _target: "")
    monkeypatch.setattr(apps, "bundle_id", lambda _name: "")
