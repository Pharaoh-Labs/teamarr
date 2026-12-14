"""Actionable generation notices from stored outcomes and current source state."""

from collections import defaultdict
from datetime import datetime
from sqlite3 import Connection

from teamarr.consumers.source_lifecycle.policy import load_policy
from teamarr.database.groups import get_generation_attention_sources
from teamarr.database.stats import get_recent_runs
from teamarr.utilities.tz import parse_db_timestamp

# Bound Dashboard polling to the same history window the user can inspect.
HISTORY_LIMIT = 10
Observation = tuple[bool, datetime | None]


def _repeated_failure(observations: list[Observation]) -> bool:
    return len(observations) >= 2 and not observations[0][0] and not observations[1][0]


def _last_success(observations: list[Observation]) -> datetime | None:
    return next((finished_at for ok, finished_at in observations if ok), None)


def get_generation_attention(conn: Connection) -> list[dict]:
    """Return one notice per affected source or repeatedly failing sports provider."""
    guides: dict[int, list[Observation]] = defaultdict(list)
    providers: dict[str, list[Observation]] = defaultdict(list)
    for run in get_recent_runs(conn, HISTORY_LIMIT, run_type="full_epg", status="completed"):
        finished_at = run.completed_at or run.started_at
        for group in run.extra_metrics.get("groups") or ():
            ok = group.get("guide_read_ok")
            if isinstance(ok, bool):
                guides[group["id"]].append((ok, finished_at))

        failed = {
            key.split(":", 1)[0]
            for key, count in (run.extra_metrics.get("provider_call_failures") or {}).items()
            if count
        }
        succeeded = {
            key.split(":", 1)[0]
            for key, count in (run.extra_metrics.get("provider_calls") or {}).items()
            if count
        }
        for provider in failed | succeeded:
            providers[provider].append((provider not in failed, finished_at))

    policy = load_policy(conn)
    notices = []
    for source in get_generation_attention_sources(conn):
        source_id = source["id"]
        if source["source_missing"]:
            seen = parse_db_timestamp(source["source_last_seen"])
            deadline = None
            if not source["managed"] and not source["is_channel_source"]:
                deadline = policy.missing_removal_deadline(seen)
            notices.append(
                {
                    "kind": "source_missing",
                    "source_id": source_id,
                    "name": source["name"],
                    "last_success_at": seen,
                    "removal_at": deadline,
                }
            )
        elif source["epg_match_enabled"] and _repeated_failure(guides[source_id]):
            notices.append(
                {
                    "kind": "guide_failed",
                    "source_id": source_id,
                    "name": source["name"],
                    "last_success_at": _last_success(guides[source_id]),
                }
            )

    for provider, observations in sorted(providers.items()):
        if _repeated_failure(observations):
            notices.append(
                {
                    "kind": "provider_failed",
                    "name": provider,
                    "last_success_at": _last_success(observations),
                }
            )
    return notices
