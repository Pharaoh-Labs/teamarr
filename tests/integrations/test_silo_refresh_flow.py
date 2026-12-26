"""Silo in the post-generation media refresh and its settings route (#1396)."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from teamarr.consumers.generation_pipeline import media_refresh
from teamarr.consumers.generation_pipeline.media_refresh import (
    get_media_refresh_jobs,
    media_server_outcome,
    refresh_one_media_server,
)
from teamarr.database import get_db, init_db
from teamarr.database.settings import get_silo_settings, update_silo_settings


def _server(**kw):
    base = {
        "name": "Den",
        "url": "http://silo:8096",
        "api_key": "sa_key",
        "source_id": "src-1",
        "guide_source_id": "gd-1",
    }
    return SimpleNamespace(**{**base, **kw})


class FakeClient:
    calls: list[str] = []
    lineup = {"success": True, "duration": 1.0}
    guide = {"success": True, "duration": 2.0}

    def __init__(self, base_url, api_key="", source_id="", guide_source_id=""):
        self.source_id, self.guide_source_id = source_id, guide_source_id
        type(self).api_key = api_key

    def refresh_source(self, **_kw):
        self.calls.append("lineup")
        return dict(self.lineup)

    def refresh_guide(self, **_kw):
        self.calls.append("guide")
        return dict(self.guide)


@pytest.fixture
def fake(monkeypatch):
    FakeClient.calls = []
    FakeClient.lineup = {"success": True, "duration": 1.0}
    FakeClient.guide = {"success": True, "duration": 2.0}
    monkeypatch.setattr(media_refresh, "SiloClient", FakeClient)
    return FakeClient


def _refresh(server):
    return refresh_one_media_server("silo", server, lambda *_a: None, lambda: False, None)


def test_lineup_is_refreshed_before_the_guide(fake):
    outcome = _refresh(_server())

    assert fake.calls == ["lineup", "guide"]
    assert fake.api_key == "sa_key"
    flat = media_server_outcome("silo", "Den", outcome)
    assert flat["success"] is True
    assert flat["duration"] == 3.0


def test_a_held_lineup_fails_the_server_and_the_guide_still_runs(fake):
    fake.lineup = {"success": False, "held": True, "message": "Silo held the lineup refresh"}

    outcome = _refresh(_server())

    assert fake.calls == ["lineup", "guide"]
    flat = media_server_outcome("silo", "Den", outcome)
    assert flat["success"] is False
    assert flat["error"] == "Silo held the lineup refresh"


def test_only_the_configured_id_is_refreshed(fake):
    outcome = _refresh(_server(source_id=None))

    assert fake.calls == ["guide"]
    assert outcome["m3u"] is None
    assert media_server_outcome("silo", "Den", outcome)["success"] is True


def test_no_ids_refreshes_nothing_and_is_not_a_success(fake):
    outcome = _refresh(_server(source_id="", guide_source_id=None))

    assert fake.calls == []
    assert media_server_outcome("silo", "Den", outcome)["success"] is False


# ---------------------------------------------------------------------------
# Settings: jobs and the route's key handling
# ---------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "silo.db"))
    init_db()
    return get_db


def test_jobs_include_silo_only_while_enabled(db):
    entry = {"name": "Den", "url": "http://silo:8096/", "api_key": "sa_key", "source_id": "s"}
    with db() as conn:
        update_silo_settings(conn, enabled=False, servers=[entry])
    assert [k for k, _s in get_media_refresh_jobs(db)] == []

    with db() as conn:
        update_silo_settings(conn, enabled=True)
    [(kind, server)] = get_media_refresh_jobs(db)
    assert kind == "silo"
    assert server.url == "http://silo:8096"
    assert server.guide_source_id is None


def test_route_masks_the_key_and_keeps_it_when_sent_back_masked(db):
    from teamarr.api.app import create_app

    api = TestClient(create_app())
    entry = {
        "name": "Den",
        "url": "http://silo:8096",
        "api_key": "sa_secret",
        "source_id": "src-1",
        "guide_source_id": "gd-1",
    }
    saved = api.put("/api/v1/settings/silo", json={"enabled": True, "servers": [entry]}).json()
    assert saved["servers"][0]["api_key"] == "********"

    again = api.put(
        "/api/v1/settings/silo",
        json={"servers": [{**saved["servers"][0], "guide_source_id": "gd-2"}]},
    ).json()
    assert again["enabled"] is True
    assert again["servers"][0]["guide_source_id"] == "gd-2"
    with db() as conn:
        assert get_silo_settings(conn).servers[0].api_key == "sa_secret"
    assert api.get("/api/v1/settings").json()["silo"]["servers"][0]["api_key"] == "********"
