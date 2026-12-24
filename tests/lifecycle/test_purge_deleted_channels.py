"""Deleted channels are removed once their history window has passed (#1392).

A deleted channel stays as a row with every stream row it ever had. Nothing
removed them, so both tables grew for as long as the install ran.
"""

from teamarr.consumers.generation_pipeline.stats import run_cleanup_tasks
from teamarr.database.channels import history
from teamarr.database.channels.history import purge_deleted_channels


def _channel(conn, channel_id, *, deleted_days_ago=None, streams=2):
    deleted = None if deleted_days_ago is None else f"-{deleted_days_ago} days"
    conn.execute(
        """INSERT INTO managed_channels
           (id, event_id, event_provider, tvg_id, channel_name, channel_number,
            dispatcharr_channel_id, deleted_at)
           VALUES (?, ?, 'espn', ?, ?, '5001', ?,
                   CASE WHEN ? IS NULL THEN NULL ELSE datetime('now', ?) END)""",
        (
            channel_id,
            str(channel_id),
            f"tvg-{channel_id}",
            f"Channel {channel_id}",
            channel_id,
            deleted,
            deleted,
        ),
    )
    for n in range(streams):
        conn.execute(
            "INSERT INTO managed_channel_streams (managed_channel_id, dispatcharr_stream_id, "
            "stream_name, priority) VALUES (?, ?, 'S', ?)",
            (channel_id, channel_id * 100 + n, n),
        )
    conn.execute(
        "INSERT INTO managed_channel_history (managed_channel_id, change_type) "
        "VALUES (?, 'created')",
        (channel_id,),
    )
    conn.commit()


def _ids(conn, table="managed_channels", column="id"):
    return sorted({row[0] for row in conn.execute(f"SELECT {column} FROM {table}")})


def test_only_channels_deleted_longer_ago_than_the_window_go(db_conn):
    _channel(db_conn, 1)  # exists
    _channel(db_conn, 2, deleted_days_ago=10)
    _channel(db_conn, 3, deleted_days_ago=89)
    _channel(db_conn, 4, deleted_days_ago=91)
    _channel(db_conn, 5, deleted_days_ago=400)

    assert purge_deleted_channels(db_conn, 90) == 2

    assert _ids(db_conn) == [1, 2, 3]


def test_the_stream_and_history_rows_go_with_the_channel(db_conn):
    _channel(db_conn, 1)
    _channel(db_conn, 2, deleted_days_ago=200, streams=6)

    purge_deleted_channels(db_conn, 90)

    assert _ids(db_conn, "managed_channel_streams", "managed_channel_id") == [1]
    assert _ids(db_conn, "managed_channel_history", "managed_channel_id") == [1]


def test_a_channel_that_exists_is_never_removed_whatever_its_age(db_conn):
    _channel(db_conn, 1)
    db_conn.execute("UPDATE managed_channels SET created_at = datetime('now', '-900 days')")
    db_conn.commit()

    assert purge_deleted_channels(db_conn, 1) == 0
    assert _ids(db_conn) == [1]


def test_a_window_of_zero_still_keeps_today(db_conn):
    """Recently Deleted on the Channels page reads these rows."""
    _channel(db_conn, 1, deleted_days_ago=0)
    assert purge_deleted_channels(db_conn, 0) == 0


def test_a_backlog_is_worked_through_in_batches(db_conn, monkeypatch):
    monkeypatch.setattr(history, "_PURGE_CHANNEL_BATCH", 3)
    for channel_id in range(1, 9):
        _channel(db_conn, channel_id, deleted_days_ago=200, streams=1)
    _channel(db_conn, 50)

    assert purge_deleted_channels(db_conn, 90) == 8
    assert _ids(db_conn) == [50]
    assert purge_deleted_channels(db_conn, 90) == 0


def test_the_run_purges_at_the_history_retention(db_factory, db_conn):
    _channel(db_conn, 1)
    _channel(db_conn, 2, deleted_days_ago=40)
    _channel(db_conn, 3, deleted_days_ago=200)

    results = run_cleanup_tasks(db_factory, None, lambda *a, **k: None)

    assert results["history"]["channels_purged"] == 1
    assert _ids(db_conn) == [1, 2]

    db_conn.execute("UPDATE settings SET channel_history_retention_days = 30 WHERE id = 1")
    db_conn.commit()
    results = run_cleanup_tasks(db_factory, None, lambda *a, **k: None)
    assert results["history"]["channels_purged"] == 1
    assert _ids(db_conn) == [1]
