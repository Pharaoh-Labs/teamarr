"""Process-wide health signals from normal sports provider requests."""

import threading
from time import monotonic

_ESPN_FORBIDDEN_WINDOW_SECONDS = 15 * 60
_lock = threading.Lock()
_last_espn_forbidden: float | None = None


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
