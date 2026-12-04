"""CoinGecko client for the long-tail survivorship audit.

WHY THIS CLIENT IS LOAD-BEARING (not decorative)
------------------------------------------------
TARS's memecoin satellite screens Solana tokens with
``meme_satellite.scream_filter`` and holds for up to ``MAX_HOLD_S`` (7 days).
Several of its thresholds are documented in-code as uncalibrated placeholders
(``MIN_MCAP_USD``: *"Placeholder not-dead line ... Calibrate against survivor
mcap distribution when observed"*), and the parked research item in
``docs/alpha-mode-memecoins.md`` §9 is:

    "Scream-filter reject-ratio validation against historical token data
    (survivorship-blind)."

Survivorship-blind means the dead tokens must be *in the sample*. TARS's own
live feeds (DexScreener / Jupiter / RPC) only return what is alive now; a token
that died last month is invisible to them. CoinGecko retains daily price, volume
and market-cap history for tokens that are already dead — verified 2026-12-03 on
``10m-mcap-before-valentines``: ATH $537,808 daily volume (2026-02-04) decaying
to $25, all 132 daily observations still served.

Remove CoinGecko and the audit cannot be computed at all. That is the test the
hackathon listing applies to "core" usage.

ATTRIBUTION: any surface displaying this data must show ``ATTRIBUTION``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from dotenv import load_dotenv

logger = logging.getLogger(__name__)

ATTRIBUTION = "Data provided by CoinGecko - https://www.coingecko.com"
PUBLIC_BASE = "https://api.coingecko.com/api/v3"
PRO_BASE = "https://pro-api.coingecko.com/api/v3"
DEFAULT_TIMEOUT = 25.0
DEFAULT_CACHE_DIR = "data/longtail/cache"
CACHE_MAX_AGE_S = 12 * 3600
MAX_RETRIES = 4
# Demo tier allows ~30 req/min. 2.2s spacing stays under it and is the safe
# default when no plan is declared; a Pro/Analyst key paces at 0.25s.
DEMO_MIN_INTERVAL_S = 2.2
PRO_MIN_INTERVAL_S = 0.25
# The keyless public tier is a rolling window, measured twice on 2026-12-03:
# five market_chart calls succeed, the sixth gets 429 with retry-after=60, and
# the window stays closed until it drains. A token bucket models that; a fixed
# sleep between calls does not (it either over-pays or trips the window).
PUBLIC_WINDOW_CALLS = 5
DEMO_WINDOW_CALLS = 30
WINDOW_S = 60.0


class CoinGeckoError(RuntimeError):
    """Typed failure. Never silently degrade to a zero or an empty series."""


class CoinGeckoAuthError(CoinGeckoError):
    """Missing/expired key or a plan that does not cover the endpoint."""


@dataclass
class DailyPoint:
    """One observed day. ``None`` means unobserved — never a zero."""

    ts: int
    price: float | None = None
    volume: float | None = None
    mcap: float | None = None


@dataclass
class DailySeries:
    """Aligned daily series for one coin (price / volume / market cap)."""

    coin_id: str
    points: list[DailyPoint] = field(default_factory=list)
    mint: str | None = None
    symbol: str | None = None
    fetched_at: float = 0.0
    days_requested: str = "365"
    source: str = "coingecko"

    def __len__(self) -> int:
        return len(self.points)

    def digest(self) -> str:
        """Stable digest of the observations, for dataset sealing."""
        blob = json.dumps(
            [[p.ts, p.price, p.volume, p.mcap] for p in self.points],
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()


class CoinGeckoClient:
    """Async CoinGecko client with disk cache, pacing, and typed failures.

    Auth resolution, in order:
      1. explicit ``api_key`` / ``tier`` arguments,
      2. ``COINGECKO_API_KEY`` + ``COINGECKO_TIER`` env vars,
      3. keyless public tier (works for /coins/list and /coins/markets;
         /coins/{id}/market_chart with ``days=max`` requires a key).
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        tier: str | None = None,
        base: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        min_interval_s: float | None = None,
        cache_dir: str | Path | None = None,
        cache_max_age_s: float = CACHE_MAX_AGE_S,
        use_cache: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if api_key is None:
            load_dotenv(override=False)
        key = api_key if api_key is not None else os.getenv("COINGECKO_API_KEY", "")
        self.api_key: str | None = (key or "").strip() or None
        declared = (tier or os.getenv("COINGECKO_TIER", "")).strip().lower()
        self.tier: str | None = declared or ("pro" if self.api_key else None)
        self.base = (base or (PRO_BASE if self.tier == "pro" else PUBLIC_BASE)).rstrip("/")
        self.timeout = timeout
        if min_interval_s is not None:
            self.min_interval_s = float(min_interval_s)
        elif self.tier == "pro":
            self.min_interval_s = PRO_MIN_INTERVAL_S
        else:
            self.min_interval_s = DEMO_MIN_INTERVAL_S
        self.cache_dir = Path(cache_dir or os.getenv("COINGECKO_CACHE_DIR", DEFAULT_CACHE_DIR))
        self.cache_max_age_s = cache_max_age_s
        self.use_cache = use_cache
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._last_call: float | None = None
        # Pacing has two independent mechanisms and they must not double-count:
        #
        #   * the **window budget** (`_window`) models the rolling limit the
        #     server actually enforces — measured 2026-12-03: 5 market_chart
        #     calls succeed, the 6th gets 429 with retry-after=60;
        #   * the **cooldown** (`_cooldown_until`) is what a 429 tells us to
        #     wait when the server closes the window early.
        #
        # The inter-call interval (`_interval`) stays at the tier floor. An
        # earlier version also multiplied it by 1.6 on every 429, which stacked
        # on top of the window wait and cut the rate to ~1/min instead of
        # 5/min. A throttle must never make the client slower than the budget
        # it was already enforcing.
        self._floor_interval = self.min_interval_s
        self._interval = self.min_interval_s
        # Rolling-window budget. Public tier = 5/min; a Demo key = 30/min.
        if self.tier == "pro":
            self.window_calls = 10_000
        elif self.api_key:
            self.window_calls = DEMO_WINDOW_CALLS
        else:
            self.window_calls = PUBLIC_WINDOW_CALLS
        self._window: deque[float] = deque()
        self._cooldown_until = 0.0
        self.throttle_events = 0
        self.calls_made = 0
        self.cache_hits = 0

    # ── lifecycle ────────────────────────────────────────────────────────

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "CoinGeckoClient":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    # ── cache ────────────────────────────────────────────────────────────

    def _cache_path(self, path: str, params: dict[str, str]) -> Path:
        key = f"{self.base}{path}?{urlencode(sorted(params.items()))}"
        return self.cache_dir / f"{hashlib.sha1(key.encode()).hexdigest()}.json"

    def _cache_read(self, path: str, params: dict[str, str]) -> Any | None:
        if not self.use_cache:
            return None
        fp = self._cache_path(path, params)
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if time.time() - float(raw.get("fetched_at", 0)) > self.cache_max_age_s:
            return None
        self.cache_hits += 1
        return raw.get("body")

    def _cache_write(self, path: str, params: dict[str, str], body: Any) -> None:
        if not self.use_cache:
            return
        fp = self._cache_path(path, params)
        try:
            fp.parent.mkdir(parents=True, exist_ok=True)
            tmp = fp.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"fetched_at": time.time(), "body": body}),
                encoding="utf-8",
            )
            os.replace(tmp, fp)
        except OSError as exc:  # a cache miss is never fatal
            logger.debug("CoinGecko cache write failed: %s", exc)

    # ── transport ────────────────────────────────────────────────────────

    def _headers(self) -> dict[str, str]:
        headers = {"accept": "application/json", "User-Agent": "tarstrade-longtail/1.0"}
        if self.api_key:
            if self.tier == "pro":
                headers["x-cg-pro-api-key"] = self.api_key
            else:
                headers["x-cg-demo-api-key"] = self.api_key
        return headers

    async def _pace(self) -> None:
        # A 429 is a statement about the whole window, so honour the cooldown
        # first, then the rolling budget, then the tier's inter-call floor.
        cooldown = self._cooldown_until - time.monotonic()
        if cooldown > 0:
            await asyncio.sleep(cooldown)

        now = time.monotonic()
        while self._window and now - self._window[0] >= WINDOW_S:
            self._window.popleft()
        if len(self._window) >= self.window_calls:
            wait = WINDOW_S - (now - self._window[0])
            if wait > 0:
                await asyncio.sleep(wait)
        if self._last_call is None:
            return
        wait = self._interval - (time.monotonic() - self._last_call)
        if wait > 0:
            await asyncio.sleep(wait)

    def _on_throttle(self, retry_after: float | None) -> float:
        """Record a server-imposed cooldown and return how long it lasts.

        The budget in ``_window`` already limits the steady-state rate, so a
        429 must *not* also widen ``_interval`` — stacking the two halves the
        throughput the client was already entitled to. ``retry_after`` is the
        only extra information a 429 carries, so it becomes a cooldown.
        """
        self.throttle_events += 1
        delay = retry_after if retry_after and retry_after > 0 else self._interval
        self._cooldown_until = max(self._cooldown_until, time.monotonic() + delay)
        return delay

    def _on_success(self) -> None:
        # Kept for API symmetry: the interval never widens, so there is nothing
        # to narrow. A successful call also proves the cooldown is over.
        self._cooldown_until = min(self._cooldown_until, time.monotonic())
        if self._interval > self._floor_interval:
            self._interval = max(self._floor_interval, self._interval * 0.9)

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        clean = {k: str(v) for k, v in (params or {}).items() if v is not None}
        cached = self._cache_read(path, clean)
        if cached is not None:
            return cached

        url = f"{self.base}{path}"
        last_exc: Exception | None = None
        for attempt in range(MAX_RETRIES):
            await self._pace()
            self._last_call = time.monotonic()
            self._window.append(self._last_call)
            self.calls_made += 1
            try:
                resp = await self._client.get(url, params=clean, headers=self._headers())
            except httpx.HTTPError as exc:
                last_exc = exc
                await asyncio.sleep(2**attempt)
                continue

            if resp.status_code == 200:
                body = resp.json()
                self._on_success()
                self._cache_write(path, clean, body)
                return body
            if resp.status_code in (401, 403):
                raise CoinGeckoAuthError(
                    f"CoinGecko {resp.status_code} for {path}: {resp.text[:240]}"
                )
            if resp.status_code == 404:
                raise CoinGeckoError(f"CoinGecko 404 for {path}")
            if resp.status_code == 429:
                last_exc = CoinGeckoError(f"CoinGecko 429 for {path}")
                retry_after = _retry_after_s(resp.headers.get("retry-after"))
                # A 429 is a statement about the whole window, not this call:
                # widening the interval is the fix, sleeping the same 2s is not.
                await asyncio.sleep(self._on_throttle(retry_after))
                continue
            if 500 <= resp.status_code < 600:
                last_exc = CoinGeckoError(f"CoinGecko {resp.status_code} for {path}")
                await asyncio.sleep(2**attempt)
                continue
            raise CoinGeckoError(
                f"CoinGecko {resp.status_code} for {path}: {resp.text[:240]}"
            )
        raise CoinGeckoError(
            f"CoinGecko request failed after {MAX_RETRIES} attempts: {path}"
        ) from last_exc

    # ── endpoints ────────────────────────────────────────────────────────

    async def solana_mints(self) -> dict[str, str]:
        """coin_id -> Solana mint, for every coin CoinGecko indexes on Solana."""
        rows = await self._get("/coins/list", {"include_platform": "true"})
        if not isinstance(rows, list):
            raise CoinGeckoError("unexpected /coins/list shape")
        out: dict[str, str] = {}
        for row in rows:
            platforms = row.get("platforms") or {}
            mint = platforms.get("solana")
            coin_id = row.get("id")
            if mint and coin_id:
                out[str(coin_id)] = str(mint)
        return out

    async def markets_page(
        self,
        page: int = 1,
        per_page: int = 250,
        order: str = "market_cap_asc",
    ) -> list[dict[str, Any]]:
        """One page of /coins/markets. Ascending market cap = the long tail."""
        body = await self._get(
            "/coins/markets",
            {
                "vs_currency": "usd",
                "order": order,
                "per_page": per_page,
                "page": page,
                "price_change_percentage": "24h",
            },
        )
        if not isinstance(body, list):
            raise CoinGeckoError("unexpected /coins/markets shape")
        return body

    async def markets_by_category(
        self,
        category: str,
        *,
        page: int = 1,
        per_page: int = 250,
        order: str = "market_cap_desc",
    ) -> list[dict[str, Any]]:
        """One page of /coins/markets filtered by CoinGecko category slug."""
        body = await self._get(
            "/coins/markets",
            {
                "vs_currency": "usd",
                "category": category,
                "order": order,
                "per_page": per_page,
                "page": page,
                "price_change_percentage": "24h",
            },
        )
        if not isinstance(body, list):
            raise CoinGeckoError("unexpected /coins/markets shape")
        return body

    async def markets_by_ids(self, coin_ids: list[str]) -> list[dict[str, Any]]:
        """Market rows for explicit coin ids (CoinGecko caps this at 250).

        Enumerating the Solana universe by id rather than by market-cap page is
        the difference between a 2% hit rate at the dust end and 100%.
        """
        if not coin_ids:
            return []
        if len(coin_ids) > 250:
            raise ValueError("CoinGecko accepts at most 250 ids per markets request")
        body = await self._get(
            "/coins/markets",
            {
                "vs_currency": "usd",
                "ids": ",".join(coin_ids),
                "per_page": 250,
                "page": 1,
                "price_change_percentage": "24h",
            },
        )
        if not isinstance(body, list):
            raise CoinGeckoError("unexpected /coins/markets shape")
        return body

    async def daily_history(
        self,
        coin_id: str,
        *,
        days: str = "365",
        mint: str | None = None,
        symbol: str | None = None,
    ) -> DailySeries:
        """Aligned daily price/volume/market-cap series.

        Arrays are joined on timestamp and kept as ``None`` where a field is
        absent — a gap is unobserved, not zero.
        """
        body = await self._get(
            f"/coins/{coin_id}/market_chart",
            {"vs_currency": "usd", "days": days, "interval": "daily"},
        )
        if not isinstance(body, dict):
            # A 200 with an unexpected shape is a data failure, not an empty
            # series: silently returning zero points would become
            # "insufficient_data" and hide a broken endpoint.
            raise CoinGeckoError(
                f"unexpected /coins/{coin_id}/market_chart shape: {type(body).__name__}"
            )
        prices = _series_map(body.get("prices"))
        volumes = _series_map(body.get("total_volumes"))
        mcaps = _series_map(body.get("market_caps"))
        stamps = sorted(set(prices) | set(volumes) | set(mcaps))
        points = [
            DailyPoint(ts=ts, price=prices.get(ts), volume=volumes.get(ts), mcap=mcaps.get(ts))
            for ts in stamps
        ]
        return DailySeries(
            coin_id=coin_id,
            points=points,
            mint=mint,
            symbol=symbol,
            fetched_at=time.time(),
            days_requested=days,
        )


def _retry_after_s(raw: str | None) -> float | None:
    """Parse `retry-after` as seconds or an HTTP date. Unparsable -> None."""
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        import datetime as _dt

        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=_dt.timezone.utc)
        delta = (when - _dt.datetime.now(_dt.timezone.utc)).total_seconds()
        return max(delta, 0.0)
    except (TypeError, ValueError, OverflowError):
        return None


def _series_map(raw: Any) -> dict[int, float]:
    """CoinGecko [[ms, value], ...] -> {seconds: value}, dropping nulls."""
    out: dict[int, float] = {}
    if not isinstance(raw, list):
        return out
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        ts, value = row[0], row[1]
        if ts is None or value is None:
            continue
        try:
            out[int(int(ts) // 1000)] = float(value)
        except (TypeError, ValueError):
            continue
    return out
