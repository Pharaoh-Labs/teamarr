"""Stream Stats rules: scaled points and any stat key (#1171).

A scaled condition ("metric|per|unit:baseline:cap") lets one score rule replace
a ladder of thresholds: the rule earns its points once per whole unit the stat
sits above the baseline, limited to the cap. A condition may also name any key
found in a stream's stats, such as one a stream checker writes.
"""

import pytest

from teamarr.database.channels.types import ManagedChannelStream
from teamarr.database.settings.types import StreamOrderingRule
from teamarr.services.stream_ordering import BAND_STRIDE, NO_MATCH_PRIORITY, StreamOrderingService


def _stream(stats: dict | None, stream_id: int = 1) -> ManagedChannelStream:
    return ManagedChannelStream(
        id=stream_id, managed_channel_id=1, dispatcharr_stream_id=stream_id, stream_stats=stats
    )


def _score_rule(value: str, points: int) -> StreamOrderingRule:
    return StreamOrderingRule("stats_metric", value, 50, mode="score", points=points)


def _points(value: str, points: int, stats: dict | None) -> int:
    service = StreamOrderingService([_score_rule(value, points)])
    _, _, total = service._resolve_band_and_score(_stream(stats), None)
    return total


class TestParseScale:
    @pytest.mark.parametrize(
        "spec,expected",
        [
            ("200:0:50", (200.0, 0.0, 50.0)),
            ("200", (200.0, 0.0, 0.0)),
            ("200::", (200.0, 0.0, 0.0)),
            ("0.5:2000:", (0.5, 2000.0, 0.0)),
            ("200:-100:50", (200.0, -100.0, 50.0)),
        ],
    )
    def test_reads_unit_baseline_cap(self, spec, expected):
        assert StreamOrderingService.parse_scale(spec) == expected

    @pytest.mark.parametrize(
        "spec", ["", "0:0:50", "-5:0:50", "abc", "200:x:50", "200:0:-1", "200:0:50:9", "inf", "nan"]
    )
    def test_malformed_is_none(self, spec):
        assert StreamOrderingService.parse_scale(spec) is None


class TestScaledPoints:
    VALUE = "ffmpeg_output_bitrate|per|200:0:50"

    @pytest.mark.parametrize(
        "bitrate,expected",
        [(199, 0), (200, 1), (399, 1), (400, 2), (6000, 30), (10000, 50), (50000, 50)],
    )
    def test_one_rule_replaces_the_ladder(self, bitrate, expected):
        assert _points(self.VALUE, 1, {"ffmpeg_output_bitrate": bitrate}) == expected

    def test_points_are_per_step(self):
        assert (
            _points("ffmpeg_output_bitrate|per|1000:0:", 5, {"ffmpeg_output_bitrate": 4500}) == 20
        )

    def test_baseline_is_where_counting_starts(self):
        value = "ffmpeg_output_bitrate|per|1000:2000:"
        assert _points(value, 10, {"ffmpeg_output_bitrate": 2999}) == 0
        assert _points(value, 10, {"ffmpeg_output_bitrate": 3000}) == 10
        assert _points(value, 10, {"ffmpeg_output_bitrate": 5500}) == 30

    def test_no_cap_means_no_rule_limit(self):
        assert _points("source_fps|per|1::", 1, {"source_fps": 240}) == 240

    def test_negative_points_are_capped_in_their_direction(self):
        value = "dropped_frames|per|10:0:30"
        assert _points(value, -5, {"dropped_frames": 25}) == -10
        assert _points(value, -5, {"dropped_frames": 900}) == -30

    @pytest.mark.parametrize(
        "stats", [None, {}, {"source_fps": 60}, {"ffmpeg_output_bitrate": "n/a"}]
    )
    def test_an_unknown_stat_earns_nothing(self, stats):
        assert _points(self.VALUE, 1, stats) == 0

    def test_below_the_first_step_the_rule_does_not_match(self):
        service = StreamOrderingService([_score_rule(self.VALUE, 1)])
        assert (
            service.evaluate_rules(_stream({"ffmpeg_output_bitrate": 150}))[0].type == "catch_all"
        )

    def test_other_conditions_gate_the_scaled_one(self):
        value = "resolution_height|>=|720;ffmpeg_output_bitrate|per|1000:0:"
        hd = {"resolution": "1280x720", "ffmpeg_output_bitrate": 5000}
        sd = {"resolution": "720x480", "ffmpeg_output_bitrate": 5000}
        assert _points(value, 2, hd) == 10
        assert _points(value, 2, sd) == 0

    def test_a_malformed_scale_earns_nothing_and_does_not_match(self):
        assert _points("ffmpeg_output_bitrate|per|0:0:50", 1, {"ffmpeg_output_bitrate": 9000}) == 0

    def test_a_fixed_rule_is_unchanged(self):
        assert _points("ffmpeg_output_bitrate|>=|4000", 30, {"ffmpeg_output_bitrate": 9000}) == 30
        assert _points("ffmpeg_output_bitrate|>=|4000", 30, {"ffmpeg_output_bitrate": 100}) == 0

    def test_a_higher_stat_sorts_earlier(self):
        service = StreamOrderingService([_score_rule(self.VALUE, 1)])
        low = service.compute_priority(_stream({"ffmpeg_output_bitrate": 2000}))
        high = service.compute_priority(_stream({"ffmpeg_output_bitrate": 8000}))
        none = service.compute_priority(_stream(None))
        assert high < low < none
        assert none == NO_MATCH_PRIORITY * BAND_STRIDE
        assert low == NO_MATCH_PRIORITY * BAND_STRIDE - 10
        assert high == NO_MATCH_PRIORITY * BAND_STRIDE - 40

    def test_the_explainer_shows_the_points_this_stream_earned(self):
        service = StreamOrderingService([_score_rule(self.VALUE, 1)])
        evaluations = service.evaluate_rules(_stream({"ffmpeg_output_bitrate": 6000}))
        scored = [e for e in evaluations if e.mode == "score"]
        assert [(e.value, e.points) for e in scored] == [(self.VALUE, 30)]

    def test_on_a_priority_rule_the_scaled_condition_only_gates(self):
        rule = StreamOrderingRule("stats_metric", self.VALUE, 7)
        service = StreamOrderingService([rule])
        assert service.compute_priority(_stream({"ffmpeg_output_bitrate": 9000})) == 7
        assert (
            service.compute_priority(_stream({"ffmpeg_output_bitrate": 100})) == NO_MATCH_PRIORITY
        )


class TestCustomStatKey:
    """Any key in a stream's stats can be named, such as one a checker writes."""

    def test_a_checker_key_matches_like_a_built_in_one(self):
        assert _points("alive|=|0", -500, {"alive": 0}) == -500
        assert _points("alive|=|0", -500, {"alive": 1}) == 0
        assert _points("blank_detected|=|1", -200, {"blank_detected": "1"}) == -200

    def test_a_key_the_stream_lacks_is_unknown(self):
        assert _points("alive|=|0", -500, {"source_fps": 60}) == 0
        assert _points("alive|is_unknown|", 5, {"source_fps": 60}) == 5

    def test_a_custom_key_can_be_scaled(self):
        assert _points("quality_score|per|10:0:40", 4, {"quality_score": 87}) == 32
