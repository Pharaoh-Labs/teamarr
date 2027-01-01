"""ESPN API HTTP client.

Handles raw HTTP requests to ESPN endpoints.
No data transformation - just fetch and return JSON.

Configuration via environment variables:
    ESPN_MAX_CONNECTIONS: Max concurrent connections (default: 100)
    ESPN_TIMEOUT: Request timeout in seconds (default: 10)
    ESPN_RETRY_COUNT: Number of retry attempts (default: 3)
"""

import logging
import os
import threading
from dataclasses import dataclass

from teamarr.providers.base_client import BaseHTTPClient
from teamarr.utilities.cache import TTLCache
from teamarr.utilities.call_metrics import Consumer, consumer_scope, league_scope

logger = logging.getLogger(__name__)

# Environment variable configuration with defaults
# These allow users with DNS throttling (PiHole, AdGuard) to tune performance
ESPN_MAX_CONNECTIONS = int(os.environ.get("ESPN_MAX_CONNECTIONS", 100))
ESPN_TIMEOUT = float(os.environ.get("ESPN_TIMEOUT", 10.0))
ESPN_RETRY_COUNT = int(os.environ.get("ESPN_RETRY_COUNT", 3))

ESPN_BASE_URL = "https://site.api.espn.com/apis/site/v2/sports"
# Cricket has no standing leagues on ESPN: each tour or tournament is its own
# numbered league that comes and goes. The score panel lists every series with a
# match on a day, on a different host from the scoreboard (#944).
ESPN_CRICKET_PANEL_URL = "https://site.web.api.espn.com/apis/site/v2/sports/cricket/scorepanel"
# A day's panel is fetched once per format league per generation; memoise it
# briefly so the ODI and T20I leagues share one request per day.
_CRICKET_PANEL_TTL_SECONDS = 300
ESPN_CORE_URL = "https://sports.core.api.espn.com/v2/sports"
ESPN_USER_AGENT = "curl/8.7.1"

# UFC athlete endpoint (for fighter profiles)

# ESPN's ungrouped NCAA scoreboards can omit entire divisions. Fetch the root
# groups and merge their slates so a canonical Teamarr league covers all NCAA
# events ESPN exposes, including cross-division fixtures.
#
# Never send `limit` on these requests (#625). Measured 2026-08-28 against the
# busiest days of the year: with no limit ESPN returns the whole slate (143
# MBB, 121 WBB, 117 CFB); limit=100 truncates to 100; 200-500 return the whole
# slate; and any limit ABOVE 500 — 1000 included — makes ESPN silently return
# exactly 25 events. That single parameter cut Week 1 FBS coverage from 68
# games to 17. A slate of exactly 25 is not a sign of that cap on its own: real
# slates land on 25 (#1330), so nothing warns on the count.

COLLEGE_SCOREBOARD_GROUPS: dict[str, tuple[str, ...]] = {
    "college-football": ("90", "35"),  # Division I; Division II/III
    "mens-college-basketball": ("50", "51"),  # NCAA D-I; non-NCAA D-I
    "womens-college-basketball": ("50", "51"),
    "college-baseball": ("26",),
    "college-softball": ("31",),
    "mens-college-volleyball": ("90",),
    "womens-college-volleyball": ("90", "91", "110"),
    "mens-college-lacrosse": ("90",),
    "womens-college-lacrosse": ("90", "108"),
    # NCAA hockey's ungrouped endpoint already returns its complete slate.
    # NCAA soccer and women's hockey expose no season groups.
}


@dataclass(frozen=True)
class ScoreboardDivision:
    """One optional division of a league's scoreboard fetch (#811).

    ``key`` is the stable identifier stored in the user's config — never the
    ESPN group id, which is a provider detail the setting outlives.
    """

    key: str
    label: str
    group: str


# Divisions a user can decline to ingest (#811). ESPN files a game under a
# division when EITHER side belongs to it, so a division the user drops costs
# only the fixtures played entirely within it: measured over four 2026 slates,
# every cross-division game (Cal Poly vs Central Washington, Jackson State vs
# Edward Waters) is in group 90 as well, and NOT ONE of the 345 events unique
# to group 35 involved a Division I team.
#
# Only groups that are genuinely divisions belong here. Women's volleyball's
# 110 and women's lacrosse's 108 are CONFERENCE supplements (United Athletic,
# Mid-American) that ESPN omits from the division slate — dropping one would
# silently lose that conference's whole schedule, so they stay always-on and
# unselectable. A league absent from this map ignores the setting entirely.
COLLEGE_SCOREBOARD_DIVISIONS: dict[str, tuple[ScoreboardDivision, ...]] = {
    "college-football": (
        ScoreboardDivision("d1", "Division I (FBS & FCS)", "90"),
        ScoreboardDivision("d2d3", "Division II & III", "35"),
    ),
    "mens-college-basketball": (
        ScoreboardDivision("d1", "NCAA Division I", "50"),
        ScoreboardDivision("non_d1", "Non-NCAA Division I", "51"),
    ),
    "womens-college-basketball": (
        ScoreboardDivision("d1", "NCAA Division I", "50"),
        ScoreboardDivision("non_d1", "Non-NCAA Division I", "51"),
    ),
    # 91 is a division ("Non-NCAA Division I", the same shape as basketball's
    # 51); 110 in the same fetch is the United Athletic CONFERENCE and is
    # therefore absent here, so no selection can drop it.
    "womens-college-volleyball": (
        ScoreboardDivision("d1", "NCAA Division I", "90"),
        ScoreboardDivision("non_d1", "Non-NCAA Division I", "91"),
    ),
}


def scoreboard_groups_for_divisions(league: str, divisions: list[str] | None) -> tuple[str, ...]:
    """A league's scoreboard groups, narrowed to the divisions the user keeps.

    ``divisions`` is the user's selection of :data:`COLLEGE_SCOREBOARD_DIVISIONS`
    keys, or None for "every division" — the default, and the answer for every
    league with no optional divisions. Groups that are not optional divisions
    (conference supplements) always survive, and an unknown or empty selection
    is treated as no selection: narrowing to nothing would silently stop a
    league from being fetched at all.
    """
    groups = COLLEGE_SCOREBOARD_GROUPS.get(league, ())
    optional = COLLEGE_SCOREBOARD_DIVISIONS.get(league)
    if not groups or not optional or not divisions:
        return groups
    keep = {d.group for d in optional if d.key in divisions}
    if not keep:
        return groups
    dropped = {d.group for d in optional} - keep
    return tuple(g for g in groups if g not in dropped)


# ESPN publishes poll rankings only for college leagues — /rankings 404s for
# every pro league (verified 2026-09-04: nfl, usa.1, college-baseball all 404).
# Confirmed to carry polls: college-football (AP / AFCA coaches / FCS coaches /
# D-II), both college basketballs (AP / coaches), college volleyball and
# lacrosse (AVCA, Inside Lacrosse), college hockey (USCHO), and NCAA soccer
# (United Soccer Coaches). college-baseball and college-softball 404 today but
# match the 'college' rule, so they light up on their own if ESPN adds a poll —
# the cost is one 404 per league per cache window.
NCAA_SOCCER_RANKED_SLUGS = frozenset({"usa.ncaa.m.1", "usa.ncaa.w.1"})


def league_publishes_rankings(espn_league: str) -> bool:
    """True when ESPN exposes a /rankings endpoint for this league slug."""
    return "college" in espn_league or espn_league in NCAA_SOCCER_RANKED_SLUGS


# ESPN team ID corrections for known mismatches between /teams endpoint and scoreboard
# Format: (league, wrong_id) -> correct_id
# These are cases where ESPN's /teams endpoint returns a different ID than the scoreboard uses
ESPN_TEAM_ID_CORRECTIONS: dict[tuple[str, str], str] = {
    # Minnesota State Mavericks: /teams returns 2364 (generic school ID), scoreboard uses 24059
    ("womens-college-hockey", "2364"): "24059",
}


class PartialScoreboard(dict):
    """The available NCAA divisions; at least one requested group was unavailable."""


class ESPNClient(BaseHTTPClient):
    """Low-level ESPN API client.

    HTTP plumbing (pooled client, retry/backoff, 429 handling) comes from
    BaseHTTPClient. All settings can be tuned via environment variables for
    constrained environments.
    """

    PROVIDER = "espn"
    LOG_TAG = "ESPN"

    def __init__(
        self,
        timeout: float | None = None,
        retry_count: int | None = None,
        max_connections: int | None = None,
    ):
        super().__init__(
            timeout=timeout if timeout is not None else ESPN_TIMEOUT,
            retry_count=retry_count if retry_count is not None else ESPN_RETRY_COUNT,
            max_connections=(
                max_connections if max_connections is not None else ESPN_MAX_CONNECTIONS
            ),
            headers={"User-Agent": ESPN_USER_AGENT},
        )
        self._base_url = ESPN_BASE_URL
        self._core_url = ESPN_CORE_URL
        # date_str -> (monotonic stamp, panel). A failed fetch is never memoised.
        self._cricket_panel_cache = TTLCache(
            default_ttl_seconds=_CRICKET_PANEL_TTL_SECONDS, max_size=512
        )
        self._cricket_season_cache = TTLCache(default_ttl_seconds=300, max_size=64)
        self._cricket_season_lock = threading.Lock()

    def _request(
        self, url: str, params: dict | None = None, *, missing_result: dict | None = None
    ) -> dict | None:
        label = url.split("/sports/")[-1] if "/sports/" in url else url
        return self._request_json(url, params, label=label, missing_result=missing_result)

    def get_sport_league(
        self, league: str, override: tuple[str, str] | None = None
    ) -> tuple[str, str]:
        """Convert canonical league to ESPN sport/league pair.

        Args:
            league: Canonical league code (e.g., 'nfl', 'nba')
            override: (sport, league) tuple from database config (required for non-soccer)

        Returns:
            (sport, espn_league) tuple for API path construction
        """
        # Database config is the source of truth
        if override:
            return override
        # Soccer leagues use dot notation - can infer sport
        if "." in league:
            return ("soccer", league)
        # No config provided - log warning and return league as-is
        logger.warning("[ESPN] No database config for league '%s' - add to leagues table", league)
        return ("unknown", league)

    def get_soccer_leagues(self) -> dict | None:
        return self._request_json(
            "https://sports.core.api.espn.com/v2/sports/soccer/leagues",
            {"limit": 500},
            label="leagues",
        )

    def get_soccer_league_slug(self, ref: str) -> str | None:
        url = ref.replace("http://", "https://", 1)
        if not url.startswith("https://sports.core.api.espn.com/v2/sports/soccer/leagues/"):
            return None
        data = self._request_json(url, label="leagues")
        return data.get("slug") if data else None

    def _correct_team_id(self, league: str, team_id: str) -> str:
        """Apply team ID corrections for known ESPN mismatches.

        Some teams have different IDs in ESPN's /teams endpoint vs scoreboard.
        This maps the wrong ID (from /teams) to the correct ID (from scoreboard).
        """
        corrected = ESPN_TEAM_ID_CORRECTIONS.get((league, team_id))
        if corrected:
            logger.info("[ESPN] Correcting team ID %s -> %s for %s", team_id, corrected, league)
            return corrected
        return team_id

    def get_scoreboard(
        self,
        league: str,
        date_str: str | None = None,
        sport_league: tuple[str, str] | None = None,
        groups: tuple[str, ...] | None = None,
    ) -> dict | None:
        """Fetch scoreboard for a league.

        Args:
            league: Canonical league code (e.g., 'nfl', 'nba')
            date_str: Date in YYYYMMDD format. When None, ESPN returns its
                default slate — the most-recent-relevant games, which in the
                offseason is the last completed game (used for sample previews).
            sport_league: Optional (sport, league) tuple from database config
            groups: NCAA scoreboard groups to fetch, overriding the league's
                full set — the caller's way to honour a division opt-out
                (#811). None keeps every configured group.

        Returns:
            Raw ESPN response or None on error
        """
        sport, espn_league = self.get_sport_league(league, sport_league)
        url = f"{self._base_url}/{sport}/{espn_league}/scoreboard"
        params: dict = {"dates": date_str} if date_str else {}
        if groups is None:
            groups = COLLEGE_SCOREBOARD_GROUPS.get(league)
        if not groups:
            return self._request(url, params)

        responses = []
        for group in groups:
            response = self._request(url, {**params, "groups": group})
            if response is None or not isinstance(response.get("events"), list):
                logger.warning("[ESPN] Empty scoreboard response for %s group %s", league, group)
                continue
            responses.append(response)

        if not responses:
            return None
        if len(groups) == 1:
            return responses[0]

        merged = dict(responses[0])
        seen_event_ids: set[str] = set()
        events = []
        for response in responses:
            for event in response.get("events", []):
                event_id = event.get("id")
                if event_id and event_id in seen_event_ids:
                    continue
                if event_id:
                    seen_event_ids.add(event_id)
                events.append(event)
        merged["events"] = events
        return PartialScoreboard(merged) if len(responses) < len(groups) else merged

    @consumer_scope(Consumer.DIRECTORY)
    def get_league_info(
        self,
        league: str,
        sport_league: tuple[str, str] | None = None,
    ) -> dict | None:
        """Fetch league metadata including logo from scoreboard endpoint.

        Args:
            league: Canonical league code (e.g., 'eng.fa', 'uefa.champions')
            sport_league: Optional (sport, league) tuple

        Returns:
            Dict with name, logo_url, abbreviation or None on error
        """
        sport, espn_league = self.get_sport_league(league, sport_league)
        url = f"{self._base_url}/{sport}/{espn_league}/scoreboard"

        data = self._request(url)
        if not data:
            return None

        leagues = data.get("leagues", [])
        if not leagues:
            return None

        league_data = leagues[0]
        logo_url = None

        # Extract logo - prefer default, fallback to first
        logos = league_data.get("logos", [])
        for logo in logos:
            rel = logo.get("rel", [])
            if "default" in rel:
                logo_url = logo.get("href")
                break
        if not logo_url and logos:
            logo_url = logos[0].get("href")

        return {
            "name": league_data.get("name"),
            "abbreviation": league_data.get("abbreviation"),
            "logo_url": logo_url,
            "id": league_data.get("id"),
        }

    def get_team_schedule(
        self,
        league: str,
        team_id: str,
        sport_league: tuple[str, str] | None = None,
    ) -> dict | None:
        """Fetch schedule for a specific team.

        Args:
            league: Canonical league code
            team_id: ESPN team ID
            sport_league: Optional (sport, league) tuple from database config

        Returns:
            Raw ESPN response or None on error
        """
        team_id = self._correct_team_id(league, team_id)
        sport, espn_league = self.get_sport_league(league, sport_league)
        url = f"{self._base_url}/{sport}/{espn_league}/teams/{team_id}/schedule"
        return self._request(url)

    def get_team(
        self,
        league: str,
        team_id: str,
        sport_league: tuple[str, str] | None = None,
    ) -> dict | None:
        """Fetch team information.

        Args:
            league: Canonical league code
            team_id: ESPN team ID
            sport_league: Optional (sport, league) tuple from database config

        Returns:
            Raw ESPN response or None on error
        """
        team_id = self._correct_team_id(league, team_id)
        sport, espn_league = self.get_sport_league(league, sport_league)
        url = f"{self._base_url}/{sport}/{espn_league}/teams/{team_id}"
        return self._request(url)

    def get_rankings(
        self,
        league: str,
        sport_league: tuple[str, str] | None = None,
    ) -> dict | None:
        """Fetch the league's current poll rankings.

        Only college leagues publish polls; everything else 404s (the caller
        gates on RANKED_LEAGUE_SLUGS so we don't spend the call).

        Args:
            league: Canonical league code
            sport_league: Optional (sport, league) tuple from database config

        Returns:
            Raw ESPN rankings response or None on error
        """
        sport, espn_league = self.get_sport_league(league, sport_league)
        url = f"{self._base_url}/{sport}/{espn_league}/rankings"
        return self._request(url)

    def get_event(
        self,
        league: str,
        event_id: str,
        sport_league: tuple[str, str] | None = None,
    ) -> dict | None:
        """Fetch a single event by ID.

        Args:
            league: Canonical league code
            event_id: ESPN event ID
            sport_league: Optional (sport, league) tuple from database config

        Returns:
            Raw ESPN response or None on error
        """
        sport, espn_league = self.get_sport_league(league, sport_league)
        url = f"{self._base_url}/{sport}/{espn_league}/summary"
        # Cricket franchise routes use numeric series IDs; the caller already
        # knows the canonical league. Scope only this summary, not the shared panel.
        if sport == "cricket" and espn_league.isdigit():
            with league_scope(league):
                return self._request(url, {"event": event_id})
        return self._request(url, {"event": event_id})

    def get_cricket_panel(self, date_str: str) -> dict | None:
        """The cricket score panel for one day: every series with a match that day (#944).

        ``dates=YYYYMMDD`` is honoured (a range 404s). A multi-day match is
        listed on every day it runs, with its original start date, so callers
        dedupe by event id. Empty days are common (52 of 171 sampled days) and
        come back as an empty ``scores`` list, which is memoised like any other
        answer; a failed request is not, so one blip cannot blank a day for
        five minutes.
        """
        hit = self._cricket_panel_cache.get(date_str)
        if hit is not None:
            return hit
        data = self._request(ESPN_CRICKET_PANEL_URL, {"dates": date_str})
        if data is not None and isinstance(data.get("scores"), list):
            self._cricket_panel_cache.set(date_str, data)
            return data
        return None

    def get_cricket_season(self, series_id: str, season: int | None = None) -> dict | None:
        """Full franchise season, or the default slate's metadata when season is None.

        Cricket's date filter silently stays in the default season unless an
        explicit season is supplied. ``season`` alone returns the whole schedule
        and a complete top-level ``teams`` list (#1069). Share that payload across
        all day/team readers. A 404 for an explicit year confirms there is no
        such season (e.g. SA20's 2026 label). A denied or invalid response is
        unknown and is retried after 30 seconds.
        """
        key = f"{series_id}:{season}"
        with self._cricket_season_lock:
            hit = self._cricket_season_cache.get(key)
            if hit is not None:
                return hit["data"]
            url = f"{self._base_url}/cricket/{series_id}/scoreboard"
            if season is None:
                data = self._request(url)
            else:
                # A season year ESPN does not have is a 404, and the caller
                # asks for calendar years as well as the linked season: SA20
                # starts in January and is labelled with the next year, so
                # its current-year request misses on every run (#1294).
                data = self._request(url, {"season": season}, missing_result={"events": []})
            if data is not None and not isinstance(data.get("events"), list):
                data = None
            self._cricket_season_cache.set(key, {"data": data}, ttl_seconds=300 if data else 30)
            return data

    def get_teams(self, league: str, sport_league: tuple[str, str] | None = None) -> dict | None:
        """Fetch all teams for a league.

        Args:
            league: Canonical league code
            sport_league: Optional (sport, league) tuple from database config

        Returns:
            Raw ESPN response with teams list or None on error
        """
        sport, espn_league = self.get_sport_league(league, sport_league)
        url = f"{self._base_url}/{sport}/{espn_league}/teams"
        return self._request(url, {"limit": 1000})

    # Core-API season-tree endpoints (#91): conference/division groups. The
    # site /groups endpoint is deliberately NOT used — it truncates children
    # at 25 and serves stale membership (verified 2026-07-17, #91 comments).

    def _season_group_url(self, sport: str, espn_league: str, season: int, group_id: str) -> str:
        return (
            f"{self._core_url}/{sport}/leagues/{espn_league}"
            f"/seasons/{season}/types/2/groups/{group_id}"
        )

    def get_season_group(
        self, sport: str, espn_league: str, season: int, group_id: str
    ) -> dict | None:
        """Fetch one season-tree group (id, name, shortName, isConference)."""
        return self._request(self._season_group_url(sport, espn_league, season, group_id))

    def get_season_group_children(
        self, sport: str, espn_league: str, season: int, group_id: str
    ) -> dict | None:
        """Fetch a group's children as $ref items (conferences under a division)."""
        url = self._season_group_url(sport, espn_league, season, group_id) + "/children"
        return self._request(url, {"limit": 100})

    def get_season_group_teams(
        self, sport: str, espn_league: str, season: int, group_id: str
    ) -> dict | None:
        """Fetch a group's team roster as $ref items (ids parseable from URLs)."""
        url = self._season_group_url(sport, espn_league, season, group_id) + "/teams"
        return self._request(url, {"limit": 500})

    # MMA-specific endpoints

    def get_mma_scoreboard(
        self, espn_league: str = "ufc", date_str: str | None = None
    ) -> dict | None:
        """Fetch an MMA promotion's scoreboard with correct bout times.

        The scoreboard endpoint returns accurate segment times, unlike the
        app API which is 3 hours off.

        Args:
            espn_league: ESPN MMA league slug ('ufc', 'pfl', ...) — the second
                half of the league's ``provider_league_id``.
            date_str: YYYYMMDD date or YYYYMMDD-YYYYMMDD range. When None,
                ESPN returns ONLY its current featured card — any other card
                is invisible without an explicit date (#345).

        Returns:
            Raw ESPN scoreboard response or None on error
        """
        url = f"{self._base_url}/mma/{espn_league}/scoreboard"
        params: dict = {"dates": date_str} if date_str else {}
        return self._request(url, params)
