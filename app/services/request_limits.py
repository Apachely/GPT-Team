"""Bounded single-worker request budgets; gateway limits remain independent."""
from collections import OrderedDict
import math
import threading
import time

_windows = OrderedDict()
_guard = threading.Lock()


def retry_after(scope: str, key: str, *, limit: int, seconds: int = 60) -> int | None:
    now = time.monotonic()
    identity = (scope, key)
    with _guard:
        start, count = _windows.get(identity, (now, 0))
        if now - start >= seconds:
            start, count = now, 0
        _windows[identity] = (start, count + 1)
        _windows.move_to_end(identity)
        while len(_windows) > 4096:
            _windows.popitem(last=False)
        return max(1, math.ceil(seconds - (now - start))) if count >= limit else None
