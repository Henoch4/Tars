"""Report rendering: attribution, coverage caveat, and no unlabelled numbers.

CoinGecko's terms require attribution wherever the data is shown, and the
coverage caveat is the difference between an honest rate and a misleading one.
Both are asserted here rather than trusted to review.
"""
from src.longtail.coingecko import DailyPoint, DailySeries
from src.longtail.policy import AuditParams, audit
from src.longtail.report import COVERAGE_CAVEAT, build_artifact, to_markdown
from src.longtail.seal import seal_records
from src.longtail.universe import Universe, UniverseEntry

DAY = 86_400
T0 = 1_700_000_000


def _series(coin_id, alive_days=30, total_days=40):
    rows = [
        DailyPoint(
            ts=T0 + d * DAY,
            price=1.0,
            volume=1_000_000.0 if d < alive_days else 10.0,
            mcap=50_000.0,
        )
        for d in range(total_days)
    ]
    return DailySeries(coin_id=coin_id, mint="Mint" + coin_id, symbol="SYM", points=rows)


def _artifact():
    series = [_series("alpha"), _series("beta", alive_days=40)]
    params = AuditParams()
    result = audit(series, params)
    records = [lc.seal_record() for lc in result.lifecycles if lc.sufficient]
    universe = Universe(
        entries=[
            UniverseEntry("alpha", "Mintalpha", "SYM", "Alpha", 50_000.0, 1_000.0),
            UniverseEntry("beta", "Mintbeta", "SYM", "Beta", 0.0, 0.0),
        ],
        solana_total_known=7026,
        rows_scanned=250,
        batches_scanned=1,
        sampled=2,
    )
    seal = seal_records(
        records, params=params.as_dict(), universe_digest=universe.digest()
    )
    return build_artifact(
        universe=universe,
        result=result,
        params=params,
        seal=seal,
        coverage={"series_used": 2, "fetch_failures": 0},
        series_count=2,
    )


class TestArtifact:
    def test_attribution_is_in_the_payload(self):
        a = _artifact()
        assert "CoinGecko" in a["attribution"]
        assert "coingecko.com" in a["attribution"]

    def test_coverage_caveat_is_in_the_payload(self):
        assert _artifact()["coverage_caveat"] == COVERAGE_CAVEAT

    def test_source_names_the_endpoints(self):
        src = _artifact()["source"]
        assert src["provider"] == "CoinGecko"
        assert any("coins/list" in e for e in src["endpoints"])
        assert src["solana_total_known"] == 7026

    def test_examples_are_real_coin_ids(self):
        assert _artifact()["examples"] == ["alpha", "beta"]

    def test_schema_is_versioned(self):
        assert _artifact()["schema"] == "tarstrade.longtail.audit/v1"

    def test_seal_is_present_and_sized(self):
        seal = _artifact()["seal"]
        assert len(seal["merkle_root"]) == 64
        assert seal["leaf_count"] == 2


class TestMarkdown:
    def test_markdown_carries_attribution_twice(self):
        md = to_markdown(_artifact())
        assert md.count("CoinGecko") >= 2

    def test_markdown_states_the_question_with_the_live_constants(self):
        md = to_markdown(_artifact())
        assert "7 days" in md
        assert "MAX_HOLD_S" in md

    def test_markdown_reports_censoring_separately(self):
        assert "Censored" in to_markdown(_artifact())

    def test_markdown_prints_the_merkle_root(self):
        a = _artifact()
        assert a["seal"]["merkle_root"] in to_markdown(a)

    def test_markdown_contains_the_coverage_caveat(self):
        assert COVERAGE_CAVEAT in to_markdown(_artifact())

    def test_markdown_has_no_none_leaking_into_tables(self):
        md = to_markdown(_artifact())
        assert "None" not in md

    def test_markdown_renders_a_row_per_floor(self):
        md = to_markdown(_artifact())
        for floor in ("$10,000", "$1.00M"):
            assert floor in md
