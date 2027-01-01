"""A source's slash dates are read in the order the source writes them (#1429).

"2/1" is 1 February for a North American provider and 2 January for most
others. The built-in extraction read every one month-first, so on 1 January
2027 `AU|Kayo 20 - Cagliari v Genoa ‧ Serie A ‧ 10:13 PM AEDT 2/1` was dated
1 February and the date gate refused the game it named, both teams at 100.
The order is learned per source from the batch, as #474 does for a custom
date regex. Stream names are from the issue's support bundle.
"""

import sqlite3
from datetime import date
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


class TestLearningTheOrder:
    def test_early_january_day_first_source_needs_no_day_above_twelve(self):
        assert slash_dates_are_day_first(KAYO, today=NEW_YEARS_DAY) is True

    def test_a_single_ambiguous_date_next_to_today_is_day_first(self):
        assert slash_dates_are_day_first(DAZN, today=NEW_YEARS_DAY) is True

    def test_month_first_source_stays_month_first(self):
        assert slash_dates_are_day_first(US_PACKAGE, today=NEW_YEARS_DAY) is False

    def test_a_day_above_twelve_near_today_proves_day_first(self):
        names = ["AU|Kayo 52 - Atalanta v Napoli ‧ Serie A ‧ 06:28 AM AEDT 21/12"]
        assert slash_dates_are_day_first(names, today=date(2026, 12, 20)) is True

    def test_consecutive_days_across_a_month_are_day_first(self):
        # 8/8, 9/8, 10/8 on 9 August: all three inside the window either way
        # (8 Aug, 8 Sep, 8 Oct); the tighter reading wins (#553's case).
        names = ["A v B 8/8", "C v D 9/8", "E v F 10/8"]
        assert slash_dates_are_day_first(names, today=date(2026, 8, 9)) is True

    def test_same_either_way_and_no_dates_are_month_first(self):
        assert slash_dates_are_day_first(["A v B 1/1"], today=NEW_YEARS_DAY) is False
        assert slash_dates_are_day_first(["A v B", "", None], today=NEW_YEARS_DAY) is False

    def test_a_24_7_channel_proves_nothing(self):
        names = ["24/7 NBA Replays", "Lakers vs Celtics 7/20", "Knicks vs Nets 7/21"]
        assert slash_dates_are_day_first(names, today=date(2026, 7, 20)) is False
        assert slash_dates_are_day_first(["24/7 NBA Replays"], today=date(2026, 7, 20)) is False

    def test_a_far_off_date_proves_nothing(self):
        # The only slash date in the source is months away: no evidence.
        names = ["FA Cup 01 | Chelsea 15:00 Manchester City 16/05"]
        assert slash_dates_are_day_first(names, today=NEW_YEARS_DAY) is False

    def test_dashes_are_not_read_as_evidence(self):
        # "2-1" is taken by the same pattern and is a score far more often.
        names = ["A v B 2-1", "C v D 3-1", "E v F 13-1"]
        assert slash_dates_are_day_first(names, today=NEW_YEARS_DAY) is False

    def test_a_date_written_another_way_is_not_a_sample(self):
        # The dotted date is read first; "12/31" in the title is not the date.
        name = "ESPN UNLTD 030: Soccer: 12/31 - ESPN FC (12.31 12:00 PM ET)"
        assert normalize_stream(name).slash_date is None

    def test_slash_dates_with_a_year(self):
        names = ["A v B 02/01/2027", "C v D 03/01/27"]
        assert slash_dates_are_day_first(names, today=NEW_YEARS_DAY) is True
        assert slash_dates_are_day_first(["A v B 01/02/2027"], today=date(2027, 1, 2)) is False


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


def _classified_with(monkeypatch, names: list[str]) -> list[bool]:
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
    )
    matcher.match_all([{"id": i, "name": n} for i, n in enumerate(names, 1)], date.today())
    return seen


class TestMatcherBatch:
    def _near_today(self, day_first: bool) -> list[str]:
        today = date.today()
        # A day and month that differ, so the two readings are two dates.
        days = [today.replace(day=d) for d in (1, 2, 3) if d != today.month][:2]
        fmt = (lambda d: f"{d.day}/{d.month}") if day_first else (lambda d: f"{d.month}/{d.day}")
        return [f"Arsenal vs Chelsea {fmt(d)}" for d in days]

    def test_day_first_batch_is_classified_day_first(self, monkeypatch):
        seen = _classified_with(monkeypatch, self._near_today(day_first=True))
        assert seen and all(seen)

    def test_month_first_batch_is_unchanged(self, monkeypatch):
        seen = _classified_with(monkeypatch, self._near_today(day_first=False))
        assert seen and not any(seen)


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
