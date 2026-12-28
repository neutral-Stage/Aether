"""What changes from step to step, sent at the end of a request instead of in the system prompt.

A local model keeps the tokens it has read and reads again only from the first one that differs.
So with ``agent.stable_prompt`` the system prompt stays the same through a run, and the changing
part goes into one block at the end of the request's last message. The block is never stored in
the conversation: every request ends with a fresh one, and what comes before it is what the model
has already read.
"""
from __future__ import annotations

import re
from typing import Any

CONTEXT_START = "[Context for this step: not written by the user]"
CONTEXT_END = "[End of context]"

_FRAME_LINE = re.compile(r"\[\s*(end\s+of\s+context|context\s+for\s+this\s+step[^\]]*)\]", re.I)


def frame(parts: list[str]) -> str:
    """The parts as one block that the model can tell from the user's words. The block sits in
    a user message, so a copy of the frame inside it (text on the screen) loses its brackets."""
    if not parts:
        return ""
    body = _FRAME_LINE.sub(r"(\1)", "\n\n".join(parts))
    return f"{CONTEXT_START}\n{body}\n{CONTEXT_END}"


def is_context(block: Any) -> bool:
    """Is this content block one that ``with_context`` added?"""
    return (isinstance(block, dict) and block.get("type") == "text"
            and str(block.get("text", "")).startswith(CONTEXT_START))


def with_context(messages: list[dict], context: str) -> list[dict]:
    """``messages`` with ``context`` at the end of the last one. Neither the list nor its
    messages are changed. The context goes after tool results, which have to come first."""
    if not context or not messages:
        return messages
    last = messages[-1]
    content = last["content"]
    if isinstance(content, str):
        content = f"{content}\n\n{context}"
    else:
        content = [*content, {"type": "text", "text": context}]
    return [*messages[:-1], {**last, "content": content}]
