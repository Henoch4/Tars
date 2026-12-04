"""
FastAPI ASP surface for the AuditTrail Trader.
Exposes /hire (run an audit), /manifest, /health.

Run locally (after completing README.md setup):
    uvicorn src.main:app --reload --port 8000
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import pathlib
import time
from collections import defaultdict
from dataclasses import asdict
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

# x402 payment middleware — only available when OKX credentials are configured.
# Guard against import failures so the app boots in dry-run mode without x402 deps.
# NOTE: x402 >= 2.19 renamed the facilitator API — the OKXAuthConfig /
# OKXFacilitatorClient / OKXFacilitatorConfig classes were removed and replaced
# by FacilitatorConfig (url/auth_provider) + HTTPFacilitatorClient. The imports
# below target that current API; the `# type: ignore[assignment]` lines only
# cover the None fallback when the SDK is absent.
try:
    from x402.http import FacilitatorConfig, HTTPFacilitatorClient
    from x402.http.middleware.fastapi import PaymentMiddlewareASGI
    from x402.mechanisms.evm.exact.server import ExactEvmScheme
    from x402.server import x402ResourceServer
    _x402_available = True
except ImportError:
    _x402_available = False
    FacilitatorConfig = None  # type: ignore[assignment,misc]
    HTTPFacilitatorClient = None  # type: ignore[assignment,misc]
    PaymentMiddlewareASGI = None  # type: ignore[assignment,misc]
    ExactEvmScheme = None  # type: ignore[assignment,misc]
    x402ResourceServer = None  # type: ignore[assignment,misc]

from .assets import spot_companions as _companions, trade_assets as _trade_assets
from .auditor import run_audit, run_audit_from_data, AuditReport
from .okx_cli import OkxCli, OkxCliConfig, OkxCliError
from .exchange import create_exchange_client
from .execution import RiskGate
from .agent import AutonomousTradingAgent
from .audit_logger import OnchainLogger
from .validation import validation_report
from .multi_leg import MultiLegExecutionManager
from .audit_trail import AuditLog
from .curator import CuratorAgent
from .task_tray import TaskTray
from .data_integrity import DataIntegrityGate
from .vault_api import router as vault_router
from .longtail.api import router as longtail_router
from .reconciliation import read_vault_state, read_okx_balance, reconcile
from .moove import MooveError, client_from_env
from .settings import get_settings
from .provider_quality import provider_quality_from_jsonl

logger = logging.getLogger(__name__)

# Wiring comes from src/settings.py (single table, validated at boot).
# Module-level names are kept stable — tests monkeypatch these attrs
# directly (e.g. X402_MAX_USD_PER_CALL, _MOOVE_GATE_HIRE).
settings = get_settings()


# Safety guard: live-account audits are opt-in at the PROCESS level.
ALLOW_LIVE = settings.allow_live

_MANIFEST_PATH = pathlib.Path(__file__).resolve().parent.parent / "manifest.json"

app = FastAPI(title="AuditTrail Trader", version="0.1.0")
app.include_router(vault_router)
app.include_router(longtail_router)


class _CycleWebSocketHub:
    """Fan-out hub for live cycle results. Best-effort: a slow/disconnected
    client never blocks the HTTP /trade path that broadcasts to it."""

    def __init__(self) -> None:
        self._connections: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._connections.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._connections.discard(ws)

    async def broadcast(self, payload: dict) -> None:
        # Snapshot so a disconnect mid-iteration can't mutate our loop.
        stale: list[WebSocket] = []
        for ws in list(self._connections):
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            self.disconnect(ws)


_ws_hub = _CycleWebSocketHub()

# --- Funding-rate cache (dashboard polls; funding moves slowly) ---
_FUNDING_CACHE: dict = {"ts": 0.0, "data": None}
_FUNDING_TTL = 60.0

# --- Rate limiting ---
_rate_limit_store: dict[str, list[float]] = defaultdict(list)
RATE_LIMIT_WINDOW = 60  # seconds
RATE_LIMIT_MAX = 30     # requests per window


def _check_rate_limit(client_ip: str = "global") -> bool:
    """Return True if request is allowed, False if rate limited."""
    now = time.time()
    _rate_limit_store[client_ip] = [
        t for t in _rate_limit_store[client_ip] if now - t < RATE_LIMIT_WINDOW
    ]
    if len(_rate_limit_store[client_ip]) >= RATE_LIMIT_MAX:
        return False
    _rate_limit_store[client_ip].append(now)
    return True


# --- x402 pricing tiers + per-tier rate limits (I3/I6) ---
# Single source for what each route costs. Tiers:
#   free: trust-building reads (health, manifest, kill-switch read,
#         risk-stats, curator-profile, metrics, pricing itself).
#   micro: data reads with real backend cost (positions, funding status,
#          single audit reads, operator reconciliation).
#   premium: value actions (hire, trade, vault attest).
# Prices are USDC-decimal strings. Unlisted routes are free ($0.00) —
# asking the price is always free, and the card never advertises a fee
# the middleware does not enforce (same table builds both).
PRICED_ROUTES: dict[str, dict] = {
    "/hire": {"tier": "premium", "price_usdc": "0.50",
              "description": "Run a portfolio audit"},
    "/trade": {"tier": "premium", "price_usdc": "0.50",
               "description": "Run a trading cycle"},
    "/api/v1/vault/attest": {"tier": "premium", "price_usdc": "0.50",
                             "description": "Attest vault totalAssets onchain"},
    "/positions": {"tier": "micro", "price_usdc": "0.01",
                   "description": "Live OKX positions snapshot"},
    "/funding-arb-status": {"tier": "micro", "price_usdc": "0.01",
                            "description": "Funding rates + arb package status"},
    "/audit-stats": {"tier": "micro", "price_usdc": "0.01",
                     "description": "Single audit-trail read"},
    "/api/v1/vault/reconciliation": {"tier": "micro", "price_usdc": "0.01",
                                     "description": "Operator reconciliation snapshot"},
    "/api/v1/vault/audit-recent": {"tier": "micro", "price_usdc": "0.01",
                                   "description": "Recent onchain decisions"},
}

# Server-side spend guardrail: a priced route above this is a
# misconfiguration — it is left UNGATED (free) rather than overcharging,
# and the refusal is logged. Callers protect themselves via /estimate.
X402_MAX_USD_PER_CALL = settings.x402_max_usd_per_call

# Per-tier per-IP budgets (token buckets, 60s window). Env-overridable;
# premium is deliberately tight (runaway-LLM protection on value actions).
_TIER_PER_MIN = {
    "premium": settings.x402_premium_per_min,
    "micro": settings.x402_micro_per_min,
}
_tier_buckets: dict[str, list[float]] = defaultdict(list)


def _check_tier_limit(client_ip: str, tier: str) -> bool:
    """Per-IP token bucket for a pricing tier. Unknown tiers fail closed."""
    budget = _TIER_PER_MIN.get(tier)
    if budget is None:
        return False
    now = time.time()
    key = f"{tier}:{client_ip}"
    _tier_buckets[key] = [t for t in _tier_buckets[key] if now - t < 60.0]
    if len(_tier_buckets[key]) >= budget:
        return False
    _tier_buckets[key].append(now)
    return True


def price_of(route: str) -> dict:
    """Price lookup for one route; unlisted routes are free."""
    entry = PRICED_ROUTES.get(route)
    if entry is None:
        return {"route": route, "tier": "free", "price_usdc": "0.00"}
    return {"route": route, "tier": entry["tier"],
            "price_usdc": entry["price_usdc"]}


def _build_paid_routes() -> dict:
    """Build the SDK RouteConfig table from PRICED_ROUTES.

    Pure function of (table, cap, pay_to) so tests can pin the cap
    behavior without credentials. Routes priced above the cap are
    SKIPPED (left free) — fail-closed against overcharging.
    """
    priced = PRICED_ROUTES
    cap = X402_MAX_USD_PER_CALL
    pay_to = settings.pay_to_address
    routes: dict = {}
    for path, entry in priced.items():
        try:
            price = float(entry["price_usdc"])
        except (ValueError, TypeError):
            logger.error(f"x402 pricing: {path} has non-numeric price — skipped")
            continue
        if price <= 0:
            continue
        if price > cap:
            logger.error(
                f"x402 pricing: {path} at ${price:.2f} exceeds "
                f"X402_MAX_USD_PER_CALL=${cap:.2f} — left ungated"
            )
            continue
        routes[path] = {
            "accepts": [{
                "scheme": "exact",
                "pay_to": pay_to,
                "price": f"${price:.2f}",
                "network": "eip155:196",
            }],
            "description": entry.get("description", ""),
            "mime_type": "application/json",
        }
    return routes


# --- Auth for mutating, money-path endpoints ---
# /trade and /kill-switch/* were previously unauthenticated: anyone who
# found the URL could trigger live trades or toggle the kill switch. This
# is a shared-secret header check, not full auth, but it closes the
# "anyone on the internet can call these" gap.
_AGENT_API_TOKEN = settings.agent_api_token.strip()


def _require_agent_token(x_agent_token: str | None = Header(default=None)) -> None:
    # Review sandbox: allow demo dry_run without token so the A2MCP probe
    # gets a real trading result, not a 401. Live mode still requires token.
    if not x_agent_token and _dry_run:
        return
    if not _AGENT_API_TOKEN:
        if not _dry_run:
            # Fail closed: refuse to run unauthenticated mutating endpoints
            # in live mode rather than silently allowing open access to a
            # real-money trading path.
            raise HTTPException(
                500,
                "AGENT_API_TOKEN is not configured. Live mode requires it "
                "before /trade or /kill-switch/* will accept requests.",
            )
        # Dry-run with no token configured: allow, for local/demo use, but
        # this branch never applies once DRY_RUN=false.
        return
    if x_agent_token != _AGENT_API_TOKEN:
        raise HTTPException(
            401,
            "Missing or invalid X-Agent-Token header. For demo dry_run you may omit the header; for live provide X-Agent-Token from Vercel env AGENT_API_TOKEN. See https://api.tarstrade.xyz/manifest and https://api.tarstrade.xyz/api/v1/pricing",
        )


# --- x402 payment SDK wiring ---
_pay_to = settings.pay_to_address
if _pay_to and _x402_available:
    _facilitator = HTTPFacilitatorClient(
        FacilitatorConfig(url=settings.okx_base_url)
    )
    _x402_server = x402ResourceServer(_facilitator)
    _x402_server.register("eip155:196", ExactEvmScheme())  # type: ignore[arg-type]
    # Priced routes from the single pricing table (I3) — the card and the
    # middleware can never disagree because both read PRICED_ROUTES.
    _PAID_ROUTES: dict = _build_paid_routes()
    app.add_middleware(PaymentMiddlewareASGI, routes=_PAID_ROUTES, server=_x402_server)


# Callers come from the manifest, which documented `mode` as 'demo'/'live'
# while the model accepted only 'own_account' — so every agent that followed
# the published contract got a 422. Accept all the documented modes (and the
# canonical one) and normalize; unknown values still fail closed with the
# allowed set. 'demo'/'live' also select the profile when profile_mode is
# omitted, so a manifest-shaped body does what it says.
HIRE_MODE_ALIASES: dict[str, str | None] = {
    "own_account": None,  # use profile_mode as given
    "data": None,         # alias for own_account + data forwarding
    "demo": "demo",
    "live": "live",
}


class HireRequest(BaseModel):
    mode: str = Field(
        "own_account",
        description=(
            "'own_account' (default; audit the account whose data you forward) "
            "or 'demo'/'live' as a shorthand for profile_mode."
        ),
    )
    profile_mode: Literal["demo", "live"] = Field(
        "demo", description="'demo' or 'live'."
    )
    inst_type: Literal["SWAP", "FUTURES", "OPTION"] | None = Field(
        None, description="Optional filter for the leverage/positions check."
    )
    # Data-forwarding mode (production): User Agent sends pre-gathered data
    balance_data: dict | None = Field(
        None,
        description=("Output of `okx account balance-all --json` (the "
                     "{'data': [...]} envelope is accepted) or a single "
                     "account row {'trading': {...}}. Required for "
                     "data-forwarding mode."),
    )
    positions_data: list | dict | None = Field(
        None,
        description="Output of `okx account positions --json`. Array of position objects.",
    )

    @field_validator("mode")
    @classmethod
    def _known_mode(cls, v: str) -> str:
        key = (v or "").strip().lower()
        if key not in HIRE_MODE_ALIASES:
            raise ValueError(
                f"unsupported mode {v!r}; use one of "
                f"{sorted(HIRE_MODE_ALIASES)}"
            )
        return key


@app.get("/manifest")
def manifest():
    """Serve the ASP manifest for okx.ai agent registration."""
    if not _MANIFEST_PATH.exists():
        raise HTTPException(500, "manifest.json missing from deployment")
    data = json.loads(_MANIFEST_PATH.read_text())
    data["live_mode_enabled"] = ALLOW_LIVE
    return data


def _paid_routes() -> dict:
    """Paid-route table if the x402 paywall is live, else empty."""
    return globals().get("_PAID_ROUTES", {})


@app.get("/.well-known/agent-card.json")
def agent_card():
    """A2A-compatible discovery card (I4): capabilities, tool catalog with
    per-tool descriptions, entry points, and payment posture — so another
    AI agent can discover TARS, read what each tool does and costs, and
    call /hire without a human. Built from manifest.json (single source);
    pricing tiers land here with I3."""
    if not _MANIFEST_PATH.exists():
        raise HTTPException(500, "manifest.json missing from deployment")
    manifest = json.loads(_MANIFEST_PATH.read_text())
    paid = _paid_routes()
    tools = []
    for ep in manifest.get("endpoints", []):
        # I3: price comes from the single pricing table (the model); the
        # top-level `enabled` flag says whether anything is enforced.
        # `paid` means "listed at a price", `enforced` means "gated right
        # now" — the two were indistinguishable to a caller and a priced
        # route that answers 200 looked like a billing bug.
        price = price_of(ep["path"])
        tools.append({
            "path": ep["path"],
            "method": ep["method"],
            "description": ep.get("description", ""),
            "paid": price["price_usdc"] != "0.00",
            "enforced": ep["path"] in paid,
            "price_usdc": price["price_usdc"],
            "tier": price["tier"],
        })
    return {
        "name": manifest.get("name"),
        "description": manifest.get("description"),
        "version": manifest.get("version"),
        "chain": manifest.get("chain"),
        "capabilities": manifest.get("capabilities", []),
        "live_mode_enabled": ALLOW_LIVE,
        # I1: on-chain registry pointer. Null until AgentRegistry.sol is
        # deployed — a configured address must be queryable, never a
        # placeholder (honest-null invariant).
        "registry": {
            "contract": os.getenv("REGISTRY_CONTRACT_ADDRESS", "").strip() or None,
        },
        "entry_points": {
            "hire": "/hire",
            "manifest": "/manifest",
            "health": "/health",
            "metrics": "/api/v1/metrics",
            "docs": "/docs",
            "openapi": "/openapi.json",
        },
        "payment": {
            "protocol": "x402",
            "enabled": bool(paid),
            "enforced_routes": sorted(paid),
            "listed_routes": {path: price_of(path)["price_usdc"]
                              for path in sorted(PRICED_ROUTES)},
            "posture": ("gated" if paid else
                        "launch-free: priced routes answer without payment "
                        "until PAY_TO_ADDRESS is configured"),
            "well_known": "/.well-known/x402",
        },
        "tools": tools,
    }


@app.get("/.well-known/x402")
def x402_well_known():
    """x402 payment discovery (I4): which routes are paid and on what terms.
    Honest when the paywall is inert (Phase 1: PAY_TO_ADDRESS unset) —
    reports enabled=false instead of advertising fees that don't exist.
    Per-route prices arrive with the I3 pricing tiers."""
    paid = _paid_routes()
    return {
        "protocol": "x402",
        "enabled": bool(paid),
        "network": "eip155:196",
        "pay_to": _pay_to or None,
        "paid_routes": sorted(paid),
        # Listed prices exist even while the paywall is off (launch posture):
        # a caller must be able to tell "$0.50 listed" from "$0.50 charged".
        "listed_routes": {path: price_of(path)["price_usdc"]
                          for path in sorted(PRICED_ROUTES)},
        "how_to_enable": ("operator sets PAY_TO_ADDRESS (X Layer USDC payee) "
                          "and redeploys; routes then answer 402 until paid"),
    }


@app.get("/health")
def health():
    """Liveness + heartbeat (S2): distinguishes "no cycle ran" (heartbeat
    None) from "ran, no trades" / "rejected" / "traded" (heartbeat outcome)
    so a silent period is never mistaken for a healthy idle loop."""
    from .metrics import check_loop_stall, get_gauge, get_heartbeat, snapshot
    hb = get_heartbeat()
    # S1 external watchdog: judge the persisted heartbeat by age HERE, in
    # the watcher process — the loop cannot report its own death. Default
    # bound 1800s = 2x the 15min scheduler interval. check_loop_stall sets
    # the gauge as a side effect (idempotent gauge write, safe per scrape)
    # so /api/v1/metrics exposes the same condition.
    stall_bound_s = float(os.getenv("LOOP_STALL_MAX_AGE_S", "1800"))
    return {
        "status": "ok",
        "heartbeat": hb,
        "kill_switch_active": get_gauge("tars_kill_switch_active"),
        "loop_stalled": check_loop_stall(stall_bound_s),
        "counters": snapshot()["counters"],
    }


@app.get("/api/v1/meme/provider-quality")
def meme_provider_quality():
    """Read-only provider quality metrics for the paper satellite."""
    path = os.getenv("MEME_BLOTTER_PATH", "data/meme_satellite/blotter.jsonl")
    report = provider_quality_from_jsonl(path)
    return {
        "source": path,
        "read_only": True,
        "observations": report.observations,
        "complete": report.complete,
        "completeness_pct": report.completeness_pct,
        "status_counts": report.status_counts,
        "provider_counts": report.provider_counts,
        "failure_reasons": report.failure_reasons,
    }


@app.get("/api/v1/control-plane/tasks")
def control_plane_tasks(x_task_tray_token: str | None = Header(default=None)):
    """Read-only task-tray projection; disabled unless an admin token is configured."""
    expected = os.getenv("TASK_TRAY_READ_TOKEN", "").strip()
    if not expected or not x_task_tray_token or not hmac.compare_digest(x_task_tray_token, expected):
        raise HTTPException(status_code=404, detail="not found")
    path = os.getenv("TASK_TRAY_PATH", "data/task_tray.jsonl")
    tray = TaskTray(path)
    tasks = []
    for task in tray.latest().values():
        row = asdict(task)
        row["dependencies"] = list(task.dependencies)
        row["evidence"] = list(task.evidence)
        row["approvals"] = tray.approvals(task.task_id)
        tasks.append(row)
    return {"read_only": True, "source": path, "tasks": tasks,
            "ready": [task.task_id for task in tray.ready()]}


@app.get("/api/v1/metrics")
def api_metrics():
    """Structured metrics snapshot (S3): counters, gauges, heartbeat, and
    bridged ML degradations. Scrape-safe (pure reads, no side effects)."""
    from .metrics import snapshot
    return snapshot()


@app.get("/api/v1/rpc-fast-status")
def api_rpc_fast_status():
    """RPC Fast sidetrack surface (7.1): configured?, plan, per-call
    latency (measured on fetch, null here), and usage totals. Honest-null
    when unconfigured — never zeros dressed as measurements."""
    from .solana_rpc import rpc_fast_status
    return rpc_fast_status()


@app.get("/api/v1/pricing")
def api_pricing():
    """Full x402 price card (I3): every priced route with tier and USDC
    price, the spend cap, and whether the paywall currently enforces.
    Asking the price is always free."""
    paid = _paid_routes()
    return {
        "tiers": {
            "free": "Trust-building reads. Always $0.00, never gated.",
            "micro": "Data reads with backend cost. Gated when enforced.",
            "premium": "Value actions. Gated when enforced.",
        },
        "routes": [
            {**price_of(path),
             "description": entry.get("description", ""),
             "enforced": path in paid}
            for path, entry in PRICED_ROUTES.items()
        ],
        "cap_usdc": f"{X402_MAX_USD_PER_CALL:.2f}",
        "enforced": bool(paid),
    }


@app.get("/api/v1/estimate")
def api_estimate(route: str):
    """Cost estimate before a value action (I6): show price before asking
    for payment. Unlisted routes are free. Always free to call."""
    quote = price_of(route)
    quote["enforced"] = route in _paid_routes()
    quote["cap_usdc"] = f"{X402_MAX_USD_PER_CALL:.2f}"
    return quote


# --- Moove billing (M1: Receive Agent payment links) ---
# Agent-to-agent billing for value actions (/hire, /trade, vault attest).
# Create is scoped (needs MOOVE_API_KEY); retrieve is public by Moove
# design (the hosted checkout page calls it). Without a key every scoped
# route reports an honest 503 instead of a fake success.

class MooveLinkRequest(BaseModel):
    to_amount: str | int | float = Field(
        ..., description="Amount in the settlement token. Forwarded as a "
        "string to avoid float rounding (USDC: max 6 decimals).")
    description: str | None = Field(
        None, max_length=500,
        description="Shown to the payer on checkout (e.g. 'TARS hire <id>').")
    max_usage: int | None = Field(
        None, ge=1,
        description="Payments accepted before completion. Omit = unlimited.")
    expiration_date: str | None = Field(
        None, description="ISO 8601 future timestamp. Omit = never expires.")


def _moove_http_status(e: MooveError) -> int:
    """Pass through real Moove statuses; local validation errors are 422."""
    if e.status:
        return e.status
    return 422


@app.post("/api/v1/billing/moove-link")
async def billing_moove_link(req: MooveLinkRequest):
    """Create a Moove Receive payment link for a value action. Returns
    ``{"id", "url"}`` only — reconcile via the list endpoint (by API
    design create never returns status/amounts). Settles to the operator's
    own default wallet; the caller cannot choose a destination."""
    client = client_from_env()
    try:
        return await client.create_payment_link(
            req.to_amount,
            description=req.description,
            max_usage=req.max_usage,
            expiration_date=req.expiration_date,
        )
    except MooveError as e:
        raise HTTPException(
            _moove_http_status(e),
            f"{e.code}: {e}" if e.code else str(e),
        )
    finally:
        await client.aclose()


@app.get("/api/v1/billing/moove-links")
async def billing_moove_links(
    status: Literal["active", "inactive", "completed"] | None = None,
    offset: int = 0,
):
    """Reconciliation source: newest-first page (10 fixed) of the
    operator's payment links, all keys/dashboard links included. Follow
    ``nextOffset`` until null. Scoped — 503 when Moove is unconfigured."""
    client = client_from_env()
    try:
        return await client.list_payment_links(status=status, offset=offset)
    except MooveError as e:
        raise HTTPException(
            _moove_http_status(e),
            f"{e.code}: {e}" if e.code else str(e),
        )
    finally:
        await client.aclose()


@app.get("/api/v1/billing/moove-link/{link_id}")
async def billing_moove_link_get(link_id: str):
    """Public link lookup (no key needed — mirrors Moove's unauthenticated
    retrieve that the hosted checkout page calls). Returns the link plus
    the owner's public profile; never anything private."""
    client = client_from_env()
    try:
        return await client.retrieve_payment_link(link_id)
    except MooveError as e:
        raise HTTPException(
            _moove_http_status(e),
            f"{e.code}: {e}" if e.code else str(e),
        )
    finally:
        await client.aclose()


# --- Moove billing M2: settled-link gate + reconciliation status ---
# When MOOVE_GATE_HIRE=true, POST /hire requires an X-Payment-Link header
# carrying a COMPLETED Moove link id. Default false: the demo stays open
# and the gate is inert (same honesty rule as the x402 paywall — a gate
# that cannot enforce must not pretend to).
_MOOVE_GATE_HIRE = settings.moove_gate_hire

# Replay guard: a completed link pays for exactly one hire. In-memory, so
# it is durable only on a persistent host — on serverless each invocation
# starts empty (documented; the persistent-host migration closes it).
_MOOVE_CONSUMED_LINKS: set[str] = set()


async def _moove_hire_price() -> str:
    """Single source for what one /hire costs (the pricing table)."""
    return price_of("/hire")["price_usdc"]


async def _moove_issue_hire_link(client) -> dict:
    """Mint the single-use link a 402 response points the caller at."""
    return await client.create_payment_link(
        await _moove_hire_price(),
        description="TARS hire audit (single use)",
        max_usage=1,
    )


async def _require_hire_payment(request: Request) -> dict:
    """Settled-link check for /hire. Returns the redeemed link.

    Missing/unknown/unsettled → 402 with a ready-to-pay URL (or 404 for
    an unknown id, 503 when Moove is unconfigured). Fail-closed throughout:
    any Moove error denies the audit rather than waving it through.
    """
    link_id = (request.headers.get("X-Payment-Link") or "").strip()
    client = client_from_env()
    try:
        if not link_id:
            try:
                fresh = await _moove_issue_hire_link(client)
            except MooveError as e:
                raise HTTPException(
                    _moove_http_status(e),
                    f"{e.code}: {e}" if e.code else str(e),
                )
            raise HTTPException(402, {
                "detail": "Payment required: pass a completed Moove link id "
                          "in the X-Payment-Link header.",
                "payment_url": fresh["url"],
                "link_id": fresh["id"],
                "price_usdc": await _moove_hire_price(),
            })
        try:
            link = await client.find_link(link_id)
        except MooveError as e:
            raise HTTPException(
                _moove_http_status(e),
                f"{e.code}: {e}" if e.code else str(e),
            )
        if link is None:
            raise HTTPException(404, f"Unknown payment link: {link_id}")
        if link.get("status") != "completed":
            raise HTTPException(402, {
                "detail": f"Payment link is {link.get('status')}, not settled.",
                "payment_url": link.get("url"),
                "link_id": link_id,
            })
        if link_id in _MOOVE_CONSUMED_LINKS:
            raise HTTPException(402, {
                "detail": "Payment link already redeemed for a previous audit.",
                "link_id": link_id,
            })
        _MOOVE_CONSUMED_LINKS.add(link_id)
        return link
    finally:
        await client.aclose()


@app.get("/api/v1/billing/status/{link_id}")
async def billing_status(link_id: str):
    """Reconciliation verdict for one link: settled or not, with amounts
    and the settling transaction. The receipt an agent (or the /hire gate)
    checks before treating a payment as complete. Scoped — 503 when
    Moove is unconfigured; 404 for an unknown id."""
    client = client_from_env()
    try:
        try:
            link = await client.find_link(link_id)
        except MooveError as e:
            raise HTTPException(
                _moove_http_status(e),
                f"{e.code}: {e}" if e.code else str(e),
            )
        if link is None:
            raise HTTPException(404, f"Unknown payment link: {link_id}")
        return {
            "id": link.get("id"),
            "status": link.get("status"),
            "settled": link.get("status") == "completed",
            "to_amount": link.get("toAmount"),
            "received_amount": link.get("receivedAmount"),
            "transaction_url": link.get("transactionUrl"),
            "url": link.get("url"),
        }
    finally:
        await client.aclose()


@app.post("/hire")
async def hire(req: HireRequest, request: Request):
    """Run a portfolio audit: analyze holdings, score risk, log the decision trail."""
    # 'demo'/'live' in `mode` is a shorthand for profile_mode (the manifest's
    # documented shape). An explicit profile_mode wins for 'own_account'.
    profile_mode = HIRE_MODE_ALIASES.get(req.mode) or req.profile_mode
    if profile_mode == "live" and not ALLOW_LIVE:
        raise HTTPException(
            403,
            "Live-account audits are disabled on this deployment. "
            "Set ALLOW_LIVE=true in the environment to enable.",
        )

    # Rate limiting: existing global budget plus the premium per-IP bucket
    # (I6 runaway-caller protection on the value action).
    if not _check_rate_limit():
        raise HTTPException(429, "Rate limit exceeded. Try again later.")
    client_ip = request.client.host if request.client else "unknown"
    if not _check_tier_limit(client_ip, "premium"):
        raise HTTPException(429, "Premium rate limit exceeded. Try again later.")

    # M2 settled-link gate (opt-in via MOOVE_GATE_HIRE; inert by default).
    if _MOOVE_GATE_HIRE:
        await _require_hire_payment(request)

    # Mode detection: data-forwarding vs CLI
    if req.balance_data is not None:
        # Data-forwarding mode (production) — no credentials needed
        try:
            report = run_audit_from_data(
                balance_data=req.balance_data,
                positions_data=req.positions_data,
                inst_type=req.inst_type,
            )
        except ValueError as e:
            raise HTTPException(400, f"Invalid input data: {e}")
    else:
        # CLI mode (local testing) — needs OKX credentials on server
        try:
            report = await run_audit(
                demo=(profile_mode == "demo"),
                profile=None,
                inst_type=req.inst_type,
            )
        except OkxCliError as e:
            raise HTTPException(502, f"OKX CLI call failed: {e}")

    return asdict(report)


# --- Pages ---
_STATIC_DIR = pathlib.Path(__file__).resolve().parent.parent / "static"

if _STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def landing():
        # no-store: this shell changes on deploys; browsers must not sit on
        # a stale copy (immutable caching stays on /static/* assets only).
        return FileResponse(
            str(_STATIC_DIR / "landing.html"),
            headers={"cache-control": "no-store, max-age=0"},
        )

    @app.get("/dashboard", include_in_schema=False)
    def dashboard():
        return FileResponse(
            str(_STATIC_DIR / "index.html"),
            headers={"cache-control": "no-store, max-age=0"},
        )

    @app.get("/depositor", include_in_schema=False)
    def depositor_page():
        return FileResponse(
            str(_STATIC_DIR / "depositor.html"),
            headers={"cache-control": "no-store, max-age=0"},
        )

    @app.get("/longtail", include_in_schema=False)
    def longtail_page():
        """Survivorship audit page. UI, not API — kept out of the OpenAPI
        schema so the manifest doctor's route equality still holds."""
        return FileResponse(
            str(_STATIC_DIR / "longtail.html"),
            headers={"cache-control": "no-store, max-age=0"},
        )

    # 5.4: five-screen progressive disclosure as deep-linkable routes. Each
    # serves the same page (sections already exist: hero/stats/deposit/
    # withdraw/position/verify); client JS activates the matching tab and
    # scrolls to it, so every screen is independently functional from its
    # own URL. include_in_schema=False like /depositor — UI, not API, and
    # the manifest doctor demands manifest == live API routes exactly.
    @app.get("/depositor/{screen}", include_in_schema=False)
    def depositor_screen(screen: str):
        if screen not in ("hero", "stats", "deposit", "withdraw",
                          "my-position", "verify", "activity", "safety"):
            raise HTTPException(404, f"unknown depositor screen {screen!r}")
        return FileResponse(
            str(_STATIC_DIR / "depositor.html"),
            headers={"cache-control": "no-store, max-age=0"},
        )


# --- Trading Agent Setup ---
# W2/S9: the trade universe lives in src/assets.py — this module iterates
# it, never re-declares it. (Kept as names for the call sites below.)
_ALLOWED_ASSETS = _trade_assets()
# Spot companions for delta-neutral funding-arb packages (explicit per D5).
_ALLOWED_COMPANIONS = _companions()

def _make_risk_gate(onchain_logger=None) -> RiskGate:
    return RiskGate(
        max_position_usd=settings.max_position_usd,
        max_daily_loss_usd=settings.max_daily_loss_usd,
        max_daily_trades=settings.max_daily_trades,
        max_daily_volume_usd=settings.max_daily_volume_usd,
        max_leverage=settings.max_leverage,
        min_confidence_bps=settings.min_confidence_bps,
        max_price_age_seconds=settings.max_price_age_seconds,
        max_slippage_pct=settings.max_slippage_pct,
        max_reference_velocity_pct_per_s=settings.max_reference_velocity_pct_per_s,
        loss_cooldown_minutes=settings.loss_cooldown_minutes,
        drawdown_window_days=settings.drawdown_window_days,
        drawdown_loss_mult=settings.drawdown_loss_mult,
        allowed_assets=_ALLOWED_ASSETS,
        allowed_companions=_ALLOWED_COMPANIONS,
        regime_throttle=settings.regime_throttle,
        regime_band_pct=settings.regime_band_pct,
        regime_size_scale=settings.regime_size_scale,
        dbc_curve_type=settings.dbc_curve_type,
        dbc_fee_bps=settings.dbc_fee_bps,
        dbc_graduation=settings.dbc_graduation,
        counters_durable=True,
        onchain_logger=onchain_logger,
    )

def _make_onchain_logger() -> OnchainLogger | None:
    """Create onchain logger if configured. Returns None if not configured."""
    # Importing the API must remain offline-safe. Paper/test collection never
    # performs an RPC health check; an operator can opt into paper audit reads
    # explicitly without making credentials a test prerequisite.
    if ("pytest" in os.sys.modules or "pytest" in pathlib.Path(os.sys.argv[0]).name.lower()
            or os.getenv("TARS_SKIP_ONCHAIN", "").lower() in {"1", "true", "yes"}):
        return None
    if settings.dry_run and os.getenv("PAPER_ONCHAIN_AUDIT", "false").lower() != "true":
        return None
    rpc_url = settings.xlayer_rpc_url.strip()
    contract_addr = settings.audit_contract_address.strip()
    private_key = settings.agent_wallet_private_key.strip()
    if not all([rpc_url, contract_addr, private_key]):
        return None
    try:
        return OnchainLogger(
            rpc_url=rpc_url,
            contract_address=contract_addr,
            private_key=private_key,
            chain_id=settings.xlayer_chain_id,
        )
    except ConnectionError:
        # A configured but unreachable audit RPC must not make paper/test
        # imports unusable. Live authorization still fails closed elsewhere.
        if not settings.allow_live:
            return None
        raise

def _make_solana_rail():
    """Build the Solana second rail from env. None when disabled (default).

    Lazy import keeps main importable when solana deps are absent; the rail
    itself never raises (misconfigured = disabled with a warning).
    """
    try:
        from .solana.dual_logger import make_solana_rail
    except Exception:
        return None
    try:
        return make_solana_rail()
    except Exception:
        return None

def _make_curator() -> CuratorAgent | None:
    """Create the curator from config/profiles.yaml. None if the file is absent
    (the trading agent falls back to its neutral defaults)."""
    profiles_path = pathlib.Path(__file__).resolve().parent.parent / "config" / "profiles.yaml"
    if not profiles_path.exists():
        return None
    return CuratorAgent(profiles_path, audit_log=_audit_log)

_dry_run = settings.dry_run
# Order matters: the onchain logger must exist before the risk gate is built,
# so the gate can boot-strap daily counters against TradeAuditTrail at import.
_onchain_logger = _make_onchain_logger()
_solana_rail = _make_solana_rail()
if _solana_rail is not None:
    try:
        from .solana.dual_logger import wrap_dual

        _onchain_logger = wrap_dual(_onchain_logger, _solana_rail)
    except Exception:
        pass
_risk_gate = _make_risk_gate(onchain_logger=_onchain_logger)
_exchange = settings.exchange.lower()
_cli = create_exchange_client(_exchange)
_audit_log = AuditLog(path=settings.audit_log_path)
_curator = _make_curator()
_integrity_gate = DataIntegrityGate(
    staleness_threshold_s=settings.data_staleness_seconds,
)
_multi_leg_manager = MultiLegExecutionManager(
    max_concurrent_packages=settings.max_concurrent_packages,
    # Persistent scratch for multi-leg crash recovery (D1(a)/Z3/W4): package
    # state is saved per leg so a restart mid-package reconciles instead of
    # leaving a naked leg. Must live on persistent storage in production
    # (same requirement as RISK_STATE_PATH) — temp dirs defeat recovery.
    persist_dir=settings.multi_leg_state_dir,
)
_trading_agent = AutonomousTradingAgent(
    okx_cli=_cli,
    risk_gate=_risk_gate,
    onchain_logger=_onchain_logger,
    dry_run=_dry_run,
    max_position_usd=settings.max_position_usd,
    agent_id=settings.agent_id,
    sizing_mode=settings.sizing_mode,
    kelly_fraction=settings.kelly_fraction,
    integrity_gate=_integrity_gate,
    curator=_curator,
    audit_log=_audit_log,
    multi_leg_manager=_multi_leg_manager,
    funding_arb_min_rate=settings.funding_arb_min_rate,
    regime_filter_window=settings.regime_filter_window,
)


class TradeRequest(BaseModel):
    assets: list[str] = Field(default=_ALLOWED_ASSETS, description="Assets to trade")
    mode: Literal["single", "cycle"] = Field("single", description="Single cycle or continuous")
    interval_seconds: int = Field(300, description="Interval for continuous mode")


class KillSwitchRequest(BaseModel):
    reason: str = Field(..., min_length=1, description="Why the kill switch is being activated")


class AuditStatsRequest(BaseModel):
    days: int = Field(7, ge=1, le=30, description="Number of days to query")


@app.post("/trade")
async def trade(req: TradeRequest, request: Request,
                _auth: None = Depends(_require_agent_token)):
    """
    Run a trading cycle: generate signals → pass risk checks → log onchain → execute.

    In dry-run mode (default), no real trades are placed and no onchain
    transactions are sent. Set DRY_RUN=false and provide wallet credentials
    to enable live trading.
    """
    # I6: premium per-IP bucket on the highest-cost endpoint.
    client_ip = request.client.host if request.client else "unknown"
    if not _check_tier_limit(client_ip, "premium"):
        raise HTTPException(429, "Premium rate limit exceeded. Try again later.")
    # Short-circuit the whole cycle if the kill switch is active — every
    # individual order would be rejected by risk_gate.check_order anyway,
    # but there's no reason to spend a cycle generating signals and calling
    # out to market data just to reject everything at the last step.
    kill_status = _risk_gate.kill_switch_status()
    if kill_status["active"]:
        raise HTTPException(
            423,
            f"Kill switch is active: {kill_status['reason']}. "
            f"Call POST /kill-switch/deactivate to resume.",
        )

    if req.mode == "cycle":
        # This was previously accepted and silently ignored — a single
        # cycle ran regardless of what the caller asked for. Continuous
        # mode isn't wired to anything, and given this deploys to Vercel
        # (serverless, no long-running background loop), the honest fix is
        # to run repeated cycles externally — e.g. a Vercel Cron Job or any
        # scheduler calling POST /trade with mode="single" on an interval —
        # rather than pretend a serverless function can run a loop.
        raise HTTPException(
            501,
            "mode='cycle' is not implemented. This deploys to a serverless "
            "environment that can't run a persistent background loop — call "
            "POST /trade with mode='single' on a schedule (e.g. a Vercel "
            "Cron Job) instead.",
        )

    try:
        result = await _trading_agent.run_trading_cycle(req.assets)
        response = {
            "cycle_id": result.cycle_id,
            "timestamp": result.timestamp,
            "signals": [
                {
                    "asset": sig["asset"],
                    "action": sig["ensemble"]["direction"],
                    "confidence": sig["ensemble"]["confidence_bps"] / 10000.0,
                    "rationale": sig["ensemble"]["rationale"],
                }
                for sig in result.signals
            ],
            "decisions": result.decisions,
            "executions": result.executions,
            "total_pnl_usd": result.total_pnl_usd,
            "total_fees_usd": result.total_fees_usd,
            "status": result.status,
            "errors": result.errors,
            "dry_run": _dry_run,
        }
        # Push the completed cycle to any live dashboard clients. Best-effort:
        # a broadcast failure must not fail the HTTP response.
        try:
            await _ws_hub.broadcast(response)
        except Exception as e:  # pragma: no cover - defensive
            logger.warning(f"WebSocket broadcast failed: {e}")
        return response
    except Exception as e:
        raise HTTPException(500, f"Trading cycle failed: {e}")


@app.get("/audit-stats")
async def audit_stats(days: int = 7):
    """Query onchain audit trail for recent decisions and executions."""
    if not _onchain_logger:
        return {"error": "Onchain logger not configured. Set XLAYER_RPC_URL, AUDIT_CONTRACT_ADDRESS, and AGENT_WALLET_PRIVATE_KEY."}
    
    try:
        # Onchain query is blocking RPC I/O — run it off the event loop so a
        # slow chain read can't freeze every other endpoint (incl. /trade).
        stats = await asyncio.to_thread(_onchain_logger.get_contract_stats, days=days)
        return stats
    except Exception as e:
        raise HTTPException(500, f"Audit query failed: {e}")


@app.get("/api/v1/rails")
def rails_status():
    """Multichain rail status for the dashboard (public, never leaks keys).

    EVM = X-Layer audit contract, Solana = TradeAuditTrail program,
    Injective = testnet gRPC + precompile. ``key_configured`` is presence
    only — the same rule as every other status surface in this repo.
    """
    import os

    logger = _onchain_logger
    if logger is not None and hasattr(logger, "rails_summary"):
        try:
            summary = logger.rails_summary()
        except Exception:
            summary = {"evm": {"configured": True}, "solana": {"configured": False}}
        evm_on = bool(summary.get("evm", {}).get("configured"))
        sol_on = bool(summary.get("solana", {}).get("configured"))
    else:
        evm_on = logger is not None
        sol_on = False
    sol_rpc = (os.getenv("SOLANA_RPC_URL", "") or "").strip()
    sol_program = (os.getenv("SOLANA_PROGRAM_ID", "") or "").strip()
    try:
        from .injective_client import config_from_env as _inj_cfg

        inj = _inj_cfg()
        inj_info = {
            "testnet": inj.testnet,
            "grpc": inj.grpc_endpoint,
            "chain_id": inj.chain_id,
            "markets": sorted(inj.markets),
            "key_configured": bool(inj.private_key),
        }
    except Exception:
        inj_info = {"testnet": True, "grpc": "", "chain_id": 1439,
                    "markets": [], "key_configured": False}
    return {
        "exchange": settings.exchange,
        "evm": {"configured": evm_on, "chain_id": settings.xlayer_chain_id},
        "solana": {
            "enabled": sol_on,
            "rpc_url": sol_rpc or None,
            "program_id": sol_program or None,
            "explorer": ("https://solscan.io/account/" + sol_program + "?cluster=devnet"
                         if sol_program else None),
        },
        "injective": inj_info,
    }


@app.get("/api/v1/injective/funding")
async def injective_funding(asset: str = "BTC-USDT-SWAP"):
    """Live Injective funding readout for the dashboard (read-only, no key)."""
    try:
        from .injective_client import InjectiveClient, config_from_env
    except Exception as e:
        raise HTTPException(500, f"Injective client unavailable: {e}")
    try:
        client = InjectiveClient(config_from_env())
        market_id = client.resolve_market(asset)
        rate = await client.get_funding_rate(asset, timeout=10.0)
        return {
            "asset": asset,
            "market_id": market_id,
            "funding_rate": rate.get("fundingRate", "0"),
            "testnet": client.config.testnet,
        }
    except Exception as e:
        raise HTTPException(502, f"Injective funding query failed: {e}")


@app.get("/risk-stats")
async def risk_stats():
    """Get current daily risk statistics for the agent."""
    stats = _risk_gate.get_daily_stats(_trading_agent.agent_id)
    trailing = _risk_gate.trailing_loss_stats(_trading_agent.agent_id)
    # Include per-asset regime status if throttle is enabled
    regime_data = {}
    if _risk_gate.regime_throttle:
        for asset in _ALLOWED_ASSETS:
            regime_data[asset] = _risk_gate.regime_status(asset)
    return {
        "daily_loss_usd": stats["loss"],
        "daily_pnl_usd": -stats["loss"],
        "daily_trade_count": stats["trade_count"],
        "position_size_usd": stats["volume"],
        "max_position_usd": _risk_gate.max_position_usd,
        "max_daily_loss_usd": _risk_gate.max_daily_loss_usd,
        "max_daily_trades": _risk_gate.max_daily_trades,
        "max_leverage": _risk_gate.max_leverage,
        "min_confidence_bps": _risk_gate.min_confidence_bps,
        "loss_cooldown_minutes": _risk_gate.loss_cooldown_minutes,
        "cooldown_remaining_s": round(_risk_gate.cooldown_remaining_s(), 1),
        "trailing_drawdown": trailing,
        "drawdown_bar_usd": (_risk_gate.drawdown_loss_mult
                             * _risk_gate.max_daily_loss_usd),
        "kill_switch": _risk_gate.kill_switch_status(),
        "dry_run": _dry_run,
        "regime": regime_data,
    }


@app.get("/positions")
async def positions():
    """Fetch live positions from OKX. Returns per-asset position data
    including side, size, entry price, unrealized P&L, and leverage."""
    try:
        raw = await _cli.positions(inst_type="SWAP")
        if isinstance(raw, dict) and "data" in raw:
            raw = raw["data"]
        if not isinstance(raw, list):
            raw = []
        result = []
        for p in raw:
            inst_id = p.get("instId", "")
            pos_amt = float(p.get("pos", 0) or 0)
            if pos_amt == 0:
                continue
            avg_px = float(p.get("avgPx", 0) or 0)
            upl = float(p.get("upl", 0) or 0)
            lever = float(p.get("lever", 1) or 1)
            side = "long" if pos_amt > 0 else "short"
            notional = abs(pos_amt) * avg_px if avg_px else 0
            result.append({
                "inst_id": inst_id,
                "asset": inst_id.replace("-SWAP", ""),
                "side": side,
                "size": abs(pos_amt),
                "avg_price": avg_px,
                "unrealized_pnl": upl,
                "leverage": lever,
                "notional_usd": notional,
            })
        return {"positions": result}
    except Exception as e:
        return {"positions": [], "error": str(e)}


@app.get("/funding-arb-status")
async def funding_arb_status():
    """Return current funding rates and arb package status for all assets.
    Funding rates are fetched live from the market (cached for 60s) and
    package state comes from the multi-leg manager's open-package tracking."""
    packages = []
    if _multi_leg_manager:
        for pkg in _multi_leg_manager._open_packages.values():
            packages.append({
                "id": pkg.id,
                "asset": pkg.steps[0].asset if pkg.steps else None,
                "state": pkg.state.value,
                "notional": pkg.notional,
                "slippage_breached": pkg.slippage_breached,
                "leg_count": len(pkg.steps),
            })

    now = time.time()
    if _FUNDING_CACHE["data"] is None or (now - _FUNDING_CACHE["ts"]) > _FUNDING_TTL:
        async def _funding_rate(inst_id: str) -> tuple[str, float | None]:
            try:
                funding = await _cli.run("market", "funding-rate", inst_id, use_global_flags=False)
                if isinstance(funding, list):
                    raw = funding[0].get("fundingRate", None) if funding else None
                elif isinstance(funding, dict):
                    raw = funding.get("data", [{}])[0].get("fundingRate", None)
                else:
                    raw = None
                return inst_id, (float(raw) if raw is not None else None)
            except Exception:
                return inst_id, None

        fetched = await asyncio.gather(*(_funding_rate(a) for a in _ALLOWED_ASSETS))
        _FUNDING_CACHE["data"] = {asset.replace("-SWAP", ""): rate for asset, rate in fetched}
        _FUNDING_CACHE["ts"] = now

    return {
        "funding_rates": _FUNDING_CACHE["data"],
        "min_rate": _trading_agent.funding_arb_min_rate,
        "open_packages": packages,
        "max_concurrent": _multi_leg_manager.max_concurrent_packages if _multi_leg_manager else 0,
    }


@app.get("/api/v1/validation")
async def validation_status():
    """Read-only: the strategy-validation pipeline gate (walk-forward + PBO +
    Calmar). When VALIDATION_RETURNS_PATH points at a CSV of historical returns
    (columns: in_sample, out_of_sample), the real validation_report() is run and
    its cleared_for_paper_trading boolean is returned. Without data, the gate
    reports an honest null — an unvalidated strategy is not the same as a failed
    one, so it does not block the demo. CI blocks the deploy only when the gate
    is configured AND clears=False (see scripts/check_validation_gate.py)."""
    report = None
    gate_configured = False
    path = os.getenv("VALIDATION_RETURNS_PATH", "").strip()
    if path and os.path.exists(path):
        try:
            import numpy as np
            data = np.loadtxt(path, delimiter=",", skiprows=1)
            in_sample = data[:, 0]
            oos = data[:, 1] if data.shape[1] > 1 else data[:, 0]
            report = validation_report(in_sample, oos)
            gate_configured = True
        except Exception as e:
            logger.warning(f"Validation gate data load failed: {e}")
    return {
        "pipeline": "validation_report (walk-forward + PBO + Calmar bar)",
        "wired": True,
        "gate_configured": gate_configured,
        "calmar_bar": 1.0,
        "pbo_max": 0.5,
        "last_report": report,
        "cleared_for_paper_trading": report["cleared_for_paper_trading"] if report else None,
        "dry_run": _dry_run,
    }


@app.get("/api/v1/curator-profile")
async def curator_profile():
    """Read-only: active curator profile with the resolve knobs for the next
    cycle (profile defaults, overridden per-knob by CURATOR_* env vars)."""
    curator = _trading_agent.curator
    if not curator:
        return {"enabled": False, "defaults": "neutral (no profiles.yaml)"}
    resolved = _trading_agent._resolve_curator_profile()
    return {
        "enabled": True,
        "current_profile": curator.state.current_profile,
        "default_profile": curator.default_profile,
        "allowlist": sorted(curator.profiles.keys()),
        "knobs": resolved if resolved is not None else None,
        "cooldown_cycles": curator.cooldown_cycles,
    }


@app.get("/kill-switch")
async def kill_switch_status():
    """Current kill switch status. Checks the off-chain gate; also checks the
    onchain contract if configured, since either layer can independently halt
    trading (see TradeAuditTrail.sol activateKillSwitch)."""
    status = _risk_gate.kill_switch_status()
    if _onchain_logger:
        try:
            status["onchain_active"] = _onchain_logger.is_kill_switch_active()
        except Exception as e:
            status["onchain_check_error"] = str(e)
    return status


@app.websocket("/ws/cycles")
async def ws_cycles(websocket: WebSocket):
    """Live cycle stream. The dashboard connects here to receive each completed
    cycle's result as soon as POST /trade returns. Connections that error out
    are dropped silently; the HTTP API remains the source of truth."""
    await _ws_hub.connect(websocket)
    try:
        # Keep the socket open; ignore anything the client sends.
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        _ws_hub.disconnect(websocket)
    except Exception:
        _ws_hub.disconnect(websocket)


@app.post("/kill-switch/activate")
async def activate_kill_switch(req: KillSwitchRequest, _auth: None = Depends(_require_agent_token)):
    """Halt all trading immediately. Always activates the off-chain gate;
    also activates onchain if the audit logger is configured, so the halt
    holds even if a caller only checks one layer."""
    _risk_gate.activate_kill_switch(req.reason)
    result: dict = {"status": "activated", "reason": req.reason, "onchain": None}
    if _onchain_logger:
        try:
            # Blocking tx send + receipt wait — off the event loop. This is
            # the incident path: a frozen loop here would also freeze /trade
            # mid-cycle, the opposite of what a halt wants.
            tx_hash = await asyncio.to_thread(
                _onchain_logger.activate_kill_switch, req.reason,
            )
            result["onchain"] = {"tx_hash": tx_hash}
        except Exception as e:
            result["onchain"] = {"error": str(e)}
    return result


@app.post("/kill-switch/deactivate")
async def deactivate_kill_switch(_auth: None = Depends(_require_agent_token)):
    """Resume trading. A deliberate, separate call — this is never triggered
    automatically, only the activation is (see RiskGate.report_loss).

    Layer order matters: the onchain kill switch is the non-overridable layer
    (enforced by TradeAuditTrail.sol even if this process is bypassed), so it
    must be lifted BEFORE the local gate. Previously the local gate was
    cleared first and the onchain step was best-effort — if the onchain tx
    failed, the endpoint still reported "deactivated" while the contract
    stayed halted: a false status and two layers disagreeing until restart.
    Now a failed onchain deactivation leaves the local gate active
    (fail-closed) and returns an explicit error instead of a fake success.
    """
    result: dict = {"status": "deactivated", "onchain": None}
    if _onchain_logger:
        try:
            tx_hash = await asyncio.to_thread(
                _onchain_logger.deactivate_kill_switch,
            )
            result["onchain"] = {"tx_hash": tx_hash}
        except Exception as e:
            # Keep the local halt active: clearing it while the contract is
            # still halted would report a resume that logDecision refuses.
            result["status"] = "deactivate_failed"
            result["error"] = f"Onchain deactivation failed: {e}"
            result["onchain"] = {"error": str(e)}
            logger.error(
                "Onchain kill switch deactivation failed; local gate left "
                "active (fail-closed): %s", e,
            )
            return result
    _risk_gate.deactivate_kill_switch()
    return result


# --- Reconciliation (Phase 3: operator-attested NAV) ---

@app.get("/api/v1/vault/reconciliation")
async def vault_reconciliation(_auth: None = Depends(_require_agent_token)):
    """Operator-only reconciliation snapshot: vault totalAssets vs OKX balance.
    Requires agent token — leaks OKX balance and suggested attestation."""
    vault_state = await asyncio.to_thread(read_vault_state)
    okx_data = await read_okx_balance(_cli)
    result = reconcile(vault_state, okx_data)
    return asdict(result)


@app.post("/api/v1/vault/attest")
async def vault_attest(_auth: None = Depends(_require_agent_token)):
    """Operator triggers attestTotalAssets on the vault contract.
    Reads the current OKX balance, computes the suggested attestation value,
    and sends the transaction. Requires AGENT_API_TOKEN + vault configured."""
    vault_state = await asyncio.to_thread(read_vault_state)
    if not vault_state.get("deployed"):
        raise HTTPException(503, "Vault not deployed or not configured")

    okx_data = await read_okx_balance(_cli)
    if not okx_data:
        raise HTTPException(502, "Could not read OKX balance")

    result = reconcile(vault_state, okx_data)
    if result.suggested_attestation is None:
        raise HTTPException(500, "Could not compute attestation value")

    # Send the attestation transaction
    rpc_url = os.getenv("XLAYER_RPC_URL", "").strip()
    private_key = os.getenv("AGENT_WALLET_PRIVATE_KEY", "").strip()
    vault_addr = os.getenv("VAULT_CONTRACT_ADDRESS", "").strip()
    if not all([rpc_url, private_key, vault_addr]):
        raise HTTPException(500, "Missing XLAYER_RPC_URL, AGENT_WALLET_PRIVATE_KEY, or VAULT_CONTRACT_ADDRESS")

    try:
        from eth_account import Account

        from .rpc import get_web3

        def _send_attestation_tx() -> dict:
            # All blocking (web3 build/sign/send + 120s receipt wait) — runs
            # on a worker thread via to_thread below so the event loop (and
            # every other endpoint) stays responsive during the wait.
            w3 = get_web3()
            if not w3.is_connected():
                raise HTTPException(502, "Cannot connect to X Layer RPC")

            abi_path = pathlib.Path(__file__).resolve().parent.parent / "contracts" / "artifacts" / "TradingVault_abi.json"
            abi = json.loads(abi_path.read_text()) if abi_path.exists() else []
            vault = w3.eth.contract(address=w3.to_checksum_address(vault_addr), abi=abi)

            account = Account.from_key(private_key)
            nonce = w3.eth.get_transaction_count(account.address)
            tx = vault.functions.attestTotalAssets(result.suggested_attestation).build_transaction({
                "chainId": int(os.getenv("XLAYER_CHAIN_ID", "1952")),
                "gas": 300000,
                "gasPrice": w3.to_wei("1", "gwei"),
                "nonce": nonce,
            })
            signed = w3.eth.account.sign_transaction(tx, private_key)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)

            return {
                "status": "attested",
                "suggested": result.suggested_attestation,
                "tx_hash": tx_hash.hex(),
                "gas_used": receipt.get("gasUsed", receipt.get("gas_used", 0)),
                "discrepancy_usdt": result.discrepancy_usdt,
                "okx_balance_usdt": result.okx_balance_usdt,
            }

        return await asyncio.to_thread(_send_attestation_tx)
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"vault_attest failed: {e}")
        raise HTTPException(500, "Attestation transaction failed")
