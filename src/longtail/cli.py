"""CLI: run the long-tail survivorship audit end to end.

    python -m src.longtail.cli --sample 250 --days 365

Writes ``data/longtail/audit.json``, ``audit.md`` and ``evidence.json`` and
prints a summary. Network is required (CoinGecko); everything downstream of the
fetch is pure arithmetic and is covered offline by tests.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from pathlib import Path

from .coingecko import ATTRIBUTION, CoinGeckoAuthError, CoinGeckoClient, CoinGeckoError, DailySeries
from .policy import AuditParams, audit
from .report import build_artifact, to_markdown
from .seal import seal_records
from .universe import build_universe


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m src.longtail.cli",
        description="Survivorship-blind audit of TARS's long-tail screening thresholds.",
    )
    p.add_argument(
        "--sample",
        type=int,
        default=250,
        help="stratified sample size drawn evenly across the market-cap-sorted "
        "Solana universe (0 = every token CoinGecko indexes)",
    )
    p.add_argument("--days", default="365", help="history window passed to CoinGecko")
    p.add_argument("--tier", default=None, help="pro | demo (default: from COINGECKO_TIER)")
    p.add_argument("--api-key", default=None, help="overrides COINGECKO_API_KEY")
    p.add_argument("--cache-dir", default=None)
    p.add_argument(
        "--min-interval",
        type=float,
        default=None,
        help="seconds between requests (default: 0.25 with a Pro key, 2.2 otherwise; "
        "the client widens this automatically when CoinGecko answers 429)",
    )
    p.add_argument("--no-cache", action="store_true")
    p.add_argument(
        "--budget-seconds",
        type=float,
        default=0.0,
        help="stop fetching after this long and report on what was collected "
        "(0 = no limit). The sample is shuffled, so a truncated run is still a "
        "random subset of the distribution rather than the low end only.",
    )
    p.add_argument("--out-dir", default="data/longtail")
    p.add_argument("--quiet", action="store_true")
    return p


def _say(args: argparse.Namespace, message: str) -> None:
    if not args.quiet:
        print(message, flush=True)


async def run(args: argparse.Namespace) -> int:
    client = CoinGeckoClient(
        api_key=args.api_key,
        tier=args.tier,
        cache_dir=args.cache_dir,
        min_interval_s=args.min_interval,
        use_cache=not args.no_cache,
    )
    started = time.time()
    try:
        _say(args, "Scanning CoinGecko for the Solana long-tail universe ...")
        universe = await build_universe(client, sample=args.sample or None)
        if not universe.entries:
            print("No Solana tokens found.", file=sys.stderr)
            return 2

        entries = universe.entries
        _say(
            args,
            f"  {len(entries)} Solana tokens in sample "
            f"({universe.solana_total_known:,} indexed on Solana; "
            f"{universe.dead_count()} dead today); fetching daily history",
        )

        series: list[DailySeries] = []
        failures: Counter[str] = Counter()
        deadline = started + args.budget_seconds if args.budget_seconds else None
        truncated = False
        processed = 0
        for i, entry in enumerate(entries, 1):
            if deadline is not None and time.time() > deadline:
                truncated = True
                _say(
                    args,
                    f"  budget of {args.budget_seconds:.0f}s reached after "
                    f"{processed} tokens; reporting on what was collected",
                )
                break
            try:
                series.append(
                    await client.daily_history(
                        entry.coin_id,
                        days=args.days,
                        mint=entry.mint,
                        symbol=entry.symbol,
                    )
                )
            except CoinGeckoAuthError:
                raise
            except CoinGeckoError as exc:
                failures[str(exc)[:100]] += 1
            processed = i
            if i % 25 == 0:
                _say(args, f"  fetched {i}/{len(entries)} ({client.cache_hits} cache hits)")

        if not series:
            print("No daily series could be fetched.", file=sys.stderr)
            return 3

        params = AuditParams()
        result = audit(series, params)

        records = [lc.seal_record() for lc in result.lifecycles if lc.sufficient]
        coverage = {
            "batches_scanned": universe.batches_scanned,
            "rows_scanned": universe.rows_scanned,
            "tokens_in_sample": len(entries),
            "tokens_fetched": processed,
            "truncated": truncated,
            "fetch_failures": sum(failures.values()),
            "failure_reasons": dict(failures.most_common(5)),
            "calls_made": client.calls_made,
            "cache_hits": client.cache_hits,
            "throttle_events": client.throttle_events,
            "elapsed_s": round(time.time() - started, 1),
        }
        seal = seal_records(
            records,
            params=params.as_dict(),
            universe_digest=universe.digest(),
            coverage=coverage,
        )
        artifact = build_artifact(
            universe=universe,
            result=result,
            params=params,
            seal=seal,
            coverage=coverage,
            series_count=len(series),
        )

        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "audit.json").write_text(
            json.dumps(artifact, indent=2), encoding="utf-8"
        )
        (out_dir / "audit.md").write_text(to_markdown(artifact), encoding="utf-8")
        # Evidence leaves are written separately: /api/v1/longtail/evidence/{id}
        # recomputes a membership proof from them on demand, so a judge can
        # verify a single token without downloading the whole run.
        (out_dir / "evidence.json").write_text(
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

        _print_summary(artifact)
        _say(args, f"\nWrote {out_dir / 'audit.json'} and {out_dir / 'audit.md'}")
        _say(args, ATTRIBUTION)
        return 0
    finally:
        await client.aclose()


def _print_summary(artifact: dict) -> None:
    result = artifact["result"]
    params = artifact["params"]
    source = artifact["source"]
    coverage = artifact["coverage"]

    print()
    print("TARS LONG-TAIL SURVIVORSHIP AUDIT")
    print("=" * 62)
    print(f"Verdict: {result['verdict']}")
    for reason in result["reasons"]:
        print(f"  - {reason}")
    print()
    print(
        f"Sample: {result['total']} tokens | {coverage['series_used']} series | "
        f"{source['solana_total_known']:,} Solana tokens indexed by CoinGecko"
    )
    print(
        f"Dead today: {result['dead_now']} | censored: {result['censored']} | "
        f"insufficient: {result['insufficient_data']} | never eligible: {result['never_eligible']}"
    )
    print(
        f"Lost exitability within {params['hold_days']:.0f}d: {result['lost']}/{result['evaluable']} "
        f"= {result['lost_rate']}"
    )
    print()
    print(f"{'floor':>12} {'admitted':>9} {'eval':>6} {'reject':>8} {'lost':>8}")
    for row in result["grid"]:
        mark = " *" if row["mcap_floor"] == result["recommended_floor"] else ""
        print(
            f"{row['mcap_floor']:>12,.0f} {row['admitted']:>9} {row['evaluable']:>6} "
            f"{_pct(row['reject_rate']):>8} {_pct(row['lost_rate']):>8}{mark}"
        )
    print()
    print(f"Merkle root: {artifact['seal']['merkle_root']}")
    print(f"Leaves: {artifact['seal']['leaf_count']} | domain: {artifact['seal']['hash_domain']}")


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.1%}"


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(run(args))
    except CoinGeckoAuthError as exc:
        print(
            "CoinGecko rejected the request (auth/plan).\n"
            f"  {exc}\n"
            "  Set COINGECKO_API_KEY (+ COINGECKO_TIER=pro|demo) and retry.",
            file=sys.stderr,
        )
        return 4
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
