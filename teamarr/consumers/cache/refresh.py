"""Cache refresh logic.

Refreshes team and league cache from all registered providers.
"""

import json
import logging
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from datetime import UTC, datetime, timedelta
from threading import Event

from teamarr.config import VERSION
from teamarr.core import SportsProvider
from teamarr.database import get_db
from teamarr.database.team_cache import (
    clear_failed_matches_naming,
    invalidate_team_identity_caches,
    read_team_identity_rows,
)
from teamarr.providers import ProviderRegistry
from teamarr.providers.espn.client import ESPNClient
from teamarr.providers.espn.provider import ESPNProvider
from teamarr.utilities import call_metrics
from teamarr.utilities.provider_health import watch_espn_denials
from teamarr.utilities.tz import utcnow_iso

from .queries import TeamLeagueCache

logger = logging.getLogger(__name__)


def _carry_over_league_labels(cursor, leagues: list[dict]) -> tuple[int, int]:
    """Fill a league's missing name or logo from the row being replaced (#1316).

    Mutates ``leagues`` in place. Returns how many names and logos were kept.
    A league the table did not know keeps its empty name; the API shows it by
    its code. An unreadable table carries nothing over.
    """
    try:
        previous = {
            (row[0], row[1]): (row[2], row[3])
            for row in cursor.execute(
                "SELECT league_slug, provider, league_name, logo_url FROM league_cache"
            ).fetchall()
        }
    except Exception:  # noqa: BLE001 - nothing to carry over
        return 0, 0
    names = logos = 0
    for league in leagues:
        old_name, old_logo = previous.get((league["league_slug"], league["provider"]), (None, None))
        if not league.get("league_name") and old_name:
            league["league_name"] = old_name
            names += 1
        if not league.get("logo_url") and old_logo:
            league["logo_url"] = old_logo
            logos += 1
    return names, logos


class CacheRefresher:
    """Refreshes team and league cache from providers."""

    # Max parallel requests
    # Configurable via ESPN_MAX_WORKERS for users with DNS throttling (PiHole, AdGuard)
    MAX_WORKERS = max(1, int(os.environ.get("ESPN_MAX_WORKERS", 50)))
    ESPN_WORKERS = min(8, MAX_WORKERS)
    # Update progress every N leagues
    PROGRESS_UPDATE_INTERVAL = 5
    # Hours before startup or the scheduled tick retries a refresh that failed
    # or saved only part (see needs_refresh). A manual refresh is never held.
    FAILED_REFRESH_RETRY_HOURS = 6

    def __init__(self, db_factory: Callable = get_db) -> None:
        self._db = db_factory

    def _get_league_metadata(self, league_slug: str) -> dict | None:
        """Get league metadata from the leagues table.

        The leagues table is the single source of truth for league display data.

        Returns:
            Dict with display_name, logo_url, sport, league_id or None
        """
        with self._db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT display_name, logo_url, sport, league_id
                FROM leagues WHERE league_code = ?
                """,
                (league_slug,),
            )
            row = cursor.fetchone()
            if row:
                return {
                    "display_name": row["display_name"],
                    "logo_url": row["logo_url"],
                    "sport": row["sport"],
                    "league_id": row["league_id"],
                }
        return None

    def refresh(
        self,
        progress_callback: Callable[[str, int], None] | None = None,
        *,
        automatic: bool = False,
    ) -> dict:
        """Refresh entire cache from all registered providers.

        The refresh's provider calls are not a generation run's: the run-scoped
        counter ignores this thread and the worker pools below (#1145).
        """
        trigger = (
            call_metrics.Trigger.AUTOMATIC_REFRESH if automatic else call_metrics.Trigger.EXPLICIT
        )
        with (
            call_metrics.attempt_scope(trigger) as attempts,
            call_metrics.background_refresh() as counts,
            watch_espn_denials() as denied,
        ):
            result = self._refresh(denied, progress_callback)
            result["provider_calls"] = dict(counts)
            breakdown = attempts.snapshot()
            result["espn_http_attempts"] = breakdown
            result["espn_http_attempts_total"] = sum(breakdown.values())
            logger.info("[CACHE_REFRESH] Provider HTTP outcomes: %s", dict(counts))
            logger.info("[CACHE_REFRESH] ESPN HTTP attempts: %s", breakdown)
            return result

    def _refresh(
        self,
        denied: Event,
        progress_callback: Callable[[str, int], None] | None = None,
    ) -> dict:
        """Refresh entire cache from all registered providers.

        Uses ProviderRegistry to discover all providers and fetch their data.

        Args:
            progress_callback: Optional callback(message, percent)

        Returns:
            Dict with refresh statistics
        """

        start_time = time.time()

        def report(msg: str, pct: int) -> None:
            if progress_callback:
                progress_callback(msg, pct)

        try:
            self._set_refresh_in_progress(True)
            logger.info("[STARTED] Cache refresh")
            report("Starting cache refresh...", 5)

            # Collect all teams and leagues
            all_teams: list[dict] = []
            all_leagues: list[dict] = []

            # Get all enabled providers from the registry
            providers = ProviderRegistry.get_all()
            num_providers = len(providers)

            if num_providers == 0:
                logger.warning("[CACHE_REFRESH] No providers registered!")
                return {
                    "success": False,
                    "leagues_count": 0,
                    "teams_count": 0,
                    "duration_seconds": 0,
                    "error": "No providers registered",
                }

            # Build the complete work list before fetching teams so progress is
            # based on the leagues this refresh will actually visit.
            provider_leagues: list[tuple[SportsProvider, list[str]]] = []
            partial = False
            for provider in providers:
                discovery_failed = False
                with watch_espn_denials() as directory_denied:
                    try:
                        slugs = self._get_supported_leagues(provider, progress_callback=report)
                    except Exception as e:  # noqa: BLE001 - one directory must not cost the rest
                        # A refused read and any other incomplete directory
                        # (one slug of ~220 timing out) are handled alike: the
                        # refresh goes on over the leagues already known and is
                        # reported as partial, never abandoned for every
                        # provider (#1329).
                        logger.warning(
                            "[CACHE_REFRESH] %s league discovery incomplete, "
                            "using known leagues: %s",
                            provider.name,
                            e,
                        )
                        discovery_failed = True
                        slugs = list(provider.get_supported_leagues())
                if directory_denied.is_set() or discovery_failed:
                    partial = True
                    # A missing discovery ref doesn't identify which league was
                    # lost. Visit previously known leagues as well as new ones.
                    with self._db() as conn:
                        old = conn.execute(
                            "SELECT league_slug FROM league_cache WHERE provider=?",
                            (provider.name,),
                        )
                        slugs = list(dict.fromkeys([*slugs, *(row[0] for row in old)]))
                provider_leagues.append((provider, slugs))

            total_leagues = sum(len(leagues) for _, leagues in provider_leagues)
            completed_leagues = 0
            for provider, supported_leagues in provider_leagues:
                provider_total = len(supported_leagues)
                report(f"Fetching {provider.name}: {completed_leagues}/{total_leagues} leagues", 5)

                def make_progress_callback(
                    base: int, total: int, provider_name: str
                ) -> Callable[[str, int], None]:
                    def callback(msg: str, pct: int) -> None:
                        completed = base + int(pct * total / 100)
                        actual_pct = 5 + int(90 * completed / total_leagues)
                        report(
                            f"Fetching {provider_name}: {completed}/{total_leagues} leagues",
                            actual_pct,
                        )

                    return callback

                leagues, teams = self._discover_from_provider(
                    provider,
                    make_progress_callback(completed_leagues, provider_total, provider.name),
                    supported_leagues,
                )
                all_leagues.extend(leagues)
                all_teams.extend(teams)
                completed_leagues += provider_total

            # Merge TSDB seed data with API results before saving
            # This fills in teams the live API didn't return
            all_teams, all_leagues = self._merge_with_seed(all_teams, all_leagues)

            # Save to database (95-100%)
            partial |= any(league.get("_denied", False) for league in all_leagues)
            report(f"Saving {len(all_teams)} teams, {len(all_leagues)} leagues...", 95)
            self._save_cache(all_teams, all_leagues)

            # Update existing soccer teams with newly discovered leagues
            soccer_updated = self._refresh_soccer_team_leagues()
            if soccer_updated > 0:
                report(f"Updated {soccer_updated} soccer teams with new leagues", 98)

            # NCAA conference trees (#91) — best-effort, never fails the refresh
            conf_count = self.refresh_conferences()
            self.refresh_race_feeds()
            if conf_count:
                report(f"Cached {conf_count} conference groups", 99)

            # Update metadata
            duration = time.time() - start_time
            if partial:
                raise RuntimeError(
                    "Provider reads were denied or incomplete; "
                    "saved complete leagues and kept prior rows"
                )
            self._update_meta(len(all_leagues), len(all_teams), duration, None)
            self._set_refresh_in_progress(False)

            logger.info(
                "[COMPLETED] Cache refresh: %d leagues, %d teams, %.1fs",
                len(all_leagues),
                len(all_teams),
                duration,
            )
            report(f"Cache refresh complete in {duration:.1f}s", 100)

            return {
                "success": True,
                "leagues_count": len(all_leagues),
                "teams_count": len(all_teams),
                "duration_seconds": duration,
                "error": None,
            }

        except Exception as e:
            logger.error("[FAILED] Cache refresh: %s", e)
            self._update_meta(0, 0, time.time() - start_time, str(e))
            self._set_refresh_in_progress(False)
            return {
                "success": False,
                "leagues_count": 0,
                "teams_count": 0,
                "duration_seconds": time.time() - start_time,
                "error": str(e),
            }

    # NCAA leagues with ESPN core-tree conference data (#91). Values:
    # (sport, espn_league, root group ids). Basketball group 50 = D-I;
    # football 80/81 = FBS/FCS. ESPN has no conference data for other
    # college sports, so this map is the complete set.
    CONFERENCE_LEAGUES = {
        "college-football": ("football", "college-football", ("80", "81")),
        "mens-college-basketball": ("basketball", "mens-college-basketball", ("50",)),
        "womens-college-basketball": ("basketball", "womens-college-basketball", ("50",)),
    }

    @staticmethod
    def _conference_season(sport: str) -> int:
        """Season year for the core tree, by sport labeling convention.

        Football seasons are labeled by their starting calendar year;
        basketball by the ending year (2026-27 => seasons/2027). From July
        onward the upcoming basketball season is the one importers want.
        """
        from datetime import date as _date

        today = _date.today()
        if sport == "basketball" and today.month >= 7:
            return today.year + 1
        return today.year

    @call_metrics.explicit_attempts
    def refresh_conferences(self, only_league: str | None = None) -> int:
        """Fetch and cache NCAA conference trees from the ESPN core API (#91).

        Best-effort: any failure logs and returns what was saved so far —
        conference data is an enhancement, never a reason to fail a team
        refresh. Returns the number of conference groups saved.
        """
        from teamarr.database.provider_groups import save_provider_groups

        saved = 0
        provider = ProviderRegistry.get("espn")
        if not isinstance(provider, ESPNProvider):
            return 0
        client = provider.client
        for league_slug, (sport, espn_league, roots) in self.CONFERENCE_LEAGUES.items():
            if only_league is not None and league_slug != only_league:
                continue
            season = self._conference_season(sport)
            try:
                if only_league is None:
                    with self._db() as conn:
                        fresh = conn.execute(
                            "SELECT 1 FROM provider_group_cache WHERE provider='espn' AND league=? "
                            "AND season IN (?, ?) AND last_refreshed > datetime('now', '-7 days') "
                            "LIMIT 1",
                            (league_slug, season, season - 1),
                        ).fetchone()
                    if fresh:
                        continue
                with watch_espn_denials() as denied:
                    groups = self._fetch_conference_tree(client, sport, espn_league, season, roots)
                    if not groups and not denied.is_set():
                        # Unpublished season: try the adjacent year.
                        season -= 1
                        groups = self._fetch_conference_tree(
                            client, sport, espn_league, season, roots
                        )
                if not groups or denied.is_set():
                    logger.warning("[CONFERENCES] No tree for %s — skipped", league_slug)
                    continue
                with self._db() as conn:
                    saved += save_provider_groups(conn, "espn", league_slug, season, groups)
                logger.info(
                    "[CONFERENCES] %s: %d conferences (season %d)",
                    league_slug,
                    len(groups),
                    season,
                )
            except Exception as e:  # noqa: BLE001 — best-effort by contract
                logger.warning("[CONFERENCES] Failed for %s: %s", league_slug, e)
        return saved

    @staticmethod
    def _fetch_conference_tree(
        client: ESPNClient,
        sport: str,
        espn_league: str,
        season: int,
        root_group_ids: tuple[str, ...],
    ) -> list[dict]:
        """Walk root groups → conference children → team rosters.

        Children and teams arrive as $ref links; group ids and team ids are
        parsed from the ref URLs (teams need no follow-up fetch — ids join
        against team_cache.provider_team_id).

        Each conference is tagged with its root group, which IS the division
        ESPN names 'FBS'/'FCS' (football) or 'NCAA Division I' (basketball) —
        one extra fetch per root, and the source of the {division} wildcard
        (#717).
        """

        def _ref_tail_id(ref: str, segment: str) -> str | None:
            # ".../{segment}/{id}?lang=..." -> id
            marker = f"/{segment}/"
            if marker not in ref:
                return None
            return ref.split(marker)[-1].split("?")[0].strip("/") or None

        groups: list[dict] = []
        missing_children = False
        for root_id in root_group_ids:
            root_meta = client.get_season_group(sport, espn_league, season, root_id) or {}
            # shortName is the compact division label ('Division I' vs the
            # full 'NCAA Division I'); football names both the same.
            root_name = root_meta.get("shortName") or root_meta.get("name")
            children = client.get_season_group_children(sport, espn_league, season, root_id)
            if children is None:
                missing_children = True
            for item in (children or {}).get("items", []):
                group_id = _ref_tail_id(item.get("$ref", ""), "groups")
                if not group_id:
                    continue
                meta = client.get_season_group(sport, espn_league, season, group_id)
                if not meta:
                    raise ValueError(f"Incomplete conference metadata for group {group_id}")
                if not meta.get("isConference"):
                    continue
                team_refs = client.get_season_group_teams(sport, espn_league, season, group_id)
                if team_refs is None:
                    raise ValueError(f"Incomplete conference roster for group {group_id}")
                team_ids = [
                    tid
                    for entry in (team_refs or {}).get("items", [])
                    if (tid := _ref_tail_id(entry.get("$ref", ""), "teams"))
                ]
                if not team_ids:
                    continue
                groups.append(
                    {
                        "key": str(meta.get("id", group_id)),
                        "name": meta.get("name") or f"Conference {group_id}",
                        # shortName is the display abbrev ('SEC'); the
                        # 'abbreviation' field is lowercase ('sec')
                        "abbrev": meta.get("shortName") or meta.get("abbreviation"),
                        "parent_key": root_id,
                        "parent_name": root_name,
                        "team_ids": team_ids,
                    }
                )
        if groups and missing_children:
            raise ValueError("Incomplete conference divisions")
        return groups

    @call_metrics.explicit_attempts
    def refresh_race_feeds(self, only_league: str | None = None) -> dict[str, dict]:
        """Refresh the driver/variant race-feed rows from provider rosters (#245).

        For every provider that can answer ``get_race_roster`` and every league
        it lists as roster-capable (ESPN: F1), harvest the grid from the last
        completed race and upsert it. Managed rows get new labels/terms; the
        user's behavior/enabled choices are never touched. Best-effort: a
        provider failure is logged and the rest continue, so a roster blip
        cannot fail a cache refresh.
        """
        from teamarr.database.race_feeds import upsert_roster
        from teamarr.services.sports_data import create_default_service

        results: dict[str, dict] = {}
        try:
            providers = create_default_service()._providers
        except Exception as e:  # noqa: BLE001 — best-effort
            logger.warning("[RACE_FEEDS] Could not build providers: %s", e)
            return results
        for provider in providers:
            leagues = getattr(provider, "ROSTER_LEAGUES", None)
            harvest = getattr(provider, "get_race_roster", None)
            if not leagues or harvest is None:
                continue
            for league in sorted(leagues):
                if only_league and league != only_league:
                    continue
                try:
                    roster = harvest(league)
                except Exception as e:  # noqa: BLE001 — best-effort
                    logger.warning("[RACE_FEEDS] %s roster failed: %s", league, e)
                    continue
                if not roster:
                    logger.info("[RACE_FEEDS] %s: no completed race yet, nothing to do", league)
                    continue
                with self._db() as conn:
                    results[league] = upsert_roster(conn, league, roster)
        return results

    def refresh_if_needed(self, max_age_days: int = 7) -> bool:
        """Refresh cache if stale.

        Args:
            max_age_days: Maximum cache age before refresh

        Returns:
            True if refresh was performed
        """
        if self.needs_refresh(max_age_days):
            logger.info("[CACHE_REFRESH] Cache is stale or empty, refreshing...")
            result = self.refresh(automatic=True)
            return result["success"]

        return False

    def needs_refresh(self, max_age_days: int) -> bool:
        """Whether startup or the scheduled tick should refresh now (#1329).

        Wanted when the cache is empty, at least ``max_age_days`` old, or was
        last completed by another app version: a release can add leagues, and
        their teams used to arrive with the restart. A refresh that failed or
        saved only part (a provider refused reads) does not advance
        ``last_full_refresh``, so without a hold the hourly tick would repeat
        the whole refresh every run for as long as the provider keeps
        refusing. The hold never applies to an empty cache, and a manual
        refresh does not come through here.
        """
        cache = TeamLeagueCache(self._db)
        if cache.is_cache_empty():
            return True
        with self._db() as conn:
            row = conn.execute(
                "SELECT last_error, last_refresh_attempt, last_refresh_version "
                "FROM cache_meta WHERE id = 1"
            ).fetchone()
        last_error, attempt, version = (row[0], row[1], row[2]) if row else (None, None, None)
        if not (cache.get_cache_stats(max_age_days).is_stale or version != VERSION):
            return False
        if last_error and attempt:
            try:
                attempted = datetime.fromisoformat(str(attempt).replace("Z", "+00:00"))
                if attempted.tzinfo is None:
                    attempted = attempted.replace(tzinfo=UTC)
                if datetime.now(UTC) - attempted < timedelta(hours=self.FAILED_REFRESH_RETRY_HOURS):
                    logger.debug(
                        "[CACHE_REFRESH] Last refresh was incomplete; next automatic try "
                        "is %dh after it",
                        self.FAILED_REFRESH_RETRY_HOURS,
                    )
                    return False
            except (ValueError, TypeError):
                pass
        return True

    @call_metrics.explicit_attempts
    def refresh_league(self, league_code: str) -> dict:
        """Scoped team-cache refresh for a single league.

        Unlike :meth:`refresh`, this does NOT wipe the cache — it replaces only
        this league's rows in ``team_cache``/``league_cache`` and updates the
        league's ``cached_team_count``/``last_cache_refresh``. That makes it safe
        to run on demand (e.g. right after a custom league is created) so its
        teams populate immediately without disturbing every other league.

        The league row must already exist and be committed: the provider maps
        ``league_code`` → provider league id/name by reading that row.

        Never raises for an expected provider/network failure — returns a result
        dict so the caller can keep the league and surface a "teams not yet
        cached" state.

        Returns:
            ``{success, league_code, team_count, error}``
        """

        def fail(msg: str) -> dict:
            logger.warning("[CACHE_REFRESH] Scoped refresh of %s failed: %s", league_code, msg)
            return {
                "success": False,
                "league_code": league_code,
                "team_count": 0,
                "error": msg,
            }

        with self._db() as conn:
            row = conn.execute(
                "SELECT provider, sport, display_name, logo_url FROM leagues WHERE league_code = ?",
                (league_code,),
            ).fetchone()
        if row is None:
            return fail(f"League '{league_code}' not found")

        provider_name = row["provider"]
        sport = (row["sport"] or "").lower()
        provider = ProviderRegistry.get(provider_name)
        if provider is None:
            return fail(f"Provider '{provider_name}' not registered")

        # Resolve the league through the provider's mapping before fetching. An
        # unresolvable league yields zero teams that would otherwise be reported
        # as a (misleading) success; surface it as a failure instead so callers
        # don't show "cached" when nothing was. A just-created custom league lands
        # here only if its mapping wasn't reloaded after the insert.
        if not provider.supports_league(league_code):
            return fail(
                f"Provider '{provider_name}' cannot resolve league '{league_code}' "
                "(mapping not loaded?)"
            )

        try:
            with watch_espn_denials() as denied:
                teams = provider.get_league_teams(league_code) or []
        except Exception as e:  # noqa: BLE001 — best-effort; report, don't crash create
            return fail(str(e))

        if denied.is_set():
            return fail("ESPN requests were denied during discovery; keeping prior cache")

        team_entries = [
            {
                "team_name": team.name,
                "team_abbrev": team.abbreviation,
                "team_short_name": team.short_name,
                "provider": provider_name,
                "provider_team_id": team.id,
                "league": league_code,
                "sport": team.sport or sport,
                "logo_url": team.logo_url,
            }
            for team in teams
        ]

        count = self._save_league_teams(
            league_code,
            provider_name,
            sport,
            display_name=row["display_name"],
            logo_url=row["logo_url"],
            teams=team_entries,
        )
        logger.info("[CACHE_REFRESH] Scoped refresh of %s cached %d teams", league_code, count)

        # NCAA leagues also refresh their conference tree (#91) — best-effort
        if league_code in self.CONFERENCE_LEAGUES:
            self.refresh_conferences(only_league=league_code)
        self.refresh_race_feeds(only_league=league_code)

        return {"success": True, "league_code": league_code, "team_count": count, "error": None}

    def _save_league_teams(
        self,
        league_code: str,
        provider_name: str,
        sport: str,
        *,
        display_name: str | None,
        logo_url: str | None,
        teams: list[dict],
    ) -> int:
        """Replace just one league's team rows; return the cached team count.

        Scoped counterpart to :meth:`_save_cache` — deletes only this league's
        ``team_cache`` rows (not the whole table) before re-inserting, then
        upserts ``league_cache`` and the league's count columns in one
        transaction.
        """
        now = utcnow_iso()

        seen: set = set()
        rows = []
        for team in teams:
            if not team.get("team_name"):
                continue
            key = (team["provider"], team["provider_team_id"], team["league"])
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                (
                    team["team_name"],
                    team.get("team_abbrev"),
                    team.get("team_short_name"),
                    team["provider"],
                    team["provider_team_id"],
                    team["league"],
                    team["sport"],
                    team.get("logo_url"),
                    now,
                )
            )

        with self._db() as conn:
            cursor = conn.cursor()
            before = read_team_identity_rows(conn, provider_name, league_code)
            cursor.execute(
                "DELETE FROM team_cache WHERE provider = ? AND league = ?",
                (provider_name, league_code),
            )
            cursor.executemany(
                """
                INSERT OR REPLACE INTO team_cache
                (team_name, team_abbrev, team_short_name, provider,
                 provider_team_id, league, sport, logo_url, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            added = read_team_identity_rows(conn, provider_name, league_code) - before
            # Same rule as the full refresh (#1316): a name or logo this
            # refresh did not get is the one the row already had.
            label = {
                "league_slug": league_code,
                "provider": provider_name,
                "league_name": display_name,
                "logo_url": logo_url,
            }
            _carry_over_league_labels(cursor, [label])
            cursor.execute(
                """
                INSERT OR REPLACE INTO league_cache
                (league_slug, provider, league_name, sport, logo_url,
                 team_count, last_refreshed)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    league_code,
                    provider_name,
                    label["league_name"],
                    sport,
                    label["logo_url"],
                    len(rows),
                    now,
                ),
            )
            cursor.execute(
                """
                UPDATE leagues
                SET cached_team_count = ?, last_cache_refresh = ?
                WHERE league_code = ?
                """,
                (len(rows), now, league_code),
            )

        # The fixture gate reads a process-wide index of this table (#609), and
        # it VETOES: a stale league membership yields FIXTURE_NOT_IN_LEAGUE, a
        # silently missing match. Waiting out its TTL would regress the
        # refresh-then-generate sequence, which used to see every write
        # immediately because the index was rebuilt per group.
        #
        # The persisted negative cache is cleared only for the teams this
        # refresh ADDED or RENAMED (#1184): this path runs on every container
        # start and once a day, and a full clear each time re-scored every
        # never-matching stream for the next two or three runs even when the
        # rows came back identical.
        invalidate_team_identity_caches(clear_failed=False)
        clear_failed_matches_naming(added, self._db)

        return len(rows)

    def _discover_from_provider(
        self,
        provider: SportsProvider,
        progress_callback: Callable[[str, int], None] | None = None,
        supported_leagues: list[str] | None = None,
    ) -> tuple[list[dict], list[dict]]:
        """Discover all leagues and teams from a provider.

        Uses the provider's get_supported_leagues() and get_league_teams() methods.
        For ESPN, also does dynamic soccer league discovery.

        Args:
            provider: The sports provider to discover from
            progress_callback: Optional callback(message, percent)

        Returns:
            (leagues, teams) tuple
        """
        provider_name = provider.name
        leagues: list[dict] = []
        teams: list[dict] = []

        if supported_leagues is None:
            supported_leagues = self._get_supported_leagues(provider, progress_callback)

        if not supported_leagues:
            logger.info("[CACHE_REFRESH] No leagues found for provider %s", provider_name)
            return [], []

        # Build league list with sport info
        all_leagues_with_sport: list[tuple[str, str]] = []
        for league_slug in supported_leagues:
            # Determine sport from league slug
            sport = self._infer_sport_from_league(league_slug)
            all_leagues_with_sport.append((league_slug, sport))

        total = len(all_leagues_with_sport)
        completed = 0

        cached_labels = {}
        if isinstance(provider, ESPNProvider):
            with self._db() as conn:
                cached_labels = {
                    slug: (name, logo)
                    for slug, name, logo in conn.execute(
                        "SELECT league_slug, league_name, logo_url FROM league_cache "
                        "WHERE provider='espn'"
                    )
                }

        def fetch_league_teams(league_slug: str, sport: str) -> tuple[dict, list[dict]]:
            """Fetch teams for a single league."""
            try:
                league_teams = provider.get_league_teams(league_slug)

                # Check leagues table first (single source of truth)
                db_metadata = self._get_league_metadata(league_slug)
                league_name = db_metadata["display_name"] if db_metadata else None
                logo_url = db_metadata["logo_url"] if db_metadata else None

                # Fall back to ESPN API if not in leagues table
                if isinstance(provider, ESPNProvider):
                    cached_name, cached_logo = cached_labels.get(league_slug, (None, None))
                    league_name = league_name or cached_name
                    logo_url = logo_url or cached_logo
                if (not logo_url or not league_name) and isinstance(provider, ESPNProvider):
                    try:
                        league_info_api = provider.client.get_league_info(
                            league_slug, provider._get_sport_league_from_db(league_slug)
                        )
                        if league_info_api:
                            if not logo_url:
                                logo_url = league_info_api.get("logo_url")
                            if not league_name:
                                league_name = league_info_api.get("name")
                    except Exception as e:
                        logger.debug(
                            "[CACHE_REFRESH] Could not fetch league info for %s: %s", league_slug, e
                        )

                league_info = {
                    "league_slug": league_slug,
                    "provider": provider_name,
                    "sport": sport,
                    "league_name": league_name,
                    "logo_url": logo_url,
                    "team_count": len(league_teams) if league_teams else 0,
                }

                team_entries = []
                for team in league_teams or []:
                    team_entries.append(
                        {
                            "team_name": team.name,
                            "team_abbrev": team.abbreviation,
                            "team_short_name": team.short_name,
                            "provider": provider_name,
                            "provider_team_id": team.id,
                            "league": league_slug,
                            "sport": team.sport or sport,
                            "logo_url": team.logo_url,
                        }
                    )

                return league_info, team_entries
            except Exception as e:
                logger.warning(
                    "[CACHE_REFRESH] Failed to fetch %s teams for %s: %s",
                    provider_name,
                    league_slug,
                    e,
                )
                db_metadata = self._get_league_metadata(league_slug)
                return {
                    "league_slug": league_slug,
                    "provider": provider_name,
                    "sport": sport,
                    "league_name": db_metadata["display_name"] if db_metadata else None,
                    "logo_url": db_metadata["logo_url"] if db_metadata else None,
                    "team_count": 0,
                }, []

        # Fetch in parallel
        def fetch_checked(slug: str, sport: str) -> tuple[dict, list[dict]]:
            with watch_espn_denials() as denied:
                league, roster = fetch_league_teams(slug, sport)
            if denied.is_set():
                league["_denied"] = True
                roster = []
            return league, roster

        with ThreadPoolExecutor(
            max_workers=self.ESPN_WORKERS if provider_name == "espn" else self.MAX_WORKERS,
            initializer=call_metrics.exclude_current_thread,
        ) as executor:
            futures = {
                executor.submit(copy_context().run, fetch_checked, slug, sport): (slug, sport)
                for slug, sport in all_leagues_with_sport
            }

            for future in as_completed(futures):
                completed += 1
                # Report progress for every league (real-time streaming)
                if progress_callback:
                    pct = int((completed / total) * 100)
                    progress_callback(f"{provider_name}: {completed}/{total} leagues", pct)

                try:
                    league_info, team_entries = future.result()
                    leagues.append(league_info)
                    teams.extend(team_entries)
                except Exception as e:
                    slug, sport = futures[future]
                    logger.warning(
                        "[CACHE_REFRESH] Error processing %s %s: %s", provider_name, slug, e
                    )

        logger.debug(
            "[DISCOVERY] %s: %d leagues, %d teams",
            provider_name,
            len(leagues),
            len(teams),
        )
        return leagues, teams

    def _get_supported_leagues(
        self,
        provider: SportsProvider,
        progress_callback: Callable[[str, int], None] | None = None,
    ) -> list[str]:
        """Return the actual league list the provider refresh will process."""
        supported_leagues = list(provider.get_supported_leagues())
        if not isinstance(provider, ESPNProvider):
            return supported_leagues

        if progress_callback:
            progress_callback("Discovering ESPN soccer leagues...", 5)
        soccer_slugs = self._fetch_espn_soccer_league_slugs(provider.client, progress_callback)
        return supported_leagues + [slug for slug in soccer_slugs if slug not in supported_leagues]

    def _infer_sport_from_league(self, league_slug: str) -> str:
        """Infer sport from league slug.

        Checks leagues table first (single source of truth), then uses heuristics.
        """
        # Check database first (single source of truth)
        db_metadata = self._get_league_metadata(league_slug)
        if db_metadata and db_metadata.get("sport"):
            return db_metadata["sport"].lower()

        # Soccer leagues use dot notation (e.g., eng.1, ger.1)
        if "." in league_slug:
            return "soccer"

        # Heuristic fallbacks for undiscovered leagues
        if "football" in league_slug:
            return "football"
        if "basketball" in league_slug:
            return "basketball"
        if "hockey" in league_slug:
            return "hockey"
        if "baseball" in league_slug:
            return "baseball"
        if "lacrosse" in league_slug:
            return "lacrosse"
        if "volleyball" in league_slug:
            return "volleyball"
        if "softball" in league_slug:
            return "softball"

        # Default fallback
        return "sports"

    def _fetch_espn_soccer_league_slugs(
        self, client: ESPNClient, progress_callback: Callable[[str, int], None] | None = None
    ) -> list[str]:
        """Fetch all ESPN soccer league slugs."""
        key = "discovery:espn:soccer_slugs"
        with self._db() as conn:
            row = conn.execute(
                "SELECT data_json FROM service_cache WHERE cache_key=? "
                "AND datetime(expires_at) > datetime('now','localtime')",
                (key,),
            ).fetchone()
        if row:
            try:
                cached = json.loads(row[0])
                if isinstance(cached, list) and cached and all(isinstance(s, str) for s in cached):
                    return cached
            except (TypeError, ValueError):
                logger.warning("[CACHE_REFRESH] Invalid cached soccer directory; fetching again")
        try:
            data = client.get_soccer_leagues()
            if not data or not data.get("items"):
                raise ValueError("missing soccer league directory")

            # Extract league refs and fetch slugs
            league_refs = data.get("items", [])
            slugs = []
            total = len(league_refs)
            completed = 0

            # Fetch slugs in parallel
            with ThreadPoolExecutor(
                max_workers=self.ESPN_WORKERS, initializer=call_metrics.exclude_current_thread
            ) as executor:
                futures = {
                    executor.submit(
                        copy_context().run, client.get_soccer_league_slug, ref["$ref"]
                    ): ref
                    for ref in league_refs
                    if "$ref" in ref
                }

                for future in as_completed(futures):
                    completed += 1
                    # Report progress during discovery (maps to 0-10% of provider range)
                    if progress_callback and completed % 5 == 0:
                        discovery_pct = int((completed / total) * 10)  # 0-10%
                        progress_callback(
                            f"Discovering soccer leagues: {completed}/{total}", discovery_pct
                        )

                    slug = future.result()
                    if not slug:
                        raise ValueError("missing soccer league slug")
                    if self._should_include_soccer_league(slug):
                        slugs.append(slug)

            logger.info("[CACHE_REFRESH] Found %d ESPN soccer leagues", len(slugs))
            if len(futures) != total:
                raise ValueError("missing soccer league reference")
            with self._db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO service_cache (cache_key,data_json,expires_at) "
                    "VALUES (?,?,strftime('%Y-%m-%dT%H:%M:%f','now','localtime','+7 days'))",
                    (key, json.dumps(sorted(slugs))),
                )
            return slugs

        except Exception as e:
            raise RuntimeError(f"ESPN soccer discovery incomplete; keeping prior cache: {e}") from e

    def _should_include_soccer_league(self, slug: str) -> bool:
        """Filter out junk soccer leagues."""
        skip_slugs = {
            "nonfifa",
            "usa.ncaa.m.1",
            "usa.ncaa.w.1",
            # uru.2: ESPN data is severely stale (2011 roster, 2010 scoreboard).
            # Configured as TSDB-only in schema.sql.
            "uru.2",
        }
        skip_patterns = ["not_used"]

        if slug in skip_slugs:
            return False
        for pattern in skip_patterns:
            if pattern in slug:
                return False
        return True

    def _save_cache(self, teams: list[dict], leagues: list[dict]) -> None:
        """Save teams and leagues to database using batch inserts."""
        now = utcnow_iso()

        with self._db() as conn:
            cursor = conn.cursor()

            before = read_team_identity_rows(conn)
            retained = [(lg["provider"], lg["league_slug"]) for lg in leagues if lg.get("_denied")]
            leagues = [lg for lg in leagues if not lg.get("_denied")]

            # A discovered league's name and logo come from one request per
            # league, and this table is rewritten whole: a refresh in which
            # that request failed used to store an empty name over a good one
            # (#1316, 68 of 351 leagues nameless on one install). What the
            # table already knew is kept for anything this refresh could not
            # fetch.
            kept_names, kept_logos = _carry_over_league_labels(cursor, leagues)
            nameless = sum(1 for league in leagues if not league.get("league_name"))
            if kept_names or kept_logos or nameless:
                logger.warning(
                    "[CACHE_REFRESH] League labels not fetched this refresh: kept %d name(s) "
                    "and %d logo(s) from the previous directory; %d league(s) have no name",
                    kept_names,
                    kept_logos,
                    nameless,
                )

            # Clear old data
            cursor.execute(
                "CREATE TEMP TABLE retained_leagues(provider, slug, PRIMARY KEY(provider,slug))"
            )
            cursor.executemany("INSERT OR IGNORE INTO retained_leagues VALUES (?,?)", retained)
            cursor.execute("DELETE FROM team_cache WHERE (provider,league) NOT IN retained_leagues")
            cursor.execute(
                "DELETE FROM league_cache WHERE (provider,league_slug) NOT IN retained_leagues"
            )

            # Batch insert leagues using executemany (much faster than one-by-one)
            league_data = [
                (
                    league["league_slug"],
                    league["provider"],
                    league.get("league_name"),
                    league["sport"],
                    league.get("logo_url"),
                    league.get("team_count", 0),
                    now,
                )
                for league in leagues
            ]
            cursor.executemany(
                """
                INSERT OR REPLACE INTO league_cache
                (league_slug, provider, league_name, sport, logo_url,
                 team_count, last_refreshed)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                league_data,
            )

            # Deduplicate teams by (provider, provider_team_id, league)
            # Skip teams without names (required field)
            seen: set = set()
            unique_teams = []
            for team in teams:
                # Skip teams without required name field
                if not team.get("team_name"):
                    continue
                key = (team["provider"], team["provider_team_id"], team["league"])
                if key not in seen:
                    seen.add(key)
                    unique_teams.append(team)

            # Batch insert teams using executemany (much faster than one-by-one)
            team_data = [
                (
                    team["team_name"],
                    team.get("team_abbrev"),
                    team.get("team_short_name"),
                    team["provider"],
                    team["provider_team_id"],
                    team["league"],
                    team["sport"],
                    team.get("logo_url"),
                    now,
                )
                for team in unique_teams
            ]
            cursor.executemany(
                """
                INSERT INTO team_cache
                (team_name, team_abbrev, team_short_name, provider,
                 provider_team_id, league, sport, logo_url, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                team_data,
            )

            # Update cached_team_count in the leagues table for configured leagues
            self._update_leagues_team_counts(cursor, leagues)

            logger.debug(
                "[SAVED] Cache: %d leagues, %d teams",
                len(leagues),
                len(unique_teams),
            )
            added = read_team_identity_rows(conn) - before

        # See the note in _save_league_teams: the fixture gate's shared index
        # must not outlive the rows it was built from, and only the teams this
        # refresh added or renamed clear cached failures (#1184).
        invalidate_team_identity_caches(clear_failed=False)
        clear_failed_matches_naming(added, self._db)

    def _update_leagues_team_counts(self, cursor, leagues: list[dict]) -> None:
        """Update cached_team_count in the leagues table.

        Updates the cached team count for configured leagues based on
        what we discovered during cache refresh.
        """
        now = utcnow_iso()

        for league in leagues:
            league_slug = league["league_slug"]
            team_count = league.get("team_count", 0)

            cursor.execute(
                """
                UPDATE leagues
                SET cached_team_count = ?, last_cache_refresh = ?
                WHERE league_code = ?
                """,
                (team_count, now, league_slug),
            )

    def _update_meta(
        self,
        leagues_count: int,
        teams_count: int,
        duration: float,
        error: str | None,
    ) -> None:
        """Update cache metadata."""
        now = utcnow_iso()

        with self._db() as conn:
            cursor = conn.cursor()
            if error:
                # Retain the last successful snapshot's counts and freshness.
                # The attempt time is what holds the next automatic try back
                # (needs_refresh); the version stays that of the last complete
                # refresh, so an upgrade is still owed one.
                cursor.execute(
                    "UPDATE cache_meta SET refresh_duration_seconds = ?, last_error = ?, "
                    "last_refresh_attempt = ? WHERE id = 1",
                    (duration, error, now),
                )
                return
            cursor.execute(
                """
                UPDATE cache_meta SET
                    last_full_refresh = ?,
                    leagues_count = ?,
                    teams_count = ?,
                    refresh_duration_seconds = ?,
                    last_error = ?,
                    last_refresh_attempt = ?,
                    last_refresh_version = ?
                WHERE id = 1
                """,
                (now, leagues_count, teams_count, duration, error, now, VERSION),
            )

    def _set_refresh_in_progress(self, in_progress: bool) -> None:
        """Set refresh in progress flag."""
        with self._db() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE cache_meta SET refresh_in_progress = ? WHERE id = 1",
                (1 if in_progress else 0,),
            )

    def _merge_with_seed(
        self, api_teams: list[dict], api_leagues: list[dict]
    ) -> tuple[list[dict], list[dict]]:
        """Merge API results with TSDB seed data.

        A keyless cache build returned few or no TSDB teams. The seed file contains
        complete team rosters. This merges them efficiently in memory:
        - Seed data provides the base
        - API data overwrites seed for matching keys (fresher data)

        Args:
            api_teams: Teams fetched from providers
            api_leagues: Leagues fetched from providers

        Returns:
            (merged_teams, merged_leagues) tuple
        """
        from teamarr.database.seed import load_tsdb_seed

        seed_data = load_tsdb_seed()
        if not seed_data:
            return api_teams, api_leagues

        # Merge teams: seed first, API overwrites (API data is fresher)
        teams_by_key: dict[tuple, dict] = {}

        # Add seed teams first
        for team in seed_data.get("teams", []):
            key = (team["provider"], team["provider_team_id"], team["league"])
            teams_by_key[key] = {
                "team_name": team["team_name"],
                "team_abbrev": team.get("team_abbrev"),
                "team_short_name": team.get("team_short_name"),
                "provider": team["provider"],
                "provider_team_id": team["provider_team_id"],
                "league": team["league"],
                "sport": team["sport"],
                "logo_url": team.get("logo_url"),
            }

        # API teams overwrite seed (fresher data)
        for team in api_teams:
            if not team.get("team_name"):
                continue
            key = (team["provider"], team["provider_team_id"], team["league"])
            teams_by_key[key] = team

        # Merge leagues: seed first, API overwrites
        leagues_by_key: dict[tuple, dict] = {}

        # Add seed leagues first
        for league in seed_data.get("leagues", []):
            key = (league["code"], "tsdb")
            leagues_by_key[key] = {
                "league_slug": league["code"],
                "provider": "tsdb",
                "sport": league["sport"],
                "league_name": league.get("provider_league_name"),
                "logo_url": None,  # Seed doesn't have logos
                "team_count": league.get("team_count", 0),
            }

        # API leagues overwrite seed
        for league in api_leagues:
            key = (league["league_slug"], league["provider"])
            leagues_by_key[key] = league

        merged_teams = list(teams_by_key.values())
        merged_leagues = list(leagues_by_key.values())

        # Update league team counts to reflect merged totals
        league_team_counts: dict[str, int] = {}
        for team in merged_teams:
            league = team.get("league")
            if league:
                league_team_counts[league] = league_team_counts.get(league, 0) + 1

        for league in merged_leagues:
            slug = league.get("league_slug")
            if slug in league_team_counts:
                league["team_count"] = league_team_counts[slug]

        added_from_seed = len(merged_teams) - len(api_teams)
        if added_from_seed > 0:
            logger.info("[CACHE_REFRESH] Merged %d teams from TSDB seed", added_from_seed)

        return merged_teams, merged_leagues

    def _refresh_soccer_team_leagues(self) -> int:
        """Update existing soccer teams with all leagues from cache.

        Soccer teams play in multiple competitions (EPL + Champions League + FA Cup).
        After cache refresh, update existing teams' leagues arrays with any new
        competitions found in the cache.

        Returns:
            Number of teams updated
        """
        import json

        updated = 0

        with self._db() as conn:
            # Get all soccer teams
            cursor = conn.execute(
                "SELECT id, provider, provider_team_id, leagues FROM teams WHERE sport = 'soccer'"
            )
            soccer_teams = cursor.fetchall()

            for team in soccer_teams:
                team_id = team["id"]
                provider = team["provider"]
                provider_team_id = team["provider_team_id"]

                # Parse current leagues
                try:
                    current_leagues = json.loads(team["leagues"]) if team["leagues"] else []
                except (json.JSONDecodeError, TypeError):
                    current_leagues = []

                # Get all leagues from cache for this team
                cache_cursor = conn.execute(
                    """SELECT DISTINCT league FROM team_cache
                    WHERE provider = ? AND provider_team_id = ? AND sport = 'soccer'""",
                    (provider, provider_team_id),
                )
                cache_leagues = [row["league"] for row in cache_cursor.fetchall()]

                # Merge and check if there are new leagues
                all_leagues = sorted(set(current_leagues + cache_leagues))
                if all_leagues != sorted(current_leagues):
                    conn.execute(
                        "UPDATE teams SET leagues = ? WHERE id = ?",
                        (json.dumps(all_leagues), team_id),
                    )
                    updated += 1
                    logger.debug(
                        "[CACHE_REFRESH] Updated soccer team %d: %d -> %d leagues",
                        team_id,
                        len(current_leagues),
                        len(all_leagues),
                    )

            if updated > 0:
                logger.info("[CACHE_REFRESH] Updated leagues for %d soccer teams", updated)

        return updated
