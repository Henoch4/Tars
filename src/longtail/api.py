"""Read-only API for the long-tail survivorship audit.

Three routes, all read-only and all honest about absence:

    GET  /api/v1/longtail/audit              latest sealed artifact
    GET  /api/v1/longtail/evidence/{coin}    one token's leaf + membership proof
    POST /api/v1/longtail/verify             recompute the root from a record

The POST route is the point of the whole exercise: a caller can take a record,
edit one field, and watch verification fail. That is a stronger claim than
"we published a JSON file" — the artifact is self-checking by anyone.

No route ever returns a fabricated zero. If the audit has not been run, the
answer is 404 with the command to produce it, not an empty report.
"""
from __future__ import annotations

import json
import os
import pathlib
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .coingecko import ATTRIBUTION
from .report import COVERAGE_CAVEAT
from .rwa_basis import active_alerts, alert_webhook_url, fire_webhook
from .seal import proof_for, verify_record

router = APIRouter(prefix="/api/v1/longtail", tags=["longtail"])

DEFAULT_DATA_DIR = "data/longtail"


def _data_dir() -> pathlib.Path:
    # Resolve from the repo root (this file lives at src/longtail/api.py),
    # matching the CLI default of ``data/longtail`` at repo root.
    root = pathlib.Path(__file__).resolve().parent.parent.parent
    configured = os.getenv("LONGTAIL_DATA_DIR", "").strip()
    return pathlib.Path(configured) if configured else root / DEFAULT_DATA_DIR


def _read_json(name: str) -> dict[str, Any] | None:
    path = _data_dir() / name
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _missing(cmd: str = "python -m src.longtail.cli --sample 250 --days 365") -> HTTPException:
    return HTTPException(
        status_code=404,
        detail=f"No sealed long-tail artifact on this instance. Run `{cmd}` to produce one.",
    )


def _verified_evidence(
    artifact_name: str,
    evidence_name: str,
    coin_id: str,
    missing_cmd: str,
) -> dict[str, Any]:
    """Load a sealed leaf, derive its Merkle proof, and verify it live."""
    artifact = _read_json(artifact_name)
    evidence_doc = _read_json(evidence_name)
    if artifact is None or evidence_doc is None:
        raise _missing(missing_cmd)

    records = evidence_doc.get("records") or []
    index = evidence_doc.get("leaf_index", {}).get(coin_id)
    if index is None:
        raise HTTPException(404, f"{coin_id} is not in this sealed run")
    record = records[index]
    # Proofs are derived from the records, not stored: a stored proof could go
    # stale against a re-sealed root, and a stale proof that still verifies is
    # worse than no proof.
    proof = proof_for(records, coin_id)["proof"]
    root = artifact["seal"]["merkle_root"]
    return {
        "coin_id": coin_id,
        "index": index,
        "record": record,
        "proof": proof,
        "merkle_root": root,
        "hash_domain": artifact["seal"]["hash_domain"],
        "verified": verify_record(
            record, index=index, proof=proof, merkle_root_hex=root
        ),
        "attribution": ATTRIBUTION,
        "coverage_caveat": artifact.get("coverage_caveat", COVERAGE_CAVEAT),
    }


@router.get("/audit")
def latest_audit() -> dict[str, Any]:
    """The latest sealed audit, with attribution attached to the payload.

    The attribution travels with the data rather than living only in the page,
    so any consumer of this endpoint displays it correctly by default.
    """
    artifact = _read_json("audit.json")
    if artifact is None:
        raise _missing()
    return {**artifact, "attribution": artifact.get("attribution", ATTRIBUTION)}


@router.get("/evidence/{coin_id}")
def evidence(coin_id: str) -> dict[str, Any]:
    """One token's sealed leaf, its membership proof, and a live check.

    ``verified`` is recomputed on every request from the stored record — it is
    not a cached flag copied out of the artifact.
    """
    return _verified_evidence(
        "audit.json",
        "evidence.json",
        coin_id,
        "python -m src.longtail.cli --sample 250 --days 365",
    )


@router.get("/rwa-basis")
def latest_rwa_basis() -> dict[str, Any]:
    """Latest sealed Solana tokenized-equity (xStocks) basis & risk audit."""
    artifact = _read_json("rwa_basis.json")
    if artifact is None:
        raise _missing("python -m src.longtail.rwa_basis --days 180")
    return {**artifact, "attribution": artifact.get("attribution", ATTRIBUTION)}


@router.get("/rwa-basis/alerts")
def rwa_basis_alerts() -> dict[str, Any]:
    """Active xStock basis alerts (DISLOCATED, >= 100 bps, open market only).

    Reads the latest sealed rwa_basis.json artifact and returns every asset
    whose latest OPEN_MARKET basis clears the alert hurdle. If
    ALERT_WEBHOOK_URL is set, each alert is also POSTed there so a pager or
    relay can act on it. Closed-market drift is excluded: it is reported as
    risk, never as executable arbitrage.
    """
    artifact = _read_json("rwa_basis.json")
    if artifact is None:
        raise _missing("python -m src.longtail.rwa_basis --days 180")

    alerts = active_alerts(artifact)
    webhook_url = alert_webhook_url()
    fired = []
    if webhook_url and alerts:
        for alert in alerts:
            if fire_webhook(webhook_url, alert):
                fired.append(alert["coin_id"])

    return {
        "alerts": alerts,
        "count": len(alerts),
        "webhook_configured": bool(webhook_url),
        "webhook_fired": fired,
        "attribution": artifact.get("attribution", ATTRIBUTION),
        "merkle_root": artifact["seal"]["merkle_root"],
    }


@router.get("/rwa-basis/{coin_id}")
def rwa_basis_evidence(coin_id: str) -> dict[str, Any]:
    """One Solana xStock's sealed basis leaf, Merkle proof, and live check."""
    return _verified_evidence(
        "rwa_basis.json",
        "rwa_evidence.json",
        coin_id,
        "python -m src.longtail.rwa_basis --days 180",
    )


class VerifyRequest(BaseModel):
    """A record to check against a published root."""

    record: dict[str, Any] = Field(description="the evidence leaf to verify")
    index: int = Field(ge=0, description="the leaf's position in the tree")
    proof: list[str] = Field(description="sibling hashes, leaf-to-root")
    merkle_root: str = Field(description="the published 32-byte hex root")


@router.post("/verify")
def verify(body: VerifyRequest) -> dict[str, Any]:
    """Recompute the Merkle root from a supplied record.

    Fails closed: a tampered field, a wrong index, or a malformed root all
    return ``valid: false`` rather than raising, so a caller cannot confuse
    "rejected" with "server broke".
    """
    valid = verify_record(
        body.record,
        index=body.index,
        proof=body.proof,
        merkle_root_hex=body.merkle_root,
    )
    return {
        "valid": valid,
        "index": body.index,
        "merkle_root": body.merkle_root,
        "note": (
            "valid means this exact record hashes to the published root at this "
            "index; any edited field changes the leaf and fails."
        ),
    }
