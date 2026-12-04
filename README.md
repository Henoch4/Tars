# TARS — Trade Audit & Risk System

**Automated crypto carry agent with strict safety limits it cannot override, and a public record of every decision — written down before any trade happens.**

*Trade Audit & Risk System — The most trustworthy robot in cinema, survives everything, humor setting 40%.*

A multi-agent AI trading system that combines Wall Street risk management principles with onchain transparency — every trading decision is logged to local audit **before** execution, creating an immutable, verifiable audit trail. Before every trade, the decision is written to a public ledger — written first, traded second — if the write fails, no trade happens. Records cannot be edited or deleted after the fact.

## Backronym: Trade Audit & Risk System

TARS is the robot from *Interstellar*. The name fits this project perfectly: **Trade Audit & Risk System** — a trading robot with rules it cannot break, and a public record of every decision.

## Architecture

```
Market Data → Signal Engine → Risk Gate → Onchain Logger → Execution

  OKX CLI       Mean Reversion
                     Momentum          (non-overridable)
                     Funding Rate         ↓
                                          ↓  if rejected → BLOCKED
                                          ↓  if approved → logDecision() on local audit
                                          ↓  then executeOrder() via OKX CLI
```

### Key Design Decisions

1. **Non-overridable risk gate** (Wall Street principle): The RiskGate sits between the AI signal generator and the execution layer. The AI cannot bypass position limits, daily loss limits, or confidence thresholds.

2. **Onchain audit trail**: Every decision is signed with EIP-191 and submitted to `TradeAuditTrail.sol` on local audit **before** the order hits OKX. If logging fails, trading is blocked. Written first, traded second — if the write fails, no trade happens. Records cannot be edited or deleted after the fact.

3. **Multi-agent pipeline**: Inspired by TradingAgents research paper — separate specialized agents for market data, signal generation, risk evaluation, and execution.

## Backronym: Trade Audit & Risk System

TARS is the robot from *Interstellar*. The name fits this project perfectly: **Trade Audit & Risk System** — a trading robot with rules it cannot break, and a public record of every decision. Before every trade, it writes down what it's about to do in a public record. If the write fails, the trade doesn't happen. There is nothing to take on faith.

## Ported Governance Layers

Five modules ported from a sibling MVP so the live signal set gets the same
pre-trade governance a funding-arbitrage desk would demand (`config/profiles.yaml`
drives the curator):

- **Pre-signal data integrity gate** (`src/data_integrity.py`) — runs BEFORE
  signal generation (Phase 1.5), so a stale/NaN feed or an unreconciled ledger
  blocks the asset before any trade is ever *considered*. Hard blocks are
  audited. Toggle staleness via `DATA_STALENESS_SECONDS`.
- **Curator profile selector** (`src/curator.py`) — selects only from a fixed
  profile allowlist (never writes raw risk params), enforces a switch cooldown,
  auto-reverts on underperformance, and forces `defensive` on drawdown breach.
  Integration is **default-passthrough**: the profile is the default per knob;
  `CURATOR_*` env vars override only the knob they name.
- **Atomic multi-leg execution** (`src/multi_leg.py`) — a two+ leg package
  submitted serially in the same cycle through an explicit state machine
  (PENDING_FILL → LOCKED → SETTLED, or ABORTED). Partial fills unwind the
  filled leg immediately; unlike the source MVP, per-leg `max_slippage_pct` is
  actually enforced — a breached fill triggers the unwind path, never LOCKED.
  Closing legs are admitted past the kill switch so a hard-collar fill (which
  trips the halt) can never block the very unwind that must flatten it.
- **Strategy validation** (`src/validation.py`) — walk-forward windows, PBO,
  Sharpe/CAGR/max-drawdown/Calmar, and a `cleared_for_paper_trading` gate
  (Calmar ≥ 1.0 AND PBO ≤ 0.5). Surface: `GET /api/v1/validation`.
- **Local append-only audit log** (`src/audit_trail.py`) — JSONL log (default
  `audit_log.jsonl`, override `AUDIT_LOG_PATH`) recording every curator switch,
  integrity block, confidence-floor skip, and risk-gate rejection, complementing
  the on-chain decision log. Surface: `GET /api/v1/curator-profile`.

Tests: `python -m pytest tests/ -q` — 1583 tests, fully offline.

> **Backronym reminder**: TARS = Trade Audit & Risk System. Every decision is
> logged before execution. The gap between what it decided and what it was
> allowed to do is zero. You can check everything yourself — the same record
> the robot follows is public.

## Long-tail survivorship audit (CoinGecko data, Solana tokens)

TARS's Solana memecoin satellite screens candidates before buying, and its own
docs claim it rejects ~95% of them. That claim has never been tested against the
tokens that **died** — and the live feeds it screens with cannot test it,
because a token that stopped trading last month is invisible to them.

CoinGecko still holds the daily price, volume and market-cap history of tokens
that are already dead. This feature uses that history to audit TARS's own
screening constants — `MIN_MCAP_USD`, `MAX_VOL_FRAC`, `PER_TOKEN_CAP_USD`,
`MAX_HOLD_S` — against a **survivorship-blind** sample of the Solana long tail.

> Of the Solana tokens that ever cleared TARS's observable entry conditions
> (market cap ≥ floor **and** our size sellable at ≤ 1% of daily volume), what
> fraction could **no longer** be sold at that size 7 days later?

That is a question about exitability, not about returns. The listing's own bar is
*"the numbers must be right and the risk visible"*, so the audit answers exactly
that and nothing more.

### How CoinGecko is used (core, not decorative)

Three endpoints, all load-bearing:

| Endpoint | What it supplies | Why nothing else works |
|---|---|---|
| `/coins/list?include_platform=true` | The Solana mint for every indexed coin (`platforms.solana`) | Exact chain membership in one call — no symbol guessing, no category slug that may not exist |
| `/coins/markets?ids=…` | Market cap + 24h volume for each Solana coin | Enumerates the whole Solana universe (~7,000 coins, 29 batched calls) instead of paging a global market-cap list where Solana is ~2% of rows |
| `/coins/{id}/market_chart?interval=daily` | Daily price, volume and market cap, **including for dead tokens** | The entire audit. DexScreener/Jupiter/RPC only return what is alive now |

Remove CoinGecko and the audit cannot be computed at all — the dead half of the
sample does not exist anywhere else for free.

Verified on a token that is already dead (`10m-mcap-before-valentines`): ATH
volume $537,808 on 2026-02-04 decaying to $25, with all 132 daily observations
still served.

**Attribution.** Every surface that displays this data carries the exact string
in `src/longtail/coingecko.py::ATTRIBUTION`
(`Data provided by CoinGecko - https://www.coingecko.com`): the `/longtail` page
footer, the `/api/v1/longtail/*` payloads, and the generated `audit.md`.

### How Solana is used

- The sample is **Solana SPL tokens only**, selected by `platforms.solana` from
  CoinGecko's coin list; every row carries its mint address into the report and
  the seal.
- The thresholds under test are the ones TARS actually trades on, imported from
  `src/meme_satellite.py` — never restated here. Change the satellite and the
  audit moves with it.
- The measurement is denominated in the satellite's own position size
  (`PER_TOKEN_CAP_USD`) against the token's Solana pool volume, so "sellable"
  means *sellable at the size TARS would hold*.

### Quick start

```bash
# Keyless works, but the public tier is a rolling 5-calls-per-60s window
# (measured 2026-12-03: 5 succeed, the 6th returns 429 with retry-after=60).
# The client enforces that window as a token bucket, so a keyless run paces
# itself instead of tripping the throttle. A free Demo key raises the budget
# to ~30/min and makes a 250-token audit take minutes.
python -m src.longtail.cli --sample 250 --days 365
```

This writes `data/longtail/audit.json`, `audit.md` and `evidence.json`, and
prints the verdict. Then:

```bash
uvicorn src.main:app --port 8000
# page:  http://localhost:8000/longtail
# api:   http://localhost:8000/api/v1/longtail/audit
```

Env (see `.env.example`) — all optional:

```bash
COINGECKO_API_KEY=      # empty = public tier
COINGECKO_TIER=         # demo | pro (inferred from the key when empty)
COINGECKO_CACHE_DIR=data/longtail/cache
LONGTAIL_DATA_DIR=data/longtail
```

Responses are cached on disk (12h), so a re-run is nearly free and the seal is
reproducible.

### The seal: the report checks itself

Every token's evidence leaf is hashed into one Merkle root using the same
primitives as the trade audit trail (`src/audit_trail.py`) — one hash domain,
one verifier, one story. The seal covers the per-token leaves, the audit
parameters, and the universe digest, so a friendlier sample or a looser floor
produces a different root.

```bash
# one token's leaf + membership proof, verified server-side on every request
curl -s localhost:8000/api/v1/longtail/evidence/bonk | jq '.verified'

# edit one field and watch it fail closed
curl -s -X POST localhost:8000/api/v1/longtail/verify \
  -H 'content-type: application/json' \
  -d '{"record":{...},"index":41,"proof":[...],"merkle_root":"..."}' | jq '.valid'
```

The `/longtail` page has a **Tamper & re-verify** button that does exactly this
in the browser.

### What this does not claim

- **Coverage.** A token is in the sample only if CoinGecko ever indexed it.
  pump.fun alone printed ~22,581 tokens/day in Sep 2026, so this is
  survivorship-blind *within CoinGecko coverage*, not against the full launch
  universe. The report states the coverage it had instead of implying the rest.
- **Censoring.** A token whose history ends before the 7-day hold elapses is
  reported as censored and excluded from the denominator. Counting it as a
  survivor would flatter the screen; counting it as a loss would condemn it.
- **No price forecast.** The audit measures whether a position could still be
  exited at size. It says nothing about whether the token would have gone up.

### Tokenized-equity (xStocks) basis & closed-market risk (`src/longtail/rwa_basis.py`)

Closes the `Basis timing | EXCLUDED` gap from `docs/solana/BACKTEST.md` and
tests `src/solana/stock_carry.py` against real Solana history:

- Pulls Solana-deployed tokens in CoinGecko's `xstocks-ecosystem` category
  (`platforms.solana`) and daily `market_chart` prices/volumes alongside
  underlying US equity closes from `src/solana/yahoo.py`.
- Separates **open-market basis** from **closed-market weekend/holiday drift**
  (unhedgeable while US equity rails are shut), measures how often basis clears
  the 150 bps DBC + spread hurdle, flags active dislocations (`>= 100 bps`),
  and seals every asset leaf under the same Merkle domain (`src/longtail/seal.py`).
- Surfaces: `python -m src.longtail.rwa_basis --days 180`,
  `GET /api/v1/longtail/rwa-basis`, `GET /api/v1/longtail/rwa-basis/{coin_id}`,
  and the lower panel of `/longtail`.

### Tests

```bash
python -m pytest tests/test_longtail_*.py -q
```

Fully offline: the CoinGecko client is exercised through `httpx.MockTransport`,
and every arithmetic, censoring, sampling, seal and API path has its own
regression test.


## Files

```
AuditTrailTrader/
├── contracts/
│   ├── contracts/TradeAuditTrail.sol    # Audit trail smart contract
│   ├── artifacts/TradeAuditTrail_abi.json  # Compiled ABI
│   ├── artifacts/TradeAuditTrail_bytecode.txt
│   ├── scripts/deploy.py                 # Python deploy script
│   └── scripts/deploy.js                 # Hardhat deploy script
├── src/
│   ├── main.py          # FastAPI: /hire, /trade, /audit-stats, /risk-stats,
│   │                    #   /kill-switch, /api/v1/{validation,curator-profile}
│   ├── agent.py         # Multi-agent orchestrator
│   ├── signals.py       # Signal: mean rev + momentum + funding
│   ├── execution.py     # OrderExecutor + RiskGate (non-overridable)
│   ├── audit_logger.py  # OnchainLogger (local audit)
│   ├── auditor.py       # Existing risk audit (extended)
│   ├── okx_cli.py       # OKX CLI wrapper
│   ├── validation.py    # Walk-forward + PBO + Calmar strategy validation gate
│   ├── data_integrity.py# Pre-signal integrity gate (staleness/NaN/ledger/orphan)
│   ├── audit_trail.py   # Local append-only JSONL audit log
│   ├── multi_leg.py     # Atomic multi-leg execution (state machine, simulated fills)
│   ├── curator.py       # Profile selector (allowlist, cooldown, auto-revert)
│   └── longtail/        # Survivorship-blind audit + Solana xStocks basis audit
│       ├── coingecko.py #   CoinGecko client (cache, pacing, typed failures)
│       ├── universe.py  #   Solana universe + stratified sampling
│       ├── lifecycle.py #   Exitability, death, censoring per token
│       ├── policy.py    #   Verdicts + market-cap floor calibration grid
│       ├── rwa_basis.py #   Solana xStocks basis & closed-market risk audit
│       ├── seal.py      #   Merkle seal over the evidence leaves
│       ├── report.py    #   Artifact + markdown rendering
│       ├── api.py       #   /api/v1/longtail/* read-only routes
│       └── cli.py       #   python -m src.longtail.cli
├── config/
│   └── profiles.yaml    # Fixed profile allowlist for the curator
├── tests/
│ ├── test_signals.py       # 15 signal tests
│ ├── test_execution.py     # 20 risk gate tests (incl. kill switch)
│ ├── test_auditor.py       # 24 audit tests
│ ├── test_validation.py    # validation pipeline
│ ├── test_data_integrity.py # integrity gate
│ ├── test_audit_trail.py   # local audit log
│ ├── test_multi_leg.py     # multi-leg state machine (incl. slippage unwind)
│ ├── test_curator.py       # curator + default-passthrough env knobs
│ ├── test_agent_wiring.py  # integrity + curator wired into the trading loop
│ └── test_agent_sizing.py  # fractional-Kelly sizing
├── scripts/
│   ├── smoke_test.py            # Legacy audit smoke test
│   └── smoke_test_trading.py    # Trading pipeline smoke test
├── manifest.json          # ASP manifest for okx.ai
├── requirements.txt
└── HACKATHON_SUBMISSION.md
```

## Quick Start

### Run Tests (no network needed)

```bash
pip install -r requirements.txt
python scripts/smoke_test_trading.py
python -m pytest tests/ -v
```

### Deploy Contract

```bash
# Install py-solc-x
pip install py-solc-x

# Compile
python scripts/compile_contract.py

# Deploy to local audit Testnet
set XLAYER_RPC_URL=https://testnet-rpc.xlayer.tech
set DEPLOYER_PRIVATE_KEY=0xYOUR_PRIVATE_KEY
python scripts/deploy_contract.py
```

### Run Trading Agent

```bash
# Configure environment
set XLAYER_RPC_URL=https://testnet-rpc.xlayer.tech
set AUDIT_CONTRACT_ADDRESS=<deployed_contract_address>
set AGENT_WALLET_PRIVATE_KEY=<agent_signing_key>
set OKX_API_KEY=<okx_api_key>
set OKX_SECRET_KEY=<okx_secret>
set OKX_PASSPHRASE=<okx_passphrase>
set DRY_RUN=true  # Set false for live trading

# Start server
python -m uvicorn src.main:app --reload --port 8000

# Run a trading cycle
curl -X POST http://localhost:8000/trade \
  -H "Content-Type: application/json" \
  -d '{"assets": ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"]}'
```

### OKX AI Platform (okx.ai) Endpoint

```bash
curl -X POST http://localhost:8000/hire \
  -H "Content-Type: application/json" \
  -d '{"mode": "own_account", "profile_mode": "demo"}'
```

## Strategy Overview

### Signal Engine (`src/signals.py`)

| Strategy | Description | Tradeable Threshold |
|---|---|---|
| Mean Reversion | Z-score of rolling window; LONG when oversold, SHORT when overbought | Z > 2.0 |
| Momentum | MA crossover (5 vs 20) + volume confirmation | MA spread > 1% |
| Funding Rate | Contrarian signal based on funding rate extremes | ±0.1% |
| Ensemble | Weighted vote of all strategies | Confidence ≥ 70% |

### Risk Engine (`src/execution.py::RiskGate`)

| Parameter | Default | Description |
|---|---|---|
| kill_switch | Inactive | Global halt (auto-triggers on daily loss breach) |
| max_position_usd | $5,000 | Max per-trade position |
| max_daily_loss_usd | $500 | Daily loss limit |
| max_daily_trades | 10 | Daily trade count limit |
| max_leverage | 5.0x | Max leverage allowed |
| min_confidence_bps | 7000 (70%) | Min signal confidence |
| allowed_assets | BTC, ETH, SOL, BNB | Asset allowlist |

> **Note on daily counters**: `RiskGate`'s daily-loss and daily-trade counters are
> in-memory (`src/execution.py`, `_daily_loss` / `_daily_trade_count`), so a
> process restart resets today's accumulated loss/trade counts. Fine for dry-run
> and demo use; for real capital, persist them (Redis/DB) so limits survive
> restarts. The contract-level limits on `TradeAuditTrail.sol` are onchain and do
> survive restarts, but the off-chain counters in the Python gate are not.

## Smart Contract: TradeAuditTrail.sol

**Deployed on**: local audit Testnet (chainId: 1952)
**Native USDC**: Supported (CCTP-ready, MiCA-compliant)

### Contract Functions

| Function | Visibility | Description |
|---|---|---|
| `setRiskParams()` | external | Set non-overridable risk params (can only tighten) |
| `activateKillSwitch()` | external | Halt all trading from this agent |
| `deactivateKillSwitch()` | external | Resume trading after kill switch |
| `logDecision()` | external | Log a trade decision (requires signature + risk check) |
| `recordExecution()` | external | Record post-trade execution receipt |
| `getAgentDailyStats()` | view | Query daily stats for an agent |
| `getRecentDecisions()` | view | Query recent decisions |

### Security Features
- **Signature verification**: EIP-191 personal_sign on every decision
- **Risk param enforcement**: Contract-level position/loss limits
- **Kill switch**: Onchain + off-chain halt, auto-trigger on loss breach
- **Tightening only**: Risk params can only become stricter
- **No relayer bypass**: `onlyAgent` modifier prevents third-party calls

