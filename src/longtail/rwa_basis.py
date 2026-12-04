"""Solana tokenized-equity (xStocks) basis & closed-market dislocation audit.

Resolves the ``Basis timing | EXCLUDED`` gap documented in
``docs/solana/BACKTEST.md`` and tests the assumptions in
``docs/stocks-onchain-research.md`` and ``src/solana/stock_carry.py`` using
CoinGecko's ``xstocks-ecosystem`` history paired with underlying US equity
closes from ``src/solana/yahoo.py``.

Why CoinGecko is load-bearing here:
  xStocks' own ``api.xstocks.fi`` price endpoint is live-only (documented in
  ``src/solana/yahoo.py``). CoinGecko retains daily on-chain token prices and
  24h volumes across both regular US trading days and closed-market weekends,
  making historical basis timing and closed-market NAV drift measurable.
"""
from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import math
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from ..meme_satellite import MAX_VOL_FRAC, PER_TOKEN_CAP_USD
from ..solana.stock_carry import tokenized_stock_carry_signal
from ..solana.yahoo import UNDERLYING as YAHOO_UNDERLYING, YahooClient
from .coingecko import ATTRIBUTION, CoinGeckoClient, CoinGeckoError, DailySeries
from .seal import seal_records

XSTOCKS_CATEGORY = "xstocks-ecosystem"
DEFAULT_TURNOVER_COST_BPS = 150.0  # docs/solana/BACKTEST.md calm-regime assumption
DEFAULT_ALERT_BPS = 100.0
DEFAULT_ELEVATED_BPS = 50.0
MAX_CLOSED_GAP_DAYS = 5  # weekend + long holiday ceiling before ref is stale

SESSION_OPEN = "OPEN_MARKET"
SESSION_CLOSED = "CLOSED_MARKET"

ALERT_ALIGNED = "ALIGNED"
ALERT_ELEVATED = "ELEVATED"
ALERT_DISLOCATED = "DISLOCATED"
ALERT_NO_DATA = "NO_DATA"

VERDICT_INSUFFICIENT = "INSUFFICIENT_DATA"
VERDICT_DISLOCATED = "HIGH_DISLOCATION_RISK"
VERDICT_COVERS_COST = "BASIS_COVERS_COST"
VERDICT_TOO_THIN = "BASIS_TOO_THIN_FOR_COST"

# Publicly listed US equities / ETFs corresponding to CoinGecko xStocks IDs.
# Private / pre-IPO wrappers (e.g., spacex-xstocks) intentionally have no
# public equity ticker and are recorded as unmapped rather than guessed.
COIN_ID_UNDERLYING: dict[str, str] = {
    "apple-xstock": "AAPL",
    "tesla-xstock": "TSLA",
    "nvidia-xstock": "NVDA",
    "alphabet-xstock": "GOOGL",
    "intel-xstock": "INTC",
    "microstrategy-xstock": "MSTR",
    "circle-xstock": "CRCL",
    "sp500-xstock": "SPY",
    "nasdaq-xstock": "QQQ",
    "amazon-xstock": "AMZN",
    "meta-xstock": "META",
    "microsoft-xstock": "MSFT",
    "coinbase-xstock": "COIN",
    "hood-xstock": "HOOD",
}


def _stock_carry_default(param_name: str, fallback: float) -> float:
    """Read parameter defaults straight from ``stock_carry`` so they never drift."""
    try:
        val = inspect.signature(tokenized_stock_carry_signal).parameters[param_name].default
        return float(val) if val is not inspect.Parameter.empty else fallback
    except (KeyError, TypeError, ValueError):
        return fallback


DEFAULT_MIN_BASIS_BPS = _stock_carry_default("min_basis_bps", 5.0)
DEFAULT_MIN_CARRY_BPS = _stock_carry_default("min_carry_bps", 50.0)


def resolve_underlying(coin_id: str, symbol: str | None = None) -> str | None:
    """Map a CoinGecko xStock id/symbol to a public equity ticker, or None."""
    if coin_id in COIN_ID_UNDERLYING:
        return COIN_ID_UNDERLYING[coin_id]
    if symbol:
        up = symbol.upper()
        if up in YAHOO_UNDERLYING:
            return YAHOO_UNDERLYING[up]
        for key, ticker in YAHOO_UNDERLYING.items():
            if key.upper() == up:
                return ticker
    return None


@dataclass(frozen=True)
class BasisParams:
    """Configuration for tokenized-equity basis & closed-market risk audit."""

    min_basis_bps: float = DEFAULT_MIN_BASIS_BPS
    min_carry_bps: float = DEFAULT_MIN_CARRY_BPS
    turnover_cost_bps: float = DEFAULT_TURNOVER_COST_BPS
    alert_bps: float = DEFAULT_ALERT_BPS
    elevated_bps: float = DEFAULT_ELEVATED_BPS
    size_usd: float = PER_TOKEN_CAP_USD
    vol_frac: float = MAX_VOL_FRAC
    min_open_days: int = 20

    def as_dict(self) -> dict[str, Any]:
        return {
            "min_basis_bps": self.min_basis_bps,
            "min_carry_bps": self.min_carry_bps,
            "turnover_cost_bps": self.turnover_cost_bps,
            "alert_bps": self.alert_bps,
            "elevated_bps": self.elevated_bps,
            "size_usd": self.size_usd,
            "vol_frac": self.vol_frac,
            "min_open_days": self.min_open_days,
            "constants_from": "src/solana/stock_carry.py + src/meme_satellite.py",
        }


@dataclass(frozen=True)
class BasisPoint:
    """One aligned day comparing the Solana token price to equity close."""

    date: str
    session: str
    token_price: float
    ref_price: float
    basis_bps: float
    volume_usd: float | None
    exitable: bool


@dataclass
class AssetBasisReport:
    """Summary metrics and sealable record for one Solana xStock."""

    coin_id: str
    symbol: str
    name: str
    underlying: str
    mint: str
    points: list[BasisPoint] = field(default_factory=list)
    open_days: int = 0
    closed_days: int = 0
    latest_date: str | None = None
    latest_session: str | None = None
    latest_token_price: float | None = None
    latest_ref_price: float | None = None
    latest_basis_bps: float | None = None
    latest_volume_usd: float | None = None
    latest_exitable: bool = False
    open_median_abs_basis_bps: float | None = None
    open_p95_abs_basis_bps: float | None = None
    open_max_abs_basis_bps: float | None = None
    closed_p95_abs_basis_bps: float | None = None
    closed_max_abs_basis_bps: float | None = None
    pct_open_days_above_min_basis: float | None = None
    pct_open_days_above_turnover_cost: float | None = None
    exitable_pct: float | None = None
    alert_status: str = ALERT_NO_DATA

    def seal_record(self) -> dict[str, Any]:
        """Measured-fields leaf hashed into the Merkle tree (no prose)."""
        return {
            "coin_id": self.coin_id,
            "symbol": self.symbol,
            "underlying": self.underlying,
            "mint": self.mint,
            "open_days": self.open_days,
            "closed_days": self.closed_days,
            "latest_date": self.latest_date,
            "latest_session": self.latest_session,
            "latest_token_price": _round_opt(self.latest_token_price, 6),
            "latest_ref_price": _round_opt(self.latest_ref_price, 6),
            "latest_basis_bps": _round_opt(self.latest_basis_bps, 2),
            "open_median_abs_basis_bps": _round_opt(self.open_median_abs_basis_bps, 2),
            "open_p95_abs_basis_bps": _round_opt(self.open_p95_abs_basis_bps, 2),
            "closed_p95_abs_basis_bps": _round_opt(self.closed_p95_abs_basis_bps, 2),
            "pct_open_days_above_min_basis": _round_opt(
                self.pct_open_days_above_min_basis, 4
            ),
            "pct_open_days_above_turnover_cost": _round_opt(
                self.pct_open_days_above_turnover_cost, 4
            ),
            "exitable_pct": _round_opt(self.exitable_pct, 4),
            "alert_status": self.alert_status,
        }


def _round_opt(val: float | None, digits: int) -> float | None:
    return None if val is None else round(val, digits)


def _utc_date(ts_seconds: int | float) -> str:
    return datetime.fromtimestamp(float(ts_seconds), tz=timezone.utc).strftime("%Y-%m-%d")


def _quantile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _classify_alert(latest_basis_bps: float | None, params: BasisParams) -> str:
    if latest_basis_bps is None:
        return ALERT_NO_DATA
    mag = abs(latest_basis_bps)
    if mag >= params.alert_bps:
        return ALERT_DISLOCATED
    if mag >= params.elevated_bps:
        return ALERT_ELEVATED
    return ALERT_ALIGNED


def evaluate_asset_basis(
    *,
    coin_id: str,
    symbol: str,
    name: str,
    underlying: str,
    mint: str,
    token_series: DailySeries,
    equity_bars: list[dict[str, Any]],
    params: BasisParams,
) -> AssetBasisReport:
    """Align daily Solana xStock prices against US equity closes.

    US trading days yield ``OPEN_MARKET`` basis observations; weekends and
    market holidays yield ``CLOSED_MARKET`` drift observations against the
    most recent trading close within ``MAX_CLOSED_GAP_DAYS`` so closed-market
    gaps are never mistaken for executable open-market arbitrage.
    """
    ref_by_date: dict[str, float] = {}
    for bar in equity_bars:
        t = bar.get("t")
        close = bar.get("close")
        if t is None or close is None:
            continue
        try:
            c = float(close)
            if c > 0:
                ref_by_date[_utc_date(t)] = c
        except (TypeError, ValueError):
            continue

    sorted_dates = sorted(ref_by_date)
    date_ord_cache = {
        d: datetime.strptime(d, "%Y-%m-%d").date().toordinal() for d in sorted_dates
    }

    aligned: list[BasisPoint] = []
    for pt in sorted(token_series.points, key=lambda p: p.ts):
        if pt.price is None or pt.price <= 0:
            continue
        d = _utc_date(pt.ts)
        if d in ref_by_date:
            session = SESSION_OPEN
            ref_price = ref_by_date[d]
        else:
            pt_ord = datetime.strptime(d, "%Y-%m-%d").date().toordinal()
            prior = [rd for rd in sorted_dates if date_ord_cache[rd] < pt_ord]
            if not prior:
                continue
            prev_date = prior[-1]
            if pt_ord - date_ord_cache[prev_date] > MAX_CLOSED_GAP_DAYS:
                continue
            session = SESSION_CLOSED
            ref_price = ref_by_date[prev_date]

        basis_bps = ((pt.price - ref_price) / ref_price) * 10_000.0
        exitable = (
            pt.volume is not None
            and pt.volume > 0
            and params.size_usd <= params.vol_frac * pt.volume
        )
        aligned.append(
            BasisPoint(
                date=d,
                session=session,
                token_price=pt.price,
                ref_price=ref_price,
                basis_bps=basis_bps,
                volume_usd=pt.volume,
                exitable=exitable,
            )
        )

    open_abs = sorted(abs(p.basis_bps) for p in aligned if p.session == SESSION_OPEN)
    closed_abs = sorted(abs(p.basis_bps) for p in aligned if p.session == SESSION_CLOSED)

    report = AssetBasisReport(
        coin_id=coin_id,
        symbol=symbol,
        name=name,
        underlying=underlying,
        mint=mint,
        points=aligned,
        open_days=len(open_abs),
        closed_days=len(closed_abs),
    )
    if aligned:
        last = aligned[-1]
        report.latest_date = last.date
        report.latest_session = last.session
        report.latest_token_price = last.token_price
        report.latest_ref_price = last.ref_price
        report.latest_basis_bps = last.basis_bps
        report.latest_volume_usd = last.volume_usd
        report.latest_exitable = last.exitable
        report.exitable_pct = sum(1 for p in aligned if p.exitable) / len(aligned)

    if open_abs:
        report.open_median_abs_basis_bps = _quantile(open_abs, 0.50)
        report.open_p95_abs_basis_bps = _quantile(open_abs, 0.95)
        report.open_max_abs_basis_bps = open_abs[-1]
        report.pct_open_days_above_min_basis = (
            sum(1 for b in open_abs if b >= params.min_basis_bps) / len(open_abs)
        )
        report.pct_open_days_above_turnover_cost = (
            sum(1 for b in open_abs if b >= params.turnover_cost_bps) / len(open_abs)
        )

    if closed_abs:
        report.closed_p95_abs_basis_bps = _quantile(closed_abs, 0.95)
        report.closed_max_abs_basis_bps = closed_abs[-1]

    report.alert_status = _classify_alert(report.latest_basis_bps, params)
    return report


@dataclass
class RwaBasisAuditResult:
    reports: list[AssetBasisReport]
    unmapped_assets: list[dict[str, str]]
    skipped_non_solana: list[str]
    verdict: str
    reasons: list[str]
    summary: dict[str, Any]


def summarize_basis_audit(
    reports: list[AssetBasisReport],
    *,
    unmapped_assets: list[dict[str, str]],
    skipped_non_solana: list[str],
    params: BasisParams,
) -> RwaBasisAuditResult:
    """Compute the portfolio-level verdict and plain-English reasons."""
    evaluable = [r for r in reports if r.open_days >= params.min_open_days]
    open_medians = sorted(
        r.open_median_abs_basis_bps
        for r in evaluable
        if r.open_median_abs_basis_bps is not None
    )
    closed_p95s = sorted(
        r.closed_p95_abs_basis_bps
        for r in evaluable
        if r.closed_p95_abs_basis_bps is not None
    )
    cost_clear_rates = sorted(
        r.pct_open_days_above_turnover_cost
        for r in evaluable
        if r.pct_open_days_above_turnover_cost is not None
    )
    dislocated = [r for r in evaluable if r.alert_status == ALERT_DISLOCATED]

    med_open_basis = _quantile(open_medians, 0.50)
    med_closed_p95 = _quantile(closed_p95s, 0.50)
    med_cost_clear = _quantile(cost_clear_rates, 0.50)

    reasons: list[str] = []
    if not evaluable:
        verdict = VERDICT_INSUFFICIENT
        reasons.append(
            f"Fewer than {params.min_open_days} aligned open-market days across "
            "Solana xStocks; basis timing cannot be evaluated honestly."
        )
    elif dislocated or (med_closed_p95 is not None and med_closed_p95 >= params.alert_bps):
        verdict = VERDICT_DISLOCATED
        if dislocated:
            names = ", ".join(f"{r.symbol} ({r.latest_basis_bps:+.0f} bps)" for r in dislocated[:4])
            reasons.append(
                f"Active dislocation alert (>= {params.alert_bps:.0f} bps): {names}."
            )
        if med_closed_p95 is not None:
            reasons.append(
                f"Closed-market p95 NAV drift is {med_closed_p95:.1f} bps across "
                f"{len(evaluable)} Solana xStocks — unhedgeable while US equity rails are shut."
            )
    elif med_cost_clear is not None and med_cost_clear >= 0.25:
        verdict = VERDICT_COVERS_COST
        reasons.append(
            f"Across {len(evaluable)} Solana xStocks, basis clears the "
            f"{params.turnover_cost_bps:.0f} bps turnover hurdle on "
            f"{med_cost_clear:.1%} of open-market days (median)."
        )
    else:
        verdict = VERDICT_TOO_THIN
        reasons.append(
            f"Across {len(evaluable)} Solana xStocks, median open-market |basis| is "
            f"{med_open_basis:.1f} bps and clears the {params.turnover_cost_bps:.0f} bps "
            f"round-trip hurdle on only {med_cost_clear or 0.0:.1%} of days — "
            "confirming docs/solana/BACKTEST.md's carry cost warning."
        )

    if med_open_basis is not None and verdict != VERDICT_INSUFFICIENT:
        reasons.append(
            f"stock_carry's {params.min_basis_bps:.0f} bps trigger fires frequently, "
            f"but the {params.turnover_cost_bps:.0f} bps DBC+venue spread hurdle is the binding gate."
        )

    summary = {
        "assets_evaluable": len(evaluable),
        "assets_total": len(reports),
        "dislocated_count": len(dislocated),
        "elevated_count": sum(1 for r in evaluable if r.alert_status == ALERT_ELEVATED),
        "median_open_abs_basis_bps": _round_opt(med_open_basis, 2),
        "median_closed_p95_abs_basis_bps": _round_opt(med_closed_p95, 2),
        "median_pct_days_above_cost": _round_opt(med_cost_clear, 4),
        "unmapped_count": len(unmapped_assets),
        "skipped_non_solana_count": len(skipped_non_solana),
    }
    return RwaBasisAuditResult(
        reports=reports,
        unmapped_assets=unmapped_assets,
        skipped_non_solana=skipped_non_solana,
        verdict=verdict,
        reasons=reasons,
        summary=summary,
    )


def active_alerts(
    artifact: dict[str, Any],
    *,
    min_bps: float = DEFAULT_ALERT_BPS,
) -> list[dict[str, Any]]:
    """Return the assets whose latest basis is DISLOCATED (>= min_bps).

    Each entry carries the seal record plus the raw basis value so a webhook
    or UI can page on it without re-deriving anything. Closed-market drift is
    excluded: only OPEN_MARKET observations count as actionable alerts, since
    closed-market gaps are explicitly not executable arbitrage.
    """
    alerts: list[dict[str, Any]] = []
    for asset in artifact.get("result", {}).get("assets", []):
        latest = asset.get("latest_basis_bps")
        if latest is None:
            continue
        if asset.get("latest_session") != SESSION_OPEN:
            continue
        if abs(latest) < min_bps:
            continue
        alerts.append(
            {
                "coin_id": asset["coin_id"],
                "symbol": asset["symbol"],
                "underlying": asset["underlying"],
                "mint": asset["mint"],
                "latest_basis_bps": round(latest, 2),
                "alert_status": asset["alert_status"],
                "open_median_abs_basis_bps": asset["open_median_abs_basis_bps"],
                "exitable": asset["latest_exitable"],
                "merkle_root": artifact["seal"]["merkle_root"],
                "attribution": artifact.get("attribution", ATTRIBUTION),
            }
        )
    alerts.sort(key=lambda a: abs(a["latest_basis_bps"]), reverse=True)
    return alerts


def fire_webhook(url: str, payload: dict[str, Any], timeout_s: float = 10.0) -> bool:
    """POST an alert payload to a webhook URL. Returns True on 2xx."""
    try:
        resp = httpx.post(url, json=payload, timeout=timeout_s)
        return 200 <= resp.status_code < 300
    except (httpx.RequestError, httpx.HTTPStatusError):
        return False


def alert_webhook_url() -> str | None:
    """Read ALERT_WEBHOOK_URL from env (never committed)."""
    return os.getenv("ALERT_WEBHOOK_URL", "").strip() or None


def build_rwa_artifact(
    *,
    audit_result: RwaBasisAuditResult,
    params: BasisParams,
    seal: dict[str, Any],
    coverage: dict[str, Any],
) -> dict[str, Any]:
    """Assemble JSON artifact for API, disk persistence, and UI."""
    return {
        "schema": "tarstrade.longtail.rwa_basis/v1",
        "generated_at": time.time(),
        "generated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "attribution": ATTRIBUTION,
        "source": {
            "provider": "CoinGecko + Yahoo Finance",
            "coingecko_category": XSTOCKS_CATEGORY,
            "endpoints": [
                "/coins/list?include_platform=true",
                f"/coins/markets?category={XSTOCKS_CATEGORY}",
                "/coins/{id}/market_chart?interval=daily",
                "query1.finance.yahoo.com/v8/finance/chart/{SYM}",
            ],
        },
        "params": params.as_dict(),
        "coverage": coverage,
        "result": {
            "verdict": audit_result.verdict,
            "reasons": audit_result.reasons,
            "summary": audit_result.summary,
            "assets": [
                {
                    **r.seal_record(),
                    "name": r.name,
                    "open_max_abs_basis_bps": _round_opt(r.open_max_abs_basis_bps, 2),
                    "closed_max_abs_basis_bps": _round_opt(r.closed_max_abs_basis_bps, 2),
                    "latest_volume_usd": _round_opt(r.latest_volume_usd, 2),
                    "latest_exitable": r.latest_exitable,
                    "recent_points": [
                        {
                            "date": p.date,
                            "session": p.session,
                            "token_price": round(p.token_price, 4),
                            "ref_price": round(p.ref_price, 4),
                            "basis_bps": round(p.basis_bps, 2),
                        }
                        for p in r.points[-14:]
                    ],
                }
                for r in audit_result.reports
            ],
            "unmapped_assets": audit_result.unmapped_assets,
            "skipped_non_solana": audit_result.skipped_non_solana,
        },
        "examples": [
            r.coin_id for r in audit_result.reports if r.open_days >= params.min_open_days
        ][:8],
        "seal": seal,
    }


def to_markdown(artifact: dict[str, Any]) -> str:
    """Render a concise Markdown report with CoinGecko attribution."""
    res = artifact["result"]
    summary = res["summary"]
    params = artifact["params"]
    seal = artifact["seal"]

    lines = [
        "# TARS Solana Tokenized-Equity (xStocks) Basis & Closed-Market Risk",
        "",
        f"Generated: {artifact['generated_at_iso']}",
        "",
        f"> {artifact['attribution']}",
        "",
        "## Verdict",
        "",
        f"**{res['verdict']}**",
        "",
    ]
    lines += [f"- {r}" for r in res["reasons"]]
    lines += [
        "",
        "## Summary",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Evaluable Solana xStocks | {summary['assets_evaluable']} / {summary['assets_total']} |",
        f"| Median open-market |basis| | {_fmt_bps(summary['median_open_abs_basis_bps'])} |",
        f"| Median closed-market p95 drift | {_fmt_bps(summary['median_closed_p95_abs_basis_bps'])} |",
        f"| Days clearing {params['turnover_cost_bps']:.0f} bps hurdle (median) | {_fmt_pct(summary['median_pct_days_above_cost'])} |",
        f"| Active dislocation alerts (>= {params['alert_bps']:.0f} bps) | {summary['dislocated_count']} |",
        "",
        "## Per-Asset Basis & Closed-Market Risk",
        "",
        "| Token | Underlying | Latest Token | Ref Close | Latest Basis | Open Med | Closed p95 | Days >= Cost | Alert |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for a in res["assets"]:
        lines.append(
            f"| {a['symbol'].upper()} | {a['underlying']} | "
            f"{_fmt_usd(a['latest_token_price'])} | {_fmt_usd(a['latest_ref_price'])} | "
            f"{_fmt_signed_bps(a['latest_basis_bps'])} | {_fmt_bps(a['open_median_abs_basis_bps'])} | "
            f"{_fmt_bps(a['closed_p95_abs_basis_bps'])} | "
            f"{_fmt_pct(a['pct_open_days_above_turnover_cost'])} | {a['alert_status']} |"
        )
    lines += [
        "",
        "## Seal",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Merkle root | `{seal['merkle_root']}` |",
        f"| Leaves | {seal['leaf_count']} |",
        f"| Hash domain | `{seal['hash_domain']}` |",
        "",
        f"> {artifact['attribution']}",
    ]
    return "\n".join(lines) + "\n"


def _fmt_bps(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.1f} bps"


def _fmt_signed_bps(v: float | None) -> str:
    return "n/a" if v is None else f"{v:+.1f} bps"


def _fmt_pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.1%}"


def _fmt_usd(v: float | None) -> str:
    return "n/a" if v is None else f"${v:,.2f}"


async def run_rwa_basis_audit(
    *,
    cg_client: CoinGeckoClient,
    yahoo_client: YahooClient,
    days: str = "180",
    yahoo_range: str = "6mo",
    limit: int = 15,
    params: BasisParams | None = None,
) -> dict[str, Any]:
    """Fetch Solana xStocks + Yahoo equity closes and return the sealed artifact."""
    params = params or BasisParams()
    started = time.time()
    solana_mints = await cg_client.solana_mints()
    market_rows = await cg_client.markets_by_category(XSTOCKS_CATEGORY, per_page=250)

    reports: list[AssetBasisReport] = []
    unmapped_assets: list[dict[str, str]] = []
    skipped_non_solana: list[str] = []
    failures: dict[str, str] = {}

    selected = market_rows[:limit] if limit > 0 else market_rows
    for row in selected:
        coin_id = str(row.get("id") or "")
        symbol = str(row.get("symbol") or coin_id)
        name = str(row.get("name") or symbol)
        if not coin_id:
            continue
        mint = solana_mints.get(coin_id)
        if not mint:
            skipped_non_solana.append(coin_id)
            continue
        underlying = resolve_underlying(coin_id, symbol)
        if not underlying:
            unmapped_assets.append({"coin_id": coin_id, "symbol": symbol, "name": name})
            continue
        try:
            series = await cg_client.daily_history(
                coin_id, days=days, mint=mint, symbol=symbol
            )
            equity = await yahoo_client.daily(underlying, range_=yahoo_range)
        except (CoinGeckoError, Exception) as exc:
            failures[coin_id] = str(exc)[:120]
            continue

        reports.append(
            evaluate_asset_basis(
                coin_id=coin_id,
                symbol=symbol,
                name=name,
                underlying=underlying,
                mint=mint,
                token_series=series,
                equity_bars=equity.get("bars") or [],
                params=params,
            )
        )

    audit_res = summarize_basis_audit(
        reports,
        unmapped_assets=unmapped_assets,
        skipped_non_solana=skipped_non_solana,
        params=params,
    )
    records = [r.seal_record() for r in reports if r.open_days >= params.min_open_days]
    coverage = {
        "category_rows": len(market_rows),
        "selected_rows": len(selected),
        "evaluated": len(reports),
        "failures": failures,
        "calls_made": cg_client.calls_made,
        "cache_hits": cg_client.cache_hits,
        "elapsed_s": round(time.time() - started, 1),
    }
    seal = seal_records(records, params=params.as_dict(), coverage=coverage)
    artifact = build_rwa_artifact(
        audit_result=audit_res,
        params=params,
        seal=seal,
        coverage=coverage,
    )
    return {
        "artifact": artifact,
        "records": records,
        "seal": seal,
    }


def write_rwa_outputs(bundle: dict[str, Any], out_dir: Path) -> None:
    """Persist ``rwa_basis.json``, ``rwa_basis.md``, and ``rwa_evidence.json``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    artifact = bundle["artifact"]
    seal = bundle["seal"]
    records = bundle["records"]
    (out_dir / "rwa_basis.json").write_text(
        json.dumps(artifact, indent=2), encoding="utf-8"
    )
    (out_dir / "rwa_basis.md").write_text(to_markdown(artifact), encoding="utf-8")
    (out_dir / "rwa_evidence.json").write_text(
        json.dumps(
            {
                "merkle_root": seal["merkle_root"],
                "hash_domain": seal["hash_domain"],
                "leaf_index": seal["leaf_index"],
                "records": records,
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.longtail.rwa_basis",
        description="Solana tokenized-equity (xStocks) basis & closed-market risk audit.",
    )
    p.add_argument("--days", default="180", help="CoinGecko daily history window")
    p.add_argument("--yahoo-range", default="6mo", help="Yahoo Finance daily range")
    p.add_argument("--limit", type=int, default=15, help="max category rows to inspect")
    p.add_argument("--tier", default=None, help="pro | demo")
    p.add_argument("--api-key", default=None, help="overrides COINGECKO_API_KEY")
    p.add_argument("--out-dir", default="data/longtail")
    p.add_argument("--no-cache", action="store_true")
    return p


async def _async_main(args: argparse.Namespace) -> int:
    cg = CoinGeckoClient(
        api_key=args.api_key,
        tier=args.tier,
        use_cache=not args.no_cache,
    )
    yahoo = YahooClient()
    try:
        bundle = await run_rwa_basis_audit(
            cg_client=cg,
            yahoo_client=yahoo,
            days=args.days,
            yahoo_range=args.yahoo_range,
            limit=args.limit,
        )
        out_dir = Path(args.out_dir)
        write_rwa_outputs(bundle, out_dir)
        res = bundle["artifact"]["result"]
        print(f"Verdict: {res['verdict']}")
        for reason in res["reasons"]:
            print(f"  - {reason}")
        print(f"Wrote {out_dir / 'rwa_basis.json'} and {out_dir / 'rwa_basis.md'}")
        print(ATTRIBUTION)
        return 0
    finally:
        await cg.aclose()
        await yahoo.close()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
