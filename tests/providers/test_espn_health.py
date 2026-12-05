"""The ESPN warning follows real response statuses, independently of run metrics."""

import httpx

from teamarr.api.routes.health import health_check
from teamarr.providers import base_client
from teamarr.providers.base_client import BaseHTTPClient
from teamarr.providers.espn.client import ESPNClient
from teamarr.utilities import call_metrics, provider_health


def test_espn_warning_expires_after_the_latest_403(monkeypatch):
    now = 100.0
    monkeypatch.setattr(provider_health, "monotonic", lambda: now)
    monkeypatch.setattr(base_client, "_monotonic", lambda: now)
    monkeypatch.setattr(provider_health, "_last_espn_forbidden", None)
    responses = iter([403, 404, 403, 200, 403])
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(next(responses), json={})

    espn = ESPNClient()
    other = BaseHTTPClient()
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        espn._client = other._client = http
        assert health_check()["espn_recent_403"] is False
        assert other._request_json("https://other.test/scoreboard") is None
        assert espn.get_scoreboard("nfl", sport_league=("football", "nfl")) is None
        assert health_check()["espn_recent_403"] is False

        with call_metrics.excluded():
            assert espn.get_scoreboard("nfl", sport_league=("football", "nfl")) is None
        assert health_check()["espn_recent_403"] is True

        call_metrics.reset()
        now += 600
        assert espn.get_scoreboard("nfl", sport_league=("football", "nfl")) == {}
        assert health_check()["espn_recent_403"] is True
        assert espn.get_scoreboard("nfl", sport_league=("football", "nfl")) is None

        now += 899
        assert health_check()["espn_recent_403"] is True
        now += 1
        assert health_check()["espn_recent_403"] is False
        assert len(requests) == 5
