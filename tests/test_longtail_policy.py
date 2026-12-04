"""Long-tail policy audit: verdicts, grid, and censoring discipline.

The audit must import TARS's live satellite constants rather than restate them,
so a threshold change cannot leave a stale certificate behind.
"""
import pytest

from src.longtail.coingecko import DailyPoint, DailySeries
from src.longtail.policy import (
    VERDICT_CALIBRATED,
    VERDICT_INSUFFICIENT,
    VERDICT_TOO_LOOSE,
    VERDICT_TOO_TIGHT,
    AuditParams,
    audit,
)
from src.meme_satellite import MAX_HOLD_S, MAX_VOL_FRAC, MIN_MCAP_USD, PER_TOKEN_CAP_USD

DAY = 86_400
T0 = 1_700_000_000


def _series(coin_id, rows):
    return DailySeries(
        coin_id=coin_id,
        mint="Mint" + coin_id,
        points=[
            DailyPoint(ts=T0 + d * DAY, price=1.0, volume=v, mcap=m) for d, v, m in rows
        ],
    )


def survivor(coin_id, days=30, mcap=50_000.0):
    return _series(coin_id, [(d, 1_000_000.0, mcap) for d in range(days)])


def loser(coin_id, days=30, mcap=50_000.0):
    rows = [(d, 1_000_000.0, mcap) for d in range(3)]
    rows += [(d, 10.0, mcap) for d in range(3, days)]
    return _series(coin_id, rows)


def never_eligible(coin_id, days=30, mcap=500.0):
    return _series(coin_id, [(d, 1_000_000.0, mcap) for d in range(days)])


def censored(coin_id, days=10, mcap=50_000.0):
    """Eligible only on the last two days, so the 7d hold cannot elapse."""
    rows = [(d, 1_000_000.0, 500.0) for d in range(days - 2)]
    rows += [(d, 1_000_000.0, mcap) for d in range(days - 2, days)]
    return _series(coin_id, rows)


class TestParamsComeFromTheSatellite:
    def test_defaults_are_the_live_constants(self):
        p = AuditParams()
        assert p.size_usd == PER_TOKEN_CAP_USD
        assert p.vol_frac == MAX_VOL_FRAC
        assert p.mcap_floor == MIN_MCAP_USD
        assert p.hold_days == pytest.approx(MAX_HOLD_S / DAY)

    def test_as_dict_is_serialisable(self):
        d = AuditParams().as_dict()
        assert d["hold_days"] == 7.0
        assert d["constants_from"] == "src/meme_satellite.py"


class TestCounting:
    def test_eligible_and_evaluable(self):
        result = audit([survivor("a"), loser("b"), never_eligible("c")], AuditParams())
        assert result.total == 3
        assert result.eligible == 2
        assert result.evaluable == 2
        assert result.never_eligible == 1
        assert result.lost == 1
        assert result.survived == 1
        assert result.lost_rate == pytest.approx(0.5)

    def test_censored_is_excluded_from_the_denominator(self):
        result = audit(
            [survivor(f"s{i}") for i in range(30)] + [censored(f"c{i}") for i in range(30)],
            AuditParams(),
        )
        assert result.censored == 30
        assert result.evaluable == 30
        assert result.lost_rate == pytest.approx(0.0)

    def test_insufficient_data_does_not_inflate_the_reject_rate(self):
        """A token with no usable history was never seen by the screen."""
        result = audit(
            [survivor(f"s{i}") for i in range(10)]
            + [_series(f"t{i}", [(0, 1_000_000.0, 50_000.0)]) for i in range(90)],
            AuditParams(),
        )
        assert result.insufficient_data == 90
        # every decidable token was admitted
        assert result.reject_rate == pytest.approx(0.0)

    def test_empty_input_is_insufficient_not_a_pass(self):
        result = audit([], AuditParams())
        assert result.verdict == VERDICT_INSUFFICIENT
        assert result.lost_rate is None


class TestVerdicts:
    def test_insufficient_below_min_sample(self):
        result = audit([survivor(f"s{i}") for i in range(5)], AuditParams())
        assert result.verdict == VERDICT_INSUFFICIENT

    def test_too_loose_when_half_lose_exitability(self):
        result = audit(
            [survivor(f"s{i}") for i in range(60)] + [loser(f"l{i}") for i in range(60)],
            AuditParams(),
        )
        assert result.evaluable == 120
        assert result.verdict == VERDICT_TOO_LOOSE

    def test_calibrated_band(self):
        result = audit(
            [survivor(f"s{i}") for i in range(80)] + [loser(f"l{i}") for i in range(20)],
            AuditParams(),
        )
        assert result.lost_rate == pytest.approx(0.2)
        assert result.verdict == VERDICT_CALIBRATED

    def test_too_tight_when_rejecting_everything_for_nothing(self):
        result = audit(
            [survivor(f"s{i}") for i in range(40)]
            + [never_eligible(f"n{i}") for i in range(400)],
            AuditParams(),
        )
        assert result.evaluable == 40
        assert result.reject_rate > 0.90
        assert result.verdict == VERDICT_TOO_TIGHT

    def test_reasons_always_explain_the_verdict(self):
        result = audit([survivor(f"s{i}") for i in range(40)], AuditParams())
        assert result.reasons
        assert any("censored" in r for r in result.reasons)


class TestGrid:
    def test_grid_covers_every_floor(self):
        result = audit([survivor("a")], AuditParams())
        assert len(result.grid) == len(AuditParams().mcap_grid)

    def test_stricter_floor_admits_fewer(self):
        result = audit([survivor(f"s{i}", mcap=50_000.0) for i in range(40)], AuditParams())
        by_floor = {row.mcap_floor: row for row in result.grid}
        assert by_floor[10_000.0].admitted == 40
        assert by_floor[50_000.0].admitted == 40
        assert by_floor[100_000.0].admitted == 0

    def test_recommends_the_lowest_floor_within_two_points(self):
        result = audit([survivor(f"s{i}", mcap=50_000.0) for i in range(40)], AuditParams())
        assert result.recommended_floor == 10_000.0

    def test_no_recommendation_without_a_sample(self):
        result = audit([survivor("a")], AuditParams())
        assert result.recommended_floor is None


class TestSerialisation:
    def test_result_dict_round_trips(self):
        import json

        result = audit([survivor("a"), loser("b")], AuditParams())
        blob = json.dumps(result.as_dict())
        assert '"verdict"' in blob
        assert '"grid"' in blob
