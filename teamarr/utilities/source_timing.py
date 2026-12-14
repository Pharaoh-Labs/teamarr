"""Collect elapsed time and overlapping sports-provider requests for one source."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from time import perf_counter
from typing import ParamSpec, TypeVar

_P = ParamSpec("_P")
_R = TypeVar("_R")


class SourceTiming:
    def __init__(self) -> None:
        self.elapsed_seconds = 0.0
        self.provider_wait_seconds = 0.0
        self._lock = Lock()
        self._in_flight = 0
        self._busy_since = 0.0

    @contextmanager
    def provider_request(self) -> Iterator[None]:
        with self._lock:
            if self._in_flight == 0:
                self._busy_since = perf_counter()
            self._in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self._in_flight -= 1
                if self._in_flight == 0:
                    self.provider_wait_seconds += perf_counter() - self._busy_since


_active_source: ContextVar[SourceTiming | None] = ContextVar("active_source_timing", default=None)


@contextmanager
def measure_source() -> Iterator[SourceTiming]:
    """Start a fresh measurement for a source in the generation loop."""
    timing = SourceTiming()
    token = _active_source.set(timing)
    started_at = perf_counter()
    try:
        yield timing
    finally:
        timing.elapsed_seconds = perf_counter() - started_at
        _active_source.reset(token)


@contextmanager
def measure_provider_request() -> Iterator[None]:
    """Time a sports-provider request, including its retries and cooldowns."""
    timing = _active_source.get()
    if timing is None:
        yield
        return
    with timing.provider_request():
        yield


def carry_source_timing(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Attribute work in a joined pool to the source that submitted it."""
    timing = _active_source.get()
    if timing is None:
        return fn

    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        token = _active_source.set(timing)
        try:
            return fn(*args, **kwargs)
        finally:
            _active_source.reset(token)

    return wrapper
