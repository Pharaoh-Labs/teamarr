"""Process-wide health signals from normal sports provider requests."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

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


def espn_recently_forbidden() -> bool:
    """Report an open host circuit or a probe that recovered in the last minute."""
    from teamarr.providers.base_client import _espn_forbidden

    return any(gate.warn() for gate in _espn_forbidden.values())


def espn_scoreboards_paused() -> bool:
    """Report a competition scoreboard cooldown or recovery request in flight."""
    from teamarr.providers.base_client import _espn_forbidden

    return any(gate.scoreboard_paused() for gate in _espn_forbidden.values())
