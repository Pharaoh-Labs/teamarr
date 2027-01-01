"""A source can declare that its slash dates are day/month (#1429).

"2/1" is 1 February for a North American provider and 2 January for most
others. The built-in extraction reads it month-first, so on 1 January 2027
`AU|Kayo 20 - Cagliari v Genoa ‧ Serie A ‧ 10:13 PM AEDT 2/1` was dated
1 February and the date gate refused the game it named, both teams at 100.
The order is a per-source setting (`event_epg_groups.slash_dates_day_first`):
two attempts at learning it from the names each flipped month-first sources,
because the names do not hold the answer. Stream names are from the issue's
support bundle.
"""

import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from teamarr.api.app import app
from teamarr.consumers.matching import matcher as matcher_module
from teamarr.consumers.matching.classifier import (
    _parse_date_string,
    classify_stream,
    infer_date_formats,
)
from teamarr.consumers.matching.matcher import StreamMatcher
from teamarr.consumers.matching.normalizer import (
    _infer_year_for_date,
    extract_and_mask_datetime,
    normalize_stream,
)
from teamarr.database import init_db

NEW_YEARS_DAY = date(2027, 1, 1)

KAYO = "AU|Kayo 20 - Cagliari v Genoa ‧ Serie A ‧ 10:13 PM AEDT 2/1"
DAZN = "CA|DAZN 19 - Nottingham Forest vs. Fulham ‧ Premier League ‧ 09:55 AM EST 2/1"


def _month_day(name: str, day_first: bool) -> tuple[int, int] | None:
    extracted = normalize_stream(name, day_first=day_first).extracted_date
    return (extracted.month, extracted.day) if extracted else None


class TestReadingTheDate:
    @pytest.mark.parametrize("name", [KAYO, DAZN])
    def test_issue_streams_are_the_second_of_january(self, name):
        assert _month_day(name, day_first=False) == (2, 1)
        assert _month_day(name, day_first=True) == (1, 2)

    def test_day_above_twelve_is_read_in_a_day_first_source(self):
        name = "AU|Kayo 52 - Atalanta v Napoli ‧ Serie A ‧ 06:28 AM AEDT 21/12"
        assert _month_day(name, day_first=False) is None
        assert _month_day(name, day_first=True) == (12, 21)

    def test_a_date_impossible_day_first_is_not_read_the_other_way(self):
        assert _month_day("A v B 12/30", day_first=True) is None

    def test_year_forms(self):
        day_first = normalize_stream("A v B 02/01/2027", day_first=True).extracted_date
        assert day_first == date(2027, 1, 2)
        assert normalize_stream("A v B 02/01/27", day_first=True).extracted_date == date(2027, 1, 2)
        assert normalize_stream("A v B 02/01/2027").extracted_date == date(2027, 2, 1)

    def test_other_shapes_ignore_the_setting(self):
        for name, expected in (
            ("A v B 2027-02-01", (2, 1)),
            ("A v B Feb 1", (2, 1)),
            ("A v B 1 Feb", (2, 1)),
            ("DAZN CA 010: Leeds vs. Everton (02.01 3:00 PM ET)", (2, 1)),
            # The same pattern takes a dash, which is a score far more often.
            ("A v B 2-1", (2, 1)),
        ):
            assert _month_day(name, day_first=True) == expected, name

    def test_24_7_is_never_a_date(self):
        assert _month_day("24/7 NBA Replays: Lakers vs Celtics", day_first=True) is None
        assert _month_day("24/7 NBA Replays: Lakers vs Celtics", day_first=False) is None

    def test_the_masked_text_is_the_same_either_way(self):
        off = extract_and_mask_datetime(KAYO)
        on = extract_and_mask_datetime(KAYO, day_first=True)
        assert len(off) == len(on) == 4
        assert off[0] == on[0]
        assert off[2:] == on[2:]

    def test_classify_stream_carries_the_setting(self):
        classified = classify_stream(KAYO, day_first_dates=True)
        extracted = classified.normalized.extracted_date
        assert (extracted.month, extracted.day) == (1, 2)
        assert classified.normalized.extracted_date_trusted is True
        default = classify_stream(KAYO).normalized.extracted_date
        assert (default.month, default.day) == (2, 1)


# ---------------------------------------------------------------------------
# The matcher hands the source's setting to every stream name, never learns it
# ---------------------------------------------------------------------------

SCHEMA = Path(__file__).resolve().parents[2] / "teamarr" / "database" / "schema.sql"


def _db_factory():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.read_text())
    return conn


def _classified_with(monkeypatch, names: list[str], **matcher_kwargs) -> list[bool]:
    seen: list[bool] = []
    real = matcher_module.classify_stream

    def spy(*args, **kwargs):
        seen.append(kwargs.get("day_first_dates", False))
        return real(*args, **kwargs)

    monkeypatch.setattr(matcher_module, "classify_stream", spy)
    service = MagicMock()
    service.get_events.return_value = []
    matcher = StreamMatcher(
        service=service,
        db_factory=_db_factory,
        group_id=1,
        search_leagues=["eng.1"],
        include_leagues=["eng.1"],
        **matcher_kwargs,
    )
    matcher.match_all([{"id": i, "name": n} for i, n in enumerate(names, 1)], date.today())
    return seen


# Names that say day/month as loudly as names can.
LOUD_DAY_FIRST = ["Arsenal vs Chelsea 21/12", "Leeds vs Everton 22/12", "Fulham vs Spurs 23/12"]


class TestMatcher:
    def test_setting_on_reaches_every_stream(self, monkeypatch):
        seen = _classified_with(monkeypatch, [KAYO, DAZN], slash_dates_day_first=True)
        assert seen and all(seen)

    def test_setting_off_is_month_first_whatever_the_names_say(self, monkeypatch):
        seen = _classified_with(monkeypatch, LOUD_DAY_FIRST)
        assert seen and not any(seen)


# ---------------------------------------------------------------------------
# The setting on the source: default off, create, update, upgrade
# ---------------------------------------------------------------------------

client = TestClient(app)


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()


def _make_group(name: str, **extra) -> int:
    resp = client.post("/api/v1/groups", json={"name": name, "leagues": ["eng.1"], **extra})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _get(gid: int) -> dict:
    return client.get(f"/api/v1/groups/{gid}").json()


class TestTheSetting:
    def test_per_source_and_off_by_default(self, isolated_db):
        on = _make_group("Kayo", slash_dates_day_first=True)
        default = _make_group("ESPN+")
        assert _get(on)["slash_dates_day_first"] is True
        assert _get(default)["slash_dates_day_first"] is False

        listed = {g["id"]: g for g in client.get("/api/v1/groups").json()["groups"]}
        assert listed[on]["slash_dates_day_first"] is True

    def test_update_changes_it_and_an_unrelated_update_leaves_it(self, isolated_db):
        gid = _make_group("Kayo")
        assert (
            client.put(f"/api/v1/groups/{gid}", json={"slash_dates_day_first": True}).status_code
            == 200
        )
        assert _get(gid)["slash_dates_day_first"] is True
        assert (
            client.put(f"/api/v1/groups/{gid}", json={"display_name": "Kayo AU"}).status_code == 200
        )
        assert _get(gid)["slash_dates_day_first"] is True
        assert (
            client.put(f"/api/v1/groups/{gid}", json={"slash_dates_day_first": False}).status_code
            == 200
        )
        assert _get(gid)["slash_dates_day_first"] is False

    def test_changing_it_drops_the_sources_cached_verdicts_but_not_the_users_picks(
        self, isolated_db
    ):
        from teamarr.database import get_db

        gid = _make_group("Kayo")
        other = _make_group("ESPN+")
        rows = [
            (gid, 1, "a", "__FAILED__", 0),
            (gid, 2, "b", "401", 0),
            (gid, 3, "c", "402", 1),
            (other, 4, "d", "403", 0),
        ]
        with get_db() as conn:
            for group_id, stream_id, name, event_id, corrected in rows:
                conn.execute(
                    "INSERT INTO stream_match_cache (fingerprint, group_id, stream_id,"
                    " stream_name, event_id, league, cached_event_data, last_seen_generation,"
                    " user_corrected) VALUES (?, ?, ?, ?, ?, 'eng.1', '{}', 1, ?)",
                    (f"fp{stream_id}", group_id, stream_id, name, event_id, corrected),
                )

        def cached() -> set[int]:
            with get_db() as conn:
                return {r[0] for r in conn.execute("SELECT stream_id FROM stream_match_cache")}

        # An edit that leaves the setting as it is clears nothing.
        client.put(f"/api/v1/groups/{gid}", json={"slash_dates_day_first": False})
        assert cached() == {1, 2, 3, 4}
        client.put(f"/api/v1/groups/{gid}", json={"slash_dates_day_first": True})
        assert cached() == {3, 4}

    def test_an_existing_database_gains_the_column_off(self, tmp_path, monkeypatch):
        path = tmp_path / "old.db"
        init_db(path)
        conn = sqlite3.connect(path)
        conn.execute("INSERT INTO event_epg_groups (name, leagues) VALUES ('old source', '[]')")
        conn.execute("ALTER TABLE event_epg_groups DROP COLUMN slash_dates_day_first")
        conn.commit()
        conn.close()

        monkeypatch.setenv("DATABASE_PATH", str(path))
        init_db(path)
        conn = sqlite3.connect(path)
        try:
            (notnull, default) = conn.execute(
                "SELECT [notnull], dflt_value FROM pragma_table_info('event_epg_groups') "
                "WHERE name = 'slash_dates_day_first'"
            ).fetchone()
            assert (notnull, default) == (1, "0")
            values = [
                r[0] for r in conn.execute("SELECT slash_dates_day_first FROM event_epg_groups")
            ]
            assert values and not any(values)
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# A custom-regex date without a year takes the nearest year
# ---------------------------------------------------------------------------


class TestYearlessCustomDates:
    def test_nearest_year_not_the_current_one(self):
        assert _infer_year_for_date(12, 21, NEW_YEARS_DAY) == date(2026, 12, 21)
        assert _infer_year_for_date(1, 2, date(2026, 12, 30)) == date(2027, 1, 2)
        assert _infer_year_for_date(2, 30, NEW_YEARS_DAY) is None

    def test_parse_date_string_agrees_with_the_built_in_extraction(self):
        for text in ("21/12", "Dec 21", "2/1", "15.07"):
            parsed = _parse_date_string(text)
            assert parsed == _infer_year_for_date(parsed.month, parsed.day), text

    def test_learning_a_custom_format_across_the_year_boundary(self):
        # With today's year these sat eleven months apart on 1 January and
        # the source was learned month-first.
        samples = ["30/12", "31/12", "01/01", "02/01"]
        assert infer_date_formats(samples, today=NEW_YEARS_DAY) == ["%d/%m"]
