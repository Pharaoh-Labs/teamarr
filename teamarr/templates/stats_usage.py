"""Determine whether rendering an event needs per-team statistics."""

from collections.abc import Iterable

from teamarr.templates.conditions import SELECTABLE_FIELDS, get_condition_selector
from teamarr.templates.validation import extract_variables
from teamarr.templates.variables import Category, get_registry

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


def needs_team_stats(fields: Iterable[str | None], rows: list[dict]) -> bool:
    texts = list(fields)
    for row in get_condition_selector().parse_options(rows):
        overrides = [row.field_text(field) for field in SELECTABLE_FIELDS]
        if not any(overrides) or not (row.is_default or row.condition):
            continue
        if not row.is_default and row.condition in _STATS_CONDITIONS:
            return True
        texts.extend(overrides)
    for text in texts:
        for token in extract_variables(text or ""):
            name = token.partition(".")[0]
            definition = get_registry().get(name)
            if name in _RANKED_NAMES or (definition and definition.category in _STATS_CATEGORIES):
                return True
    return False
