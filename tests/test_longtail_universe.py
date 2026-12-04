"""Universe construction: stratified sampling and exact Solana membership.

Pins the sampling property that makes the audit honest: the sample spans the
market-cap distribution, so it is neither the dead end (which guarantees the
screen is condemned) nor the alive end (which guarantees it is acquitted).
"""
import pytest

from src.longtail.coingecko import CoinGeckoClient
from src.longtail.universe import (
    Universe,
    UniverseEntry,
    build_universe,
    stratified_sample,
)


def entries(n, mcap_start=0.0, mcap_step=1.0):
    return [
        UniverseEntry(
            coin_id=f"c{i}",
            mint=f"M{i}",
            symbol=f"S{i}",
            name=f"N{i}",
            market_cap=mcap_start + i * mcap_step,
            volume_24h=100.0,
        )
        for i in range(n)
    ]


class TestStratifiedSample:
    def test_spans_the_whole_range(self):
        sample = stratified_sample(entries(1000), 10)
        assert len(sample) == 10
        ids = {e.coin_id for e in sample}
        # both ends are represented, but the order is shuffled
        assert "c0" in ids
        assert "c999" in ids

    def test_order_is_shuffled_but_stable(self):
        a = [e.coin_id for e in stratified_sample(entries(1000), 20, seed=7)]
        b = [e.coin_id for e in stratified_sample(entries(1000), 20, seed=7)]
        c = [e.coin_id for e in stratified_sample(entries(1000), 20, seed=8)]
        assert a == b
        assert a != c
        assert a != sorted(a)

    def test_any_prefix_is_still_spread(self):
        """A time-truncated run must not collapse to the low end of the list."""
        sample = stratified_sample(entries(1000), 100, seed=0)
        prefix = [int(e.coin_id[1:]) for e in sample[:20]]
        assert min(prefix) < 200
        assert max(prefix) > 800

    def test_is_deterministic(self):
        a = stratified_sample(entries(500), 25)
        b = stratified_sample(entries(500), 25)
        assert [e.coin_id for e in a] == [e.coin_id for e in b]

    def test_sample_larger_than_universe_returns_everything(self):
        assert len(stratified_sample(entries(5), 50)) == 5

    def test_zero_means_everything(self):
        assert len(stratified_sample(entries(7), 0)) == 7

    def test_no_duplicates(self):
        sample = stratified_sample(entries(1000), 37)
        assert len({e.coin_id for e in sample}) == len(sample)

    def test_includes_both_dead_and_alive_ends(self):
        rows = entries(400)
        for e in rows[:200]:
            e.market_cap = 0.0
        sample = stratified_sample(rows, 20)
        assert any(e.dead_today for e in sample)
        assert any(not e.dead_today for e in sample)


class TestDeadToday:
    def test_zero_market_cap_is_dead(self):
        assert UniverseEntry("a", "m", "s", "n", market_cap=0.0, volume_24h=5.0).dead_today

    def test_zero_volume_is_dead(self):
        assert UniverseEntry("a", "m", "s", "n", market_cap=5.0, volume_24h=0.0).dead_today

    def test_live_token_is_not_dead(self):
        assert not UniverseEntry("a", "m", "s", "n", market_cap=5.0, volume_24h=1.0).dead_today

    def test_unobserved_is_not_called_live(self):
        assert UniverseEntry("a", "m", "s", "n", None, None).dead_today


class TestBuildUniverse:
    @pytest.mark.asyncio
    async def test_keeps_only_solana_ids_and_sorts_ascending(self, tmp_path):
        import httpx

        def handler(request):
            path = request.url.path
            if path.endswith("/coins/list"):
                return httpx.Response(
                    200,
                    json=[
                        {"id": "a", "platforms": {"solana": "Ma"}},
                        {"id": "b", "platforms": {"solana": "Mb"}},
                        {"id": "c", "platforms": {"ethereum": "0x"}},
                    ],
                )
            return httpx.Response(
                200,
                json=[
                    {"id": "b", "market_cap": 900.0, "total_volume": 5.0},
                    {"id": "a", "market_cap": 10.0, "total_volume": 5.0},
                ],
            )

        client = CoinGeckoClient(
            base="https://example.test/api/v3",
            transport=httpx.MockTransport(handler),
            cache_dir=tmp_path,
            min_interval_s=0,
        )
        async with client:
            universe = await build_universe(client, sample=0)
        assert [e.coin_id for e in universe.entries] == ["a", "b"]
        assert universe.solana_total_known == 2
        assert universe.digest()

    @pytest.mark.asyncio
    async def test_sampling_reduces_after_full_enumeration(self, tmp_path):
        import httpx

        def handler(request):
            if request.url.path.endswith("/coins/list"):
                return httpx.Response(
                    200,
                    json=[
                        {"id": f"c{i}", "platforms": {"solana": f"M{i}"}}
                        for i in range(100)
                    ],
                )
            ids = request.url.params["ids"].split(",")
            return httpx.Response(
                200,
                json=[{"id": i, "market_cap": float(i[1:]), "total_volume": 1.0} for i in ids],
            )

        client = CoinGeckoClient(
            base="https://example.test/api/v3",
            transport=httpx.MockTransport(handler),
            cache_dir=tmp_path,
            min_interval_s=0,
        )
        async with client:
            universe = await build_universe(client, sample=10)
        assert len(universe.entries) == 10
        assert universe.sampled == 10
        caps = {e.market_cap for e in universe.entries}
        assert 0.0 in caps
        assert 99.0 in caps


def test_universe_digest_changes_with_data():
    a = Universe(entries=entries(3))
    b = Universe(entries=entries(3))
    b.entries[1].market_cap = 999.0
    assert a.digest() != b.digest()


def test_dead_count():
    rows = entries(4)
    rows[0].market_cap = 0.0
    rows[2].volume_24h = 0.0
    assert Universe(entries=rows).dead_count() == 2
