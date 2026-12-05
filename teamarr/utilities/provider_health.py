"""Process-wide health signals from normal sports provider requests."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

_ESPN_FORBIDDEN_WINDOW_SECONDS = 15 * 60
_lock = threading.Lock()
_last_espn_forbidden: float | None = None
_denial_watch: ContextVar[threading.Event | None] = ContextVar("espn_denial_watch", default=None)


@contextmanager
def watch_espn_denials() -> Iterator[threading.Event]:
    """Flag incomplete reads in this refresh and workers inheriting its context."""
    missed = threading.Event()
    token = _denial_watch.set(missed)
    try:
        yield missed
    finally:
        _denial_watch.reset(token)


def mark_espn_read_denied() -> None:
    missed = _denial_watch.get()
    if missed is not None:
        missed.set()


def record_espn_forbidden() -> None:
    """Record an HTTP 403 response to a normal ESPN request."""
    global _last_espn_forbidden
    with _lock:
        _last_espn_forbidden = monotonic()


def espn_recently_forbidden() -> bool:
    """Read the signal without making a provider request."""
    with _lock:
        return (
            _last_espn_forbidden is not None
            and monotonic() - _last_espn_forbidden < _ESPN_FORBIDDEN_WINDOW_SECONDS
        )
