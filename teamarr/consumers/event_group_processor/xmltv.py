"""XMLTV rendering (programmes + filler) and per-group storage."""

import logging
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from sqlite3 import Connection
from typing import TYPE_CHECKING, Any

from teamarr.config import get_user_timezone
from teamarr.consumers.event_epg import EventEPGOptions
from teamarr.consumers.filler.event_filler import (
    EventFillerConfig,
    EventFillerGenerator,
    EventFillerOptions,
    EventFillerResult,
    template_to_event_filler_config,
)
from teamarr.consumers.racing_segments import apply_template_race_duration
from teamarr.database.groups import EventEPGGroup
from teamarr.database.subscription import (
    get_subscription_template_for_event,
    get_subscription_templates,
)
from teamarr.utilities.event_status import event_end_time
from teamarr.utilities.sports import template_duration_override
from teamarr.utilities.xmltv import programmes_to_xmltv

logger = logging.getLogger(__name__)


class XmltvRenderer:
    """Renders XMLTV + filler for matched streams and stores it per group.

    Mixin for EventGroupProcessor — relies on the coordinator's
    ``_service``, ``_epg_generator`` and ``_art_base_url`` attributes.
    """

    if TYPE_CHECKING:
        # Provided by the EventGroupProcessor coordinator / sibling mixins.
        # Declared for type-checkers only — no runtime effect.
        _service: Any
        _epg_generator: Any
        _art_base_url: Any

    def _load_event_template(self, conn: Connection, template_id: int):
        """Load and convert template for event-based EPG.

        Args:
            conn: Database connection
            template_id: Template ID to load

        Returns:
            EventTemplateConfig or None if template not found
        """
        from teamarr.database.templates import get_template, template_to_event_config

        template = get_template(conn, template_id)
        if not template:
            logger.warning("[EVENT_EPG] Template %s not found", template_id)
            return None

        return template_to_event_config(template)

    def _generate_xmltv(
        self,
        matched_streams: list[dict],
        group: EventEPGGroup,
        conn: Connection,
    ) -> tuple[str, int, int, int, int]:
        """Generate XMLTV content from matched streams.

        Args:
            matched_streams: List of matched stream/event dicts
            group: Event group config
            conn: Database connection

        Returns:
            Tuple of (xmltv_content, total_programmes, event_programmes, pregame, postgame)
        """
        if not matched_streams:
            return "", 0, 0, 0, 0

        # Load template options if configured
        # Resolve template from global subscription
        options = EventEPGOptions()
        filler_config: EventFillerConfig | None = None
        template_db = None

        # Get default template from subscription (fallback for all events)
        default_template_id = get_subscription_template_for_event(conn, "", "")

        if default_template_id:
            template_config = self._load_event_template(conn, default_template_id)
            if template_config:
                options.template = template_config

            # Load raw template for filler config (used as fallback)
            from teamarr.database.templates import get_template

            template_db = get_template(conn, default_template_id)
            if template_db and (template_db.pregame_enabled or template_db.postgame_enabled):
                filler_config = template_to_event_filler_config(template_db)

        # Resolve per-event templates based on sport/league specificity
        # This allows different templates for different sports/leagues in multi-sport groups
        template_cache: dict = {}  # {template_id: EventTemplateConfig}
        filler_cache: dict[int, EventFillerConfig | None] = {}  # {template_id: filler_config}

        # Load exception keywords for stream annotation (used by EPG generator)
        from teamarr.database.channels import (
            check_exception_keyword,
            event_identity_text,
            get_exception_keywords,
            get_keywords_for_league,
        )

        exception_keywords = get_exception_keywords(conn)

        # Template-resolution context. DEBUG, not INFO: this is per-group and
        # per-event detail for answering "why did THIS event get THAT template",
        # which is a debugging question. At INFO the two lines below produced
        # 812 of 2,975 INFO lines in one observed run — 62 identical copies of
        # this one, plus one per event below — drowning the per-group summaries
        # a reader actually scans for.
        sub_templates = get_subscription_templates(conn)
        if len(sub_templates) > 1:
            logger.debug(
                "[EVENT_EPG] Multi-template subscription: default=%s, templates=%s",
                default_template_id,
                [(t.template_id, t.sports, t.leagues) for t in sub_templates],
            )

        keywords_by_league = {}
        ignored_by_keyword: set[int] = set()
        for match in matched_streams:
            event = match.get("event")
            if not event:
                continue

            event_sport = getattr(event, "sport", "") or ""
            event_league = getattr(event, "league", "") or ""

            # Resolve the best template for this specific event
            event_template_id = get_subscription_template_for_event(conn, event_sport, event_league)

            # Log template resolution for multi-template subscriptions (DEBUG —
            # see the note above; this is one line per event)
            if len(sub_templates) > 1:
                logger.debug(
                    "[EVENT_EPG] Template resolution: event=%s "
                    "sport=%r league=%r -> template=%s (default=%s)",
                    event.id,
                    event_sport,
                    event_league,
                    event_template_id,
                    default_template_id,
                )

            # Store resolved template ID on each match for filler lookup
            match["_event_template_id"] = event_template_id

            if event_template_id and event_template_id != default_template_id:
                # Use cached template if already loaded
                if event_template_id not in template_cache:
                    event_template_config = self._load_event_template(conn, event_template_id)
                    if event_template_config:
                        template_cache[event_template_id] = event_template_config

                if event_template_id in template_cache:
                    match["_event_template"] = template_cache[event_template_id]
                    logger.debug(
                        "[EVENT_EPG] Using sport/league-specific template %d for %s/%s event",
                        event_template_id,
                        event_sport,
                        event_league,
                    )

            # Build per-event filler config cache
            if event_template_id and event_template_id not in filler_cache:
                from teamarr.database.templates import get_template

                tmpl = get_template(conn, event_template_id)
                if tmpl and (tmpl.pregame_enabled or tmpl.postgame_enabled):
                    filler_cache[event_template_id] = template_to_event_filler_config(tmpl)
                else:
                    filler_cache[event_template_id] = None

            # Annotate match with its per-event filler config
            if event_template_id and event_template_id in filler_cache:
                match["_event_filler_config"] = filler_cache[event_template_id]

            # (#946) Apply the resolved template's custom duration to the
            # match: race-session segment ends are stretched here (they were
            # precomputed at match time, before any template was resolved)
            # and `_duration_override` is annotated for the filler, which
            # never sees template objects. Uses the same per-event template
            # the programme below will resolve (default included).
            duration_template = match.get("_event_template") or options.template
            apply_template_race_duration(match, template_duration_override(duration_template))

            # Annotate match with exception keyword for EPG channel name parity
            stream = match.get("stream", {})
            stream_name = stream.get("name", "")
            if stream_name:
                event = match.get("event")
                if event_league not in keywords_by_league:
                    keywords_by_league[event_league] = get_keywords_for_league(
                        conn, event_league, exception_keywords
                    )
                keywords = keywords_by_league[event_league]
                keyword_label, keyword_behavior = check_exception_keyword(
                    stream_name,
                    keywords,
                    event_identity_text(event),
                    match.get("epg_program_title"),
                    stream_id=stream.get("id"),
                    m3u_group_id=stream.get("m3u_group_id"),
                    m3u_group_name=stream.get("m3u_group_name"),
                    event_group_id=group.id,
                )
                if keyword_behavior == "ignore":
                    # The creator skips this stream, so no channel carries the
                    # keyword's tvg-id. Rendering it wrote a <channel> and a
                    # full set of programmes for a channel that does not
                    # exist (#1350).
                    ignored_by_keyword.add(id(match))
                    continue
                if keyword_label:
                    match["_exception_keyword"] = keyword_label

        if ignored_by_keyword:
            matched_streams = [m for m in matched_streams if id(m) not in ignored_by_keyword]
            if not matched_streams:
                return "", 0, 0, 0, 0

        # Load sport durations and lookback from settings
        from teamarr.database.settings import get_dispatcharr_settings

        options.untagged_keyword_label = get_dispatcharr_settings(conn).untagged_keyword_label
        options.sport_durations = self._load_sport_durations(conn)
        lookback_hours = self._load_lookback_hours(conn)

        # Generate programmes and channels from matched streams
        programmes, channels = self._epg_generator.generate_for_matched_streams(
            matched_streams, options
        )

        if not programmes:
            return "", 0, 0, 0, 0

        # Track event programmes separately
        event_programmes_count = len(programmes)
        pregame_count = 0
        postgame_count = 0

        # Generate filler if any template (default or per-event) has filler enabled
        any_filler = filler_config or any(fc for fc in filler_cache.values() if fc is not None)
        if any_filler:
            filler_result = self._generate_filler_for_streams(
                matched_streams,
                filler_config,
                options.sport_durations,
                lookback_hours,
                prepend_postponed_label=options.prepend_postponed_label,
                untagged_keyword_label=options.untagged_keyword_label,
            )
            if filler_result.programmes:
                pregame_count = filler_result.pregame_count
                postgame_count = filler_result.postgame_count
                programmes.extend(filler_result.programmes)
                # Sort all programmes by channel_id then start time
                programmes.sort(key=lambda p: (p.channel_id, p.start))
                logger.debug(
                    f"Added {len(filler_result.programmes)} filler programmes "
                    f"({pregame_count} pregame, {postgame_count} postgame) "
                    f"for group '{group.name}'"
                )

        # Convert to XMLTV
        from teamarr.database.settings import get_epg_settings

        art_base_url = get_epg_settings(conn).art_base_url
        channel_dicts = [{"id": ch.channel_id, "name": ch.name, "icon": ch.icon} for ch in channels]
        xmltv_content = programmes_to_xmltv(programmes, channel_dicts, art_base_url=art_base_url)

        filler_total = pregame_count + postgame_count
        logger.info(
            f"Generated XMLTV for group '{group.name}': "
            f"{event_programmes_count} events + {filler_total} filler = "
            f"{len(programmes)} programmes, {len(xmltv_content)} bytes"
        )

        return xmltv_content, len(programmes), event_programmes_count, pregame_count, postgame_count

    def _load_sport_durations(self, conn: Connection) -> dict[str, float]:
        """Load sport duration settings from database.

        Dynamically loads all sports from DurationSettings dataclass.
        """
        from teamarr.database.settings import get_all_settings

        all_settings = get_all_settings(conn)
        return asdict(all_settings.durations)

    def _load_lookback_hours(self, conn: Connection) -> int:
        """Load EPG lookback hours setting from database."""
        row = conn.execute("SELECT epg_lookback_hours FROM settings WHERE id = 1").fetchone()
        if not row:
            return 6  # Default
        return row[0] or 6

    def _generate_filler_for_streams(
        self,
        matched_streams: list[dict],
        filler_config: EventFillerConfig | None,
        sport_durations: dict[str, float],
        lookback_hours: int = 6,
        prepend_postponed_label: bool = True,
        untagged_keyword_label: str | None = None,
    ) -> EventFillerResult:
        """Generate filler programmes for matched event streams.

        Args:
            matched_streams: List of matched stream/event dicts
            filler_config: Filler configuration from template
            sport_durations: Sport duration settings
            lookback_hours: How far back to generate EPG (for preceding content)
            prepend_postponed_label: Whether to prepend "Postponed: " for postponed events
            untagged_keyword_label: ``{exception_keyword}`` value for a channel no
                keyword matched (#1136) — the same rule the programme path uses

        Returns:
            EventFillerResult with programmes and pregame/postgame counts
        """

        filler_generator = EventFillerGenerator(self._service, art_base_url=self._art_base_url)
        result = EventFillerResult()

        # Get configured timezone
        tz = get_user_timezone()

        # Build filler options - lookback allows preceding EPG content.
        # The window hangs off the run's one clock reading, not this source's
        # own: sources are processed seconds apart, and a channel they share
        # otherwise gets one near-duplicate edge programme per source (#988).
        run_now = getattr(self, "_run_now", None)
        now = run_now.astimezone(tz) if run_now else datetime.now(tz)
        epg_start = now - timedelta(hours=lookback_hours)
        options = EventFillerOptions(
            epg_start=epg_start,
            epg_end=now + timedelta(days=1),  # 24 hour window
            epg_timezone=str(tz),
            sport_durations=sport_durations,
            default_duration=3.0,
            postgame_buffer_hours=24.0,
            prepend_postponed_label=prepend_postponed_label,
        )

        for stream_match in matched_streams:
            event = stream_match.get("event")

            if not event:
                continue

            # Use per-event filler config if available, fall back to default
            stream_filler_config = stream_match.get("_event_filler_config") or filler_config
            if not stream_filler_config:
                continue  # No filler config for this event's template

            # UFC segment support: extract segment info if present
            segment = stream_match.get("segment")
            segment_start = stream_match.get("segment_start")
            segment_end = stream_match.get("segment_end")

            # Use consistent tvg_id matching EventEPGGenerator and ChannelLifecycleService.
            # Must include feed_team_id when feed separation is active so filler lands
            # on the same per-feed channel as the live programme.
            from teamarr.consumers.lifecycle import generate_event_tvg_id
            from teamarr.database.channels.keywords import keyword_display_value

            exception_keyword = stream_match.get("_exception_keyword")
            # Display value for {exception_keyword} in filler fields (#1136):
            # the tvg-id below keeps the raw keyword, the text gets the label.
            keyword_value = keyword_display_value(exception_keyword, untagged_keyword_label)
            feed_team = stream_match.get("feed_team")
            feed_team_id = feed_team.id if feed_team else None
            channel_id = generate_event_tvg_id(
                event.id, event.provider, segment, exception_keyword, feed_team_id
            )

            # For UFC segments, override event times with segment-specific times
            if segment_start and segment_end:
                segment_options = EventFillerOptions(
                    epg_start=epg_start,
                    epg_end=segment_end + timedelta(hours=24),
                    epg_timezone=str(tz),
                    sport_durations=sport_durations,
                    default_duration=3.0,
                    postgame_buffer_hours=24.0,
                    event_end_override=segment_end,  # Use exact segment end time
                    prepend_postponed_label=prepend_postponed_label,
                )
                # Create a modified event with segment start time
                segment_event = replace(event, start_time=segment_start)
                use_event = segment_event
                use_options = segment_options
            elif (
                duration_override := stream_match.get("_duration_override")
            ) is not None and event.start_time:
                # (#946) Template custom duration on a non-segment event:
                # postgame filler must anchor to the same end the programme
                # uses, or it starts hours before the broadcast is over.
                use_event = event
                use_options = replace(
                    options,
                    event_end_override=event_end_time(event, duration_override),
                )
            else:
                use_event = event
                use_options = options

            try:
                filler_result = filler_generator.generate_with_counts(
                    event=use_event,
                    channel_id=channel_id,
                    config=stream_filler_config,
                    options=use_options,
                    card_segment=segment,
                    exception_keyword=keyword_value,
                )
                result.programmes.extend(filler_result.programmes)
                result.pregame_count += filler_result.pregame_count
                result.postgame_count += filler_result.postgame_count
            except Exception as e:
                logger.warning(
                    "[EVENT_EPG] Failed to generate filler for event %s: %s", event.id, e
                )

        return result

    def _store_group_xmltv(
        self,
        conn: Connection,
        group_id: int,
        xmltv_content: str,
    ) -> None:
        """Store XMLTV content for a group in the database.

        This allows the XMLTV to be served at a predictable URL
        that Dispatcharr can fetch.
        """
        # Upsert into event_epg_xmltv table
        conn.execute(
            """
            INSERT INTO event_epg_xmltv (group_id, xmltv_content, updated_at)
            VALUES (?, ?, datetime('now'))
            ON CONFLICT(group_id) DO UPDATE SET
                xmltv_content = excluded.xmltv_content,
                updated_at = datetime('now')
            """,
            (group_id, xmltv_content),
        )
        conn.commit()
        logger.debug("[EVENT_EPG] Stored XMLTV for group %d", group_id)
