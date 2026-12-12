# V40 Master Specification — Historical Strategy Recovery

Status: **RECOVERY SPEC — read-only reconstruction, NOT a live-trading authorization.**
Generated: 2026-12-03
Audited Git commit: `0c80e1b9f776195464aa2a4af66378f80716ec99` (branch `integration/t100-v40-live-signal-intake-20261108`)
Authoritative source directory: `/Users/chrpapas/Downloads/t100_chronological_contract_lots_v39_1/`
Frozen archive: `/Users/chrpapas/v40_parity_for_live.zip` (SHA-256 `2918f4589e8d564ca55b6f24aa2e9a868b5d214653ad7d92acaf1729fd1e4cb5`)

This document reconstructs the complete historical V40 strategy from its original research
source, following every import. It reproduces rules verbatim and does **not** redesign,
optimize, or substitute rules from older experiments (V7–V37). It is the reference against
which the live integration branch is audited in `V40_IMPLEMENTATION_GAPS.md`.

**Data location (updated 2026-12-03):** the historical datasets are on the volume
`/Volumes/The BOX/trader-backtest/` (`~/trader-backtest` and `~/trader-backtest-ssd` do not
exist). The stage dataset, candle DB, funding cache, and `t100-v40-capital-2000/` outputs were
re-hashed and matched provenance exactly, and both replays were re-run read-only:
the original V40 replay reproduced the frozen metrics **bit-identically**, and the independent
V6 whole-portfolio replay reproduced **128/128 exit events with zero mismatches** and
`conditional_full_portfolio_event_and_accounting_parity=True`. See
`V40_IMPLEMENTATION_GAPS.md` §1.1–§1.2 and `V40_SOURCE_MANIFEST.json` `relocated_historical_data`.

---

## 1. Authority and provenance

V39.1 is the authoritative research line. V40 is a capital-parameterized derivative of
V39.1 produced by an automated, single-pass patch:

| Artifact | Role | SHA-256 |
|---|---|---|
| `contract_replay_v39.py` (V39.1) | integer-lot corrected replay engine | `6e73af4b3358e0c36a9d73f9d8e12076408658f9af74dc6e3d3c7bae57a0b2c1` |
| `v40_make_scaling_runner.py` | generates V40 from V39.1 (never modifies V39.1) | `42fa8337c8243ac28f7de51a3222ea49cc0637d21055a1b9f908df8bdd1e162f` |
| `contract_replay_v40_scale.py` | **the V40 simulator** (the "original simulator") | `bf8ba6a08332abdb5bdddd38356249a08b8c3e85d4d695a426bbd51b3d51867c` |

`provenance.json` (`docs/evidence/issue-14/provenance.json`) records
`original_simulator_sha256 = bf8ba6a0…`, which is exactly the `contract_replay_v40_scale.py`
hash. V39.1 differs from V39 only in `contract_replay_v39.py`, `test_contract_replay_v39.py`
and `README_MAC.md` (17 other modules are byte-identical); V39.1 fixes a float→integer
orphan-lot bug (a 1,000-contract full close could strand one contract under `minVol`).

Frozen stage dataset anchor (must match on every replay):

```
STAGE_SHA = 94d41f5077324673d79dc367f5b66b41732ebf1c37e4e046c9ae09bc72b795ca
```

---

## 2. Frozen input files (read-only)

Located under `/Volumes/The BOX/trader-backtest/` (the `~/trader-backtest/` and
`~/trader-backtest-ssd/` paths do **not** exist; see §16.1):

- `destroyed-secondary-pump-episodes-v2/episode_stage_dataset.csv` — Stage1/Stage2 episodes (SHA `94d41f50…`, 32.9 MB)
- `historical-market-data-min30-v1/historical-market-data-min30-v1.sqlite` — Min30 OHLCV candles (3.93 GB)
- `mexc-certification-cache-v1.sqlite` — funding settlements (`symbol, settle_ts, rate`, 81.3 MB)
- `t100-cross-margin-solvency-v36/mexc_current_public_contract_specs.json` — **CURRENT** contract spec reference (explicitly `NOT_HISTORICAL`)
- `t100-cross-margin-solvency-v36/symbols_requiring_historical_mexc_specs.txt` — symbol union
- V32 parity sources: `t100-volatility-exit-horizon-v32/{audit.json,metrics.csv,fills.csv}`
- Ancestor audits: V16 `t100-atr-floor-liquidity-v16/audit.json`, V28 `t100-exante-volatility-v28/audit.json`,
  V31 `t100-exit-capacity-horizon-v31/audit.json`, V38 `t100-contract-quantization-impact-v38/audit.json`
- Original V40 capital outputs: `t100-v40-capital-{2000,10000,100000}/{entries,exits,fills,gate_decisions,metrics,monthly_equity,current_lot_child_orders}.csv` + `audit.json`

The parity archive `v40_parity_for_live.zip` holds the frozen scenario outputs:
`candidates.csv`, `prior49_bars.csv`, and per-capital (`2000/10000/100000`)
`entries.csv`, `gate_decisions.csv`, `metrics.csv`.

---

## 3. Global constants

| Constant | Value | Meaning |
|---|---|---|
| `INITIAL_CAPITAL` | `2000.0` USDT | starting equity |
| `FEE_RATE` | `0.0008` (8 bps) | per-fill fee |
| `BAR_SECONDS` | `1800` | one Min30 bar |
| `DEFAULT_START` | `2023-02-03T02:30:00+00:00` | replay start |
| `DEFAULT_END` | `2026-09-25T08:30:00+00:00` | replay end |
| `CAP_PCT` | `5.0` | % of prior-30m turnover usable per (scenario, symbol, bar) |
| `HAIRCUT` | `0.50` | exit-liquidity haircut (H4 sizing) |
| `STRESS_MULT` | `1.75` | stressed stop-buyback multiplier (H4 sizing) |
| `slots` | `4` | max concurrent positions |
| `stop` | `75.0` | initial adverse stop (%) |
| `activation` | `14.0` | trailing-arm favorable (%) |
| `gap` | `0.5` | trail distance below best favorable (return pp) |
| `low_gross` | `100.0` | gross % for low-ATR tier |
| `high_gross` | `250.0` | gross % for high-ATR tier |
| ATR tier threshold | `5.7` | high tier if `stage1_atr7_pct >= 5.7` |
| ATR candidate floor | `4.0` | Stage1 gate floor |
| `nominal_leverage` | `5.0` | pooled-margin proxy (research only) |
| `equity_reserve` | `0.05` | equity withheld in shock calc |
| `entry_shock` | `0.20` | parallel adverse short move in shock budget |
| `cost` (scenario) | `100.0` or `200.0` bps | per-side slippage |
| `exit_fill` | `open_worst` | gap-aware cover convention |

Scenario under study (the frozen identity target):

```
V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID
```

---

## 4. Candidate universe (historical candidate selection)

Source: `stage_reference.build_candidate_sets_exact_v2` + `atr_floor_v16.build_floor_pools`.

1. `load_exact_v2_stage_dataset` reads the validated stage table (27,776 stage rows, 21,838 episodes).
2. `validate_exact_v2_dataset` enforces hard anchors: `multi_stage_ge2 = 4314`,
   `multi_stage_ge3 = 1172`, `long_episode_gt30d = 2`, `strict180_complete30 = 14508`,
   `strict365_complete30 = 9668`, `unaligned_ts = 0`, `duplicate_stage_keys = 0`.
3. `build_candidate_sets_exact_v2` builds gates over pump24 ∈ {15,20,25},
   ATR ∈ {none,4.0,5.7}, dd365 ∈ {none,90,95,97}. Each candidate is the **Stage2** entry
   and requires **Stage1** `strict365`, Stage1 `pump24_pct >= pump_min`, Stage1
   `atr7_pct_entry >= atr_min`, Stage1 `dd365_pct >= dd_min`.
4. `build_floor_pools(pools['P15_A0_D0'], floors=(4.,))[4.]` yields exactly **146** candidates
   (gate `P15_A4_D0`: pump24 ≥ 15%, ATR ≥ 4.0%, dd365 unconstrained).

Only Stage-1 point-in-time features are used; future outcome columns are never read.

### 4.1 Raw-market signal generation vs. historical candidate selection

These are **two distinct stages** that must not be conflated:

**A. Raw-market Stage1/Stage2 signal generation** — *produces* the frozen stage table. It is
the episode state machine in `stage_reference.py` (`load_p2`, `reconstruct_episodes`) driven by
`run_destroyed_secondary_pump_episodes_v2.py` (on the research volume). It reconstructs
"physical-pump proxy" episodes from raw P2 signals:

- **P2 signal ingestion** (`load_p2`): reads raw `{symbol, utc, entry, atr30_7_pct}` rows;
  **excludes stablecoin base assets** (`STABLECOIN_BASES` hard-coded list) and non-positive entries.
- **Episode reset semantics** (`reconstruct_episodes`): a new episode starts only when the
  rolling 72-hour return (`r72`, from the close 144 bars earlier) **crosses from positive to
  non-positive** between consecutive P2 signals of the same symbol. Merely remaining ≤0 does
  not reset.
- **Stage feature computation at signal time**: `pump24_pct = r24`, `r72_pct`, and the
  `strict180` / `strict365` flags (≥180/365 days of candle history before the signal).
- **Entry anchoring**: `entry_ts = ceil_bar(signal_ts)` (next Min30 boundary).

**B. Historical candidate selection** — *consumes* the frozen stage table. This is what the
V40 replay actually runs (`load_exact_v2_stage_dataset` + `build_candidate_sets_exact_v2` +
`build_floor_pools`). It only reads the pre-built `episode_stage_dataset.csv` and filters it;
it does **not** re-derive episodes, r72, or the P2 thresholds.

**Unverified signal-generation assumptions** (carried into the frozen table, not re-validated
by the V40 replay):

1. The P2 "pump" signal definition and its thresholds were chosen retrospectively (post-selected,
   not OOS).
2. The `r72` episode-reset rule (positive→non-positive crossing) is a heuristic; its correctness
   for episode boundary placement is asserted by the frozen anchors, not re-derived.
3. The `STABLECOIN_BASES` exclusion list is a hard-coded heuristic.
4. `pump24/atr7/dd365` Stage-1 features are trusted as stored in the CSV; the raw computation
   (`r24`, `atr7_pct_entry`, `dd_from_365d_high_pct`) is not recomputed by V40.
5. **Numerically equivalent signal engine.** The frozen P2 signals were produced by
   `run_min30_historical_proxy_v1.py`, a Min30 historical proxy of the **same** `app.signals`
   run/exhaustion state machine used by the live T100/225 scanner. Both use **native Min30**
   candles with identical feature formulas (r24 = 48×30m, r72 = 144×30m, ATR7, EMA-α0.36, retest
   window 3×30m), identical episode reset (`r72 ≤ 0` between signals), and identical Stage1 gate
   (`strict365 AND r24≥15% AND atr7≥4%`), yielding the identical **146** Stage2 candidates. The
   only divergence is the V2 study's documented removal of the ATH97/ATR5.7 final gate (a separate
   legacy strategy). See `docs/V40_SIGNAL_PARITY_AUDIT.md`.

---

## 5. Pre-entry volatility gate (`VOL30_SKIP`)

Source: `volatility_v28.decision`, `preentry_v26.PriorCandles.features`, `combined_v32.CombinedRun.admit`.

Feature `pre_24h_close_vol_pct` is computed causally from exactly the **49 strictly prior
completed** Min30 candles (never the execution bar): 48 newest-to-oldest log-close returns,
sample standard deviation scaled by √48 × 100:

```
pre_24h_close_vol_pct = stdev(log(c[i]/c[i+1]) for i in 0..47) * sqrt(48) * 100
```

Gate decision (only `VOL30_SKIP` is in the V40 scenario registry):

```
if pre_24h_close_vol_pct >= 30.0  -> SKIP
else                              -> ADMIT
```

Missing/incomplete prior history is a `MISSING` (hard-fail; never a silent removal).

---

## 6. Entry admission (mode E, horizon H4)

Sources: `replay_v12.CapacityRun.admit` / `ablation_v15.AdaptiveRun.admit` (mode E),
`exit_horizon_v31.horizon_entry_limit`, `research_shock.shock_budget_available_notional`.

Precedence (exact order):
1. **duplicate** — symbol already open → reject (`duplicate_rejections`).
2. **slots** — `len(positions) >= slots` (4) → reject (`capacity_rejections`).
3. **missing entry candle** → reject (`missing_entry`).
4. **anchor** — `abs(entry_candle.open / candidate.entry - 1)*100 > 0.1` → hard error.
5. **ruin** — `equity() <= 0` → ruined, no entry.

Sizing (all notional in USDT):

```
high   = stage1_atr7_pct >= 5.7
gross  = high_gross (250) if high else low_gross (100)
desired = equity * gross / (100 * slots)

b        = entry_shock + (1 + entry_shock) / (nominal_leverage * (1 - equity_reserve))
         = 0.20 + 1.20 / (5 * 0.95)
budget   = max(0, (equity - b * marked_existing_gross) / (b + fee_and_slip_rate))
requested = min(desired, budget)

# H4 is a stressed EXIT-capacity ceiling, NOT a 120-min entry window.
exit_bound  = cap_pct/100 * p10 * horizon(4) * HAIRCUT(0.50) / STRESS_MULT(1.75)
entry_bound = min(cap_pct/100 * prior30, cap_pct/100 * p25, exit_bound)
free        = cap_pct/100 * prior30_turnover - used_same_bar_usdt   # causal, completed candle only

modeled = min(requested, free, entry_bound)
```

`p25`/`p10` are lower order statistics of the trailing 48 completed 30m turnover amounts
(`historical_quantile`: `sorted[ceil(p*N)-1]`). `prior30` is the strictly previous completed
candle's quote amount.

On admission: debit `modeled * (FEE_RATE + slippage_bps/10000)` from realized/fee ledger;
open `Position(candidate, modeled, entry)`; increment `entered`.

---

## 7. Turnover quota (5% prior-30m)

Source: `turnover_v10.HistoricalTurnover`, `replay_v12.CapacityRun.quota/use_quota`.

Per `(scenario, symbol, bar)` a shared quota is reserved:

```
quota_total = 5% * previous_30m_raw_amount   # strictly the completed candle at t-1800
```

All fills — entry, normal exit, delayed/forced exit, risk trim — consume this quota.
A fill may not exceed remaining quota; the unused remainder carries forward as a **pending**
mandatory exit, retried at subsequent bar opens. The 5% cap is a causal volume-based allowance,
explicitly **not** executable order-book depth.

---

## 8. Exit logic (adverse-first, `open_worst`)

Sources: `research_shock.exit_decision`/`update_trail`, `replay_v12.CapacityRun.process`,
`stage_reference.process_bar`.

For each open short, one completed Min30 bar is evaluated in strict **adverse-first** order
(the bar's adverse HIGH is processed before its favorable LOW):

**Pre-trail stop (not yet armed):**
```
trigger = entry * (1 + stop/100)          # entry * 1.75
if bar.high >= trigger:
    exit at max(trigger, bar.open)        # open_worst: a gap-up short fills at the WORSE of open and stop
    reason = "pretrail_stop"
```

**Trailing stop (armed):**
```
trigger = entry * (1 - max(0, best_favorable - gap)/100)
if bar.high >= trigger:
    exit at max(trigger, bar.open)
    reason = "trail"
```

**Trail arming/updating (only if no adverse exit fired this bar):**
```
favorable = (1 - bar.low/entry) * 100
if not armed and favorable >= activation(14): arm; best = favorable
elif armed and favorable > best:               best = favorable
```
A trail armed by this bar cannot exit in the same bar; it takes effect on the next bar.

The exit price is `open_worst` (`max(trigger, open)`), never the optimistic older `reference_low`
gap-low model.

**Partial / delayed exits (quota-limited):** if the quota cannot cover the full close, the
covered fraction fills at the trigger/open price, the rest becomes a pending mandatory exit
(`_fill_close`), retried at the next bar's open as `delayed_exit` (reason `delayed_forced_exit`
or `…_partial`). `max_exit_delay_bars`, `late_exit_bar_slots`, and `pending_mandatory_exits`
track the delays.

---

## 9. Contract-lot quantization (V39.1 integer-lot)

Sources: `contract_lots_v37.metadata/order_children`, `contract_replay_v39.LotRun`.

Current-spec metadata (`contractSize`, `volUnit`, `minVol`, `maxVol`) is **CURRENT and not
historical**. Two policies govern unknown specs:
- `HYBRID` — missing/invalid specs keep the original V32 unverified quantity (passthrough).
- `KNOWN_ONLY` — skip such entries (illustrative only; not a trading gate).

For a known symbol (source `contract_replay_v39.py:36-58,132-153`):

```
step_units(q, step) = floor(q / step)                 # integer step-unit count (divides by step ONCE)

# ENTRY quantize-down (admit):
q_raw   = notional / (contractSize * entry)           # raw contract quantity (contracts)
units   = step_units(q_raw, step)                     # = floor(q_raw / step) — integer contract-step units
entry_contracts = step * units                        # re-quantized contract quantity
entry_notional   = entry_contracts * contractSize * entry   # <= original notional (round-down)

# EXIT (known inventory stored as integer units):
unit_exit_notional = step * contractSize * exit_price
full_close: take_units = available_units              # exact stored units, no float round-trip
partial:    take_units = floor(min(remaining, free_quota) / unit_exit_notional)  # floored to units

order_children(qty, meta):                            # minimum same-bar/same-price child count
    units   = step_units(qty, step)                   # qty must be step-aligned and > 0
    min_u   = ceil(minVol / step)
    max_u   = step_units(maxVol, step)                # None => 1 child
    n       = ceil(units / max_u)                     # child count; 0 if units < min_u,
                                                      #   max_u < min_u, or units < n*min_u
```

Invariants (V39.1 fix):
- Inventory is stored as **integer contract-step units** at entry, never reconstructed from float USDT.
- A **full close** uses the stored units exactly (no float→Decimal→floor orphan).
- A **partial close** floors to units and must not leave a residual `< min_units`
  (`dust_remainder_prevented`); if impossible, the whole close is deferred (`minQuotaDeferrals`).
- Exit price/quantity never exceed quota or inventory (`LOT_EXIT_OVEREXECUTED` guard).

Metrics: `rounding_noise_full_exits`, `dust_remainders_prevented`,
`invalid_partial_min_deferrals`, `child_orders_extra`, `entry_qty_round_events`,
`exit_qty_round_events`, `pending_lot_diagnostics`.

---

## 10. Funding

Source: `research_shock.funding_db` / `funding`.

For each funding row `(symbol, settle_ts, rate)` within range, binned to the 30m ceiling
`apply_ts = ceil(settle_ts / BAR) * BAR`:

```
if position open and position.entry_ts < settle_ts:
    change = marked_notional * rate
    if change < 0: change *= adverse_funding_mult (1.0 → no multiplier in V40)
    realized += change; funding_events += 1
```

`funding_net = funding_received - funding_paid`. The funding cache warns `WAL_FORMAT_NO_WAL_FILE`
(earlier uncheckpointed transactions are unrecoverable); completeness is not independently proven.

---

## 11. Margin / shock-buffer proxy (research only)

Sources: `buffer_v8.BufferRun.observation`, `research_shock.Run.observation`,
`deleverage_v7.budget_b/target_reduction`.

On each bar, mark-to-market at the concurrent candle **HIGH** envelope:

```
high_eq   = equity at candle HIGH (open positions)
high_gross = marked gross at candle HIGH
for shock in (0.10, 0.20):
    shocked_eq    = high_eq - shock * high_gross
    shocked_gross = (1 + shock) * high_gross
    im_req   = shocked_gross / 5
    im_avail = (1 - 0.05) * shocked_eq
    mmr_req  = shocked_gross * (0.05 + FEE_RATE)
```

Counters: `margin_proxy_breach_bars`, `high_im_violation_bars`,
`high_shock_im_violation_bars`, `high_mmr_5pct_violation_bars`,
`audit_{10,20}_{im,maintenance}_bars`, `shock_worst_equity_to_requirement`.

**Risk trims (prior-close):** `risk_open` decides from the previous close + settled funding
and fills at the next bar OPEN (never high/low):

```
b = 0.20 + 1.20/(5*0.95)
reduce_gross = gross if equity<=0 else min(gross, max(0, (b*gross - equity*0.998)/(b - exit_cost_rate)))
# reduce positions sorted by marked notional descending; fraction = min(1, reduce/marked)
```

V40 HYBRID 100 bps recorded **0** risk trims; 200 bps recorded **1** trim (see
`independent-reconstructed-entry-sizing.json`).

---

## 12. Per-bar chronological event ordering

Source: `contract_replay_v39.chronological_replay`.

For `t` from `start` to `end` step `BAR_SECONDS`:

1. **month boundary** — record last observed equity for month rollover.
2. **start_bar(t)** — reset per-bar quota.
3. **funding(events)** — apply settled funding (prior mark).
4. **risk_open(t, candles)** — prior-close trim plans, then pending mandatory exits, at OPEN.
5. **admit(candidate, candle)** — new entries (time order within the bar, dedup by symbol).
6. **observation(candles)** — mark-to-market (close & high), shock/margin audit, peak & DD update.
7. **process(t, candles)** — adverse-first exit decisions + trail updates.
8. **equity/peak/max_dd/ruined** — post-bar equity, peak, drawdown, ruin check.

---

## 13. Accounting, drawdown and terminal metrics

Source: `research_shock.Run.metrics`, `economics_v23`, `buffer_v8.BufferRun.metrics`.

```
equity()   = capital + realized + Σ position.pnl(mark)          # mark = close (or stale on gaps)
equity_at_high = capital + realized + Σ position.pnl(candle_high)
multiple   = final_equity / initial
close_dd_pct        = min over bars (equity_at_close / peak - 1) * 100
high_envelope_dd_pct = min over bars (equity_at_high / peak - 1) * 100
peak_gross_to_equity = max over bars (gross / equity)
```

`final_equity` is rounded to 8 decimals in the frozen CSV; the independent Decimal replay
retains full precision (see §15).

---

## 14. Frozen reference endpoints (HYBRID, 100 bps)

Source of truth: `capital_2000/metrics.csv` row `V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID`
and the full-precision independent replay (`docs/evidence/issue-14/independent-marked-equity-drawdown.json`).

| Metric | Frozen CSV | Full precision (independent replay) |
|---|---|---|
| initial equity | `2000.0` | `2000` |
| eligible candidates | `146` | `146` |
| entries | `108` | `108` |
| volatility skips | `24` | `24` |
| occupancy rejections | `14` (= capacity 12 + duplicate 2) | `14` |
| closed positions | `105` | `105` |
| open at horizon | `3` | `3` |
| max concurrent positions | `4` | `4` |
| exit records | `128` (= 105 closed + 23 partial) | `128` |
| funding events | `2536` | `2536` |
| final equity | `14476.81238416` | `14476.81238380537480693441351` |
| high-aware drawdown | `-54.8664` % | `-54.86637237961587211692497311` % |
| close drawdown | `-50.0955` % | `-50.09548017658900208717836766` % |
| capital multiple | `7.238406` | — |
| peak gross/equity | `2.0901` | — |

---

## 15. Assumptions and explicit limitations

Frozen in every research audit (`audit.json`) — these are **not** resolved by this spec:

1. **Retrospective post-selection, not OOS.** All thresholds (VOL30, ATR4/5.7, H4, 5% cap)
   were chosen after inspecting this same 2023–2026 window.
2. **Turnover is not liquidity.** 5% of prior-30m quote turnover is a causal volume proxy,
   not executable order-book depth.
3. **CURRENT contract specs are not historical specs.** `contractSize`/`volUnit`/`minVol`/`maxVol`
   are today's snapshot; historical point-in-time lots/tiers are unverified.
4. **Child orders are hypothetical.** `maxVol` splits assume same-bar/same-price fills; no L2,
   queue, spread, or market impact.
5. **30m OHLC cannot resolve intrabar stop/trail order.** The `adverse-first` + `open_worst`
   convention is a model, not exchange-verified native-stop fills.
6. **Margin is a proxy.** 5× initial leverage, 5% reserve, 5% MMR are research assumptions,
   not verified historical MEXC risk tiers or mark-price liquidation.
7. **Funding cache may be incomplete** (`WAL_FORMAT_NO_WAL_FILE`).
8. **No liquidation, no venue execution, no live authorization.** `historical_venue_executable_certified`
   and `live_authorization` are always `False`.

---

## 16. Source-code reference map

| Concern | Module(s) |
|---|---|
| Stage2 candidate construction | `stage_reference.build_candidate_sets_exact_v2`, `atr_floor_v16.build_floor_pools` |
| Prior-candle features (vol/mom) | `preentry_v26.PriorCandles.features` |
| Volatility gate | `volatility_v28.decision` |
| Entry admission (E-mode, H4 sizing) | `replay_v12.CapacityRun.admit`, `ablation_v15.AdaptiveRun.admit`, `exit_horizon_v31.horizon_entry_limit` |
| Shock budget / margin | `research_shock.shock_budget_available_notional`, `buffer_v8.BufferRun.observation` |
| Exit decision / trail | `research_shock.exit_decision`/`update_trail` |
| Partial / delayed / trim fills | `replay_v12.CapacityRun._fill_close`/`risk_open`/`process` |
| Contract lots (V39.1) | `contract_lots_v37.metadata`/`order_children`, `contract_replay_v39.LotRun` |
| Turnover quota | `turnover_v10.HistoricalTurnover`, `replay_v12.CapacityRun.quota` |
| Funding | `research_shock.funding_db` |
| Chronological driver | `contract_replay_v39.chronological_replay` |
| V40 capital scaling | `contract_replay_v40_scale.py` (via `v40_make_scaling_runner.py`) |
| Raw-market episode state machine | `stage_reference.load_p2` / `reconstruct_episodes` (driven by `run_destroyed_secondary_pump_episodes_v2.py`) |
| Live scanner signal engine (distinct lineage) | `app/t100_200_scanner.py`, `app/signals.py`, `app/t100_200_worker.py` |

---

## 17. Reproduction & audit metadata

Audited Git commit: `0c80e1b9f776195464aa2a4af66378f80716ec99`.

### 17.1 Replay commands (read-only, output redirected to `/tmp`)

Runtime: `/usr/local/bin/python3.12` (CPython **3.12.16**). Both replays and the research
source use the **Python standard library only** (no third-party packages); the V39.1 source
SHA-256 set is pinned in `V40_SOURCE_MANIFEST.json`.

```bash
# Original V40 replay (12 scenarios at reference capital 2000)
cd /Users/chrpapas/Downloads/t100_chronological_contract_lots_v39_1
/usr/local/bin/python3.12 contract_replay_v40_scale.py \
  --root "/Volumes/The BOX/trader-backtest" \
  --output /tmp/v40_rerun_capital2000 \
  --initial-capital 2000
# result: metrics.csv byte-identical to frozen archive; V32 4/4 H4 parity passed.

# Independent V6 whole-portfolio replay
cd /Users/chrpapas/Downloads
/usr/local/bin/python3.12 v40_whole_portfolio_replay_v6.py \
  --folder "/Volumes/The BOX/trader-backtest/t100-v40-capital-2000" \
  --candles "/Volumes/The BOX/trader-backtest/historical-market-data-min30-v1/historical-market-data-min30-v1.sqlite" \
  --funding "/Volumes/The BOX/trader-backtest/mexc-certification-cache-v1.sqlite" \
  --lot-snapshot "/Volumes/The BOX/trader-backtest/t100-cross-margin-solvency-v36/mexc_current_public_contract_specs.json" \
  --output /tmp/v40_v6_rerun.json
# result: 128/128 exit events, 0 mismatches, conditional_full_portfolio_event_and_accounting_parity=True.

# Frozen-identity verification against the real archive
cd /Users/chrpapas/mexc-exhaustion-scanner
/usr/local/bin/python3.12 -m app.t100_v40_frozen_replay_identity /Users/chrpapas/v40_parity_for_live.zip

# Offline regression suite (pytest 9.2.0, venv /tmp/v40_verify_venv, 95 tests)
cd /Users/chrpapas/mexc-exhaustion-scanner
/tmp/v40_verify_venv/bin/python -m pytest -q \
  tests/test_t100_v40_frozen_replay_identity.py \
  tests/test_t100_v40_admission.py \
  tests/test_t100_v40_candidate_occupancy_audit.py \
  tests/test_t100_v40_146_candidate_account_state_replay.py \
  tests/test_t100_v40_unreleased_exit_policy.py \
  tests/test_t100_v40_at_entry_contract_specs.py \
  tests/test_t100_v40_four_slot_guardian_policy.py \
  tests/test_t100_live_v40_lot_capacity_audit.py \
  tests/test_t100_live_v40_historical_stage2_audit.py
```

### 17.2 Input and diagnostic-script SHA-256 (readable inputs)

| File | SHA-256 |
|---|---|
| `v40_whole_portfolio_replay_v6.py` | `c1fa0cf1681216333c9f9adec18119ec1d3d3191e7ee71f806b6da72a079d4fa` |
| `v40_independent_exit_fill_probe_v5.py` | `8b9fa3ce350b2d9ff38b1d96fdfa62cfd3d64bfab81468c7f2c458568c177824` |
| `mexc-certification-cache-v1.sqlite` | `7028c30d80ea7a6d522eb81483b0c66989ffac8f6a6a162bc832cf798f7e53d1` |
| `historical-market-data-min30-v1.sqlite` | `e944e9c24af2c41c4617b99402d70ee20ff4e368f80b803957681135dcfe6ddf` |
| `episode_stage_dataset.csv` | `94d41f5077324673d79dc367f5b66b41732ebf1c37e4e046c9ae09bc72b795ca` |
| `v40_parity_for_live.zip` | `2918f4589e8d564ca55b6f24aa2e9a868b5d214653ad7d92acaf1729fd1e4cb5` |
