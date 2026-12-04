"""Audit TARS's screening thresholds against the survivorship-blind long tail.

The satellite's constants are imported, never restated: if someone changes
``MIN_MCAP_USD`` or ``MAX_HOLD_S``, this audit moves with them and cannot
silently certify a threshold the code no longer uses.

The central measurement is deliberately narrow, because a narrow question can
be answered honestly:

    Of the tokens that ever satisfied the observable entry conditions
    (market cap >= floor AND $size sellable at <= vol_frac of daily volume),
    what fraction were *no longer* sellable at that size exactly ``hold_days``
    later?

That is a test of the 7-day time box, not a price forecast. Censored tokens
(data ends before the hold elapsed) are excluded from the denominator and
reported, because counting them as survivors flatters the screen and counting
them as losses condemns it.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Iterable

from ..meme_satellite import MAX_HOLD_S, MAX_VOL_FRAC, MIN_MCAP_USD, PER_TOKEN_CAP_USD
from .coingecko import DailySeries
from .lifecycle import (
    DAY_S,
    OUTCOME_CENSORED,
    OUTCOME_INSUFFICIENT,
    OUTCOME_LOST,
    OUTCOME_NEVER_ELIGIBLE,
    OUTCOME_SURVIVED,
    TokenLifecycle,
    build_lifecycle,
)

VERDICT_CALIBRATED = "CALIBRATED"
VERDICT_TOO_LOOSE = "THRESHOLD_TOO_LOOSE"
VERDICT_TOO_TIGHT = "THRESHOLD_TOO_TIGHT"
VERDICT_INSUFFICIENT = "INSUFFICIENT_SAMPLE"

DEFAULT_MCAP_GRID: tuple[float, ...] = (
    10_000.0,
    25_000.0,
    50_000.0,
    100_000.0,
    250_000.0,
    500_000.0,
    1_000_000.0,
)


@dataclass(frozen=True)
class AuditParams:
    """Parameters of one audit. Defaults are TARS's live satellite constants."""

    size_usd: float = PER_TOKEN_CAP_USD
    vol_frac: float = MAX_VOL_FRAC
    mcap_floor: float = MIN_MCAP_USD
    hold_days: float = MAX_HOLD_S / DAY_S
    death_grace_days: float = 3.0
    exit_slack_days: float = 2.0
    min_observations: int = 8
    min_sample: int = 30
    mcap_grid: tuple[float, ...] = DEFAULT_MCAP_GRID

    def as_dict(self) -> dict:
        return {
            "size_usd": self.size_usd,
            "vol_frac": self.vol_frac,
            "mcap_floor": self.mcap_floor,
            "hold_days": round(self.hold_days, 4),
            "death_grace_days": self.death_grace_days,
            "exit_slack_days": self.exit_slack_days,
            "min_observations": self.min_observations,
            "min_sample": self.min_sample,
            "mcap_grid": list(self.mcap_grid),
            "constants_from": "src/meme_satellite.py",
        }


@dataclass
class GridRow:
    mcap_floor: float
    admitted: int
    evaluable: int
    survived: int
    lost: int
    censored: int
    reject_rate: float | None
    lost_rate: float | None


@dataclass
class AuditResult:
    total: int = 0
    eligible: int = 0
    evaluable: int = 0
    survived: int = 0
    lost: int = 0
    censored: int = 0
    never_eligible: int = 0
    insufficient_data: int = 0
    dead_now: int = 0
    lost_rate: float | None = None
    reject_rate: float | None = None
    grid: list[GridRow] = field(default_factory=list)
    recommended_floor: float | None = None
    verdict: str = VERDICT_INSUFFICIENT
    reasons: list[str] = field(default_factory=list)
    lifecycles: list[TokenLifecycle] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "total": self.total,
            "eligible": self.eligible,
            "evaluable": self.evaluable,
            "survived": self.survived,
            "lost": self.lost,
            "censored": self.censored,
            "never_eligible": self.never_eligible,
            "insufficient_data": self.insufficient_data,
            "dead_now": self.dead_now,
            "lost_rate": _round(self.lost_rate),
            "reject_rate": _round(self.reject_rate),
            "recommended_floor": self.recommended_floor,
            "verdict": self.verdict,
            "reasons": list(self.reasons),
            "grid": [
                {
                    "mcap_floor": r.mcap_floor,
                    "admitted": r.admitted,
                    "evaluable": r.evaluable,
                    "survived": r.survived,
                    "lost": r.lost,
                    "censored": r.censored,
                    "reject_rate": _round(r.reject_rate),
                    "lost_rate": _round(r.lost_rate),
                }
                for r in self.grid
            ],
        }


def _round(value: float | None, ndigits: int = 4) -> float | None:
    return None if value is None else round(float(value), ndigits)


def _rate(numerator: int, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _reject_rate(counts: dict[str, int]) -> float | None:
    """Share of *decidable* tokens the screen turned away.

    Tokens with too few observations are excluded from the denominator: the
    screen never really saw them, and counting them as rejections would inflate
    the reject rate that the TOO_TIGHT verdict is judged on.
    """
    decidable = counts["total"] - counts["insufficient_data"]
    return _rate(decidable - counts["eligible"], decidable)


def _tally(lifecycles: Iterable[TokenLifecycle]) -> dict[str, int]:
    counts = {
        "total": 0,
        "eligible": 0,
        "evaluable": 0,
        "survived": 0,
        "lost": 0,
        "censored": 0,
        "never_eligible": 0,
        "insufficient_data": 0,
        "dead_now": 0,
    }
    for lc in lifecycles:
        counts["total"] += 1
        if lc.outcome == OUTCOME_INSUFFICIENT:
            counts["insufficient_data"] += 1
            continue
        if lc.is_dead:
            counts["dead_now"] += 1
        if lc.outcome == OUTCOME_NEVER_ELIGIBLE:
            counts["never_eligible"] += 1
            continue
        counts["eligible"] += 1
        if lc.outcome == OUTCOME_CENSORED:
            counts["censored"] += 1
        elif lc.outcome == OUTCOME_SURVIVED:
            counts["survived"] += 1
        elif lc.outcome == OUTCOME_LOST:
            counts["lost"] += 1
    counts["evaluable"] = counts["survived"] + counts["lost"]
    return counts


def audit(series: Iterable[DailySeries], params: AuditParams | None = None) -> AuditResult:
    """Run the survivorship-blind audit over a set of daily series."""
    params = params or AuditParams()
    series = list(series)

    def build(p: AuditParams) -> list[TokenLifecycle]:
        return [
            build_lifecycle(
                s,
                size_usd=p.size_usd,
                vol_frac=p.vol_frac,
                mcap_floor=p.mcap_floor,
                hold_days=p.hold_days,
                death_grace_days=p.death_grace_days,
                exit_slack_days=p.exit_slack_days,
                min_observations=p.min_observations,
            )
            for s in series
        ]

    main = build(params)
    counts = _tally(main)
    result = AuditResult(
        total=counts["total"],
        eligible=counts["eligible"],
        evaluable=counts["evaluable"],
        survived=counts["survived"],
        lost=counts["lost"],
        censored=counts["censored"],
        never_eligible=counts["never_eligible"],
        insufficient_data=counts["insufficient_data"],
        dead_now=counts["dead_now"],
        lost_rate=_rate(counts["lost"], counts["evaluable"]),
        reject_rate=_reject_rate(counts),
        lifecycles=main,
    )

    for floor in params.mcap_grid:
        grid_counts = _tally(build(replace(params, mcap_floor=floor)))
        result.grid.append(
            GridRow(
                mcap_floor=floor,
                admitted=grid_counts["eligible"],
                evaluable=grid_counts["evaluable"],
                survived=grid_counts["survived"],
                lost=grid_counts["lost"],
                censored=grid_counts["censored"],
                reject_rate=_reject_rate(grid_counts),
                lost_rate=_rate(grid_counts["lost"], grid_counts["evaluable"]),
            )
        )

    result.recommended_floor = _recommend_floor(result.grid, params.min_sample)
    result.verdict, result.reasons = _verdict(result, params)
    return result


def _recommend_floor(grid: list[GridRow], min_sample: int) -> float | None:
    """Lowest floor whose lost_rate is within 2pp of the best evaluable floor.

    Lowest, not best: a stricter floor that buys 0.3pp of survival while
    rejecting twice as many tokens is not a calibration, it is a mood.
    """
    usable = [r for r in grid if r.evaluable >= min_sample and r.lost_rate is not None]
    if not usable:
        return None
    best = min(r.lost_rate for r in usable)
    for row in usable:
        if row.lost_rate <= best + 0.02:
            return row.mcap_floor
    return usable[0].mcap_floor


def _verdict(result: AuditResult, params: AuditParams) -> tuple[str, list[str]]:
    reasons: list[str] = []
    if result.evaluable < params.min_sample:
        reasons.append(
            f"only {result.evaluable} evaluable tokens (need {params.min_sample}); "
            f"{result.censored} censored, {result.insufficient_data} with too few observations"
        )
        return VERDICT_INSUFFICIENT, reasons

    lost = result.lost_rate or 0.0
    reject = result.reject_rate or 0.0
    reasons.append(
        f"{result.evaluable} evaluable tokens: {result.survived} still sellable "
        f"{params.hold_days:.0f}d after entry, {result.lost} were not "
        f"({lost:.1%} lost exitability)"
    )
    reasons.append(
        f"{result.censored} censored (series ended before the hold elapsed) — "
        "excluded from the denominator, not counted as wins"
    )

    if lost >= 0.50:
        reasons.append(
            f"a {params.hold_days:.0f}d time box outlives the tape for most admitted "
            "tokens: MAX_HOLD_S is longer than the market it is holding"
        )
        return VERDICT_TOO_LOOSE, reasons
    if lost <= 0.10 and reject >= 0.90:
        reasons.append(
            f"the screen rejects {reject:.1%} of the tail for {lost:.1%} residual "
            "exit risk: the floor is doing very little work at a high price"
        )
        return VERDICT_TOO_TIGHT, reasons
    reasons.append(
        "residual exit risk sits in the band where the floor and the time box are "
        "both defensible; see grid for the calibration curve"
    )
    return VERDICT_CALIBRATED, reasons
