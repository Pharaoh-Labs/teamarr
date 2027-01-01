"""Provider HTTP outcomes and scoped ESPN transport-attempt diagnostics.

Counts provider API calls per generation run, keyed by ``provider:endpoint``,
so a call-volume regression — the bug class that hid the #254 164x event
refetch for months — becomes a visible metric instead of a silent performance
cliff. Generation surfaces the snapshot in the run summary.

Three outcomes are counted apart (#1127): successful calls, rate-limit hits
(every 429 a provider answered, recovered by a retry or not) and final
failures (a 4xx, retries exhausted on a 5xx/429, a connection error). The
dashboard shows the success total, turns yellow on any rate limit and red on
any failure — the count alone said nothing about whether calls were lost.

Legacy outcomes are process-global and reset at generation start; directory
refresh outcomes are excluded. ESPN attempts instead use an operation-local
collector explicitly passed to workers. Cached or coalesced results do not
add attempts for the callers that reuse them.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from functools import wraps
from typing import ParamSpec, TypeVar

logger = logging.getLogger(__name__)
_P = ParamSpec("_P")
_R = TypeVar("_R")
_lock = threading.Lock()


class Trigger(StrEnum):
    GENERATION = "generation"
    AUTOMATIC_REFRESH = "automatic_directory_refresh"
    EXPLICIT = "explicit_setup_refresh_preview"
    UNATTRIBUTED = "unattributed"


class Consumer(StrEnum):
    FIXTURE = "fixture_lookup"
    DIRECTORY = "roster_discovery"
    STATUS = "lifecycle_status"
    PREVIEW = "template_preview"
    TEMPLATE_RENDERING = "template_rendering"
    TEAM_STATS = "team_stats"
    RANKINGS = "rankings"
    UNKNOWN = "unknown"


@dataclass
class Attempts:
    trigger: Trigger
    counts: Counter[str] = field(default_factory=Counter)
    leagues: set[str] = field(default_factory=set)

    def snapshot(self) -> dict[str, int]:
        with _lock:
            return dict(sorted(self.counts.items()))


_unattributed = Attempts(Trigger.UNATTRIBUTED)
_attempts: ContextVar[Attempts] = ContextVar("espn_attempts", default=_unattributed)
_consumer: ContextVar[Consumer | None] = ContextVar("espn_consumer", default=None)
_league: ContextVar[str | None] = ContextVar("espn_league", default=None)


@contextmanager
def attempt_scope(trigger: Trigger) -> Iterator[Attempts]:
    """Collect only this operation's sends, including explicitly carried workers."""
    counts = Attempts(trigger)
    token = _attempts.set(counts)
    consumer_token = _consumer.set(None)
    league_token = _league.set(None)
    try:
        yield counts
    finally:
        _league.reset(league_token)
        _consumer.reset(consumer_token)
        _attempts.reset(token)


@contextmanager
def consumer_scope(consumer: Consumer, *, fallback: bool = False) -> Iterator[None]:
    """Label the work that initiated a send, regardless of who reuses its result."""
    if fallback and _consumer.get() is not None:
        yield
        return
    token = _consumer.set(consumer)
    try:
        yield
    finally:
        _consumer.reset(token)


@contextmanager
def league_scope(league: str) -> Iterator[None]:
    """Supply the canonical league when the endpoint uses an opaque series ID."""
    token = _league.set(league)
    try:
        yield
    finally:
        _league.reset(token)


def carry_attempt_context(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Capture attribution on the submitting thread; safe for concurrent calls."""
    counts, consumer, league = _attempts.get(), _consumer.get(), _league.get()

    @wraps(fn)
    def run(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        token = _attempts.set(counts)
        consumer_token = _consumer.set(consumer)
        league_token = _league.set(league)
        try:
            return fn(*args, **kwargs)
        finally:
            _league.reset(league_token)
            _consumer.reset(consumer_token)
            _attempts.reset(token)

    return run


def explicit_attempts(fn: Callable[_P, _R]) -> Callable[_P, _R]:
    """Log ESPN diagnostics for a synchronous setup or preview action."""

    @wraps(fn)
    def run(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        if _attempts.get().trigger is not Trigger.UNATTRIBUTED:
            return fn(*args, **kwargs)
        with attempt_scope(Trigger.EXPLICIT) as attempts:
            try:
                return fn(*args, **kwargs)
            finally:
                if snapshot := attempts.snapshot():
                    logger.info("[ESPN] HTTP attempts: %s", snapshot)

    return run


_SITE_ENDPOINTS = {
    "scoreboard": Consumer.FIXTURE,
    "scorepanel": Consumer.FIXTURE,
    "summary": Consumer.FIXTURE,
    "schedule": Consumer.FIXTURE,
    "teams": Consumer.DIRECTORY,
    "rankings": Consumer.RANKINGS,
}
_GROUP_COLLECTIONS = {"children", "teams"}
_LEAGUE_SLUG = re.compile(r"[a-z][a-z0-9._-]{0,63}")


def record_espn_attempt(path: str) -> None:
    """Count a dispatched ESPN request using known path shapes, never IDs or query data."""
    _, _, tail = path.partition("/sports/")
    parts = tail.strip("/").lower().split("/")
    league, endpoint, default = "unknown", "other", Consumer.UNKNOWN
    if len(parts) >= 2 and parts[1] == "leagues":
        default = Consumer.DIRECTORY
        if len(parts) <= 3:
            league, endpoint = "all", "leagues"
        else:
            league = parts[2]
            if len(parts) >= 8 and parts[7] == "groups":
                endpoint = "groups"
                if len(parts) > 9 and parts[9] in _GROUP_COLLECTIONS:
                    endpoint = parts[9]
    elif len(parts) == 2 and parts == ["cricket", "scorepanel"]:
        league, endpoint, default = "all", "scorepanel", Consumer.FIXTURE
    elif len(parts) >= 3 and parts[2] in _SITE_ENDPOINTS:
        league, endpoint = parts[1:3]
        if endpoint == "teams" and len(parts) == 5 and parts[4] == "schedule":
            endpoint = "schedule"
        default = _SITE_ENDPOINTS[endpoint]

    consumer = default if endpoint == "rankings" else _consumer.get() or default
    league = (_league.get() or league).lower().strip()
    if not _LEAGUE_SLUG.fullmatch(league):
        league = "unknown"
    attempts = _attempts.get()
    with _lock:
        # Bound the number of distinct league labels even for dynamic directories.
        if league not in attempts.leagues:
            if len(attempts.leagues) < 512:
                attempts.leagues.add(league)
            else:
                league = "other"
        key = f"{attempts.trigger}:{consumer}:{league}:{endpoint}"
        attempts.counts[key] += 1
    if attempts is _unattributed:
        logger.debug("[ESPN] HTTP attempt outside a diagnostic scope: %s", key)


# Threads whose calls are not the run's (#1145): the team/league cache
# refresh runs in the background, and when it overlaps a generation its
# calls were attributed to the run (1,110 against a normal 480 on a run
# triggered seconds after a restart). Thread-local so a worker thread
# marked by a pool initializer is excluded for its whole life and nothing
# else is.
_thread_state = threading.local()
_calls: Counter[str] = Counter()
_rate_limits: Counter[str] = Counter()
_failures: Counter[str] = Counter()
_suppressed: Counter[str] = Counter()
_background_counts: ContextVar[Counter[str] | None] = ContextVar("background_counts", default=None)


@contextmanager
def background_refresh() -> Iterator[Counter[str]]:
    """Collect one refresh's outcomes, including workers run under copy_context()."""
    counts: Counter[str] = Counter()
    token = _background_counts.set(counts)
    try:
        with excluded():
            yield counts
    finally:
        _background_counts.reset(token)


def _outside_generation(provider: str, outcome: str) -> bool:
    counts = _background_counts.get()
    if counts is not None:
        with _lock:
            counts[f"{provider}:{outcome}"] += 1
        return True
    return _is_excluded()


def _endpoint_label(value: str) -> str:
    """Reduce a URL or path to a low-cardinality endpoint label.

    Strips any query string and returns the last *non-numeric* path segment, so
    ``.../basketball/nba/summary?event=1`` -> ``summary`` and a resource URL like
    ``.../teams/8`` -> ``teams`` instead of exploding into one label per id.
    Falls back to the whole (trimmed) value when there is no path separator.
    """
    path = value.split("?", 1)[0].rstrip("/")
    if "/" not in path:
        return path or "request"
    for segment in reversed(path.split("/")):
        if segment and not segment.isdigit():
            return segment
    return "request"


def exclude_current_thread() -> None:
    """Mark the calling thread's provider calls as not the run's.

    Pass as a ``ThreadPoolExecutor`` ``initializer`` so every worker of a
    cache-refresh pool is excluded; use :func:`excluded` for a thread that
    outlives the work (a scheduler thread must count again afterwards).
    """
    _thread_state.excluded = True


def _is_excluded() -> bool:
    return getattr(_thread_state, "excluded", False)


@contextmanager
def excluded() -> Iterator[None]:
    """Exclude the current thread's calls for the duration of the block."""
    previous = _is_excluded()
    _thread_state.excluded = True
    try:
        yield
    finally:
        _thread_state.excluded = previous


def record_call(provider: str, endpoint: str) -> None:
    """Count one successful provider HTTP call.

    ``endpoint`` may be a bare label (e.g. ``"summary"``) or a URL/path — the
    latter is reduced to its last path segment so cardinality stays low.
    """
    if _outside_generation(provider, "success"):
        return
    label = _endpoint_label(endpoint)
    with _lock:
        _calls[f"{provider}:{label}"] += 1


def record_rate_limit(provider: str, endpoint: str) -> None:
    """Count one 429 answer, whether or not a later retry recovers the call."""
    if _outside_generation(provider, "rate_limit"):
        return
    label = _endpoint_label(endpoint)
    with _lock:
        _rate_limits[f"{provider}:{label}"] += 1


def record_failure(provider: str, endpoint: str, reason: str) -> None:
    """Count one call that returned nothing after all retries.

    ``reason`` is the HTTP status (``"404"``, ``"503"``, ``"429"``) or a short
    word for a transport failure (``"connection"``). Retries of one request
    are one failure — the caller records only when it gives up.
    """
    if _outside_generation(provider, f"failure:{reason}"):
        return
    label = _endpoint_label(endpoint)
    with _lock:
        _failures[f"{provider}:{label}:{reason}"] += 1


def record_suppressed(provider: str, endpoint: str) -> None:
    """Count a skipped request separately from actual HTTP outcomes."""
    if not _outside_generation(provider, "suppressed"):
        with _lock:
            _suppressed[f"{provider}:{_endpoint_label(endpoint)}"] += 1


def suppressed_snapshot() -> dict[str, int]:
    with _lock:
        return dict(_suppressed.most_common())


def reset() -> None:
    """Clear all counts. Call at the start of each generation run."""
    with _lock:
        _calls.clear()
        _rate_limits.clear()
        _failures.clear()
        _suppressed.clear()


def snapshot() -> dict[str, int]:
    """Return current success counts, ordered high to low."""
    with _lock:
        return dict(_calls.most_common())


def total() -> int:
    """Return the total number of successful provider calls this run."""
    with _lock:
        return sum(_calls.values())


def rate_limits_snapshot() -> dict[str, int]:
    """Return rate-limit hits per ``provider:endpoint``, ordered high to low."""
    with _lock:
        return dict(_rate_limits.most_common())


def failures_snapshot() -> dict[str, int]:
    """Return final failures per ``provider:endpoint:reason``, high to low."""
    with _lock:
        return dict(_failures.most_common())
