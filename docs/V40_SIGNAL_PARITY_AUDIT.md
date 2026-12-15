# V40 Signal-Generation Parity Audit (corrected)

Audited Git commit: `0c80e1b9f776195464aa2a4af66378f80716ec99` (branch `integration/t100-v40-live-signal-intake-20261108`)
Generated: 2026-12-03 (revised after re-inspection of `app/t100_200_worker.py`)
Read-only audit. No production code, exchange state, authorization controls, or Render config modified.

---

## 0. Correction of the prior revision

The previous revision of this audit asserted that the T100/225 production worker uses **Min15**
candles and that the frozen V2 engine is a *different signal engine*. Both assertions were
**incorrect**. Independent re-inspection of `app/t100_200_worker.py` at the audited commit shows
the worker already operates on **native Min30** candles with `ATR30_PERIOD`, `EMA_EQ_30_ALPHA`,
and `RETEST_WINDOW_30M`. This revision corrects the record and replaces the earlier
"resolution mapping" conclusion with a verified **numerical equivalence**.

## 1. Question

Are the V2 "Destroyed Secondary Pump" episode engine and the T100/225 production scanner
equivalent historical signal generators?

## 2. What the production worker actually does (verified at commit 0c80e1b)

`app/t100_200_worker.py` imports the run/exhaustion engine from `app.signals` and the frozen
signal contract from `app.t100_200_strategy`, and processes **native Min30** candles end-to-end:

- `_feature_for_symbol` (line 250): `fetch_candles(symbol, "Min30", 420)`;
  - `r24 = pct_return(completed[-49].close, current.close)` (49 bars = 24h),
  - `r72 = pct_return(completed[-145].close, current.close)` (145 bars = 72h),
  - `atr7 = atr(highs, lows, closes, ATR30_PERIOD)` (period 7),
  - `ema_eq = _ema_alpha(closes, EMA_EQ_30_ALPHA, 5)` (α = 0.36),
  - `amount24 = Σ amount[-48:]`, `peak = max(completed[-145:] highs)`,
  - `momentum = 2×30m`, `support = min(low[-3], low[-2])`, plus wick/close-location/structural
    fields — identical formulas to the frozen proxy `run_min30_historical_proxy_v1.py`.
- `_strict365` (line 443): `earliest_candle_time(symbol, "Min30") <= feature_at − 365d`
  (with a deep `get_klines` backfill when short). Semantically equal to the historical
  `history_days >= 365`.
- `_reset_between` (line 463): the episode-reset primitive.
- `_record_p2` (line 487): the P2 recorder + episode/stage state machine.
- `_process_symbol_row` (line 588): the run/exhaustion lifecycle with `evaluate_failed_retest`
  using `RETEST_WINDOW_30M`, rearm (`REARM_NEW_HIGH_PCT`, `CONFIRMED_REARM_HOURS`), and
  `_daily_filter` (Daily Core + Persistence V2) before P2 recording.

There is **no Min15 code path** in the T100/225 worker. The `*_15m` field names inside
`ExhaustionFeatures` / `RunFeatures` (e.g. `upper_wick_ratio_15m`, `volume_zscore_15m`) are
**legacy dataclass field names**; the worker feeds them **Min30-derived** values
(see `_process_symbol_row` lines 609–623).

## 3. Feature extraction — verified identical

| Feature | Frozen proxy (`run_min30_historical_proxy_v1.py`) | Production (`t100_200_worker._feature_for_symbol`) |
|---|---|---|
| 24h return | `pct_return(c[i-48][5], c[i][5])` (48×30m) | `pct_return(completed[-49].close, current.close)` |
| 72h return | `pct_return(c[i-144][5], c[i][5])` (144×30m) | `pct_return(completed[-145].close, current.close)` |
| ATR7 | `atr_series(c, ATR30_PERIOD=7)` | `atr(highs,lows,closes, ATR30_PERIOD=7)` |
| EMA9-eq | `ema_alpha_series(closes, EMA_EQ_30_ALPHA=0.36, 5)` | `_ema_alpha(closes, EMA_EQ_30_ALPHA, 5)` |
| amount24 | `rolling_sum_nullable(amounts, 48)` | `sum(c.amount for c in completed[-48:])` |
| peak | `rolling_peak(c, 145)` | `max(completed[-145:], key=high)` |
| momentum | `pct_return(c[i-2], c[i])` | `pct_return(completed[-3], current)` |
| retest window | `RETEST_WINDOW_30M = 3` | `RETEST_WINDOW_30M` |

## 4. Episode reconstruction — verified equivalent

**Reset condition is "r72 ≤ 0", not "r72 crosses from positive to non-positive."**

- Historical driver (`run_destroyed_secondary_pump_episodes_v2.py`): a new episode when
  `np.flatnonzero(seg <= RESET_R72)` is non-empty (any r72 ≤ 0 between consecutive P2 signals),
  plus a `MISSING_SPLIT_H = 72h` split for feature gaps.
- Production (`_reset_between`): a new episode when any intermediate Min30 close satisfies
  `close/close_72h_ago − 1 ≤ 0`; `reset_reason = "r72_nonpositive_inside"`. No missing-gap split.

Both are the **same "any non-positive r72" predicate** evaluated over the same Min30 history
(the historical driver reads r72 from `proxy_features.sqlite`, which stores the identical
144-bar-return formula). The open-time vs close-time indexing in `_reset_between` maps to the
same set of r72 observations as the historical close-time indexing.

**Offline evidence (from the frozen stage table):**

| Reset reason | Count |
|---|---|
| `first_symbol_episode` | 761 (one per symbol) |
| `r72_crossed_nonpositive` (r72 ≤ 0) | 21,077 |
| `missing_feature_gap_gt72h` | **0** |
| non-first signal, no reset (continuing episode) | 5,938 |

Cross-checks: **0** rows where `r72_crossed_nonpositive` had `min_r72 > 0`, and **0** rows where
a non-first signal had `min_r72 ≤ 0` but no reset. The historical `MISSING_SPLIT_H` branch never
triggered, so the production's absence of a missing-gap split does **not** change any episode
boundary in this dataset.

## 5. Stage1 gate — verified exact

`app/t100_200_strategy.Stage1Gate.eligible` = `strict365 AND return_24h ≥ 0.15 AND atr7_pct_entry ≥ 4.0`.
V40 `build_candidate_sets_exact_v2` gate `P15_A4_D0` = `strict365 AND pump24 ≥ 15% AND atr ≥ 4.0 AND dd365 unconstrained`.

Applied the production predicate to the frozen stage table using **Stage1** features (carried
forward in `_record_p2` as `stage1_return_24h` / `stage1_atr7_pct`, not the Stage2 row's own
features):

| Check | Value |
|---|---|
| `stage_no == 2` rows | 4,314 |
| eligible (strict365 AND r24≥15% AND atr≥4%) | **146** |
| distinct symbols / episodes | 111 / 146 |

This exactly equals the V40 `build_candidate_sets_exact_v2` P15_A4 result (146) and the frozen
archive `candidates.csv` (146). Candidate identity (symbol, timestamp, episode id) is identical.

> Prior revision's "141" was a mistake: it applied the gate to the Stage2 row's own `r24`/`atr`
> instead of the Stage1 features, which is not what either engine does.

## 6. ATH97/ATR5.7 is a separate strategy, not the T100/225/V40 gate

The historical proxy also emits `proxy_final_candidates.csv` gated by `ATH_DD_PCT=97%` and
`ATR7(30m)/entry≥5.7%`. The V2 study (`report.json` `ath97_hard_gate:false`, `atr57_hard_gate:false`)
deliberately dropped that gate and kept the broad P2 set. The production T100/225 worker applies
**no ATH97 gate** — its Stage1 gate is P15_A4. The V40 146 candidates are the P15_A4 set, which is
broader than the legacy ATH97 set and matches the production gate exactly.

## 7. Candidate differences — none for the V40 target

Since feature extraction, episode reset, and the Stage1 gate are all equivalent, the two engines
produce the **same** 146 Stage2 candidates (P15_A4) over the frozen history. Differences that
**do not** affect the 146:

- `dd365` is recorded in the historical Stage1 (for the V2 dd365-grid study) but not in the
  production Stage1 gate; V40's target is `D0` (dd365 unconstrained), so this is immaterial.
- `MISSING_SPLIT_H` is dead code (0 triggers).
- The `ATH97/ATR5.7` gate belongs to a different strategy lineage and is not in the T100/225 or
  V40 path.

## 8. Migration status vs. database deployment evidence

(Unchanged from §7.8 of `V40_IMPLEMENTATION_GAPS.md`; reproduced here for completeness.)

| Migration | Repository status | Deployment evidence |
|---|---|---|
| `040` | `t100_v40_scanner_migrate_040.py` | applied (`96b2569`) |
| `042`–`044` | catalogued in `t100_v40_schema_owner_migration_cli.py` | **applied via owner migration CLI** (`11114f3`, `46e127b`, `97929cb`, `6441545`) |
| `046` | `t100_v40_scanner_migrate_046.py` | **integrated via PR #158** (`2f1636a`, `2de806c`, `5d4d88f`, `701c20f`) |
| `041` | not catalogued in any runner | **genuinely unreleased** |

The `_UNRELEASED` filename suffix on 041–044 is a naming convention, not deployment status.

## 9. Reproducible offline evidence

Runtime: CPython 3.12.16, stdlib only.

```bash
# (a) Reproduce the 146 V40 candidates from the frozen stage table (read-only):
cd /Users/chrpapas/Downloads/t100_chronological_contract_lots_v39_1
/usr/local/bin/python3.12 - <<'PY'
import sys; sys.path.insert(0, '.')
from pathlib import Path
import stage_reference as sr
from atr_floor_v16 import build_floor_pools
stage = Path('/Volumes/The BOX/trader-backtest/destroyed-secondary-pump-episodes-v2/episode_stage_dataset.csv')
episodes, all_stages, stats = sr.load_exact_v2_stage_dataset(stage)
assert sr.validate_exact_v2_dataset(stats)
csets = sr.build_candidate_sets_exact_v2(episodes)
print(len(build_floor_pools(csets['P15_A0_D0'], floors=(4.,))[4.]))  # 146
PY

# (b) Apply the production Stage1Gate predicate (Stage1 features) to the frozen table:
#     strict365 AND stage1 r24>=15 AND stage1 atr>=4  ->  146 candidates.
```

Input SHA-256: `episode_stage_dataset.csv` =
`94d41f5077324673d79dc367f5b66b41732ebf1c37e4e046c9ae09bc72b795ca`.

## 10. Remaining gaps

1. **Live `t100_p2_signals` is PostgreSQL-only** — no offline cross-check of the live scanner's
   actual emitted rows against the frozen Min30 proxy is possible without a production DB dump.
2. **`proxy_features.sqlite` (4.9 GB)** is the authoritative frozen P2 feature source; the
   production worker recomputes the same features on the fly but no historical re-run of the
   production worker exists to diff row-for-row.
3. **dd365-grid variants** (dd365 ≥ 90/95/97) are reproducible from the frozen table but are not
   part of the T100/225 production gate or the V40 target (D0).
