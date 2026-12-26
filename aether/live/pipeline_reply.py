"""One reply of the pipeline brain: the model writes, tools run, clauses are spoken.

Two tasks work on it side by side. The writer calls the model and runs its tools; the speaker
turns finished clauses into audio, one at a time. A cut stops both at once.
"""
from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ..core import stop
from ..core.llm import LLM, LLMResponse, TokenGate, image_block, step_with_tokens
from .audio import SAMPLE_RATE, ClauseSplitter
from .brain import INSTRUCTIONS, TOOLS, BrainSink

log = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 4
APOLOGY = "Sorry, I couldn't answer that."
_LAST_TOOLS = ("stop_task", "end_session")     # nothing more is said after these
_OLD_IMAGE = {"type": "text", "text": "[earlier screenshot omitted]"}


def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


@dataclass
class _Clause:
    text: str
    start_ms: float | None = None     # where its audio starts in the reply, once sent


@dataclass
class _Round:
    """One model call: what it said, and the tool calls that finished with their results."""

    clauses: list[_Clause] = field(default_factory=list)
    content: list[Any] | None = None     # the response's own blocks, once it is complete
    results: list[tuple[dict[str, Any], dict[str, Any]]] = field(default_factory=list)

    def assistant_content(self, heard_ms: float | None) -> list[dict[str, Any]]:
        """The blocks to remember. ``heard_ms`` is where the audio was cut, None if it was not."""
        finished = {call["id"]: call for call, _ in self.results}
        blocks = [b for b in self.content or [] if isinstance(b, dict)
                  and (b.get("type") != "tool_use" or b.get("id") in finished)]
        # Some backends leave the calls out, or have them only as text. Such text was never spoken.
        present = {b.get("id") for b in blocks if b.get("type") == "tool_use"}
        blocks += [{"type": "tool_use", "id": id_, "name": call["name"], "input": call["input"]}
                   for id_, call in finished.items() if id_ not in present]
        spoken = self.content is None or (heard_ms is not None and bool(self.clauses))
        unfinished = heard_ms is not None and not finished
        blocks = [b for b in blocks if b.get("type") != "text"
                  or not (spoken or unfinished) and b.get("text", "").strip()]
        if spoken:
            heard = " ".join(c.text for c in self.clauses if heard_ms is None
                             or c.start_ms is not None and c.start_ms < heard_ms)
            if heard:
                at = next((i for i, b in enumerate(blocks) if b["type"] == "tool_use"), len(blocks))
                blocks.insert(at, text_block(heard))
        return blocks if any(b.get("type") in ("text", "tool_use") for b in blocks) else []


class Reply:
    """A reply, from its request until it is done or cut, and what the history keeps of it."""

    def __init__(self, item_id: str, *, client: Any, synthesize: Callable[[str], bytes],
                 sink: BrainSink, prompt: list[dict[str, Any]]) -> None:
        self.item_id = item_id
        self.open = True     # neither done nor cut: it may still report to the sink
        self._client = client
        self._synthesize = synthesize
        self._sink = sink
        self._prompt = prompt     # the screenshot and note that came with the request
        self._rounds: list[_Round] = []
        self._heard_ms: float | None = None     # None: all of it
        self._sent_ms = 0.0
        self._to_speak: asyncio.Queue[_Clause | None] = asyncio.Queue()
        self._tool_call: asyncio.Task[None] | None = None

    def start(self, history: list[dict[str, Any] | Reply]) -> None:
        """Answer ``history``. Returns at once."""
        self._speaker = asyncio.create_task(self._speak())
        self._writer = asyncio.create_task(self._write(history))

    def cut(self, heard_ms: float = math.inf) -> None:
        """End the reply where it is, if it is still open, and remember only the clauses that had
        begun ``heard_ms`` into its audio (by default, all whose audio was sent)."""
        self._heard_ms = heard_ms if self._heard_ms is None else min(self._heard_ms, heard_ms)
        if not self.open:
            return
        self.open = False
        for task in (self._speaker, self._writer):
            if task is not asyncio.current_task():     # which is in a sink method, closing us
                task.cancel()

    def messages(self) -> list[dict[str, Any]]:
        """The reply as model messages, starting with what came with its request."""
        messages = [{"role": "user", "content": self._prompt}] if self._prompt else []
        for round_ in self._rounds:
            if content := round_.assistant_content(self._heard_ms):
                messages.append(LLM.assistant_turn(content))
            if round_.results:
                messages.append({"role": "user", "content": [block for _, block in round_.results]})
        return messages

    def image_holders(self) -> list[list[dict[str, Any]]]:
        """The block lists that may hold a screenshot, oldest first."""
        return [self._prompt, *(block["content"] for round_ in self._rounds
                                for _, block in round_.results if isinstance(block["content"], list))]

    # ---- writing ---------------------------------------------------------------------------

    async def _write(self, history: list[dict[str, Any] | Reply]) -> None:
        try:
            await self._answer(history)
        except Exception:  # noqa: BLE001 - the session waits for the end of the reply
            log.exception("Live reply broke off")
        self._to_speak.put_nowait(None)
        await asyncio.wait({self._speaker})
        text = " ".join(c.text for round_ in self._rounds for c in round_.clauses)
        if self.open and text:
            await self._sink.on_transcript("assistant", text, True)
        if self.open:
            self.open = False
            await self._sink.on_reply_done()

    async def _answer(self, history: list[dict[str, Any] | Reply]) -> None:
        for tool_rounds in range(MAX_TOOL_ROUNDS + 1):
            round_ = _Round()
            self._rounds.append(round_)
            try:
                response = await self._call_model(round_, request_messages([*history, self]))
            except stop.StopRequested:
                log.info("reply ended: stop is set")
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("Live model call failed: %s", exc)
                self._say(round_, APOLOGY)
                return
            round_.content = response.raw_content
            if not response.tool_calls or tool_rounds == MAX_TOOL_ROUNDS:
                # More tools than allowed, or text that is not fit to be spoken.
                if not round_.clauses and (response.tool_calls or response.text.strip()):
                    self._say(round_, APOLOGY)
                return
            if await self._run_tools(round_, response.tool_calls):
                return

    async def _call_model(self, round_: _Round, messages: list[dict[str, Any]]) -> LLMResponse:
        """One model call, its text handed to the speaker clause by clause as it comes."""
        loop = asyncio.get_running_loop()
        splitter = ClauseSplitter()

        def take(text: str) -> None:
            for clause in splitter.feed(text):
                self._say(round_, clause)

        def on_token(text: str) -> None:     # runs in the worker thread
            if not self.open:
                raise stop.StopRequested("The reply was cut.")     # ends the stream
            loop.call_soon_threadsafe(take, text)

        def step() -> LLMResponse:
            gate = TokenGate(on_token)
            response = step_with_tokens(self._client, INSTRUCTIONS, messages, TOOLS,
                                        abort_event=stop.abort_event(), on_token=gate)
            gate.flush()
            return response

        try:
            response = await asyncio.to_thread(step)
        finally:
            await asyncio.sleep(0)     # a quick call can be back before its last `take` has run
        if rest := splitter.flush():
            self._say(round_, rest)
        return response

    async def _run_tools(self, round_: _Round, calls: list[dict[str, Any]]) -> bool:
        """Run the calls in order. Whether one of them ends the reply."""
        last = False
        for call in calls:
            if call["name"] in _LAST_TOOLS:
                last = True
                # The session drops this item's audio from here on, so send no more of it.
                self._heard_ms = math.inf
                self._speaker.cancel()
            # A cut does not stop a call halfway: that could leave a task nobody knows of.
            self._tool_call = asyncio.create_task(self._run_tool(round_, call))
            await asyncio.shield(self._tool_call)
            if call["name"] == "end_session":
                break
        return last

    async def _run_tool(self, round_: _Round, call: dict[str, Any]) -> None:
        output = await self._sink.on_tool_call(call["name"], call["input"])
        result = LLM.tool_results_turn([{"tool_use_id": call["id"], "content": output}])["content"][0]
        if call["name"] == "look_at_screen":
            take_image = getattr(self._sink, "take_tool_image", None)
            png = take_image() if take_image else None
            if png and (image := load_image(png)):
                result["content"] = [text_block(output), image]
        round_.results.append((call, result))

    # ---- speaking --------------------------------------------------------------------------

    def _say(self, round_: _Round, text: str) -> None:
        clause = _Clause(text)
        round_.clauses.append(clause)
        self._to_speak.put_nowait(clause)

    async def _speak(self) -> None:
        while self.open and (clause := await self._to_speak.get()):
            try:
                pcm16 = await asyncio.to_thread(self._synthesize, clause.text)
            except Exception as exc:  # noqa: BLE001 - its text still reaches the user
                log.warning("Live speech synthesis failed: %s", exc)
                continue
            if pcm16:
                clause.start_ms = self._sent_ms
                self._sent_ms += len(pcm16) / (2 * SAMPLE_RATE) * 1000
                await self._sink.on_audio(pcm16, self.item_id)


def load_image(png: str) -> dict[str, Any] | None:
    try:
        return image_block(png)
    except OSError as exc:
        log.warning("Live screenshot could not be read: %s", exc)
        return None


def request_messages(history: Iterable[dict[str, Any] | Reply]) -> list[dict[str, Any]]:
    """The history as the model gets it: roles alternate, as some models insist on, and only the
    newest screenshot is left. Older ones are dropped for good."""
    history = list(history)
    _drop_old_images(history)
    merged: list[dict[str, Any]] = []
    for entry in history:
        for message in entry.messages() if isinstance(entry, Reply) else [entry]:
            if merged and merged[-1]["role"] == message["role"]:
                content = [*_blocks(merged[-1]["content"]), *_blocks(message["content"])]
                merged[-1] = {"role": message["role"], "content": content}
            else:
                merged.append(message)
    return merged


def _drop_old_images(history: list[dict[str, Any] | Reply]) -> None:
    newest_seen = False
    for entry in reversed(history):
        for blocks in reversed(entry.image_holders()) if isinstance(entry, Reply) else ():
            for i in reversed(range(len(blocks))):
                if blocks[i]["type"] == "image":
                    if newest_seen:
                        blocks[i] = dict(_OLD_IMAGE)
                    newest_seen = True


def _blocks(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [text_block(content)] if isinstance(content, str) else content
