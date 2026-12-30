"""Loading a local model before the first request: when it is asked, with what, and that a cloud
model never is."""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import threading
from types import SimpleNamespace

import jsonschema
import pytest
import yaml

from aether.core.config import ROOT, SCHEMA_PATH, Config
from sidecar import talk_api, warm

LOCAL = {"backend": "openai_compatible", "base_url": "http://localhost:11434/v1",
         "model": "m", "max_tokens": 4096}
REMOTE = {"backend": "openai_compatible", "base_url": "https://api.example.com/v1",
          "model": "m", "api_key_env": "EXAMPLE_KEY"}


class FakeClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.asked: list[tuple] = []
        self.threads: list[threading.Thread] = []
        self._error = error
        self.done = threading.Event()

    def step(self, system, messages, tools, *, abort_event=None):  # noqa: ANN001
        self.asked.append((system, messages, tools))
        self.threads.append(threading.current_thread())
        self.done.set()
        if self._error:
            raise self._error


@pytest.fixture
def ask(_no_warm_up, monkeypatch, tmp_path):  # noqa: ANN001, ANN201
    """``ask(chain, client, **agent)`` runs the real ``warm_local`` with these providers:
    (what it returned, the settings it built a client from)."""
    def run(chain: list[dict], client: FakeClient, **agent) -> tuple[bool, list[dict]]:  # noqa: ANN003
        names = [f"p{n}" for n in range(len(chain))]
        router = tmp_path / "router.yaml"
        router.write_text(yaml.safe_dump({
            "providers": dict(zip(names, chain)),
            "roles": {"cloud_frontier": {"provider": names[0], "failover_providers": names[1:]}
                      if names else {}}}))
        built: list[dict] = []

        def create(role_cfg, **kwargs):  # noqa: ANN001, ANN003, ANN202
            built.append(copy.deepcopy(role_cfg))
            return client
        monkeypatch.setattr(warm, "create_client", create)
        cfg = Config(raw={"agent": agent, "router": {"config_path": str(router)}},
                     api_keys={"EXAMPLE_KEY": "k"})
        return _no_warm_up(cfg), built
    return run


def test_warm_local_only_for_loopback_and_when_enabled(ask) -> None:  # noqa: ANN001
    client = FakeClient()
    sent, built = ask([LOCAL], client)     # on by default
    assert sent and client.done.wait(5)
    assert client.asked == [("", [{"role": "user", "content": "Hi"}], [])]
    assert [(b["base_url"], b["max_tokens"]) for b in built] == [(LOCAL["base_url"], 1)]
    assert client.threads[0] is not threading.current_thread() and client.threads[0].daemon

    for chain, agent in (([REMOTE], {}), ([REMOTE, LOCAL], {}), ([], {}),
                         ([LOCAL], {"warm_local": False})):
        client = FakeClient()
        assert ask(chain, client, **agent) == (False, [])
        assert not client.asked


@pytest.mark.parametrize(("value", "sent"), [("false", False), ("Off", False), ("TRUE", True),
                                             ("on", True), ("sometimes", True), (None, True)])
def test_warm_local_as_a_config_that_was_not_validated_may_spell_it(ask, value, sent) -> None:  # noqa: ANN001
    assert ask([LOCAL], FakeClient(), warm_local=value)[0] is sent


def test_a_cloud_failover_is_never_asked(ask) -> None:  # noqa: ANN001
    client = FakeClient(RuntimeError("503"))
    sent, built = ask([LOCAL, REMOTE], client)
    assert sent and client.done.wait(5)
    client.threads[0].join(5)
    assert [b["base_url"] for b in built] == [LOCAL["base_url"]] and len(client.asked) == 1


def test_warm_local_never_raises(ask, _no_warm_up, monkeypatch, caplog) -> None:  # noqa: ANN001
    caplog.set_level(logging.DEBUG)
    crashed: list = []
    monkeypatch.setattr(threading, "excepthook", crashed.append)
    client = FakeClient(ConnectionError("nothing is listening"))
    assert ask([LOCAL], client)[0] and client.done.wait(5)
    client.threads[0].join(5)
    assert not client.threads[0].is_alive() and not crashed

    def broken(cfg) -> None:  # noqa: ANN001
        raise ValueError("router.yaml is not readable")
    monkeypatch.setattr(talk_api, "_router", broken)
    assert _no_warm_up(Config(raw={})) is False
    ours = [r for r in caplog.records if r.name.startswith(("sidecar", "aether"))]
    assert len(ours) == 2 and all(r.levelno == logging.DEBUG for r in ours)


def test_a_slow_load_gets_two_minutes_and_fails_quietly(  # noqa: ANN001
        _no_warm_up, monkeypatch, caplog, tmp_path) -> None:
    """The small local model's own client gives up after 30 s, with a warning."""
    waited: list[float] = []

    def urlopen(req, timeout):  # noqa: ANN001, ANN202
        if req.full_url.endswith("/api/tags"):
            return contextlib.nullcontext(SimpleNamespace(status=200))
        waited.append(timeout)
        raise TimeoutError("still loading")
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    caplog.set_level(logging.DEBUG)
    router = tmp_path / "router.yaml"
    for seconds in (30, 300):
        router.write_text(yaml.safe_dump({"roles": {"local_fast": {
            "backend": "http", "endpoint": "http://localhost:11434/api/chat", "model": "m",
            "timeout_seconds": seconds}}}))
        assert _no_warm_up(Config(raw={"agent": {"local_only": True},
                                       "router": {"config_path": str(router)}}, api_keys={}))
        for thread in threading.enumerate():
            if thread.name == "warm-local":
                thread.join(5)
    assert waited == [120, 300]
    assert {r.levelno for r in caplog.records if "still loading" in r.getMessage()
            or r.exc_info} == {logging.DEBUG}


def test_the_sidecar_warms_the_model_as_it_starts(monkeypatch, request) -> None:  # noqa: ANN001
    asked = threading.Event()
    release = threading.Event()

    def slow(cfg) -> bool:  # noqa: ANN001
        assert isinstance(cfg, Config)
        asked.set()
        return release.wait(5)
    monkeypatch.setattr(warm, "warm_local", slow)
    client = request.getfixturevalue("sidecar_client")
    try:
        assert client.get("/health").status_code == 200     # up, with the warm-up still going
        assert asked.wait(5)
    finally:
        release.set()


def test_config_schema_accepts_the_new_keys_and_defaults() -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert raw["agent"]["stable_prompt"] == "auto" and raw["agent"]["warm_local"] is True
    jsonschema.validate(raw, schema)
    # without quotes, YAML reads on and off as booleans
    unquoted = yaml.safe_load("[on, off]")
    assert unquoted == [True, False]
    for value in ("on", "off", *unquoted):
        jsonschema.validate({**raw, "agent": {"stable_prompt": value}}, schema)
    for bad in ({"stable_prompt": "sometimes"}, {"warm_local": "yes"}):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**raw, "agent": bad}, schema)
