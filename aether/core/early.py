"""Runs the tool calls of a reply while the model is still writing the rest of it.

The client hands over each finished tool call, and each finished item of a ``batch_actions``
call (``llm.step_with_tokens``). ``EarlyExecutor`` runs them in the order written, one at a
time. What runs early is always a prefix of what the agent loop would run, and the loop takes
the outcomes from here, so nothing runs twice and nothing runs that would not have run.
"""
from __future__ import annotations

import asyncio
import copy
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .batch_stream import BATCH_TOOL, MAX_BATCH
from .orchestrator import BATCHABLE_TOOLS, CallOutcome, batch_items

log = logging.getLogger(__name__)

# These wait for the whole reply, and so does everything after them. The items of a batch are
# handed over one by one before the batch_actions call itself.
NEVER_EARLY = frozenset({"finish", "ask_user", "make_tool", BATCH_TOOL})

# What a call has as its outcome from the moment it begins until it ends.
_BEGAN = CallOutcome("ERROR: this began, but how it ended is not known. Look at the current "
                     "state before you do it again.", error=True)


@dataclass
class _HandedOver:
    """One call of the reply, as far as the client handed it over."""

    id: str
    name: str
    input: dict | None = None        # None: a batch of which only items came so far
    items: list[dict] = field(default_factory=list)
    outcome: CallOutcome | None = None
    batch_items: list[tuple[dict, CallOutcome]] = field(default_factory=list)   # those that ran


class EarlyExecutor:
    """For one step. The two callbacks run on the client's thread and only queue; everything
    else runs on the event loop. That is also where a call is started and where the executor
    is closed, so after ``cancel`` or ``finish`` nothing can start any more."""

    def __init__(self, execute: Callable[..., Awaitable[CallOutcome]], *,
                 loop: asyncio.AbstractEventLoop, step: int, rid: str) -> None:
        self._execute = execute
        self._loop = loop
        self._step = step
        self._rid = rid
        self._handed_over: list[_HandedOver] = []
        self._queue: deque[tuple[_HandedOver, dict | None]] = deque()   # (call, batch item)
        self._closed = False
        self._started = False
        self._worker: asyncio.Task[None] | None = None
        self._error: BaseException | None = None
        # The reply ends with what was handed over: the loop must run nothing more of it.
        self.cut_off = False

    # ---- from the client's thread ----------------------------------------------------

    # What comes is written down even when nothing starts any more: ``received`` needs it.

    def on_tool_call(self, call: dict) -> None:
        known = next((c for c in self._handed_over if c.id == call["id"]), None)
        if known is not None and known.name == call["name"] and known.input is None:
            known.input = call["input"]     # the batch whose items came before
        elif known is not None:
            log.warning("The model sent the call id %s twice.", call["id"])
            self._closed = True
            return
        else:
            known = _HandedOver(call["id"], call["name"], call["input"])
            self._handed_over.append(known)
        self._enqueue(known, None)

    def on_batch_item(self, call_id: str, index: int, item: dict) -> None:
        batch = next((c for c in self._handed_over if c.id == call_id), None)
        if batch is None:
            batch = _HandedOver(call_id, BATCH_TOOL)
            self._handed_over.append(batch)
        if batch.input is not None or index != len(batch.items):
            log.warning("Item %s of batch %s came out of order.", index, call_id)
            self._closed = True
            return
        batch.items.append(item)
        self._enqueue(batch, item)

    def _enqueue(self, call: _HandedOver, item: dict | None) -> None:
        if self._closed:
            return
        self._queue.append((call, item))
        self._loop.call_soon_threadsafe(self._wake)

    # ---- on the event loop -----------------------------------------------------------

    def _wake(self) -> None:
        if self._queue and not self._closed and (self._worker is None or self._worker.done()):
            self._worker = self._loop.create_task(self._work())

    async def _work(self) -> None:
        while self._queue and not self._closed:
            call, item = self._queue.popleft()
            try:
                go_on = await (self._run_call(call) if item is None
                               else self._run_item(call, item))
            except BaseException as e:  # raised by finish(), where the loop expects it
                self._closed = True
                self._error = e
                if not isinstance(e, (Exception, asyncio.CancelledError)):
                    raise
                return
            if not go_on:
                self._closed = True

    async def _run_call(self, call: _HandedOver) -> bool:
        """True when the next call may start early too."""
        if call.name in NEVER_EARLY:
            return False
        self._started = True
        call.outcome = _BEGAN
        call.outcome = await self._execute(call.name, copy.deepcopy(call.input),
                                           step=self._step, rid=self._rid)
        return not call.outcome.failed

    async def _run_item(self, batch: _HandedOver, item: dict) -> bool:
        if item["tool"] not in BATCHABLE_TOOLS or len(batch.batch_items) == MAX_BATCH:
            return False
        self._started = True
        batch.batch_items.append((item, _BEGAN))
        outcome = await self._execute(item["tool"], copy.deepcopy(item.get("args", {})),
                                      step=self._step, rid=self._rid, in_batch=True)
        batch.batch_items[-1] = (item, outcome)
        return not outcome.failed

    @property
    def started(self) -> bool:
        """Whether any call or item has begun."""
        return self._started

    async def cancel(self) -> None:
        """Start nothing more, and wait for the call that is running. What that call raises
        is left to ``finish``; cancelling the wait cancels the call."""
        self._closed = True
        if self._worker is None:
            return
        try:
            await asyncio.wait({self._worker})
        except asyncio.CancelledError:
            self._worker.cancel()
            await asyncio.wait({self._worker})
            raise

    def abandon(self) -> None:
        """The run is over: start nothing more, and cancel a call that is still running."""
        self._closed = True
        if self._worker is not None:
            self._worker.cancel()

    async def finish(self, tool_calls: list[dict]) -> dict[str, CallOutcome]:
        """The reply is in: start nothing more, wait for what is running, and return by call
        id what ran of ``tool_calls``. A batch comes back with only ``batch_items``, for the
        loop to run the rest. Raises what a call raised, such as StopRequested."""
        await self.cancel()
        if self._error is not None:
            raise self._error
        wanted = {call["id"] for call in tool_calls}
        out: dict[str, CallOutcome] = {}
        for call in self._handed_over:
            if call.id not in wanted:
                continue
            if call.outcome is not None:
                out[call.id] = call.outcome
            elif call.batch_items:
                out[call.id] = CallOutcome("", batch_items=call.batch_items)
        return out

    # ---- a reply that did not end as it began ----------------------------------------

    def forget(self) -> bool:
        """The reply failed and, now that this is closed, nothing of it can start: drop what
        was handed over. True when there was something."""
        there_was = bool(self._handed_over)
        self._handed_over.clear()
        return there_was

    def matches(self, tool_calls: list[dict]) -> bool:
        """Whether the finished reply begins with exactly what was handed over."""
        if len(tool_calls) < len(self._handed_over):
            return False
        for ours, final in zip(self._handed_over, tool_calls):
            if (ours.id, ours.name) != (final["id"], final["name"]):
                return False
            if ours.input is not None and ours.input != final["input"]:
                return False
            if ours.items and batch_items(final["input"])[0][:len(ours.items)] != ours.items:
                return False
        return True

    def received(self) -> list[dict]:
        """The calls a cut-off reply consists of: those handed over whole, and of a batch that
        was still being written the items that ran."""
        calls = []
        for call in self._handed_over:
            if call.input is not None:
                calls.append({"id": call.id, "name": call.name, "input": call.input})
            elif call.batch_items:
                calls.append({"id": call.id, "name": call.name,
                              "input": {"actions": [item for item, _ in call.batch_items]}})
        return calls
