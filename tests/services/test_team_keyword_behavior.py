"""A keyword's own behaviour on team channels (#1347).

The reporter keeps Manning Cast as Sub-Consolidate on event channels and wants
it off team channels. Each keyword carries a team behaviour beside its event
behaviour; the team switch stays the master on/off.
"""

import pytest

from teamarr.database.channel_numbers import sub_channel_positions
from teamarr.database.channels import check_exception_keyword, get_exception_keywords
from teamarr.database.exception_keywords import (
    create_keyword,
    for_team_channels,
    get_all_keywords,
    update_keyword,
)
from teamarr.database.settings import update_dispatcharr_settings
from tests.services.test_team_channel_keyword_routing import (  # noqa: F401
    _keywords,
    _sync,
    team,
)


def _set(conn, label, team_behavior):
    keyword = next(k for k in get_all_keywords(conn, include_disabled=True) if k.label == label)
    assert update_keyword(conn, keyword.id, team_behavior=team_behavior)


@pytest.fixture
def on(db_conn, team):  # noqa: F811
    update_dispatcharr_settings(db_conn, managed_team_channel_exception_keywords=True)
    return team


def test_unset_is_the_event_behaviour(db_conn, on):
    assert {k.label: k.team_behavior for k in get_all_keywords(db_conn)} == {
        "4K": None,
        "Radio": None,
        "Spanish": None,
    }
    _sync(db_conn)
    assert _keywords(db_conn) == {1: None, 2: "Spanish", 4: "4K"}


def test_ignore_on_team_channels_keeps_the_event_behaviour(db_conn, on):
    """The issue's case: Sub-Consolidate for events, nothing on the team channel."""
    _set(db_conn, "4K", "ignore")
    result = _sync(db_conn)
    assert _keywords(db_conn) == {1: None, 2: "Spanish"}
    assert result["ignored"] == 2  # Radio (Ignore everywhere) and 4K (team only)
    # An event channel still reads Sub-Consolidate.
    assert check_exception_keyword("NFL: Bears at Lions 4K", get_exception_keywords(db_conn)) == (
        "4K",
        "consolidate",
    )


def test_main_keeps_the_stream_on_the_main_channel(db_conn, on):
    _set(db_conn, "Spanish", "main")
    _sync(db_conn)
    assert _keywords(db_conn) == {1: None, 2: None, 4: "4K"}


def test_channel_makes_a_keyword_channel_for_a_keyword_events_ignore(db_conn, on):
    _set(db_conn, "Radio", "channel")
    result = _sync(db_conn)
    assert _keywords(db_conn) == {1: None, 2: "Spanish", 3: "Radio", 4: "4K"}
    assert "ignored" not in result
    assert check_exception_keyword(
        "NFL: Bears at Lions Radio", get_exception_keywords(db_conn)
    ) == ("Radio", "ignore")


def test_same_clears_the_choice(db_conn, on):
    _set(db_conn, "4K", "ignore")
    _set(db_conn, "4K", "same")
    assert {k.label: k.team_behavior for k in get_all_keywords(db_conn)}["4K"] is None
    _sync(db_conn)
    assert _keywords(db_conn)[4] == "4K"


def test_the_switch_off_reads_no_team_behaviour(db_conn, team):  # noqa: F811
    _set(db_conn, "4K", "ignore")
    _set(db_conn, "Spanish", "channel")
    _sync(db_conn)
    assert _keywords(db_conn) == {1: None, 2: None, 3: None, 4: None}


def test_changing_the_choice_moves_an_attached_stream(db_conn, on):
    _sync(db_conn)
    assert _keywords(db_conn)[4] == "4K"
    _set(db_conn, "4K", "main")
    _sync(db_conn)
    assert _keywords(db_conn)[4] is None
    _set(db_conn, "4K", "ignore")
    _sync(db_conn)
    assert 4 not in _keywords(db_conn)


class TestIgnorePrecedenceReadsTeamBehaviours:
    """#931: a matching Ignore keyword outranks the others. On a team channel
    "Ignore" means the keyword's team behaviour."""

    NAME = "NFL: Bears at Lions (ESP) 4K"

    def test_a_team_only_ignore_outranks_on_team_channels_and_not_on_events(self, db_conn, on):
        _set(db_conn, "Spanish", "ignore")
        keywords = get_exception_keywords(db_conn)
        # Event channels: both make a channel, list order decides (4K first).
        assert check_exception_keyword(self.NAME, keywords) == ("4K", "consolidate")
        assert check_exception_keyword(self.NAME, for_team_channels(keywords)) == (
            "Spanish",
            "ignore",
        )

    def test_an_event_only_ignore_does_not_outrank_on_team_channels(self, db_conn, on):
        name = "NFL: Bears at Lions Radio 4K"
        _set(db_conn, "Radio", "main")
        keywords = get_exception_keywords(db_conn)
        assert check_exception_keyword(name, keywords) == ("Radio", "ignore")
        assert check_exception_keyword(name, for_team_channels(keywords)) == ("4K", "consolidate")

    def test_the_stored_keywords_are_not_changed(self, db_conn, on):
        _set(db_conn, "Spanish", "ignore")
        keywords = get_exception_keywords(db_conn)
        for_team_channels(keywords)
        assert {k.label: k.behavior for k in keywords}["Spanish"] == "separate"


def test_a_keyword_channel_on_team_channels_alone_has_a_decimal(db_conn, team):  # noqa: F811
    # Radio is Ignore for events: no channel anywhere, no decimal.
    assert sub_channel_positions(db_conn) == {"4k": 1, "spanish": 2}
    _set(db_conn, "Radio", "channel")
    assert sub_channel_positions(db_conn) == {"4k": 1, "radio": 2, "spanish": 3}
    # Ignoring a keyword on team channels takes nothing from its event channel.
    _set(db_conn, "4K", "ignore")
    assert sub_channel_positions(db_conn)["4k"] == 1


def test_create_stores_the_choice(db_conn, team):  # noqa: F811
    create_keyword(db_conn, "Manning Cast", "Manningcast", "consolidate", team_behavior="ignore")
    create_keyword(db_conn, "Prime Vision", "Prime Vision", "consolidate", team_behavior="same")
    stored = {k.label: k.team_behavior for k in get_all_keywords(db_conn)}
    assert stored["Manning Cast"] == "ignore" and stored["Prime Vision"] is None


def test_api_round_trip(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from teamarr.api.app import app
    from teamarr.database.connection import init_db

    path = tmp_path / "api.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    init_db(path)
    client = TestClient(app)

    created = client.post(
        "/api/v1/keywords",
        json={"label": "Manning Cast", "match_terms": "Manningcast", "team_behavior": "ignore"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["behavior"] == "consolidate" and body["team_behavior"] == "ignore"

    # An update that does not name it leaves it alone.
    kept = client.put(f"/api/v1/keywords/{body['id']}", json={"behavior": "separate"}).json()
    assert kept["team_behavior"] == "ignore"

    cleared = client.put(f"/api/v1/keywords/{body['id']}", json={"team_behavior": "same"}).json()
    assert cleared["team_behavior"] == "same"

    refused = client.put(f"/api/v1/keywords/{body['id']}", json={"team_behavior": "separate"})
    assert refused.status_code == 422
