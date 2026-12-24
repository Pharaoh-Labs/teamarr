"""Tests for the Default Team Filter switch (settings.team_filter_enabled).

The switch turns the global DEFAULT filter off. A source's own filter applies
either way (#1368): the switch used to be a master (bead `teamarr-zer`) and
silenced every source's filter while the source page still said it was active.
_get_effective_team_filter is the one chokepoint for both the per-event filter
(_filter_by_teams) and the channel cleanup (_cleanup_team_filtered_channels).
"""

from unittest.mock import MagicMock, patch

import pytest

from teamarr.database.settings import TeamFilterSettings
from tests.fakes import FakeGroup


@pytest.fixture
def processor():
    from teamarr.consumers.event_group_processor import EventGroupProcessor

    with patch("teamarr.consumers.event_group_processor.processor.create_default_service"):
        return EventGroupProcessor(db_factory=MagicMock())


@pytest.fixture
def mock_conn():
    return MagicMock()


def _patch_settings(settings: TeamFilterSettings):
    return patch(
        "teamarr.database.settings.get_team_filter_settings",
        return_value=settings,
    )


class TestDefaultSwitchOff:
    """settings.enabled=False drops the global default, never a source's own filter."""

    def test_switch_off_keeps_source_include_filter(self, processor, mock_conn):
        teams = [{"provider": "espn", "team_id": "1", "league": "nhl"}]
        group = FakeGroup(include_teams=teams, team_filter_mode="include")
        with _patch_settings(TeamFilterSettings(enabled=False)):
            result = processor._get_effective_team_filter(group, mock_conn)
        assert result == (teams, None, "include", False)

    def test_switch_off_keeps_source_exclude_filter(self, processor, mock_conn):
        teams = [{"provider": "espn", "team_id": "2", "league": "nba"}]
        group = FakeGroup(exclude_teams=teams, team_filter_mode="exclude")
        with _patch_settings(TeamFilterSettings(enabled=False)):
            result = processor._get_effective_team_filter(group, mock_conn)
        assert result == (None, teams, "exclude", False)

    def test_switch_off_source_filter_wins_over_stored_default(self, processor, mock_conn):
        teams = [{"provider": "espn", "team_id": "1", "league": "nhl"}]
        group = FakeGroup(include_teams=teams, team_filter_mode="include")
        global_settings = TeamFilterSettings(
            enabled=False,
            exclude_teams=[{"provider": "espn", "team_id": "9", "league": "nhl"}],
            mode="exclude",
        )
        with _patch_settings(global_settings):
            result = processor._get_effective_team_filter(group, mock_conn)
        assert result == (teams, None, "include", False)

    def test_switch_off_drops_global_default_filter(self, processor, mock_conn):
        group = FakeGroup()
        global_settings = TeamFilterSettings(
            enabled=False,
            include_teams=[{"provider": "espn", "team_id": "9", "league": "nhl"}],
            mode="include",
        )
        with _patch_settings(global_settings):
            result = processor._get_effective_team_filter(group, mock_conn)
        assert result == (None, None, "include", False)

    def test_switch_off_source_filter_keeps_its_playoff_bypass(self, processor, mock_conn):
        group = FakeGroup(
            include_teams=[{"provider": "espn", "team_id": "1", "league": "nhl"}],
            bypass_filter_for_playoffs=True,
        )
        with _patch_settings(TeamFilterSettings(enabled=False)):
            _, _, _, bypass = processor._get_effective_team_filter(group, mock_conn)
        assert bypass is True

    def test_switch_off_no_source_filter_drops_playoff_bypass(self, processor, mock_conn):
        # Nothing is filtered, so there is nothing to bypass.
        global_settings = TeamFilterSettings(enabled=False, bypass_filter_for_playoffs=True)
        with _patch_settings(global_settings):
            _, _, _, bypass = processor._get_effective_team_filter(FakeGroup(), mock_conn)
        assert bypass is False


class TestDefaultSwitchOn:
    """When settings.enabled=True, the original priority chain is preserved."""

    def test_toggle_on_uses_group_filter(self, processor, mock_conn):
        teams = [{"provider": "espn", "team_id": "1", "league": "nhl"}]
        group = FakeGroup(include_teams=teams, team_filter_mode="include")
        with _patch_settings(TeamFilterSettings(enabled=True)):
            result = processor._get_effective_team_filter(group, mock_conn)
        assert result == (teams, None, "include", False)

    def test_toggle_on_falls_back_to_global_when_group_empty(self, processor, mock_conn):
        global_teams = [{"provider": "espn", "team_id": "9", "league": "nhl"}]
        global_settings = TeamFilterSettings(
            enabled=True,
            include_teams=global_teams,
            mode="include",
        )
        with _patch_settings(global_settings):
            result = processor._get_effective_team_filter(FakeGroup(), mock_conn)
        assert result == (global_teams, None, "include", False)

    def test_toggle_on_no_filters_returns_passthrough(self, processor, mock_conn):
        with _patch_settings(TeamFilterSettings(enabled=True)):
            result = processor._get_effective_team_filter(FakeGroup(), mock_conn)
        assert result == (None, None, "include", False)

    def test_toggle_on_preserves_playoff_bypass(self, processor, mock_conn):
        group = FakeGroup(
            include_teams=[{"provider": "espn", "team_id": "1", "league": "nhl"}],
            bypass_filter_for_playoffs=True,
        )
        with _patch_settings(TeamFilterSettings(enabled=True)):
            _, _, _, bypass = processor._get_effective_team_filter(group, mock_conn)
        assert bypass is True


class TestDefaultEnabledTrue:
    """TeamFilterSettings.enabled defaults to True (backward compat)."""

    def test_default_constructor_enables_filtering(self):
        assert TeamFilterSettings().enabled is True
