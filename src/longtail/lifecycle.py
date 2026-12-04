"""Per-token lifecycle: turn a daily series into exitability evidence.

The question this module answers is not "did the price go up". It is:
**could you still sell, at satellite size, N days after you could first buy?**
That is the only question a survivability screen has to get right, and it is
measured against TARS's own live constants (``MAX_VOL_FRAC``, ``PER_TOKEN_CAP_USD``,
``MIN_MCAP_USD``, ``MAX_HOLD_S``) rather than invented thresholds.

Censoring is explicit. A token whose data ends before the hold window has
elapsed is **not** counted as a loss — it is censored, reported separately, and
excluded from the denominator. Counting it either way would be a lie in the
direction that flatters the thesis.

Entry timing is deliberately the *first* eligible day. That gives every token
the longest possible runway to the exit deadline, which makes survival easier to
demonstrate — so the resulting lost rate is a floor, not a ceiling. Choosing a
later entry (say, the day before death) would manufacture losses, which is the
same sin as sampling only dead tokens.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .coingecko import DailyPoint, DailySeries

OUTCOME_SURVIVED = "survived"
OUTCOME_LOST = "lost"
OUTCOME_CENSORED = "censored"
OUTCOME_NEVER_ELIGIBLE = "never_eligible"
OUTCOME_INSUFFICIENT = "insufficient_data"

DAY_S = 86_400.0


@dataclass
class TokenLifecycle:
    """One token's exitability evidence."""

    coin_id: str
    mint: str | None = None
    symbol: str | None = None
    observed_days: int = 0
    span_days: float = 0.0
    data_density: float = 0.0
    peak_volume_usd: float | None = None
    peak_mcap_usd: float | None = None
    peak_price_usd: float | None = None
    last_price_usd: float | None = None
    last_volume_usd: float | None = None
    last_active_ts: int | None = None
    is_dead: bool = False
    never_traded: bool = False
    price_decay_pct: float | None = None
    volume_decay_pct: float | None = None
    entry_ts: int | None = None
    first_exitable_ts: int | None = None
    last_exitable_ts: int | None = None
    exitable_days: int = 0
    exit_window_days: float | None = None
    days_to_death: float | None = None
    outcome: str = OUTCOME_INSUFFICIENT

    @property
    def sufficient(self) -> bool:
        return self.outcome != OUTCOME_INSUFFICIENT

    def seal_record(self) -> dict:
        """Canonical leaf preimage. Only measured fields — no prose."""
        return {
            "coin_id": self.coin_id,
            "mint": self.mint,
            "observed_days": self.observed_days,
            "span_days": round(self.span_days, 6),
            "peak_volume_usd": self.peak_volume_usd,
            "peak_mcap_usd": self.peak_mcap_usd,
            "last_volume_usd": self.last_volume_usd,
            "last_active_ts": self.last_active_ts,
            "is_dead": self.is_dead,
            "entry_ts": self.entry_ts,
            "last_exitable_ts": self.last_exitable_ts,
            "exitable_days": self.exitable_days,
            "exit_window_days": _round(self.exit_window_days),
            "days_to_death": _round(self.days_to_death),
            "outcome": self.outcome,
        }


def _round(value: float | None, ndigits: int = 6) -> float | None:
    return None if value is None else round(float(value), ndigits)


def exitable(point: DailyPoint, *, size_usd: float, vol_frac: float) -> bool:
    """Can ``size_usd`` be sold at <= ``vol_frac`` of that day's traded volume?

    Volume ``None`` or ``<= 0`` is not exitable: an unobserved tape is not a
    liquid one. This is the fail-closed direction, matching ``scream_filter``.
    """
    if point.volume is None or point.volume <= 0:
        return False
    return size_usd <= vol_frac * point.volume


def _dedupe(points: Iterable[DailyPoint]) -> list[DailyPoint]:
    by_ts: dict[int, DailyPoint] = {}
    for p in points:
        by_ts[int(p.ts)] = p
    return [by_ts[ts] for ts in sorted(by_ts)]


def _decay_pct(peak: float | None, last: float | None) -> float | None:
    if peak is None or last is None or peak <= 0:
        return None
    return (peak - last) / peak * 100.0


def build_lifecycle(
    series: DailySeries,
    *,
    size_usd: float,
    vol_frac: float,
    mcap_floor: float,
    hold_days: float,
    death_grace_days: float = 3.0,
    exit_slack_days: float = 2.0,
    min_observations: int = 8,
) -> TokenLifecycle:
    """Compute one token's exitability evidence from its daily series."""
    points = _dedupe(series.points)
    lc = TokenLifecycle(coin_id=series.coin_id, mint=series.mint, symbol=series.symbol)
    lc.observed_days = len(points)
    if len(points) < min_observations:
        lc.outcome = OUTCOME_INSUFFICIENT
        if points:
            lc.span_days = (points[-1].ts - points[0].ts) / DAY_S
        return lc

    first_ts, last_ts = points[0].ts, points[-1].ts
    lc.span_days = (last_ts - first_ts) / DAY_S
    lc.data_density = len(points) / (lc.span_days + 1.0)

    vols = [p.volume for p in points if p.volume is not None]
    mcaps = [p.mcap for p in points if p.mcap is not None]
    prices = [p.price for p in points if p.price is not None]
    lc.peak_volume_usd = max(vols) if vols else None
    lc.peak_mcap_usd = max(mcaps) if mcaps else None
    lc.peak_price_usd = max(prices) if prices else None
    lc.last_price_usd = points[-1].price
    lc.last_volume_usd = points[-1].volume

    active = [p.ts for p in points if p.volume is not None and p.volume > 0]
    lc.never_traded = not active
    lc.last_active_ts = max(active) if active else None
    lc.is_dead = bool(
        lc.last_active_ts is not None
        and (last_ts - lc.last_active_ts) >= death_grace_days * DAY_S
    )
    lc.price_decay_pct = _decay_pct(lc.peak_price_usd, lc.last_price_usd)
    lc.volume_decay_pct = _decay_pct(lc.peak_volume_usd, lc.last_volume_usd)

    exitable_ts = [
        p.ts for p in points if exitable(p, size_usd=size_usd, vol_frac=vol_frac)
    ]
    lc.exitable_days = len(exitable_ts)
    lc.first_exitable_ts = min(exitable_ts) if exitable_ts else None
    lc.last_exitable_ts = max(exitable_ts) if exitable_ts else None
    if lc.first_exitable_ts is not None and lc.last_exitable_ts is not None:
        lc.exit_window_days = (lc.last_exitable_ts - lc.first_exitable_ts) / DAY_S

    # Entry condition = the observable half of the scream filter: a real market
    # cap floor AND a tape deep enough to sell our size into.
    entry = next(
        (
            p
            for p in points
            if p.mcap is not None
            and p.mcap >= mcap_floor
            and exitable(p, size_usd=size_usd, vol_frac=vol_frac)
        ),
        None,
    )
    if entry is None:
        lc.outcome = OUTCOME_NEVER_ELIGIBLE
        return lc

    lc.entry_ts = entry.ts
    if lc.is_dead and lc.last_active_ts is not None:
        lc.days_to_death = (lc.last_active_ts - entry.ts) / DAY_S

    hold_ts = entry.ts + hold_days * DAY_S
    post = [p for p in points if p.ts >= hold_ts]
    if not post:
        # Data ends before the hold elapsed: censored, not a loss.
        lc.outcome = OUTCOME_CENSORED
        return lc

    # The exit is the *decision* the satellite makes at the time box, not any
    # later moment. "Survived" therefore means the tape was still deep enough
    # somewhere in [hold, hold + slack] — the days a holder would actually be
    # trying to get out. Testing "any time after the hold" would call a token
    # that died on day 8 and revived on day 300 a survivor.
    exit_deadline = hold_ts + exit_slack_days * DAY_S
    exit_points = [p for p in post if p.ts <= exit_deadline]
    survived = any(
        exitable(p, size_usd=size_usd, vol_frac=vol_frac) for p in exit_points
    )
    lc.outcome = OUTCOME_SURVIVED if survived else OUTCOME_LOST
    return lc
