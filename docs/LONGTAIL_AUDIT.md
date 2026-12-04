# Long-tail survivorship audit

*Built for the Superteam Earn × CoinGecko "Long Tail" hackathon — Trading &
Financial Markets track. Code: `src/longtail/`, page `/longtail`, API
`/api/v1/longtail/*`. First commit after the 1 Dec 2026 eligibility cutoff.*

## Why this exists

TARS's Solana memecoin satellite (`src/meme_satellite.py`) screens candidates
with `scream_filter` and holds winners for up to `MAX_HOLD_S` (7 days). Its own
docs make two claims that have never been tested:

- `docs/alpha-mode-memecoins.md` — the filter rejects ~95% of candidates before
  buying, and *"a rug cannot be out-predicted, only survived"*.
- `docs/alpha-mode-memecoins.md` §9 parks one research item explicitly:
  *"Scream-filter reject-ratio validation against historical token data
  **(survivorship-blind)**."*
- `docs/build_plan_2026-11-04.md` puts it on the product map as
  *"Utility tokens | Safety and sellability research | Solana | Gated"*.
- `EXPANSION_ROADMAP.md` states the constraint that makes it hard:
  *"survivorship bias makes any fitted return target dishonest."*

A reject ratio measured only against tokens that are still alive is not a
measurement, it is a victory lap. The tokens the screen rejects are, by
definition, the ones that died — and TARS's live data path (DexScreener,
Jupiter, RPC) cannot see them. CoinGecko can: it keeps daily price, volume and
market-cap history for coins that stopped trading months ago.

## The measurement

One question, stated so it can be answered:

> Of the Solana tokens that ever satisfied TARS's observable entry conditions
> — market cap ≥ `MIN_MCAP_USD` **and** `PER_TOKEN_CAP_USD` sellable at
> ≤ `MAX_VOL_FRAC` of that day's traded volume — what fraction could **no
> longer** be sold at that size exactly `MAX_HOLD_S` later?

This is a question about **exitability**, not returns. It deliberately does not
ask whether the token went up. The satellite's time box is 7 days; if the tape
is gone by day 7, the time box is longer than the market it is holding, and no
amount of entry selection fixes that.

### Constants are imported, never restated

```python
from ..meme_satellite import MAX_HOLD_S, MAX_VOL_FRAC, MIN_MCAP_USD, PER_TOKEN_CAP_USD
```

If someone changes `MIN_MCAP_USD` in the satellite, this audit moves with it.
A calibration certificate that can drift from the code it certifies is worse
than no certificate. Regression:
`tests/test_longtail_policy.py::TestParamsComeFromTheSatellite`.

## Discipline the audit refuses to break

### Censoring

A token whose history ends before the 7-day hold elapses is **censored**:
excluded from the denominator and reported separately.

- Counting it as a survivor flatters the screen (the data simply stopped).
- Counting it as a loss condemns the screen (it may have traded for years).

Both are lies in opposite directions. `OUTCOME_CENSORED` is its own bucket, and
`result.censored` is printed next to the rate.

### Gaps are unobserved, not zero

CoinGecko returns aligned arrays; a missing point is `None`, never `0.0`. An
unobserved day is not exitable (fail-closed, matching `scream_filter`), but it is
also not a day the market was dead. `lifecycle.exitable()` and
`coingecko._series_map()` both drop nulls rather than coercing them.

### Sampling

The universe is every Solana coin CoinGecko indexes (~7,000), enumerated by
explicit id from `/coins/markets?ids=…` in 250-id batches.

The sample is a **stratified slice across the market-cap-sorted universe**
(`universe.stratified_sample`), anchored at both ends:

- Taking the bottom N would sample tokens that are dead today — a rigged draw
  that guarantees the audit condemns the screen.
- Taking the top N would guarantee it acquits the screen.
- A slice across the whole distribution is the only draw that lets the answer
  be either.

The sample is deterministic: same universe, same `n`, same tokens, so two runs
are comparable and the seal is reproducible.

### No verdict without a sample

`min_sample = 30` evaluable tokens. Below that the verdict is
`INSUFFICIENT_SAMPLE` — not `CALIBRATED`, not a pass. An audit that cannot
conclude says so.

## Verdict taxonomy

| Verdict | Condition | Reading |
|---|---|---|
| `INSUFFICIENT_SAMPLE` | fewer than 30 evaluable tokens | Cannot conclude. Reported, not hidden. |
| `THRESHOLD_TOO_LOOSE` | ≥ 50% lose exitability inside the hold window | The 7-day box outlives the tape for most admitted tokens. |
| `THRESHOLD_TOO_TIGHT` | ≤ 10% lost **and** ≥ 90% rejected | The floor buys almost nothing at a very high rejection price. |
| `CALIBRATED` | anything between | Residual exit risk sits in a band where floor and time box are both defensible. |

Every verdict ships with `reasons[]` written in sentences, not codes.

## The floor calibration grid

The audit re-runs the whole measurement across
`{10k, 25k, 50k, 100k, 250k, 500k, 1M}` of market-cap floor and reports, per
floor: admitted, evaluable, reject rate, and lost-within-hold.

The recommendation is the **lowest** floor whose lost rate is within 2
percentage points of the best observed — not the best floor. A stricter floor
that buys 0.3pp of survival while rejecting twice as many tokens is not a
calibration, it is a mood.

## The seal

`src/longtail/seal.py` reuses `src/audit_trail.py`'s Merkle primitives — one
hash domain, one verifier, one story:

- one leaf per token (`TokenLifecycle.seal_record()`, measured fields only,
  no prose),
- `merkle_root` over the leaves,
- `dataset_digest`, `params_digest`, `universe_digest`, `coverage_digest`,
- `leaf_index` so a single token's proof can be derived on demand.

```bash
curl -s localhost:8000/api/v1/longtail/evidence/bonk      # leaf + proof + verified
curl -s -X POST localhost:8000/api/v1/longtail/verify \
  -H 'content-type: application/json' -d '{...}'          # tamper -> valid:false
```

`/api/v1/longtail/verify` returns `valid: false` rather than raising, so a
caller cannot confuse "rejected" with "server broke". The `/longtail` page's
**Tamper & re-verify** button does the same in the browser.

## Reproduce

```bash
# keyless works; a free Demo key is ~30x faster (see .env.example)
python -m src.longtail.cli --sample 250 --days 365

uvicorn src.main:app --port 8000
# http://localhost:8000/longtail
```

Artifacts land in `data/longtail/` (`audit.json`, `audit.md`,
`evidence.json`). Responses are cached on disk for 12h, so a re-run is nearly
free and the seal is reproducible.

## Known limits (stated, not hidden)

1. **Coverage.** A token is in the sample only if CoinGecko ever indexed it.
   pump.fun alone printed ~22,581 tokens/day in Sep 2026. This is
   survivorship-blind *within CoinGecko coverage*, not against the full launch
   universe. Every artifact carries this sentence.
2. **Empty history.** Some dead coins return empty `market_chart` arrays.
   They land in `insufficient_data` and are excluded — they are not evidence of
   survival.
3. **Daily granularity.** A token that died and revived inside one day is
   invisible. The satellite holds for days, so daily resolution matches the
   decision being audited.
4. **Market cap is reported, not derived.** Where CoinGecko has no market-cap
   series the entry condition cannot be evaluated, and the token is
   `never_eligible` rather than assumed liquid.

## Rate limits (measured 2026-12-03)

The keyless public tier is a **rolling window, not a rate**. Measured on a fresh
window with 8s spacing: five consecutive `market_chart` calls succeed, the sixth
returns `429` with `retry-after: 60`, and every call after that is rejected until
the window drains. An earlier probe that measured "2 calls" was invalid — it ran
while the window was still tripped.

So the client enforces the budget rather than a sleep: `_pace()` keeps a deque of
call timestamps and, when the window is full, waits until the oldest call ages
out (`CoinGeckoClient._window`, 5 calls / 60s keyless, 30/min with a Demo key,
effectively unlimited with Pro). A `429` still widens the spacing as a
belt-and-braces measure (`_on_throttle`), and successes narrow it back.

Regressions:
`tests/test_longtail_coingecko.py::TestWindowBudget` (budget per tier, window
recording, expiry, and the wait) and
`test_429_widens_the_interval_for_later_calls`.

A free Demo key raises the budget to ~30 calls/min; a Pro/Analyst key removes it.
Set `COINGECKO_API_KEY` + `COINGECKO_TIER`.
