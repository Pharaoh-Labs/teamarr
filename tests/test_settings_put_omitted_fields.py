"""A settings PUT leaves alone what the body does not mention (#1367).

For settings where NULL is a real value, the database layer reads None as
"clear". The routes passed Pydantic's default None straight through, so a save
naming one field cleared the default channel group, the team channel group, the
stream profile, the group mode and the untagged label. Channels were then
created without a group and landed in Dispatcharr's own Default Group.
"""

import pytest

from teamarr.database import get_db

CLEARABLE = {
    "default_channel_profile_ids": [3, 5],
    "default_stream_profile_id": 7,
    "default_channel_group_id": 4370,
    "default_channel_group_mode": "{sport}",
    "untagged_keyword_label": "Main",
    "managed_team_channel_profile_ids": [9],
    "managed_team_channel_group_id": 4368,
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from teamarr.api.app import app
    from teamarr.database.connection import init_db

    path = tmp_path / "test.db"
    init_db(path)
    monkeypatch.setenv("DATABASE_PATH", str(path))
    return TestClient(app)


def _dispatcharr(client) -> dict:
    return client.get("/api/v1/settings/dispatcharr").json()


@pytest.fixture
def configured(client):
    resp = client.put("/api/v1/settings/dispatcharr", json=CLEARABLE)
    assert resp.status_code == 200, resp.text
    assert {k: resp.json()[k] for k in CLEARABLE} == CLEARABLE
    return client


def test_a_one_field_save_keeps_every_other_setting(configured):
    resp = configured.put(
        "/api/v1/settings/dispatcharr", json={"managed_team_channel_exception_keywords": True}
    )
    assert resp.status_code == 200, resp.text
    after = _dispatcharr(configured)
    assert after["managed_team_channel_exception_keywords"] is True
    assert {k: after[k] for k in CLEARABLE} == CLEARABLE


@pytest.mark.parametrize("field", sorted(CLEARABLE))
def test_an_explicit_null_still_clears(configured, field):
    resp = configured.put("/api/v1/settings/dispatcharr", json={field: None})
    assert resp.status_code == 200, resp.text
    after = _dispatcharr(configured)
    # A cleared group mode reads back as the default, 'static'.
    assert after[field] == ("static" if field == "default_channel_group_mode" else None)
    assert {k: after[k] for k in CLEARABLE if k != field} == {
        k: v for k, v in CLEARABLE.items() if k != field
    }


def test_a_blank_untagged_label_clears_it(configured):
    configured.put("/api/v1/settings/dispatcharr", json={"untagged_keyword_label": "  "})
    assert _dispatcharr(configured)["untagged_keyword_label"] is None


def test_scheduler_save_keeps_the_channel_reset_cron(client):
    client.put("/api/v1/settings/scheduler", json={"channel_reset_cron": "0 4 * * *"})
    resp = client.put("/api/v1/settings/scheduler", json={"source_idle_days": 21})
    assert resp.status_code == 200, resp.text
    assert resp.json()["channel_reset_cron"] == "0 4 * * *"
    assert (
        client.put("/api/v1/settings/scheduler", json={"channel_reset_cron": None}).json()[
            "channel_reset_cron"
        ]
        is None
    )


def test_lifecycle_save_keeps_the_range_end_it_does_not_mention(client):
    body = client.get("/api/v1/settings/lifecycle").json()
    body["channel_range_start"], body["channel_range_end"] = 5000, 5999
    assert client.put("/api/v1/settings/lifecycle", json=body).status_code == 200
    partial = {k: v for k, v in body.items() if k != "channel_range_end"}
    resp = client.put("/api/v1/settings/lifecycle", json=partial)
    assert resp.status_code == 200, resp.text
    assert resp.json()["channel_range_end"] == 5999
    with get_db() as conn:
        assert conn.execute("SELECT channel_range_end FROM settings").fetchone()[0] == 5999
    body["channel_range_end"] = None
    assert client.put("/api/v1/settings/lifecycle", json=body).json()["channel_range_end"] is None
