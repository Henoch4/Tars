"""Build the Solana long-tail universe from CoinGecko.

Survivorship-blind by construction: the universe is the *whole* set of Solana
coins CoinGecko indexes, sorted by market cap ascending, so the dead end of the
list is the sample rather than the excluded residue. A token at market cap 0
today is exactly the observation the audit needs — it is what a screened
candidate becomes when the screen is wrong.

Enumeration is by explicit id (``/coins/markets?ids=...``) rather than by
market-cap page. Paging ``market_cap_asc`` from the bottom is dominated by
Bitcoin-era dead forks and yields a ~2% Solana hit rate; asking for the Solana
ids directly yields 100% and costs ~29 requests for the full 7k universe.

Honest limit, repeated in every artifact: CoinGecko's coin list is itself a
coverage filter. A token appears only if CoinGecko ever indexed it, so this
audit is survivorship-blind *within CoinGecko coverage*, not against the full
launch universe (pump.fun alone printed ~22,581 tokens/day in Sep 2026). The
report states the coverage it actually had rather than implying the rest.
"""
from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import dataclass, field
from typing import Any

from .coingecko import CoinGeckoClient

ORDER_BY_MARKET_CAP = "market_cap_asc"
MAX_IDS_PER_REQUEST = 250


@dataclass
class UniverseEntry:
    """One CoinGecko coin that trades on Solana."""

    coin_id: str
    mint: str
    symbol: str
    name: str
    market_cap: float | None = None
    volume_24h: float | None = None
    ath_change_pct: float | None = None
    last_updated: str | None = None

    @property
    def dead_today(self) -> bool:
        """Zero market cap or zero 24h volume as reported right now."""
        return (self.market_cap or 0.0) <= 0.0 or (self.volume_24h or 0.0) <= 0.0


@dataclass
class Universe:
    entries: list[UniverseEntry] = field(default_factory=list)
    generated_at: float = 0.0
    batches_scanned: int = 0
    rows_scanned: int = 0
    solana_total_known: int = 0
    dropped_malformed: int = 0
    order: str = ORDER_BY_MARKET_CAP
    sampled: int = 0

    def digest(self) -> str:
        blob = json.dumps(
            [[e.coin_id, e.mint, e.market_cap, e.volume_24h] for e in self.entries],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def dead_count(self) -> int:
        return sum(1 for e in self.entries if e.dead_today)


def _num(value: Any) -> float | None:
    """Strict numeric read: bool/str/None are unobserved, never zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _sort_key(entry: UniverseEntry) -> tuple[float, str]:
    return (entry.market_cap if entry.market_cap is not None else 0.0, entry.coin_id)


def stratified_sample(
    entries: list[UniverseEntry], n: int, *, seed: int = 0
) -> list[UniverseEntry]:
    """A deterministic, distribution-spanning slice of the sorted universe.

    Two properties, both load-bearing:

    1. **Evenly spaced** across the market-cap-sorted list. Taking the bottom N
       would sample tokens that are dead today — a rigged draw that guarantees
       the audit condemns the screen. Taking the top N would guarantee it
       acquits the screen. A slice across the whole distribution is the only
       draw that lets the answer be either.
    2. **Shuffled with a fixed seed.** A keyless run may be cut short by a time
       budget; any prefix of a shuffled slice is still a random subset of the
       distribution, while a prefix of an ordered slice would be the low end
       only. Same seed, same order, so runs stay comparable.
    """
    if n <= 0 or n >= len(entries):
        picked = list(entries)
    elif n == 1:
        picked = [entries[len(entries) // 2]]
    else:
        # Anchor both ends so the slice really spans the distribution: with
        # step = (len - 1) / (n - 1) the last index lands on the largest market
        # cap rather than stopping a step short of it.
        step = (len(entries) - 1) / (n - 1)
        indices = sorted({int(round(i * step)) for i in range(n)})
        picked = [entries[i] for i in indices]

    order = list(range(len(picked)))
    random.Random(seed).shuffle(order)
    return [picked[i] for i in order]


async def build_universe(
    client: CoinGeckoClient,
    *,
    sample: int | None = None,
    batch_size: int = MAX_IDS_PER_REQUEST,
) -> Universe:
    """Fetch market data for every Solana coin CoinGecko indexes.

    ``sample`` then reduces the sorted universe to a stratified slice of that
    size; the full universe is still enumerated first so the slice is drawn
    from the true distribution rather than from whatever a page returned.
    """
    if not 1 <= batch_size <= MAX_IDS_PER_REQUEST:
        raise ValueError(f"batch_size must be 1..{MAX_IDS_PER_REQUEST}")
    mints = await client.solana_mints()
    universe = Universe(generated_at=time.time(), solana_total_known=len(mints))

    ids = sorted(mints)
    for start in range(0, len(ids), batch_size):
        batch = ids[start : start + batch_size]
        rows = await client.markets_by_ids(batch)
        universe.batches_scanned += 1
        universe.rows_scanned += len(rows)
        for row in rows:
            coin_id = row.get("id")
            if not coin_id:
                universe.dropped_malformed += 1
                continue
            coin_id = str(coin_id)
            mint = mints.get(coin_id)
            if not mint:
                continue
            universe.entries.append(
                UniverseEntry(
                    coin_id=coin_id,
                    mint=mint,
                    symbol=str(row.get("symbol") or ""),
                    name=str(row.get("name") or ""),
                    market_cap=_num(row.get("market_cap")),
                    volume_24h=_num(row.get("total_volume")),
                    ath_change_pct=_num(row.get("ath_change_percentage")),
                    last_updated=row.get("last_updated"),
                )
            )

    universe.entries.sort(key=_sort_key)
    if sample:
        universe.entries = stratified_sample(universe.entries, sample)
        universe.sampled = len(universe.entries)
    return universe
