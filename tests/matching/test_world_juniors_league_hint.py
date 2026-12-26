"""Tests for the World Juniors league hint (teamarr-oeb4).

"IIHF World Junior Championship: Sweden vs Finland U20" was hinted ``eng.2``
by the bare "Championship" pattern, and the matcher routes on a league hint:
a group without the EFL filtered the stream as ``league_not_included``, and
one with it found no game. The junior game was never looked at. The junior
tournament is named ahead of every EFL line.

Ordering matters the other way too: the senior "IIHF World Championship" has
no league here and must stay unhinted rather than be seated on a junior game,
and plain EFL streams keep their hint.
"""

from datetime import UTC, datetime, time
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from teamarr.consumers.matching.classifier import classify_stream, detect_league_hint
from teamarr.consumers.matching.team_matcher import _LEAGUE_AGE_GROUPS
from teamarr.core.types import Event, EventStatus, Team
from teamarr.services.detection_keywords import DetectionKeywordService
from tests.fakes import make_team_matcher

TODAY = datetime.now(UTC).date()


def setup_function():
    """Clear compiled pattern cache before each test."""
    DetectionKeywordService.invalidate_cache()


@pytest.mark.parametrize(
    "stream,expected",
    [
        ("IIHF World Junior Championship: Sweden vs Finland U20", "iihf_juniors"),
        ("World Junior Championship: Sweden vs Finland", "iihf_juniors"),
        ("TSN: World Junior Championship - Canada vs Switzerland", "iihf_juniors"),
        ("World Juniors Championship: Czech Republic vs Norway", "iihf_juniors"),
        ("World Junior Ice Hockey Championships: Latvia vs Denmark", "iihf_juniors"),
        (
            "TSN2: IIHF World Junior Championship • USA vs Sweden (2026-12-26 19:00:00)",
            "iihf_juniors",
        ),
        # The senior tournament is not the junior one and has no league here
        ("IIHF World Championship: Sweden vs Finland", "eng.2"),
        ("World Championships: Sweden vs Finland", None),
        # Plain EFL streams keep their hint
        ("Championship: Derby County vs Sheffield United", "eng.2"),
        # (the umbrella EFL line precedes the division line, as before)
        ("EFL Championship: Norwich City vs Watford", ["eng.2", "eng.3", "eng.4", "eng.fa"]),
    ],
)
def test_world_juniors_league_hint(stream, expected):
    assert detect_league_hint(stream) == expected


SWEDEN = Team(
    id="swe",
    provider="bellmedia",
    name="Sweden",
    short_name="Sweden",
    abbreviation="SWE",
    league="iihf_juniors",
    sport="hockey",
)
FINLAND = Team(
    id="fin",
    provider="bellmedia",
    name="Finland",
    short_name="Finland",
    abbreviation="FIN",
    league="iihf_juniors",
    sport="hockey",
)


def _game():
    start = datetime.combine(TODAY, time(19), tzinfo=UTC)
    return Event(
        id="se-fi",
        provider="bellmedia",
        name="Finland at Sweden",
        short_name="FIN @ SWE",
        start_time=start,
        home_team=SWEDEN,
        away_team=FINLAND,
        status=EventStatus(state="scheduled"),
        league="iihf_juniors",
        sport="hockey",
    )


def _match(stream, leagues):
    cache = MagicMock()
    cache.get.return_value = None
    cache.is_failed_cached.return_value = None
    service = MagicMock()
    service.get_team_schedule.return_value = []
    matcher = make_team_matcher(service=service, cache=cache, include_leagues=set(leagues))
    return matcher.match_multi_league(
        classified=classify_stream(stream),
        enabled_leagues=leagues,
        target_date=TODAY,
        group_id=1,
        stream_id=1,
        generation=1,
        user_tz=ZoneInfo("UTC"),
        prefetched_events={"iihf_juniors": [_game()]},
        stream_tz=None,
    )


@pytest.mark.parametrize(
    "leagues",
    [["iihf_juniors"], ["iihf_juniors", "nhl", "eng.1", "eng.2"]],
    ids=["junior-only group", "group that also carries the EFL"],
)
@pytest.mark.parametrize(
    "stream",
    [
        "IIHF World Junior Championship: Sweden vs Finland U20",
        "World Junior Championship: Sweden vs Finland",
        "TSN: World Junior Championship - Sweden vs Finland",
    ],
)
def test_a_juniors_championship_stream_reaches_its_game(stream, leagues):
    result = _match(stream, leagues)
    assert result.is_matched, (result.reason, getattr(result, "detail", None))
    assert result.event.id == "se-fi"
    assert result.detected_league == "iihf_juniors"


def test_a_senior_championship_game_is_not_seated_on_the_junior_one():
    """ "World Championship" keeps the EFL hint, so the junior game is never a candidate."""
    result = _match("World Championship: Sweden vs Finland", ["iihf_juniors"])
    assert not result.is_matched


def test_the_tournament_is_still_u20():
    assert _LEAGUE_AGE_GROUPS["iihf_juniors"] == frozenset({20})
