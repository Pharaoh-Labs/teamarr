"""Host-level 403 backoff across independently pooled ESPN clients (#1329)."""

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import httpx
import pytest

from teamarr.providers import base_client
from teamarr.providers.base_client import BaseHTTPClient
from teamarr.providers.espn.client import ESPNClient
from teamarr.utilities import call_metrics, provider_health

HOSTS = ("site.api.espn.com", "site.web.api.espn.com", "sports.core.api.espn.com")


@pytest.mark.parametrize("host", HOSTS)
def test_concurrent_workers_share_one_probe_and_only_real_denials_extend_banner(monkeypatch, host):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    monkeypatch.setattr(provider_health, "monotonic", lambda: clock)
    monkeypatch.setattr(provider_health, "_last_espn_forbidden", None)
    monkeypatch.setattr(base_client, "_sleep", lambda _: pytest.fail("worker slept"))
    call_metrics.reset()
    url = f"https://{host}/summary"
    entered, release = threading.Event(), threading.Event()
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(403)
        if len(requests) == 2:
            entered.set()
            assert release.wait(5)
            return httpx.Response(403)
        return httpx.Response(200, json={"ok": True})

    a, b = ESPNClient(), ESPNClient()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        a._client = b._client = http
        assert a._request_json(url) is None
        # Even an existing 429 deadline must not make suppressed workers sleep.
        a._cooldown._until = clock + 5
        with ThreadPoolExecutor(max_workers=8) as workers:
            assert list(workers.map(lambda _: b._request_json(url), range(32))) == [None] * 32
            assert len(requests) == 1
            clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
            probe = workers.submit(a._request_json, url)
            try:
                assert entered.wait(5)
                assert list(workers.map(lambda _: b._request_json(url), range(32))) == [None] * 32
                assert len(requests) == 2
            finally:
                release.set()
            assert probe.result() is None
        assert provider_health._last_espn_forbidden == clock
        clock += 1
        assert a._request_json(url) is None
        assert provider_health._last_espn_forbidden == clock - 1
        assert call_metrics.failures_snapshot() == {"espn:summary:403": 2}
        assert call_metrics.suppressed_snapshot() == {"espn:summary": 65}
        assert call_metrics.snapshot() == {}
        # Another ESPN host and another provider are both independent.
        other = BaseHTTPClient()
        other._client = http
        assert other._request_json(url) == {"ok": True}
        other_host = next(candidate for candidate in HOSTS if candidate != host)
        assert b._request_json(f"https://{other_host}/summary") == {"ok": True}
        clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert a._request_json(url) == {"ok": True}
        assert b._request_json(url) == {"ok": True}
        assert len(requests) == 6
        clock += 900
        assert not provider_health.espn_recently_forbidden()


def test_transport_failure_does_not_strand_the_probe(monkeypatch):
    clock = 100
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    handler = Mock(
        side_effect=[
            httpx.Response(403),
            httpx.ConnectError("offline"),
            httpx.Response(200, json={}),
        ]
    )
    espn = ESPNClient()
    url = "https://sports.core.api.espn.com/leagues"
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        espn._client = http
        assert espn._request_json(url) is None
        clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert espn._request_json(url) is None
        assert espn._request_json(url) is None
        clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert espn._request_json(url) == {}
        assert handler.call_count == 3
