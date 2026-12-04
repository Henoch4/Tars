"""CoinGecko client: alignment, caching, and typed failures.

No network. A MockTransport stands in for the API so the client's contract —
gaps stay null, auth failures are typed, the cache is actually used — is pinned
offline like the rest of the suite.
"""
import httpx
import pytest

from src.longtail.coingecko import (
    CoinGeckoAuthError,
    CoinGeckoClient,
    CoinGeckoError,
    _series_map,
)

BASE = "https://example.test/api/v3"


def make_client(tmp_path, handler, **kwargs):
    kwargs.setdefault("min_interval_s", 0)
    return CoinGeckoClient(
        base=BASE,
        transport=httpx.MockTransport(handler),
        cache_dir=tmp_path,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_solana_mints_keeps_only_solana(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            json=[
                {"id": "a", "platforms": {"solana": "MintA", "ethereum": "0x1"}},
                {"id": "b", "platforms": {"ethereum": "0x2"}},
                {"id": "c", "platforms": {"solana": "MintC"}},
                {"id": "d", "platforms": {}},
            ],
        )

    async with make_client(tmp_path, handler) as client:
        mints = await client.solana_mints()
    assert mints == {"a": "MintA", "c": "MintC"}


@pytest.mark.asyncio
async def test_markets_by_ids_rejects_oversized_batch(tmp_path):
    async with make_client(tmp_path, lambda r: httpx.Response(200, json=[])) as client:
        with pytest.raises(ValueError):
            await client.markets_by_ids([f"id{i}" for i in range(251)])


@pytest.mark.asyncio
async def test_markets_by_ids_sends_the_ids(tmp_path):
    seen = {}

    def handler(request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=[{"id": "a", "market_cap": 1.0}])

    async with make_client(tmp_path, handler) as client:
        rows = await client.markets_by_ids(["a", "b"])
    assert rows == [{"id": "a", "market_cap": 1.0}]
    assert seen["params"]["ids"] == "a,b"


@pytest.mark.asyncio
async def test_daily_history_aligns_and_keeps_gaps_null(tmp_path):
    def handler(request):
        assert request.url.path.endswith("/market_chart")
        return httpx.Response(
            200,
            json={
                "prices": [
                    [1700000000000, 1.0],
                    [1700086400000, None],
                    [1700172800000, 2.0],
                ],
                "total_volumes": [
                    [1700000000000, 100.0],
                    [1700172800000, 200.0],
                ],
                "market_caps": [
                    [1700000000000, 10.0],
                    [1700086400000, 20.0],
                    [1700172800000, 30.0],
                ],
            },
        )

    async with make_client(tmp_path, handler) as client:
        series = await client.daily_history("tok", days="365", mint="MintTok", symbol="TOK")

    assert len(series) == 3
    assert series.mint == "MintTok"
    first, gap, last = series.points
    assert (first.price, first.volume, first.mcap) == (1.0, 100.0, 10.0)
    # a null price is unobserved, not zero; a missing volume is unobserved
    assert (gap.price, gap.volume, gap.mcap) == (None, None, 20.0)
    assert (last.price, last.volume, last.mcap) == (2.0, 200.0, 30.0)


@pytest.mark.asyncio
async def test_auth_failure_is_typed(tmp_path):
    async with make_client(
        tmp_path, lambda r: httpx.Response(401, json={"status": {"error": "no key"}})
    ) as client:
        with pytest.raises(CoinGeckoAuthError):
            await client.markets_page()


@pytest.mark.asyncio
async def test_not_found_is_typed(tmp_path):
    async with make_client(tmp_path, lambda r: httpx.Response(404, json={})) as client:
        with pytest.raises(CoinGeckoError) as exc:
            await client.daily_history("missing")
    assert not isinstance(exc.value, CoinGeckoAuthError)


@pytest.mark.asyncio
async def test_retries_once_on_rate_limit(tmp_path):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "0"}, json={})
        return httpx.Response(200, json=[{"id": "a"}])

    async with make_client(tmp_path, handler) as client:
        rows = await client.markets_page()
    assert rows == [{"id": "a"}]
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_429_sets_a_cooldown_instead_of_widening_the_interval(tmp_path):
    """A 429 is about the window, not the call: record a cooldown, keep the rate."""
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "2"}, json={})
        return httpx.Response(200, json=[{"id": "a"}])

    async with make_client(tmp_path, handler) as client:
        before = client._interval
        await client.markets_page()
        assert client.throttle_events == 1
        # The interval is the tier floor and must not be inflated by a throttle:
        # the window budget already enforces the rate, and stacking both halves
        # throughput (regression: 250-token run paced at ~1.9/min instead of 5).
        assert client._interval == before


@pytest.mark.asyncio
async def test_429_cooldown_is_bounded_by_retry_after(tmp_path, monkeypatch):
    import src.longtail.coingecko as cg

    async with make_client(
        tmp_path, lambda r: httpx.Response(200, json=[])
    ) as client:
        now = cg.time.monotonic()
        delay = client._on_throttle(30.0)
        assert delay == 30.0
        assert client._cooldown_until >= now + 29.0


@pytest.mark.asyncio
async def test_pace_honours_the_cooldown_before_anything_else(tmp_path, monkeypatch):
    import src.longtail.coingecko as cg

    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(cg.asyncio, "sleep", fake_sleep)

    async with make_client(
        tmp_path, lambda r: httpx.Response(200, json=[])
    ) as client:
        client._cooldown_until = cg.time.monotonic() + 25.0
        await client._pace()
    assert slept and slept[0] > 20.0


@pytest.mark.asyncio
async def test_success_clears_the_cooldown(tmp_path):
    import time as _time

    async with make_client(
        tmp_path, lambda r: httpx.Response(200, json=[])
    ) as client:
        client._on_throttle(30.0)
        assert client._cooldown_until > _time.monotonic()
        client._on_success()
        assert client._cooldown_until <= _time.monotonic()


def test_interval_never_exceeds_the_tier_floor_after_a_throttle(tmp_path):
    """The regression: throttling must not make the client slower than the budget."""
    client = CoinGeckoClient(base=BASE, cache_dir=tmp_path, min_interval_s=2.2)
    floor = client._interval
    for _ in range(5):
        client._on_throttle(60.0)
    assert client._interval == floor
    assert client._cooldown_until > 0


def test_retry_after_accepts_seconds_and_http_dates():
    from src.longtail.coingecko import _retry_after_s

    assert _retry_after_s("60") == 60.0
    assert _retry_after_s(None) is None
    assert _retry_after_s("not-a-number") is None
    dated = _retry_after_s("Wed, 21 Oct 2015 07:28:00 GMT")
    assert dated is not None and dated >= 0.0


class TestWindowBudget:
    """The public tier is a 5-per-60s window, not a per-call rate."""

    def test_keyless_budget_is_five_per_window(self, tmp_path):
        client = CoinGeckoClient(base=BASE, cache_dir=tmp_path, min_interval_s=0)
        assert client.window_calls == 5

    def test_demo_key_raises_the_budget(self, tmp_path):
        client = CoinGeckoClient(
            base=BASE, api_key="demo-key", tier="demo", cache_dir=tmp_path,
            min_interval_s=0,
        )
        assert client.window_calls == 30

    def test_pro_key_is_unthrottled_by_the_window(self, tmp_path):
        client = CoinGeckoClient(
            base=BASE, api_key="pro-key", tier="pro", cache_dir=tmp_path,
            min_interval_s=0,
        )
        assert client.window_calls >= 1000

    @pytest.mark.asyncio
    async def test_calls_are_recorded_in_the_window(self, tmp_path):
        async with make_client(
            tmp_path, lambda r: httpx.Response(200, json=[]), use_cache=False
        ) as client:
            await client.markets_page()
            await client.markets_page()
            assert len(client._window) == 2

    @pytest.mark.asyncio
    async def test_expired_calls_leave_the_window(self, tmp_path):
        import time as _time

        async with make_client(
            tmp_path, lambda r: httpx.Response(200, json=[])
        ) as client:
            client._window.extend([_time.monotonic() - 61.0] * 5)
            client._last_call = None
            await client._pace()
            assert len(client._window) == 0

    @pytest.mark.asyncio
    async def test_full_window_sleeps_before_the_next_call(self, tmp_path, monkeypatch):
        import src.longtail.coingecko as cg

        slept: list[float] = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        monkeypatch.setattr(cg.asyncio, "sleep", fake_sleep)

        async with make_client(
            tmp_path, lambda r: httpx.Response(200, json=[])
        ) as client:
            client._window.extend([cg.time.monotonic()] * 5)
            client._last_call = None
            await client._pace()
        assert slept and slept[0] > 50.0


@pytest.mark.asyncio
async def test_cache_avoids_a_second_request(tmp_path):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json=[{"id": "a", "market_cap": 1.0}])

    async with make_client(tmp_path, handler) as client:
        await client.markets_page()
        await client.markets_page()
        assert client.cache_hits == 1
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_cache_can_be_disabled(tmp_path):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json=[{"id": "a"}])

    async with make_client(tmp_path, handler, use_cache=False) as client:
        await client.markets_page()
        await client.markets_page()
    assert calls["n"] == 2


def test_series_map_ignores_malformed_rows():
    raw = [["bad", 1], [1], None, "x", [1700000000000, 5.0], [1700086400000, None]]
    assert _series_map(raw) == {1700000000: 5.0}


def test_series_map_handles_non_list():
    assert _series_map(None) == {}
    assert _series_map({"prices": []}) == {}


@pytest.mark.asyncio
async def test_series_digest_is_stable_across_fetches(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "prices": [[1700000000000, 1.0]],
                "total_volumes": [[1700000000000, 5.0]],
                "market_caps": [[1700000000000, 9.0]],
            },
        )

    async with make_client(tmp_path, handler) as client:
        a = await client.daily_history("tok")
        b = await client.daily_history("tok")
    assert a.digest() == b.digest()
