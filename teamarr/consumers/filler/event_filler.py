"""Event-based filler generation.

Generates pregame and postgame filler for event channels.
Simpler than team filler - single event context, no .next/.last suffixes.

Reuses:
- time_blocks.create_filler_chunks for time alignment
- FillerTemplate for template structure
- TemplateResolver for variable substitution
"""

import logging
from dataclasses import dataclass, field
from dataclasses import replace as dc_replace
from datetime import datetime, timedelta

from teamarr.consumers.event_epg import POSTPONED_LABEL, is_event_postponed
from teamarr.core import Event, Programme, TeamStats
from teamarr.core.sports import supports_team_stats
from teamarr.services.sports_data import SportsDataService
from teamarr.templates.conditions import get_condition_selector
from teamarr.templates.context import GameContext, Odds, TeamChannelContext, TemplateContext
from teamarr.templates.resolver import TemplateResolver
from teamarr.templates.stats_usage import needs_team_stats
from teamarr.utilities.call_metrics import Consumer, consumer_scope
from teamarr.utilities.event_status import event_end_time
from teamarr.utilities.sports import get_sport_duration
from teamarr.utilities.time_blocks import create_filler_chunks

from .types import FillerTemplate, legacy_conditional_to_rows

logger = logging.getLogger(__name__)


@dataclass
class EventFillerConfig:
    """Configuration for event-based filler.

    Simpler than FillerConfig - no idle/offseason since event channels
    are single-event focused. No hardcoded defaults - schema.sql provides them.
    """

    # Pregame settings
    pregame_enabled: bool = True
    pregame_template: FillerTemplate = field(
        default_factory=lambda: FillerTemplate(title="", description="")
    )

    # Postgame settings
    postgame_enabled: bool = True
    postgame_template: FillerTemplate = field(
        default_factory=lambda: FillerTemplate(title="", description="")
    )

    # Condition rows per register (#420) — hehg.2 row shape, evaluated
    # against the channel's event (it IS the reference game for both
    # registers on the event path).
    pregame_rows: list[dict] = field(default_factory=list)
    postgame_rows: list[dict] = field(default_factory=list)

    # XMLTV categories applied to filler programmes only (#199). Independent
    # from the parent template's event categories — empty list means no
    # <category> tags on filler. Pre-v72 used a categories_apply_to gate to
    # share event categories with filler; replaced by a dedicated list.
    xmltv_categories: list[str] = field(default_factory=list)


@dataclass
class EventFillerOptions:
    """Options for event filler generation."""

    # EPG window
    epg_start: datetime | None = None  # Defaults to now
    epg_end: datetime | None = None  # Defaults to event end + buffer

    # Timezone
    epg_timezone: str = "America/New_York"

    # Sport durations (hours) - for calculating event end
    sport_durations: dict[str, float] = field(default_factory=dict)
    default_duration: float = 3.0

    # Buffer after event for postgame (hours)
    postgame_buffer_hours: float = 24.0

    # Override event end time (for UFC segments with known end times)
    event_end_override: datetime | None = None

    # Postponed label - prepend "Postponed: " to filler for postponed events
    prepend_postponed_label: bool = True


@dataclass
class EventFillerResult:
    """Result of generating event filler with counts."""

    programmes: list[Programme] = field(default_factory=list)
    pregame_count: int = 0
    postgame_count: int = 0


class EventFillerGenerator:
    """Generates filler for event-based channels.

    Simpler than FillerGenerator - handles single events without
    schedule awareness or .next/.last context.

    Usage:
        generator = EventFillerGenerator(service)
        programmes = generator.generate(
            event=event,
            channel_id="teamarr-event-12345",
            config=EventFillerConfig(),
            options=EventFillerOptions(),
        )
    """

    def __init__(self, service: SportsDataService | None = None, art_base_url: str = ""):
        self._service = service
        self._resolver = TemplateResolver(art_base_url)
        # Cache for team stats to avoid redundant API calls within a generation run
        self._stats_cache: dict[tuple[str, str], TeamStats | None] = {}

    def generate(
        self,
        event: Event,
        channel_id: str,
        config: EventFillerConfig | None = None,
        options: EventFillerOptions | None = None,
        card_segment: str | None = None,
        exception_keyword: str | None = None,
    ) -> list[Programme]:
        """Generate pregame and postgame filler for an event.

        Args:
            event: The event to generate filler for
            channel_id: XMLTV channel ID
            config: Filler template configuration
            options: Generation options
            card_segment: UFC card segment code (e.g., "prelims", "main_card")
            exception_keyword: Display value of ``{exception_keyword}`` for this
                channel (the keyword, or the untagged label), already resolved
                by the caller. None leaves the variable empty (#1136).

        Returns:
            List of filler Programme entries
        """
        config = config or EventFillerConfig()
        options = options or EventFillerOptions()

        programmes: list[Programme] = []

        # Calculate event times
        event_start = event.start_time
        # Use override if provided (e.g., UFC segment end times)
        if options.event_end_override:
            event_end = options.event_end_override
        else:
            event_duration = get_sport_duration(
                event.sport, options.sport_durations, options.default_duration
            )
            event_end = event_end_time(event, event_duration)

        # Calculate EPG window
        epg_start = options.epg_start or datetime.now(event_start.tzinfo)
        epg_end = options.epg_end or (event_end + timedelta(hours=options.postgame_buffer_hours))

        context = self._build_event_context(
            event,
            card_segment=card_segment,
            exception_keyword=exception_keyword,
            include_stats=self._needs_team_stats(
                config, epg_start < event_start, event_end < epg_end
            ),
        )

        # Generate pregame filler
        if config.pregame_enabled and epg_start < event_start:
            pregame_template = self._select_register_template(
                base=config.pregame_template,
                rows=config.pregame_rows,
                context=context,
            )
            pregame_programmes = self._generate_filler(
                start_dt=epg_start,
                end_dt=event_start,
                template=pregame_template,
                context=context,
                channel_id=channel_id,
                config=config,
                logo_url=event.home_team.logo_url,
                filler_type="pregame",
                event=event,
                prepend_postponed_label=options.prepend_postponed_label,
            )
            programmes.extend(pregame_programmes)
            logger.debug(
                "[FILLER] event=%s: %d pregame programmes",
                event.id,
                len(pregame_programmes),
            )

        # Generate postgame filler
        if config.postgame_enabled and event_end < epg_end:
            # One refreshed copy of the event serves both the row selection
            # and the text rendered from it (#987).
            context = self._with_fresh_event(context, config.postgame_rows)
            postgame_template = self._select_register_template(
                base=config.postgame_template,
                rows=config.postgame_rows,
                context=context,
            )

            postgame_programmes = self._generate_filler(
                start_dt=event_end,
                end_dt=epg_end,
                template=postgame_template,
                context=context,
                channel_id=channel_id,
                config=config,
                logo_url=event.home_team.logo_url,
                filler_type="postgame",
                event=event,
                prepend_postponed_label=options.prepend_postponed_label,
            )
            programmes.extend(postgame_programmes)
            logger.debug(
                "[FILLER] event=%s: %d postgame programmes",
                event.id,
                len(postgame_programmes),
            )

        return programmes

    def generate_with_counts(
        self,
        event: Event,
        channel_id: str,
        config: EventFillerConfig | None = None,
        options: EventFillerOptions | None = None,
        card_segment: str | None = None,
        exception_keyword: str | None = None,
    ) -> EventFillerResult:
        """Generate filler with separate pregame/postgame counts.

        Same as generate() but returns structured result with counts.
        """
        config = config or EventFillerConfig()
        options = options or EventFillerOptions()

        result = EventFillerResult()

        # Calculate event times
        event_start = event.start_time
        # Use override if provided (e.g., UFC segment end times)
        if options.event_end_override:
            event_end = options.event_end_override
        else:
            event_duration = get_sport_duration(
                event.sport, options.sport_durations, options.default_duration
            )
            event_end = event_end_time(event, event_duration)

        # Calculate EPG window
        epg_start = options.epg_start or datetime.now(event_start.tzinfo)
        epg_end = options.epg_end or (event_end + timedelta(hours=options.postgame_buffer_hours))

        # Build context once
        context = self._build_event_context(
            event,
            card_segment=card_segment,
            exception_keyword=exception_keyword,
            include_stats=self._needs_team_stats(
                config, epg_start < event_start, event_end < epg_end
            ),
        )

        # Generate pregame filler
        if config.pregame_enabled and epg_start < event_start:
            pregame_template = self._select_register_template(
                base=config.pregame_template,
                rows=config.pregame_rows,
                context=context,
            )
            pregame_programmes = self._generate_filler(
                start_dt=epg_start,
                end_dt=event_start,
                template=pregame_template,
                context=context,
                channel_id=channel_id,
                config=config,
                logo_url=event.home_team.logo_url,
                filler_type="pregame",
                event=event,
                prepend_postponed_label=options.prepend_postponed_label,
            )
            result.programmes.extend(pregame_programmes)
            result.pregame_count = len(pregame_programmes)

        # Generate postgame filler
        if config.postgame_enabled and event_end < epg_end:
            # One refreshed copy of the event serves both the row selection
            # and the text rendered from it (#987).
            context = self._with_fresh_event(context, config.postgame_rows)
            postgame_template = self._select_register_template(
                base=config.postgame_template,
                rows=config.postgame_rows,
                context=context,
            )

            postgame_programmes = self._generate_filler(
                start_dt=event_end,
                end_dt=epg_end,
                template=postgame_template,
                context=context,
                channel_id=channel_id,
                config=config,
                logo_url=event.home_team.logo_url,
                filler_type="postgame",
                event=event,
                prepend_postponed_label=options.prepend_postponed_label,
            )
            result.programmes.extend(postgame_programmes)
            result.postgame_count = len(postgame_programmes)

        return result

    def _generate_filler(
        self,
        start_dt: datetime,
        end_dt: datetime,
        template: FillerTemplate,
        context: TemplateContext,
        channel_id: str,
        config: EventFillerConfig,
        logo_url: str | None,
        filler_type: str,
        event: Event | None = None,
        prepend_postponed_label: bool = True,
    ) -> list[Programme]:
        """Generate filler programmes for a time range.

        Uses 6-hour time block alignment from shared utilities.
        """
        # Split into time-block-aligned chunks
        chunks = create_filler_chunks(start_dt, end_dt)

        if not chunks:
            return []

        # Check if we should prepend "Postponed: " label
        should_prepend = prepend_postponed_label and event and is_event_postponed(event)

        programmes: list[Programme] = []
        variables = self._resolver.build_variables(context)
        for chunk_start, chunk_end in chunks:
            # Resolve templates
            title = self._resolver.resolve(template.title, context, variables=variables)
            # Provider-copy primaries (e.g. {game_recap}) may resolve empty
            # before the copy exists — walk the cascade until one renders
            # non-empty (winning row → other matching rows → base).
            description = ""
            for candidate in (template.description, *template.description_fallbacks):
                if not candidate:
                    continue
                description = self._resolver.resolve(candidate, context, variables=variables)
                if description.strip():
                    break
            subtitle = None
            if template.subtitle:
                subtitle = self._resolver.resolve(template.subtitle, context, variables=variables)

            # Prepend "Postponed: " label if applicable
            if should_prepend:
                title = f"{POSTPONED_LABEL}{title}"
                if subtitle:
                    subtitle = f"{POSTPONED_LABEL}{subtitle}"
                if description:
                    description = f"{POSTPONED_LABEL}{description}"

            # Resolve art URL if present
            # Unknown variables stay literal (e.g., {bad_var}) so user can identify issues
            icon = (
                self._resolver.resolve_art(template.art_url, context, variables=variables)
                if template.art_url
                else None
            )

            # Filler categories come from the template's xmltv_filler_categories
            # (independent from event categories). Empty list = no <category> tags.
            # Filler never gets xmltv_flags — new/live/date are live-event metadata.
            # Apply title case for proper XMLTV formatting (e.g., "Football" not "football").
            filler_categories = []
            for cat in config.xmltv_categories:
                if "{" in cat:
                    filler_categories.append(
                        self._resolver.resolve(cat, context, variables=variables).title()
                    )
                else:
                    filler_categories.append(cat.title())

            programme = Programme(
                channel_id=channel_id,
                title=title,
                start=chunk_start,
                stop=chunk_end,
                description=description,
                subtitle=subtitle,
                icon=icon,
                filler_type=filler_type,
                categories=filler_categories,
                # No xmltv_flags for filler - new/live/date are for live events only
            )
            programmes.append(programme)

        return programmes

    @staticmethod
    def _needs_team_stats(config: EventFillerConfig, pregame: bool, postgame: bool) -> bool:
        for active, template, rows in (
            (pregame and config.pregame_enabled, config.pregame_template, config.pregame_rows),
            (postgame and config.postgame_enabled, config.postgame_template, config.postgame_rows),
        ):
            if active and needs_team_stats(
                (
                    template.title,
                    template.subtitle,
                    template.description,
                    template.art_url,
                    *template.description_fallbacks,
                    *config.xmltv_categories,
                ),
                rows,
            ):
                return True
        return False

    def _build_event_context(
        self,
        event: Event,
        card_segment: str | None = None,
        exception_keyword: str | None = None,
        include_stats: bool = True,
    ) -> TemplateContext:
        """Build template context for event filler.

        Event filler uses positional variables (home_team, away_team)
        not perspective-based (team_name, opponent). No .next/.last support.

        ``{exception_keyword}`` is not derived from event data: the main
        programme path injects it through ``extra_vars`` and this context must
        do the same, or a keyword channel's pregame/postgame titles,
        descriptions and art URLs render it empty (#1136).

        Fetches team stats if service available. Odds come from scoreboard
        (event.odds_data) - no enrichment needed.
        """
        # Build minimal team config for context (home team perspective)
        team_config = TeamChannelContext(
            team_id=event.home_team.id,
            league=event.league,
            sport=event.sport,
            team_name=event.home_team.name,
            team_abbrev=event.home_team.abbreviation,
            team_short_name=event.home_team.short_name,
        )

        def stats_for(team_id: str) -> TeamStats | None:
            if include_stats and supports_team_stats(
                team_id, event.sport, event.league, event.provider
            ):
                return self._get_team_stats(team_id, event.league)
            return None

        home_stats = stats_for(event.home_team.id)
        away_stats = stats_for(event.away_team.id)

        # Build odds from event data (home team perspective)
        odds = self._build_odds(event.odds_data, is_home=True) if event.odds_data else None

        # Build game context with home perspective (for positional vars)
        # Include opponent_stats for away team record variables
        game_context = GameContext(
            event=event,
            is_home=True,
            team=event.home_team,
            opponent=event.away_team,
            opponent_stats=away_stats,
            odds=odds,
            card_segment=card_segment,
        )

        return TemplateContext(
            game_context=game_context,
            team_config=team_config,
            team_stats=home_stats,  # Home team stats for {home_team_record}
            team=event.home_team,
            next_game=None,  # No .next for event filler
            last_game=None,  # No .last for event filler
            extra_vars={"exception_keyword": exception_keyword or ""},
        )

    def _build_odds(self, odds_data: dict, is_home: bool) -> Odds:
        """Convert raw odds dict to Odds dataclass.

        Adjusts moneylines based on home/away perspective.
        """
        if is_home:
            team_ml = odds_data.get("home_moneyline") or 0
            opp_ml = odds_data.get("away_moneyline") or 0
        else:
            team_ml = odds_data.get("away_moneyline") or 0
            opp_ml = odds_data.get("home_moneyline") or 0

        return Odds(
            provider=odds_data.get("provider", ""),
            spread=abs(odds_data.get("spread", 0.0)),
            over_under=odds_data.get("over_under", 0.0),
            details=odds_data.get("details", ""),
            team_moneyline=team_ml,
            opponent_moneyline=opp_ml,
        )

    def _get_team_stats(self, team_id: str, league: str) -> TeamStats | None:
        """Get team stats with caching.

        Returns None if no service is available or stats can't be fetched.
        """
        if not self._service:
            return None

        cache_key = (team_id, league)
        if cache_key not in self._stats_cache:
            try:
                self._stats_cache[cache_key] = self._service.get_team_stats(team_id, league)
            except Exception as e:
                logger.warning("[STATS] Failed to fetch stats for team %s: %s", team_id, e)
                self._stats_cache[cache_key] = None
        return self._stats_cache[cache_key]

    def _with_fresh_event(self, context: TemplateContext, rows: list[dict]) -> TemplateContext:
        """The context with fresh provider state overlaid on its event.

        Postgame rows ask whether the event is final. The refresh used to
        land on a copy only the row selection saw, so a row chosen on fresh
        data was rendered from the stale event (#987). A register with no
        rows keeps the event it has, as before.
        """
        game_ctx = context.game_context
        if not rows or not game_ctx or not game_ctx.event or not self._service:
            return context
        with consumer_scope(Consumer.TEMPLATE_RENDERING):
            fresh = self._service.refresh_event_status(game_ctx.event)
        return dc_replace(context, game_context=dc_replace(game_ctx, event=fresh))

    def _select_register_template(
        self,
        base: FillerTemplate,
        rows: list[dict],
        context: TemplateContext,
    ) -> FillerTemplate:
        """Select the register's template, applying condition rows (#420).

        Rows evaluate against the channel's event (the reference game for
        both registers on the event path) with per-field highest-priority-
        match-wins semantics. The description keeps its cascade-on-empty
        (tvnk.14, #329): winning row → other matching rows → base register.
        Postgame callers pass a context that has been through
        ``_with_fresh_event`` so finality-dependent rows see accurate state.
        """
        if not rows:
            return base

        game_ctx = context.game_context

        fields, runner_up_descriptions, _ = get_condition_selector().select_filler_fields(
            rows, context, game_ctx
        )
        if not fields:
            return base

        description = fields.get("description") or base.description
        fallbacks = list(runner_up_descriptions) if "description" in fields else []
        if "description" in fields and base.description:
            fallbacks.append(base.description)
        fallbacks.extend(base.description_fallbacks)

        return FillerTemplate(
            title=fields.get("title") or base.title,
            subtitle=fields.get("subtitle") or base.subtitle,
            description=description,
            art_url=base.art_url,
            description_fallbacks=fallbacks,
        )


def template_to_event_filler_config(template) -> EventFillerConfig:
    """Convert database Template to EventFillerConfig.

    Args:
        template: Template from database (duck-typed for import avoidance)

    Returns:
        EventFillerConfig ready for EventFillerGenerator
    """
    # Build pregame template from fallback (no hardcoded defaults - schema provides them)
    pregame_fb = getattr(template, "pregame_fallback", None) or {}
    pregame_fallback_desc = pregame_fb.get("description_fallback")
    pregame_template = FillerTemplate(
        title=pregame_fb.get("title", ""),
        subtitle=pregame_fb.get("subtitle"),
        description=pregame_fb.get("description", ""),
        art_url=pregame_fb.get("art_url"),
        description_fallbacks=[pregame_fallback_desc] if pregame_fallback_desc else [],
    )

    # Build postgame template from fallback (no hardcoded defaults - schema provides them)
    postgame_fb = getattr(template, "postgame_fallback", None) or {}
    postgame_template = FillerTemplate(
        title=postgame_fb.get("title", ""),
        subtitle=postgame_fb.get("subtitle"),
        description=postgame_fb.get("description", ""),
        art_url=postgame_fb.get("art_url"),
    )

    # Condition rows (#420); empty rows fall back to converting the legacy
    # final/not-final conditional in memory (pre-cajd.4 UI still writes it).
    postgame_rows = getattr(
        template, "postgame_conditional_rows", None
    ) or legacy_conditional_to_rows(getattr(template, "postgame_conditional", None))

    # Filler categories are independent from event categories (#199).
    filler_categories = getattr(template, "xmltv_filler_categories", None) or []

    return EventFillerConfig(
        pregame_enabled=getattr(template, "pregame_enabled", True),
        pregame_template=pregame_template,
        postgame_enabled=getattr(template, "postgame_enabled", True),
        postgame_template=postgame_template,
        pregame_rows=getattr(template, "pregame_conditional_rows", None) or [],
        postgame_rows=postgame_rows,
        xmltv_categories=filler_categories,
    )
