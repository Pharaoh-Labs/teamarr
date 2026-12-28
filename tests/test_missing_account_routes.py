"""Routes for sources whose M3U account is gone from Dispatcharr (#1405)."""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from teamarr.api.app import app
from teamarr.database import init_db

client = TestClient(app)


@pytest.fixture()
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    init_db()
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO event_epg_groups (name, leagues, m3u_group_id, m3u_group_name, "
        "m3u_account_id, m3u_account_name, account_missing) VALUES (?, '[]', ?, ?, 7, 'CRX', ?)",
        [("NFL", 10, "USA: NFL", 1), ("Shared", 11, "Shared", 0)],
    )
    conn.execute(
        "INSERT INTO m3u_account_absences (m3u_account_id, absent_runs, first_absent_at) "
        "VALUES (7, 3, datetime('now'))"
    )
    conn.commit()
    conn.close()
    return path


def test_list_keep_and_remove(db_path):
    (account,) = client.get("/api/v1/groups/missing-accounts").json()
    assert account["account_id"] == 7
    assert account["account_name"] == "CRX"
    assert account["dismissed"] is False
    assert [s["name"] for s in account["sources"]] == ["NFL"]
    assert account["first_absent_at"].endswith("+00:00")

    assert client.post("/api/v1/groups/missing-accounts/7/keep").json()["kept"] is True
    (account,) = client.get("/api/v1/groups/missing-accounts").json()
    assert account["dismissed"] is True

    resp = client.delete("/api/v1/groups/missing-accounts/7")
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "sources_removed": 1, "candidates_removed": 0}
    assert client.get("/api/v1/groups/missing-accounts").json() == []
    names = [g["name"] for g in client.get("/api/v1/groups").json()["groups"]]
    assert "NFL" not in names
    assert "Shared" in names


def test_remove_refuses_an_account_that_is_not_gone(db_path):
    resp = client.delete("/api/v1/groups/missing-accounts/8")
    assert resp.status_code == 404
