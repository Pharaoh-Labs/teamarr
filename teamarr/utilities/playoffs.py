"""Which postseason games are playoff games (#1412).

A pinned block can be limited to a season. For most leagues "postseason" and
"playoffs" are the same games. For two they are not: college football's
postseason is every bowl game, of which the College Football Playoff is 11,
and men's college basketball's holds the NCAA tournament and the College
Basketball Crown. ESPN marks a tournament game with
``competitions[0].tournamentId``, carried as ``Event.tournament_id`` and
``managed_channels.tournament_id``.

Read over the 2026-27 college football listing (48 games): all 11 playoff
games (first round through the final) carry tournament 98, the 36 other bowls
carry none. The competition type cannot stand in for it: the first round is
typed as a standard game. Men's basketball, March/April 2026: NCAA tournament
22, Crown 161.
"""

from typing import Any

from teamarr.core.types import SEASON_POSTSEASON

# The value a pinned block's season condition holds for "postseason, playoff
# games only". It is a block condition, never a season type: no event or
# channel stores it.
PLAYOFF_SEASON = "playoff"

# League -> the ESPN tournament ids that are its playoff. A league that is not
# listed has no wider postseason: every postseason game is a playoff game.
PLAYOFF_TOURNAMENTS: dict[str, frozenset[str]] = {
    "college-football": frozenset({"98"}),
    "mens-college-basketball": frozenset({"22"}),
}


# What the two postseason choices are called for a listed league (#1412): the
# block form shows them as a second choice under Postseason, and only for
# these leagues. ``sport`` lets a team or sport block, which names no league,
# offer the choice in general words.
POSTSEASON_CHOICES: dict[str, dict[str, str]] = {
    "college-football": {
        "sport": "football",
        "all": "All bowl games",
        "playoff": "CFP only",
    },
    "mens-college-basketball": {
        "sport": "basketball",
        "all": "All postseason",
        "playoff": "March Madness only",
    },
}
GENERAL_POSTSEASON_CHOICES = {"all": "All postseason", "playoff": "Playoffs only"}


def postseason_choices() -> dict:
    """The postseason sub-choices for the block form, by league and by sport."""
    return {
        "leagues": {
            league: {"all": names["all"], "playoff": names["playoff"]}
            for league, names in POSTSEASON_CHOICES.items()
        },
        "sports": {
            names["sport"]: dict(GENERAL_POSTSEASON_CHOICES)
            for names in POSTSEASON_CHOICES.values()
        },
    }


def playoff_choice_label(league: str | None) -> str:
    """What a playoff-only block is called for a league: 'CFP only'."""
    names = POSTSEASON_CHOICES.get((league or "").lower())
    return names["playoff"] if names else GENERAL_POSTSEASON_CHOICES["playoff"]


def block_season(
    season_type: str | None, league: str | None, tournament_id: str | None
) -> str | None:
    """The season a pinned block's condition is compared with.

    ``PLAYOFF_SEASON`` for a postseason game that is a playoff game, else the
    season type unchanged. In a listed league a postseason game with no
    tournament id, or another tournament's, stays plain postseason: unknown
    never counts as a playoff game.
    """
    season = (season_type or "").lower() or None
    if season != SEASON_POSTSEASON:
        return season
    tournaments = PLAYOFF_TOURNAMENTS.get((league or "").lower())
    if tournaments is None:
        return PLAYOFF_SEASON
    return PLAYOFF_SEASON if str(tournament_id or "") in tournaments else season


def event_block_season(event: Any) -> str | None:
    """``block_season`` for an event."""
    return block_season(
        getattr(event, "season_type", None),
        getattr(event, "league", None),
        getattr(event, "tournament_id", None),
    )
