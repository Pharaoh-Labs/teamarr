"""Create share-safe diagnostic exports for support requests."""
# ruff: noqa: E501

import io
import json
import os
import re
import sqlite3
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from teamarr.config import BASE_VERSION
from teamarr.database.channels.types import ManagedChannelStream
from teamarr.database.connection import get_connection
from teamarr.database.stats import (
    MATCHING_EVIDENCE_LIMIT,
    get_failed_matches,
    get_matched_streams,
    get_recent_runs,
    media_server_health,
    source_matching_health,
)
from teamarr.services.stream_ordering import GameContext, get_stream_ordering_service
from teamarr.utilities.logging import ERROR_LOG, INFO_LOG, MAIN_LOG, _get_log_dir

SCHEMA_VERSION = 5
RUN_LIMIT = 100
MATCH_DETAIL_LIMIT = 500
CHANNEL_LIMIT = 2_000
LOG_BYTES = 256 * 1024
# The INFO file is the run and source summaries; this much reaches back several
# runs on a large install, where the same bytes of teamarr.log are seconds (#1344).
INFO_LOG_BYTES = 1024 * 1024
REDACTED = "[REDACTED]"

_SECRET_KEY = re.compile(
    r"(?:pass(?:word)?|api[_-]?key|token|authorization|secret|stream[_-]?url)", re.I
)
_URL = re.compile(r"(?:https?|rtmp|rtsp)://[^\s\"'<>]+", re.I)
_TOKEN_VALUE = re.compile(r"(?:sb_(?:publishable|secret)_[\w.-]+|bearer\s+\S+)", re.I)


class SupportBundleService:
    """Build a bounded ZIP without exposing source credentials or account names."""

    def __init__(self, db_path: Path | str | None = None, log_dir: Path | None = None):
        self.db_path = db_path
        self.log_dir = log_dir or _get_log_dir()
        self._account_names: set[str] = set()

    def create(self) -> bytes:
        conn = get_connection(self.db_path)
        try:
            self._account_names = self._account_names_from(conn)
            report, recent_runs, run_details = self._collect(conn)
        finally:
            conn.close()

        guide = self._guide(report)
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("AGENTS.md", guide)
            archive.writestr("support-report.json", self._json(report))
            archive.writestr("recent-runs.json", self._json(recent_runs))
            archive.writestr("recent-run-stream-details.json", self._json(run_details))
            for name, limit in (
                (INFO_LOG, INFO_LOG_BYTES),
                (MAIN_LOG, LOG_BYTES),
                (ERROR_LOG, LOG_BYTES),
            ):
                content = self._log_tail(name, limit)
                if content is not None:
                    archive.writestr(f"logs/{name.replace('.log', '-recent.log')}", content)
        return output.getvalue()

    def _collect(
        self, conn: sqlite3.Connection
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        errors: list[str] = []
        settings = self._singleton(conn, "settings", errors)
        sources = self._rows(conn, "event_epg_groups", errors)
        teams = self._rows(conn, "teams", errors)
        channels = self._channels(conn, errors)
        runs = [run.to_dict() for run in get_recent_runs(conn, limit=RUN_LIMIT)]
        details = self._run_details(conn, runs, errors)
        templates = self._template_inventory(conn, teams, sources, errors)
        report = {
            "schema_version": SCHEMA_VERSION,
            "summary": {
                "captured_at": datetime.now(UTC).isoformat(),
                "teamarr_version": BASE_VERSION,
                "python_version": sys.version.split()[0],
                "platform": sys.platform,
            },
            "signals": self._signals(settings, sources, teams, channels, runs),
            "configuration": {
                "settings": settings,
                "aliases": self._rows(conn, "team_aliases", errors),
                "detection_keywords": self._rows(conn, "detection_keywords", errors),
                "exception_keywords": self._rows(conn, "consolidation_exception_keywords", errors),
                "condition_presets": self._rows(conn, "condition_presets", errors),
                "stream_ordering": self._safe_stream_ordering(conn, errors),
            },
            "templates": templates,
            "sources_and_subscriptions": {
                "sources": sources,
                "sports_subscription": self._singleton(conn, "sports_subscription", errors),
                "league_config": self._rows(conn, "subscription_league_config", errors),
                "leagues": self._rows(conn, "leagues", errors),
                # v3 (#822): the global template assignments. v2 exported the
                # retired per-source table here as "source_template_mappings",
                # which was stale and left the real assignments out.
                "template_assignments": self._rows(conn, "subscription_templates", errors),
            },
            "channels": channels,
            "generation": {"recent_run_count": len(runs), "run_limit": RUN_LIMIT},
            "matching": {
                "detail_limit_per_run": MATCH_DETAIL_LIMIT,
                "persistent_corrections": self._rows(conn, "match_corrections", errors),
                "user_corrected_cache_entries": self._corrected_cache_entries(conn, errors),
            },
            "reconciliation": {"note": "Run reconciliation separately; this bundle is read-only."},
            "environment": {"log_directory_configured": bool(os.getenv("LOG_DIR"))},
            "collection_errors": errors,
        }
        return (
            self._sanitize(report),
            self._sanitize({"runs": runs, "limit": RUN_LIMIT}),
            self._sanitize(details),
        )

    def _corrected_cache_entries(
        self, conn: sqlite3.Connection, errors: list[str]
    ) -> list[dict[str, Any]]:
        try:
            rows = conn.execute(
                "SELECT * FROM stream_match_cache WHERE user_corrected = 1 LIMIT ?",
                (CHANNEL_LIMIT,),
            ).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as exc:
            errors.append(f"Could not collect user-corrected match cache entries: {exc}")
            return []

    def _singleton(
        self, conn: sqlite3.Connection, table: str, errors: list[str]
    ) -> dict[str, Any] | None:
        rows = self._query(conn, table, errors, limit=1)
        return rows[0] if rows else None

    def _rows(
        self, conn: sqlite3.Connection, table: str, errors: list[str]
    ) -> list[dict[str, Any]]:
        return self._query(conn, table, errors)

    def _query(
        self, conn: sqlite3.Connection, table: str, errors: list[str], limit: int = CHANNEL_LIMIT
    ) -> list[dict[str, Any]]:
        try:
            rows = conn.execute(f"SELECT * FROM [{table}] LIMIT ?", (limit,)).fetchall()
            return [dict(row) for row in rows]
        except sqlite3.Error as exc:
            errors.append(f"Could not collect {table}: {exc}")
            return []

    def _account_names_from(self, conn: sqlite3.Connection) -> set[str]:
        # event_epg_groups.m3u_account_name (a source's configured account) is
        # redacted by key name alone below, since the column never appears on
        # a stream row — but that leaves its value out of this set, so any
        # OTHER string that merely contains the same account name (e.g. a
        # keyword's pinned-stream name snapshot, #893) sails through the
        # generic substring pass unredacted. Every table that carries the
        # account name must feed this set, not just the stream tables.
        try:
            rows = conn.execute(
                """SELECT DISTINCT m3u_account_name FROM managed_channel_streams
                   WHERE m3u_account_name IS NOT NULL
                   UNION SELECT DISTINCT m3u_account_name FROM managed_team_channel_streams
                   WHERE m3u_account_name IS NOT NULL
                   UNION SELECT DISTINCT m3u_account_name FROM event_epg_groups
                   WHERE m3u_account_name IS NOT NULL"""
            ).fetchall()
            return {str(row[0]) for row in rows if row[0]}
        except sqlite3.Error:
            return set()

    def _template_inventory(
        self,
        conn: sqlite3.Connection,
        teams: list[dict[str, Any]],
        sources: list[dict[str, Any]],
        errors: list[str],
    ) -> dict[str, Any]:
        templates = self._query(conn, "templates", errors)
        inventory = [
            {
                key: template.get(key)
                for key in (
                    "id",
                    "name",
                    "template_type",
                    "sport",
                    "league",
                    "created_at",
                    "updated_at",
                )
            }
            for template in templates
        ]
        known_ids = {template["id"] for template in inventory}
        missing = sorted(
            {
                row["template_id"]
                for row in [*teams, *sources]
                if row.get("template_id") is not None and row["template_id"] not in known_ids
            }
        )
        return {
            "inventory": inventory,
            "team_assignments": [
                {
                    "team_id": team.get("id"),
                    "team_name": team.get("team_name"),
                    "template_id": team.get("template_id"),
                }
                for team in teams
            ],
            "source_assignments": [
                {
                    "source_id": source.get("id"),
                    "source_name": source.get("name"),
                    "template_id": source.get("template_id"),
                }
                for source in sources
            ],
            "missing_template_ids": missing,
        }

    def _channels(self, conn: sqlite3.Connection, errors: list[str]) -> dict[str, Any]:
        channels = self._query(conn, "managed_channels", errors)
        stream_rows = self._query(conn, "managed_channel_streams", errors)
        team_channels = self._query(conn, "managed_team_channels", errors)
        team_streams = self._query(conn, "managed_team_channel_streams", errors)
        # v4 (#1289): a team's keyword channels. Label, tvg-id, number and
        # sync state only; the table holds no stream or account data.
        team_keyword_channels = self._query(conn, "managed_team_keyword_channels", errors)
        groups = {
            row["id"]: row.get("name") for row in self._query(conn, "event_epg_groups", errors)
        }
        channel_context = {
            channel["id"]: (
                channel.get("sport"),
                channel.get("league"),
                GameContext.from_channel(channel),
            )
            for channel in channels
            if isinstance(channel.get("id"), int)
        }
        by_channel: dict[int, list[dict[str, Any]]] = {}
        for stream in stream_rows:
            model = ManagedChannelStream.from_row(stream)
            stream.pop("m3u_account_name", None)
            stream.pop("m3u_account_id", None)
            stream["source_group_name"] = groups.get(stream.get("source_group_id"))
            channel_id = stream.get("managed_channel_id")
            if isinstance(channel_id, int):
                sport, league, game = channel_context.get(channel_id, (None, None, None))
                stream["matched_rules"] = self._matched_rules(
                    get_stream_ordering_service(conn, sport, league, context=game),
                    model,
                    stream.get("source_group_name"),
                )
                by_channel.setdefault(channel_id, []).append(stream)

        channel_entries = []
        for channel in channels:
            channel_id = channel.get("id")
            stream_assignments = (
                by_channel.get(channel_id, []) if isinstance(channel_id, int) else []
            )
            channel_entries.append(
                {
                    **channel,
                    "owner_type": "plugin" if channel.get("plugin_id") is not None else "core",
                    "streams": stream_assignments,
                }
            )
        return {
            "total": len(channels),
            "channels": channel_entries,
            "managed_team_channels": team_channels,
            "managed_team_keyword_channels": team_keyword_channels,
            "managed_team_channel_streams": team_streams,
        }

    def _safe_stream_ordering(self, conn: sqlite3.Connection, errors: list[str]) -> Any:
        try:
            service = get_stream_ordering_service(conn)
            return [
                {
                    "type": rule.type,
                    "value": rule.value,
                    "priority": rule.priority,
                    "mode": rule.mode,
                    "points": rule.points,
                }
                for rule in service.rules
            ]
        except Exception as exc:  # Optional diagnostics must not block export.
            errors.append(f"Could not collect stream ordering: {exc}")
            return []

    @staticmethod
    def _matched_rules(
        rules: Any, stream: ManagedChannelStream, group_name: str | None
    ) -> list[dict[str, Any]]:
        try:
            return [
                {
                    "type": evaluation.type,
                    "value": evaluation.value,
                    "band": evaluation.priority,
                    "mode": evaluation.mode,
                    "points": evaluation.points,
                    "is_band_winner": evaluation.is_winner,
                }
                for evaluation in rules.evaluate_rules(stream, group_name)
            ]
        except Exception:
            return []

    def _run_details(
        self, conn: sqlite3.Connection, runs: list[dict[str, Any]], errors: list[str]
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"runs": {}, "limit_per_run": MATCH_DETAIL_LIMIT}
        for run in runs:
            run_id = run.get("id")
            if run_id is None:
                continue
            try:
                result["runs"][str(run_id)] = {
                    "matched": get_matched_streams(conn, run_id=run_id, limit=MATCH_DETAIL_LIMIT),
                    "failed": get_failed_matches(conn, run_id=run_id, limit=MATCH_DETAIL_LIMIT),
                }
            except sqlite3.Error as exc:
                errors.append(f"Could not collect match details for run {run_id}: {exc}")
        return result

    def _signals(
        self,
        settings: dict[str, Any] | None,
        sources: list[dict[str, Any]],
        teams: list[dict[str, Any]],
        channels: dict[str, Any],
        runs: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        signals: list[dict[str, Any]] = []
        if not settings or not settings.get("dispatcharr_enabled"):
            signals.append(
                {
                    "code": "dispatcharr_disabled",
                    "severity": "warning",
                    "message": "Dispatcharr integration is disabled.",
                }
            )
        if not any(source.get("enabled") for source in sources):
            signals.append(
                {
                    "code": "no_enabled_sources",
                    "severity": "critical",
                    "message": "No enabled event sources are configured.",
                }
            )
        unassigned = [
            team.get("team_name")
            for team in teams
            if team.get("active") and not team.get("template_id")
        ]
        if unassigned:
            signals.append(
                {
                    "code": "teams_without_template",
                    "severity": "warning",
                    "message": "Active teams have no template assigned.",
                    "evidence": {"teams": unassigned},
                }
            )
        if runs and runs[0].get("status") in {"failed", "cancelled", "partial"}:
            signals.append(
                {
                    "code": "latest_run_not_completed",
                    "severity": "warning",
                    "message": "The latest generation did not complete.",
                    "evidence": {"run_id": runs[0].get("id"), "status": runs[0].get("status")},
                }
            )
        failing = [s for s in media_server_health(runs) if s["failing"]]
        if failing:
            signals.append(
                {
                    "code": "media_server_refresh_failing",
                    "severity": "warning",
                    "message": "A media server's guide refresh has failed on consecutive runs.",
                    "evidence": {
                        "servers": [
                            {
                                "kind": s["kind"],
                                "server": s["server"],
                                "consecutive_failures": s["consecutive_failures"],
                                "last_error": s["last_error"],
                            }
                            for s in failing
                        ]
                    },
                }
            )
        # Matching outcomes (#657). Every other rule here is about configuration
        # or infrastructure, so a bundle from an install whose sources matched
        # nothing still led with "No automatic signals were found" — which is
        # the first line a triager reads, and it pointed away from a dead
        # source. These two are derived from run data the bundle already ships.
        #
        # Deliberately warning/info rather than critical: on a 447-source
        # install 41 sources legitimately match nothing ("US | News",
        # "USA | Peacock LIVE TV" — generic channel groups with no fixtures to
        # find). The value is a ranked list pointing at the biggest ones, not
        # an alarm, so the evidence is capped and carries a total.
        matching = source_matching_health(runs)
        zero = [s for s in matching if s["zero"]]
        if zero:
            signals.append(
                {
                    "code": "source_matching_zero",
                    "severity": "warning",
                    "message": "Sources matched none of their streams.",
                    "evidence": {
                        "total": len(zero),
                        "sources": zero[:MATCHING_EVIDENCE_LIMIT],
                    },
                }
            )
        degraded = [s for s in matching if s["degraded"]]
        if degraded:
            signals.append(
                {
                    "code": "source_matching_degraded",
                    "severity": "info",
                    "message": "Sources matched under half of their streams.",
                    "evidence": {
                        "total": len(degraded),
                        "sources": degraded[:MATCHING_EVIDENCE_LIMIT],
                    },
                }
            )
        if not channels.get("total"):
            signals.append(
                {
                    "code": "no_managed_channels",
                    "severity": "info",
                    "message": "No managed channels are currently stored.",
                }
            )
        rank = {"critical": 0, "warning": 1, "info": 2}
        return sorted(signals, key=lambda item: (rank[item["severity"]], item["code"]))

    def _sanitize(self, value: Any, key: str | None = None) -> Any:
        if key and (_SECRET_KEY.search(key) or "m3u_account" in key.lower()):
            return REDACTED
        if isinstance(value, sqlite3.Row):
            value = dict(value)
        if isinstance(value, dict):
            return {str(k): self._sanitize(v, str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [self._sanitize(item) for item in value]
        if isinstance(value, (datetime, Path)):
            return str(value)
        if isinstance(value, str):
            # JSON-typed columns (emby_servers, jellyfin_servers, ...) arrive as
            # text, so key-name redaction never saw the api_key/password nested
            # inside them (#686). Parse and recurse so every depth is covered;
            # the redacted structure replaces the string in the report.
            nested = self._parse_json_container(value)
            if nested is not None:
                return self._sanitize(nested)
            sanitized = _TOKEN_VALUE.sub(REDACTED, _URL.sub(REDACTED, value))
            for account_name in self._account_names:
                sanitized = sanitized.replace(account_name, REDACTED)
            return sanitized
        return value

    @staticmethod
    def _parse_json_container(value: str) -> dict[str, Any] | list[Any] | None:
        """Return the parsed dict/list when ``value`` is a JSON container, else None."""
        stripped = value.lstrip()
        if not stripped or stripped[0] not in "{[":
            return None
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, (dict, list)) else None

    def _log_tail(self, filename: str, limit: int) -> str | None:
        path = self.log_dir / filename
        try:
            with path.open("rb") as handle:
                handle.seek(max(0, path.stat().st_size - limit))
                return self._sanitize(handle.read().decode("utf-8", errors="replace"))
        except OSError:
            return None

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, indent=2, sort_keys=False, default=str) + "\n"

    def _guide(self, report: dict[str, Any]) -> str:
        signals = report["signals"]
        lines = [
            "---",
            f"bundle_schema_version: {SCHEMA_VERSION}",
            "report_path: support-report.json",
            "report_format: json",
            "redaction: stream URLs, M3U account names, and credentials are excluded, including inside JSON-typed settings",
            f"captured_at: {report['summary']['captured_at']}",
            "---",
            "",
            "# Support Bundle",
            "",
            "## Read First",
            "Read `support-report.json` first. Use `recent-runs.json` and `recent-run-stream-details.json` for run evidence.",
            "",
            "## Logs",
            "`logs/teamarr_info-recent.log` is INFO and above: one summary per run and per source, the place to see what recent runs did. `logs/teamarr-recent.log` is the end of the full DEBUG log, which on a large install covers only the last seconds of activity. `logs/teamarr_errors-recent.log` is errors only. A line written during a run starts its message with `[run=<id> src=<source id>]`; `run` is the id in `recent-runs.json`. A file is absent when the install has not written it.",
            "",
            "## Signal Summary",
        ]
        if signals:
            lines.extend(
                f"- **{signal['severity']}** `{signal['code']}`: {signal['message']}"
                for signal in signals
            )
        else:
            lines.append("- No automatic signals were found.")
        lines.extend(
            [
                "",
                "## Report Layout",
                "`channels` includes core/plugin-owned event channels (with owner_type, plugin identity and adoption keys), managed-team ownership, managed-team keyword channels (`managed_team_keyword_channels`: one reservation per team and exception keyword, `dispatcharr_channel_id` null while the channel is away), and temporary membership rows (`exception_keyword` null = the team's main channel). `support-report.json` also contains summary, signals, configuration, templates, sources_and_subscriptions, generation, matching, reconciliation, environment, and collection_errors.",
                "",
                "## Collection Limits",
                f"Recent runs: {RUN_LIMIT}; matched/failed stream details per run: {MATCH_DETAIL_LIMIT}; log tail: {INFO_LOG_BYTES} bytes of the INFO log, {LOG_BYTES} bytes of each other file.",
                "",
                "## Privacy and Exclusions",
                "Stream URLs, M3U account names, credentials, tokens, raw template bodies, raw XMLTV, and provider cache payloads are excluded. JSON-typed settings (media-server lists, filters) are parsed and redacted at every depth.",
                "",
                "## Suggested Triage",
                "Review critical signals, collection_errors, recent failed runs and logs, source subscription overrides and template assignments, then managed channels and stream ordering evidence.",
                "",
            ]
        )
        return "\n".join(lines)
