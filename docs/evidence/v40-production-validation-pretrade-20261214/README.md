# V40 supervised-validation pre-trade evidence package

**Status: NON-AUTHORIZING EVIDENCE INVENTORY. NO VALIDATION ARTIFACT WAS
CREATED, DIGESTED, SIGNED OR ISSUED. NO LIVE ORDER OR STOP WAS SENT.**

Prepared: 2026-12-14. Reviewer code baseline:
`5824d1fca18fc03ae4dee4a09b375868b93079d5`
(`integration/t100-v40-live-signal-intake-20261108`).

This package is not an attestation and cannot be loaded as the validation
artifact. Its template contains a deliberate non-schema marker and
non-boolean placeholders, so `load_release_artifact()` fails closed. It must
never be copied to `T100_V40_PORTFOLIO_RELEASE_EVIDENCE_PATH`.

The repository release controls remain locked:

- `V40_PORTFOLIO_RELEASE_STATUS = "NOT_CERTIFIED"`
- `LIVE_ADAPTER_STATUS = "NOT_IMPLEMENTED"`
- `LIVE_NATIVE_STOP_AMENDMENT_STATUS = "UNVERIFIED_CURRENT_DOCS"`

The five outcome fields remain `false` until a genuine supervised lifecycle
produces evidence: native-stop trigger, live liquidation survival through
SL75, per-position trailing/delayed exit, stop-amendment terminal
reconciliation, and four-slot positive close/funding reconciliation.

## 1. Disposition

The package is complete as an inventory of what exists and what is missing.
It is **not** sufficient for artifact signing and does not make the production
permit reviewable yet.

The account owner has since completed an owner review and stated the intention
to perform supervised production testing. This records owner intent only: the
exact approved signal IDs/caps/windows remain required. For the bounded
supervised trial, explicit owner risk acceptance may replace the administrative
independent release-review approval; substantive technical evidence is still
mandatory. The strict mandatory-versus-deferred
checklist and minimum supervised procedure are in
`supervised-validation-minimum-pretrade.md`.

Production verification supplied on 2026-12-14 independently confirms:

- Guardian and portfolio are both deployed at
  `5824d1fca18fc03ae4dee4a09b375868b93079d5`.
- Exactly one CURRENT execution epoch exists, with boundary
  `2026-12-12T11:56:06.530934Z`; `live_execution_activated_at` is NULL.
- Migrations `033_t100_owned_emergency_close_intents.sql` and
  `055_v40_guardian_connection_isolation.sql` are applied.

The following remain operator-reported and are not independently verified
from this development environment:

- Guardian scope 012 is healthy and unlatched; scope 011 remains history.
- Account UID binding, current API-key permissions, database role isolation,
  retirement consistency and private WebSocket checks pass.
- The sole reported production preflight blocker is
  `artifact_path_or_digest_missing`.

That code means the evidence path is not an absolute path or the digest is not
64 lowercase hexadecimal characters. It does not mean the other artifact
fields were reviewed. The preflight still runs the remaining checks and this
operator report says they passed. This package treats that as reported
operational status, not as independent evidence.

Independent pre-trade review is still blocked by the items in section 6. The
actual artifact cannot yet be honestly created: the mandatory independent
attestations, exact approved scope, and current margin/surplus value do not
yet exist.

## 2. Code baseline and drift since the audited parity commit

The prior strategy/parity documents were generated at
`0c80e1b9f776195464aa2a4af66378f80716ec99`. The current review baseline is
`5824d1fca18fc03ae4dee4a09b375868b93079d5`.

| Area | Current status relative to `0c80e1b9` |
|---|---|
| `app/signals.py`, `app/t100_200_strategy.py`, `app/t100_v40_admission.py`, `app/t100_v40_unreleased_full_portfolio.py`, frozen replay identity | No diff. Core signal/admission/sizing math is unchanged. |
| `app/t100_live_v40_stage2_source.py` | Changed at `5824d1f`: an optional current execution-epoch lower bound excluded Stage2 rows at or before the retirement boundary. A later package-revision correction makes the epoch mandatory and removes the unbounded fallback (section 4.1). Live row-for-row proof is still absent. |
| `app/t100_v40_unreleased_exit_policy.py` | Changed: a fresh market price can convert an already-crossed trailing level into `FROZEN_V40_TRAIL_CROSSED_EXIT_AT_MARKET` instead of a stop amendment. Historical application replay passes at the current baseline; live behavior is deferred/outcome-dependent. |
| `app/t100_live_authorization.py` | Changed: separate supervised-validation and management-only permit paths were added. Normal release constants remain locked. |
| `app/t100_v40_emergency_nonflat_gate.py` | Only the active recovery scope changed to 012. Emergency-close mechanics are unchanged and still not live-drilled. |
| Native-stop, emergency-close, close-completion and handoff modules | No diff since the audit. Their documented contract/lifecycle gaps therefore remain open. |

Consequence: the older `0c80e1b9` parity documents cannot be cited alone for
the current live source or exit path. The fresh replay in section 3 covers the
current application code for historical data, but not the live Stage2 SQL
source or live venue behavior.

## 3. Fresh engineering evidence executed against this baseline

On 2026-12-14 the real `V40PortfolioApplication` was replayed through the
frozen 146-candidate HYBRID history at current `HEAD`. This was not a mock-only
unit test: it used a disposable local PostgreSQL 16 database, the real
application logic, and an isolated non-executing venue. Controls were paper
mode, order API disabled, kill switch enabled, `DATABASE_URL` and MEXC
credentials unset, and test-only in-process release certification.

Evidence file:
`application-historical-replay-5824d1f.json`
SHA-256: `f9b3b56ceba6999fa78388e77330db9aac4a3f07b46a91d5752079f2f791ef07`

| Measurement | Result |
|---|---|
| Candidate decisions | 146 candidates: 108 entries, 24 VOL30 skips, 12 capacity rejects, 2 duplicates, 0 unexplained reference rejects |
| Closed/open | 105 closed, 3 open (`BR_USDT`, `B_USDT`, `MYX_USDT`) |
| Exit bars | 128 application / 128 HYBRID |
| Partial exits | 23 / 23 |
| Delayed exits | 16 completed / 16; max delay 3 bars; 0 pending |
| Funding | 2,536 events / 2,536; 2,536 persisted settlements |
| Trims | 0 executed / 0 required / 0 HYBRID |
| Final equity | 14,472.3167098113 vs 14,476.81238416; relative difference `3.105431105551e-4` |
| Return multiple | 7.2361583549 vs 7.238406 |
| High-envelope drawdown | -54.872234% vs -54.8664% |
| Fee and slippage | relative difference `7.5532362976e-5` |
| Worst entry/exit price | every exit within one venue tick of the frozen trigger/open |
| Tick-aware known-symbol exits | 0 quantity mismatches, 0 price mismatches |
| Quantity differences | 28 entry, 39 exit; worst relative entry `7.158196e-4`, exit `5.115090e-3`; pass-through exit `1.555225e-5` |
| Native-stop journal | 49 positive filled rows out of 52 journal rows |
| Controls | `real_exchange_orders_sent=0`, `live_authorization=false`, `historical_venue_executable_certified=false`, `production_infrastructure_modified=false` |

### 3.1 Exact final-equity and quantity reconciliation

A second instrumented run of the same isolated replay at HEAD `5b5fd92`
(identical `app/` tree to `5824d1f`) captured the actual application fills and
reconciled every position against the pinned HYBRID fills. Derived evidence:
`application-equity-reconciliation-5824d1f.json`. It contains all 108
positions, the 67 event-level quantity differences with their parent position
and equity impact, and the per-category bridge below. The rerun independently
reproduces the same 67 event keys and exact application/HYBRID values as the
original replay summary. No exchange request, production credential or live
authorization was involved.

The `0.0310543110555%` final-equity difference is **not** an unexplained
strategy divergence. It is the sum of deterministic integer-contract
rounding, sub-tick exit-price quantization, fee/slippage on the resulting
fill notionals, funding, and a sub-0.00001-USDT CSV-rounding residual:

| Bridge line | Application − HYBRID (USDT) |
|---|---:|
| Gross PnL (closed positions + open unrealized) | -5.268925278700 |
| Fee/slippage total (0.0108 × filled USDT) | -0.3882678586902 |
| Funding total (2,536 events each) | +0.38497727 |
| Predicted equity gap before residual | -4.4956801500098 |
| Actual final-equity gap | -4.495674348700 |
| Residual (`predicted − actual`) | -0.0000058013098 |

Final equity is 14,472.316709811300 application vs 14,476.81238416 HYBRID.
Application fee/slippage is 5,140.0691091073098 vs 5,140.4573769660 HYBRID
(the pinned metric prints 5,140.45738). Open unrealized PnL is identical:
**-706.42440** for both models on `B_USDT` (111 contracts @ 0.1801),
`BR_USDT` (598 @ 0.88854) and `MYX_USDT` (1312 @ 0.07851), so open marks add
zero to the gap.

**Sign convention.** `Δfee = application fee/slippage − HYBRID fee/slippage`
and enters equity as **`−Δfee`**. The negative fee line above therefore means
the application paid 0.3882678586902 USDT *less* fee/slippage, improving
equity by +0.3882678586902 and partially offsetting the gross-PnL shortfall;
it is not an additional loss. `Δfunding = application funding − HYBRID
funding`, so +0.38497727 means application funding was that much less
negative. Each category's `Δ equity before funding` is exactly
`Δ gross PnL − Δ fee`.

All 108 positions classify exactly as follows:

| Category | Positions | Δ gross PnL | Δ fee/slippage | Δ equity before funding |
|---|---:|---:|---:|---:|
| Exact fill parity | 49 | 0 | 0 | 0 |
| Integer-contract quantity rounding (current-spec symbols) | 22 | -2.920544 | -0.4132032048 | -2.5073407952 |
| Sub-tick exit-price rounding only (quantities identical) | 27 | -2.3457840 | +0.02533446720 | -2.37111846720 |
| Synthetic micro-lot passthrough (no current spec) | 10 | -0.002597278700 | -0.0003991210902000 | -0.0021981576098000 |
| **Total** | **108** | **-5.268925278700** | **-0.3882678586902** | **-4.8806574200098000** |

Every nonzero quantity difference is therefore accounted for:

- The 67 event-level differences (28 entry, 39 exit) span **32 positions**:
  44 events in 22 current-spec integer-contract positions and 23 events in
  the 10 synthetic micro-lot passthrough positions. The JSON repeats each
  event's application/HYBRID value and its parent position's exact gross,
  fee and equity impact.
- A further **27 positions** have identical contract quantities but nonzero
  USDT differences because the application exit VWAP is the venue-tick
  ceiling while the HYBRID CSV retains an unrounded trigger/open price.
  For a short, that higher exit price lowers gross PnL. Worst case is
  0.985 tick (`ORCA_USDT`, 2025-12-01T04:30Z). These positions are included
  in the bridge even though they are not `quantity_differs` events in the
  original comparison.
- The tick-aware replay assertions still pass: application quantities and
  prices match the deterministic tick-aware expectations, so this is
  quantization of the frozen model, not a changed candidate, exit decision
  or funding event count.

This closes the engineering reconciliation to within -0.0000058013098 USDT.
It does **not** make the replay exact parity and does not certify live venue
behavior. An independent reviewer must still decide whether 59 positions
with fill differences (32 with quantity differences) satisfy
`full_strategy_108_trade_parity_verified`.

This is engineering evidence that the current application reproduces the
frozen historical decision/count/accounting shape within the test's stated
tolerances. It is **not** an independent implementation certificate, a live
venue certificate, or proof that the current live Stage2 source emits the same
rows. The nonzero quantity differences and the entry-only frozen parity
evidence must be reviewed rather than described as exact full-path parity.


## 4. Existing evidence inventory

Hashes below were re-verified locally on 2026-12-14. Files without a hash are
narrative/audit documents whose content can change; cite them by path and
section, not by an assumed immutable hash.

| Evidence | What it establishes | What it does not establish |
|---|---|---|
| `~/v40_parity_for_live.zip`, SHA-256 `2918f4589e8d564ca55b6f24aa2e9a868b5d214653ad7d92acaf1729fd1e4cb5` (local-only, not in Git) | Pinned frozen V40 archive identity and metrics. | Live execution, current code, venue fills, margin or liquidation. |
| `app/v40_frozen_entry_parity_evidence.json`, SHA-256 `68dea6e0884a5b7500c4e29bab795b2da51924c7df68fb9b2280edcfd4fabcd0`; byte-identical to `evidence/v40_original_frozen_entry_parity_20261023.json` | 146 candidates, 7,154 prior bars, 648 exact reference entry notionals, zero entry discrepancies at the audited commit. | Full exit/fill/funding path, live `t100_p2_signals`, venue execution or release. |
| `docs/evidence/issue-14/fresh-replay-comparison.json`, SHA-256 `6ad207fdb8585e5a7cabd5c888456e6dc56f2e21821501c41af8d660af5399cd` | Fresh baseline replay: 108 entries, $14,476.81 equity, 7.2384x; `venue_execution_certified=false`. | Current code baseline, independent strategy certification, live venue behavior. |
| `docs/V40_IMPLEMENTATION_GAPS.md` | Independent V6 replay: 128/128 exit events, zero mismatches; component inventory; explicit certification flags remain false. | Full independent strategy/venue certification; historical point-in-time tiers/lots; liquidation. |
| `docs/V40_SIGNAL_PARITY_AUDIT.md` | Feature/reset/Stage1 equivalence at `0c80e1b9`; 146-candidate identity (symbol, timestamp, episode). | Live PostgreSQL `t100_p2_signals` row-for-row equivalence; current epoch-bound source. |
| `docs/T100_MEXC_2026_API_CONTRACT_DELTA.md` | Current documented stop request fields (`sideType`, `positionType`, `stopLossType=0`, `stopLossReverse=2`, etc.). | Position-stop ID mapping to `change_plan_price`, full-volume acceptance, amendment/terminal lifecycle, entry-to-stop atomicity. |
| `docs/T100_PLAN_B_OWNED_EMERGENCY_CLOSE_20261105.md` | Limited exact-position, owned-only emergency close design and claim rules. | Isolated live emergency worker, full-portfolio recovery, manual-position isolation drill, live liquidation/amendment safety. |
| `docs/T100_ISSUE14_GATE_REGISTER.md` | Gate history and dispositions: G1 FAIL, G5 BLOCKED, G8 FAIL, G9 BLOCKED among others. | Closure of those gates; no later artifact in this package claims closure. |
| `docs/evidence/issue-14/current-candidate-margin-witness.json`, SHA-256 `60041989ddeccc8ad30eec507f0b91c41c17ab3fdca612a53225b381ff873df8` | 2026-11-02 observation: current mode **ISOLATED**; `private_cross_mode_corroborated=false`; no sizing, collateral, ownership, stop or liquidation certification. | Current CROSS tiers, current equity, exact approved signal or SL75 surplus. **Stale and unusable for this artifact.** |
| `docs/evidence/issue-14/current-account-inventory.json`, SHA-256 `46feb7c9702764c0627e283f32d790dc3b10cef7e6a9a371d6798f7f1a5c3725` | 2026-11-02 non-atomic inventory: one nonflat position, no observed current TP/SL, one unrelated limit order, `account_reconciled=false`, `durable_nonflat_recovery_verified=false`. | Current account state, ownership, protection or trial readiness. **Stale.** |
| `docs/V40_CONNECTION_ISOLATION_RECOVERY.md` | Migration 055 connection isolation, role limits, scope-012 recovery procedure, preserved scope-011 history. | That production applied it; that is operator-reported only. |
| `docs/V40_PRODUCTION_VALIDATION.md` | Authoritative artifact schema, roles, phases, gates, emergency shutdown and release boundary. Phase 0 now names migrations 054 and 055. | Any production evidence; the production state remains operator-reported. |
| `docs/evidence/v40-production-validation-pretrade-20261214/application-equity-reconciliation-5824d1f.json` | Exact Decimal bridge for all 108 positions and all 67 quantity differences; explains the final-equity gap to a -0.0000058013098-USDT residual. | Independent certification, exact full-path parity, per-settlement HYBRID funding ledger, or live venue behavior. |
| `docs/evidence/v40-production-validation-pretrade-20261214/read-only-production-evidence-procedure.md` | Concrete non-executing collection steps, SQL/GET endpoints, controls, stop conditions and evidence hashing for the remaining production inputs. | That any input has actually been collected, any attestation, or permission to place/amend/cancel/close/enter. |
| `docs/evidence/v40-production-validation-pretrade-20261214/substantive-verification-and-render-diagnostics.md` | Today's substantive verdicts on strategy evidence, native-stop contract and owned emergency close, plus exact Render Shell services/commands/expected outputs for Stage2, tiers, inventory, guardian and preflight. | Any native-stop lifecycle, live liquidation, trailing/amendment/four-slot outcome, live emergency drill or production attestation. |

### 4.1 Current Stage2 source review (execution-epoch boundary)

`app/t100_live_v40_stage2_source.py` was re-read at the current baseline. The
source remains a non-authorizing adapter: it uses one REPEATABLE READ, READ
ONLY transaction, verifies the expected database and pinned role, orders by
`(p2_at, id)`, fetches `limit + 1` to block truncation, rejects duplicate
signal IDs or `(symbol, admission_open_ts)`, requires exactly 49 contiguous
prior Min30 bars, checks `feature_at = p2_at - 1800s`, Stage1/tier fields and
the entry-price anchor, and never filters on or writes `trade_decision`.

Execution-epoch behavior is exact:

- The source probes `to_regclass('public.t100_v40_execution_epochs')`. If the
  table has a valid CURRENT row, it uses `EPOCH_BOUND_SIGNALS_SQL` with
  `p2_at >= observed_at - max_age`, `p2_at <= observed_at`, and the strict
  lower bound **`p2_at > activated_at`**. A signal exactly at the boundary is
  excluded; one second after it is eligible subject to all other checks.
- A naive/future `activated_at`, a future epoch relative to `observed_at`, or
  a nonpositive epoch ID raises `SOURCE_EXECUTION_EPOCH_INVALID`. Migration
  052's partial unique index `t100_v40_one_current_execution_epoch` enforces
  at most one CURRENT row; migration 053 grants the reader SELECT.
- **Fail-closed correction in this package revision:** the epoch table is now
  mandatory, `CURRENT_EXECUTION_EPOCH_SQL` is read as a row set, zero CURRENT
  rows raise `SOURCE_EXECUTION_EPOCH_CURRENT_MISSING`, duplicates raise
  `SOURCE_EXECUTION_EPOCH_DUPLICATE_CURRENT`, and a missing table raises
  `SOURCE_EXECUTION_EPOCH_REQUIRED`. The legacy unbounded `SIGNALS_SQL`
  fallback has been removed; every successful batch has
  `replay_boundary_applied=true`.
- The isolated research replay preserves its historical behavior by seeding a
  disposable pre-window CURRENT epoch (`START - 1800s`) in the test-only
  PostgreSQL schema, so every frozen signal remains strictly after the
  boundary. This is not a production bypass flag.
- **Deployment consequence:** independently verified production is still at
  `5824d1f`, which predates this correction. The fail-closed behavior is not
  active there until a separately reviewed redeploy; an artifact must bind
  the actual deployed SHA, not this newer source revision.

Regression coverage now includes a missing epoch table, zero and duplicate
CURRENT rows, malformed/naive/future epochs, a signal exactly at the boundary
(excluded) and a signal one second after it (admitted), with no signal or
candle query issued after an epoch failure.

The remaining gap is unchanged: no current production `t100_p2_signals`
extract plus 49 causal bars has been compared row-for-row with the frozen
candidate identity/order. The `0c80e1b9` audit cannot establish that for the
epoch-bound source.

### 4.2 Native attached-stop request contract review

The following are **documented request/GET fields and code behavior only**:

- OPEN_SHORT proposal: `side=3`, `sideType=sell`, `positionType=short`,
  `positionMode=1` (hedge), `openType=2` (cross), plus the initial
  `stopLossPrice` reference.
- Position-stop GET contract checked by
  `assess_native_short_market_stop_row`: exact `id`/`positionId`/symbol,
  `state=1`, `isFinished=0`, `positionType=2`, position-origin `orderId=0`
  (or an exact independently verified filled-entry origin), `triggerSide=0`,
  `errorCode=0`, `stopLossType=0` market, `stopLossReverse=2`, `lossTrend=1`,
  explicit `volType`/`profitLossVolType`, protective price and full effective
  quantity. Passing still leaves `stop_execution_certified`,
  `exchange_atomicity_certified`, `entry_allowed` and `live_authorization`
  false.
- Offline placement proposal: `POST /api/v1/private/stoporder/place` with
  `positionId`, explicit `vol`, `volType=2` (entire position),
  `profitLossVolType=SAME`, `stopLossType=0`, `stopLossReverse=2`,
  `lossTrend=1`. The separate one-contract isolated BTC pilot observed
  acceptance and a signed-GET whole-position MARKET SL, but not trigger
  execution, amendment, active-protection timing or recovery.
- Amendment transports construct only
  `POST /api/v1/private/stoporder/change_plan_price` with
  `{stopPlanOrderId, stopLossPrice, lossTrend:1, stopLossReverse:2}`; no TP
  field, no `change_price` (which is for a LIMIT order), durable SUBMITTING
  first, two signed account/ledger bookends, fresh guardian reads, at most one
  POST, and UNKNOWN/no-retry on any ambiguous outcome. The base transport now
  also latches a process-local `_post_attempted` before the POST and returns a
  redacted UNKNOWN error, so even a direct caller cannot issue a second POST
  or leak signer/HTTP details; this remains defense in depth behind the
  durable journal, not a replacement for it.

Still **unverified venue lifecycle outcomes**, which must not be converted
into attestations: exact mapping of a live position-stop GET `id` to
`stopPlanOrderId`; what the amendment ACK actually changed; retained market
semantics/full volume after amendment; the documented "strictly less than
closable volume" phrase versus error 5004 and full-volume equality; required
limit-price fields for a market stop; same-price stop-ID reuse/asynchronous
volume updates; cancellation envelope and cleanup timing; terminal-history
agreement; entry-to-stop atomicity and the uncovered fill-to-protection
interval; CROSS behavior on the approved symbols/volumes; stop-market fill
price and liquidation before trigger. `LIVE_NATIVE_STOP_AMENDMENT_STATUS`
remains `UNVERIFIED_CURRENT_DOCS`, and both transports raise before any GET
or POST unless that constant is `CERTIFIED`.

### 4.3 Emergency / orphan-position recovery review

The owned emergency-close path is deliberately narrow. It requires one
checkpoint-owned CROSS 1x short, a complete immutable revision chain and ACK
entry intent, a proven filled origin order, two matching signed frames with
exactly one position and zero stops/open orders, a <=12.50-USDT pilot
notional, a durable one-shot claim, at most one exact-position market
CLOSE_SHORT (`side=2`, `type=5`, `openType=2`, `positionMode=1`, no
`reduceOnly`), then exact deal reconciliation and two flat account+symbol
GETs before the checkpoint may close. Unknown outcomes never retry.

That is **not** full-portfolio or shared-account recovery. Any additional
manual/foreign position, open order or stop makes the frame check fail
closed; an unowned/orphan position without checkpoint, revision and intent
provenance cannot be adopted at all. Migration 033 is independently confirmed
**applied** (as is 055), but schema presence is not an isolated Render
emergency worker, an incident-responder acknowledgement or a genuine drill.
No isolated Render emergency worker exists, and no genuine
missing-stop close, partial-fill, timeout/restart, concurrent-claimant,
foreign-position, stop-trigger-race, liquidation-during-close or 0–4-slot
recovery drill has been witnessed. The incident responder has not
acknowledged the procedure.

Focused offline regression across Stage2, native-stop, emergency and their
consumers passed **417 tests + 129 subtests** at this package revision. The
real-PostgreSQL integrated application/replay-defect and legacy-retirement
suites also passed (**19 + 10 tests**), including the research-epoch fixtures
and the retirement path that creates the first CURRENT epoch. These verify
fail-closed mechanics (one claim, no retry, malformed ACK, pre-post drift,
partial/nonflat close rejection, restart reconciliation) but are not a venue
or production recovery certificate.

## 5. Artifact field map


The artifact is only a container for reviewer/operator attestations. The
loader verifies digest, exact key set, types, binding, positivity and window.
It does **not** independently verify the semantic truth of these booleans or
the surplus value. The signature and substantive evidence are the controls;
only the administrative independent release-review approval may be replaced by
owner risk acceptance in the supervised-validation schema.

Status legend:

- **ENGINEERING READY**: engineering evidence exists, but an independent
  reviewer must still attest.
- **OUTSTANDING**: required evidence/decision does not yet exist.
- **DEFERRED**: must start `false`; only a genuine supervised lifecycle can
  establish it.

| Artifact field | Kind | Status | Required evidence / action |
|---|---|---|---|
| `full_strategy_108_trade_parity_verified` | static bool | **ENGINEERING READY** | Current-baseline application replay in section 3, exact reconciliation in section 3.1, frozen entry parity, V6 128/128 exit evidence. Independent reviewer must decide whether the tolerances, 67 quantity differences across 32 positions and 27 additional price-rounding positions satisfy `verified`, and must not cite the old commit alone. |
| `genuine_stage2_ordering_and_candidate_selection_verified` | static bool | **OUTSTANDING** | Read-only extraction of the actual current `public.t100_p2_signals` rows and 49-bar history for the approved signal(s), including the strict `p2_at > activated_at` execution-epoch boundary and a valid CURRENT row; independent row-for-row comparison to the frozen candidate order. The audit at `0c80e1b9` is not a live-row proof. |
| `exact_native_market_stop_lifecycle_verified` | deferred bool | **DEFERRED** | Must remain `false`. Requires a genuine native stop trigger/placement/amendment/terminal sequence on the exact protected position, with signed GET reconciliation and no ambiguous origin. |
| `independent_current_cross_margin_tiers_verified` | static bool | **OUTSTANDING** | Fresh signed-GET current private risk tiers and public contract/tier data for the exact approved symbols, two bookends, independent review of mode, tier schedule and full-position/stop inventory. The 2026-11-02 ISOLATED witness is stale. |
| `live_liquidation_survival_through_sl75_verified` | deferred bool | **DEFERRED** | Must remain `false`. Requires observed venue behavior/current risk data supporting survival through the adverse SL75 scenario; a model projection is not a certificate. |
| `per_position_trailing_and_delayed_exit_verified` | deferred bool | **DEFERRED** | Must remain `false`. Requires genuine completed-bar trailing activation/gap, per-position revision identity, a real partial native exit and residual delayed-exit completion. |
| `stop_amendment_terminal_reconciliation_verified` | deferred bool | **DEFERRED** | Must remain `false`. Requires a real stop amendment through the current request contract with exact identity, full-volume protection, signed GET readback and terminal history agreement. |
| `four_slot_positive_close_and_funding_reconciliation_verified` | deferred bool | **DEFERRED** | Must remain `false`. Requires four occupied slots, positive close/accounting reconciliation, persisted funding settlement IDs exactly once and terminal flat reconciliation. |
| `emergency_exit_and_orphan_position_recovery_verified` | static bool | **OUTSTANDING** | Independent review of the exact-position owned-close runbook and a genuine drill/recovery proof. No isolated Render emergency worker exists; manual/foreign positions must never be adopted. Incident responder must acknowledge. |
| `independent_live_release_review_verified` | static bool | **ADMINISTRATIVE: OWNER RISK ACCEPTANCE MAY SUBSTITUTE IN SUPERVISED VALIDATION** | For the bounded supervised trial, explicit owner authorization and risk acceptance may replace independent release approval. Normal release still requires independent review; G8 remains FAIL for that release. Substantive parity/Stage2/margin/native-stop/emergency evidence is still mandatory. |
| `operator_authorized_exact_full_portfolio_trial` | static bool | **OWNER REVIEW COMPLETE; EXACT SCOPE PENDING** | Owner review and supervised-testing intent are recorded. The owner must still supply exact signal IDs, max open positions, gross cap, daily-loss window and trial/artifact time window for the signed artifact. |
| `modeled_sl75_stress_collateral_surplus_usdt` | positive decimal | **OUTSTANDING** | Current equity, current CROSS tiers/MMR/fees and exact approved lots must be observed and independently modeled for the 75% adverse scenario. No current value exists; the code only checks that the asserted decimal is finite and positive. |
| `native_attached_market_stop_request_contract_reviewed` | validation bool | **REVIEW READY; INDEPENDENT ATTESTATION PENDING** | Independent pre-trade review of the documented request/GET contract and fail-closed transports: position-ID mapping, `stopLossType=0`, `stopLossReverse=2`, full effective quantity, limit-price ambiguity, amendment/ACK limits and entry-to-stop atomicity. This is not lifecycle certification; the deferred lifecycle field stays false. |
| `supervised_first_full_portfolio_validation` | validation bool | **OUTSTANDING** | Reviewer/operator scope declaration that this is the separately approved first full-portfolio validation, with the exact signal/caps/window. It cannot be used to waive the other required attestations. |
| `approved_signal_ids` | limit list | **OUTSTANDING** | 1–4 unique positive current Stage2 IDs, selected after a fresh eligible signal and exact order check. |
| `max_open_positions` | limit int | **OUTSTANDING** | 1–4, approved by the account owner for this trial. |
| `max_portfolio_gross_after_entry_usdt` | limit decimal | **OUTSTANDING** | Positive cap derived from the unchanged frozen lot/risk model; never shrink the frozen lot to fit a cap. |

Every other Boolean in the validation schema must be independently true. Only
the five listed deferred outcome fields may start false. If
`supervised_first_full_portfolio_validation` or
`operator_authorized_exact_full_portfolio_trial` is false, the loader does not
defer anything and requires all outcome fields true.

## 6. Exact remaining blockers

### B1 — No validation artifact can yet be created

The reported production blocker `artifact_path_or_digest_missing` is expected:
there is intentionally no artifact, path or digest. The artifact must not be
created until B2–B8 are resolved; a syntactically valid artifact with invented
`true` values would be a fabricated attestation.

### B2 — Independent strategy/parity review

Engineering evidence exists at the current baseline, and section 3.1 now
reconciles the final-equity gap to a -0.0000058013098-USDT residual. No
independent reviewer has certified the implementation, tolerances, the 67
quantity differences across 32 positions, the 27 additional sub-tick
price-rounding positions, or the `0c80e1b9..5824d1f` drift. The old parity
documents alone are insufficient; the reconciliation is an explanation, not
an attestation of exact full-path parity.

### B3 — Live Stage2 row-for-row and ordering proof

The current source adds a strict execution-epoch lower bound
(`p2_at > activated_at`), and this package revision removes the former
missing-CURRENT fallback entirely. No production read-only extract of
`t100_p2_signals` plus 49 causal bars and the CURRENT epoch has been diffed
against the frozen candidate identity/order, and the independently verified
deployment at `5824d1f` predates the fail-closed correction. A valid CURRENT
epoch readback, the deployed-SHA review and the row-for-row diff are required
before `genuine_stage2_ordering_and_candidate_selection_verified`.

### B4 — Current cross-margin tiers, equity and SL75 surplus

The only margin witness is a 2026-11-02 ISOLATED observation that explicitly
lacks CROSS corroboration and collateral/liquidation certification. A fresh
signed-GET snapshot is required for the exact approved symbols and account,
including current private risk tiers, public contract specs, equity, positions,
stops, fees and MMR. The surplus decimal must then be independently computed;
no value is supplied by this package.

### B5 — Native attached-stop request contract and lifecycle

Section 4.2 separates the documented request/GET fields and fail-closed
transport behavior from deferred venue outcomes. The contract review is still
open: position stop `id` to `change_plan_price.stopPlanOrderId` mapping,
full-volume equality and the contradictory placement prose, acknowledgement
meaning, limit-price ambiguity, amendment/cancel/terminal history, and the
entry-to-stop protection gap. The scoped BTC pilot is not a CROSS portfolio
lifecycle; no real placement/amendment/trigger/terminal sequence has been
witnessed on the exact protected position.

### B6 — Emergency/orphan recovery and incident responder

The existing emergency path is a limited exact-position owned close. As
section 4.3 records, it fails closed if any other position/order/stop exists
and cannot adopt an orphan without durable provenance, so it is not a
full-portfolio/shared-account recovery proof. Migration 033 is confirmed
applied, but no isolated live emergency worker or full-portfolio recovery
drill exists. Manual/foreign positions remain operator-managed and must not
be adopted. An incident responder must acknowledge the procedure and
slippage/partial-fill risk.

### B7 — Independent release/security review and operator authorization

G8 remains FAIL and G9 remains BLOCKED for normal release in the gate register.
For the bounded supervised trial, the account owner's explicit authorization
and risk acceptance may replace the administrative independent release-review
approval; it does not replace substantive technical evidence. Exact approved
signal IDs, position count, gross cap, loss window and artifact window are
still required. No environment flag creates either approval or evidence.

### B8 — Procedure/document consistency

`docs/V40_PRODUCTION_VALIDATION.md` Phase 0 now names migrations 054 and 055,
matching the operator-reported 055 application. The integrated application is
the intended validation worker, while the older four-slot worker has a
one-order limitation and unresolved native-stop amendment dependency. A
reviewer must confirm which worker/flags are authoritative and record the
deployed SHA before signing. This is a documentation/scope correction, not
permission to skip evidence.

### B9 — Exact deployed revision binding

The artifact `code_revision` must equal `RENDER_GIT_COMMIT` exactly.
Independent verification confirms guardian and portfolio currently run
`5824d1fca18fc03ae4dee4a09b375868b93079d5`. Earlier package commits after
that baseline were documentation-only, but **this package revision also
changes `app/`** (Stage2 fail-closed epoch handling and native-stop no-retry
hardening). Those changes are not active in the verified deployment. If they
are to be relied on, the new SHA requires independent review and a separate
controlled redeploy; the artifact must then bind that deployed SHA, never
`5824d1f` by assumption. Confirm the running SHA again in Phase 0.

## 7. Read-only production inputs still required

These must be collected in the trusted Render/Mac environment with paper mode,
order API disabled and kill switch enabled. Raw account payloads, credentials
and secret files must stay out of Git. The concrete non-executing commands,
SQL/GET endpoints, stop conditions and hashing steps are in
`read-only-production-evidence-procedure.md`.

1. Deployed revision: exact `RENDER_GIT_COMMIT` or `T100_V40_CODE_REVISION`
   and confirmation that the deployed `app/` tree matches the reviewed tree.
   Currently independently confirmed as `5824d1f` for guardian and portfolio;
   re-record after any redeploy containing the Stage2/native-stop changes.
2. Account binding: `T100_V40_ACCOUNT_SCOPE_SHA256`, `T100_V40_ACCOUNT_UID_SHA256`,
   signed UID binding result and current key permission result.
3. Stage2 proof: the exact eligible `public.t100_p2_signals` rows for the
   approved signal(s), their 49 causal Min30 bars, current execution-epoch
   boundary and frozen candidate order.
4. Full account snapshot: two signed inventory bookends with positions, open
   orders, current TP/SL rows, account assets/equity and zero unowned
   stops/orders.
5. Margin proof: current private short-side risk tiers and public contract
   detail/tier data for each exact approved symbol; current leverage/mode;
   contract size, tick, min/max volume and fee/MMR schedule.
6. Exact lot plan: frozen notional, lot quantization, child split, CROSS
   initial-margin feasibility and displayed-depth check for the approved
   signal(s). Do not resize a frozen lot to fit a cap.
7. SL75 review: independent 75% adverse fair-price stress using the current
   snapshot and exact lots, producing the positive collateral-surplus decimal
   and its calculation record.
8. Native-stop contract: current endpoint documentation plus a separately
   authorized, reviewer-witnessed placement/amendment/cancel/GET lifecycle on
   the exact test position. Until then, keep the field false.
9. Emergency proof: current guardian scope 012 state/outbox, migration 055
   grants/limits, exact-position close claim history and a recovery drill
   record; incident responder acknowledgement.
10. Phase 0: `python -m app.t100_v40_portfolio_application --preflight --once --websocket`
    plus the read-only retirement verifier from
    `docs/V40_PRODUCTION_VALIDATION.md`. Record every field and blocker, not
    only the artifact failure.
11. After any trial: exact order/deal/fill/stop/funding history and terminal
    journal reconciliation for the five deferred outcomes.

## 8. What would make this package sufficient

The package becomes sufficient for artifact review only when B2–B8 are closed
and the reviewer/operator can fill every nondeferred field from dated,
hashed, independently reviewed evidence. The five deferred fields stay false
in the pre-trade artifact; they are not prerequisites for the bounded
supervised one-position trial, but they can be changed only by genuine
observed outcomes. The actual artifact is then created and signed out
of band, stored only as a Render secret file, and bound by its exact SHA-256.
No step in this package authorizes an order, stop, amendment, migration, role
change, deployment or release.

See:

- `field-map.json` — machine-readable field/status/evidence map.
- `package-manifest.json` — package status, baseline and source hashes.
- `validation-artifact.template.json` — deliberately inert, non-loadable
  artifact template.
- `application-equity-reconciliation-5824d1f.json` — exact position-level
  equity/quantity bridge and all 67 quantity-difference explanations.
- `read-only-production-evidence-procedure.md` — non-executing production
  evidence collection procedure.
- `supervised-validation-minimum-pretrade.md` — strict mandatory-pre-trade
  versus deferred-outcome checklist and minimum supervised procedure.
- `substantive-verification-and-render-diagnostics.md` — today's concrete
  substantive findings and exact Render Shell diagnostics for the remaining
  production-dependent evidence.
- `../../V40_SUPERVISED_EXPERIMENTAL_MODE_PROPOSAL.md` — concrete design for a
  distinct bounded experiment authorization, experiment permit and separate
  outcome report, including removal of the native-stop amendment circular
  dependency without changing global release constants.
