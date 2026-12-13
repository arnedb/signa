"""Slow down password guessing: count failed attempts per username and per IP address.

The counts live in memory. That is enough because one process serves each deployment; a
restart forgets them, which only gives a guesser one fresh window.
"""

import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request, status

# Failures within the window that block further attempts until the oldest one expires.
WINDOW_SECONDS = 15 * 60
PER_USERNAME = 10
# A whole class can share one IP address at school, so this is higher.
PER_IP = 50
# New accounts per IP address in the window (a class registering together fits).
REGISTER_PER_IP = 60

_lock = threading.Lock()
_events: dict[str, deque[float]] = defaultdict(deque)


def _recent(key: str, now: float) -> deque[float]:
    events = _events[key]
    while events and events[0] <= now - WINDOW_SECONDS:
        events.popleft()
    return events


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def check(*keys: tuple[str, int]) -> None:
    """Refuse with 429 when any key already reached its limit."""
    now = time.monotonic()
    with _lock:
        for key, limit in keys:
            events = _recent(key, now)
            if len(events) >= limit:
                wait = int(events[0] + WINDOW_SECONDS - now) + 1
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    "Too many attempts. Try again in a few minutes.",
                    headers={"Retry-After": str(wait)},
                )


def record(*keys: str) -> None:
    now = time.monotonic()
    with _lock:
        for key in keys:
            _recent(key, now).append(now)


def forget(key: str) -> None:
    with _lock:
        _events.pop(key, None)


def reset() -> None:
    with _lock:
        _events.clear()
