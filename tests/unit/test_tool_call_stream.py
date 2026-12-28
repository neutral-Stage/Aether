"""Tool calls and batch items handed over while the reply still streams."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
from types import SimpleNamespace as NS

import pytest

from aether.core import llm
from aether.core.batch_stream import leading_items
from aether.core.config import Config
from aether.core.llm import INVALID_ARGS_KEY, LLMResponse, step_with_tokens
from aether.core.llm_errors import FailoverLLMClient
from aether.core.orchestrator import Agent, batch_items
from aether.core.router import RouteDecision, RouteTier
from aether.tools.registry import DEFAULT_REGISTRY

MESSAGES = [{"role": "user", "content": "hi"}]
ITEMS = [{"tool": "click", "args": {"x": i}} for i in range(7)]


def _batch(items: list) -> str:
    return json.dumps({"actions": items})


MARKER_ONLY = json.dumps({INVALID_ARGS_KEY: _batch([{"tool": "press_key"}])})
MARKER_AND_ACTIONS = MARKER_ONLY[:-1] + ', "actions": [{"tool": "wait"}]}'


class Seen:
    """Records hand-overs in order; ``log`` can also get marks from the stream."""

    def __init__(self) -> None:
        self.log: list = []
        self.threads: set[int] = set()

    def call(self, call: dict) -> None:
        self.threads.add(threading.get_ident())
        self.log.append(("call", call))

    def item(self, call_id: str, index: int, item: dict) -> None:
        self.threads.add(threading.get_ident())
        self.log.append(("item", call_id, index, item))

    @property
    def calls(self) -> list[dict]:
        return [e[1] for e in self.log if e[0] == "call"]

    @property
    def items(self) -> list[tuple]:
        return [e[1:] for e in self.log if e[0] == "item"]

    @property
    def cb(self) -> dict:
        return {"on_tool_call": self.call, "on_batch_item": self.item}


# ---- fake OpenAI-compatible server ------------------------------------------------------

def _tc(index, id=None, name=None, args=None):  # noqa: A002, ANN001, ANN202
    return _chunk(calls=[NS(index=index, id=id, function=NS(name=name, arguments=args))])


def _chunk(content=None, calls=None, finish=None):  # noqa: ANN001, ANN202
    return NS(choices=[NS(delta=NS(content=content, tool_calls=calls), finish_reason=finish)],
              usage=None)


END = _chunk(finish="tool_calls")


def _openai(monkeypatch, chunks: list) -> tuple[llm.OpenAICompatibleClient, list[dict]]:  # noqa: ANN001
    """A client whose stream yields ``chunks``; an exception is raised, a callable run."""
    import openai

    sent: list[dict] = []

    def create(**kw):  # noqa: ANN003, ANN202
        sent.append(kw)
        if not kw.get("stream"):
            msg = NS(content="plain", tool_calls=None)
            return NS(choices=[NS(message=msg, finish_reason="stop")], usage=None)

        def gen():  # noqa: ANN202
            for c in chunks:
                if isinstance(c, Exception):
                    raise c
                if callable(c):
                    c()
                else:
                    yield c
        return gen()

    monkeypatch.setattr(openai, "OpenAI",
                        lambda **kw: NS(chat=NS(completions=NS(create=create))))
    return llm.OpenAICompatibleClient(api_key="k", model="m"), sent


def _step(client, seen: Seen, **kw):  # noqa: ANN001, ANN003, ANN202
    resp = client.step("s", MESSAGES, [], **seen.cb, **kw)
    assert seen.calls == resp.tool_calls[:len(seen.calls)]       # always a prefix, in order
    return resp


def test_openai_stream_hands_over_each_call_when_the_next_starts(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [
        _tc(0, "a", "click", '{"x"'), _tc(0, args=": 1}"),
        lambda: seen.log.append("first written"),
        _tc(1, "b", "wait", "{"), lambda: seen.log.append("second started"),
        _tc(1, args="}"), END])
    resp = _step(client, seen)
    a = {"id": "a", "name": "click", "input": {"x": 1}}
    b = {"id": "b", "name": "wait", "input": {}}
    assert seen.log == ["first written", ("call", a), "second started", ("call", b)]
    assert resp.tool_calls == [a, b]
    assert seen.threads == {threading.get_ident()}


def test_openai_stream_batch_items_arrive_before_the_call_ends(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    text = _batch(ITEMS[:2])
    cut = text.index("}}") + 2
    client, _ = _openai(monkeypatch, [
        _tc(0, "a", "batch_actions", text[:cut]), lambda: seen.log.append("half"),
        _tc(0, args=text[cut:]), END])
    _step(client, seen)
    assert seen.log == [("item", "a", 0, ITEMS[0]), "half", ("item", "a", 1, ITEMS[1]),
                        ("call", {"id": "a", "name": "batch_actions",
                                  "input": {"actions": ITEMS[:2]}})]


def test_made_up_ids_are_the_same_everywhere(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [
        _tc(0, None, "wait", "{}"), _tc(1, None, "batch_actions", _batch(ITEMS[:1])[:-2]),
        _tc(1, "late-id", None, "]}"), END])
    resp = _step(client, seen)
    assert [c["id"] for c in resp.tool_calls] == ["call_0", "call_1"]
    assert seen.calls == resp.tool_calls and seen.items == [("call_1", 0, ITEMS[0])]
    assert [b["id"] for b in resp.raw_content] == ["call_0", "call_1"]


def test_invalid_json_call_is_not_handed_over(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [
        _tc(0, "a", "wait", "{}"), _tc(1, "b", "click", "{x: 1"),
        _tc(2, "c", "batch_actions", _batch(ITEMS[:1])), END])
    resp = _step(client, seen)
    assert [c["id"] for c in seen.calls] == ["a"]     # and nothing that comes after it
    assert seen.items == []
    assert resp.tool_calls[1]["input"] == {INVALID_ARGS_KEY: "{x: 1"}
    assert len(resp.tool_calls) == 3


def test_repaired_arguments_are_left_to_the_final_response(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [_tc(0, "a", "click", '{"x": 1,}'), END])
    assert _step(client, seen).tool_calls[0]["input"] == {"x": 1}
    assert seen.log == []


def test_calls_whose_arguments_come_interleaved(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [
        _tc(0, "a", "click", ""), _tc(1, "b", "click", ""),
        _tc(1, args='{"x": 2}'), _tc(0, args='{"x": 1}'), END])
    resp = _step(client, seen)
    assert [c["input"] for c in resp.tool_calls] == [{"x": 1}, {"x": 2}]
    assert seen.calls == resp.tool_calls


def test_a_call_index_that_comes_out_of_order_keeps_the_prefix(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [
        _tc(1, None, "click", '{"x": 1}'), _tc(2, None, "click", '{"x": 2}'),
        _tc(0, None, "click", '{"x": 0}'), _tc(1, args="late"), END])
    resp = _step(client, seen)
    assert seen.calls == resp.tool_calls and len(resp.tool_calls) == 3
    assert len({c["id"] for c in resp.tool_calls}) == 3


@pytest.mark.parametrize("text", [
    _batch(ITEMS), _batch(ITEMS[:2]), _batch([ITEMS[0], {"args": {}}, ITEMS[1]]),
    _batch([ITEMS[0], {"tool": "wait", "args": 1}, ITEMS[1]]), _batch([]), _batch(["x"]),
    _batch(ITEMS[:3])[:-12], '{"actions": [{"tool": "wait"}, oops]}',
    '{"actions": [{"tool": "wait"}]} {"actions": [{"tool": "hover"}]}',
    '{"actions": [{"tool": "wait"}], "actions": [{"tool": "hover"}]}',
    # the marker for invalid arguments, written by the model itself
    MARKER_AND_ACTIONS, MARKER_ONLY,
    # longer than the 500 characters an invalid argument is cut to
    _batch([{"tool": "type_text", "args": {"text": "a" * 400}}] * 3)[:-1] + "!"])
def test_stream_and_final_execution_agree_on_the_items(monkeypatch, text: str) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [_tc(0, "a", "batch_actions"),
                                      *[_tc(0, args=ch) for ch in text], END])
    final = _step(client, seen).tool_calls[0]["input"]
    items = [i for _, _, i in seen.items]
    assert [n for _, n, _ in seen.items] == list(range(len(items)))
    assert items == leading_items(text)[0]
    assert items == leading_items(final.get(INVALID_ARGS_KEY, final))[0]


@pytest.mark.parametrize(("text", "items"), [
    (MARKER_AND_ACTIONS, [{"tool": "wait"}]), (MARKER_ONLY, [])])
def test_a_marker_the_model_wrote_is_not_read_as_a_batch(monkeypatch, text, items) -> None:  # noqa: ANN001
    """However the call arrives: streamed or whole, native or written as text."""
    openai_client, _ = _openai(monkeypatch, [_tc(0, "a", "batch_actions", text), END])
    anthropic_client, _ = _anthropic(monkeypatch, [("batch_actions", [text])])
    as_text = json.dumps({"tool": "batch_actions", "input": json.loads(text)})
    inputs = [
        openai_client.step("s", MESSAGES, [], on_token=lambda t: None).tool_calls[0]["input"],
        anthropic_client.step("s", MESSAGES, [], on_token=lambda t: None).tool_calls[0]["input"],
        _step(anthropic_client, Seen()).tool_calls[0]["input"],
        llm._json_to_tool_call(as_text)["input"],  # noqa: SLF001
        llm._parse_ollama_tool_calls({"message": {"tool_calls": [{"function": {  # noqa: SLF001
            "name": "batch_actions", "arguments": json.loads(text)}}]}})[0]["input"]]
    assert [batch_items(i)[0] for i in inputs] == [items] * len(inputs)


def test_a_marker_in_other_arguments_is_left_to_the_final_response(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    args = {"x": 1, INVALID_ARGS_KEY: "{}"}
    client, _ = _openai(monkeypatch, [_tc(0, "a", "click", json.dumps(args)), END])
    assert _step(client, seen).tool_calls[0]["input"] == args
    assert seen.log == []


def test_a_reused_call_index_is_logged(monkeypatch, caplog) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [
        _tc(0, "a", "wait", "{}"), _tc(1, "b", "wait", "{}"),
        _tc(0, "c", "click", '{"x"'), _tc(0, args=": 1}"), END])
    with caplog.at_level(logging.DEBUG, logger=llm.__name__):
        assert [c["id"] for c in _step(client, seen).tool_calls] == ["a", "b"]
    assert [r.levelname for r in caplog.records if "index 0" in r.getMessage()] == ["DEBUG"]


def test_streaming_turns_on_without_on_token(monkeypatch) -> None:  # noqa: ANN001
    for kw in ({"on_tool_call": lambda c: None}, {"on_batch_item": lambda *a: None}):
        client, sent = _openai(monkeypatch, [_chunk("Hello"), END])
        assert step_with_tokens(client, "s", MESSAGES, [], **kw).text == "Hello"
        assert sent[0]["stream"] is True


def test_no_callbacks_sends_the_plain_request(monkeypatch) -> None:  # noqa: ANN001
    client, sent = _openai(monkeypatch, [])
    assert step_with_tokens(client, "s", MESSAGES, []).text == "plain"
    assert sent == [{"model": "m", "max_tokens": 1024, "temperature": 0.0, "messages": [
        {"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]}]


def test_items_are_handed_over_without_a_call_listener(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _openai(monkeypatch, [_tc(0, "a", "wait", "{}"),
                                      _tc(1, "b", "batch_actions", _batch(ITEMS[:1])), END])
    client.step("s", MESSAGES, [], on_batch_item=seen.item)
    assert seen.items == [("b", 0, ITEMS[0])]


@pytest.mark.parametrize("which", ["on_tool_call", "on_batch_item"])
def test_a_raising_callback_does_not_break_the_reply(monkeypatch, caplog, which) -> None:  # noqa: ANN001
    seen = Seen()
    hits: list = []

    def boom(*a) -> None:  # noqa: ANN002
        hits.append(a)
        raise ValueError("listener broke")

    client, _ = _openai(monkeypatch, [
        _tc(0, "a", "batch_actions", _batch(ITEMS[:2])), _tc(1, "b", "wait", "{}"), END])
    with caplog.at_level(logging.WARNING):
        resp = client.step("s", MESSAGES, [], **{**seen.cb, which: boom})
    assert [c["id"] for c in resp.tool_calls] == ["a", "b"]
    assert len(hits) == 1 and seen.calls == []
    assert len([r for r in caplog.records if r.name == llm.__name__]) == 1


def test_nothing_is_handed_over_once_abort_is_set(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    abort = threading.Event()

    def item(*a) -> None:  # noqa: ANN002
        seen.item(*a)
        abort.set()

    client, _ = _openai(monkeypatch, [_tc(0, "a", "batch_actions", _batch(ITEMS[:3]))])
    client.step("s", MESSAGES, [], abort_event=abort, on_tool_call=seen.call, on_batch_item=item)
    assert [n for _, n, _ in seen.items] == [0] and seen.calls == []


# ---- Anthropic --------------------------------------------------------------------------

def _anthropic(monkeypatch, body: list):  # noqa: ANN001, ANN202
    """The real SDK stream reader over a scripted event stream. ``body`` holds
    (tool name, [argument chunks], optional input sent with the start) blocks, text, exceptions or callables."""
    import anthropic
    import httpx2

    posts: list[dict] = []

    def events():  # noqa: ANN202
        yield {"type": "message_start", "message": {
            "id": "m", "type": "message", "role": "assistant", "content": [], "model": "x",
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}}
        n = -1
        for part in body:
            if isinstance(part, Exception):
                raise part
            if callable(part):
                part()
                continue
            n += 1
            if isinstance(part, str):
                yield {"type": "content_block_start", "index": n,
                       "content_block": {"type": "text", "text": ""}}
                yield {"type": "content_block_delta", "index": n,
                       "delta": {"type": "text_delta", "text": part}}
            else:
                name, chunks, *whole = part
                yield {"type": "content_block_start", "index": n, "content_block": {
                    "type": "tool_use", "id": f"t{n}", "name": name,
                    "input": whole[0] if whole else {}}}
                for c in chunks:
                    if callable(c):
                        c()
                        continue
                    yield {"type": "content_block_delta", "index": n,
                           "delta": {"type": "input_json_delta", "partial_json": c}}
            yield {"type": "content_block_stop", "index": n}
        yield {"type": "message_delta", "usage": {"output_tokens": 5},
               "delta": {"stop_reason": "tool_use", "stop_sequence": None}}
        yield {"type": "message_stop"}

    class Body(httpx2.SyncByteStream):
        def __iter__(self):  # noqa: ANN204
            for e in events():
                yield f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode()

    def handle(request) -> httpx2.Response:  # noqa: ANN001
        posts.append(json.loads(request.content))
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, stream=Body())

    real = anthropic.DefaultHttpxClient
    monkeypatch.setattr(anthropic, "DefaultHttpxClient",
                        lambda **kw: real(transport=httpx2.MockTransport(handle), **kw))
    return llm.LLM(api_key="k", model="some-model"), posts


def test_anthropic_stream_hands_over_on_block_end(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    text = _batch(ITEMS[:2])
    cut = text.index("}}") + 2
    client, posts = _anthropic(monkeypatch, [
        "Working", ("click", ['{"x"', ": 1}"]), lambda: seen.log.append("click ended"),
        ("batch_actions", [text[:cut], lambda: seen.log.append("half"), text[cut:]]),
        ("screenshot", [])])
    tokens: list[str] = []
    resp = _step(client, seen, on_token=tokens.append)
    assert tokens == ["Working"] and resp.text == "Working"
    assert seen.log[1:5] == ["click ended", ("item", "t2", 0, ITEMS[0]), "half",
                             ("item", "t2", 1, ITEMS[1])]
    assert seen.calls == resp.tool_calls == [
        {"id": "t1", "name": "click", "input": {"x": 1}},
        {"id": "t2", "name": "batch_actions", "input": {"actions": ITEMS[:2]}},
        {"id": "t3", "name": "screenshot", "input": {}}]
    assert posts[0]["stream"] is True


@pytest.mark.parametrize("text", [
    _batch(ITEMS), _batch(ITEMS[:3])[:-6], _batch([ITEMS[0], "x"]),
    '{"actions": [{"tool": "wait"}], "actions": [{"tool": "hover"}]}'])
def test_anthropic_stream_and_final_execution_agree(monkeypatch, text: str) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _anthropic(monkeypatch, [("batch_actions", list(text))])
    resp = _step(client, seen)
    final = resp.tool_calls[0]["input"]
    items = [i for _, _, i in seen.items]
    assert items == leading_items(text)[0] and items
    assert items == leading_items(final.get(INVALID_ARGS_KEY, final))[0]
    assert resp.raw_content[0]["input"] == final


def test_anthropic_cut_off_call_is_not_handed_over(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _anthropic(monkeypatch, [("click", ['{"x": 12, "y": 3'])])
    assert len(_step(client, seen).tool_calls) == 1
    assert seen.log == []


def test_anthropic_arguments_sent_with_the_block_start(monkeypatch) -> None:  # noqa: ANN001
    seen = Seen()
    client, _ = _anthropic(monkeypatch, [("batch_actions", [], {"actions": ITEMS[:2]})])
    resp = _step(client, seen)
    assert seen.calls == resp.tool_calls and [i for _, _, i in seen.items] == ITEMS[:2]


# ---- never a second request ---------------------------------------------------------------

@pytest.mark.parametrize("error", ["503 mid-stream", "stream_options 503"])
@pytest.mark.parametrize("make", [_openai, _anthropic])
def test_client_does_not_send_again_after_a_hand_over(monkeypatch, make, error) -> None:  # noqa: ANN001
    seen = Seen()
    body = ([_tc(0, "t0", "wait", "{}"), _tc(1, "t1", "wait", "{"), RuntimeError(error)]
            if make is _openai else [("wait", ["{}"]), RuntimeError(error)])
    client, sent = make(monkeypatch, body)
    with pytest.raises(Exception, match=error):
        client.step("s", MESSAGES, [], **seen.cb)
    assert [c["id"] for c in seen.calls] == ["t0"] and len(sent) == 1


class Provider:
    """Hands over what it is told to, then fails or answers."""

    def __init__(self, hand: str = "", fail: bool = False) -> None:
        self.hand, self.fail, self.steps = hand, fail, 0

    def step(self, system, messages, tools, *, abort_event=None, on_token=None,  # noqa: ANN001, ANN201
             on_tool_call=None, on_batch_item=None):  # noqa: ANN001
        self.steps += 1
        if self.hand == "call":
            on_tool_call({"id": "a", "name": "wait", "input": {}})
        if self.hand == "item":
            on_batch_item("a", 0, ITEMS[0])
        if self.fail:
            raise RuntimeError("503 service unavailable")
        return LLMResponse(text="ok", tool_calls=[], raw_content=[], stop_reason="end_turn")


@pytest.mark.parametrize("hand", ["call", "item"])
def test_no_failover_after_a_call_was_handed_over(hand: str) -> None:
    seen = Seen()
    a, b = Provider(hand, fail=True), Provider()
    with pytest.raises(RuntimeError, match="503"):
        step_with_tokens(FailoverLLMClient([("a", a), ("b", b)]), "s", [], [], **seen.cb)
    assert len(seen.log) == 1 and (a.steps, b.steps) == (1, 0)


def test_failover_still_happens_before_anything_was_handed_over() -> None:
    seen = Seen()
    a, b = Provider(fail=True), Provider("call")
    resp = step_with_tokens(FailoverLLMClient([("a", a), ("b", b)]), "s", [], [], **seen.cb)
    assert resp.text == "ok" and len(seen.calls) == 1 and (a.steps, b.steps) == (1, 1)


def test_no_failover_when_the_callback_itself_raised(monkeypatch) -> None:  # noqa: ANN001
    def boom(call: dict) -> None:
        raise ValueError("listener broke")

    a, _ = _openai(monkeypatch, [_tc(0, "a", "wait", "{}"), _tc(1, "b", "wait", "{"),
                                 RuntimeError("503")])
    b = Provider()
    with pytest.raises(RuntimeError, match="503"):
        FailoverLLMClient([("a", a), ("b", b)]).step("s", MESSAGES, [], on_tool_call=boom)
    assert b.steps == 0


# ---- who gets the callbacks ---------------------------------------------------------------

def test_clients_that_cannot_stream_get_no_callbacks() -> None:
    seen = Seen()
    got: list[dict] = []

    class Local(llm.LocalHTTPClient):
        def step(self, system, messages, tools, *, abort_event=None):  # noqa: ANN001, ANN201
            got.append({"abort_event": abort_event})
            return LLMResponse(text="ok", tool_calls=[{"id": "x", "name": "wait", "input": {}}],
                               raw_content=[], stop_reason="tool_use")

    assert not {"on_tool_call", "on_batch_item"} & set(
        inspect.signature(llm.LocalHTTPClient.step).parameters)
    tokens: list[str] = []
    for c in (Local(), FailoverLLMClient([("l", Local())]), llm.VisionLLM(Local())):
        assert step_with_tokens(c, "s", [], [], on_token=tokens.append, **seen.cb).text == "ok"
    assert len(got) == 3 and seen.log == [] and tokens == ["ok"] * 3


def test_vision_client_passes_the_callbacks_on() -> None:
    seen = Seen()
    step_with_tokens(llm.VisionLLM(Provider("item")), "s", [], [], **seen.cb)
    assert seen.items == [("a", 0, ITEMS[0])]


# ---- the batch rule in the agent loop --------------------------------------------------------

def _run_batch(config: Config, monkeypatch, args: dict,  # noqa: ANN001
               fail_at: int | None = None) -> tuple[list, str, bool]:
    agent = Agent(config, hud=None)
    monkeypatch.setattr(agent.world, "refresh", lambda force=False: {})
    monkeypatch.setattr(agent, "say", lambda text: None)
    monkeypatch.setattr(agent.router, "route",
                        lambda *a, **k: RouteDecision(tier=RouteTier.CLOUD_FRONTIER, reason="t"))
    ran: list = []

    def dispatch(name, a, ctx) -> str:  # noqa: ANN001
        ran.append((name, a))
        return "ERROR: no" if fail_at == len(ran) else "ok"

    monkeypatch.setattr(agent.registry, "dispatch", dispatch)
    out = asyncio.run(agent._execute_call("batch_actions", args, step=1, rid="r"))  # noqa: SLF001
    return ran, out.content, out.error


def _waits(n: int) -> list[dict]:
    return [{"tool": "wait", "args": {"seconds": i}} for i in range(n)]


def test_execute_batch_runs_leading_five_and_reports_the_rest(minimal_config, monkeypatch) -> None:  # noqa: ANN001
    ran, text, error = _run_batch(minimal_config, monkeypatch, {"actions": _waits(7)})
    assert [a["seconds"] for _, a in ran] == [0, 1, 2, 3, 4] and not error
    assert len(text.splitlines()) == 6
    assert text.endswith("2 more actions were not run (at most 5 per batch).")


@pytest.mark.parametrize("args", [
    {"actions": [*_waits(2), "bad", *_waits(1)]},
    {INVALID_ARGS_KEY: _batch(_waits(2))[:-2] + ", oops"}])
def test_execute_batch_with_malformed_tail_runs_the_good_items(minimal_config, monkeypatch, args) -> None:  # noqa: ANN001
    ran, text, error = _run_batch(minimal_config, monkeypatch, args)
    assert len(ran) == 2 and not error
    assert text.endswith("The rest of the batch was malformed and did not run.")


@pytest.mark.parametrize(("args", "runs"), [
    ({"actions": _waits(7)}, 5), ({"actions": _waits(3)}, 3), ({"actions": "x"}, 0),
    ({INVALID_ARGS_KEY: _batch(_waits(2))[:-2] + ", oops"}, 2)])
def test_a_batch_is_described_by_what_it_will_run(args, runs) -> None:  # noqa: ANN001
    assert DEFAULT_REGISTRY.describe_call("batch_actions", args) == f"{runs} actions in a row"


def test_execute_batch_with_a_malformed_first_item_runs_nothing(minimal_config, monkeypatch) -> None:  # noqa: ANN001
    ran, text, error = _run_batch(minimal_config, monkeypatch, {"actions": ["bad", *_waits(1)]})
    assert ran == [] and error and text.startswith("ERROR: ") and "{tool, args}" in text
    ran, text, error = _run_batch(minimal_config, monkeypatch, {INVALID_ARGS_KEY: "{oops"})
    assert ran == [] and error and "not valid JSON" in text


def test_execute_batch_stops_at_the_first_failure(minimal_config, monkeypatch) -> None:  # noqa: ANN001
    ran, text, error = _run_batch(minimal_config, monkeypatch, {"actions": _waits(7)}, fail_at=2)
    assert len(ran) == 2 and error
    assert text.endswith("Stopped after action 2; the rest did not run.")
