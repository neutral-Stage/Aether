"""LLM clients — Anthropic cloud, local HTTP (Ollama/MLX), and vision.

Kept provider-isolated so the router can swap backends per step.
"""
from __future__ import annotations

import inspect
import json
import logging
import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from .batch_stream import BATCH_TOOL, MAX_BATCH, BatchItems, leading_items
from .prompt_context import is_context

log = logging.getLogger(__name__)

# Anthropic fallback model (failover + computer-use); see configs/router.yaml.
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5"


def _check_abort(abort_event: threading.Event | None) -> None:
    if abort_event is not None and abort_event.is_set():
        from .stop import StopRequested
        raise StopRequested("STOP requested — LLM call cancelled.")


def _http_client_for_llm(abort_event: threading.Event | None, *, factory=None):  # noqa: ANN001
    """Create an HTTP client registered for STOP cancellation.

    ``factory`` builds the client; the default is a plain ``httpx.Client`` (the
    OpenAI SDK). The Anthropic SDK 1.x is built on ``httpx2`` and rejects
    ``httpx`` objects, so its callers pass ``anthropic.DefaultHttpxClient``.
    """
    from . import stop as stop_ctl

    if factory is None:
        import httpx

        client = httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0))
    else:
        client = factory()

    def _close() -> None:
        try:
            client.close()
        except Exception:
            pass

    if abort_event is not None:
        stop_ctl.register_http_closer(_close)
    return client, _close


@dataclass
class LLMResponse:
    text: str                       # any assistant text in this turn
    tool_calls: list[dict]          # [{id, name, input}]
    raw_content: list               # original content blocks (to echo back)
    stop_reason: str | None
    backend: str = "anthropic"
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    model: str | None = None        # model id that produced the turn (for pricing)


class LLMBackend(Protocol):
    def step(
        self,
        system: str,
        messages: list[dict],
        tools: list[dict],
        *,
        abort_event: threading.Event | None = None,
    ) -> LLMResponse: ...


TokenCallback = Callable[[str], None]
ToolCallCallback = Callable[[dict], None]              # {"id", "name", "input"}
BatchItemCallback = Callable[[str, int, dict], None]   # (call id, index, {"tool", "args"})


def _names_parameter(step_fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(step_fn).parameters
    except (TypeError, ValueError):
        return False
    # Only an explicit parameter counts: a wrapper taking **kwargs may forward to a
    # step() that doesn't stream.
    return name in params


def accepts_on_token(step_fn: Any) -> bool:
    """Does this step() take on_token= (a streaming backend)?"""
    return _names_parameter(step_fn, "on_token")


def stream_callbacks(step_fn: Any, *, on_token: TokenCallback | None = None,
                     on_tool_call: ToolCallCallback | None = None,
                     on_batch_item: BatchItemCallback | None = None) -> dict[str, Any]:
    """The given callbacks that this step() takes, as keyword arguments for it."""
    given = {"on_token": on_token, "on_tool_call": on_tool_call, "on_batch_item": on_batch_item}
    return {name: callback for name, callback in given.items()
            if callback is not None and _names_parameter(step_fn, name)}


def step_with_tokens(client: Any, system: str, messages: list[dict], tools: list[dict], *,
                     abort_event: threading.Event | None = None,
                     on_token: TokenCallback | None = None,
                     on_tool_call: ToolCallCallback | None = None,
                     on_batch_item: BatchItemCallback | None = None) -> Any:
    """client.step(), streaming to the callbacks when the backend can.

    Backends that can't stream deliver their text as one chunk at the end, and never
    call ``on_tool_call`` or ``on_batch_item``. Giving either of those turns streaming
    on by itself.

    ``on_tool_call(call)`` gets each tool call once it is completely written, and
    ``on_batch_item(call_id, index, item)`` each item of a ``batch_actions`` call that
    ``leading_items`` would run. The calls are a prefix of the response's tool calls, in
    order, each once, with the same id, name and input. A call with invalid JSON is left
    to the response, and so is everything after it.

    All callbacks run on the thread that reads the stream (the one that called step), so
    a slow one holds up the reply. If ``on_tool_call`` or ``on_batch_item`` raises, that
    is logged and neither is called again for this step. Nothing is handed over once
    ``abort_event`` is set. After a hand-over the request is never sent again: a stream
    that then fails raises.
    """
    callbacks = stream_callbacks(client.step, on_token=on_token, on_tool_call=on_tool_call,
                                 on_batch_item=on_batch_item)
    resp = client.step(system, messages, tools, abort_event=abort_event, **callbacks)
    if on_token is not None and "on_token" not in callbacks and getattr(resp, "text", ""):
        on_token(resp.text)
    return resp


@dataclass
class _StreamedCall:
    id: str = ""
    name: str = ""
    arguments: str = ""
    ended: bool = False          # no more of it can come
    handed_over: bool = False
    dropped: bool = False        # fragments came after that
    reader: BatchItems = field(default_factory=BatchItems)   # for a batch_actions call
    read: int = 0                # how much of the arguments the reader has seen
    items_sent: int = 0

    def input(self) -> dict | None:
        """The arguments as the response will carry them; None unless they are a
        complete JSON object."""
        try:
            if self.arguments.strip() and not isinstance(json.loads(self.arguments), dict):
                return None
        except (ValueError, RecursionError):
            return None
        args = _call_input(self.name, self.arguments)
        return None if INVALID_ARGS_KEY in args else args


class _StreamedCalls:
    """Puts the tool calls of one streamed reply together and hands each over as soon as
    it is complete (see ``step_with_tokens`` for what that promises)."""

    def __init__(self, on_tool_call: ToolCallCallback | None,
                 on_batch_item: BatchItemCallback | None,
                 abort_event: threading.Event | None) -> None:
        self._on_tool_call = on_tool_call
        self._on_batch_item = on_batch_item
        self._abort = abort_event
        self._off = on_tool_call is None and on_batch_item is None
        self._calls: dict[int, _StreamedCall] = {}
        # Calls that were (partly) handed over, in that order. They stay in front, and
        # their id no longer changes.
        self._started: list[int] = []

    def __bool__(self) -> bool:
        return bool(self._calls)

    def add(self, index: int, *, id: str = "", name: str = "",  # noqa: A002
            arguments: str = "") -> None:
        """One fragment of the call at ``index``."""
        call = self._calls.setdefault(index, _StreamedCall())
        if call.handed_over:     # what was handed over is what the response says
            if not call.dropped:
                call.dropped = True
                log.debug("Dropped what came for the tool call at index %s after it was handed "
                          "over (does the server reuse the index?).", index)
            return
        if id and index not in self._started:
            call.id = id
        call.name = call.name or name
        call.arguments += arguments
        self._advance()

    def end(self, index: int) -> None:
        """The call at ``index`` is complete."""
        if index in self._calls:
            self._calls[index].ended = True
            self._advance()

    def finish(self) -> list[_StreamedCall]:
        """The stream ended well: hand over what is left; all calls, in their order."""
        for call in self._calls.values():
            call.ended = True
        self._advance()
        return [self._calls[i] for i in self._order()]

    def _order(self) -> list[int]:
        return self._started + sorted(i for i in self._calls if i not in self._started)

    def _advance(self) -> None:
        """Hand over from the front, up to the first call that is not complete."""
        if self._off:
            return
        newest = next(reversed(self._calls), None)
        for index in self._order():
            call = self._calls[index]
            if call.handed_over:
                continue
            if call.name == BATCH_TOOL and self._on_batch_item is not None:
                self._send_items(index, call)
            # A later call has started, so this one is complete. With no arguments yet
            # they may still follow: some servers name all calls first.
            passed = index != newest and bool(call.arguments.strip())
            if not call.name or not (call.ended or passed):
                return
            args = call.input()
            if args is None or not self._start(index, call):
                return
            call.handed_over = True
            self._send(self._on_tool_call, {"id": call.id, "name": call.name, "input": args})

    def _send_items(self, index: int, call: _StreamedCall) -> None:
        items = call.reader.feed(call.arguments[call.read:])
        call.read = len(call.arguments)
        for item in items:
            if call.items_sent == MAX_BATCH or not self._start(index, call):
                return
            self._send(self._on_batch_item, call.id, call.items_sent, item)
            call.items_sent += 1

    def _start(self, index: int, call: _StreamedCall) -> bool:
        """Fix the call's place and id; False when nothing may be handed over any more."""
        if self._abort is not None and self._abort.is_set():
            self._off = True
        if self._off:
            return False
        if index not in self._started:
            call.id = call.id or _made_up_id(len(self._started))
            self._started.append(index)
        return True

    def _send(self, callback: Callable[..., None] | None, *args: Any) -> None:
        if callback is None:
            return
        try:
            callback(*args)
        except Exception:  # noqa: BLE001 - a listener must not cost the user the reply
            log.warning("A tool call listener failed; no more calls are handed over for "
                        "this reply.", exc_info=True)
            self._off = True


class TokenGate:
    """Pass streamed text through, except a turn that is really a tool call written
    as text (JSON or a code fence), which some models emit instead of tool_calls."""

    def __init__(self, sink: TokenCallback) -> None:
        self.sink = sink
        self._head = ""
        self._decided: bool | None = None       # True: pass, False: suppress

    def __call__(self, chunk: str) -> None:
        if not chunk or self._decided is False:
            return
        if self._decided is None:
            self._head += chunk
            stripped = self._head.lstrip()
            if len(stripped) < 3:
                return
            self._decided = not stripped.startswith(("{", "[", "```", "<tool", "<|"))
            if self._decided:
                self.sink(self._head)
            return
        self.sink(chunk)

    def flush(self) -> None:
        """End of turn: release a short held-back head (e.g. "Ok")."""
        if self._decided is None and self._head.strip():
            self.sink(self._head)
        self._decided = self._decided if self._decided is not None else True


# Current Claude models reject sampling parameters (temperature/top_p/top_k)
# with a 400; older ones (Sonnet/Opus 4.6, Haiku 4.5) still accept them. The
# 1.x SDK removed these keywords from messages.create, so they travel in
# extra_body for the models that still honour them.
_NO_SAMPLING_PREFIXES = (
    "claude-sonnet-5", "claude-opus-5", "claude-opus-4-7", "claude-opus-4-8",
    "claude-fable", "claude-mythos",
)


def anthropic_accepts_sampling(model: str) -> bool:
    return not str(model or "").startswith(_NO_SAMPLING_PREFIXES)


def _image_media_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        return "image/jpeg"
    if suffix == ".webp":
        return "image/webp"
    return "image/png"


class LLM:
    """Anthropic Messages API backend (native tool use)."""

    def __init__(self, api_key: str, model: str, max_tokens: int = 1024,
                 temperature: float = 0.0):
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set (see .env.example).")
        self._api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature

    def _sampling(self) -> dict[str, Any]:
        if anthropic_accepts_sampling(self.model):
            return {"extra_body": {"temperature": self.temperature}}
        return {}

    def _create(self, abort_event: threading.Event | None, *,  # noqa: ANN202
                on_token: TokenCallback | None = None,
                on_tool_call: ToolCallCallback | None = None,
                on_batch_item: BatchItemCallback | None = None, **params: Any):
        """One messages call on a STOP-cancellable client (streamed with a callback)."""
        _check_abort(abort_event)
        import anthropic
        from . import stop as stop_ctl

        http_client, closer = _http_client_for_llm(
            abort_event,
            factory=lambda: anthropic.DefaultHttpxClient(
                timeout=anthropic.Timeout(120.0, connect=10.0)),
        )
        try:
            client = anthropic.Anthropic(api_key=self._api_key, http_client=http_client)
            _check_abort(abort_event)
            hand_over = on_tool_call is not None or on_batch_item is not None
            if on_token is None and not hand_over:
                try:
                    return client.messages.create(model=self.model, max_tokens=self.max_tokens,
                                                  **self._sampling(), **params)
                except Exception as e:  # noqa: BLE001
                    if stop_ctl.is_set() or (abort_event is not None and abort_event.is_set()):
                        raise stop_ctl.StopRequested() from e
                    raise
            try:
                with client.messages.stream(model=self.model, max_tokens=self.max_tokens,
                                            **self._sampling(), **params) as stream:
                    if hand_over:
                        return _read_anthropic_stream(
                            stream, on_token,
                            _StreamedCalls(on_tool_call, on_batch_item, abort_event), abort_event)
                    for text in stream.text_stream:
                        _check_abort(abort_event)
                        on_token(text)
                    return stream.get_final_message()
            except Exception as e:  # noqa: BLE001
                if stop_ctl.is_set() or (abort_event is not None and abort_event.is_set()):
                    raise stop_ctl.StopRequested() from e
                raise
        finally:
            stop_ctl.unregister_http_closer(closer)
            try:
                http_client.close()
            except Exception:
                pass

    def step(
        self,
        system: str,
        messages: list[dict],
        tools: list[dict],
        *,
        abort_event: threading.Event | None = None,
        on_token: TokenCallback | None = None,
        on_tool_call: ToolCallCallback | None = None,
        on_batch_item: BatchItemCallback | None = None,
    ) -> LLMResponse:
        """One model turn. `messages` is the running Anthropic message list."""
        resp = self._create(abort_event, on_token=on_token, on_tool_call=on_tool_call,
                            on_batch_item=on_batch_item, system=system, tools=tools,
                            messages=messages)
        text_parts: list[str] = []
        tool_calls: list[dict] = []
        for block in resp.content:
            btype = getattr(block, "type", None)
            if btype == "text":
                text_parts.append(block.text)
            elif btype == "tool_use":
                args = dict(block.input or {})
                if on_tool_call is None and on_batch_item is None:   # else read from the text
                    args = _call_input(block.name, args)
                tool_calls.append({"id": block.id, "name": block.name, "input": args})
        in_tok, out_tok = _usage_from_anthropic(resp)
        return LLMResponse(
            model=self.model,
            text="\n".join(text_parts).strip(),
            tool_calls=tool_calls,
            raw_content=[_block_dict(b) for b in resp.content],
            stop_reason=resp.stop_reason,
            backend="anthropic",
            input_tokens=in_tok,
            output_tokens=out_tok,
        )

    def analyze_image(self, image_path: str, prompt: str) -> str:
        """Send a screenshot to Claude vision."""
        import base64

        p = Path(image_path)
        data = base64.standard_b64encode(p.read_bytes()).decode("ascii")
        resp = self._create(None, messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {
                    "type": "base64", "media_type": _image_media_type(p), "data": data,
                }},
                {"type": "text", "text": prompt},
            ],
        }])
        parts = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
        return "\n".join(parts).strip()

    @staticmethod
    def assistant_turn(content: Any) -> dict:
        return {"role": "assistant", "content": content}

    @staticmethod
    def tool_results_turn(results: list[dict]) -> dict:
        """results: [{tool_use_id, content}] -> a user turn with tool_result blocks."""
        return assistant_tool_results_turn(results)


def _read_anthropic_stream(stream: Any, on_token: TokenCallback | None, calls: _StreamedCalls,
                           abort_event: threading.Event | None) -> Any:
    """Read the events of a messages stream to its final message, feeding ``calls``."""
    indexes: list[int] = []      # content blocks that are tool calls
    written: set[int] = set()    # those whose arguments came as text
    for event in stream:
        _check_abort(abort_event)
        if event.type == "content_block_start" and event.content_block.type == "tool_use":
            indexes.append(event.index)
            calls.add(event.index, id=event.content_block.id, name=event.content_block.name)
        elif event.type == "content_block_delta" and event.delta.type == "input_json_delta":
            if event.index in indexes and event.delta.partial_json:
                written.add(event.index)
                calls.add(event.index, arguments=event.delta.partial_json)
        elif event.type == "content_block_delta" and event.delta.type == "text_delta":
            if on_token is not None:
                on_token(event.delta.text)
        elif event.type == "content_block_stop" and event.index in indexes:
            whole = event.content_block.input
            if whole and event.index not in written:     # sent in one piece with the start
                calls.add(event.index, arguments=json.dumps(whole))
            calls.end(event.index)
    message = stream.get_final_message()
    # The SDK fills the end of cut-off arguments in by guessing. A batch must run what the
    # reader found in the text, so its input comes from the text here too.
    for index, call in zip(sorted(indexes), calls.finish()):
        if call.arguments.strip() and (call.handed_over or call.name == BATCH_TOOL):
            message.content[index].input = _call_input(call.name, call.arguments)
    return message


def _block_dict(block: Any) -> Any:
    """SDK content block -> plain dict, so history is JSON-safe and prunable."""
    if isinstance(block, dict):
        return block
    dump = getattr(block, "model_dump", None)
    if callable(dump):
        try:
            return dump(mode="json", exclude_none=True)
        except Exception:  # noqa: BLE001 — echo the object back unchanged
            return block
    return block


def image_block(path: str) -> dict:
    """A base64 Anthropic image block for a PNG/JPEG on disk."""
    import base64

    p = Path(path)
    return {"type": "image", "source": {
        "type": "base64", "media_type": _image_media_type(p),
        "data": base64.standard_b64encode(p.read_bytes()).decode("ascii"),
    }}


def assistant_tool_results_turn(results: list[dict]) -> dict:
    """Anthropic-format tool results turn (shared across backends).

    A result may carry ``images`` (paths). Each image is sent with its
    geometry label (pixel size, display, cursor) so coordinates the model
    reads off it can be mapped back to screen points.
    """
    blocks = []
    for r in results:
        images = [i for i in (r.get("images") or []) if i and Path(i).exists()]
        if not images:
            blocks.append({"type": "tool_result", "tool_use_id": r["tool_use_id"],
                           "content": r["content"]})
            continue
        from ..perception import screen

        content: list[dict] = [{"type": "text", "text": str(r["content"])}]
        for img in images:
            content.append({"type": "text", "text": screen.image_label(img)})
            content.append(image_block(img))
        blocks.append({"type": "tool_result", "tool_use_id": r["tool_use_id"],
                       "content": content})
    return {"role": "user", "content": blocks}


def tool_result_text(block: dict) -> str:
    """The text of a tool_result block, whether its content is a str or blocks."""
    content = block.get("content", "")
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content
                         if isinstance(c, dict) and c.get("type") == "text")
    return str(content)


def tool_result_images(block: dict) -> list[dict]:
    content = block.get("content")
    if not isinstance(content, list):
        return []
    return [c for c in content if isinstance(c, dict) and c.get("type") == "image"]


_OMITTED = {"type": "text", "text": "[earlier screenshot omitted]"}
_COLLAPSED_MARK = "chars of older output collapsed"


def _tool_results(messages: list[dict]) -> list[tuple[int, dict]]:
    """(message index, tool_result block) in conversation order."""
    out = []
    for i, msg in enumerate(messages):
        if msg.get("role") == "user" and isinstance(msg.get("content"), list):
            out += [(i, b) for b in msg["content"]
                    if isinstance(b, dict) and b.get("type") == "tool_result"]
    return out


def collapse_tool_results(messages: list[dict], budget_chars: int, keep_recent: int = 6) -> int:
    """Shrink the oldest tool results once their text passes ``budget_chars``.

    Long runs accumulate screen dumps and command output; the model needs the
    recent ones verbatim and only the gist of the old ones. Each collapsed
    result keeps its first line. The newest ``keep_recent`` results are never
    touched. Returns how many results were collapsed.
    """
    if budget_chars <= 0:
        return 0
    results = _tool_results(messages)
    total = sum(len(tool_result_text(b)) for _, b in results)
    collapsed = 0
    for _, block in results[:max(0, len(results) - keep_recent)]:
        if total <= budget_chars:
            break
        text = tool_result_text(block)
        if _COLLAPSED_MARK in text or len(text) < 400:
            continue
        head = text.strip().splitlines()[0][:200] if text.strip() else ""
        stub = f"{head}\n[{len(text)} {_COLLAPSED_MARK} to save context]"
        content = block.get("content")
        if isinstance(content, list):   # keep any image (pruned separately)
            block["content"] = [{"type": "text", "text": stub},
                                *[c for c in content if isinstance(c, dict)
                                  and c.get("type") != "text"]]
        else:
            block["content"] = stub
        total -= len(text) - len(stub)
        collapsed += 1
    return collapsed


def prune_images(messages: list[dict], keep: int = 2) -> int:
    """Keep only the newest ``keep`` images in tool results; returns how many were dropped.

    Screenshots are ~1-2K tokens each; old ones only cost money and attention.
    """
    seen = dropped = 0
    for msg in reversed(messages):
        if msg.get("role") != "user" or not isinstance(msg.get("content"), list):
            continue
        for block in reversed(msg["content"]):
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            content = block.get("content")
            if not isinstance(content, list):
                continue
            for i in range(len(content) - 1, -1, -1):
                c = content[i]
                if isinstance(c, dict) and c.get("type") == "image":
                    seen += 1
                    if seen > keep:
                        content[i] = dict(_OMITTED)
                        dropped += 1
    return dropped


def _stream_chat(client: Any, kwargs: dict[str, Any],
                 on_token: TokenCallback | None,
                 abort_event: threading.Event | None = None,
                 on_tool_call: ToolCallCallback | None = None,
                 on_batch_item: BatchItemCallback | None = None,
                 ) -> tuple[str, list[dict], str | None, Any]:
    """Stream a chat completion: (text, tool calls, finish reason, usage holder)."""
    try:
        stream = client.chat.completions.create(**kwargs, stream=True,
                                                stream_options={"include_usage": True})
    except Exception as e:  # noqa: BLE001 — some servers reject stream_options
        if "stream_options" not in str(e):
            raise
        stream = client.chat.completions.create(**kwargs, stream=True)
    text: list[str] = []
    calls = _StreamedCalls(on_tool_call, on_batch_item, abort_event)
    finish: str | None = None
    usage = None
    for chunk in stream:
        if abort_event is not None and abort_event.is_set():
            try:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
            _check_abort(abort_event)
        if getattr(chunk, "usage", None) is not None:
            usage = chunk
        for ch in getattr(chunk, "choices", None) or []:
            delta = ch.delta
            if getattr(delta, "content", None):
                text.append(delta.content)
                if on_token is not None and not calls:
                    on_token(delta.content)
            for tc in getattr(delta, "tool_calls", None) or []:
                fn = getattr(tc, "function", None)
                calls.add(int(getattr(tc, "index", 0) or 0), id=getattr(tc, "id", None) or "",
                          name=getattr(fn, "name", None) or "",
                          arguments=getattr(fn, "arguments", None) or "")
            if getattr(ch, "finish_reason", None):
                finish = ch.finish_reason
    done = [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in calls.finish()]
    return "".join(text), done, finish, usage


class OpenAICompatibleClient:
    """OpenAI Chat Completions API (OpenAI, OpenRouter, Groq, Fireworks, Kilo, Kie, Z.ai, …)."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        max_tokens: int = 1024,
        temperature: float = 0.0,
        backend_name: str = "openai_compatible",
        extra_headers: dict[str, str] | None = None,
        images: bool = True,
    ):
        if not api_key:
            raise RuntimeError("API key is not set for OpenAI-compatible provider.")
        from openai import OpenAI

        self.model = model
        # False for text-only models (router.yaml `images: false`): screenshots
        # in tool results are replaced by a note instead of a request the
        # provider would reject.
        self.supports_images = images
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.backend = backend_name
        headers = extra_headers or {}
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._extra_headers = headers
        self._client = OpenAI(api_key=api_key, base_url=self._base_url, default_headers=headers)

    def step(
        self,
        system: str,
        messages: list[dict],
        tools: list[dict],
        *,
        abort_event: threading.Event | None = None,
        on_token: TokenCallback | None = None,
        on_tool_call: ToolCallCallback | None = None,
        on_batch_item: BatchItemCallback | None = None,
    ) -> LLMResponse:
        """One model turn. With a callback the reply streams: text and finished tool calls
        are passed on as they arrive, and STOP closes the stream."""
        _check_abort(abort_event)
        from openai import OpenAI
        from . import stop as stop_ctl

        http_client, closer = _http_client_for_llm(abort_event)
        try:
            client = OpenAI(
                api_key=self._api_key,
                base_url=self._base_url,
                default_headers=self._extra_headers,
                http_client=http_client,
            )
            oai_messages = _anthropic_messages_to_openai(
                system, messages, images=self.supports_images)
            oai_tools = _anthropic_tools_to_openai(tools) if tools else None
            kwargs: dict[str, Any] = {
                "model": self.model,
                "messages": oai_messages,
                "max_tokens": self.max_tokens,
                "temperature": self.temperature,
            }
            if oai_tools:
                kwargs["tools"] = oai_tools
                kwargs["tool_choice"] = "auto"
            _check_abort(abort_event)
            if on_token is not None or on_tool_call is not None or on_batch_item is not None:
                try:
                    text, calls, finish, usage = _stream_chat(
                        client, kwargs, on_token, abort_event=abort_event,
                        on_tool_call=on_tool_call, on_batch_item=on_batch_item)
                except Exception as e:  # noqa: BLE001
                    if stop_ctl.is_set() or (abort_event is not None and abort_event.is_set()):
                        raise stop_ctl.StopRequested() from e
                    raise
            else:
                try:
                    resp = client.chat.completions.create(**kwargs)
                except Exception as e:  # noqa: BLE001
                    if stop_ctl.is_set() or (abort_event is not None and abort_event.is_set()):
                        raise stop_ctl.StopRequested() from e
                    raise
                choice = resp.choices[0]
                text = choice.message.content or ""
                calls = [{"id": tc.id, "name": tc.function.name,
                          "arguments": tc.function.arguments}
                         for tc in choice.message.tool_calls or []]
                finish = choice.finish_reason
                usage = resp
        finally:
            stop_ctl.unregister_http_closer(closer)
            try:
                http_client.close()
            except Exception:
                pass
        return self._response(text, calls, finish, usage, tools)

    def _response(self, text: str, calls: list[dict], finish: str | None, usage: Any,
                  tools: list[dict]) -> LLMResponse:
        tool_calls: list[dict] = []
        raw_blocks: list[dict] = []
        if text:
            raw_blocks.append({"type": "text", "text": text})
        for i, tc in enumerate(calls):
            name = tc.get("name") or ""
            call = {"id": tc.get("id") or _made_up_id(i), "name": name,
                    "input": _call_input(name, tc.get("arguments") or "")}
            tool_calls.append(call)
            raw_blocks.append({"type": "tool_use", **call})
        if not tool_calls and text and tools:
            # Some models (GLM included, now and then) write the call as JSON in
            # the reply instead of using tool_calls. Accept it for known tools.
            known = {t.get("name") for t in tools}
            for call in _parse_tool_calls_from_text(text):
                if call["name"] in known:
                    tool_calls.append(call)
                    raw_blocks.append({"type": "tool_use", **call})
        stop = finish or "end_turn"
        if tool_calls and stop in ("tool_calls", "stop"):
            stop = "tool_use"
        in_tok, out_tok = _usage_from_openai(usage) if usage is not None else (None, None)
        return LLMResponse(
            model=self.model,
            text=text if not tool_calls else "",
            tool_calls=tool_calls,
            raw_content=raw_blocks,
            stop_reason=stop,
            backend=self.backend,
            input_tokens=in_tok,
            output_tokens=out_tok,
        )

    def analyze_image(self, image_path: str, prompt: str) -> str:
        import base64
        from pathlib import Path as P

        media_type = "image/png"
        p = P(image_path)
        if p.suffix.lower() in (".jpg", ".jpeg"):
            media_type = "image/jpeg"
        data = base64.standard_b64encode(p.read_bytes()).decode("ascii")
        resp = self._client.chat.completions.create(
            model=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {
                        "url": f"data:{media_type};base64,{data}",
                    }},
                ],
            }],
        )
        return (resp.choices[0].message.content or "").strip()


class GoogleGeminiClient(OpenAICompatibleClient):
    """Gemini via Google's OpenAI-compatible endpoint (no extra SDK required)."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-2.0-flash",
        max_tokens: int = 1024,
        temperature: float = 0.0,
    ):
        super().__init__(
            api_key=api_key,
            model=model,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            max_tokens=max_tokens,
            temperature=temperature,
            backend_name="google",
        )


class LocalHTTPClient:
    """Ollama / llama.cpp / MLX HTTP chat API with tool-use parsing.

    Expects OpenAI-style or Ollama /api/chat responses. Tool calls are parsed
    from JSON blocks in the model text when native tool_use is unavailable.
    """

    failure_log_level = logging.WARNING

    def __init__(
        self,
        endpoint: str = "http://localhost:11434/api/chat",
        model: str = "llama3.2:3b",
        max_tokens: int = 512,
        temperature: float = 0.0,
        timeout: float = 30.0,
        native_tools: bool = False,
    ):
        self.endpoint = endpoint.rstrip("/")
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.timeout = timeout
        self.native_tools = native_tools
        self._available: bool | None = None

    def available(self) -> bool:
        if self._available is not None:
            return self._available
        try:
            import urllib.request
            # Ollama tags endpoint for health check
            base = self.endpoint.split("/api/")[0]
            req = urllib.request.Request(f"{base}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=3) as resp:
                self._available = resp.status == 200
        except Exception:
            self._available = False
        return self._available

    def step(
        self,
        system: str,
        messages: list[dict],
        tools: list[dict],
        *,
        abort_event: threading.Event | None = None,
    ) -> LLMResponse:
        _check_abort(abort_event)
        import urllib.request

        ollama_messages = [{"role": "system", "content": system}]
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content")
            if isinstance(content, list):
                text_parts = []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "tool_result":
                            text_parts.append(f"[tool result]: {tool_result_text(block)}")
                        elif block.get("type") == "text":
                            text_parts.append(block.get("text", ""))
                    else:
                        text_parts.append(str(block))
                ollama_messages.append({"role": role, "content": "\n".join(text_parts)})
            else:
                ollama_messages.append({"role": role, "content": str(content)})

        payload = {
            "model": self.model,
            "messages": ollama_messages,
            "stream": False,
            "options": {"temperature": self.temperature, "num_predict": self.max_tokens},
        }
        if self.native_tools and tools:
            payload["tools"] = _anthropic_tools_to_openai(tools)
        else:
            tool_hint = _format_tools_for_local(tools)
            if tool_hint:
                ollama_messages[0]["content"] += "\n\n" + tool_hint

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.endpoint,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            _check_abort(abort_event)
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            log.log(self.failure_log_level, "Local model call failed: %s", e)
            raise RuntimeError(f"Local model unavailable: {e}") from e

        text = ""
        if "message" in body:
            text = body["message"].get("content", "") or ""
        elif "choices" in body:
            text = body["choices"][0]["message"].get("content", "") or ""

        tool_calls = _parse_ollama_tool_calls(body) if self.native_tools else []
        if not tool_calls:
            tool_calls = _parse_tool_calls_from_text(text)
        raw = [{"type": "text", "text": text}] if text else []
        in_tok, out_tok = _usage_from_ollama(body)
        return LLMResponse(
            model=self.model,
            text=text if not tool_calls else "",
            tool_calls=tool_calls,
            raw_content=raw,
            stop_reason="tool_use" if tool_calls else "end_turn",
            backend="local_http",
            input_tokens=in_tok,
            output_tokens=out_tok,
        )


def _model_image(image_path: str) -> tuple[str, str]:
    """A model-sized copy of a screenshot plus its geometry label.

    OCR runs on the full-resolution capture; the model gets a copy capped at
    the calibrated long edge, labelled with its pixel size and display so the
    model's coordinates can be mapped back to screen points.
    """
    from ..perception import screen

    try:
        edge = int(screen.grounding_settings().get("max_image_edge") or 0)
        path = screen.resized_copy(image_path, edge) if edge else image_path
    except Exception:  # noqa: BLE001 — never block vision on resizing
        path = image_path
    return path, screen.image_label(path)


class VisionLLM:
    """Vision path: OCR first, optional cloud VLM via the frontier client."""

    def __init__(
        self,
        cloud_llm: Any,
        ocr_only: bool = False,
        vlm_endpoint: str | None = None,
        vlm_model: str | None = None,
        min_region_confidence: float = 0.3,
        text_heavy_char_threshold: int = 200,
        text_coverage_threshold: float = 0.05,
    ):
        self.cloud = cloud_llm
        self.ocr_only = ocr_only
        self.vlm_endpoint = vlm_endpoint
        self.vlm_model = vlm_model
        self.min_region_confidence = min_region_confidence
        self.text_heavy_char_threshold = text_heavy_char_threshold
        self.text_coverage_threshold = text_coverage_threshold
        self._last_vision_context: str = ""
        self.last_content_class: str = "unknown"

    @property
    def last_vision_context(self) -> str:
        return self._last_vision_context

    def step(
        self,
        system: str,
        messages: list[dict],
        tools: list[dict],
        *,
        abort_event: threading.Event | None = None,
        on_token: TokenCallback | None = None,
        on_tool_call: ToolCallCallback | None = None,
        on_batch_item: BatchItemCallback | None = None,
    ) -> LLMResponse:
        # Vision tier still uses cloud for reasoning; OCR context is injected upstream
        return step_with_tokens(self.cloud, system, messages, tools, abort_event=abort_event,
                                on_token=on_token, on_tool_call=on_tool_call,
                                on_batch_item=on_batch_item)

    def analyze_screenshot(self, image_path: str, prompt: str | None = None) -> str:
        from ..perception import ocr as ocr_mod

        formatted, regions, (w, h) = ocr_mod.recognize(image_path)
        content = ocr_mod.classify_screen_content(
            regions, w, h,
            min_conf=self.min_region_confidence,
            char_threshold=self.text_heavy_char_threshold,
            coverage_threshold=self.text_coverage_threshold,
        )
        self.last_content_class = content["label"]
        parts = [f"Screenshot: {image_path}", formatted]

        text_heavy = content["label"] == "text_heavy"
        if self.ocr_only or text_heavy:
            self._last_vision_context = "\n".join(parts)
            return self._last_vision_context

        if self.vlm_endpoint and self.vlm_model:
            try:
                vlm = self._call_vlm_http(image_path, prompt or "Describe the UI.")
                parts.append(f"VLM analysis:\n{vlm}")
            except Exception as e:
                parts.append(f"VLM error: {e}")
        else:
            try:
                analyze = getattr(self.cloud, "analyze_image", None)
                if callable(analyze):
                    model_path, label = _model_image(image_path)
                    ask = prompt or ("Describe visible UI elements, buttons, and text. "
                                     "Be concise and actionable.")
                    analysis = analyze(model_path, f"{label}\n\n{ask}" if label else ask)
                else:
                    analysis = ""
                if analysis:
                    parts.append(f"Vision analysis:\n{analysis}")
            except Exception as e:
                parts.append(f"Cloud vision error: {e}")

        self._last_vision_context = "\n".join(parts)
        return self._last_vision_context

    def _call_vlm_http(self, image_path: str, prompt: str) -> str:
        import base64
        import urllib.request

        data_b64 = base64.standard_b64encode(Path(image_path).read_bytes()).decode()
        payload = {
            "model": self.vlm_model,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data_b64}"}},
                ],
            }],
            "max_tokens": 1024,
        }
        endpoint = self.vlm_endpoint.rstrip("/")
        if not endpoint.endswith("/chat/completions"):
            endpoint = endpoint + "/v1/chat/completions"
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = json.loads(resp.read().decode())
        return body["choices"][0]["message"]["content"]


def _usage_from_anthropic(resp: Any) -> tuple[int | None, int | None]:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return (None, None)
    return (getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None))


def _usage_from_openai(resp: Any) -> tuple[int | None, int | None]:
    usage = getattr(resp, "usage", None)
    if usage is None:
        return (None, None)
    return (getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None))


def _usage_from_ollama(body: dict) -> tuple[int | None, int | None]:
    if not isinstance(body, dict):
        return (None, None)
    if "prompt_eval_count" in body or "eval_count" in body:
        return (body.get("prompt_eval_count"), body.get("eval_count"))
    usage = body.get("usage")
    if isinstance(usage, dict):
        return (usage.get("prompt_tokens"), usage.get("completion_tokens"))
    return (None, None)


def _format_tools_for_local(tools: list[dict]) -> str:
    if not tools:
        return ""
    lines = ["Available tools — respond with a JSON object ONLY when calling a tool:",
             '{"tool": "<name>", "input": {...}}']
    for t in tools[:20]:
        lines.append(f"- {t.get('name')}: {t.get('description', '')[:120]}")
    return "\n".join(lines)


def _parse_tool_calls_from_text(text: str) -> list[dict]:
    """Extract tool call JSON from local model free text."""
    tool_calls: list[dict] = []
    # Try fenced JSON
    for match in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL):
        tc = _json_to_tool_call(match.group(1))
        if tc:
            tool_calls.append(tc)
    if tool_calls:
        return tool_calls
    # Bare JSON object with "tool" key
    for match in re.finditer(r"\{[^{}]*\"tool\"\s*:\s*\"[^\"]+\"[^{}]*\}", text):
        tc = _json_to_tool_call(match.group(0))
        if tc:
            tool_calls.append(tc)
    return tool_calls


def _parse_ollama_tool_calls(body: dict) -> list[dict]:
    """Parse Ollama native message.tool_calls into [{id, name, input}]."""
    msg = body.get("message") if isinstance(body, dict) else None
    if not isinstance(msg, dict):
        return []
    calls: list[dict] = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function") if isinstance(tc, dict) else None
        if not isinstance(fn, dict):
            continue
        calls.append({
            "id": f"local_{uuid.uuid4().hex[:12]}",
            "name": fn.get("name", ""),
            "input": _call_input(fn.get("name", ""), fn.get("arguments")),
        })
    return calls


INVALID_ARGS_KEY = "__invalid_arguments__"
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


def repair_json_args(raw: Any) -> dict | None:
    """Tool-call arguments as a dict, tolerating common model slips: code
    fences, prose around the object, trailing commas, double encoding.
    None when nothing parses (the caller reports it back to the model)."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    text = str(raw).strip()
    if not text:
        return {}
    candidates = [text]
    fenced = re.search(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    if fenced:
        candidates.append(fenced.group(1))
    lo, hi = text.find("{"), text.rfind("}")
    if 0 <= lo < hi:
        candidates.append(text[lo:hi + 1])
    candidates += [_TRAILING_COMMA_RE.sub(r"\1", c) for c in list(candidates)]
    for c in candidates:
        try:
            obj = json.loads(c)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, str):
            try:
                obj = json.loads(obj)
            except json.JSONDecodeError:
                continue
        if isinstance(obj, dict):
            return obj
    return None


def _args_or_marker(raw: Any) -> dict:
    args = repair_json_args(raw)
    return args if args is not None else {INVALID_ARGS_KEY: str(raw)[:500]}


def _call_input(name: str, raw: Any) -> dict:
    """The input of the call ``name`` from its argument text.

    A batch runs its good leading items even when the rest is broken, and may have
    started them while the text streamed. So where repairing the text does not give
    those same items first, the marker keeps the whole text for ``leading_items``.
    """
    if name != BATCH_TOOL:
        return _args_or_marker(raw)
    args = repair_json_args(raw)
    if args is not None and INVALID_ARGS_KEY in args:
        # The model wrote the marker itself (it can see one in the history). The text
        # inside it is not the batch; the real top-level ``actions`` are.
        return {INVALID_ARGS_KEY: raw if isinstance(raw, str) else json.dumps(raw)}
    if not isinstance(raw, str):
        return args if args is not None else _args_or_marker(raw)
    items, _ = leading_items(raw)
    if args is None or leading_items(args)[0][:len(items)] != items:
        return {INVALID_ARGS_KEY: raw}
    return args


def _made_up_id(position: int) -> str:
    """For the call at ``position`` in the reply, when the server sent no id."""
    return f"call_{position}"


def _json_to_tool_call(raw: str) -> dict | None:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    name = obj.get("tool") or obj.get("name")
    if not name:
        return None
    return {
        "id": f"local_{uuid.uuid4().hex[:12]}",
        "name": name,
        "input": _call_input(name, dict(obj.get("input") or obj.get("arguments") or {})),
    }


def _anthropic_tools_to_openai(tools: list[dict]) -> list[dict]:
    oai_tools: list[dict] = []
    for tool in tools:
        oai_tools.append({
            "type": "function",
            "function": {
                "name": tool.get("name", ""),
                "description": tool.get("description", ""),
                "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
            },
        })
    return oai_tools


def _anthropic_messages_to_openai(system: str, messages: list[dict], *,
                                  images: bool = True) -> list[dict]:
    oai: list[dict] = []
    pending_images: list[dict] = []
    if system:
        oai.append({"role": "system", "content": system})
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content")
        if role == "assistant":
            if isinstance(content, list):
                text_parts: list[str] = []
                tool_calls: list[dict] = []
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "text":
                        text_parts.append(str(block.get("text", "")))
                    elif btype == "tool_use":
                        tool_calls.append({
                            "id": block.get("id", f"call_{uuid.uuid4().hex[:8]}"),
                            "type": "function",
                            "function": {
                                "name": block.get("name", ""),
                                "arguments": json.dumps(block.get("input") or {}),
                            },
                        })
                assistant: dict[str, Any] = {"role": "assistant"}
                if text_parts:
                    assistant["content"] = "\n".join(text_parts)
                elif tool_calls:
                    assistant["content"] = None
                else:
                    assistant["content"] = ""
                if tool_calls:
                    assistant["tool_calls"] = tool_calls
                oai.append(assistant)
            else:
                oai.append({"role": "assistant", "content": str(content)})
            continue
        if role == "user" and isinstance(content, list):
            # Plain user content (text and images, e.g. a talk question with a
            # screenshot) becomes ONE multimodal message, in its original order.
            user_parts: list[dict] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    oai.append({
                        "role": "tool",
                        "tool_call_id": block.get("tool_use_id", ""),
                        "content": tool_result_text(block),
                    })
                    pending_images.extend(tool_result_images(block))
                elif block.get("type") == "text":
                    user_parts.append({"type": "text", "text": str(block.get("text", ""))})
                elif block.get("type") == "image":
                    src = block.get("source") or {}
                    if images:
                        user_parts.append({"type": "image_url", "image_url": {
                            "url": f"data:{src.get('media_type', 'image/png')};base64,"
                                   f"{src.get('data', '')}"}})
                    else:
                        user_parts.append({"type": "text", "text": "[image omitted: this "
                                                                   "model cannot see images]"})
            # Other text goes before the screenshots of the tool results. The step's context
            # goes after them: it is new every time, and a local model reads again whatever
            # comes after it. In their message, as some chat templates want roles to alternate.
            context = user_parts.pop()["text"] if pending_images and is_context(content[-1]) \
                else ""
            if user_parts:
                if all(p["type"] == "text" for p in user_parts):
                    oai.append({"role": "user",
                                "content": "\n".join(p["text"] for p in user_parts)})
                else:
                    oai.append({"role": "user", "content": user_parts})
            if pending_images and not images:
                note = (f"[{len(pending_images)} screenshot(s) omitted: this model cannot see "
                        "images. Use get_screen_context or analyze_screen for text.]")
                oai.append({"role": "user",
                            "content": f"{note}\n\n{context}" if context else note})
                pending_images = []
            if pending_images:
                # Tool messages are text-only on OpenAI-compatible APIs, so the
                # screenshots follow as one user message after the tool results.
                parts: list[dict] = [{"type": "text",
                                      "text": "Images returned by the tool calls above:"}]
                for img in pending_images:
                    src = img.get("source") or {}
                    parts.append({"type": "image_url", "image_url": {
                        "url": f"data:{src.get('media_type', 'image/png')};base64,{src.get('data', '')}",
                    }})
                if context:
                    parts.append({"type": "text", "text": context})
                oai.append({"role": "user", "content": parts})
                pending_images = []
            continue
        oai.append({"role": role, "content": str(content)})
    return oai
