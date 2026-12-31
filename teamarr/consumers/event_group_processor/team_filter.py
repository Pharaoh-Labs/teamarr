"""Team include/exclude filtering for event-group processing."""

import logging
from sqlite3 import Connection
from typing import TYPE_CHECKING, Any

from teamarr.consumers.matching.team_matcher import is_all_star_event
from teamarr.core import SEASON_POSTSEASON, Event
from teamarr.database.groups import EventEPGGroup
from teamarr.utilities.playoffs import PLAYOFF_SEASON, block_season
from teamarr.utilities.tz import to_user_tz

logger = logging.getLogger(__name__)


class TeamFiltering:
    """Applies team include/exclude filters and cleans up filtered channels.

    Mixin for EventGroupProcessor — uses the coordinator's lifecycle service.
    """

    if TYPE_CHECKING:
        # Provided by the EventGroupProcessor coordinator / sibling mixins.
        # Declared for type-checkers only — no runtime effect.
        _db_factory: Any

        def _get_lifecycle_service(self) -> Any: ...

        _service: Any

    def _bypasses_as_playoff(self, event: Event, tournament_only: set[str]) -> bool:
        """Is this a game the playoff bypass lets past the team filter?

        Any postseason game, unless its league keeps the bypass to the playoff
        tournament (#1416): then only a game of that tournament (CFP, March
        Madness), and the league's other postseason games follow the filter.
        """
        if event.season_type != SEASON_POSTSEASON:
            return False
        if event.league not in tournament_only:
            return True
        return (
            block_season(event.season_type, event.league, self._tournament_id(event))
            == PLAYOFF_SEASON
        )

    def _tournament_id(self, event: Event) -> str | None:
        """The event's tournament id, read from the day's events when it has none.

        An event rebuilt from a match cached before the id was read carries
        none, and the status refresh that would fill it runs only for games
        that passed this filter. The day's events are already cached for the
        run (``cache_only``: never a provider call); an unreadable day leaves
        the id unknown, which does not count as a playoff game.
        """
        if event.tournament_id:
            return event.tournament_id
        try:
            day = self._service.get_events(
                event.league, to_user_tz(event.start_time).date(), cache_only=True
            )
        except Exception:  # noqa: BLE001 - a lookup, never a reason to fail the filter
            return None
        for other in day or ():
            if other.id == event.id and other.provider == event.provider:
                return other.tournament_id
        return None

    def _filter_by_teams(
        self,
        matched_streams: list[dict],
        group: EventEPGGroup,
        conn,
    ) -> tuple[list[dict], int]:
        """Filter matched streams by team include/exclude configuration.

        Uses canonical team selection (provider, team_id) for unambiguous matching.

        When bypass_filter_for_playoffs is enabled, playoff games (season_type='postseason')
        and All-Star games (detected via is_all_star_event) bypass the team filter entirely.
        A league can override that either way (#881): the event's league setting
        wins over the source's, which wins over the global default.

        Args:
            matched_streams: List of {'stream': ..., 'event': ...} dicts
            group: The event group being processed
            conn: Database connection for parent lookup

        Returns:
            Tuple of (filtered_streams, filtered_count)
        """
        # Get effective team filter (from group or parent)
        include_teams, exclude_teams, mode, bypass_playoffs = self._get_effective_team_filter(
            group, conn
        )

        # No filter configured
        if not include_teams and not exclude_teams:
            return matched_streams, 0

        # Per-league overrides (#881): "I follow MiLB teams but don't want every
        # MiLB playoff game" while MLB/NFL playoffs still bypass the filter. The
        # league is the most specific statement about the event itself, so it
        # outranks the source-level switch.
        from teamarr.database.subscription import (
            get_league_playoff_bypass_overrides,
            get_playoff_tournament_only_leagues,
        )

        league_bypass = get_league_playoff_bypass_overrides(conn)
        # Leagues whose bypass covers the playoff tournament only (#1416).
        tournament_only = get_playoff_tournament_only_leagues(conn)

        filter_list = include_teams if include_teams else exclude_teams
        # The empty-filter guard above guarantees one of the two lists is truthy,
        # so filter_list is always a non-None list here.
        assert filter_list is not None
        filtered = []
        filtered_count = 0
        bypass_count = 0

        # Extract leagues that have teams in the filter
        # Only filter events from leagues with explicit selections
        filter_leagues = {f.get("league") for f in filter_list if f.get("league")}

        for match in matched_streams:
            event = match.get("event")
            if not event:
                # No event - can't filter by team, keep it
                filtered.append(match)
                continue

            # Bypass filter for playoff and All-Star games if setting is enabled
            if league_bypass.get(event.league, bypass_playoffs) and (
                self._bypasses_as_playoff(event, tournament_only) or is_all_star_event(event)
            ):
                filtered.append(match)
                bypass_count += 1
                continue

            # Get event's league
            event_league = event.league if event else None

            # If no teams from this league are in the filter, pass through unfiltered
            if event_league and event_league not in filter_leagues:
                filtered.append(match)
                continue

            # Check if either team matches filter
            home_match = self._team_matches_filter(event.home_team, filter_list)
            away_match = self._team_matches_filter(event.away_team, filter_list)
            team_in_filter = home_match or away_match

            if mode == "include":
                # Include mode: keep if team IS in list
                if team_in_filter:
                    filtered.append(match)
                else:
                    filtered_count += 1
                    logger.debug(
                        f"Team filter excluded: {event.name} - "
                        f"neither {event.home_team.name if event.home_team else 'N/A'} "
                        f"nor {event.away_team.name if event.away_team else 'N/A'} in include list"
                    )
            else:
                # Exclude mode: keep if team is NOT in list
                if not team_in_filter:
                    filtered.append(match)
                else:
                    filtered_count += 1
                    logger.debug(f"Team filter excluded: {event.name} - team in exclude list")

        if bypass_count > 0:
            logger.info(
                "Playoff/All-Star bypass: %d game(s) included despite team filter",
                bypass_count,
            )

        if filtered_count > 0:
            logger.info(
                "[EVENT_EPG] Team filter: %d streams excluded, %d remaining",
                filtered_count,
                len(filtered),
            )

        return filtered, filtered_count

    def _get_effective_team_filter(
        self,
        group: EventEPGGroup,
        conn,
    ) -> tuple[list[dict] | None, list[dict] | None, str, bool]:
        """Get team filter with settings fallback.

        Priority chain:
        1. The source's own filter, if it has one. It applies whatever the
           Default Team Filter switch says (#1368): the switch turns the
           DEFAULT off, and used to silence every source's own filter too
           while the source page still said the filter was active.
        2. The global default, when the Default Team Filter switch is on.
        3. No filtering.

        Returns:
            Tuple of (include_teams, exclude_teams, mode, bypass_filter_for_playoffs)
        """
        from teamarr.database.settings import get_team_filter_settings

        settings = get_team_filter_settings(conn)

        # Determine bypass_filter_for_playoffs (group override -> global default)
        bypass_playoffs = group.bypass_filter_for_playoffs
        if bypass_playoffs is None:
            bypass_playoffs = settings.bypass_filter_for_playoffs

        # If group has its own filter, use it
        if group.include_teams or group.exclude_teams:
            return (
                group.include_teams,
                group.exclude_teams,
                group.team_filter_mode,
                bypass_playoffs,
            )

        # Fall back to the global default, unless its switch is off. With no
        # filter at all the playoff/All-Star bypass has nothing to bypass.
        if not settings.enabled:
            return None, None, "include", False
        if settings.include_teams or settings.exclude_teams:
            return (
                settings.include_teams,
                settings.exclude_teams,
                settings.mode,
                bypass_playoffs,
            )

        return None, None, "include", bypass_playoffs

    def _managed_team_owners(self, conn) -> dict[tuple[str, str], list[set[str]]]:
        """(provider, team id) -> league sets of the teams whose channel replaces event channels.

        Empty unless `managed_team_channel_replaces_event_channel` is on (#1353).
        A team counts on the same terms on which its channel takes a game's
        streams (`TeamChannelManager.sync_stream_memberships`): the managed
        toggle is on, the channel exists in Dispatcharr, the team is active,
        and the game is in one of the team's leagues. A team whose channel is
        not there yet keeps its event channel until it is.
        """
        row = conn.execute(
            "SELECT managed_team_channel_replaces_event_channel FROM settings WHERE id = 1"
        ).fetchone()
        if not row or not row[0]:
            return {}
        from teamarr.database.managed_team_channels import list_enabled_managed_teams
        from teamarr.services.team_channel_manager import TeamChannelManager

        owners: dict[tuple[str, str], list[set[str]]] = {}
        for team in list_enabled_managed_teams(conn):
            if not team.get("dispatcharr_channel_id") or not team.get("active", 1):
                continue
            key = (team.get("provider") or "espn", str(team.get("provider_team_id", "")))
            owners.setdefault(key, []).append(TeamChannelManager._team_leagues(team))
        return owners

    def _filter_managed_team_games(
        self, matched_streams: list[dict], conn
    ) -> tuple[list[dict], set[str]]:
        """Drop the games a managed team channel carries, when the setting says so (#1353).

        Must run AFTER the team channels have collected this source's matches
        (`_matched_stream_callback`): they are fed from the same list, so
        dropping first would empty the channel the game is meant to be on.
        That is also why the team filter cannot be used for this.

        Returns the kept matches and the segment-aware event ids dropped.
        """
        owners = self._managed_team_owners(conn)
        if not owners:
            return matched_streams, set()
        from teamarr.consumers.event_group_processor.processor import _segment_event_id

        kept: list[dict] = []
        dropped: set[str] = set()
        for match in matched_streams:
            event = match.get("event")
            if event is not None and self._on_a_managed_team_channel(event, owners):
                if event_id := _segment_event_id(match):
                    dropped.add(event_id)
                continue
            kept.append(match)
        if dropped:
            logger.info(
                "[EVENT_EPG] %d event channel(s) not made: the game is on a managed team channel",
                len(dropped),
            )
        return kept, dropped

    @staticmethod
    def _on_a_managed_team_channel(
        event: Event, owners: dict[tuple[str, str], list[set[str]]]
    ) -> bool:
        provider = str(getattr(event, "provider", None) or "")
        for side in (event.home_team, event.away_team):
            if side is None:
                continue
            for leagues in owners.get((provider, str(side.id)), []):
                if event.league in leagues:
                    return True
        return False

    def _team_matches_filter(
        self,
        team,
        filter_teams: list[dict],
    ) -> bool:
        """Check if a team matches any entry in the filter list.

        Matches on provider + team_id. League is optional (some teams
        play in multiple leagues).

        Args:
            team: Team object from event
            filter_teams: List of filter entries with provider, team_id, league

        Returns:
            True if team matches any filter entry
        """
        if not team or not filter_teams:
            return False

        for f in filter_teams:
            if f.get("provider") == team.provider and f.get("team_id") == team.id:
                # League check is optional
                filter_league = f.get("league")
                if filter_league:
                    if filter_league == team.league:
                        return True
                else:
                    return True
        return False

    def _cleanup_team_filtered_channels(
        self,
        group: EventEPGGroup,
        conn: Connection,
        all_matched_events: dict[str, Event],
        passed_event_ids: set[str],
        managed_team_event_ids: set[str] | None = None,
    ) -> int:
        """Delete existing channels that don't pass team filter.

        `managed_team_event_ids` are the events dropped because a managed team
        channel carries them (#1353); their channels are removed the same way,
        with their own reason.

        When teams are added to exclude list (or removed from include list),
        existing channels for those teams should be deleted.

        This handles both include and exclude modes:
        - Include mode: channels for teams NOT in include list are deleted
        - Exclude mode: channels for teams IN exclude list are deleted

        Works for both global and per-group team filters.

        Args:
            group: The event group
            conn: Database connection
            all_matched_events: Dict of event_id -> Event for all matched events
                               (before team filtering was applied)
            passed_event_ids: Set of event IDs that passed the team filter

        Returns:
            Number of channels deleted
        """
        from teamarr.database.channels import get_managed_channels_for_group

        # Get effective team filter (group -> parent -> global)
        include_teams, exclude_teams, mode, _bypass = self._get_effective_team_filter(group, conn)

        managed_team_event_ids = managed_team_event_ids or set()
        if not include_teams and not exclude_teams and not managed_team_event_ids:
            return 0  # No filter configured

        # Get all existing channels for this group
        channels = get_managed_channels_for_group(conn, group.id)

        deleted_count = 0
        for channel in channels:
            event_id = channel.event_id

            # Only process channels whose events were matched in this run
            # (meaning the event is for today's date and we have the team info)
            if event_id not in all_matched_events:
                continue

            # If the event passed the filter, keep the channel
            if event_id in passed_event_ids:
                continue

            # Event was matched but didn't pass filter - delete the channel
            on_team_channel = event_id in managed_team_event_ids
            success = self._delete_channel_for_team_filter(
                conn, channel, reason="managed_team_channel" if on_team_channel else "team_filter"
            )
            if success:
                deleted_count += 1
                logger.info(
                    "[EVENT_EPG] Deleted channel '%s' (event_id=%s) - %s",
                    channel.channel_name,
                    event_id,
                    "the game is on a managed team channel"
                    if on_team_channel
                    else "team excluded by filter",
                )

        return deleted_count

    def _cleanup_untemplated_channels(
        self,
        group: EventEPGGroup,
        conn: Connection,
        all_matched_events: dict[str, Event],
    ) -> int:
        """Delete this group's channels for events that resolve no event template (#1061).

        The subscription template assignments are what declare event channels
        wanted, per league, sport or default. When an assignment is removed,
        the events still match (matching feeds managed team channels too), so
        the channels created under the old assignment would stay until their
        own expiry. Only events matched this run are judged: a channel whose
        event was not seen this run says nothing about its template.
        """
        from teamarr.database.channels import get_managed_channels_for_group
        from teamarr.database.subscription import get_subscription_template_for_event

        deleted_count = 0
        verdicts: dict[tuple[str, str], bool] = {}
        for channel in get_managed_channels_for_group(conn, group.id):
            event = all_matched_events.get(channel.event_id)
            if event is None:
                continue
            key = (getattr(event, "sport", None) or "", getattr(event, "league", None) or "")
            if key not in verdicts:
                verdicts[key] = get_subscription_template_for_event(conn, *key) is None
            if not verdicts[key]:
                continue
            if self._delete_channel_for_team_filter(
                conn, channel, reason="no_event_template", change_source="template_assignment"
            ):
                deleted_count += 1
                logger.info(
                    "[EVENT_EPG] Deleted channel '%s' (event_id=%s) - no event template for %s",
                    channel.channel_name,
                    channel.event_id,
                    key[1] or key[0] or "its league",
                )
        return deleted_count

    def _delete_channel_for_team_filter(
        self,
        conn: Connection,
        channel,
        reason: str,
        change_source: str = "team_filter",
    ) -> bool:
        """Delete a managed channel due to team filter.

        Args:
            conn: Database connection
            channel: ManagedChannel to delete
            reason: Deletion reason

        Returns:
            True if deleted successfully
        """
        try:
            return self._get_lifecycle_service().delete_managed_channel(
                conn, channel.id, reason=reason, change_source=change_source
            )
        except Exception as e:
            logger.error(
                "[EVENT_EPG] Failed to delete channel %d for team filter: %s",
                channel.id,
                e,
            )
            return False
