"""A keyword channel carries its team's guide under its own tvg-id (#1289, step 4)."""

import xml.etree.ElementTree as ET
from types import SimpleNamespace

from teamarr.consumers.team_processor import get_all_team_xmltv, retarget_team_xmltv
from teamarr.database import managed_team_keyword_channels as kw
from teamarr.database.managed_team_channels import upsert_managed_team_channel
from teamarr.services.team_channel_manager import TeamChannelManager
from teamarr.utilities.xmltv import merge_xmltv_content

GUIDE = (
    '<tv><channel id="team.8"><display-name>Detroit Lions</display-name></channel>'
    '<programme channel="team.8" start="20261206180000 +0000" stop="20261206210000 +0000">'
    "<title>Bears at Lions</title></programme></tv>"
)


def _team(conn):
    cur = conn.execute(
        "INSERT INTO teams (provider, provider_team_id, primary_league, leagues, sport, "
        "team_name, channel_id, active, managed_channel_enabled) "
        "VALUES ('espn', '8', 'nfl', '[\"nfl\"]', 'football', 'Detroit Lions', 'team.8', 1, 1)"
    )
    team = cur.lastrowid
    upsert_managed_team_channel(
        conn,
        team_id=team,
        dispatcharr_channel_id=10,
        dispatcharr_uuid="m",
        channel_number=9000,
        sync_status="ready",
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS team_epg_xmltv "
        "(team_id INTEGER PRIMARY KEY, xmltv_content TEXT, updated_at TEXT)"
    )
    conn.execute("INSERT INTO team_epg_xmltv VALUES (?, ?, '2026-12-06')", (team, GUIDE))
    return team


def _reserve(conn, team, *, present):
    channel = kw.reserve_keyword_channel(
        conn,
        team_id=team,
        exception_keyword="Spanish",
        tvg_id="team.8.spanish",
        channel_number="9001",
    )
    if present:
        kw.set_keyword_channel_presence(
            conn,
            channel.id,
            dispatcharr_channel_id=501,
            dispatcharr_uuid="k",
            sync_status="ready",
        )
    return channel


def test_guide_copy_exists_only_while_the_keyword_channel_does(db_conn):
    team = _team(db_conn)
    assert get_all_team_xmltv(db_conn) == [GUIDE]
    _reserve(db_conn, team, present=False)
    assert get_all_team_xmltv(db_conn) == [GUIDE]  # reserved, away: no guide entry

    kw.set_keyword_channel_presence(
        db_conn,
        kw.get_keyword_channel(db_conn, team, "Spanish").id,
        dispatcharr_channel_id=501,
        dispatcharr_uuid="k",
        sync_status="ready",
    )
    contents = get_all_team_xmltv(db_conn)
    assert contents[0] == GUIDE and len(contents) == 2

    merged = ET.fromstring(merge_xmltv_content(contents))
    channels = {c.get("id"): c.findtext("display-name") for c in merged.findall("channel")}
    assert channels == {"team.8": "Detroit Lions", "team.8.spanish": "Detroit Lions (Spanish)"}
    programmes = sorted(p.get("channel") for p in merged.findall("programme"))
    assert programmes == ["team.8", "team.8.spanish"]


def test_retarget_ignores_other_channels_and_unreadable_content():
    assert retarget_team_xmltv("<tv", "team.8", "x", "Spanish") is None
    assert retarget_team_xmltv('<tv><channel id="other"/></tv>', "team.8", "x", "Spanish") is None


def test_keyword_channel_is_linked_to_its_own_guide_entry(db_conn):
    team = _team(db_conn)
    _reserve(db_conn, team, present=True)
    db_conn.commit()
    applied = []

    class Channels:
        def build_epg_lookup(self, _source):
            return {"team.8": {"id": 41}, "team.8.spanish": {"id": 42}}

        def apply_epg_associations(self, associations):
            applied.extend(associations)
            return SimpleNamespace(
                applied=len(associations), failed_channel_ids=[], changed_channel_ids=[501]
            )

    class Factory:
        def __enter__(self):
            return db_conn

        def __exit__(self, *_):
            db_conn.commit()

    manager = TeamChannelManager(Factory, Channels(), epg_manager=object())
    result = manager.associate_epg(1)
    assert sorted(applied) == [(10, 41), (501, 42)]
    assert result["associated"] == 2 and result["new_tvg_ids"] == ["team.8.spanish"]
