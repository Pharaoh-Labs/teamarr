"""ESPN team-sport scoreboards reject ranged dates (#873)."""

from datetime import date

import httpx

from teamarr.providers.espn.client import ESPNClient
from teamarr.providers.espn.provider import ESPNProvider


def test_team_sport_span_declines_without_calling_espn():
    class Client:
        def get_scoreboard(self, *args, **kwargs):
            raise AssertionError("ESPN rejects ranged team-sport scoreboards")

    provider = ESPNProvider(client=Client())
    assert provider.get_events_span("nfl", date(2026, 9, 25), date(2026, 9, 27)) is None


def test_bundesliga_preview_cannot_pause_daily_scoreboard():
    def scoreboard(request):
        if "-" in request.url.params.get("dates", ""):
            return httpx.Response(400, json={"message": "Failed to get events endpoint."})
        return httpx.Response(200, json={"events": []})

    client = ESPNClient()
    provider = ESPNProvider(client=client)
    with httpx.Client(transport=httpx.MockTransport(scoreboard)) as http:
        client._client = http
        assert provider.get_recent_final("ger.1") is None
        assert client.get_scoreboard("ger.1", "20270108", ("soccer", "ger.1")) == {"events": []}
