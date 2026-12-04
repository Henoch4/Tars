"""Long-tail lifecycle: exitability, death, and censoring semantics.

Pins the three ways this measurement can lie and refuses all of them:
a gap is unobserved (not zero volume), a series that ends before the hold
window is censored (not a win and not a loss), and a token below the market-cap
floor is never eligible (not a survivor).
"""
import pytest

from src.longtail.coingecko import DailyPoint, DailySeries
from src.longtail.lifecycle import (
    OUTCOME_CENSORED,
    OUTCOME_INSUFFICIENT,
    OUTCOME_LOST,
    OUTCOME_NEVER_ELIGIBLE,
    OUTCOME_SURVIVED,
    build_lifecycle,
    exitable,
)

DAY = 86_400
T0 = 1_700_000_000


def series(rows):
    """rows: list of (day_offset, price, volume, mcap) -> DailySeries."""
    return DailySeries(
        coin_id="tok",
        mint="MintTok",
        symbol="TOK",
        points=[
            DailyPoint(ts=T0 + day * DAY, price=p, volume=v, mcap=m)
            for day, p, v, m in rows
        ],
    )


def lc(rows, *, hold_days=7, mcap_floor=10_000, size_usd=100, vol_frac=0.01,
       min_observations=3, death_grace_days=3):
    return build_lifecycle(
        series(rows),
        size_usd=size_usd,
        vol_frac=vol_frac,
        mcap_floor=mcap_floor,
        hold_days=hold_days,
        death_grace_days=death_grace_days,
        min_observations=min_observations,
    )


class TestExitability:
    def test_missing_volume_is_not_liquid(self):
        assert exitable(DailyPoint(ts=0, volume=None), size_usd=100, vol_frac=0.01) is False

    def test_zero_volume_is_not_liquid(self):
        assert exitable(DailyPoint(ts=0, volume=0.0), size_usd=100, vol_frac=0.01) is False

    def test_size_against_one_percent_of_volume(self):
        # 100 is 1% of 10_000 exactly -> sellable at the boundary
        assert exitable(DailyPoint(ts=0, volume=10_000.0), size_usd=100, vol_frac=0.01)
        # one dollar short of the boundary -> not sellable
        assert not exitable(DailyPoint(ts=0, volume=9_999.0), size_usd=100, vol_frac=0.01)


class TestOutcomes:
    def test_lost_when_tape_dies_within_hold(self):
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(6)]
        rows += [(d, 1.0, 10.0, 50_000.0) for d in range(6, 30)]
        out = lc(rows)
        assert out.outcome == OUTCOME_LOST
        assert out.entry_ts == T0

    def test_survived_when_tape_persists(self):
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(30)]
        assert lc(rows).outcome == OUTCOME_SURVIVED

    def test_revival_after_the_exit_window_does_not_count_as_survival(self):
        """Dying on day 7 and reviving on day 30 is still a failed exit."""
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(7)]
        rows += [(d, 1.0, 0.0, 50_000.0) for d in range(7, 30)]
        rows += [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(30, 40)]
        assert lc(rows).outcome == OUTCOME_LOST

    def test_exit_slack_allows_a_late_but_close_exit(self):
        """A tape that is thin on day 7 but deep again on day 8 is an exit."""
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(7)]
        rows += [(7, 1.0, 0.0, 50_000.0)]
        rows += [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(8, 20)]
        assert lc(rows).outcome == OUTCOME_SURVIVED

    def test_censored_when_series_ends_before_hold(self):
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(5)]
        assert lc(rows).outcome == OUTCOME_CENSORED

    def test_never_eligible_below_mcap_floor(self):
        rows = [(d, 1.0, 1_000_000.0, 500.0) for d in range(30)]
        assert lc(rows).outcome == OUTCOME_NEVER_ELIGIBLE

    def test_never_eligible_without_liquidity(self):
        rows = [(d, 1.0, 10.0, 50_000.0) for d in range(30)]
        assert lc(rows).outcome == OUTCOME_NEVER_ELIGIBLE

    def test_insufficient_observations(self):
        rows = [(0, 1.0, 1_000_000.0, 50_000.0)]
        out = lc(rows)
        assert out.outcome == OUTCOME_INSUFFICIENT
        assert out.sufficient is False


class TestDeath:
    def test_death_after_grace_window(self):
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(10)]
        rows += [(d, 1.0, 0.0, 50_000.0) for d in range(10, 21)]
        out = lc(rows)
        assert out.is_dead is True
        assert out.last_active_ts == T0 + 9 * DAY
        assert out.days_to_death == pytest.approx(9.0)

    def test_recent_volume_is_not_dead(self):
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(20)]
        assert lc(rows).is_dead is False

    def test_never_traded_is_not_called_dead(self):
        rows = [(d, 1.0, None, 50_000.0) for d in range(20)]
        out = lc(rows)
        assert out.never_traded is True
        assert out.is_dead is False


class TestGapsAndDecay:
    def test_gap_day_is_unobserved_not_zero(self):
        rows = [(0, 1.0, 1_000_000.0, 50_000.0),
                (1, 1.0, None, 50_000.0),
                (2, 1.0, 1_000_000.0, 50_000.0)]
        out = lc(rows, hold_days=1)
        # the gap is not counted as an exitable day
        assert out.exitable_days == 2

    def test_duplicate_timestamps_collapse(self):
        rows = [(0, 1.0, 1_000_000.0, 50_000.0)] * 3
        out = lc(rows, min_observations=1)
        assert out.observed_days == 1

    def test_volume_decay_is_measured(self):
        rows = [(0, 1.0, 1_000_000.0, 50_000.0), (1, 1.0, 1_000.0, 50_000.0)]
        out = lc(rows, min_observations=2)
        assert out.volume_decay_pct == pytest.approx(99.9)

    def test_exit_window_spans_first_to_last_exitable_day(self):
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(4)]
        rows += [(d, 1.0, 10.0, 50_000.0) for d in range(4, 10)]
        out = lc(rows, min_observations=3)
        assert out.first_exitable_ts == T0
        assert out.last_exitable_ts == T0 + 3 * DAY
        assert out.exit_window_days == pytest.approx(3.0)


class TestSealRecord:
    def test_seal_record_is_measured_only(self):
        rows = [(d, 1.0, 1_000_000.0, 50_000.0) for d in range(30)]
        rec = lc(rows).seal_record()
        assert rec["coin_id"] == "tok"
        assert rec["outcome"] == OUTCOME_SURVIVED
        assert set(rec) == {
            "coin_id", "mint", "observed_days", "span_days", "peak_volume_usd",
            "peak_mcap_usd", "last_volume_usd", "last_active_ts", "is_dead",
            "entry_ts", "last_exitable_ts", "exitable_days", "exit_window_days",
            "days_to_death", "outcome",
        }
