"""Seal semantics: one hash domain, tamper-evident, deterministic.

The seal is the difference between "a number" and "a number you can check".
These tests pin that a re-rolled sample or an edited leaf changes the root.
"""
import pytest

from src.longtail.seal import digest, proof_for, seal_records, verify_record

RECORDS = [
    {"coin_id": "a", "observed_days": 30, "outcome": "survived"},
    {"coin_id": "b", "observed_days": 12, "outcome": "lost"},
    {"coin_id": "c", "observed_days": 9, "outcome": "censored"},
]
PARAMS = {"size_usd": 100.0, "vol_frac": 0.01, "hold_days": 7.0}


def _seal(records=None):
    return seal_records(records or RECORDS, params=PARAMS, universe_digest="abc")


class TestSealShape:
    def test_root_is_a_32_byte_hex_string(self):
        seal = _seal()
        assert len(seal["merkle_root"]) == 64
        int(seal["merkle_root"], 16)  # parses

    def test_leaf_count_matches(self):
        assert _seal()["leaf_count"] == 3

    def test_hash_domain_is_recorded(self):
        assert _seal()["hash_domain"] in {"keccak256", "sha3_256-fallback"}

    def test_digests_present(self):
        seal = _seal()
        assert len(seal["dataset_digest"]) == 64
        assert len(seal["params_digest"]) == 64
        assert seal["universe_digest"] == "abc"

    def test_leaf_index_maps_coin_ids(self):
        assert _seal()["leaf_index"] == {"a": 0, "b": 1, "c": 2}


class TestProofs:
    @pytest.mark.parametrize("coin_id", ["a", "b", "c"])
    def test_every_leaf_verifies(self, coin_id):
        seal = _seal()
        proof = proof_for(RECORDS, coin_id)
        record = next(r for r in RECORDS if r["coin_id"] == coin_id)
        assert verify_record(
            record,
            index=proof["index"],
            proof=proof["proof"],
            merkle_root_hex=seal["merkle_root"],
        )

    def test_tampered_record_fails_closed(self):
        seal = _seal()
        proof = proof_for(RECORDS, "b")
        tampered = dict(RECORDS[1], outcome="survived")
        assert not verify_record(
            tampered,
            index=proof["index"],
            proof=proof["proof"],
            merkle_root_hex=seal["merkle_root"],
        )

    def test_wrong_index_fails_closed(self):
        seal = _seal()
        proof = proof_for(RECORDS, "a")
        assert not verify_record(
            RECORDS[0],
            index=1,
            proof=proof["proof"],
            merkle_root_hex=seal["merkle_root"],
        )

    def test_bad_root_hex_fails_closed(self):
        assert not verify_record(RECORDS[0], index=0, proof=[], merkle_root_hex="zz")

    def test_missing_coin_raises(self):
        with pytest.raises(KeyError):
            proof_for(RECORDS, "nope")


class TestDeterminism:
    def test_same_records_same_root(self):
        assert _seal()["merkle_root"] == _seal()["merkle_root"]

    def test_edited_record_changes_root(self):
        edited = [dict(RECORDS[0], observed_days=31), *RECORDS[1:]]
        assert _seal(edited)["merkle_root"] != _seal()["merkle_root"]

    def test_reordered_records_change_root(self):
        assert _seal(list(reversed(RECORDS)))["merkle_root"] != _seal()["merkle_root"]

    def test_different_params_change_params_digest(self):
        a = seal_records(RECORDS, params={"hold_days": 7.0})
        b = seal_records(RECORDS, params={"hold_days": 14.0})
        assert a["params_digest"] != b["params_digest"]
        # the evidence itself is unchanged
        assert a["merkle_root"] == b["merkle_root"]


def test_digest_is_key_order_insensitive():
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})
