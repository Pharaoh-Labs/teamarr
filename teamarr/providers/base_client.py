"""Shared HTTP plumbing for provider API clients.

Every provider client needs the same things: a lazily-created, thread-safe,
connection-pooled ``httpx.Client``; a retry loop with exponential backoff and
jitter; and reactive 429 handling with Retry-After support. Before this base
class existed each client re-implemented that stack (espn and mlbstats were
byte-identical; hockeytech/squiggle had weaker copies with no backoff).

Subclasses set ``PROVIDER`` (call_metrics key) and ``LOG_TAG`` (log prefix),
then either:

- call ``_request_json(url, params, label=...)`` for the full
  retry + 429 loop returning parsed JSON, or
- call ``_get_client()`` directly and keep a custom request loop when they
  need special handling (tsdb's sliding-window rate limiter, supabase's
  raw-Response returns).

Connection pools maximize keepalive connections to reduce DNS lookups,
which helps users with rate-limited DNS (PiHole, AdGuard).
"""

import logging
import random
import threading
import time
from dataclasses import dataclass
from enum import Enum, auto
from urllib.parse import urlsplit

import httpx

from teamarr.utilities import call_metrics
from teamarr.utilities.provider_health import mark_espn_read_denied
from teamarr.utilities.source_timing import measure_provider_request

logger = logging.getLogger(__name__)

# Retry backoff configuration
# Provider APIs are generally fast and reliable, so short delays with jitter
RETRY_BASE_DELAY = 0.5  # Start at 500ms
RETRY_MAX_DELAY = 10.0  # Cap at 10s
RETRY_JITTER = 0.3  # ±30% randomization to prevent thundering herd

# Rate limit (429) handling - reactive defense
RATE_LIMIT_BASE_DELAY = 5.0  # Start at 5s for 429s (more serious)
RATE_LIMIT_MAX_DELAY = 60.0  # Cap at 60s
RATE_LIMIT_MAX_RETRIES = 3  # Give up after 3 rate-limit retries


@dataclass
class ProviderRequestPolicy:
    """Shared outbound policy for provider clients, refreshed from settings."""

    enabled: bool = False
    proxy_url: str | None = None
    user_agent: str | None = None
    excluded_providers: frozenset[str] = frozenset()

    def proxy_for(self, provider: str) -> str | None:
        if self.enabled and self.proxy_url and provider not in self.excluded_providers:
            return self.proxy_url
        return None


_request_policy = ProviderRequestPolicy()


def configure_provider_request_policy(
    *,
    enabled: bool,
    proxy_url: str | None,
    user_agent: str | None,
    excluded_providers: list[str],
) -> None:
    """Replace the process-wide provider request policy after a settings change."""
    global _request_policy
    _request_policy = ProviderRequestPolicy(
        enabled=enabled,
        proxy_url=proxy_url,
        user_agent=user_agent or None,
        excluded_providers=frozenset(excluded_providers),
    )


def _sleep(seconds: float) -> None:
    """Every sleep in this module goes through here (tests patch it)."""
    time.sleep(seconds)


def _monotonic() -> float:
    """The clock the shared rate-limit deadline is measured on (tests patch it)."""
    return time.monotonic()


class _ProviderCooldown:
    """A provider's shared rate-limit wait: a deadline that only moves later.

    Only a 429 sets it (#1277). A 5xx or connection retry is one request's
    problem and sleeps in its own thread; a rate limit is the provider
    telling every caller to stop, so requests about to be sent wait for it.
    The lock guards the deadline and is never held during a sleep.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until = 0.0  # _monotonic() deadline; 0.0 = no wait

    def wait(self) -> None:
        """Sleep until the shared deadline has passed. Call before sending."""
        slept_to = 0.0
        while True:
            with self._lock:
                until = self._until
            # A sleep is trusted to last as long as asked, so the loop goes
            # round again only for a deadline extended meanwhile. Re-reading
            # the clock instead would spin under a patched sleep.
            if until <= slept_to:
                return
            remaining = until - _monotonic()
            if remaining <= 0:
                return
            _sleep(remaining)
            slept_to = until

    def rate_limited(self, delay: float) -> None:
        """Record a 429 asking for ``delay`` seconds, then wait it out.

        The deadline is only ever extended, so the longest wait any thread
        was given wins, and the caller waits for that one too.
        """
        with self._lock:
            self._until = max(self._until, _monotonic() + max(0.0, delay))
        self.wait()


_cooldowns: dict[str, _ProviderCooldown] = {}
_cooldowns_lock = threading.Lock()


class _Admission(Enum):
    SEND = auto()
    SKIP = auto()
    PROBE = auto()
    SCOREBOARD_PROBE = auto()


ESPN_FORBIDDEN_COOLDOWN_SECONDS = 60
_ESPN_UNAVAILABLE_SCOREBOARD_COOLDOWN_SECONDS = 15 * 60


def _espn_scoreboard_unavailable(path: str | None, response: httpx.Response) -> bool:
    # This upstream event-feed error can affect any competition (#1377).
    # Other bad requests, including malformed dates, are not feed outages.
    if path is None or response.status_code != 400:
        return False
    try:
        error = response.json()
    except ValueError:
        return False
    return isinstance(error, dict) and error.get("message") == "Failed to get events endpoint."


@dataclass
class _ScoreboardPause:
    until: float | None  # None reserves the one recovery request.
    delay: int


class _ForbiddenCooldown:
    """Host and competition scoreboard backoff shared by ESPN clients."""

    def __init__(self, host: str) -> None:
        self.host = host
        self._lock = threading.Lock()
        self._until = 0.0
        self._probing = False
        self._streak = 0
        self._delay = ESPN_FORBIDDEN_COOLDOWN_SECONDS
        self._recovered_at: float | None = None
        self._scoreboards: dict[str, _ScoreboardPause] = {}

    def warn(self) -> bool:
        with self._lock:
            return bool(self._until or self._probing) or (
                self._recovered_at is not None and _monotonic() - self._recovered_at < 60
            )

    def scoreboard_paused(self) -> bool:
        with self._lock:
            now = _monotonic()
            return any(
                pause.until is None or now < pause.until for pause in self._scoreboards.values()
            )

    def _blocked(self, scoreboard: str | None) -> bool:
        now = _monotonic()
        pause = self._scoreboards.get(scoreboard) if scoreboard else None
        return (
            self._probing
            or now < self._until
            or (pause is not None and (pause.until is None or now < pause.until))
        )

    def blocked(self, scoreboard: str | None = None) -> bool:
        with self._lock:
            return self._blocked(scoreboard)

    def admit(self, scoreboard: str | None = None) -> _Admission:
        with self._lock:
            if self._blocked(scoreboard):
                return _Admission.SKIP
            if scoreboard is not None and scoreboard in self._scoreboards:
                # An already-paused scoreboard can only check its own recovery.
                # Leave any pending host probe for an unpaused endpoint.
                self._scoreboards[scoreboard].until = None
                return _Admission.SCOREBOARD_PROBE
            if self._until:
                self._until = 0.0
                self._probing = True
                return _Admission.PROBE
            return _Admission.SEND

    def _finish_scoreboard(
        self, path: str, admission: _Admission, status: int, unavailable: bool
    ) -> bool:
        """Update a scoreboard pause under the lock; report if the host streak is left alone.

        Feed-specific failures, repeat refusals and inconclusive scoreboard
        probes are not evidence for or against a host-wide burst.
        """
        pause = self._scoreboards.get(path)
        checking = admission is _Admission.SCOREBOARD_PROBE
        if status == 403 or unavailable:
            delay = (
                _ESPN_UNAVAILABLE_SCOREBOARD_COOLDOWN_SECONDS
                if unavailable
                else ESPN_FORBIDDEN_COOLDOWN_SECONDS
            )
            if pause is None or checking or (pause.until is not None and delay > pause.delay):
                if pause is not None:
                    delay = max(delay, pause.delay)
                self._scoreboards[path] = _ScoreboardPause(_monotonic() + delay, delay)
                logger.warning(
                    "[ESPN] Pausing scoreboard %s%s for %ds after HTTP %d",
                    self.host,
                    path,
                    delay,
                    status,
                )
            return unavailable or pause is not None
        if not checking or pause is None:
            return False
        if 200 <= status < 300 or 400 <= status < 500 and status != 429:
            # A definitive answer: recovered, or refused for a reason that is not
            # a 403 (a 400 ends the pause; the next 403 starts a fresh one).
            del self._scoreboards[path]
        else:
            # Transport failure (status 0), 429 or 5xx says nothing about the
            # refusal. Keep the pause quietly: clearing it would make the next
            # read a full send whose 403 adds a host-wide strike.
            pause.until = _monotonic() + pause.delay
            return True
        return False

    def finish(
        self,
        admission: _Admission,
        status: int,
        scoreboard: str | None = None,
        *,
        scoreboard_unavailable: bool = False,
    ) -> None:
        with self._lock:
            scoreboard_leave_streak = scoreboard is not None and self._finish_scoreboard(
                scoreboard, admission, status, scoreboard_unavailable
            )
            probe = admission is _Admission.PROBE
            if probe:
                self._probing = False
                if 200 <= status < 300 or scoreboard_unavailable:
                    self._delay = ESPN_FORBIDDEN_COOLDOWN_SECONDS
                    self._recovered_at = _monotonic()
                    return
                mark_espn_read_denied()
                self._delay = min(600, self._delay * 2)
            else:
                if self._until or self._probing:
                    return  # outstanding workers cannot shorten or extend a pause
                if scoreboard_leave_streak:
                    return  # overlapping refusals and inconclusive probes aren't a host-wide burst
                self._streak = self._streak + 1 if status == 403 else 0
                if self._streak < 5:
                    return
                self._streak = 0
            self._until = _monotonic() + self._delay
            logger.warning(
                "[ESPN] Pausing %s for %ds after repeated refusals", self.host, self._delay
            )


_espn_forbidden = {
    host: _ForbiddenCooldown(host)
    for host in ("site.api.espn.com", "site.web.api.espn.com", "sports.core.api.espn.com")
}


def _count_espn_send(request: httpx.Request) -> None:
    # HTTPX calls request hooks immediately before transport dispatch, after
    # admission and request construction. Each retry/probe runs the hook again.
    call_metrics.record_espn_attempt(request.url.path)


class BaseHTTPClient:
    """Thread-safe pooled HTTP client with retry, backoff, and 429 handling."""

    PROVIDER = "http"  # call_metrics provider key
    LOG_TAG = "HTTP"  # prefix for log messages

    def __init__(
        self,
        timeout: float = 10.0,
        retry_count: int = 3,
        max_connections: int = 100,
        max_keepalive_connections: int | None = None,
        headers: dict[str, str] | None = None,
    ):
        with _cooldowns_lock:
            if self.PROVIDER not in _cooldowns:
                _cooldowns[self.PROVIDER] = _ProviderCooldown()
            self._cooldown = _cooldowns[self.PROVIDER]
        self._timeout = timeout
        self._retry_count = retry_count
        self._max_connections = max_connections
        # Default keepalive = max_connections to maximize connection reuse
        self._max_keepalive = (
            max_keepalive_connections if max_keepalive_connections is not None else max_connections
        )
        self._headers = dict(headers or {})
        if _request_policy.user_agent:
            self._headers["User-Agent"] = _request_policy.user_agent
        self._client: httpx.Client | None = None
        self._client_lock = threading.Lock()

    def _get_client(self) -> httpx.Client:
        """Get or create the pooled HTTP client (thread-safe)."""
        if self._client is None:
            with self._client_lock:
                # Double-check after acquiring lock
                if self._client is None:
                    self._client = httpx.Client(
                        timeout=self._timeout,
                        limits=httpx.Limits(
                            max_connections=self._max_connections,
                            max_keepalive_connections=self._max_keepalive,
                        ),
                        headers=self._headers,
                        proxy=_request_policy.proxy_for(self.PROVIDER),
                        event_hooks={"request": [_count_espn_send]}
                        if self.PROVIDER == "espn"
                        else None,
                    )
        return self._client

    def _calculate_delay(self, attempt: int) -> float:
        """Calculate retry delay with exponential backoff and jitter.

        Args:
            attempt: Zero-based attempt number (0, 1, 2...)

        Returns:
            Delay in seconds with jitter applied (minimum 100ms)
        """
        # Exponential backoff: 0.5, 1, 2, 4... capped at 10s
        base_delay = RETRY_BASE_DELAY * (2**attempt)
        capped = min(base_delay, RETRY_MAX_DELAY)
        # Add jitter: ±30% randomization
        jitter = capped * RETRY_JITTER * (2 * random.random() - 1)
        return max(0.1, capped + jitter)

    @measure_provider_request()
    def _request_json(
        self,
        url: str,
        params: dict | None = None,
        *,
        label: str | None = None,
        missing_result: dict | None = None,
    ) -> dict | None:
        """Make a GET request with retry logic, returning parsed JSON or None.

        Uses exponential backoff with jitter for resilience against transient
        failures and DNS throttling. Handles 429 rate limits with longer
        backoff and Retry-After header support.

        Args:
            url: Full URL to request
            params: Optional query parameters
            label: Short label for logs/metrics (defaults to the URL;
                call_metrics reduces either form to the last path segment)
            missing_result: Value for an expected 404 (e.g. a season that
                does not exist). Other failed reads still return None.
        """
        label = label if label is not None else url
        rate_limit_retries = 0
        espn_url = urlsplit(url) if self.PROVIDER == "espn" else None
        gate = _espn_forbidden.get(espn_url.hostname) if espn_url and espn_url.hostname else None
        # Scoreboard query dates vary by caller; the competition is in the path.
        scoreboard = (
            espn_url.path if espn_url and gate and espn_url.path.endswith("/scoreboard") else None
        )

        for attempt in range(self._retry_count + RATE_LIMIT_MAX_RETRIES):
            # Suppressed workers shouldn't wait on a provider-wide 429 either.
            # Check again after that wait; a 403 may have landed meanwhile.
            admission = _Admission.SKIP
            if gate is None or not gate.blocked(scoreboard):
                self._cooldown.wait()
                admission = gate.admit(scoreboard) if gate else _Admission.SEND
            if admission is _Admission.SKIP:
                mark_espn_read_denied()
                logger.debug("[ESPN] Suppressed request during cooldown: %s", label)
                call_metrics.record_suppressed(self.PROVIDER, label)
                return None
            try:
                status = 0
                scoreboard_unavailable = False
                try:
                    response = self._get_client().get(url, params=params)
                    status = response.status_code
                    scoreboard_unavailable = _espn_scoreboard_unavailable(scoreboard, response)
                finally:
                    if gate:
                        gate.finish(
                            admission,
                            status,
                            scoreboard,
                            scoreboard_unavailable=scoreboard_unavailable,
                        )

                # Handle 429 rate limit separately with longer backoff
                if response.status_code == 429:
                    call_metrics.record_rate_limit(self.PROVIDER, label)
                    rate_limit_retries += 1
                    if rate_limit_retries > RATE_LIMIT_MAX_RETRIES:
                        logger.error(
                            "[%s] Rate limit (429) persisted after %d retries for %s",
                            self.LOG_TAG,
                            RATE_LIMIT_MAX_RETRIES,
                            url,
                        )
                        call_metrics.record_failure(self.PROVIDER, label, "429")
                        return None

                    # Respect Retry-After header if present
                    retry_after = response.headers.get("Retry-After")
                    if retry_after:
                        try:
                            delay = min(float(retry_after), RATE_LIMIT_MAX_DELAY)
                        except ValueError:
                            delay = RATE_LIMIT_BASE_DELAY * (2 ** (rate_limit_retries - 1))
                    else:
                        delay = min(
                            RATE_LIMIT_BASE_DELAY * (2 ** (rate_limit_retries - 1)),
                            RATE_LIMIT_MAX_DELAY,
                        )

                    logger.warning(
                        "[%s] Rate limited (429). Retry %d/%d in %.1fs for %s",
                        self.LOG_TAG,
                        rate_limit_retries,
                        RATE_LIMIT_MAX_RETRIES,
                        delay,
                        url,
                    )
                    self._cooldown.rate_limited(delay)
                    continue

                response.raise_for_status()
                logger.debug("[FETCH] %s", label)
                call_metrics.record_call(self.PROVIDER, label)
                return response.json()

            except httpx.HTTPStatusError as e:
                if self.PROVIDER == "espn" and (
                    e.response.status_code == 403 or scoreboard_unavailable
                ):
                    mark_espn_read_denied()
                if missing_result is not None and e.response.status_code == 404:
                    logger.debug("[%s] HTTP 404 for %s (expected miss)", self.LOG_TAG, url)
                    return missing_result
                logger.warning("[%s] HTTP %d for %s", self.LOG_TAG, e.response.status_code, url)
                # 4xx is deterministic (429 is handled before raise_for_status),
                # so retrying just repeats the identical failure — only 5xx gets
                # the retry/backoff treatment (#282).
                if e.response.status_code < 500:
                    call_metrics.record_failure(self.PROVIDER, label, str(e.response.status_code))
                    return None
                if admission is _Admission.SEND and attempt < self._retry_count - 1:
                    _sleep(self._calculate_delay(attempt))
                    continue
                call_metrics.record_failure(self.PROVIDER, label, str(e.response.status_code))
                return None
            except (httpx.RequestError, RuntimeError, OSError) as e:
                # RuntimeError: "Cannot send a request, as the client has been closed"
                # OSError: "Bad file descriptor" from stale connections
                # httpx.RequestError: DNS failures, connection refused, etc.
                logger.warning("[%s] Request failed for %s: %s", self.LOG_TAG, url, e)
                # Don't reset client here - causes race conditions in parallel
                # processing; the httpx pool handles stale connections itself
                if admission is _Admission.SEND and attempt < self._retry_count - 1:
                    _sleep(self._calculate_delay(attempt))
                    continue
                call_metrics.record_failure(self.PROVIDER, label, "connection")
                return None

        return None

    def close(self) -> None:
        """Close the HTTP client."""
        if self._client:
            self._client.close()
            self._client = None
