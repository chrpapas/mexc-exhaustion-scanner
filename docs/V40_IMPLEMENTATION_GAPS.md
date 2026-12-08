# V40 Implementation Gaps — Master Spec vs. Integration Branch

Branch: `integration/t100-v40-live-signal-intake-20261108`
Audited commit: `0c80e1b9f776195464aa2a4af66378f80716ec99`
Reference: `docs/V40_MASTER_SPEC.md`
Generated: 2026-12-03 (updated after relocated-data replay, runtime call-graph trace, and software component inventory)

This document compares the recovered historical V40 strategy against the current branch.
It identifies components that are **complete** (parity-verified), **incomplete**, **missing**,
and **inconsistent**. It is an audit, not a redesign. No production code, Render config,
exchange state, or original research files were modified.

---

## 0. How parity is enforced in the branch

The branch pins the frozen V40 identity in `app/t100_v40_frozen_replay_identity.py`, which:

- Verifies the archive SHA-256 `2918f458…` and exact member set.
- Verifies the frozen metrics row `V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID`
  (`final_equity=14476.81238416`, `multiple=7.238406`, `-54.8664` / `-50.0955` drawdown, etc.).
- Cross-checks the live strategy constants against the frozen spec:
  `MAX_POSITIONS==4`, `VOL_SKIP_THRESHOLD==30.`, `STOP_PCT==75`, `TRAIL_ACTIVATION_PCT==14`, `TRAIL_GAP_PCT==0.5`.
- Always returns `live_authorization=False`, `exchange_posts=0`.

---

## 1. Completed (parity-verified)

| Component | Branch location | Status |
|---|---|---|
| Frozen identity / metric pinning | `app/t100_v40_frozen_replay_identity.py` | ✅ verified against real archive (SHA match) |
| Adverse-first exit policy (SL75/A14/G0.5, `open_worst`) | `app/t100_v40_unreleased_exit_policy.py`; `app/t100_200_strategy.evaluate_completed_bar` | ✅ matches `research_shock.exit_decision` |
| VOL30_SKIP admission policy | `app/t100_v40_admission.admission` | ✅ matches `volatility_v28.decision` + `preentry_v26` |
| 4-slot / ATR4-floor / shock-budget / H4 sizing (250% high) | `app/t100_v40_admission.admission` | ✅ matches `replay_v12` + `ablation_v15` (mode E) + `exit_horizon_v31` |
| Integer contract-lot quantization (V39.1) | `app/t100_v40_admission.lot_quantize_v39` | ✅ matches `contract_lots_v37` + `contract_replay_v39.LotRun` |
| Causal 49-bar feature extraction | `app/t100_v40_admission.causal_49_bar_features` | ✅ matches `preentry_v26.PriorCandles.features` |
| Occupancy audit (146 → 132 gates → 14 rejected) | `scripts/v40_candidate_occupancy_audit.py` | ✅ 12 capacity + 2 duplicate = 14 |
| 146-candidate account-state replay (prescribed fills) | `docs/evidence/issue-14/rebuild_marked_equity_drawdown.py` | ✅ reproduces full-precision equity/DD |
| Read-only Stage2 signal intake adapter | `app/t100_live_v40_stage2_source.py` | ✅ source validation only (`NONAUTHORIZING`) |
| **Original V40 replay, full re-run** | `contract_replay_v40_scale.py` (relocated data) | ✅ **bit-identical to frozen archive** |
| **Independent V6 whole-portfolio replay, full re-run** | `v40_whole_portfolio_replay_v6.py` (relocated data) | ✅ **128/128 exit events, 0 mismatches, parity=True** |
| Offline regression tests | `tests/test_t100_v40_*.py` (95 tests sampled, all pass) | ✅ |

### 1.1 Relocated-data replay confirmation (2026-12-03)

The historical datasets were located under `/Volumes/The BOX/trader-backtest/` (the
`~/trader-backtest-ssd/` path does not exist). Source hashes and anchors were re-verified
against provenance (§1.2), then both replays were re-run **read-only** with output redirected
to `/tmp` (existing outputs untouched):

- **Original V40 replay** (`contract_replay_v40_scale.py --root "…/The BOX/trader-backtest" --initial-capital 2000`):
  reproduced all 12 scenarios and the HYBRID VOL30/S100 metrics are **byte-identical** to the
  frozen archive (`final_equity=14476.81238416`, `multiple=7.238406`, `-54.8664`/`-50.0955`,
  `entered=108`, `closed=105`, `open=3`, `funding=2536`, `gate_rejected=24`,
  `capacity=12`, `duplicate=2`, `partial_exits=23`). V32 4/4 H4 endpoint parity passed.
- **Independent V6 whole-portfolio replay** (`v40_whole_portfolio_replay_v6.py`): for both
  100 and 200 bps, `predicted_events == recorded_events == 128`, `mismatch_counts == {}`,
  `conditional_full_portfolio_event_and_accounting_parity == True`.
  - 100 bps: `final_equity = 14476.81238379376191714815774` (diff `-3.66e-7` vs CSV),
    `high_dd = -54.866372379642…`, `close_dd = -50.095480176613…`, `funding_events = 2536`, `trims = 0`.
  - 200 bps: `final_equity = 9030.375551360707925631612270` (diff `-3.39e-7`),
    `funding_events = 2535`, `trims = 1`.

### 1.2 Source / anchor verification against provenance

| Artifact | Expected (provenance) | Observed | Match |
|---|---|---|---|
| `episode_stage_dataset.csv` | `94d41f50…ca` | `94d41f5077324673d79dc367f5b66b41732ebf1c37e4e046c9ae09bc72b795ca` | ✅ |
| `t100-v40-capital-2000/entries.csv` | `04b47a45…28` | `04b47a459205162503daa554bc30f41cd29e468b6ce165b70091e8a695ad9428` | ✅ |
| `…/gate_decisions.csv` | `793bc812…0f` | `793bc812752fb3c5a6bf4581de92f48e81c7e1f833558962038025afbdcb450f` | ✅ |
| `…/metrics.csv` | `04b31ae7…40` | `04b31ae7cec6d0da8ef1d64f118f3a7dc5d32e97885d552b0823f13ce9530340` | ✅ |
| `…/exits.csv` | `dc63143a…48` | `dc63143add6eef9fb443b8cd3a1cc065fbc80a3296d29ed3789038c5f8055a48` | ✅ |
| `…/fills.csv` | `ee4e7630…82` | `ee4e7630e7abb6f0ca8d8ea7f05b4b43f9571d9054dc416677f23572e20c3f82` | ✅ |
| `mexc-certification-cache-v1.sqlite` | size `81272832` | `81272832` bytes | ✅ |
| `historical-market-data-min30-v1.sqlite` | (candle DB) | `3934007296` bytes | ✅ |

---

## 2. Incomplete (partially implemented)

| Component | Gap |
|---|---|
| Independent certification | `v40_whole_portfolio_replay_v6.py` re-confirms exit + equity parity conditionally, but its `certification` block stays `False` for `full_strategy_decisions_independently_certified`, `venue_execution_certified`, and `live_authorization` — correct, since entries/fill-prices are prescribed. |
| Historical point-in-time contract specs | Only the **CURRENT** `mexc_current_public_contract_specs.json` reference exists (`known_contracts=79`, 10 missing). Historical lots/tiers/maxVol remain unverified. |
| Risk trims | V40 HYBRID 100 bps has **0** trims; 200 bps has **1**. Trim path modeled, not independently certified. |
| L2 / order book / child-order realism | Same-bar/same-price child orders only; no depth, queue, spread, or impact. |
| Funding completeness | Cache warns `WAL_FORMAT_NO_WAL_FILE`; uncheckpointed transactions unrecoverable. |

---

## 3. Missing (not implemented)

| Component | Gap |
|---|---|
| Historical venue execution / liquidation | Not modeled anywhere (`historical_venue_executable_certified=false`). |
| Point-in-time margin tiers / mark-price liquidation | Not available; the 5×/5%/5% margin figures are research proxies only. |
| A genuinely unseen out-of-sample holdout | The strategy is post-selected on 2023–2026; no OOS validation. |

---

## 4. Runtime call-graph verdict on the three flagged discrepancies

Tracing the **actual V40 runtime call graph** (`t100_v40_*` / `t100_live_v40_*`) resolves the
three discrepancies raised earlier. They are **unused legacy constants from a separate
T100_225 / daily-core production lineage**, not V40 parameters.

**V40 runtime sizing path:** `t100_live_v40_stage2_source` (signal intake) →
`t100_v40_unreleased_full_portfolio.project_frozen_v40_multi_slot` →
`t100_v40_admission.admission` → `t100_live_v40_entry_coordinator` (cost_bps ∈ {100,200}).

| Discrepancy | Where it lives | Imported by any V40 module? | Effect on V40 |
|---|---|---|---|
| 225% high gross (`HIGH_NOTIONAL_FRACTION=0.5625`, `notional_fraction`) | `t100_200_strategy.py`, used only by `t100_200_worker.py:994` (T100_225 worker) | ❌ none | **None.** V40 sizes via `admission()` which hardcodes `gross_pct = 250.0` (comment: "V40 spec: low_gross=100%, high_gross=250%"). |
| 25 bps slippage (`SLIPPAGE_BPS=25`, `SLIPPAGE_RATE`) | `t100_200_strategy.py`, used only by `t100_200_worker.py:920,1002` (T100_225 worker) | ❌ none | **None.** V40 admission/coordinator restrict `cost_bps in (100., 200.)`. |
| Legacy strategy identity (`strategy_ids.CURRENT_STRATEGY_ID = "tp5_nostop_…"`) | `strategy_ids.py`, used by `config.py`, `trader_config.py`, `notifier.py`, `research_analytics.py`, `performance.py` (daily-core line) | ❌ none | **None.** V40 signal intake/validation use `STRATEGY_ID` from `t100_200_strategy` (`"t100_225_stage2_p15_a4_sl75_trail14_gap0p5_v3"`). |

**Residual (cosmetic only):** the V40 runtime *does* import the tier **label**
`HIGH_TIER = "HIGH_225"` from `t100_200_strategy` and uses it as the tier validation string in
`t100_live_v40_stage2_source.py:167` (`tier != ("HIGH_225" if atr >= 5.7 else "LOW_100")`).
That label name is numerically misleading — V40 actually sizes the high tier at **250%**, not
225% — but it is a string-comparison label only; it does **not** change V40's numeric sizing
(which is the hardcoded 250% in `admission()`). The `HIGH_225` label is inherited from the
T100_225 lineage and should be read as a tier identifier, not a gross-exposure percentage.

Net conclusion: **V40 is numerically faithful to the frozen spec** (250% high gross, 100/200 bps
slippage, `t100_225_stage2_…` signal contract). The 225%-gross / 25-bps / `tp5_nostop` constants
belong to a different, unrelated production strategy and do not contaminate V40.

---

## 5. Certification posture (unchanged)

All branch artifacts keep `live_authorization = False`, `exchange_posts = 0`, and
`historical_venue_executable_certified = False`. The live signal-intake path
(`t100_live_v40_stage2_source.py` → `t100_v40_live_signal_handoff.py` → one-shot executor) is
read-only/GET/SELECT and guarded by an independent certification permit; it never self-authorizes.

---

## 6. Summary table

| Area | Verdict |
|---|---|
| Strategy identity & frozen metrics | ✅ Complete |
| Exit decision engine | ✅ Complete |
| Admission / sizing / gate (250% / 100-200 bps) | ✅ Complete |
| Contract-lot quantization | ✅ Complete |
| Occupancy & candidate coverage | ✅ Complete |
| Full historical replay (relocated data) | ✅ Complete — bit-identical to frozen |
| Independent V6 portfolio replay | ✅ Complete — 128/128, parity=True |
| Independent certification | ⚠️ Incomplete (all flags `False`, by design) |
| Historical point-in-time lots/tiers | ❌ Missing |
| Venue execution / liquidation | ❌ Missing |
| 225% gross / 25 bps / `tp5_nostop` identity | ✅ Not V40 (unused legacy constants) |
| `HIGH_225` tier label vs 250% sizing | ⚠️ Cosmetic naming only (no numeric effect) |
| Signal-generation lineage (V2 vs T100/225) | ✅ Same `app.signals` engine, both native Min30, identical 146 candidates — see `V40_SIGNAL_PARITY_AUDIT.md` |

---

## 7. Software component inventory (read-only audit)

This section inventories the V40 live-trading software against the ten requested component
categories. For each component: source files, key symbols, tests, migrations, current status,
and the evidence literal backing that status.

### 7.0 Global production blocker

`app/t100_live_guards.py:20` defines `LIVE_ADAPTER_STATUS = "NOT_IMPLEMENTED"`. Every authorizing
path (`t100_live_authorization.py`, `t100_live_mutation_permit.py`, `t100_live_preflight.py`,
`t100_live_pilot_readiness.py`, `t100_live_v40_dispatch_executor.py`) checks this flag before any
POST or mutation. No module in this branch can place a live order until an independent review
flips it to `CERTIFIED`. This is the single unifying status of record.

**Naming corrections:** two files the audit request named with a `live` infix do not exist; the
actual files are `app/t100_v40_native_close_release_handoff.py` and
`app/t100_v40_native_close_mismatch_recovery.py`.

**Legend:** `✅ IMPLEMENTED+TESTED` · `🧪 IMPLEMENTED (read-only / get-only)` · `🔒 IMPLEMENTED_UNRELEASED`
(mutation gated behind `NOT_IMPLEMENTED`) · `📐 STUB / REFERENCE-ONLY`.

### 7.1 Managed-position checkpoint persistence

| File | Key symbols | Status | Evidence |
|---|---|---|---|
| `t100_live_v40_protected_commit.py` | `ProtectedCommitHalted`, `PostgresProtectedV40Commit` (`ACK_INTENT_SQL`, `INSERT_FILL_SQL`, `INSERT_CHECKPOINT_SQL`, `INSERT_REVISION_SQL`, `SLOT_ACK_SQL`, `SLOT_PROTECTED_SQL`) | 🔒 | "Unwired V40 protected-fill persistence: ONE DB transaction, NO MEXC POST"; "UNDEPLOYED DB ADAPTER"; "Migration 031 is unapplied" |
| `t100_live_checkpoint_coordinator.py` | `CheckpointPersistenceCoordinator`, `CheckpointWriter` (Protocol) | 🧪 | "No exchange mutations"; "unusable for live persistence until that separate gate is resolved" |
| `t100_live_checkpoint_journal.py` | `build_initial_checkpoint`, `build_verified_stop_checkpoint`, `build_verified_bar_checkpoint`, `build_lifecycle_checkpoint`, `validate_checkpoint_transition`, `PostgresCheckpointJournal`; states `ENTRY_PROTECTED/STOP_VERIFIED/BAR_OBSERVED/REVIEW_LATCHED/CLOSING_LATCHED/CLOSE_VERIFIED` | ✅ | pure validation + PG adapter; "never authorizes order/stop mutations" |
| `t100_live_v40_protected_finalization.py` | `prepare_protected_entries`, `PreparedProtectedBatch` | 🧪 | "Does not write a database, send MEXC calls"; "NOT a persisted ACK" |
| `t100_live_durable_recovery.py` | `recover_nonflat`, `DurableRestartRecoveryGate`, `RecoveryLedger/RecoveryExchange` (Protocols) | ✅ | "Pure/offline policy. No database writes, no exchange mutations" |
| `t100_live_v40_post_commit_restart_audit.py` | `V40PostCommitRestartAuditor`, `_recovered_identity` | 🧪 | "OFF-by-default, unregistered read-only verification stage" |

Tests: `test_t100_live_v40_protected_commit.py` (fake-DB; "NOT real PostgreSQL transaction/crash
certification"), `test_t100_live_checkpoint_coordinator.py`, `test_t100_live_checkpoint_journal.py`
(`BuilderTests`/`TransitionValidationTests`/`PersistenceTests`), `test_t100_live_v40_protected_finalization.py`,
`test_t100_live_durable_recovery.py` (~50 tests + gate tests), `test_t100_live_v40_post_commit_restart_audit.py`.
Migrations: `029_t100_live_durable_state.sql`, `031_t100_live_v40_four_slot_reservations.sql`,
`032_t100_live_v40_dispatch_claims.sql` (031/032 unapplied). Draft SQL: `sql/t100_live_position_checkpoints_draft.sql`.

### 7.2 Restart recovery

| File | Key symbols | Status | Evidence |
|---|---|---|---|
| `t100_live_v40_trailing_restart.py` | `reconstruct_v40_trailing_after_restart`, `V40TrailingRestartView` | 🧪 | "Read-only… does NOT write to PostgreSQL"; "No state mutations, stop POST, live permit" |
| `t100_live_v40_native_stop_recovery.py` | `V40NativeStopRecoveryAuditor`, `StrictLedgerReader/StrictVenueReader/StrictCompletenessReader/FinishedStopReader` (Protocols) | 🧪 | "read-only native-stop amendment recovery, no POST or DB writes" |
| `t100_live_shared_restart_recovery.py` | `verify_shared_restart_protected_entry`, `SharedRestartProof` | 🧪 | "CANNOT prove that a DB transaction actually happened" |
| `t100_live_v40_stop_completion_handoff.py` | `V40NativeStopCompletionHandoff`, `_strict_bookend_fingerprint` | 🔒 | "deliberately unregistered and OFF-by-default mutation-capable component"; reachable only after a certified transport permit (unavailable) |
| `t100_v40_native_close_release_handoff.py` | `V40NativeCloseReleaseHandoff` | 🔒 | "UNRELEASED. No worker, credentials, exchange POST…" |

Tests: `test_t100_live_v40_trailing_restart.py`, `test_t100_live_v40_native_stop_recovery.py`,
`test_t100_live_shared_restart_recovery.py`, `test_t100_live_v40_stop_completion_handoff.py`,
`test_t100_v40_native_close_release_handoff.py`. Migrations: reuse 029/031/032.

### 7.3 WebSocket connectivity and reconnection

| File | Key symbols | Status | Evidence |
|---|---|---|---|
| `t100_v40_public_depth_ws_validator.py` | `diagnose_futures_ws_depth`, `V40ReadOnlyDepthBook`, `_book_crossed` | 🧪 | "Experimental, non-authorizing MEXC FUTURES WebSocket depth validator"; "live trading path MUST NOT consume this book" |
| `t100_v40_render_private_ws_get_only.py` | `observe_v40_private_ws_get_only`, `assess_ws_rest_preflight` | 🧪 | "One-cycle… GET-only"; "Never submits, cancels, or modifies orders" |
| `t100_v40_render_ws_supervisor.py` | `run_with_optional_ws_preflight` | 🧪 | "Non-authorizing one-shot companion probes" |
| `t100_v40_render_ws_get_only_diagnostic.py` | `observe_ws_once`, `require_ws_readonly_scope` | 🧪 | "read-only diagnostic"; "REST transport has only a restricted signed GET" |
| `t100_v40_public_depth_pb_decoder.py` | `decode_mexc_futures_depth_protobuf`, `make_mexc_pb_depth_test_frame` | ✅ (pure) | "Only the official MEXC futures Protobuf DEPTH wire fields, read-only" |
| `t100_v40_depth_ws_monitor.py` | `monitor_depth_events`, `DepthWsMonitorConfig`, `DepthWsMonitorEvent`, `_subscribe_and_seed`, `_catch_up_commits` | ✅ (NEW) | continuous read-only monitor: capped-backoff reconnect, heartbeat staleness, subscription restoration, REST `/depth_commits` catch-up; never authorizes a trade |

Tests: `test_t100_v40_public_depth_ws_validator.py` (also exercises `pb_decoder`),
`test_t100_v40_render_private_ws_get_only.py`, `test_t100_v40_render_ws_supervisor.py`,
`test_t100_v40_render_ws_get_only_diagnostic.py`, and the new `test_t100_v40_depth_ws_monitor.py`
(reconnect, heartbeat timeout, subscription restoration, REST reconciliation, budget exhaustion).
Migrations: none. The new monitor supersedes the prior "no reconnection logic" gap: reconnect,
heartbeat, subscription-restore, and REST-reconcile are now implemented and offline-tested.

### 7.4 Position and order reconciliation

| File | Key symbols | Status | Evidence |
|---|---|---|---|
| `t100_live_v40_post_dispatch_reconcile.py` | `reconcile_and_commit_protected_v40`, `ClaimedProtectedCommit` (Protocol) | 🧪 | "NEVER submits an entry, resubmits a missing order"; "RECONCILIATION ONLY" |
| `t100_live_entry_reconciliation.py` | `ProtectedEntryReconciliation`, `ProtectedEntryReconciliationPipeline` | 🧪 | "DOES NOT submit an entry order"; "no order POST is ever retried" |
| `t100_v40_native_close_mismatch_recovery.py` | `V40NativeCloseMismatchRecovery`, `V40NativeCloseMismatchEvidence` | 🧪 | "GET-only positive native exit recovery"; "never… automatic slot release" |
| `t100_live_v40_dispatch_executor.py` | `dispatch_one_staged_v40`, `_preclaim_validate`, `DispatchClaimWriter/ShortEntryTransport` (Protocols) | 🔒 | "Not wired into a running service. LIVE_ADAPTER_STATUS=NOT_IMPLEMENTED blocks the certified transport permit"; "Claim is irreversible" |
| `t100_v40_forward_close_finalizer.py` | `V40ForwardCloseFinalizer` | 🧪 | "exact native-close financial finalizer"; "does not authorize any OPEN order" |

Tests: `test_t100_live_v40_post_dispatch_reconcile.py`, `test_t100_live_entry_reconciliation.py`,
`test_t100_v40_native_close_mismatch_recovery.py`, `test_t100_live_v40_dispatch_executor.py`,
`test_t100_v40_forward_close_finalizer.py`. Migrations: `032` (dispatch claims).

### 7.5 Partial-fill and duplicate-event handling

| File | Key symbols | Status | Evidence |
|---|---|---|---|
| `t100_live_four_slot_dispatch_claims.py` | `PostgresFourSlotDispatchClaims`, `FourSlotDispatchClaim` | 🧪 | "Irreversible, SQL-only dispatch-claim fence. No exchange transport"; "Migration 032… not approved/applied" |
| `t100_live_four_slot_reservations.py` | `PostgresFourSlotReservations` (`ACCOUNT_LOCK_SQL`, `LEASE_SQL`, `RESERVATIONS_SQL`, `CHECKPOINT_IDS_SQL`) | 🧪 | "RESERVATION ONLY. Does not authorize orders"; "No live connector calls this yet" |
| `t100_live_v40_entry_coordinator.py` | `V40OneShotCoordinator`, `prepare_candidate`, `verify_fresh_exact_depth`, `select_frozen_portfolio_pinned_candidate`, `verified_exact_portfolio_post_context` | 🔒 | "NOT registered as a Render worker"; "shipped adapter remains NOT_IMPLEMENTED" |
| `t100_v40_nonflat_exit_frame_reader.py` | `V40RealNonflatExitFrameReader` | 🧪 | "GET-only"; "A candle touch is only an exit *candidate*" |

Tests: `test_t100_live_four_slot_reservations.py`, `test_t100_live_v40_dispatch_executor.py`,
`test_t100_live_v40_entry_coordinator.py`, `test_t100_live_v40_post_dispatch_reconcile.py`
(`dispatch_claims` covered indirectly by executor/assembly/postgres tests). Migrations: `031`, `032`.
Duplicate-event protection = irreversible claim + advisory-lock design.

### 7.6 Incident recovery

| File | Key symbols | Status | Evidence |
|---|---|---|---|
| `t100_v40_eul789_recovery.py` | `recover_once`, `run_recovery_worker`, `reconstruct_historical_witness` | 🧪 | "immutable claim + signed GET, SQL-only commit"; "startup mode does not run live workers" |
| `t100_v40_eul789_exit_monitor.py` | `observe`, `run_monitor`, `policy_replay`, `prepare_operator_checkpoint_candidate` | 🧪 | "Read-only SQL pools and signed GET-only transport" |
| `t100_v40_guardian_recovery_003.py` … `_010.py` | `select_Nth_reviewed_scope`, `V40GuardianRecoveryNNNHalted` | 🧪 | "NOT an incident-latch bypass"; "No deletion, unsafe retry, order post or guard bypass" |
| `t100_v40_emergency_close.py` | `V40EmergencyCloseAdapter`, `attest_missing_native_stop_close`, `close_once_after_durable_claim` | 🧪 | "exact-position, STOP-MISSING emergency short close"; "timeout/HTTP rejection/restart is RECONCILE ONLY" |
| `t100_v40_emergency_close_claims.py` | `V40PostgresEmergencyCloseClaims`, `verify_runtime_first_canary_close_claim_schema` | 🧪 | "immutable emergency-close claim before ONE exchange POST. Requires migration 040" |
| `t100_v40_emergency_completion.py` | `PostgresV40EmergencyCompletion` | 🧪 | "Reconcile-only… NEVER place MEXC orders" |
| `t100_v40_emergency_runner.py` | `run_v40_emergency_close_once`, `run_emergency_watch` | 🧪 | "opt-in CLOSE-ONLY runtime"; "cannot open shorts"; "never retries exchange POST" |
| `t100_v40_incident_recovery_evidence.py` | `canonical_evidence`, `persist_incident_evidence` | 🧪 | "Immutable EUL incident archive. Does not enroll a managed position" |
| `t100_v40_incident_756_forensic_readonly.py` | `audit_tag756_ledger_readonly`, `run_tag756_forensic_once_from_env` | 🧪 | "Incident-specific read-only forensics"; "does not reset a latch… post to MEXC" |

Tests: `test_t100_v40_eul789_recovery.py`, `test_t100_v40_eul789_exit_monitor.py`,
`test_t100_v40_guardian_recovery_{003..010}.py`, `test_t100_v40_emergency_close.py`,
`test_t100_v40_emergency_close_claims.py`, `test_t100_v40_emergency_completion.py`,
`test_t100_v40_emergency_runner.py`, `test_t100_v40_incident_recovery_evidence.py`,
`test_t100_v40_incident_756_forensic_readonly.py`, `test_t100_v40_tag756_*.py`, `test_t100_v40_emergency_postflight.py`.
Migrations: `040_v40_emergency_close_once_claim.sql` (`app/v40_emergency_040.sql`),
`046_v40_incident_recovery_evidence.sql` (`app/v40_incident_046.sql`) — both with immutability triggers.

### 7.7 Discord notifications

| File | Key symbols | Status | Evidence |
|---|---|---|---|
| `t100_v40_discord_events.py` | `stage2_notice`, `trader_notice`, `verified_emergency_close_notice`, `simulated_trade_notice`, `connection_failure_notice`, `connection_recovery_notice`, `send_v40_notice` | ✅ | "separate from trading authorization"; "A missing webhook does not change order decisions" |
| `notifier.py` | `DiscordNotifier` | ✅ | legacy scanner notifier (httpx Discord) |
| `trader_notifier.py` | `TraderNotifier` | ✅ | logs suppressed to WARNING to avoid leaking webhook bearer tokens |

Tests: `test_t100_v40_discord_events.py`, `test_notifier.py`, `test_trader_notifier.py`,
`test_discord_webhook_fallback_v1378.py`. Migrations: none. HTTP-out only; no trading coupling.

New in this pass: `simulated_trade_notice` (paper entry/exit, `info` severity, "SIMULATED ONLY"),
`connection_failure_notice` (`warning`) and `connection_recovery_notice` (`info`) complete the
signal / simulated-entry / simulated-exit / error / connection-failure / recovery matrix of task 6.

### 7.8 Database migrations

`migrations/` (52 files). V40-relevant subset:

| Migration | Creates | Repo status | Deployment evidence |
|---|---|---|---|
| `029_t100_live_durable_state.sql` | durable checkpoints/revisions | runner `t100_live_db_migration.py` | applied |
| `030_t100_live_executor_lease.sql` | executor lease / leader fencing | runner `t100_live_db_migration.py` | applied |
| `031_t100_live_v40_four_slot_reservations.sql` | slot reservations | CREATE-ONLY | not applied (not in 042–044 CLI) |
| `032_t100_live_v40_dispatch_claims.sql` | dispatch claims | CREATE-ONLY | not approved/applied |
| `040_v40_emergency_close_once_claim.sql` | emergency close claims | `t100_v40_scanner_migrate_040.py` | applied (commit `96b2569`) |
| `045_v40_exit_candle_reader_grants.sql` | exit candle reader grants | grants | — |
| `046_v40_incident_recovery_evidence.sql` | incident evidence archive | `t100_v40_scanner_migrate_046.py` | **integrated via PR #158** (`2f1636a`, `2de806c`, `5d4d88f`, `701c20f`) |
| `041_v40_trade_event_outbox_UNRELEASED.sql` | trade event outbox | not catalogued in any runner | **genuinely unreleased** |
| `042_v40_exit_bar_cursor_UNRELEASED.sql` | exit bar cursor | catalogued in `t100_v40_schema_owner_migration_cli.py` | **applied via owner migration CLI** (`11114f3`, `46e127b`, `97929cb`, `6441545`) |
| `043_v40_immutable_bar_observed_UNRELEASED.sql` | immutable bar observed | catalogued in owner migration CLI | **applied via owner migration CLI** |
| `044_v40_immutable_entry_contract_specs_UNRELEASED.sql` | immutable entry contract specs | catalogued in owner migration CLI | **applied via owner migration CLI** |

> **Repository status vs. deployment evidence.** The `_UNRELEASED` suffix on filenames 041–044 is
> a naming convention, not deployment status. The owner migration CLI
> (`t100_v40_schema_owner_migration_cli.py`, docstring "Explicit operator-run, fail-closed V40
> migrations 042–044") catalogues exactly 042–044, and git history records those three as applied
> through the owner migration CLI. Migration 046 was integrated through PR #158. Only `041`
> (trade event outbox) is genuinely unreleased. This supersedes any earlier "UNRELEASED" label
> read from the filename alone.

Migration runners: `t100_v40_scanner_migrate_040.py`, `t100_v40_scanner_migrate_046.py`,
`t100_v40_claim_journal_migration.py` (031/032 "NOT executed at import"),
`t100_v40_schema_owner_migration_cli.py` ("NEVER imported by a Render worker"),
`t100_live_db_migration.py` ("Never runs from a worker; creates only 027-030"). Embedded SQL:
`app/v40_emergency_040.sql`, `app/v40_incident_046.sql`. Draft SQL under `sql/`.
Tests: `test_t100_v40_scanner_migrate_040/046.py`, `test_t100_v40_claim_journal_migration.py`,
`test_t100_v40_schema_owner_migration_cli.py`, `test_t100_v40_schema_owner_migration_postgres_e2e.py`,
`test_t100_v40_schema_migrations_ephemeral.py`, `test_t100_v40_schema_owner_role_postgres_ephemeral.py`,
`test_t100_live_db_migration.py`, `test_t100_live_durable_migration.py`.

### 7.9 Runtime integration

| File | Key symbols | Status | Evidence |
|---|---|---|---|
| `t100_v40_render_connected_portfolio_worker.py` | `observe_connected_portfolio_once`, `V40NoPostMexcClient`, `run_connected_monitor` | 🧪 | "CONNECTIVITY mode is NOT live authorization"; "signer physically incapable of POST" |
| `t100_v40_render_supervised_pilot_worker.py` | `supervise_real_v40_cycle`, `run_supervised_signal_monitor` | 🧪 | "**NOT** a live execution adapter"; "Candidate remains NONAUTHORIZING" |
| `t100_v40_render_real_canary_worker.py` | `run_real_first_canary_cycle`, `run_live_worker` | 🔒 | "Opt-in only… RELEASE_REVIEW deliberately unapproved"; gates on `LIVE_ADAPTER_STATUS!="V40_CANARY_RESTRICTED"` |
| `t100_v40_render_four_slot_portfolio_worker.py` | `run_portfolio_cycle`, `run_portfolio_monitor`, `UNRESOLVED_DEPENDENCIES`, `CURRENT_STOP_PREFLIGHT` | 🔒 | "NOT a complete integration"; "No `LiveMutationPermit` is issued here" |
| `worker.py` | `ScannerWorker` | ✅ | original paper scanner worker (deployed) |
| `t100_200_worker.py` | `T100Worker` | ✅ | T100-200 production worker (deployed) |
| `t100_live_v40_entry_coordinator.py` | `V40OneShotCoordinator` | 🔒 | "NOT registered as a Render worker"; adapter "NOT_IMPLEMENTED" |
| `t100_v40_live_signal_handoff.py` | `validate_monitored_first_position`, `run_monitored_real_signal_once` | 🔒 | "Not deployed, not an exchange transport" |
| `t100_v40_render_signal_intake.py` | (probe) | 🧪 | "Real V40 Stage2 + subaccount integration probe, strictly NO ORDERS" |
| `t100_v40_render_stage2_scanner.py` | (candidate) | 📐 | "engineering candidate, NOT deployed" |

The four-slot portfolio worker makes the frozen candidate decision (VOL30 gate, candidate
witness, `prepare_candidate` → `plan_four_slot_v40` → `admission`, lot, existing risk limits,
CROSS plan, signal graph) with 0–3 occupied slots and stops at the supervisor's
`ENTRY_PERMIT_UNAVAILABLE` gate. The candidate witness accepts a snapshot-coordinator-verified
FLAT account (first entry) or 1–3 protected slots. Worker, supervisor and one-shot coordinator
select the next candidate with the same `frozen_eligible_queue` over typed `V40FrozenRejection`
records; the coordinator re-derives every earlier admission REJECT from fresh evidence before
entering a later candidate. The exact-lot CROSS plan is evaluated at the configured leverage
(the account's short-CROSS setting must equal it), and an unchanged frozen lot above the order,
portfolio, leverage-capacity or modeled-SL75 daily-loss limits halts precisely
(`V40_PORTFOLIO_WORKER_FROZEN_LOT_EXCEEDS_RISK_LIMIT_HALT`); it is never resized. An injected
stop preflight must be bound to the graph's own ledger pool, signer and public client.
Account binding: besides the scope pin and the signed key-info `accessKey`, the witness reads
the signed Spot V3 `GET /api/v3/uid` at the start and end of every capture and requires it to
match the operator pin `T100_V40_ACCOUNT_UID_SHA256`; `account_identity_verified` is True only for
cycles where that held (`app/t100_v40_account_uid_binding.py`). Enrolling the correct dedicated
sub-account UID is an operator step. Unresolved dependencies, each failing closed:
native-stop amendment certification (`LIVE_NATIVE_STOP_AMENDMENT_STATUS` stays uncertified, so
stop tightening is unreachable); child-order splitting (the live path places one order, so a
frozen lot above the contract's current maxVol halts with
`V40_CONTRACT_LOT_CANNOT_EXECUTE_MODELED_SIZE`: 12 of 108 HYBRID entries at capital 2000); and
the live mutation permit. Archived-decision parity runs only where the local-only pinned
evidence is present: `test_t100_v40_render_four_slot_portfolio_worker_historical_parity.py`
(REFERENCE) and `test_t100_v40_render_four_slot_portfolio_worker_hybrid_parity.py` (target
HYBRID: integer lots, reconstructed occupancy, entry quota, all 14 capacity/duplicate
rejections — the 2 archived duplicates occurred with four slots full and are labelled
`FOUR_SLOTS_OCCUPIED`, because the supervisor checks capacity first; marked exposure bounded
only; exits/funding/trims evidence counts only).

**Integrated application (`app/t100_v40_portfolio_application.py`).** One fenced cycle composes
the account guard (signed UID binding), management of logical positions (migration 048;
`app/t100_v40_logical_position*.py`: one logical position and one trailing state per symbol over
child orders with per-child attached stops, aggregate-coverage checks, delayed forced exits,
restart recovery), funding/equity accounting, the frozen risk-trim decision and the frozen entry
decision, executing only with a typed portfolio permit (none exists while the release statuses are
uncertified). Tested through successive cycles on real PostgreSQL with the isolated HTTP venue.
Runbook, setup order, release workflow and remaining blockers:
`deploy/README.v40-portfolio-application.md`.

Tests: `test_t100_v40_render_connected_portfolio_worker.py`,
`test_t100_v40_portfolio_application.py`, `test_t100_v40_logical_position_execution.py`,
`test_t100_v40_logical_position.py`, `test_t100_v40_isolated_venue.py`,
`test_t100_v40_render_four_slot_portfolio_worker.py`,
`test_t100_v40_four_slot_worker_integration_closure.py`,
`test_t100_v40_render_four_slot_portfolio_worker_hybrid_parity.py`,
`test_t100_v40_render_supervised_pilot_worker.py`, `test_t100_v40_render_real_canary_worker.py`,
`test_t100_v40_live_signal_handoff.py`, `test_t100_v40_render_signal_intake.py`,
`test_t100_v40_render_stage2_scanner.py`, `test_t100_live_v40_entry_coordinator.py`,
`test_worker_v125.py`, `test_worker_v137.py`, `test_t100_200_strategy.py`.

### 7.10 Offline lifecycle and integration tests

Scale: **158** `tests/test_t100_v40_*.py` + **35** `tests/test_t100_live_v40_*.py` + 183 shared
`test_t100_live_*.py`. Key families:

- **PostgreSQL ephemeral integration** — `test_t100_live_v40_postgres_integration.py`,
  `test_t100_live_shared_postgres_integration.py`, `test_t100_v40_close_artifact_postgres_ephemeral.py`,
  `test_t100_v40_schema_migrations_ephemeral.py`, `test_t100_v40_tag756_abort_ephemeral_postgres.py`,
  `test_t100_v40_schema_owner_migration_postgres_e2e.py`, `test_t100_owned_emergency_close_postgres_integration.py`,
  `test_t100_render_shadow_postgres_integration.py`.
- **Four-slot simulated lifecycle** — `test_t100_live_four_slot_simulated_lifecycle.py`,
  `test_t100_live_four_slot_restart_strict_contract.py`, `test_t100_live_shared_four_slot_planner.py`,
  `test_t100_live_shared_reservation_attempt.py`.
- **Coordinator/executor wiring** — `test_t100_v40_executor_assembly.py`,
  `test_t100_v40_concrete_portfolio_factory.py`, `test_t100_v40_full_portfolio_runtime.py`,
  `test_t100_v40_live_portfolio_supervisor.py`, `test_t100_v40_four_slot_guardian_policy.py`,
  `test_t100_v40_four_slot_release_policy.py`.
- **Guardian lifecycle** — `test_t100_v40_canary_durable_guardian.py`, `test_t100_v40_guardian_post_gate.py`,
  `test_t100_v40_guardian_get_failure_codes.py`, `test_t100_v40_guardian_four_slot_live_wiring.py`,
  `test_t100_v40_guardian_reviewed_generation.py`, plus `transient_*`/`bounded_*` retry suites.
- **Exit/finalization** — `test_t100_v40_forward_close_port_binding.py`,
  `test_t100_v40_portfolio_native_stop_transport.py`, `test_t100_v40_portfolio_order_transport.py`,
  `test_t100_v40_atomic_unchanged_bar_commit_port.py`, `test_t100_v40_supervisor_native_exit_settlement.py`.
- **Read-only / GET-only probes** — `test_t100_v40_pilot_get_only.py`,
  `test_t100_v40_mac_restart_get_only.py`, `test_t100_v40_watchdog_flat_get_only_preflight.py`,
  `test_t100_v40_render_four_slot_readonly_worker.py`, `test_t100_v40_render_journal_readonly.py`.
- **Pure-strategy (no I/O)** — `test_t100_v40_admission.py`, `test_t100_v40_unreleased_exit_policy.py`,
  `test_t100_v40_unreleased_full_portfolio.py`, `test_t100_v40_unreleased_native_stop_cycle.py`,
  `test_t100_v40_unreleased_sequential_cross_risk.py`, `test_t100_v40_unreleased_sequential_lot_margin.py`,
  `test_t100_v40_independent_exit_quantity_model.py`, and the full `t100_v40_unreleased_*.py` family.
- **Immutable bar / cursor** — `test_t100_v40_immutable_bar_checkpoint.py`,
  `test_t100_v40_armed_unchanged_bar_revision.py`, `test_t100_v40_unreleased_bar_cursor.py`.
- **Production first-trade gating** — `test_t100_v40_production_first_trade_waiver.py`,
  `test_t100_v40_first_canary_parity_evidence.py`, `test_t100_v40_first_signal_execution.py`,
  `test_t100_v40_supervised_canary_permit.py`.
- **Audit/parity scripts** — `test_t100_v40_original_module_manifest_audit.py`,
  `test_t100_v40_146_candidate_account_state_replay.py`, `test_t100_v40_candidate_occupancy_audit.py`,
  `test_t100_v40_pinned_stage_candidate_regeneration.py`, `test_t100_v40_replay_cashflow_audit.py`,
  `test_t100_v40_lot_capacity_audit.py`, `test_t100_v40_historical_stage2_audit_cli.py`.

---

## 8. Pure strategy vs. integrated software behavior

**PURE STRATEGY CALCULATIONS** (deterministic, no I/O, fully offline-tested):
`t100_v40_admission.py`, `t100_v40_unreleased_exit_policy.py`, `t100_live_durable_recovery.py`
(policy layer), `t100_live_checkpoint_journal.py` (validation builders),
`t100_v40_public_depth_pb_decoder.py`, and the entire `t100_v40_unreleased_*.py` family
(strategy math marked UNRELEASED, not wired to any I/O path).

**INTEGRATED SOFTWARE BEHAVIOR** (PostgreSQL/MEXC/WS I/O, state persistence, or orchestration),
with three release tiers:

1. **IMPLEMENTED+TESTED, read-only/deployed** — `worker.py`, `t100_200_worker.py`, render read-only
   workers, all `*_readonly`/`*_get_only`/forensic observers, `eul789_exit_monitor`,
   `incident_756_forensic_readonly`.
2. **IMPLEMENTED_UNRELEASED** (non-authorizing; mutation gated behind `NOT_IMPLEMENTED`) —
   `t100_live_v40_protected_commit.py`, `t100_live_v40_dispatch_executor.py`,
   `t100_live_v40_entry_coordinator.py`, `t100_v40_native_close_release_handoff.py`,
   `t100_live_v40_stop_completion_handoff.py`, `t100_v40_live_signal_handoff.py`,
   `t100_v40_render_real_canary_worker.py`.
3. **STUB / REFERENCE-ONLY** — the pure `t100_v40_unreleased_*.py` companion modules (strategy math
   marked UNRELEASED, not wired to any I/O path) and `t100_v40_render_stage2_scanner.py`
   ("NOT deployed"). Note: the `_UNRELEASED` suffix on migration *filenames* `041–044` is a naming
   convention, not deployment status — see §7.8: `042–044` were applied through the owner migration
   CLI and `046` via PR #158; only migration `041` (trade event outbox) is genuinely unreleased.

The unifying evidence literal is `LIVE_ADAPTER_STATUS = "NOT_IMPLEMENTED"` (`app/t100_live_guards.py:20`),
checked by every authorizing path before any POST or write. No module can place a live order
without an independent review flipping it to `CERTIFIED`.

---

## 9. Historical simulation vs. paper execution vs. real exchange

Three distinct execution semantics coexist in this codebase and must not be conflated:

| Dimension | Historical replay (V39.1/V40) | Paper execution (this pass) | Real exchange (gated) |
|---|---|---|---|
| Driver | `contract_replay_v40_scale.py` / `rebuild_marked_equity_drawdown.py` | `t100_v40_simulated_position.py` (pure) + `t100_live_four_slot_simulated_lifecycle` tests | `t100_live_v40_entry_coordinator.py` etc. |
| Data source | frozen Min30 SQLite + stage CSV | injected bars / mocked venue | live PostgreSQL + signed MEXC GET |
| Exit rule | `exit_decision` (open_worst, adverse-first) | `evaluate_completed_bar` + open_worst re-applied in `SimulatedShortPosition.process_bar` | `t100_v40_unreleased_exit_policy.propose_next_completed_bar` (native stop) |
| Lot rounding | integer contract-step units (`contract_replay_v39.LotRun`) | `lot_quantize_v39` (`open_simulated_short`) | `t100_v40_at_entry_contract_specs` + signed readback |
| Fill model | 5% prior-turnover quota, partial/delayed | 5% quota, partial/delayed (same rule) | venue fills from signed GET, no assumption |
| Order submission | none (read-only) | none (read-only) | blocked (`LIVE_ADAPTER_STATUS=NOT_IMPLEMENTED`) |
| Certification | `historical_venue_executable_certified=False` | never claimed | `live_authorization=False` |

Remaining, documented differences:

1. **Historical replay is not an execution proof.** It re-derives the frozen 146-candidate
   portfolio under a 5%-of-prior-turnover *proxy* for depth; it does not certify venue depth,
   lot/tier history, or liquidation.
2. **Paper execution reuses the frozen policy but on synthetic/mocked inputs.** `SimulatedShortPosition`
   demonstrates the frozen SL75/A14/G0.5 rule, open_worst gap fill, integer-lot quantization, and
   partial/delayed cover deterministically — it is *not* an exchange fill and not a live path.
3. **Real exchange execution remains disabled.** All authorizing modules are gated behind
   `LIVE_ADAPTER_STATUS=NOT_IMPLEMENTED` and require an independently issued certified transport
   permit; nothing in this pass changes that.

### 9.1 Component status — implemented modules vs. integrated runtime vs. verified behavior

| Component | Implemented module | Integrated runtime | Verified behavior |
|---|---|---|---|
| Continuous WS monitor (`monitor_depth_events`) | ✅ `t100_v40_depth_ws_monitor.py` | ✅ `t100_v40_depth_monitor_worker.py` + `V40PaperRuntime.run_monitor` | ✅ offline integration test (reconnect, failure→recovery notice delivery) |
| Simulated position lifecycle (`SimulatedShortPosition`) | ✅ `t100_v40_simulated_position.py` | ✅ `V40PaperRuntime` (four-slot portfolio, admission, persistence, Discord) | ✅ e2e test (entry/SL75/trail/partial/delayed/close/slot-release) |
| Unified paper runtime | ✅ `t100_v40_paper_runtime.py` | ✅ single entry point `python -m app.t100_v40_paper_runtime` | ✅ e2e test (4 slots, 5th reject, duplicate, restart reconstruction) |
| Checkpoint persistence + restart (`recover_nonflat`, `protected_commit`) | ✅ existing | ✅ via `test_t100_live_four_slot_simulated_lifecycle.py` + `JsonFileCheckpointStore` | ✅ offline; ❌ disposable-Postgres restart (CI-only) |
| Discord notices (builders + delivery) | ✅ `t100_v40_discord_events.py` | ✅ `V40PaperRuntime` emits entry/exit notices; monitor worker emits connection notices | ✅ builders + delivered-notice + e2e notice tests |
| PostgreSQL integration (`RealPostgres*`) | ✅ tests exist | ❌ not run locally (no Postgres) | ⏳ GitHub CI only — `t100-v40-postgres-isolated.yml` (isolated `postgres:16`, never production) |

The unified `V40PaperRuntime` (added in the follow-up commit) connects the Stage2 signal
source → `admission` → `SimulatedShortPosition` → four-slot portfolio state → persistent
checkpoint (survives restart) → Discord notices, and runs the continuous depth monitor from the
same entry point. Entry point: `python -m app.t100_v40_paper_runtime --checkpoint FILE --scenario FILE`.

### 9.2 Frozen-accounting corrections (defects resolved, not simplifications)

Three prior deviations from the authoritative V39.1/`replay_v12` implementation were corrected
(commit `43430d5` follow-up), each with numerical regression tests:

1. **Shared turnover quota** — `BarQuota` reproduces the frozen single 5%-of-prior-turnover quota
   per (symbol, bar), shared across entry / normal exit / delayed exit / risk trim; `fill_close`
   reproduces the V39.1 full-close unit shortcut, sub-cent rounding recovery, and the
   sub-minimum-residual (dust) invariant.
2. **Funding** — now `marked_notional = contracts·step·size·mark` on the prior-mark, with
   `entry_ts < settle_ts` eligibility (a position entered at/after the settle bar is not funded).
3. **Risk trim** — now computed from prior-close equity/gross and filled through the shared quota
   via `fill_close` (integer-lot + residual constraints), matching `replay_v12.risk_open`.

Regression tests: `tests/test_t100_v40_paper_runtime_accounting.py` (shared-quota decrement,
partial fill, mark-basis funding, settlement eligibility, quota-capped trim, dust deferral) and
`tests/test_t100_v40_paper_runtime_continuous.py` (late-signal dedup, same-timestamp multi-signal,
duplicate funding, monitor-during-catch-up, restart catch-up).

**Honest limitation:** restart recovery against a disposable PostgreSQL cannot be verified in this
environment (no local Postgres/Docker); the 40 `RealPostgres*` tests are CI-only by design and the
`t100-v40-postgres-isolated.yml` workflow now also triggers on this branch and via manual dispatch.
