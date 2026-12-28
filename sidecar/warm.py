"""Load a local model before the first request (``agent.warm_local``).

A model server on this Mac loads the model on the first request, which can take many seconds.
One tiny request at startup and when Live starts gets that out of the way. It only ever goes to
a server on this Mac.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from aether.core.config import Config, switch
from aether.core.llm import LocalHTTPClient
from aether.core.providers import create_client, endpoint_url, is_loopback_url

from . import talk_api

log = logging.getLogger(__name__)

LOAD_SECONDS = 120.0     # what a model gets to load; the other clients wait this long anyway


def warm_local(cfg: Config) -> bool:
    """Ask the brain for one token in the background, if it runs on this Mac. Returns whether
    it was asked. Never raises. It reads files, so call it off the event loop."""
    try:
        if not switch(cfg.get("agent", "warm_local"), True):
            return False
        brain = talk_api._router(cfg).brain_config(only_local=cfg.only_local_brain)
        if brain is None or not is_loopback_url(endpoint_url(brain)):
            return False
        # A client of its own, without the failovers: those are cloud models.
        timeout = max(LOAD_SECONDS, float(brain.get("timeout_seconds") or 0))
        client = create_client({**brain, "max_tokens": 1, "timeout_seconds": timeout},
                               api_keys=cfg.api_keys, role_name="warm_local")
        if client is None:
            return False
        if isinstance(client, LocalHTTPClient):
            client.failure_log_level = logging.DEBUG
        threading.Thread(target=_ask, args=(client,), name="warm-local", daemon=True).start()
        return True
    except Exception:  # noqa: BLE001 - only a head start
        log.debug("The local model was not warmed up", exc_info=True)
        return False


def _ask(client: Any) -> None:
    try:
        available = getattr(client, "available", None)
        if available is None or available():
            client.step("", [{"role": "user", "content": "Hi"}], [])
    except Exception:  # noqa: BLE001 - the first real request will say what is wrong
        log.debug("The warm-up request failed", exc_info=True)
