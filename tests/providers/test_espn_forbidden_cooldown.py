"""Host and scoreboard 403 backoff across independently pooled ESPN clients."""

import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import httpx
import pytest

from teamarr.api.routes.health import health_check
from teamarr.providers import base_client
from teamarr.providers.base_client import BaseHTTPClient
from teamarr.providers.espn.client import ESPNClient
from teamarr.utilities import call_metrics, provider_health

HOSTS = ("site.api.espn.com", "site.web.api.espn.com", "sports.core.api.espn.com")


@pytest.mark.parametrize("host", HOSTS)
def test_concurrent_workers_share_one_probe_and_only_real_denials_extend_banner(monkeypatch, host):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    monkeypatch.setattr(base_client, "_sleep", lambda _: pytest.fail("worker slept"))
    call_metrics.reset()
    url = f"https://{host}/summary"
    entered, release = threading.Event(), threading.Event()
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) <= 5:
            return httpx.Response(403)
        if len(requests) == 6:
            entered.set()
            assert release.wait(5)
            return httpx.Response(403)
        return httpx.Response(200, json={"ok": True})

    a, b = ESPNClient(), ESPNClient()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        a._client = b._client = http
        for _ in range(5):
            assert a._request_json(url) is None
        # Even an existing 429 deadline must not make suppressed workers sleep.
        a._cooldown._until = clock + 5
        with ThreadPoolExecutor(max_workers=8) as workers:
            assert list(workers.map(lambda _: b._request_json(url), range(32))) == [None] * 32
            assert len(requests) == 5
            clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
            probe = workers.submit(a._request_json, url)
            try:
                assert entered.wait(5)
                assert list(workers.map(lambda _: b._request_json(url), range(32))) == [None] * 32
                assert len(requests) == 6
            finally:
                release.set()
            assert probe.result() is None
        assert provider_health.espn_recently_forbidden()
        clock += 1
        assert a._request_json(url) is None
        assert provider_health.espn_recently_forbidden()
        assert call_metrics.failures_snapshot() == {"espn:summary:403": 6}
        assert call_metrics.suppressed_snapshot() == {"espn:summary": 65}
        assert call_metrics.snapshot() == {}
        # Another ESPN host and another provider are both independent.
        other = BaseHTTPClient()
        other._client = http
        assert other._request_json(url) == {"ok": True}
        other_host = next(candidate for candidate in HOSTS if candidate != host)
        assert b._request_json(f"https://{other_host}/summary") == {"ok": True}
        clock += 2 * base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert a._request_json(url) == {"ok": True}
        assert b._request_json(url) == {"ok": True}
        assert len(requests) == 10
        clock += 900
        assert not provider_health.espn_recently_forbidden()


def test_transport_failure_does_not_strand_the_probe(monkeypatch):
    clock = 100
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    handler = Mock(
        side_effect=[
            *[httpx.Response(403) for _ in range(5)],
            httpx.ConnectError("offline"),
            httpx.Response(200, json={}),
        ]
    )
    espn = ESPNClient()
    url = "https://sports.core.api.espn.com/leagues"
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        espn._client = http
        for _ in range(5):
            assert espn._request_json(url) is None
        clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert espn._request_json(url) is None
        assert espn._request_json(url) is None
        clock += 2 * base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert espn._request_json(url) == {}
    assert handler.call_count == 7


def test_scoreboard_pause_spans_dates_and_clients_without_pausing_host(monkeypatch):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    url = "https://site.api.espn.com/apis/site/v2/sports/rugby/17567/scoreboard"
    healthy_url = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
    entered, release = threading.Event(), threading.Event()
    dates = []

    def handler(request):
        if str(request.url).startswith(healthy_url):
            return httpx.Response(200, json={"events": []})
        dates.append(request.url.params["dates"])
        if len(dates) == 1:
            return httpx.Response(403)
        if len(dates) == 2:
            entered.set()
            assert release.wait(5)
        return httpx.Response(200, json={"events": []})

    a, b = ESPNClient(), ESPNClient()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        a._client = b._client = http
        assert a._request_json(url, {"dates": "20261223"}) is None
        assert health_check()["espn_scoreboards_paused"]
        assert not health_check()["espn_recent_403"]
        with provider_health.watch_espn_denials() as denied:
            assert b._request_json(url, {"dates": "20261224"}) is None
            assert denied.is_set()
        assert b._request_json(healthy_url) == {"events": []}
        clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        with ThreadPoolExecutor(max_workers=1) as workers:
            probe = workers.submit(a._request_json, url, {"dates": "20261224"})
            try:
                assert entered.wait(5)
                assert b._request_json(url, {"dates": "20261225"}) is None
                assert b._request_json(healthy_url) == {"events": []}
            finally:
                release.set()
            assert probe.result() == {"events": []}
        assert not health_check()["espn_scoreboards_paused"]
        assert b._request_json(url, {"dates": "20261225"}) == {"events": []}
    assert dates == ["20261223", "20261224", "20261225"]


def test_host_pause_still_opens_for_refusals_at_distinct_scoreboards():
    espn = ESPNClient()
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(403))) as http:
        espn._client = http
        for league in range(5):
            url = f"https://site.api.espn.com/rugby/{league}/scoreboard"
            assert espn._request_json(url) is None
    assert health_check()["espn_recent_403"]


def test_paused_scoreboard_cannot_extend_host_pause(monkeypatch):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    gate = base_client._espn_forbidden["site.api.espn.com"]
    path = "/apis/site/v2/sports/rugby/17567/scoreboard"
    gate.finish(gate.admit(path), 403, path)
    for _ in range(4):
        gate.finish(gate.admit(), 403)
    assert gate.blocked()

    clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
    probe = gate.admit(path)
    assert probe is base_client._Admission.SCOREBOARD_PROBE
    gate.finish(probe, 403, path)
    host_probe = gate.admit()
    assert host_probe is base_client._Admission.PROBE
    gate.finish(host_probe, 200)
    assert gate.admit() is base_client._Admission.SEND
    assert gate.blocked(path)


def test_inflight_scoreboard_denials_and_refused_probe_do_not_open_host_pause(monkeypatch):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    gate = base_client._espn_forbidden["site.api.espn.com"]
    path = "/apis/site/v2/sports/rugby/17567/scoreboard"
    admissions = [gate.admit(path) for _ in range(10)]
    assert admissions == [base_client._Admission.SEND] * 10
    for admission in admissions:
        gate.finish(admission, 403, path)
    assert not gate.blocked()
    assert not gate.warn()
    assert gate.blocked(path)
    clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
    probe = gate.admit(path)
    assert probe is base_client._Admission.SCOREBOARD_PROBE
    gate.finish(probe, 403, path)
    assert gate.blocked(path)
    assert not gate.warn()


@pytest.mark.parametrize(
    "reply", [httpx.ConnectError("offline"), httpx.Response(500), httpx.Response(429)]
)
def test_inconclusive_probe_keeps_scoreboard_pause_without_a_host_strike(monkeypatch, reply):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    monkeypatch.setattr(base_client, "_sleep", lambda _: None)
    gate = base_client._espn_forbidden["site.api.espn.com"]
    handler = Mock(side_effect=[httpx.Response(403), reply, httpx.Response(403)])
    url = "https://site.api.espn.com/rugby/17567/scoreboard"
    espn = ESPNClient()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        espn._client = http
        assert espn._request_json(url) is None
        assert gate._streak == 1
        clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert espn._request_json(url) is None
        # The inconclusive probe renewed the pause; nothing is sent until it lapses.
        assert health_check()["espn_scoreboards_paused"]
        clock += 1
        assert espn._request_json(url) is None
        assert handler.call_count == 2
        clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert espn._request_json(url) is None
    assert handler.call_count == 3
    assert gate._streak == 1  # only the first 403 counted; the refused probe did not
    assert not gate.warn()


def test_bad_request_does_not_pause_scoreboard_and_ends_a_forbidden_pause(monkeypatch):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    handler = Mock(side_effect=[httpx.Response(400), httpx.Response(403), httpx.Response(400)])
    url = "https://site.api.espn.com/rugby/17567/scoreboard"
    espn = ESPNClient()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        espn._client = http
        assert espn._request_json(url) is None
        assert not health_check()["espn_scoreboards_paused"]
        assert espn._request_json(url) is None
        assert health_check()["espn_scoreboards_paused"]
        clock += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert espn._request_json(url) is None
        assert not health_check()["espn_scoreboards_paused"]
    assert handler.call_count == 3


@pytest.mark.parametrize("league_path", ["rugby/17567", "basketball/another-league"])
def test_event_feed_failure_pauses_only_that_scoreboard(monkeypatch, league_path):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    url = f"https://site.api.espn.com/apis/site/v2/sports/{league_path}/scoreboard"
    other = "https://site.api.espn.com/apis/site/v2/sports/rugby/180659/scoreboard"
    attempts = []
    call_metrics.reset()

    def handler(request):
        path = request.url.path
        attempts.append(path)
        if attempts.count(path) <= 2:
            message = (
                "Failed to get events endpoint." if str(request.url).startswith(url) else "Bad date"
            )
            return httpx.Response(400, json={"code": 400, "message": message})
        return httpx.Response(200, json={"events": []})

    a, b = ESPNClient(), ESPNClient()
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        a._client = b._client = http
        with provider_health.watch_espn_denials() as incomplete:
            assert a._request_json(url, {"dates": "20260704"}) is None
            assert incomplete.is_set()
        assert health_check()["espn_scoreboards_paused"]
        assert not health_check()["espn_recent_403"]
        for _ in range(100):
            assert b._request_json(url, {"dates": "20261223"}) is None
        assert len(attempts) == 1
        assert b._request_json(other) is None
        assert b._request_json(other) is None
        assert b._request_json(other) == {"events": []}
        clock += 14 * 60
        assert b._request_json(url) is None
        assert len(attempts) == 4
        clock += 60
        assert b._request_json(url) is None
        assert len(attempts) == 5
        assert a._request_json(url) is None
        assert len(attempts) == 5
        clock += 15 * 60
        assert a._request_json(url) == {"events": []}
        assert not health_check()["espn_scoreboards_paused"]
        assert not health_check()["espn_recent_403"]
    assert call_metrics.failures_snapshot() == {"espn:scoreboard:400": 4}
    assert call_metrics.suppressed_snapshot() == {"espn:scoreboard": 102}


@pytest.mark.parametrize("status", [0, 403, 429, 500])
def test_feed_pause_keeps_its_interval_after_unsuccessful_probe(monkeypatch, status):
    clock = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: clock)
    gate = base_client._espn_forbidden["site.api.espn.com"]
    path = "/apis/site/v2/sports/rugby/17567/scoreboard"
    gate.finish(gate.admit(path), 400, path, scoreboard_unavailable=True)
    clock += 15 * 60
    probe = gate.admit(path)
    assert probe is base_client._Admission.SCOREBOARD_PROBE
    gate.finish(probe, status, path)
    clock += 15 * 60 - 1
    assert gate.admit(path) is base_client._Admission.SKIP
    clock += 1
    assert gate.admit(path) is base_client._Admission.SCOREBOARD_PROBE
    assert not gate.warn()
