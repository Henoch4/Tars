"""Long-tail survivorship audit.

Calibrates TARS's memecoin/utility-token screening thresholds against the *dead*
end of the Solana token universe. CoinGecko supplies the one input the repo
cannot get anywhere else: daily price, volume and market-cap history for tokens
that have already died.

Entry points:
    python -m src.longtail.cli --sample 250 --days 365
    GET  /api/v1/longtail/audit            (latest sealed artifact)
    GET  /api/v1/longtail/evidence/{coin}  (one leaf + membership proof)
    POST /api/v1/longtail/verify           (recompute the root, fail closed)
    GET  /longtail                         (the page)
"""
from .coingecko import ATTRIBUTION, CoinGeckoAuthError, CoinGeckoClient, CoinGeckoError
from .lifecycle import TokenLifecycle, build_lifecycle
from .policy import AuditParams, AuditResult, audit
from .report import build_artifact, to_markdown
from .seal import proof_for, seal_records, verify_record
from .universe import Universe, UniverseEntry, build_universe

__all__ = [
    "ATTRIBUTION",
    "AuditParams",
    "AuditResult",
    "CoinGeckoAuthError",
    "CoinGeckoClient",
    "CoinGeckoError",
    "TokenLifecycle",
    "Universe",
    "UniverseEntry",
    "audit",
    "build_artifact",
    "build_lifecycle",
    "build_universe",
    "proof_for",
    "seal_records",
    "to_markdown",
    "verify_record",
]
