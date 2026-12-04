"""Long-tail API: sealed artifact served, proofs recomputed, tampering rejected.

The API's job is to make the seal checkable by a third party, so the tests
assert the *verification* behaviour, not just that JSON comes back.
"""
import json

import pytest
from fastapi.testclient import TestClient

from src.longtail.seal import digest, proof_for, seal_records

RECORDS = [
    {"coin_id": "alpha", "observed_days": 40, "outcome": "survived", "is_dead": False},
    {"coin_id": "beta", "observed_days": 22, "outcome": "lost", "is_dead": True},
    {"coin_id": "gamma", "observed_days": 30, "outcome": "survived", "is_dead": False},
]
PARAMS = {"size_usd": 100.0, "vol_frac": 0.01, "hold_days": 7.0}


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """A sealed run written to a temp dir, wired in via LONGTAIL_DATA_DIR."""
    seal = seal_records(RECORDS, params=PARAMS, universe_digest="uni")
    artifact = {
        "schema": "tarstrade.longtail.audit/v1",
        "attribution": "Data provided by CoinGecko - https://www.coingecko.com",
        "coverage_caveat": "within CoinGecko coverage",
        "params": PARAMS,
        "result": {"verdict": "CALIBRATED", "evaluable": 3},
        "seal": seal,
    }
    (tmp_path / "audit.json").write_text(json.dumps(artifact), encoding="utf-8")
    (tmp_path / "evidence.json").write_text(
        json.dumps(
            {
                "merkle_root": seal["merkle_root"],
                "hash_domain": seal["hash_domain"],
                "leaf_index": seal["leaf_index"],
                "records": RECORDS,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("LONGTAIL_DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture()
def client(data_dir):
    from src.main import app

    return TestClient(app)


class TestAuditRoute:
    def test_serves_the_sealed_artifact(self, client):
        resp = client.get("/api/v1/longtail/audit")
        assert resp.status_code == 200
        body = resp.json()
        assert body["seal"]["merkle_root"]
        assert body["result"]["verdict"] == "CALIBRATED"

    def test_attribution_travels_with_the_data(self, client):
        body = client.get("/api/v1/longtail/audit").json()
        assert "CoinGecko" in body["attribution"]

    def test_absent_audit_is_404_not_an_empty_report(self, client, tmp_path, monkeypatch):
        monkeypatch.setenv("LONGTAIL_DATA_DIR", str(tmp_path / "nothing-here"))
        resp = client.get("/api/v1/longtail/audit")
        assert resp.status_code == 404
        assert "src.longtail.cli" in resp.json()["detail"]


class TestEvidenceRoute:
    def test_returns_a_verified_leaf(self, client):
        resp = client.get("/api/v1/longtail/evidence/beta")
        assert resp.status_code == 200
        body = resp.json()
        assert body["record"] == RECORDS[1]
        assert body["index"] == 1
        assert body["verified"] is True

    def test_proof_matches_the_seal(self, client):
        body = client.get("/api/v1/longtail/evidence/gamma").json()
        expected = proof_for(RECORDS, "gamma")["proof"]
        assert body["proof"] == expected

    def test_unknown_coin_is_404(self, client):
        assert client.get("/api/v1/longtail/evidence/nope").status_code == 404


class TestVerifyRoute:
    def _payload(self, coin_id, record=None):
        proof = proof_for(RECORDS, coin_id)
        return {
            "record": record if record is not None else RECORDS[proof["index"]],
            "index": proof["index"],
            "proof": proof["proof"],
            "merkle_root": proof["merkle_root"],
        }

    def test_valid_record_verifies(self, client):
        resp = client.post("/api/v1/longtail/verify", json=self._payload("alpha"))
        assert resp.status_code == 200
        assert resp.json()["valid"] is True

    def test_tampered_record_fails_closed(self, client):
        tampered = dict(RECORDS[1], outcome="survived")
        resp = client.post("/api/v1/longtail/verify", json=self._payload("beta", tampered))
        assert resp.status_code == 200
        assert resp.json()["valid"] is False

    def test_wrong_index_fails_closed(self, client):
        payload = self._payload("alpha")
        payload["index"] = 2
        assert client.post("/api/v1/longtail/verify", json=payload).json()["valid"] is False

    def test_malformed_root_fails_closed(self, client):
        payload = self._payload("alpha")
        payload["merkle_root"] = "not-hex"
        resp = client.post("/api/v1/longtail/verify", json=payload)
        assert resp.status_code == 200
        assert resp.json()["valid"] is False

    def test_negative_index_is_rejected_at_the_schema(self, client):
        payload = self._payload("alpha")
        payload["index"] = -1
        assert client.post("/api/v1/longtail/verify", json=payload).status_code == 422


class TestRwaBasisAlertsRoute:
    """Alerts endpoint: returns DISLOCATED open-market assets, fires webhook."""

    @pytest.fixture()
    def rwa_data_dir(self, tmp_path, monkeypatch):
        """A sealed rwa_basis run with a mix of alert states."""
        seal = seal_records(
            [
                {"coin_id": "apple-xstock", "symbol": "aaplx", "latest_basis_bps": 243.8},
                {"coin_id": "crclx", "symbol": "crclx", "latest_basis_bps": 15.0},
                {"coin_id": "mstrx", "symbol": "mstrx", "latest_basis_bps": 380.4},
            ],
            params={"size_usd": 100.0},
            universe_digest="rwa",
        )
        artifact = {
            "schema": "tarstrade.longtail.rwa_basis/v1",
            "attribution": "Data provided by CoinGecko - https://www.coingecko.com",
            "result": {
                "assets": [
                    {
                        "coin_id": "apple-xstock",
                        "symbol": "AAPLX",
                        "underlying": "AAPL",
                        "mint": "MintApple",
                        "latest_basis_bps": 243.8,
                        "alert_status": "DISLOCATED",
                        "latest_session": "OPEN_MARKET",
                        "latest_exitable": True,
                        "open_median_abs_basis_bps": 159.0,
                    },
                    {
                        "coin_id": "crclx",
                        "symbol": "CRCLX",
                        "underlying": "CRCL",
                        "mint": "MintCRCL",
                        "latest_basis_bps": 15.0,
                        "alert_status": "ALIGNED",
                        "latest_session": "OPEN_MARKET",
                        "latest_exitable": True,
                        "open_median_abs_basis_bps": 5.0,
                    },
                    {
                        "coin_id": "mstrx",
                        "symbol": "MSTRX",
                        "underlying": "MSTR",
                        "mint": "MintMSTR",
                        "latest_basis_bps": 380.4,
                        "alert_status": "DISLOCATED",
                        "latest_session": "CLOSED_MARKET",
                        "latest_exitable": False,
                        "open_median_abs_basis_bps": 380.4,
                    },
                ]
            },
            "seal": seal,
        }
        (tmp_path / "rwa_basis.json").write_text(json.dumps(artifact), encoding="utf-8")
        monkeypatch.setenv("LONGTAIL_DATA_DIR", str(tmp_path))
        return tmp_path

    @pytest.fixture()
    def rwa_client(self, rwa_data_dir):
        from src.main import app

        return TestClient(app)

    def test_returns_only_open_market_dislocated(self, rwa_client):
        resp = rwa_client.get("/api/v1/longtail/rwa-basis/alerts")
        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 1
        assert body["alerts"][0]["coin_id"] == "apple-xstock"
        assert body["alerts"][0]["latest_basis_bps"] == 243.8
        # CRCLX (15 bps, aligned) excluded; MSTRX (380 bps but CLOSED_MARKET) excluded
        ids = {a["coin_id"] for a in body["alerts"]}
        assert ids == {"apple-xstock"}

    def test_attribution_travels_with_alerts(self, rwa_client):
        body = rwa_client.get("/api/v1/longtail/rwa-basis/alerts").json()
        assert "CoinGecko" in body["attribution"]

    def test_absent_artifact_is_404(self, client, tmp_path, monkeypatch):
        monkeypatch.setenv("LONGTAIL_DATA_DIR", str(tmp_path / "nothing-here"))
        resp = client.get("/api/v1/longtail/rwa-basis/alerts")
        assert resp.status_code == 404
        assert "src.longtail.rwa_basis" in resp.json()["detail"]

    def test_webhook_fired_when_configured(self, rwa_client, monkeypatch):
        fired = []

        class FakeResponse:
            status_code = 200

        def fake_post(url, json, timeout):
            fired.append((url, json))
            return FakeResponse()

        import src.longtail.rwa_basis as rwa

        monkeypatch.setattr(rwa.httpx, "post", fake_post)
        monkeypatch.setenv("ALERT_WEBHOOK_URL", "https://hooks.example.com/alerts")

        resp = rwa_client.get("/api/v1/longtail/rwa-basis/alerts")
        assert resp.status_code == 200
        body = resp.json()
        assert body["webhook_configured"] is True
        assert body["webhook_fired"] == ["apple-xstock"]
        assert len(fired) == 1
        assert fired[0][0] == "https://hooks.example.com/alerts"
        assert fired[0][1]["coin_id"] == "apple-xstock"


def test_digest_matches_between_runs():
    """The params digest is stable, so two runs with the same knobs agree."""
    assert digest(PARAMS) == digest(dict(reversed(list(PARAMS.items()))))
