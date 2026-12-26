"""Silo server client for Live TV lineup and guide refresh (#1396).

Silo (https://github.com/Silo-Server/silo-server) reads a playlist and an
XMLTV guide on its own schedule: six hours by default and never more often
than every 15 minutes, so a channel Teamarr has just created can be missing
for a long time and an ended one can stay. Two calls after a generation fix
that, and they must run in this order because Silo maps guide entries onto
the channels it already has:

* ``POST /api/v2/admin/tv/sources/{source_id}/refresh`` reads the playlist.
* ``POST /api/v2/admin/tv/guide-sources/{guide_source_id}/refresh`` reads
  the guide.

Each answers ``202`` with a job and Silo returns the running job when one is
already queued for that source. ``GET /api/v2/admin/tv/jobs/{job_id}`` is
polled until ``terminal`` is true; Silo's own contract says to stop on that
field and not on a list of states.

A job can end ``succeeded`` and carry ``held``: Silo refuses to apply a read
that drops most of a lineup or guide at once, and nothing was applied. That
is reported as a failed refresh, because the server still shows the old
channels. A key limited to ``admin:tv:refresh`` cannot force it; the source's
``changes_heavily`` setting in Silo is what lets a large change through.

Auth is ``Authorization: Bearer <api key>``. The refresh scope admits only
the two refreshes and the job read, so ``test_connection`` reads the sources
when the key allows it and otherwise settles for proving the key is accepted.

Written from silo-server ``main`` as of 2026-12-26 (``internal/apiv2/
tv_admin_live.go``, ``docs/api-keys-api.md``).
"""

import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

API_PREFIX = "/api/v2/admin/tv"
# Silo sends Retry-After: 2 on a job that has not ended.
JOB_POLL_SECONDS = 2.0
# A job id no server issues: reading it tells whether the key is accepted.
_PROBE_JOB_ID = "teamarr-connection-test"

_HELD_REASONS = {
    "shrank": "it lists far fewer entries than before",
    "rekeyed": "every channel changed identity",
    "expired": "the guide has no current or upcoming programmes",
}

_HTTP_PROBLEMS = {
    401: "Silo rejected the API key",
    403: "the API key is not allowed to do this (it needs the admin:tv:refresh scope)",
    501: "this Silo server has no Live TV sources",
}


def _http_problem(status: int) -> str:
    return _HTTP_PROBLEMS.get(status, f"HTTP {status}")


def held_message(what: str, held: dict) -> str:
    """Say what Silo held back, in the terms its job reports."""
    code = str(held.get("code") or "")
    reason = _HELD_REASONS.get(code, code or "the change was too large")
    counts = ""
    if held.get("from") is not None and held.get("to") is not None:
        counts = f" ({held['from']} → {held['to']} channels)"
    return (
        f"Silo held the {what} refresh and applied nothing: {reason}{counts}. "
        "Turn on the source's changes_heavily setting in Silo, or apply it there."
    )


class SiloClient:
    """Client for Silo's Live TV admin refresh endpoints."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        source_id: str = "",
        guide_source_id: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = (api_key or "").strip()
        self.source_id = (source_id or "").strip()
        self.guide_source_id = (guide_source_id or "").strip()
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}

    def _url(self, path: str) -> str:
        return f"{self.base_url}{API_PREFIX}{path}"

    def _request(self, method: str, path: str) -> httpx.Response:
        return httpx.request(method, self._url(path), headers=self._headers(), timeout=self.timeout)

    # ------------------------------------------------------------------
    # Refresh
    # ------------------------------------------------------------------

    def refresh_source(self, **wait: Any) -> dict:
        """Read the playlist source again and wait for the job to end."""
        return self._refresh("lineup", f"/sources/{quote(self.source_id, safe='')}/refresh", **wait)

    def refresh_guide(self, **wait: Any) -> dict:
        """Read the guide source again and wait for the job to end."""
        return self._refresh(
            "guide", f"/guide-sources/{quote(self.guide_source_id, safe='')}/refresh", **wait
        )

    def _refresh(
        self,
        what: str,
        path: str,
        timeout: float = 300.0,
        cancellation_check: Callable[[], bool] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> dict:
        started = time.monotonic()

        def done(success: bool, **extra: Any) -> dict:
            return {
                "success": success,
                "duration": round(time.monotonic() - started, 2),
                **extra,
            }

        try:
            resp = self._request("POST", path)
            if resp.status_code == 404:
                return done(False, message=f"Silo has no {what} source with that ID")
            if resp.status_code >= 400:
                return done(False, message=f"{what} refresh: {_http_problem(resp.status_code)}")
            job = resp.json()
            deadline = started + timeout
            while not job.get("terminal"):
                if cancellation_check and cancellation_check():
                    return done(False, message=f"{what} refresh cancelled")
                if time.monotonic() >= deadline:
                    return done(
                        False,
                        message=f"Silo's {what} refresh did not finish in {timeout:.0f}s",
                    )
                sleep(JOB_POLL_SECONDS)
                poll = self._request("GET", f"/jobs/{quote(str(job.get('id', '')), safe='')}")
                if poll.status_code >= 400:
                    return done(
                        False, message=f"{what} refresh job: {_http_problem(poll.status_code)}"
                    )
                job = poll.json()
        except (httpx.HTTPError, ValueError) as e:
            return done(False, message=f"{what} refresh: {e}")

        if job.get("held"):
            return done(False, held=True, message=held_message(what, job["held"]))
        if job.get("state") != "succeeded":
            failure = job.get("failure") or job.get("state") or "unknown"
            return done(False, message=f"Silo's {what} refresh failed: {failure}")
        return done(True, outcome=job.get("refresh") or job.get("publish") or {})

    # ------------------------------------------------------------------
    # Connection test
    # ------------------------------------------------------------------

    def _read_name(self, path: str) -> tuple[int, str | None]:
        resp = self._request("GET", path)
        if resp.status_code != 200:
            return resp.status_code, None
        try:
            return 200, str(resp.json().get("name") or "")
        except ValueError:
            return 200, ""

    def test_connection(self) -> dict:
        """Check the URL, the key and, when the key may read them, the two IDs.

        Nothing is refreshed. A key limited to ``admin:tv:refresh`` cannot
        read a source, so for it the IDs stay unchecked (``ids_checked``
        False) and only the key itself is proven, by reading a job that does
        not exist: ``404`` means the key was accepted.
        """
        if not self.base_url:
            return {"success": False, "error": "No Silo URL configured"}
        if not self.api_key:
            return {"success": False, "error": "No Silo API key configured"}
        try:
            names: dict[str, str | None] = {}
            for field, label, path, value in (
                ("source_name", "live source", "/sources/", self.source_id),
                ("guide_source_name", "guide source", "/guide-sources/", self.guide_source_id),
            ):
                if not value:
                    continue
                status, name = self._read_name(path + quote(value, safe=""))
                if status == 403:
                    return self._probe_key()
                if status == 404:
                    return {"success": False, "error": f"Silo has no {label} with ID {value}"}
                if status != 200:
                    return {"success": False, "error": _http_problem(status)}
                names[field] = name
            if not names:
                return self._probe_key()
            return {"success": True, "ids_checked": True, **names}
        except httpx.HTTPError as e:
            return {"success": False, "error": str(e)}

    def _probe_key(self) -> dict:
        status = self._request("GET", f"/jobs/{_PROBE_JOB_ID}").status_code
        if status in (200, 404, 422):
            return {"success": True, "ids_checked": False}
        return {"success": False, "error": _http_problem(status)}
