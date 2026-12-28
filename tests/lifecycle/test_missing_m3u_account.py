"""Sources whose M3U account is gone from Dispatcharr (#1405).

Dispatcharr keeps a removed account's channel groups as empty groups, so the
group-exists check kept such sources marked present. The account's absence is
counted per run and, after three in a row, its sources that read nothing are
flagged for the user to remove. Nothing is deleted without the user.
"""

import contextlib
import sqlite3
from types import SimpleNamespace

import pytest

import teamarr.consumers.source_lifecycle.missing as missing
from teamarr.consumers.source_lifecycle import detect_stale_groups
from teamarr.database.missing_accounts import (
    ACCOUNT_ABSENT_RUNS_BEFORE_PROMPT,
    get_missing_accounts,
    keep_missing_account,
    remove_missing_account,
)
from tests.helpers import SCHEMA_PATH


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA_PATH.read_text())
    conn.execute("UPDATE settings SET source_missing_delete_days = 1")
    return conn


def _factory(conn):
    @contextlib.contextmanager
    def factory():
        yield conn
        conn.commit()

    return factory


def _source(conn, name, group_id, account_id, *, account_name="CRX", enabled=1, managed=0):
    conn.execute(
        "INSERT INTO event_epg_groups (name, leagues, m3u_group_id, m3u_group_name, "
        "m3u_account_id, m3u_account_name, enabled, managed, source_last_seen) "
        "VALUES (?, '[]', ?, ?, ?, ?, ?, ?, datetime('now', '-30 day'))",
        (name, group_id, name, account_id, account_name, enabled, managed),
    )
    conn.commit()


class _Dispatcharr:
    """Groups as (id, name, carrying accounts); accounts as (id, name) or a failure."""

    def __init__(self, groups, accounts):
        self.groups = groups
        self.accounts = accounts
        self.m3u = SimpleNamespace(list_groups=self._groups, list_accounts=self._accounts)

    def _groups(self):
        return [SimpleNamespace(id=g[0], name=g[1], m3u_accounts=g[2]) for g in self.groups]

    def _accounts(self, include_custom=False):
        if isinstance(self.accounts, Exception):
            raise self.accounts
        return [SimpleNamespace(id=a[0], name=a[1]) for a in self.accounts]


@pytest.fixture
def dispatcharr(monkeypatch):
    fake = _Dispatcharr(groups=[], accounts=[])
    monkeypatch.setattr(missing, "get_dispatcharr_connection", lambda db_factory=None: fake)
    return fake


def _runs(conn, count):
    for _ in range(count):
        detect_stale_groups(_factory(conn))


def _flags(conn):
    return {
        row["name"]: row["account_missing"]
        for row in conn.execute("SELECT name, account_missing FROM event_epg_groups")
    }


def test_sources_are_flagged_after_three_runs_and_not_before(dispatcharr):
    conn = _db()
    _source(conn, "NFL", 10, 7)
    _source(conn, "NBA", 11, 7, enabled=0, managed=1)
    _source(conn, "Other provider", 20, 8, account_name="Aura")
    dispatcharr.groups = [(10, "NFL", []), (11, "NBA", []), (20, "Other provider", [8])]
    dispatcharr.accounts = [(8, "Aura")]

    _runs(conn, ACCOUNT_ABSENT_RUNS_BEFORE_PROMPT - 1)
    assert _flags(conn) == {"NFL": 0, "NBA": 0, "Other provider": 0}
    assert get_missing_accounts(conn) == []

    _runs(conn, 1)
    assert _flags(conn) == {"NFL": 1, "NBA": 1, "Other provider": 0}
    (account,) = get_missing_accounts(conn)
    assert account["account_id"] == 7
    assert account["account_name"] == "CRX"
    assert account["dismissed"] is False
    assert {s["name"] for s in account["sources"]} == {"NFL", "NBA"}


def test_nothing_is_deleted_or_marked_missing_however_long_the_account_is_gone(dispatcharr):
    """The delete-after-N-days setting never reads the account flag."""
    conn = _db()
    _source(conn, "NFL", 10, 7)
    dispatcharr.groups = [(10, "NFL", [])]
    dispatcharr.accounts = [(8, "Aura")]

    _runs(conn, 10)

    row = conn.execute("SELECT source_missing, account_missing FROM event_epg_groups").fetchone()
    assert (row["source_missing"], row["account_missing"]) == (0, 1)


@pytest.mark.parametrize("accounts", [[], RuntimeError("Dispatcharr is down")])
def test_an_unreadable_or_empty_account_list_counts_nothing(dispatcharr, accounts):
    conn = _db()
    _source(conn, "NFL", 10, 7)
    dispatcharr.groups = [(10, "NFL", [])]
    dispatcharr.accounts = accounts

    _runs(conn, 5)

    assert conn.execute("SELECT COUNT(*) FROM m3u_account_absences").fetchone()[0] == 0
    assert _flags(conn) == {"NFL": 0}


def test_an_absent_run_between_present_ones_starts_the_count_again(dispatcharr):
    conn = _db()
    _source(conn, "NFL", 10, 7)
    dispatcharr.groups = [(10, "NFL", [])]
    for accounts in ([(8, "Aura")], [(8, "Aura")], [(7, "CRX"), (8, "Aura")], [(8, "Aura")]):
        dispatcharr.accounts = accounts
        _runs(conn, 1)
    assert _flags(conn) == {"NFL": 0}
    absent_runs = conn.execute("SELECT absent_runs FROM m3u_account_absences").fetchone()[0]
    assert absent_runs == 1


def test_an_account_reimported_under_its_name_is_healed_not_counted(dispatcharr):
    conn = _db()
    _source(conn, "NFL", 10, 7)
    _source(conn, "NBA", 11, 7, enabled=0)
    dispatcharr.groups = [(10, "NFL", [12]), (11, "NBA", [12])]
    dispatcharr.accounts = [(12, "CRX")]

    _runs(conn, 5)

    assert conn.execute("SELECT COUNT(*) FROM m3u_account_absences").fetchone()[0] == 0
    assert _flags(conn) == {"NFL": 0, "NBA": 0}
    healed = conn.execute("SELECT m3u_account_id FROM event_epg_groups WHERE name = 'NFL'")
    assert healed.fetchone()[0] == 12


def test_a_source_on_a_group_another_account_still_carries_is_left_alone(dispatcharr):
    conn = _db()
    _source(conn, "Shared", 10, 7)
    _source(conn, "Emptied", 11, 7)
    dispatcharr.groups = [(10, "Shared", [8]), (11, "Emptied", [])]
    dispatcharr.accounts = [(8, "Aura")]

    _runs(conn, 3)

    assert _flags(conn) == {"Shared": 0, "Emptied": 1}
    (account,) = get_missing_accounts(conn)
    assert [s["name"] for s in account["sources"]] == ["Emptied"]


def test_keep_stops_the_question_and_leaves_the_sources_removable(dispatcharr):
    conn = _db()
    _source(conn, "NFL", 10, 7)
    dispatcharr.groups = [(10, "NFL", [])]
    dispatcharr.accounts = [(8, "Aura")]
    _runs(conn, 3)

    assert keep_missing_account(conn, 7) is True
    _runs(conn, 2)

    (account,) = get_missing_accounts(conn)
    assert account["dismissed"] is True
    assert _flags(conn) == {"NFL": 1}
    assert remove_missing_account(conn, 7)["sources_removed"] == 1


def test_an_account_that_returns_and_leaves_again_is_asked_about_again(dispatcharr):
    conn = _db()
    _source(conn, "NFL", 10, 7)
    dispatcharr.groups = [(10, "NFL", [])]
    dispatcharr.accounts = [(8, "Aura")]
    _runs(conn, 3)
    keep_missing_account(conn, 7)

    dispatcharr.accounts = [(7, "CRX"), (8, "Aura")]
    _runs(conn, 1)
    assert _flags(conn) == {"NFL": 0}

    dispatcharr.accounts = [(8, "Aura")]
    _runs(conn, 3)
    (account,) = get_missing_accounts(conn)
    assert account["dismissed"] is False


def test_remove_deletes_flagged_sources_and_candidates_and_nothing_else(dispatcharr):
    conn = _db()
    _source(conn, "NFL", 10, 7)
    _source(conn, "NBA", 11, 7, enabled=0, managed=1)
    _source(conn, "Shared", 12, 7)
    _source(conn, "Other provider", 20, 8, account_name="Aura")
    for group_id, account_id, status in ((10, 7, "accepted"), (13, 7, "new"), (20, 8, "new")):
        conn.execute(
            "INSERT INTO source_candidates (m3u_group_id, m3u_group_name, m3u_account_id, status) "
            "VALUES (?, 'g', ?, ?)",
            (group_id, account_id, status),
        )
    dispatcharr.groups = [
        (10, "NFL", []),
        (11, "NBA", []),
        (12, "Shared", [8]),
        (20, "Other provider", [8]),
    ]
    dispatcharr.accounts = [(8, "Aura")]
    _runs(conn, 3)

    result = remove_missing_account(conn, 7)

    assert result == {"sources_removed": 2, "candidates_removed": 2, "found": True}
    assert set(_flags(conn)) == {"Shared", "Other provider"}
    left = conn.execute("SELECT m3u_account_id FROM source_candidates").fetchall()
    assert [row[0] for row in left] == [8]
    # A dismissal would be matched by name and hide the group if the account
    # came back; the rows are gone instead.
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM source_candidates WHERE status = 'dismissed'"
        ).fetchone()[0]
        == 0
    )


def test_remove_is_refused_for_an_account_not_recorded_as_gone(dispatcharr):
    conn = _db()
    _source(conn, "NFL", 10, 7)
    dispatcharr.groups = [(10, "NFL", [])]
    dispatcharr.accounts = [(8, "Aura")]
    _runs(conn, 1)  # absent once: below the threshold

    assert remove_missing_account(conn, 7)["found"] is False
    assert remove_missing_account(conn, 8)["found"] is False
    assert conn.execute("SELECT COUNT(*) FROM event_epg_groups").fetchone()[0] == 1
