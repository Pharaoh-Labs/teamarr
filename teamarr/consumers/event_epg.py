"""Event-based EPG generation.

Fetches events from data providers and generates EPG programmes.
Each event gets its own channel.

Note: This queries DATA providers (ESPN, TheSportsDB) by league.
Event groups (M3U provider stream collections) are a separate concept
handled elsewhere.

Data flow:
- Scoreboard endpoint (8hr cache): Events with teams, start times, venue, broadcasts
- Scoreboard includes odds when betting lines are released (typically same-day)
"""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import overload

from teamarr.core import Event, Programme
from teamarr.database.channels import keyword_display_value
from teamarr.database.templates import EventTemplateConfig
from teamarr.services import SportsDataService
from teamarr.templates.conditions import get_condition_selector
from teamarr.templates.context_builder import ContextBuilder
from teamarr.templates.resolver import TemplateResolver
from teamarr.templates.stats_usage import TemplateDemand, programme_demand
from teamarr.utilities.event_status import event_end_time, event_programme_start
from teamarr.utilities.sports import (
    get_effective_duration,
    template_duration_override,
)

logger = logging.getLogger(__name__)


@dataclass
class EventChannelInfo:
    """Generated channel info for an event."""

    channel_id: str
    name: str
    icon: str | None = None


@dataclass
class EventEPGOptions:
    """Options for event-based EPG generation."""

    pregame_minutes: int = 0
    default_duration_hours: float = 3.0
    template: EventTemplateConfig = field(default_factory=EventTemplateConfig)

    # Sport durations (from database settings)
    # Keys: basketball, football, hockey, baseball, soccer
    sport_durations: dict[str, float] = field(default_factory=dict)

    # XMLTV generator metadata (for orchestrator-based generation)
    generator_name: str | None = None
    generator_url: str | None = None

    # Postponed event label
    # When True, prepends "Postponed: " to EPG title, subtitle, and description
    prepend_postponed_label: bool = True

    # {exception_keyword} value for streams no keyword matched (None = empty)
    untagged_keyword_label: str | None = None


POSTPONED_LABEL = "Postponed: "


def is_event_postponed(event: Event) -> bool:
    """Check if an event is postponed based on its status."""
    if not event.status:
        return False
    return event.status.state.lower() == "postponed"


@overload
def prepend_postponed_label(text: str, event: Event, enabled: bool) -> str: ...


@overload
def prepend_postponed_label(text: None, event: Event, enabled: bool) -> None: ...


def prepend_postponed_label(text: str | None, event: Event, enabled: bool) -> str | None:
    """Prepend 'POSTPONED | ' to text if event is postponed and setting is enabled.

    Args:
        text: The text to potentially modify (title, subtitle, description)
        event: The event to check status
        enabled: Whether the prepend_postponed_label setting is enabled

    Returns:
        Text with label prepended if applicable, otherwise unchanged
    """
    if not text:
        return text
    if not enabled:
        return text
    if not is_event_postponed(event):
        return text
    return f"{POSTPONED_LABEL}{text}"


def _template_demand(template, *, channel_fields: bool = False) -> TemplateDemand:
    """What the programme template being rendered can read.

    ``channel_fields`` covers an event template's channel name and logo,
    which are resolved against the same context as the programme. The
    conditional logo rows are part of ``conditional_descriptions`` already.
    """
    return programme_demand(template, channel_fields=channel_fields)


class EventEPGGenerator:
    """Generates EPG programmes for events from data providers."""

    def __init__(self, service: SportsDataService, art_base_url: str = ""):
        self._service = service
        self._context_builder = ContextBuilder(service)
        self._resolver = TemplateResolver(art_base_url)

    def generate_for_leagues(
        self,
        leagues: list[str],
        target_date: date,
        channel_prefix: str,
        options: EventEPGOptions | None = None,
    ) -> tuple[list[Programme], list[EventChannelInfo]]:
        """Generate EPG for all events in specified leagues.

        Args:
            leagues: League codes to fetch events from
            target_date: Date to fetch events for
            channel_prefix: Prefix for generated channel IDs
            options: Generation options

        Returns:
            Tuple of (programmes, channels)
        """
        options = options or EventEPGOptions()

        logger.debug(
            "[STARTED] Event EPG for %d leagues, date=%s",
            len(leagues),
            target_date,
        )

        all_events: list[Event] = []
        for league in leagues:
            # TSDB leagues use cache-only (no API calls during generation)
            is_tsdb = self._service.get_provider_name(league) == "tsdb"
            events = self._service.get_events(league, target_date, cache_only=is_tsdb)
            all_events.extend(events)

        programmes = []
        channels = []
        demand = _template_demand(options.template, channel_fields=True)

        for event in all_events:
            channel_id = f"{channel_prefix}-{event.id}"

            # Build context using home team perspective for event-based EPG
            context = self._context_builder.build_for_event(
                event=event,
                team_id=event.home_team.id,
                league=event.league,
                demand=demand,
            )

            # Generate channel name from template
            # Unknown variables stay literal (e.g., {bad_var}) so user can identify issues
            channel_name = self._resolver.resolve(options.template.channel_name_format, context)

            # Prepend "Postponed: " to channel name if event is postponed and setting is enabled
            if options.prepend_postponed_label and is_event_postponed(event):
                channel_name = f"{POSTPONED_LABEL}{channel_name}"

            # Use template-configured logo if set (no fallback to team logo)
            # Resolve template variables in logo URL (e.g., {league_id}, {home_team_pascal})
            channel_icon = None
            cond_logo = None
            if options.template.conditional_descriptions:
                selector = get_condition_selector()
                cond_fields = selector.select_fields(
                    options.template.conditional_descriptions, context, context.game_context
                )
                cond_logo = cond_fields.get("event_channel_logo_url")
            logo_tpl = cond_logo or options.template.event_channel_logo_url
            if logo_tpl:
                channel_icon = self._resolver.resolve_art(logo_tpl, context)

            channel_info = EventChannelInfo(
                channel_id=channel_id,
                name=channel_name,
                icon=channel_icon,
            )
            channels.append(channel_info)

            programme = self._event_to_programme(event, context, channel_id, options)
            programmes.append(programme)

        logger.info(
            "[COMPLETED] Event EPG: %d events -> %d programmes, %d channels",
            len(all_events),
            len(programmes),
            len(channels),
        )

        return programmes, channels

    def generate_for_event(
        self,
        event_id: str,
        league: str,
        channel_id: str,
        options: EventEPGOptions | None = None,
    ) -> Programme | None:
        """Generate EPG for a specific event."""
        options = options or EventEPGOptions()

        event = self._service.get_event(event_id, league)
        if not event:
            return None

        # Build context using home team perspective
        context = self._context_builder.build_for_event(
            event=event,
            team_id=event.home_team.id,
            league=league,
            demand=_template_demand(options.template),
        )

        return self._event_to_programme(event, context, channel_id, options)

    def _event_to_programme(
        self,
        event: Event,
        context,  # TemplateContext
        channel_id: str,
        options: EventEPGOptions,
        stream_name: str | None = None,
        segment_start: datetime | None = None,
        segment_end: datetime | None = None,
        template_override: EventTemplateConfig | None = None,
    ) -> Programme:
        """Convert an Event to a Programme with template resolution.

        Args:
            event: Event to convert
            context: Template context
            channel_id: XMLTV channel ID
            options: Generation options
            stream_name: Optional stream name (for UFC prelim/main detection)
            segment_start: Explicit segment start time (for UFC segments)
            segment_end: Explicit segment end time (for UFC segments)
            template_override: Optional template to use instead of options.template
                (for sport/league-specific templates in multi-sport groups)
        """
        # Use template override if provided, otherwise fall back to options.template
        template = template_override or options.template
        # If explicit segment timing is provided, use it (Phase 2 UFC segments;
        # racing session windows — already template-adjusted upstream by
        # apply_template_race_duration, #946)
        if segment_start and segment_end:
            start = segment_start - timedelta(minutes=options.pregame_minutes)
            stop = segment_end
        # UFC/MMA events have special time handling based on stream name (legacy)
        elif event.sport == "mma" and stream_name and event.main_card_start:
            start, stop = self._get_ufc_programme_times(
                event,
                stream_name,
                options.sport_durations,
                options.default_duration_hours,
                duration_override=template_duration_override(template),
            )
            # Apply pregame offset to start
            start = start - timedelta(minutes=options.pregame_minutes)
        else:
            # Standard handling for team sports. The resolved template's
            # duration configuration applies here just as it does on team
            # channels (#946): custom mode wins, then the default/sport
            # cascade.
            start = event_programme_start(event, options.pregame_minutes)
            duration = get_effective_duration(
                event.sport,
                options.sport_durations,
                options.default_duration_hours,
                template,
            )
            stop = event_end_time(event, duration)

        # One variable map for the whole programme: every field below resolves
        # against this same, unchanging context, and building the map is the
        # bulk of a resolve's cost (all 252 extractors plus suffixes).
        variables = self._resolver.build_variables(context)

        # Conditional rows can override any of title/subtitle/description
        # (#370 part 2); each field falls through independently to the plain
        # format string when no row defines it or the winner renders empty.
        conditional_fields: dict[str, str] = {}
        if template.conditional_descriptions:
            selector = get_condition_selector()
            conditional_fields = selector.select_fields(
                template.conditional_descriptions,
                context,
                context.game_context,  # GameContext for the event
            )

        title = None
        if conditional_fields.get("title"):
            title = self._resolver.resolve(
                conditional_fields["title"], context, variables=variables
            )
        if not title:
            title = self._resolver.resolve(template.title_format, context, variables=variables)

        subtitle = None
        if conditional_fields.get("subtitle"):
            subtitle = self._resolver.resolve(
                conditional_fields["subtitle"], context, variables=variables
            )
        if not subtitle:
            subtitle = self._resolver.resolve(
                template.subtitle_format, context, variables=variables
            )

        description = None
        if conditional_fields.get("description"):
            description = self._resolver.resolve(
                conditional_fields["description"], context, variables=variables
            )
        if not description:
            description = self._resolver.resolve(
                template.description_format, context, variables=variables
            )

        # Prepend "POSTPONED | " label if event is postponed and setting is enabled
        title = prepend_postponed_label(title, event, options.prepend_postponed_label)
        subtitle = prepend_postponed_label(subtitle, event, options.prepend_postponed_label)
        description = prepend_postponed_label(description, event, options.prepend_postponed_label)

        # Icon: conditional override > template program_art_url (no fallback to team logo)
        # Unknown variables stay literal (e.g., {bad_var}) so user can identify issues
        art_template = (
            conditional_fields.get("program_art_url")
            or conditional_fields.get("art_url")
            or template.program_art_url
        )
        icon = None
        if art_template:
            icon = self._resolver.resolve_art(art_template, context, variables=variables)

        # Resolve categories (may contain {sport} variable)
        # Preserve user's original casing for custom categories
        resolved_categories = []
        for cat in template.xmltv_categories:
            if "{" in cat:
                resolved_categories.append(
                    self._resolver.resolve(cat, context, variables=variables)
                )
            else:
                resolved_categories.append(cat)

        return Programme(
            channel_id=channel_id,
            title=title,
            start=start,
            stop=stop,
            description=description,
            subtitle=subtitle,
            icon=icon,
            categories=resolved_categories,
            xmltv_flags=template.xmltv_flags,
            xmltv_video=template.xmltv_video,
        )

    # Keywords for detecting UFC prelim streams
    UFC_PRELIM_KEYWORDS = ["prelim", "prelims", "early", "pre-show", "early prelim"]

    # Keywords for detecting UFC main card streams
    UFC_MAIN_KEYWORDS = ["main", "main card", "main event", "ppv"]

    def _get_ufc_programme_times(
        self,
        event: Event,
        stream_name: str,
        sport_durations: dict[str, float],
        default_duration: float,
        duration_override: float | None = None,
    ) -> tuple[datetime, datetime]:
        """Get start/end times for UFC events based on stream type.

        Detects prelims vs main card from stream name and adjusts times accordingly.
        Uses expanded keyword detection for better matching.

        Args:
            event: UFC Event with main_card_start set
            stream_name: Stream name to check for prelim/main indicators
            sport_durations: Duration settings from database
            default_duration: Fallback duration
            duration_override: Template custom duration (#946) — replaces the
                MMA sport duration when set; the main card keeps its
                half-the-event share of it

        Returns:
            Tuple of (start_time, stop_time)
        """
        stream_lower = stream_name.lower()
        if duration_override is not None:
            mma_duration = duration_override
        else:
            mma_duration = sport_durations.get("mma", default_duration)

        is_prelim = any(kw in stream_lower for kw in self.UFC_PRELIM_KEYWORDS)
        is_main = any(kw in stream_lower for kw in self.UFC_MAIN_KEYWORDS)

        if is_prelim and event.main_card_start:
            # Prelims only: event start → main card start
            return event.start_time, event.main_card_start
        elif is_main and event.main_card_start:
            # Main card only: main card start → estimated end
            # Main card is typically half the total duration
            main_duration = timedelta(hours=mma_duration / 2)
            return event.main_card_start, event.main_card_start + main_duration
        else:
            # Full event: prelims start → full duration
            return event.start_time, event.start_time + timedelta(hours=mma_duration)

    def generate_for_matched_streams(
        self,
        matched_streams: list[dict],
        options: EventEPGOptions | None = None,
    ) -> tuple[list[Programme], list[EventChannelInfo]]:
        """Generate EPG for already-matched streams.

        This is the main entry point for EventGroupProcessor.
        Unlike generate_for_leagues which fetches events, this takes
        pre-matched stream/event pairs from the matcher.

        Events come from scoreboard which already includes odds when available.

        Args:
            matched_streams: List of dicts with 'stream' and 'event' keys.
                stream: dict with 'id', 'name', 'tvg_id' etc
                event: Event dataclass
                segment: (optional) UFC card segment code
                segment_display: (optional) segment display name
                segment_start: (optional) segment start time
                segment_end: (optional) segment end time
            options: Generation options

        Returns:
            Tuple of (programmes, channels)
        """
        options = options or EventEPGOptions()

        logger.debug(
            "[STARTED] Event EPG for %d matched streams",
            len(matched_streams),
        )

        programmes = []
        channels = []
        # Demand per effective template. Keyed by object identity, which is
        # stable for the loop: every template here is held by a match or by
        # the options for its whole duration.
        demands: dict[int, TemplateDemand] = {}

        for match in matched_streams:
            stream = match.get("stream", {})
            event = match.get("event")

            if not event:
                continue

            # Extract segment info for UFC events
            segment = match.get("segment")
            segment_start = match.get("segment_start")
            segment_end = match.get("segment_end")

            # Use per-event template if provided (sport/league-specific), otherwise use default
            event_template = match.get("_event_template") or options.template
            if id(event_template) not in demands:
                demands[id(event_template)] = _template_demand(
                    event_template, channel_fields=True
                )
            demand = demands[id(event_template)]

            # Resolve {exception_keyword} if annotated (parity with lifecycle path)
            exception_keyword = match.get("_exception_keyword")

            # Generate consistent tvg_id matching what ChannelLifecycleService uses
            # This ensures XMLTV channel IDs match managed_channels.tvg_id for EPG association
            # Include exception_keyword so each keyword variant gets its own EPG programmes
            from teamarr.consumers.lifecycle import generate_event_tvg_id

            feed_team = match.get("feed_team")
            feed_team_id = feed_team.id if feed_team else None
            tvg_id = generate_event_tvg_id(
                event.id, event.provider, segment, exception_keyword, feed_team_id
            )
            stream_name = stream.get("name", "")

            # Build context using home team perspective
            # Inject exception_keyword into extra_vars so it resolves in all template fields
            keyword_value = keyword_display_value(exception_keyword, options.untagged_keyword_label)
            context = self._context_builder.build_for_event(
                event=event,
                team_id=event.home_team.id,
                league=event.league,
                card_segment=segment,
                demand=demand,
            )
            context.feed_team = feed_team
            context.extra_vars = {"exception_keyword": keyword_value}

            # Built after the context is fully populated above; the name and
            # logo fields below both resolve against it unchanged.
            variables = self._resolver.build_variables(context)

            # Generate channel name from template
            # Unknown variables stay literal (e.g., {bad_var}) so user can identify issues
            channel_name = self._resolver.resolve(
                event_template.channel_name_format, context, variables=variables
            )

            # Auto-append keyword if template doesn't use {exception_keyword} variable
            uses_keyword_var = "{exception_keyword}" in event_template.channel_name_format
            if exception_keyword and not uses_keyword_var:
                channel_name = f"{channel_name} ({keyword_value})"

            # Prepend "Postponed: " to channel name if event is postponed and setting is enabled
            if options.prepend_postponed_label and is_event_postponed(event):
                channel_name = f"{POSTPONED_LABEL}{channel_name}"

            # Use template-configured logo if set (no fallback to team logo)
            # Resolve template variables in logo URL (e.g., {league_id}, {home_team_pascal})
            channel_icon = None
            cond_logo = None
            if event_template.conditional_descriptions:
                selector = get_condition_selector()
                cond_fields = selector.select_fields(
                    event_template.conditional_descriptions, context, context.game_context
                )
                cond_logo = cond_fields.get("event_channel_logo_url")
            logo_tpl = cond_logo or event_template.event_channel_logo_url
            if logo_tpl:
                channel_icon = self._resolver.resolve_art(logo_tpl, context, variables=variables)

            channel_info = EventChannelInfo(
                channel_id=tvg_id,
                name=channel_name,
                icon=channel_icon,
            )
            channels.append(channel_info)

            # Generate programme
            # If segment timing is provided, use it; otherwise fall back to stream_name detection
            # Pass per-event template if resolved (for sport/league-specific templates)
            programme = self._event_to_programme(
                event,
                context,
                tvg_id,
                options,
                stream_name=stream_name,
                segment_start=segment_start,
                segment_end=segment_end,
                template_override=match.get("_event_template"),
            )
            programmes.append(programme)

        logger.info(
            "[COMPLETED] Event EPG for matched streams: %d programmes, %d channels",
            len(programmes),
            len(channels),
        )

        return programmes, channels
