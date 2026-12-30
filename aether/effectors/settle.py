"""Wait for the UI to be ready instead of sleeping a fixed time."""
from __future__ import annotations

import time
from typing import Callable


def wait_until(check: Callable[[], bool], *, timeout: float, interval: float = 0.03,
               hold: float = 0.0, sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic) -> bool:
    """Poll ``check`` until it has stayed true for ``hold`` seconds.

    Returns False once ``timeout`` has passed. A check that raises counts as
    false.
    """
    start = clock()
    true_since: float | None = None
    while True:
        try:
            ok = bool(check())
        except Exception:  # noqa: BLE001
            ok = False
        now = clock()
        if not ok:
            true_since = None
        else:
            if true_since is None:
                true_since = now
            if now - true_since >= hold:
                return True
        remaining = timeout - (now - start)
        if remaining <= 0:
            return False
        sleep(min(interval, remaining))
