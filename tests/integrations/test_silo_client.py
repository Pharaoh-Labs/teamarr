"""SiloClient: lineup and guide refresh jobs, held refreshes, connection test (#1396).

The shapes are Silo's own (silo-server main, 2026-12-26): a refresh answers
202 with a job, the job is polled until ``terminal``, and a job can end
``succeeded`` while carrying ``held`` — nothing was applied.
"""

import httpx
import pytest

from teamarr.silo.client import SiloClient


class FakeSilo:
    """Answers httpx.request from a queue per (method, path)."""

    def __init__(self, monkeypatch):
        self.calls: list[tuple[str, str, dict]] = []
        self.answers: dict[tuple[str, str], list] = {}
        monkeypatch.setattr(httpx, "request", self._request)

    def on(self, method, path, *answers):
        self.answers[(method, path)] = list(answers)

    def _request(self, method, url, headers=None, timeout=None):
        path = url.split("/api/v2/admin/tv", 1)[1]
        self.calls.append((method, path, headers or {}))
        queue = self.answers.get((method, path))
        if not queue:
            raise AssertionError(f"unexpected call {method} {path}")
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body, request=httpx.Request(method, url))


def job(state="succeeded", terminal=True, **extra):
    return {"id": "job-1", "state": state, "terminal": terminal, **extra}


@pytest.fixture
def silo(monkeypatch):
    return FakeSilo(monkeypatch)


def client(**kw):
    kw.setdefault("source_id", "src-1")
    kw.setdefault("guide_source_id", "gd-1")
    return SiloClient(base_url="http://silo:8096/", api_key=" sa_key ", **kw)


def test_refresh_polls_the_job_until_terminal(silo):
    silo.on("POST", "/sources/src-1/refresh", (202, job("queued", terminal=False)))
    silo.on(
        "GET",
        "/jobs/job-1",
        (200, job("running", terminal=False)),
        (200, job(refresh={"added": 3, "absent": 1})),
    )
    slept = []

    result = client().refresh_source(sleep=slept.append)

    assert result["success"] is True
    assert result["outcome"] == {"added": 3, "absent": 1}
    assert [c[:2] for c in silo.calls] == [
        ("POST", "/sources/src-1/refresh"),
        ("GET", "/jobs/job-1"),
        ("GET", "/jobs/job-1"),
    ]
    assert slept == [2.0, 2.0]
    assert silo.calls[0][2]["Authorization"] == "Bearer sa_key"


def test_a_job_already_terminal_is_not_polled(silo):
    silo.on("POST", "/guide-sources/gd-1/refresh", (202, job(publish={"channels": 40})))

    result = client().refresh_guide(sleep=lambda _s: pytest.fail("slept"))

    assert result["success"] is True
    assert len(silo.calls) == 1


def test_a_held_refresh_is_not_a_success(silo):
    """Silo read the list and applied nothing: its channels are still the old ones."""
    held = {"code": "shrank", "from": 120, "to": 14, "absent": 106, "new": 0}
    silo.on("POST", "/sources/src-1/refresh", (202, job(held=held)))

    result = client().refresh_source()

    assert result["success"] is False
    assert result["held"] is True
    assert "120 → 14" in result["message"]
    assert "changes_heavily" in result["message"]


def test_a_failed_job_reports_silos_failure_code(silo):
    silo.on("POST", "/sources/src-1/refresh", (202, job("failed", failure="unreachable")))

    result = client().refresh_source()

    assert result["success"] is False
    assert "unreachable" in result["message"]


@pytest.mark.parametrize(
    "status, text",
    [(401, "rejected the API key"), (403, "admin:tv:refresh"), (501, "no Live TV"), (404, "no")],
)
def test_a_refused_refresh_says_why(silo, status, text):
    silo.on("POST", "/sources/src-1/refresh", (status, {}))

    result = client().refresh_source()

    assert result["success"] is False
    assert text in result["message"]


def test_a_job_that_never_ends_times_out(silo):
    silo.on("POST", "/sources/src-1/refresh", (202, job("queued", terminal=False)))
    silo.on("GET", "/jobs/job-1", (200, job("running", terminal=False)))

    result = client().refresh_source(timeout=0, sleep=lambda _s: None)

    assert result["success"] is False
    assert "did not finish" in result["message"]


def test_cancellation_stops_the_wait(silo):
    silo.on("POST", "/sources/src-1/refresh", (202, job("queued", terminal=False)))

    result = client().refresh_source(cancellation_check=lambda: True)

    assert result["success"] is False
    assert "cancelled" in result["message"]


def test_an_unreachable_server_is_a_failure_not_an_exception(silo):
    silo.on("POST", "/sources/src-1/refresh", httpx.ConnectError("refused"))

    result = client().refresh_source()

    assert result["success"] is False
    assert "refused" in result["message"]


# ---------------------------------------------------------------------------
# Connection test: nothing is refreshed
# ---------------------------------------------------------------------------


def test_connection_reads_both_sources_with_a_full_key(silo):
    silo.on("GET", "/sources/src-1", (200, {"id": "src-1", "name": "Dispatcharr"}))
    silo.on("GET", "/guide-sources/gd-1", (200, {"id": "gd-1", "name": "Teamarr guide"}))

    result = client().test_connection()

    assert result == {
        "success": True,
        "ids_checked": True,
        "source_name": "Dispatcharr",
        "guide_source_name": "Teamarr guide",
    }
    assert all(method == "GET" for method, _p, _h in silo.calls)


def test_connection_with_a_refresh_only_key_proves_the_key_alone(silo):
    """admin:tv:refresh cannot read a source; a missing job read as 404 means accepted."""
    silo.on("GET", "/sources/src-1", (403, {}))
    silo.on("GET", "/jobs/teamarr-connection-test", (404, {}))

    result = client().test_connection()

    assert result == {"success": True, "ids_checked": False}
    assert all(method == "GET" for method, _p, _h in silo.calls)


def test_connection_names_an_unknown_source(silo):
    silo.on("GET", "/sources/src-1", (404, {}))

    result = client().test_connection()

    assert result["success"] is False
    assert "src-1" in result["error"]


def test_connection_rejects_a_bad_key(silo):
    silo.on("GET", "/sources/src-1", (401, {}))

    assert "rejected the API key" in client().test_connection()["error"]


def test_connection_without_ids_probes_the_key(silo):
    silo.on("GET", "/jobs/teamarr-connection-test", (401, {}))

    result = client(source_id="", guide_source_id="").test_connection()

    assert result["success"] is False


def test_connection_needs_a_url_and_a_key():
    assert SiloClient(base_url="", api_key="k").test_connection()["success"] is False
    assert SiloClient(base_url="http://s", api_key="").test_connection()["success"] is False
