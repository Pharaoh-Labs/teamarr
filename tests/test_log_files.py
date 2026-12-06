"""Log files: compressed rotation, the INFO file and run/source fields (#1344)."""

import gzip
import logging
from concurrent.futures import ThreadPoolExecutor

import pytest

from teamarr.consumers.matching.classifier import classify_stream
from teamarr.dispatcharr.managers.m3u import M3UManager
from teamarr.services.stream_filter import StreamFilter, StreamFilterConfig
from teamarr.utilities import logging as tlog
from teamarr.utilities.logging import (
    CompressedRotatingFileHandler,
    ContextFormatter,
    JSONFormatter,
    carry_log_context,
    log_context,
)

FMT = "%(levelname)s | %(ctx)s%(message)s"


def _record(message="hello", level=logging.INFO):
    return logging.LogRecord("t", level, __file__, 1, message, None, None)


def test_rotated_files_are_gzipped_and_shifted(tmp_path):
    path = tmp_path / "teamarr.log"
    handler = CompressedRotatingFileHandler(path, maxBytes=200, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    try:
        for n in range(12):
            handler.emit(_record(f"line {n:02d} " + "x" * 60))
    finally:
        handler.close()

    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["teamarr.log", "teamarr.log.1.gz", "teamarr.log.2.gz"]
    kept = (
        gzip.decompress((tmp_path / "teamarr.log.2.gz").read_bytes()).decode()
        + gzip.decompress((tmp_path / "teamarr.log.1.gz").read_bytes()).decode()
        + path.read_text()
    )
    # The newest lines survive in order, nothing is written twice.
    lines = kept.splitlines()
    assert lines == sorted(set(lines))
    assert lines[-1].startswith("line 11")


def test_a_rotation_that_cannot_compress_drops_the_text_and_keeps_logging(tmp_path, monkeypatch):
    path = tmp_path / "teamarr.log"
    handler = CompressedRotatingFileHandler(path, maxBytes=100, backupCount=2, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))

    def full_disk(*args, **kwargs):
        raise OSError("no space left on device")

    monkeypatch.setattr(tlog.gzip, "open", full_disk)
    try:
        for n in range(6):
            handler.emit(_record(f"line {n} " + "x" * 60))
    finally:
        handler.close()

    assert [p.name for p in tmp_path.iterdir()] == ["teamarr.log"]
    assert path.stat().st_size < 200


def test_plain_backups_from_an_older_build_are_compressed(tmp_path):
    (tmp_path / "teamarr.log").write_text("live\n")
    (tmp_path / "teamarr.log.1").write_text("old one\n")
    (tmp_path / "teamarr.log.2").write_text("old two\n")
    (tmp_path / "teamarr.log.2.gz").write_bytes(gzip.compress(b"already packed\n"))
    (tmp_path / "teamarr.log.bak").write_text("not ours\n")

    tlog._compress_plain_backups(tmp_path, "teamarr.log")

    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "teamarr.log",
        "teamarr.log.1.gz",
        "teamarr.log.2.gz",
        "teamarr.log.bak",
    ]
    assert gzip.decompress((tmp_path / "teamarr.log.1.gz").read_bytes()) == b"old one\n"
    # A packed file of the same number is the newer build's and is kept.
    assert gzip.decompress((tmp_path / "teamarr.log.2.gz").read_bytes()) == b"already packed\n"


def test_setup_writes_info_and_above_to_its_own_file(tmp_path, monkeypatch):
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    monkeypatch.setattr(tlog, "_configured", False)
    monkeypatch.setattr(tlog, "_console_handler", None)
    try:
        tlog.setup_logging(log_dir=tmp_path)
        log = logging.getLogger("teamarr.test_log_files")
        with log_context(run=7):
            log.debug("per-stream detail")
            log.info("source summary")
        for handler in root.handlers:
            handler.flush()
        main = (tmp_path / "teamarr.log").read_text()
        info = (tmp_path / "teamarr_info.log").read_text()
    finally:
        for handler in root.handlers:
            handler.close()
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])

    assert "[run=7] per-stream detail" in main and "[run=7] source summary" in main
    assert "[run=7] source summary" in info
    assert "per-stream detail" not in info
    assert "DEBUG" not in info


def test_fields_nest_and_end_with_their_block():
    formatter = ContextFormatter(FMT)
    assert formatter.format(_record()) == "INFO | hello"
    with log_context(run=7):
        assert formatter.format(_record()) == "INFO | [run=7] hello"
        with log_context(src=42, stream=None):
            assert formatter.format(_record()) == "INFO | [run=7 src=42] hello"
        assert formatter.format(_record()) == "INFO | [run=7] hello"
    assert formatter.format(_record()) == "INFO | hello"


def test_json_lines_carry_the_fields():
    import json

    with log_context(run=7, src=42):
        assert json.loads(JSONFormatter().format(_record()))["context"] == {"run": 7, "src": 42}
    assert "context" not in json.loads(JSONFormatter().format(_record()))


def test_a_pool_thread_writes_with_the_callers_fields():
    formatter = ContextFormatter(FMT)

    def work(_):
        return formatter.format(_record())

    with log_context(run=7, src=42):
        with ThreadPoolExecutor(max_workers=2) as pool:
            bare = list(pool.map(work, range(3)))
            carried = list(pool.map(carry_log_context(work), range(3)))
            # The worker is left clean for whatever it runs next.
            after = list(pool.map(work, range(3)))

    assert set(bare) == {"INFO | hello"}
    assert set(carried) == {"INFO | [run=7 src=42] hello"}
    assert set(after) == {"INFO | hello"}


def test_one_line_per_classified_stream_with_its_id_and_date(caplog):
    with caplog.at_level(logging.DEBUG, logger="teamarr.consumers.matching"):
        classify_stream("NBA 01: Suns vs. Rockets @ 6 Dec 03:28 PM ET", stream_id=5219936)

    lines = [
        r.getMessage() for r in caplog.records if r.name.endswith(("classifier", "normalizer"))
    ]
    summary = [line for line in lines if line.startswith("[CLASSIFY] id=")]
    assert len(summary) == 1
    assert "id=5219936 'NBA 01: Suns vs. Rockets" in summary[0]
    assert "time=15:28:00" in summary[0] and "tz=America/New_York" in summary[0]
    # The text the normalizer left, with what it took as a date masked out.
    assert "norm='NBA 01: Suns vs. Rockets @ DATE_MASK TIME_MASK'" in summary[0]
    assert "prefix=None" in summary[0]
    assert not [line for line in lines if "[NORMALIZE]" in line]


def test_stale_streams_are_one_line_with_every_id(caplog):
    streams = [{"id": n, "name": f"Team A vs Team B {n}", "is_stale": n != 3} for n in range(1, 6)]
    with caplog.at_level(logging.DEBUG, logger="teamarr.services.stream_filter"):
        result = StreamFilter(StreamFilterConfig()).filter(streams)

    stale = [r.getMessage() for r in caplog.records if "stale" in r.getMessage()]
    assert stale == ["[FILTER] Skipped 4 stale stream(s), ids: 1 2 4 5"]
    assert result.filtered_stale == 4
    assert {sid for sid, why in result.rejected.items() if why == "stale"} == {1, 2, 4, 5}


@pytest.fixture
def m3u():
    manager = M3UManager(client=None)
    manager.get_group_name = lambda group_id: {5: "Sports"}.get(group_id)
    return manager


def test_a_missing_group_is_a_warning_once_then_debug(m3u, caplog):
    with caplog.at_level(logging.DEBUG, logger="teamarr.dispatcharr.managers.m3u"):
        for _ in range(3):
            assert m3u.list_streams(group_id=4540) == []
        assert m3u.list_streams(group_id=976) == []

    levels = [
        (r.levelname, r.args[0]) for r in caplog.records if "no longer exists" in r.getMessage()
    ]
    assert levels == [
        ("WARNING", 4540),
        ("DEBUG", 4540),
        ("DEBUG", 4540),
        ("WARNING", 976),
    ]
