"""Offline speed benchmark: a fake streaming model and fake tools, nothing else.

    python scripts/bench_speed.py [--runs 5] [--token-delay-ms 20] [--tool-delay-ms 20]

It drives the real agent loop and the real instant runner and prints, per scenario, the p50 time
to the first action and to the end. The delays stand in for the model and the Mac, so the numbers
compare the scenarios with each other; they are not what a real Mac will show (for that, see the
Speed section of /dashboard). Nothing touches the network, macOS or your data.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import re
import statistics
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aether.core import orchestrator  # noqa: E402
from aether.core.batch_stream import BATCH_TOOL, BatchItems  # noqa: E402
from aether.core.config import Config  # noqa: E402
from aether.core.llm import LLMResponse  # noqa: E402
from aether.core.metrics import MetricsCollector  # noqa: E402
from aether.core.policy import Policy  # noqa: E402
from aether.core.router import RouteDecision, RouteTier  # noqa: E402
from aether.tools.registry import DEFAULT_REGISTRY, AgentContext, Registry, ToolSpec  # noqa: E402
from sidecar.instant_api import InstantRunner  # noqa: E402

_APP = "Notes"
_BUNDLE = "com.apple.Notes"


# ---- the fake model -----------------------------------------------------------------------

@dataclass(frozen=True)
class Reply:
    text: str
    calls: tuple[tuple[str, dict], ...] = ()     # (tool name, args)


class FakeStreamingClient:
    """Plays scripted replies the way a model writes them: the text first, then each tool call,
    one token every ``token_delay_ms``. Finished calls and batch items go to the callbacks."""

    def __init__(self, replies: list[Reply], *, token_delay_ms: float) -> None:
        self._replies = list(replies)
        self._delay = token_delay_ms / 1000
        self._turn = 0

    def step(self, system, messages, tools, *, abort_event=None,  # noqa: ANN001
             on_token: Callable[[str], None] | None = None,
             on_tool_call: Callable[[dict], None] | None = None,
             on_batch_item: Callable[[str, int, dict], None] | None = None) -> LLMResponse:
        self._turn += 1
        reply = self._replies.pop(0) if self._replies else Reply("Done.")
        for token in re.findall(r"\s*\S+", reply.text):
            self._write(token)
            if on_token is not None:
                on_token(token)
        blocks: list[dict] = [{"type": "text", "text": reply.text}]
        calls = []
        for n, (name, args) in enumerate(reply.calls):
            call = {"id": f"call{self._turn}_{n}", "name": name, "input": args}
            self._write_call(call, on_batch_item)
            if on_tool_call is not None:
                on_tool_call(call)
            calls.append(call)
            blocks.append({"type": "tool_use", **call})
        return LLMResponse(text=reply.text, tool_calls=calls, raw_content=blocks,
                           stop_reason="tool_use" if calls else "end_turn", backend="local_http")

    def _write(self, token: str) -> None:
        if self._delay:
            time.sleep(self._delay)

    def _write_call(self, call: dict,
                    on_batch_item: Callable[[str, int, dict], None] | None) -> None:
        """The time it takes to write one call's arguments, about four characters a token."""
        written = json.dumps(call["input"])
        items, sent = BatchItems(), 0
        for start in range(0, len(written), 4):
            token = written[start:start + 4]
            self._write(token)
            if on_batch_item is None or call["name"] != BATCH_TOOL:
                continue
            for item in items.feed(token):
                on_batch_item(call["id"], sent, item)
                sent += 1


# ---- the fake Mac -------------------------------------------------------------------------

class FakeTools:
    """A small registry whose handlers only wait, and note when the first one was entered."""

    def __init__(self, *, tool_delay_ms: float) -> None:
        self.entered: list[float] = []
        self.registry = Registry()
        delay = tool_delay_ms / 1000

        def handler(args: dict, ctx: AgentContext) -> str:
            self.entered.append(time.perf_counter())
            if delay:
                time.sleep(delay)
            return "Done."

        for name in ("press_key", "type_text", "scroll"):
            self.registry.register(ToolSpec(name=name, json_schema={"type": "object"},
                                            permission="input", impact="reversible",
                                            handler=handler))
        self.registry.register(DEFAULT_REGISTRY.get("batch_actions"))


class _NoAudit:
    def record(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        return None


@contextlib.contextmanager
def _no_audit_log() -> Iterator[None]:
    """An ``Agent`` opens the audit log and looks up its signing key (on a Mac, in the
    keychain) as it is built. The benchmark records nothing."""
    real = orchestrator.AuditLog
    orchestrator.AuditLog = type("NoAuditLog", (), {"configure": lambda **kwargs: _NoAudit()})
    try:
        yield
    finally:
        orchestrator.AuditLog = real


def _config(*, early_actions: bool) -> Config:
    return Config(raw={
        "agent": {"max_steps": 4, "early_actions": early_actions, "fast_router": False,
                  "stable_prompt": "off",     # not the choice of this Mac's own brain
                  "verify_screenshots": "off", "narrate": False, "local_only": False},
        "router": {"config_path": "configs/router.yaml"},
        "mcp": {"enabled": False, "servers": []},
        "memory": {"enabled": False},
        "skills": {"enabled": False},
        "knowledge": {"enabled": False},
        "toolsmith": {"enabled": False},
        "voice": {"tts": "none", "stt": "none"},
        "hud": {"enabled": False},
    }, api_keys={}, run_mode="drive")     # whatever mode the user has chosen


def _agent(client: FakeStreamingClient, tools: FakeTools, *,
           early_actions: bool) -> orchestrator.Agent:
    with _no_audit_log():
        agent = orchestrator.Agent(_config(early_actions=early_actions), registry=tools.registry)

    def look(force: bool = False) -> dict:
        agent.world.frontmost_app, agent.world.bundle_id = _APP, _BUNDLE
        agent.world.element_count, agent.world.ax_insufficient = 10, False
        return {}

    agent.world.refresh = look
    agent.world.verify = lambda expected, observation: True
    agent.router.route = lambda *args, **kwargs: RouteDecision(
        tier=RouteTier.CLOUD_FRONTIER, reason="benchmark")
    agent.router.pick_client = lambda decision: client
    agent.say = lambda text: None
    agent.emit = lambda event: None     # someone is listening, so the reply streams
    return agent


# ---- scenarios ----------------------------------------------------------------------------

ONE_ACTION = Reply("Opening a new note now.",
                   (("press_key", {"key": "n", "modifiers": ["cmd"]}),))
THREE_ACTIONS = Reply("Writing that note now.", (("batch_actions", {"actions": [
    {"tool": "press_key", "args": {"key": "n", "modifiers": ["cmd"]}},
    {"tool": "type_text", "args": {"text": "Milk, eggs and coffee for the week"}},
    {"tool": "press_key", "args": {"key": "tab", "modifiers": []}},
]}),))


@dataclass(frozen=True)
class Sample:
    first_action_ms: float
    total_ms: float
    actions: int


def _sample(started: float, tools: FakeTools) -> Sample:
    ended = time.perf_counter()
    if not tools.entered:
        raise RuntimeError("the scenario ran no tool")
    return Sample((tools.entered[0] - started) * 1000, (ended - started) * 1000,
                  len(tools.entered))


def run_instant(*, tool_delay_ms: float) -> Sample:
    """"Scroll down" through the instant runner: no agent and no model."""
    tools = FakeTools(tool_delay_ms=tool_delay_ms)
    runner = InstantRunner(
        registry=tools.registry, policy=Policy.from_config(_config(early_actions=True)),
        ctx=AgentContext(), audit=_NoAudit(), metrics=MetricsCollector.get(),
        front_bundle=lambda: _BUNDLE, front_app=lambda: _APP, pointer=lambda: (100.0, 100.0),
        busy=lambda: False, clear_stop=lambda: None)
    started = time.perf_counter()
    if runner.try_run("scroll down") is None:
        raise RuntimeError("the instant runner did not take the command")
    return _sample(started, tools)


def run_task(reply: Reply, *, early_actions: bool, token_delay_ms: float,
             tool_delay_ms: float) -> Sample:
    """One task through the agent loop: the scripted actions, then a closing sentence.
    Building the ``Agent`` is not timed (``agent_init_ms`` measures that on a Mac)."""
    tools = FakeTools(tool_delay_ms=tool_delay_ms)
    client = FakeStreamingClient([reply, Reply("Done.")], token_delay_ms=token_delay_ms)
    with contextlib.redirect_stdout(io.StringIO()):     # the agent logs every step
        agent = _agent(client, tools, early_actions=early_actions)

        async def timed() -> Sample:
            started = time.perf_counter()
            await agent.run_async("write a note")
            return _sample(started, tools)

        return asyncio.run(timed())


def run_benchmark(*, token_delay_ms: float = 20, tool_delay_ms: float = 20,
                  runs: int = 5) -> dict:
    """{scenario: {"first_action_ms": p50, "total_ms": p50, "actions": tools run}}."""
    delays = {"token_delay_ms": token_delay_ms, "tool_delay_ms": tool_delay_ms}
    scenarios: dict[str, Callable[[], Sample]] = {
        "instant": lambda: run_instant(tool_delay_ms=tool_delay_ms),
        "one_action": lambda: run_task(ONE_ACTION, early_actions=True, **delays),
        "batch_of_three_off": lambda: run_task(THREE_ACTIONS, early_actions=False, **delays),
        "batch_of_three_on": lambda: run_task(THREE_ACTIONS, early_actions=True, **delays),
    }
    out: dict[str, dict] = {}
    for name, run in scenarios.items():
        samples = [run() for _ in range(max(1, runs))]
        out[name] = {
            "first_action_ms": round(statistics.median(s.first_action_ms for s in samples), 2),
            "total_ms": round(statistics.median(s.total_ms for s in samples), 2),
            "actions": samples[-1].actions,
        }
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline speed benchmark (fake model and tools).")
    parser.add_argument("--runs", type=int, default=5, help="runs per scenario (p50 is shown)")
    parser.add_argument("--token-delay-ms", type=float, default=20)
    parser.add_argument("--tool-delay-ms", type=float, default=20)
    args = parser.parse_args(argv)
    out = run_benchmark(token_delay_ms=args.token_delay_ms, tool_delay_ms=args.tool_delay_ms,
                        runs=args.runs)
    print(f"Fake model at {args.token_delay_ms:g} ms per token, fake tools at "
          f"{args.tool_delay_ms:g} ms, p50 of {max(1, args.runs)} run(s), in ms.")
    print(f"{'scenario':<22}{'actions':>8}{'first action':>15}{'total':>10}")
    for name, row in out.items():
        print(f"{name:<22}{row['actions']:>8}{row['first_action_ms']:>15.1f}"
              f"{row['total_ms']:>10.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
