"""Template demand: which optional reads an effective template can make.

Unit level — the analysis itself, plus registry sweeps that keep its
hand-listed classifications honest: a variable or condition that starts
reading statistics or preview-enriched fields must be classified, or the
sweep fails. The wire-level consequences live in
``tests/providers/test_espn_template_demand.py``.
"""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from teamarr.core.types import GENERATED_PREVIEW_FIELDS, Event, EventStatus, Team, TeamStats
from teamarr.services import league_mappings as lm
from teamarr.templates.conditions import ConditionEvaluator
from teamarr.templates.context import GameContext, TeamChannelContext, TemplateContext
from teamarr.templates.stats_usage import (
    _OPPONENT_CONDITIONS,
    _OPPONENT_STATS_VARIABLES,
    _OWN_STATS_VARIABLES,
    _PREVIEW_CONDITIONS,
    _PREVIEW_VARIABLES,
    _RANK_CONDITIONS,
    _RANKED_NAMES,
    _STATS_CATEGORIES,
    _STATS_CONDITIONS,
    CURRENT,
    EVERYTHING,
    LAST,
    NEXT,
    NOTHING,
    TemplateDemand,
    analyse,
    event_filler_demand,
    needs_team_stats,
    programme_demand,
    team_filler_demand,
)
from teamarr.templates.variables import get_registry


@pytest.fixture(scope="module", autouse=True)
def real_league_service(tmp_path_factory):
    """The real LeagueMappingService over one seeded temp database for the
    whole module: the sweeps run every registered variable and condition."""
    from teamarr.database.connection import get_db, init_db

    path = tmp_path_factory.mktemp("demand") / "league.db"
    init_db(path)
    prior = lm._league_mapping_service
    lm.init_league_mapping_service(lambda: get_db(path))
    yield
    lm._league_mapping_service = prior


# --- analysis ----------------------------------------------------------------


def test_names_and_times_demand_nothing():
    demand = analyse(
        ("{team_name} vs {opponent.next} at {game_time.next}", "Sports", "{sport}", None)
    )
    assert demand == NOTHING
    assert not demand.any_stats and not demand.team_stats


def test_scores_and_results_are_facts_already_on_the_event():
    demand = analyse(("{final_score}", "{result_text.last}", "{home_team_score.next}"))
    assert demand == NOTHING


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        # The team's own record costs its payload alone, not the opponent's.
        ("{team_record}", TemplateDemand(record=True)),
        ("{opponent_record.next}", TemplateDemand(opponent_record={NEXT})),
        # A perspective name reads whichever side the game puts the followed
        # team on, so both sides stay.
        ("{home_team_rank.last}", TemplateDemand(rank=True, opponent_rank={LAST})),
        ("{home_team_ranked_the}", TemplateDemand(rank=True, opponent_rank={CURRENT})),
        ("{game_preview}", TemplateDemand(preview={CURRENT})),
        ("{game_preview.next}", TemplateDemand(preview={NEXT})),
        ("{generated_preview.last}", TemplateDemand(preview={LAST})),
        # Reads the event's record first and the team's statistics after.
        (
            "{home_team_record}",
            TemplateDemand(record=True, opponent_record={CURRENT}, preview={CURRENT}),
        ),
    ],
)
def test_variables_demand_at_their_position(token, expected):
    assert analyse((token,)) == expected


def test_opponent_side_variables_fetch_the_opponent_alone():
    demand = analyse(("{opponent_streak.last}", "{opponent_rank}", "{opponent_ppg.next}"))
    assert demand == TemplateDemand(opponent_record={LAST, NEXT}, opponent_rank={CURRENT})
    assert not demand.team_stats


def test_own_side_variables_fetch_the_team_alone():
    demand = analyse(("{team_record}", "{streak}", "{team_rank_display}", "{home_record}"))
    assert demand == TemplateDemand(record=True, rank=True)
    assert not demand.needs_opponent_stats(CURRENT)


def test_demand_unions_across_fields():
    assert analyse(("{team_record}",)) | analyse(("{game_preview.next}",)) == TemplateDemand(
        record=True, preview={NEXT}
    )


def test_unknown_and_legacy_tokens_demand_nothing():
    assert analyse(("{not_a_variable}", "{team_name_pascal}", "{team_record.week}")) == NOTHING


def test_conditional_rows_count_because_they_can_win():
    rows = [
        {"condition": "is_home", "priority": 10, "template": "{opponent_record}"},
        {"condition": "win_streak", "condition_value": "3", "priority": 20, "title": "{team_name}"},
        {"condition": "is_ranked", "priority": 30, "subtitle": "#{team_rank_display}"},
        {"condition": "has_preview", "priority": 40, "template": "{team_name}"},
        {"priority": 100, "template": "{team_name} vs {opponent}"},
    ]
    assert analyse((), rows) == TemplateDemand(
        record=True, rank=True, opponent_record={CURRENT}, preview={CURRENT}
    )


def test_default_row_condition_is_not_evaluated_but_its_text_is_read():
    rows = [{"condition": "is_ranked", "priority": 100, "template": "{team_record}"}]
    assert analyse((), rows) == TemplateDemand(record=True)


def test_rows_that_can_never_be_selected_demand_nothing():
    rows = [
        {"condition": "is_ranked", "priority": 50},
        {"condition": None, "priority": 50, "template": "{team_rank}"},
    ]
    assert analyse((), rows) == NOTHING


def test_row_conditions_attach_to_the_game_they_are_evaluated_against():
    rows = [{"condition": "is_ranked_opponent", "priority": 10, "template": "{opponent}"}]
    assert analyse((), rows, condition_position=LAST) == TemplateDemand(opponent_rank={LAST})


def test_needs_team_stats_keeps_its_meaning():
    assert needs_team_stats(("{team_record}",), [])
    assert not needs_team_stats(("{team_name}",), [])


def test_programme_demand_covers_art_categories_rows_and_channel_fields():
    class Template:
        title_format = "{matchup}"
        subtitle_format = "{game_preview}"
        description_format = "{away_team_the}"
        program_art_url = "{home_team_rank_display}/cover.png"
        xmltv_categories = ["Sports", "{sport}"]
        channel_name_format = "{team_rank}"
        event_channel_logo_url = "{away_team_abbrev}/logo.png"
        conditional_descriptions = [
            {"condition": "is_home", "priority": 10, "template": "{streak}"}
        ]

    assert programme_demand(Template()) == TemplateDemand(
        record=True, rank=True, preview={CURRENT}, opponent_rank={CURRENT}
    )
    with_channel = programme_demand(Template(), channel_fields=True)
    assert with_channel.rank and with_channel.preview == {CURRENT}


def test_team_filler_demand_reads_enabled_registers_only():
    def config(**overrides):
        from teamarr.core.filler_types import FillerConfig, FillerTemplate, OffseasonFillerTemplate

        base = FillerConfig(
            pregame_template=FillerTemplate(
                title="Next: {opponent.next}",
                description="{game_preview.next}",
                description_fallbacks=["{home_team_record.next}"],
            ),
            postgame_enabled=False,
            postgame_template=FillerTemplate(title="{team_record}"),
            idle_enabled=False,
            idle_offseason=OffseasonFillerTemplate(
                description_enabled=True, description="{team_rank}"
            ),
            xmltv_categories=["{sport}"],
        )
        return replace(base, **overrides)

    demand = team_filler_demand(config())
    assert demand == TemplateDemand(record=True, opponent_record={NEXT}, preview={NEXT})

    everything = team_filler_demand(config(postgame_enabled=True, idle_enabled=True))
    assert everything == TemplateDemand(
        record=True, rank=True, opponent_record={NEXT}, preview={NEXT}
    )


def test_team_filler_rows_evaluate_against_their_reference_game():
    from teamarr.core.filler_types import FillerConfig, FillerTemplate

    config = FillerConfig(
        postgame_enabled=False,
        idle_enabled=False,
        pregame_template=FillerTemplate(title="Up next"),
        pregame_rows=[{"condition": "is_ranked_opponent", "priority": 10, "template": "Ranked"}],
    )
    assert team_filler_demand(config) == TemplateDemand(opponent_rank={NEXT})


def test_event_filler_demand_honours_the_window():
    from teamarr.consumers.filler.event_filler import EventFillerConfig
    from teamarr.core.filler_types import FillerTemplate

    config = EventFillerConfig(
        pregame_template=FillerTemplate(title="{game_preview}"),
        postgame_template=FillerTemplate(title="{home_team_record}"),
    )
    assert event_filler_demand(config, pregame=True, postgame=False) == TemplateDemand(
        preview={CURRENT}
    )
    assert event_filler_demand(config, pregame=False, postgame=True) == TemplateDemand(
        record=True, opponent_record={CURRENT}, preview={CURRENT}
    )
    assert event_filler_demand(config, pregame=False, postgame=False) == NOTHING


# --- registry sweeps --------------------------------------------------------


def _team(id_, name):
    return Team(
        id=id_,
        provider="espn",
        name=name,
        short_name=name.split()[-1],
        abbreviation=name[:3].upper(),
        league="nfl",
        sport="football",
    )


def _event(**overrides):
    event = Event(
        id="401547888",
        provider="espn",
        name="Detroit Lions at Chicago Bears",
        short_name="DET @ CHI",
        start_time=datetime(2026, 11, 18, 23, 15, tzinfo=UTC),
        home_team=_team("3", "Detroit Lions"),
        away_team=_team("4", "Chicago Bears"),
        status=EventStatus(state="pre"),
        league="nfl",
        sport="football",
    )
    return replace(event, **overrides)


FULL_STATS = TeamStats(
    record="10-2",
    wins=10,
    losses=2,
    home_record="5-1",
    away_record="5-1",
    streak="W3",
    streak_count=3,
    rank=7,
    playoff_seed=2,
    games_back=1.5,
    conference="NFC",
    conference_abbrev="NFC",
    division="North",
    conference_id="c1",
    division_id="d1",
    ppg=28.5,
    papg=19.5,
)
RANK_ONLY = TeamStats(record="", rank=7)
LOSS_STREAK_STATS = replace(FULL_STATS, streak="L2", streak_count=-2)
# A variable reads the streak family when either direction changes its output.
STATS_STUBS = (FULL_STATS, LOSS_STREAK_STATS)


def _context(team_stats=None, opponent_stats=None, event=None, *, team_id="3"):
    game = GameContext(
        event=event or _event(),
        is_home=event.home_team.id == team_id if event else team_id == "3",
        team=_team("3", "Detroit Lions"),
        opponent=_team("4", "Chicago Bears"),
        opponent_stats=opponent_stats,
    )
    return TemplateContext(
        game_context=game,
        team_config=TeamChannelContext(
            team_id=team_id, league="nfl", sport="football", team_name="Detroit Lions"
        ),
        team_stats=team_stats,
    )


def _extract(definition, ctx):
    try:
        return definition.extractor(ctx, ctx.game_context)
    except Exception as e:  # noqa: BLE001 - a raising extractor raises either way
        return ("error", type(e).__name__)


def _reads_stats(name):
    definition = get_registry().get(name)
    return name in _RANKED_NAMES or (definition and definition.category in _STATS_CATEGORIES)


@pytest.mark.parametrize("definition", get_registry().all_variables(), ids=lambda d: d.name)
def test_only_classified_variables_read_team_statistics(definition):
    """An unclassified variable must not read team or opponent statistics."""
    if _reads_stats(definition.name):
        pytest.skip("classified as a statistics variable")
    bare = _extract(definition, _context())
    assert _extract(definition, _context(team_stats=FULL_STATS)) == bare
    assert _extract(definition, _context(opponent_stats=FULL_STATS)) == bare


def _reads_side(definition, team_id):
    """Whether filling one side changes the extractor's output, per perspective.

    Returns (reads_own, reads_opponent, reads_both) for the perspective of
    ``team_id`` — the Lions sit home, the Bears away. Each side is probed
    with both streak directions so W/L-specific variables read as reads.
    """
    bare = _extract(definition, _context(team_id=team_id))

    def changed(**stats):
        return _extract(definition, _context(team_id=team_id, **stats)) != bare

    own = any(changed(team_stats=s) for s in STATS_STUBS)
    opp = any(changed(opponent_stats=s) for s in STATS_STUBS)
    both = any(changed(team_stats=s, opponent_stats=s) for s in STATS_STUBS)
    return own, opp, both


@pytest.mark.parametrize(
    "definition",
    [d for d in get_registry().all_variables() if _reads_stats(d.name)],
    ids=lambda d: d.name,
)
def test_classified_variables_read_their_declared_side(definition):
    """Each statistics variable fetches the side whose statistics it reads.

    Own-side variables read the team's payload from either perspective;
    opponent-side ones the game's opponent from either perspective; the
    perspective pairs ({home_team_record}, {away_team_rank}, …) and matchup
    variables switch sides with the perspective or need both at once — the
    conservative middle that keeps both reads.
    """
    name = definition.name
    home = _reads_side(definition, "3")
    away = _reads_side(definition, "4")
    pure_own = all(own and not opp for own, opp, _ in (home, away))
    pure_opponent = all(opp and not own for own, opp, _ in (home, away))
    if name in _OWN_STATS_VARIABLES:
        assert pure_own, (name, home, away)
    elif name in _OPPONENT_STATS_VARIABLES:
        assert pure_opponent, (name, home, away)
    else:
        # Perspective pair or matchup: it must read in both perspectives, and
        # its behaviour must not collapse to one declared side.
        assert not pure_own and not pure_opponent, (name, home, away)
        assert all(both for _, _, both in (home, away)) or home[:2] != away[:2], (
            name,
            home,
            away,
        )


@pytest.mark.parametrize("condition", sorted(_STATS_CONDITIONS))
def test_stats_conditions_demand_the_sides_they_read(condition):
    """A condition's demand names the side whose statistics it evaluates."""
    demand = analyse((), [{"condition": condition, "priority": 10, "template": "x"}])
    if condition in _OPPONENT_CONDITIONS:
        assert demand.needs_opponent_stats(CURRENT)
        if condition in _RANK_CONDITIONS:
            assert demand.opponent_rank and not demand.opponent_record
        else:
            assert demand.opponent_record and not demand.opponent_rank
    else:
        assert not demand.needs_opponent_stats(CURRENT)
        assert demand.team_stats


@pytest.mark.parametrize("definition", get_registry().all_variables(), ids=lambda d: d.name)
def test_only_classified_variables_read_preview_fields(definition):
    """An unclassified variable must not read fields the preview enrichment overlays."""
    if definition.name in _PREVIEW_VARIABLES:
        pytest.skip("classified as a preview variable")
    enriched = replace(
        _event(), game_preview="Preview copy", **{f: "7" for f in GENERATED_PREVIEW_FIELDS}
    )
    bare = _extract(definition, _context())
    assert _extract(definition, _context(event=enriched)) == bare


def _evaluator_conditions():
    return sorted(
        name.removeprefix("_eval_")
        for name in dir(ConditionEvaluator())
        if name.startswith("_eval_")
    )


@pytest.mark.parametrize("condition", _evaluator_conditions())
def test_conditions_that_read_optional_data_are_classified(condition):
    evaluator = ConditionEvaluator()
    enriched = replace(
        _event(), game_preview="Preview copy", **{f: "7" for f in GENERATED_PREVIEW_FIELDS}
    )

    def result(ctx, game):
        return evaluator.evaluate(condition, None, ctx, game)

    bare = result(_context(), _context().game_context)
    both = _context(team_stats=FULL_STATS, opponent_stats=FULL_STATS)
    reads_stats = result(both, both.game_context) != bare
    reads_rank = result(_context(team_stats=RANK_ONLY), _context().game_context) != bare
    reads_opponent = result(_context(), both.game_context) != bare
    reads_preview = result(_context(event=enriched), _context(event=enriched).game_context) != bare

    if reads_stats:
        assert condition in _STATS_CONDITIONS
    if reads_rank:
        assert condition in _RANK_CONDITIONS
    if reads_opponent:
        assert condition in _OPPONENT_CONDITIONS
    if reads_preview:
        assert condition in _PREVIEW_CONDITIONS


def test_everything_and_nothing_are_the_two_extremes():
    assert EVERYTHING.team_stats and EVERYTHING.needs_preview(LAST)
    assert EVERYTHING.needs_opponent_record(NEXT) and EVERYTHING.needs_opponent_rank(LAST)
    assert NOTHING == TemplateDemand()
