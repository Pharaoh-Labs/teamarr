"""Keyword channel ordering enforcement.

Ensures main channel (no exception_keyword) has lower channel number
than keyword channels (Spanish, French, etc.) for the same event.

When to use:
- After channel creation, numbers may be assigned in wrong order
- Main channel should always come before its sub-channels in EPG guides
"""

import logging
import threading
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class OrderingResult:
    """Result of keyword ordering enforcement."""

    reordered: list[dict] = field(default_factory=list)
    already_correct: int = 0
    errors: list[dict] = field(default_factory=list)

    @property
    def reordered_count(self) -> int:
        return len(self.reordered)

    def to_dict(self) -> dict:
        return {
            "reordered": self.reordered,
            "already_correct": self.already_correct,
            "errors": self.errors,
            "summary": {
                "reordered": self.reordered_count,
                "correct": self.already_correct,
                "errors": len(self.errors),
            },
        }


class KeywordOrderingEnforcer:
    """Enforces channel ordering: main before keyword channels.

    For each event with multiple channels (main + keyword variants),
    ensures the main channel (no exception_keyword) has a lower
    channel number than keyword channels.

    This is important for EPG guide ordering - users expect to see
    the main English feed before Spanish/French variants.
    """

    def __init__(
        self,
        db_factory: Any,
        channel_manager: Any = None,
    ):
        """Initialize the enforcer.

        Args:
            db_factory: Factory returning database connection
            channel_manager: Optional ChannelManager for Dispatcharr sync
        """
        self._db_factory = db_factory
        self._channel_manager = channel_manager
        self._dispatcharr_lock = threading.Lock()

    def enforce(self) -> OrderingResult:
        """Run keyword ordering enforcement.

        Finds events where keyword channel has lower number than main,
        and swaps their channel numbers.

        Returns:
            OrderingResult with reorder details
        """
        from teamarr.database.channels import (
            log_channel_history,
            update_managed_channel,
        )

        result = OrderingResult()

        try:
            with self._db_factory() as conn:
                # Find channel pairs needing reorder
                pairs = self._get_channels_needing_reorder(conn)

                # A channel takes part in at most ONE swap per pass. The pairs
                # are read once, so a second swap that reuses a channel would
                # work from numbers that are already stale and could put two
                # channels on one number. Lowest keyword first; a skipped pair
                # is re-detected and finished by the next run.
                pairs.sort(
                    key=lambda p: (p["main_channel"]["id"], p["keyword_channel"]["channel_number"])
                )
                used_ids: set[int] = set()

                for pair in pairs:
                    main_channel = pair["main_channel"]
                    keyword_channel = pair["keyword_channel"]

                    if main_channel["id"] in used_ids or keyword_channel["id"] in used_ids:
                        logger.debug(
                            "[ORDERING] Channel %s or %s already swapped this pass; "
                            "leaving the pair for the next run",
                            main_channel["id"],
                            keyword_channel["id"],
                        )
                        continue
                    used_ids.add(main_channel["id"])
                    used_ids.add(keyword_channel["id"])

                    main_number = main_channel["channel_number"]
                    keyword_number = keyword_channel["channel_number"]

                    try:
                        # Swap in Dispatcharr. Closed-loop contract (mirrors
                        # lifecycle's _safe_update_channel): BOTH updates must
                        # be confirmed before the swap is persisted locally.
                        # On failure the DB is left unchanged so the next run
                        # re-detects the wrong order and retries — persisting
                        # a swap Dispatcharr rejected would make the DB agree
                        # with itself and hide the drift from reconciliation.
                        if self._channel_manager:
                            with self._dispatcharr_lock:
                                # Set main to keyword's (lower) number
                                main_ok = self._channel_manager.update_channel(
                                    main_channel["dispatcharr_channel_id"],
                                    {"channel_number": keyword_number},
                                )
                                # Set keyword to main's (higher) number
                                keyword_ok = self._channel_manager.update_channel(
                                    keyword_channel["dispatcharr_channel_id"],
                                    {"channel_number": main_number},
                                )
                            if not (main_ok.success and keyword_ok.success):
                                logger.warning(
                                    "[ORDERING] Dispatcharr rejected the number swap for "
                                    "channel %s <-> %s (main_ok=%s keyword_ok=%s); leaving the "
                                    "DB unchanged so the next run retries",
                                    main_channel["dispatcharr_channel_id"],
                                    keyword_channel["dispatcharr_channel_id"],
                                    main_ok.success,
                                    keyword_ok.success,
                                )
                                result.errors.append(
                                    {
                                        "channel_id": main_channel["dispatcharr_channel_id"],
                                        "error": "Dispatcharr rejected the channel-number swap",
                                    }
                                )
                                continue

                        # Swap in database
                        update_managed_channel(
                            conn,
                            main_channel["id"],
                            {"channel_number": keyword_number},
                        )
                        update_managed_channel(
                            conn,
                            keyword_channel["id"],
                            {"channel_number": main_number},
                        )

                        # Log history
                        log_channel_history(
                            conn=conn,
                            managed_channel_id=main_channel["id"],
                            change_type="number_swapped",
                            change_source="keyword_ordering",
                            field_name="channel_number",
                            old_value=str(main_number),
                            new_value=str(keyword_number),
                            notes="Swapped with keyword channel for main-first ordering",
                        )
                        log_channel_history(
                            conn=conn,
                            managed_channel_id=keyword_channel["id"],
                            change_type="number_swapped",
                            change_source="keyword_ordering",
                            field_name="channel_number",
                            old_value=str(keyword_number),
                            new_value=str(main_number),
                            notes="Swapped with main channel for main-first ordering",
                        )

                        result.reordered.append(
                            {
                                "event_id": main_channel["event_id"],
                                "main_channel": main_channel["channel_name"],
                                "keyword_channel": keyword_channel["channel_name"],
                                "keyword": keyword_channel["exception_keyword"],
                                "old_main_number": main_number,
                                "new_main_number": keyword_number,
                            }
                        )

                        logger.info(
                            "[ORDERING] Swapped main #%d <-> keyword '%s' #%d (event=%s)",
                            keyword_number,
                            keyword_channel["exception_keyword"],
                            main_number,
                            main_channel["event_id"],
                        )

                    except Exception as e:
                        logger.warning("[ORDERING] Failed to reorder: %s", e)
                        result.errors.append(
                            {
                                "event_id": main_channel["event_id"],
                                "error": str(e),
                            }
                        )

                conn.commit()

        except Exception as e:
            logger.exception("[ORDERING_ERROR] %s", e)
            result.errors.append({"error": str(e)})

        if result.reordered_count > 0:
            logger.info("[ORDERING] Reordered %d channel pair(s)", result.reordered_count)

        return result

    def _get_channels_needing_reorder(self, conn) -> list[dict]:
        """Find events where keyword channel has lower number than main.

        Returns list of dicts with 'main_channel' and 'keyword_channel'.
        """
        # Find pairs: main (no keyword) vs keyword, where keyword number < main number
        cursor = conn.execute(
            """
            SELECT
                m.id as main_id,
                m.channel_number as main_number,
                m.dispatcharr_channel_id as main_dispatcharr_id,
                m.channel_name as main_name,
                m.event_id,
                k.id as keyword_id,
                k.channel_number as keyword_number,
                k.dispatcharr_channel_id as keyword_dispatcharr_id,
                k.channel_name as keyword_name,
                k.exception_keyword
            FROM managed_channels m
            JOIN managed_channels k ON m.event_id = k.event_id
                                   AND m.event_epg_group_id = k.event_epg_group_id
            WHERE m.deleted_at IS NULL
              AND k.deleted_at IS NULL
              AND m.plugin_id IS NULL
              AND k.plugin_id IS NULL
              AND (m.exception_keyword IS NULL OR m.exception_keyword = '')
              AND k.exception_keyword IS NOT NULL
              AND k.exception_keyword != ''
              AND CAST(k.channel_number AS INTEGER) < CAST(m.channel_number AS INTEGER)
              -- A sub-channel (5012.1, #1290) is numbered from its main channel
              -- by the numbering pass and has no whole number to swap.
              AND k.channel_number NOT LIKE '%.%'
              AND m.channel_number NOT LIKE '%.%'
            """
        )

        results = []
        for row in cursor.fetchall():
            results.append(
                {
                    "main_channel": {
                        "id": row["main_id"],
                        "channel_number": int(row["main_number"]),
                        "dispatcharr_channel_id": row["main_dispatcharr_id"],
                        "channel_name": row["main_name"],
                        "event_id": row["event_id"],
                    },
                    "keyword_channel": {
                        "id": row["keyword_id"],
                        "channel_number": int(row["keyword_number"]),
                        "dispatcharr_channel_id": row["keyword_dispatcharr_id"],
                        "channel_name": row["keyword_name"],
                        "exception_keyword": row["exception_keyword"],
                    },
                }
            )

        return results
