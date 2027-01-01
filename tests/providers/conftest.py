"""Fixtures shared by the ESPN wire tests."""

import httpx
import pytest

from teamarr.database import get_db, init_db
from teamarr.providers import base_client
from teamarr.services.league_mappings import LeagueMappingService
from teamarr.utilities import call_metrics as metrics


@pytest.fixture
def transport(monkeypatch):
    """Use the production HTTP client factory, replacing only the transport."""
    original = httpx.Client
    clients = []

    def install(respond):
        sends = []

        def record(request):
            sends.append(request)
            return respond(request)

        def make_client(**kwargs):
            client = original(**kwargs, transport=httpx.MockTransport(record))
            clients.append(client)
            return client

        monkeypatch.setattr(base_client.httpx, "Client", make_client)
        return sends

    monkeypatch.setattr(base_client, "_sleep", lambda _: None)
    monkeypatch.setattr(
        base_client,
        "_espn_forbidden",
        {host: base_client._ForbiddenCooldown(host) for host in base_client._espn_forbidden},
    )
    monkeypatch.setattr(base_client, "_cooldowns", {})
    metrics.reset()
    yield install
    for client in clients:
        client.close()
    metrics.reset()


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()
    monkeypatch.setattr(
        "teamarr.services.league_mappings._league_mapping_service", LeagueMappingService(get_db)
    )
    return get_db
