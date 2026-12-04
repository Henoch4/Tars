"""Offline tests for the Solana tokenized-equity (xStocks) basis & risk audit."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from src.longtail.coingecko import CoinGeckoClient, DailyPoint, DailySeries
from src.longtail.rwa_basis import (
    ALERT_ALIGNED,
    ALERT_DISLOCATED,
    ALERT_ELEVATED,
    BasisParams,
    SESSION_CLOSED,
    SESSION_OPEN,
    VERDICT_COVERS_COST,
    VERDICT_DISLOCATED,
    VERDICT_INSUFFICIENT,
    VERDICT_TOO_THIN,
    evaluate_asset_basis,
    resolve_underlying,
    run_rwa_basis_audit,
    summarize_basis_audit,
    to_markdown,
    write_rwa_outputs,
)
from src.longtail.seal import verify_record
from src.solana.stock_carry import tokenized_stock_carry_signal
from src.solana.yahoo import YahooClient


def _ts(date_str: str, hour: int = 0) -> int:
    dt = datetime.strptime(date_str, "%Y-%m-%d").replace(
        hour=hour, tzinfo=timezone.utc
    )
    return int(dt.timestamp())


class TestConstantsAndMapping:
    def test_params_track_stock_carry_defaults(self):
        import inspect

        sig = inspect.signature(tokenized_stock_carry_signal)
        params = BasisParams()
        assert params.min_basis_bps == sig.parameters["min_basis_bps"].default
        assert params.min_carry_bps == sig.parameters["min_carry_bps"].default

    def test_resolve_underlying_maps_public_and_rejects_private(self):
        assert resolve_underlying("apple-xstock", "aaplx") == "AAPL"
        assert resolve_underlying("tesla-xstock", "tslax") == "TSLA"
        assert resolve_underlying("spacex-xstocks", "spcxx") is None


class TestBasisEvaluation:
    def test_separates_open_market_from_closed_weekend(self):
        # 2026-11-27 (Fri) open; 2026-11-28 (Sat) & 2026-11-29 (Sun) closed;
        # 2026-11-30 (Mon) open.
        series = DailySeries(
            coin_id="apple-xstock",
            mint="XsbMint",
            symbol="aaplx",
            points=[
                DailyPoint(ts=_ts("2026-11-27"), price=100.5, volume=500_000.0),
                DailyPoint(ts=_ts("2026-11-28"), price=102.0, volume=50_000.0),
                DailyPoint(ts=_ts("2026-11-29"), price=101.8, volume=40_000.0),
                DailyPoint(ts=_ts("2026-11-30"), price=100.2, volume=600_000.0),
            ],
        )
        bars = [
            {"t": _ts("2026-11-27", 14), "close": 100.0},
            {"t": _ts("2026-11-30", 14), "close": 100.0},
        ]
        rep = evaluate_asset_basis(
            coin_id="apple-xstock",
            symbol="aaplx",
            name="Apple xStock",
            underlying="AAPL",
            mint="XsbMint",
            token_series=series,
            equity_bars=bars,
            params=BasisParams(),
        )
        assert rep.open_days == 2
        assert rep.closed_days == 2
        assert [p.session for p in rep.points] == [
            SESSION_OPEN,
            SESSION_CLOSED,
            SESSION_CLOSED,
            SESSION_OPEN,
        ]
        # Open median: median(|50 bps|, |20 bps|) = 35.0 bps
        assert rep.open_median_abs_basis_bps == pytest.approx(35.0, abs=0.1)
        # Closed weekend drift against Friday's $100 close reached +200 bps
        assert rep.closed_max_abs_basis_bps == pytest.approx(200.0, abs=0.1)
        assert rep.latest_session == SESSION_OPEN
        assert rep.latest_basis_bps == pytest.approx(20.0, abs=0.1)
        assert rep.alert_status == ALERT_ALIGNED

    def test_drops_null_or_stale_gaps_instead_of_coercing_zero(self):
        series = DailySeries(
            coin_id="tesla-xstock",
            mint="TslaMint",
            symbol="tslax",
            points=[
                DailyPoint(ts=_ts("2026-11-20"), price=None, volume=100_000.0),
                DailyPoint(ts=_ts("2026-11-21"), price=200.0, volume=None),
                # 10 days after equity bar (> MAX_CLOSED_GAP_DAYS=5): skipped
                DailyPoint(ts=_ts("2026-11-30"), price=210.0, volume=100_000.0),
            ],
        )
        bars = [{"t": _ts("2026-11-20", 14), "close": 200.0}]
        rep = evaluate_asset_basis(
            coin_id="tesla-xstock",
            symbol="tslax",
            name="Tesla xStock",
            underlying="TSLA",
            mint="TslaMint",
            token_series=series,
            equity_bars=bars,
            params=BasisParams(),
        )
        assert rep.open_days == 0
        assert rep.closed_days == 1
        assert rep.latest_exitable is False

    def test_alert_classification_thresholds(self):
        bars = [{"t": _ts("2026-11-30", 14), "close": 100.0}]
        for price, expected in [
            (100.3, ALERT_ALIGNED),      # +30 bps
            (100.75, ALERT_ELEVATED),    # +75 bps
            (101.5, ALERT_DISLOCATED),   # +150 bps
            (98.5, ALERT_DISLOCATED),    # -150 bps
        ]:
            rep = evaluate_asset_basis(
                coin_id="nvidia-xstock",
                symbol="nvdax",
                name="NVIDIA xStock",
                underlying="NVDA",
                mint="NvdaMint",
                token_series=DailySeries(
                    coin_id="nvidia-xstock",
                    points=[DailyPoint(ts=_ts("2026-11-30"), price=price, volume=500_000.0)],
                ),
                equity_bars=bars,
                params=BasisParams(),
            )
            assert rep.alert_status == expected


class TestVerdictTaxonomy:
    def _make_series_and_bars(self, n_open: int, basis_mult: float):
        points = []
        bars = []
        day = 1
        while len(bars) < n_open:
            d = f"2026-10-{day:02d}"
            ts_open = _ts(d, 14)
            bars.append({"t": ts_open, "close": 100.0})
            points.append(
                DailyPoint(ts=_ts(d), price=100.0 * basis_mult, volume=500_000.0)
            )
            day += 1
        return DailySeries(coin_id="apple-xstock", points=points), bars

    def test_insufficient_data_below_min_open_days(self):
        series, bars = self._make_series_and_bars(5, 1.001)
        rep = evaluate_asset_basis(
            coin_id="apple-xstock",
            symbol="aaplx",
            name="Apple xStock",
            underlying="AAPL",
            mint="XsbMint",
            token_series=series,
            equity_bars=bars,
            params=BasisParams(min_open_days=20),
        )
        res = summarize_basis_audit(
            [rep], unmapped_assets=[], skipped_non_solana=[], params=BasisParams(min_open_days=20)
        )
        assert res.verdict == VERDICT_INSUFFICIENT

    def test_too_thin_for_turnover_cost(self):
        series, bars = self._make_series_and_bars(22, 1.002)  # 20 bps < 150 bps cost
        params = BasisParams(min_open_days=20, turnover_cost_bps=150.0)
        rep = evaluate_asset_basis(
            coin_id="apple-xstock",
            symbol="aaplx",
            name="Apple xStock",
            underlying="AAPL",
            mint="XsbMint",
            token_series=series,
            equity_bars=bars,
            params=params,
        )
        res = summarize_basis_audit(
            [rep], unmapped_assets=[], skipped_non_solana=[], params=params
        )
        assert res.verdict == VERDICT_TOO_THIN

    def test_dislocated_verdict_when_active_alert_triggers(self):
        series, bars = self._make_series_and_bars(22, 1.016)  # 160 bps >= 100 bps alert
        params = BasisParams(min_open_days=20, alert_bps=100.0)
        rep = evaluate_asset_basis(
            coin_id="apple-xstock",
            symbol="aaplx",
            name="Apple xStock",
            underlying="AAPL",
            mint="XsbMint",
            token_series=series,
            equity_bars=bars,
            params=params,
        )
        res = summarize_basis_audit(
            [rep], unmapped_assets=[], skipped_non_solana=[], params=params
        )
        assert res.verdict == VERDICT_DISLOCATED


class TestEndToEndAndApi:
    @pytest.mark.asyncio
    async def test_pipeline_filters_solana_and_unmapped_and_seals(self, tmp_path, monkeypatch):
        dates = [f"2026-10-{d:02d}" for d in range(1, 26)]
        cg_prices = [[_ts(d) * 1000, 100.25] for d in dates]
        cg_vols = [[_ts(d) * 1000, 1_000_000.0] for d in dates]
        cg_mcaps = [[_ts(d) * 1000, 10_000_000.0] for d in dates]

        def cg_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/coins/list"):
                return httpx.Response(
                    200,
                    json=[
                        {"id": "apple-xstock", "platforms": {"solana": "SolMintApple"}},
                        {"id": "spacex-xstocks", "platforms": {"solana": "SolMintSpaceX"}},
                        {"id": "eth-only-xstock", "platforms": {"ethereum": "0xabc"}},
                    ],
                )
            if path.endswith("/coins/markets"):
                return httpx.Response(
                    200,
                    json=[
                        {"id": "apple-xstock", "symbol": "aaplx", "name": "Apple xStock"},
                        {"id": "spacex-xstocks", "symbol": "spcxx", "name": "SpaceX xStock"},
                        {"id": "eth-only-xstock", "symbol": "ethx", "name": "ETH Only"},
                    ],
                )
            if path.endswith("/coins/apple-xstock/market_chart"):
                return httpx.Response(
                    200,
                    json={
                        "prices": cg_prices,
                        "total_volumes": cg_vols,
                        "market_caps": cg_mcaps,
                    },
                )
            return httpx.Response(404, json={"error": "not found"})

        def yh_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/AAPL"):
                return httpx.Response(
                    200,
                    json={
                        "chart": {
                            "result": [
                                {
                                    "timestamp": [_ts(d, 14) for d in dates],
                                    "indicators": {"quote": [{"close": [100.0] * len(dates)}]},
                                    "events": {},
                                }
                            ]
                        }
                    },
                )
            return httpx.Response(404, json={})

        cg = CoinGeckoClient(
            transport=httpx.MockTransport(cg_handler),
            use_cache=False,
            min_interval_s=0.0,
        )
        yh = YahooClient(transport=httpx.MockTransport(yh_handler))
        try:
            bundle = await run_rwa_basis_audit(
                cg_client=cg,
                yahoo_client=yh,
                params=BasisParams(min_open_days=20),
            )
        finally:
            await cg.aclose()
            await yh.close()

        art = bundle["artifact"]
        assert art["result"]["verdict"] == VERDICT_TOO_THIN
        assert len(art["result"]["assets"]) == 1
        assert art["result"]["assets"][0]["mint"] == "SolMintApple"
        assert art["result"]["skipped_non_solana"] == ["eth-only-xstock"]
        assert len(art["result"]["unmapped_assets"]) == 1
        assert art["result"]["unmapped_assets"][0]["coin_id"] == "spacex-xstocks"
        assert "CoinGecko" in art["attribution"]
        assert "CoinGecko" in to_markdown(art)

        write_rwa_outputs(bundle, tmp_path)
        monkeypatch.setenv("LONGTAIL_DATA_DIR", str(tmp_path))

        from src.main import app

        client = TestClient(app)
        resp = client.get("/api/v1/longtail/rwa-basis")
        assert resp.status_code == 200
        assert "CoinGecko" in resp.json()["attribution"]

        ev = client.get("/api/v1/longtail/rwa-basis/apple-xstock")
        assert ev.status_code == 200
        ev_body = ev.json()
        assert ev_body["verified"] is True
        assert verify_record(
            ev_body["record"],
            index=ev_body["index"],
            proof=ev_body["proof"],
            merkle_root_hex=ev_body["merkle_root"],
        )

        # Tampering one field must fail closed via /verify
        tampered = {**ev_body["record"], "open_days": 999}
        ver = client.post(
            "/api/v1/longtail/verify",
            json={
                "record": tampered,
                "index": ev_body["index"],
                "proof": ev_body["proof"],
                "merkle_root": ev_body["merkle_root"],
            },
        )
        assert ver.status_code == 200
        assert ver.json()["valid"] is False

        # Absent dir returns 404 with command, never fabricated empty data
        monkeypatch.setenv("LONGTAIL_DATA_DIR", str(tmp_path / "missing"))
        missing = client.get("/api/v1/longtail/rwa-basis")
        assert missing.status_code == 404
        assert "src.longtail.rwa_basis" in missing.json()["detail"]
