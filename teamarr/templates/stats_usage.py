"""Determine which optional reads an effective template needs to render.

A guide that shows only team names and start times needs no per-team
statistics and no days-ahead preview. ``TemplateDemand`` records what an
effective template — its format fields, conditional rows and enabled filler —
can actually read, so the consumers that build a context can skip the rest.

The analysis is deliberately conservative. A variable in a statistics
category counts at its suffix position (``{opponent_record.next}`` needs the
NEXT game's opponent), and a conditional row counts because it may win. What
it never does is infer demand from a source's template id: callers pass the
template that rendering will use.
"""

from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

from teamarr.templates.conditions import SELECTABLE_FIELDS, get_condition_selector
from teamarr.templates.validation import extract_variables
from teamarr.templates.variables import Category, get_registry

# Where a variable or row reads. A bare variable reads the current game,
# ``.next`` the next one and ``.last`` the last one.
CURRENT = ""
NEXT = "next"
LAST = "last"
ALL_POSITIONS = (CURRENT, NEXT, LAST)

_STATS_CATEGORIES = {
    Category.RECORDS,
    Category.STREAKS,
    Category.RANKINGS,
    Category.CONFERENCE,
    Category.STANDINGS,
    Category.STATISTICS,
}
_RANKED_NAMES = {
    "home_team_ranked_the",
    "away_team_ranked_the",
    "team_name_ranked_the",
    "opponent_ranked_the",
}
_STATS_CONDITIONS = {
    "is_ranked",
    "is_ranked_opponent",
    "is_ranked_matchup",
    "is_top_ten_matchup",
    "is_conference_game",
    "win_streak",
    "loss_streak",
}
# Rank conditions need the league poll, not only the per-team payload.
_RANK_CONDITIONS = {
    "is_ranked",
    "is_ranked_opponent",
    "is_ranked_matchup",
    "is_top_ten_matchup",
}
# Conditions that read the opponent's statistics; the other statistics
# conditions read only the team's own.
_OPPONENT_CONDITIONS = {
    "is_ranked_opponent",
    "is_ranked_matchup",
    "is_top_ten_matchup",
    "is_conference_game",
}
# Variables that read fields the days-ahead preview enrichment overlays
# (``game_preview`` and GENERATED_PREVIEW_FIELDS) — directly, or through the
# generated-preview prose builder.
_PREVIEW_VARIABLES = frozenset(
    {
        "game_preview",
        "generated_preview",
        "series_summary",
        "series_score",
        "series_summary_short",
        "home_last_five",
        "away_last_five",
        "last_five_summary",
        "home_team_record",
        "away_team_record",
        "week",
        "home_total_yards_per_game",
        "away_total_yards_per_game",
        "home_rushing_yards_per_game",
        "away_rushing_yards_per_game",
        "home_points_allowed_per_game",
        "away_points_allowed_per_game",
        "home_team_ppg",
        "away_team_ppg",
    }
)
_PREVIEW_CONDITIONS = {"has_preview", "has_generated_preview", "has_structured_preview"}


@dataclass(frozen=True)
class TemplateDemand:
    """Optional reads an effective template can make while rendering.

    ``record``: a per-team statistics payload beyond the rank is read.
    ``rank``: a rank is read; it comes from the league's poll, a distinct
    request from the per-team payload.
    ``opponent_stats``: the positions whose opponent's statistics are read.
    ``preview``: the positions whose event needs days-ahead preview enrichment.
    """

    record: bool = False
    rank: bool = False
    opponent_stats: AbstractSet[str] = frozenset()
    preview: AbstractSet[str] = frozenset()

    @property
    def team_stats(self) -> bool:
        """The team's own statistics are read (the rank lives on them)."""
        return self.record or self.rank

    @property
    def any_stats(self) -> bool:
        return self.team_stats or bool(self.opponent_stats)

    def needs_opponent_stats(self, position: str = CURRENT) -> bool:
        return position in self.opponent_stats

    def needs_preview(self, position: str = CURRENT) -> bool:
        return position in self.preview

    def __or__(self, other: "TemplateDemand") -> "TemplateDemand":
        return TemplateDemand(
            record=self.record or other.record,
            rank=self.rank or other.rank,
            opponent_stats=self.opponent_stats | other.opponent_stats,
            preview=self.preview | other.preview,
        )


NOTHING = TemplateDemand()
EVERYTHING = TemplateDemand(
    record=True,
    rank=True,
    opponent_stats=frozenset(ALL_POSITIONS),
    preview=frozenset(ALL_POSITIONS),
)


class _Demand:
    """Mutable accumulator behind :class:`TemplateDemand`."""

    def __init__(self) -> None:
        self.record = False
        self.rank = False
        self.opponent_stats: set[str] = set()
        self.preview: set[str] = set()

    def variable(self, token: str) -> None:
        name, _, suffix = token.partition(".")
        if suffix not in ALL_POSITIONS:
            return
        definition = get_registry().get(name)
        category = definition.category if definition else None
        ranked_name = name in _RANKED_NAMES
        if ranked_name or (category is not None and category in _STATS_CATEGORIES):
            # A ranked article name is registered outside the statistics
            # categories and reads the rank alone.
            reads_rank = ranked_name or category is Category.RANKINGS
            self.rank = self.rank or reads_rank
            self.record = self.record or not reads_rank
            self.opponent_stats.add(suffix)
        if name in _PREVIEW_VARIABLES:
            self.preview.add(suffix)

    def text(self, value: str | None) -> None:
        for token in extract_variables(value or ""):
            self.variable(token)

    def condition(self, condition: str | None, position: str) -> None:
        if condition in _STATS_CONDITIONS:
            self.record = self.record or condition not in _RANK_CONDITIONS
            self.rank = self.rank or condition in _RANK_CONDITIONS
            if condition in _OPPONENT_CONDITIONS:
                self.opponent_stats.add(position)
        if condition in _PREVIEW_CONDITIONS:
            self.preview.add(position)

    def rows(self, rows: list[dict] | None, condition_position: str) -> None:
        for row in get_condition_selector().parse_options(rows):
            overrides = [row.field_text(field) for field in SELECTABLE_FIELDS]
            if not any(overrides) or not (row.is_default or row.condition):
                continue
            # A default row matches without evaluating its condition.
            if not row.is_default:
                self.condition(row.condition, condition_position)
            for text in overrides:
                self.text(text)

    def demand(self) -> TemplateDemand:
        return TemplateDemand(
            record=self.record,
            rank=self.rank,
            opponent_stats=frozenset(self.opponent_stats),
            preview=frozenset(self.preview),
        )


def analyse(
    fields: Iterable[str | None],
    rows: list[dict] | None = None,
    *,
    condition_position: str = CURRENT,
) -> TemplateDemand:
    """What the given format fields and conditional rows can read.

    ``condition_position`` is the game a row's condition is evaluated
    against: the current game for programme rows and event filler, the next
    game for team pregame rows and the last game for postgame and idle rows.
    """
    demand = _Demand()
    for field in fields:
        demand.text(field)
    demand.rows(rows, condition_position)
    return demand.demand()


def needs_team_stats(fields: Iterable[str | None], rows: list[dict]) -> bool:
    """Whether any team or opponent statistic is read."""
    return analyse(fields, rows).any_stats


def programme_demand(template, *, channel_fields: bool = False) -> TemplateDemand:
    """What an event or team programme template can read while rendering.

    Covers title, subtitle, description, art and XMLTV categories plus every
    conditional row. ``channel_fields`` adds the channel name and logo an
    event template also renders against the same context.
    """
    fields = [
        template.title_format,
        template.subtitle_format,
        template.description_format,
        template.program_art_url,
        *template.xmltv_categories,
    ]
    if channel_fields:
        fields += [template.channel_name_format, template.event_channel_logo_url]
    return analyse(fields, template.conditional_descriptions)


def filler_template_fields(template, *extra: Iterable[str | None]) -> list[str | None]:
    """Every text a filler register can render."""
    return [
        template.title,
        template.subtitle,
        template.description,
        template.art_url,
        *template.description_fallbacks,
        *(item for items in extra for item in items),
    ]


def team_filler_demand(config) -> TemplateDemand:
    """What a team template's enabled filler registers can read.

    Only enabled registers render. Pregame rows are evaluated against the
    next game, postgame and idle rows against the last game.
    """
    demand = NOTHING
    if config.pregame_enabled:
        demand |= analyse(
            filler_template_fields(config.pregame_template),
            config.pregame_rows,
            condition_position=NEXT,
        )
    if config.postgame_enabled:
        demand |= analyse(
            filler_template_fields(config.postgame_template),
            config.postgame_rows,
            condition_position=LAST,
        )
    if config.idle_enabled:
        offseason = config.idle_offseason
        demand |= analyse(
            filler_template_fields(
                config.idle_template,
                (offseason.title, offseason.subtitle, offseason.description),
            ),
            config.idle_rows,
            condition_position=LAST,
        )
    if config.pregame_enabled or config.postgame_enabled or config.idle_enabled:
        demand |= analyse(config.xmltv_categories)
    return demand


def event_filler_demand(config, *, pregame: bool = True, postgame: bool = True) -> TemplateDemand:
    """What an event template's filler registers can read.

    Both registers are evaluated against the channel's own event. A register
    the EPG window leaves no room for (``pregame``/``postgame`` false) never
    renders, so it asks for nothing.
    """
    demand = NOTHING
    for active, template, rows in (
        (pregame and config.pregame_enabled, config.pregame_template, config.pregame_rows),
        (postgame and config.postgame_enabled, config.postgame_template, config.postgame_rows),
    ):
        if active:
            demand |= analyse(filler_template_fields(template, config.xmltv_categories), rows)
    return demand
