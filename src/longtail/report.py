"""Assemble the audit artifact and its human-readable rendering.

Every rendering carries the CoinGecko attribution and the coverage caveat. A
number without its coverage is not evidence, and a chart without attribution is
not allowed by CoinGecko's terms.
"""
from __future__ import annotations

import time
from typing import Any

from .coingecko import ATTRIBUTION
from .policy import AuditParams, AuditResult
from .universe import Universe

COVERAGE_CAVEAT = (
    "Survivorship-blind within CoinGecko coverage: a token is in the sample only "
    "if CoinGecko ever indexed it. Tokens that never reached a listing venue are "
    "outside this audit, so the rates here are not a full launch-universe base rate."
)


def build_artifact(
    *,
    universe: Universe,
    result: AuditResult,
    params: AuditParams,
    seal: dict,
    coverage: dict[str, Any],
    series_count: int,
) -> dict:
    caveat = COVERAGE_CAVEAT
    if coverage.get("truncated"):
        caveat += (
            f" This run was stopped by its time budget after"
            f" {coverage.get('tokens_fetched', 0)} of"
            f" {coverage.get('tokens_in_sample', 0)} sampled tokens; the sample is"
            " shuffled, so the subset stays spread across the market-cap"
            " distribution rather than collapsing to the low end."
        )
    return {
        "schema": "tarstrade.longtail.audit/v1",
        "generated_at": time.time(),
        "generated_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "attribution": ATTRIBUTION,
        "coverage_caveat": caveat,
        "source": {
            "provider": "CoinGecko",
            "endpoints": [
                "/coins/list?include_platform=true",
                "/coins/markets",
                "/coins/{id}/market_chart?interval=daily",
            ],
            "batches_scanned": universe.batches_scanned,
            "rows_scanned": universe.rows_scanned,
            "solana_total_known": universe.solana_total_known,
            "sampled": universe.sampled,
            "order": universe.order,
        },
        "params": params.as_dict(),
        "coverage": {**coverage, "series_used": series_count},
        "result": result.as_dict(),
        # A few real coin ids so the verify panel can be tried without reading
        # evidence.json first. Only sealed leaves can be verified, so restrict to
        # sufficient lifecycles (insufficient ones never enter the Merkle tree).
        "examples": [
            lc.coin_id for lc in result.lifecycles if lc.coin_id and lc.sufficient
        ][:8],
        "seal": seal,
    }


def _fmt_usd(value: float | None) -> str:
    if value is None:
        return "n/a"
    if value >= 1_000_000:
        return f"${value / 1_000_000:,.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:,.1f}k"
    return f"${value:,.0f}"


def _fmt_pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def to_markdown(artifact: dict) -> str:
    result = artifact["result"]
    params = artifact["params"]
    coverage = artifact["coverage"]
    source = artifact["source"]
    seal = artifact["seal"]

    lines = [
        "# TARS long-tail survivorship audit",
        "",
        f"Generated: {artifact['generated_at_iso']}",
        "",
        f"> {artifact['attribution']}",
        "",
        "## Verdict",
        "",
        f"**{result['verdict']}**",
        "",
    ]
    lines += [f"- {reason}" for reason in result["reasons"]]
    lines += [
        "",
        "## Question",
        "",
        (
            f"Of the Solana long-tail tokens that ever satisfied TARS's observable entry "
            f"conditions (market cap >= ${params['mcap_floor']:,.0f} and ${params['size_usd']:,.0f} "
            f"sellable at <= {params['vol_frac']:.1%} of daily volume), what fraction were no "
            f"longer sellable at that size {params['hold_days']:.0f} days later?"
        ),
        "",
        "The hold figure is not invented here: it is `MAX_HOLD_S` imported from",
        "`src/meme_satellite.py`. Change the satellite and this audit moves with it.",
        "",
        "## Coverage",
        "",
        "| Measure | Value |",
        "|---|---|",
        f"| Solana tokens CoinGecko indexes | {source['solana_total_known']:,} |",
        f"| Market rows scanned (batched by id, sorted {source['order']}) | {source['rows_scanned']:,} |",
        f"| Tokens in sample | {result['total']:,} |",
        f"| Sampled tokens fetched | {coverage.get('tokens_fetched', coverage.get('series_used', 0)):,}"
        f"{' (truncated by time budget)' if coverage.get('truncated') else ''} |",
        f"| Daily series used | {coverage['series_used']:,} |",
        f"| Fetch failures | {coverage.get('fetch_failures', 0):,} |",
        f"| Dead today (zero mcap or zero volume) | {result['dead_now']:,} |",
        f"| Too few observations | {result['insufficient_data']:,} |",
        f"| Never eligible | {result['never_eligible']:,} |",
        f"| Eligible | {result['eligible']:,} |",
        f"| Censored (hold window not elapsed) | {result['censored']:,} |",
        "",
        f"> {artifact['coverage_caveat']}",
        "",
        "## Result",
        "",
        "| Outcome | Tokens |",
        "|---|---|",
        f"| Still sellable after {params['hold_days']:.0f}d | {result['survived']:,} |",
        f"| Lost exitability within {params['hold_days']:.0f}d | {result['lost']:,} |",
        f"| Censored | {result['censored']:,} |",
        "",
        f"Lost-exitability rate: **{_fmt_pct(result['lost_rate'])}** "
        f"(denominator = survived + lost = {result['evaluable']:,})",
        "",
        "## Market-cap floor calibration",
        "",
        "| Floor | Admitted | Evaluable | Reject rate | Lost within hold |",
        "|---|---|---|---|---|",
    ]
    for row in result["grid"]:
        marker = " *" if row["mcap_floor"] == result["recommended_floor"] else ""
        lines.append(
            f"| {_fmt_usd(row['mcap_floor'])}{marker} | {row['admitted']:,} | "
            f"{row['evaluable']:,} | {_fmt_pct(row['reject_rate'])} | "
            f"{_fmt_pct(row['lost_rate'])} |"
        )
    lines += [
        "",
        "* = recommended floor (lowest floor within 2pp of the best observed rate).",
        "",
        "## Seal",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Merkle root | `{seal['merkle_root']}` |",
        f"| Leaves | {seal['leaf_count']:,} |",
        f"| Hash domain | `{seal['hash_domain']}` |",
        f"| Dataset digest | `{seal['dataset_digest']}` |",
        f"| Params digest | `{seal['params_digest']}` |",
        "",
        "Verify a single token with `GET /api/v1/longtail/evidence/{coin_id}` —",
        "a tampered leaf fails closed against the published root.",
        "",
        f"> {artifact['attribution']}",
        "",
    ]
    return "\n".join(lines)
