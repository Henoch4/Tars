"""Seal an audit run so the numbers cannot be quietly re-rolled.

Reuses ``src/audit_trail.py``'s Merkle primitives rather than inventing a second
provenance scheme: one hash domain, one verifier, one story. The seal covers the
per-token evidence leaves, the audit parameters, and the universe digest, so a
later run with a friendlier sample or a looser floor produces a different root.

This is the same discipline as ``written first, traded second``: the record is
committed before the claim is made.
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from ..audit_trail import (
    hash_domain,
    merkle_proof,
    merkle_root,
    seal_leaf,
    verify_membership,
)


def digest(obj: Any) -> str:
    """Stable sha256 over canonical JSON. Used for params and dataset digests."""
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def seal_records(
    records: list[dict],
    *,
    params: dict,
    universe_digest: str | None = None,
    coverage: dict | None = None,
) -> dict:
    """Build the seal block for one run."""
    leaves = [seal_leaf(r) for r in records]
    root = merkle_root(leaves)
    return {
        "merkle_root": root.hex(),
        "leaf_count": len(leaves),
        "hash_domain": hash_domain(),
        "dataset_digest": digest(records),
        "params_digest": digest(params),
        "universe_digest": universe_digest,
        "coverage_digest": digest(coverage) if coverage else None,
        "sealed_at": time.time(),
        "leaf_index": {
            str(r.get("coin_id")): i
            for i, r in enumerate(records)
            if r.get("coin_id")
        },
    }


def proof_for(records: list[dict], coin_id: str) -> dict:
    """Membership proof for one token's evidence leaf."""
    leaves = [seal_leaf(r) for r in records]
    index = next(
        (i for i, r in enumerate(records) if str(r.get("coin_id")) == str(coin_id)),
        None,
    )
    if index is None:
        raise KeyError(f"{coin_id} is not in this sealed run")
    return {
        "coin_id": coin_id,
        "index": index,
        "leaf": leaves[index].hex(),
        "proof": merkle_proof(leaves, index),
        "merkle_root": merkle_root(leaves).hex(),
    }


def verify_record(record: dict, *, index: int, proof: list[str], merkle_root_hex: str) -> bool:
    """Recompute the root from the record itself. Tampered records fail closed."""
    try:
        root = bytes.fromhex(merkle_root_hex)
    except (TypeError, ValueError):
        return False
    return verify_membership(seal_leaf(record), list(proof), root, index)
