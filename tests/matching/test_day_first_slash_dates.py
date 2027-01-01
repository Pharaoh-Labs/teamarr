"""A source's slash dates are read in the order the source writes them (#1429).

"2/1" is 1 February for a North American provider and 2 January for most
others. The built-in extraction read every one month-first, so on 1 January
2027 `AU|Kayo 20 - Cagliari v Genoa ‧ Serie A ‧ 10:13 PM AEDT 2/1` was dated
1 February and the date gate refused the game it named, both teams at 100.
The order is learned per source from the batch, as #474 does for a custom
date regex. Stream names are from the issue's support bundle.
"""

import sqlite3
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from teamarr.consumers.matching import matcher as matcher_module
from teamarr.consumers.matching.classifier import (
    _parse_date_string,
    classify_stream,
    infer_date_formats,
)
from teamarr.consumers.matching.matcher import StreamMatcher
from teamarr.consumers.matching.normalizer import (
    _infer_year_for_date,
    normalize_stream,
    slash_date_order,
    slash_dates_are_day_first,
)

NEW_YEARS_DAY = date(2027, 1, 1)

KAYO = [
    "AU|Kayo 20 - Cagliari v Genoa ‧ Serie A ‧ 10:13 PM AEDT 2/1",
    "AU|Kayo 21 - Torino v Venezia ‧ Serie A ‧ 12:55 AM AEDT 3/1",
    "AU|Kayo 07 - Leeds v Everton ‧ Premier League ‧ 06:55 AM AEDT 1/1",
]
DAZN = [
    "CA|DAZN 19 - Nottingham Forest vs. Fulham ‧ Premier League ‧ 09:55 AM EST 2/1",
    "CA|DAZN 11 - Cagliari vs. Genoa ‧ Lega Serie A ‧ 06:25 AM EST 2/1",
]
# A month-first source on the same install, the same week.
US_PACKAGE = [
    "Soccer 01: |EPL| Leeds United vs Everton – 01/01 – 15:00ET",
    "Soccer 01: |EPL| Coventry City vs Brentford – 12/30 – 14:30ET",
    "Soccer 02: |EPL| Brighton vs Man Utd – 01/02 – 07:30ET",
]


def _month_day(name: str, day_first: bool) -> tuple[int, int] | None:
    extracted = normalize_stream(name, day_first=day_first).extracted_date
    return (extracted.month, extracted.day) if extracted else None


def _two_years():
    start = date(2027, 1, 1)
    return [start + timedelta(days=n) for n in range(731)]


def _us_names(today: date, ahead: list[int]) -> list[str]:
    days = [today + timedelta(days=n) for n in ahead]
    return [f"NBA {i}: Lakers vs Celtics {d.month}/{d.day} 7PM ET" for i, d in enumerate(days)]


class TestLearningTheOrder:
    def test_early_january_day_first_source_needs_no_day_above_twelve(self):
        assert slash_date_order(KAYO, today=NEW_YEARS_DAY) is True

    def test_month_first_source_is_month_first(self):
        assert slash_date_order(US_PACKAGE, today=NEW_YEARS_DAY) is False

    def test_one_ambiguous_date_says_nothing(self):
        # Day-first this is tomorrow; month-first it is a card a month out.
        # Both are ordinary, so the names alone do not decide.
        assert slash_date_order(DAZN, today=NEW_YEARS_DAY) is None
        assert slash_dates_are_day_first(DAZN, today=NEW_YEARS_DAY) is False

    def test_a_day_above_twelve_near_today_proves_day_first(self):
        names = ["AU|Kayo 52 - Atalanta v Napoli ‧ Serie A ‧ 06:28 AM AEDT 21/12"]
        assert slash_date_order(names, today=date(2026, 12, 20)) is True

    def test_consecutive_days_are_day_first(self):
        names = ["A v B 8/8", "C v D 9/8", "E v F 10/8"]
        assert slash_date_order(names, today=date(2026, 8, 9)) is True

    def test_same_either_way_and_no_dates_say_nothing(self):
        assert slash_date_order(["A v B 1/1"], today=NEW_YEARS_DAY) is None
        assert slash_date_order(["A v B", "", None], today=NEW_YEARS_DAY) is None

    def test_a_far_off_date_says_nothing(self):
        names = ["FA Cup 01 | Chelsea 15:00 Manchester City 16/05"]
        assert slash_date_order(names, today=NEW_YEARS_DAY) is None

    def test_a_date_written_another_way_is_not_a_sample(self):
        # The dotted date is read first; "12/31" in the title is not the date.
        name = "ESPN UNLTD 030: Soccer: 12/31 - ESPN FC (12.31 12:00 PM ET)"
        assert normalize_stream(name).slash_date is None

    def test_dashes_are_not_read_as_evidence(self):
        # "2-1" is taken by the same pattern and is a score far more often.
        names = ["A v B 2-1", "C v D 3-1", "E v F 13-1"]
        assert slash_date_order(names, today=NEW_YEARS_DAY) is None

    def test_slash_dates_with_a_year(self):
        names = ["A v B 02/01/2027", "C v D 03/01/27"]
        assert slash_date_order(names, today=NEW_YEARS_DAY) is True
        assert slash_date_order(["A v B 01/02/2027"], today=date(2027, 1, 2)) is False


class TestMonthFirstSourcesAreNeverFlipped:
    """The cases an adversarial pass broke the first version with."""

    def test_a_single_card_four_weeks_out(self):
        names = ["UFC 325: Main Card 2/1 10:00PM ET", "UFC 325: Prelims 2/1 8:00PM ET"]
        assert slash_date_order(names, today=date(2027, 1, 4)) is not True

    def test_a_date_with_a_year_a_month_out(self):
        names = ["A v B 03/03/2027", "C v D 04/02/2027"]
        assert slash_date_order(names, today=date(2027, 3, 3)) is not True

    def test_feed_numbers_beside_real_dates(self):
        names = [
            "NBA 0: Lakers vs Celtics 3/2 7:00PM ET",
            "NBA 1: Lakers vs Celtics 3/3 7:00PM ET",
            "NHL: Bruins vs Rangers (Feed 1/3)",
            "NHL: Bruins vs Rangers (Feed 2/3)",
            "NHL: Bruins vs Rangers (Feed 3/3)",
        ]
        assert slash_date_order(names, today=date(2027, 3, 2)) is False

    def test_an_aspect_ratio_beside_real_dates(self):
        names = [
            "NBA 0: Lakers vs Celtics 8/6 7:00PM ET",
            "NBA 1: Lakers vs Celtics 8/7 7:00PM ET",
            "Test 16/9",
        ]
        assert slash_date_order(names, today=date(2027, 8, 6)) is False

    def test_a_24_7_channel_is_never_a_date(self):
        assert slash_date_order(["24/7 NBA Replays"], today=date(2026, 7, 20)) is None

    @pytest.mark.parametrize(
        "ahead", [[0], [1], [7], [0, 1], [0, 1, 2], list(range(7)), [21], [28], [21, 28]]
    )
    def test_every_day_of_two_years(self, ahead):
        for today in _two_years():
            assert slash_date_order(_us_names(today, ahead), today=today) is not True, today

    @pytest.mark.parametrize("ahead", [[0, 1], [0, 1, 2], list(range(7))])
    @pytest.mark.parametrize(
        "noise",
        [
            ["X (Feed 1/3)", "X (Feed 2/3)", "X (Feed 3/3)"],
            ["ESPN 1/2", "ESPN 2/2"],
            ["Test 16/9"],
            ["Odds 15/2"],
            ["MLB Record 10/2"],
        ],
    )
    def test_every_day_of_two_years_with_other_numbers_in_the_names(self, ahead, noise):
        # A source that shows one real date near today is settled by it,
        # whatever else its names carry.
        for today in _two_years():
            names = _us_names(today, ahead) + noise
            assert slash_date_order(names, today=today) is False, today

    def test_known_exposure_no_readable_date_and_two_other_numbers(self):
        # The only date reads the same both ways, and two feed numbers fall
        # near today as day/month. Nothing says month-first, so the names
        # read day-first until the next date that differs (the next day).
        names = ["NBA: Lakers vs Celtics 3/3 7PM ET", "X (Feed 1/3)", "X (Feed 2/3)"]
        assert slash_date_order(names, today=date(2027, 3, 3)) is True
        names[0] = "NBA: Lakers vs Celtics 3/4 7PM ET"
        assert slash_date_order(names, today=date(2027, 3, 4)) is False

    def test_a_day_first_source_with_three_days_listed_is_always_seen(self):
        for today in _two_years():
            days = [today + timedelta(days=n) for n in range(3)]
            names = [f"Arsenal v Chelsea {d.day}/{d.month}" for d in days]
            assert slash_date_order(names, today=today) is True, today


class TestReadingTheDate:
    @pytest.mark.parametrize("name", KAYO[:1] + DAZN[:1])
    def test_issue_streams_are_the_second_of_january(self, name):
        assert _month_day(name, day_first=False) == (2, 1)
        assert _month_day(name, day_first=True) == (1, 2)

    def test_day_above_twelve_is_read_in_a_day_first_source(self):
        name = "AU|Kayo 52 - Atalanta v Napoli ‧ Serie A ‧ 06:28 AM AEDT 21/12"
        assert _month_day(name, day_first=False) is None
        assert _month_day(name, day_first=True) == (12, 21)

    def test_a_date_impossible_in_the_sources_order_is_not_read_the_other_way(self):
        assert _month_day("A v B 12/30", day_first=True) is None

    def test_year_forms(self):
        day_first = normalize_stream("A v B 02/01/2027", day_first=True).extracted_date
        assert day_first == date(2027, 1, 2)
        assert normalize_stream("A v B 02/01/2027").extracted_date == date(2027, 2, 1)

    def test_other_shapes_ignore_the_flag(self):
        for name, expected in (
            ("A v B 2027-02-01", (2, 1)),
            ("A v B Feb 1", (2, 1)),
            ("A v B 1 Feb", (2, 1)),
            ("DAZN CA 010: Leeds vs. Everton (02.01 3:00 PM ET)", (2, 1)),
            ("A v B 2-1", (2, 1)),
        ):
            assert _month_day(name, day_first=True) == expected, name

    def test_classify_stream_carries_the_flag(self):
        classified = classify_stream(KAYO[0], day_first_dates=True)
        extracted = classified.normalized.extracted_date
        assert (extracted.month, extracted.day) == (1, 2)
        assert classified.normalized.extracted_date_trusted is True
        default = classify_stream(KAYO[0]).normalized.extracted_date
        assert (default.month, default.day) == (2, 1)


# ---------------------------------------------------------------------------
# The matcher learns per batch and hands the order to every stream
# ---------------------------------------------------------------------------

SCHEMA = Path(__file__).resolve().parents[2] / "teamarr" / "database" / "schema.sql"


def _db_factory():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA.read_text())
    return conn


def _run_batch(monkeypatch, names: list[str], remembered: bool | None = None):
    """Match a batch; return (day_first flag each stream was classified with, verdict)."""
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
        slash_dates_day_first=remembered,
    )
    result = matcher.match_all([{"id": i, "name": n} for i, n in enumerate(names, 1)], date.today())
    return seen, result.slash_date_order


def _dated(offsets: list[int], day_first: bool) -> list[str]:
    """Stream names for today + offsets, skipping days that read the same both ways."""
    days = [date.today() + timedelta(days=n) for n in offsets]
    days = [d for d in days if d.day != d.month]
    fmt = (lambda d: f"{d.day}/{d.month}") if day_first else (lambda d: f"{d.month}/{d.day}")
    return [f"Arsenal vs Chelsea {fmt(d)}" for d in days]


class TestMatcherBatch:
    def test_day_first_batch_is_classified_day_first(self, monkeypatch):
        seen, verdict = _run_batch(monkeypatch, _dated([0, 1, 2, 3], day_first=True))
        assert verdict is True
        assert seen and all(seen)

    def test_month_first_batch_is_unchanged(self, monkeypatch):
        seen, verdict = _run_batch(monkeypatch, _dated([0, 1, 2, 3], day_first=False))
        assert verdict is False
        assert seen and not any(seen)

    def test_a_batch_that_says_nothing_keeps_the_remembered_order(self, monkeypatch):
        names = ["Arsenal vs Chelsea", "Leeds vs Everton 1/1"]
        seen, verdict = _run_batch(monkeypatch, names, remembered=True)
        assert verdict is None
        assert seen and all(seen)

    def test_a_batch_that_says_nothing_is_month_first_when_nothing_is_remembered(self, monkeypatch):
        seen, verdict = _run_batch(monkeypatch, ["Arsenal vs Chelsea", "Leeds vs Everton 1/1"])
        assert verdict is None
        assert seen and not any(seen)

    def test_a_month_first_vote_overrides_a_remembered_day_first(self, monkeypatch):
        names = _dated([0, 1, 2, 3], day_first=False)
        seen, verdict = _run_batch(monkeypatch, names, remembered=True)
        assert verdict is False
        assert seen and not any(seen)


class TestRememberedOnTheSource:
    def test_round_trip_and_default(self):
        from teamarr.database.groups import get_group, set_slash_date_order

        conn = _db_factory()
        conn.execute("INSERT INTO event_epg_groups (id, name, leagues) VALUES (1, 'Kayo', '[]')")
        assert get_group(conn, 1).slash_dates_day_first is None
        set_slash_date_order(conn, 1, True)
        assert get_group(conn, 1).slash_dates_day_first is True
        set_slash_date_order(conn, 1, False)
        assert get_group(conn, 1).slash_dates_day_first is False

    def test_storing_the_order_does_not_claim_a_managed_source(self):
        from teamarr.database.groups import get_group, set_slash_date_order

        conn = _db_factory()
        conn.execute(
            "INSERT INTO event_epg_groups (id, name, leagues, managed) VALUES (1, 'Kayo', '[]', 1)"
        )
        set_slash_date_order(conn, 1, True)
        assert get_group(conn, 1).managed is True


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

    def test_learning_across_the_year_boundary(self):
        # With today's year these sat eleven months apart on 1 January and
        # the source was learned month-first.
        samples = ["30/12", "31/12", "01/01", "02/01"]
        assert infer_date_formats(samples, today=NEW_YEARS_DAY) == ["%d/%m"]
