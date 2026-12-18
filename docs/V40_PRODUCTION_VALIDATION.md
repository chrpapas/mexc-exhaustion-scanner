# T100/225 V40 supervised production validation and release

## Purpose and current evidence boundary

This is the controlled procedure for certifying the **existing** T100/225 V40
strategy against MEXC production. It does not change Stage2, VOL30, sizing,
four-slot management, CROSS, SL75, trailing, delayed-exit, trim, WebSocket or
Discord calculations.

No production certification is asserted by this document, public API data,
offline tests, a healthy guardian, or a validation artifact by itself. Account-
specific evidence still has to be collected in the authorized Render/MEXC
environment. No credentials are available in the development environment used
to prepare this procedure.

A non-authorizing inventory of pre-trade evidence, field status and remaining
blockers is maintained at
`docs/evidence/v40-production-validation-pretrade-20261214/README.md`. It is
not an artifact and cannot load, sign or authorize anything.

Public, non-executing observations on 2026-12-13 confirmed that MEXC returned
current contract/ticker/depth data for EUL_USDT and TAG_USDT. TAG's public depth
WebSocket produced a contiguous update with matching REST top levels. EUL's
contiguous update was valid but the subsequent REST version had advanced. These
are transport observations only: they are historical symbols, not a fresh
Stage2 candidate, private account proof, execution certification or price quote
for a future order.

## Implementation dispositions

Two implementation defects are addressed in the validation commit:

1. `operator_requested_production_trial()` no longer turns one environment flag
   into code/stop/reconciliation/emergency review attestations. It records only
   operator risk acceptance and the first-trade observation waiver; independent
   `RELEASE_REVIEW` evidence remains mandatory and is preserved.
2. Normal portfolio permits could not be the first place to obtain trailing,
   delayed-exit and four-slot funding evidence. A separate supervised-validation
   artifact and typed permit now permit that bounded evidence collection without
   promoting the normal release. The artifact also binds exact approved signals,
   position count and portfolio gross. Normal production release gates are
   unchanged.

No global adapter certification, stop-amendment certification or autonomous
portfolio authorization is granted by the validation path.

## Roles and mandatory approvals

| Role | Required decision before each bounded trial |
|---|---|
| Independent reviewer | Review the exact validation commit and original strategy parity, native attached-stop request contract, immutable journal/fencing, emergency runbook and release evidence. Sign the validation artifact out of band; do not create it from environment flags. |
| Account owner | Approve the exact signal IDs, maximum open positions, gross cap and loss window. Supply `T100_LIVE_OPERATOR_CONFIRM=I_UNDERSTAND_MEXC_REAL_FUNDS_AT_RISK` only for that trial. Authorize a POST-capable dedicated key with order read/write only and no withdrawal permission. May explicitly accept the risk for any of the six waivable pre-trade attestations via `owner_risk_acceptance`; this is recorded as unverified risk acceptance, not certification. |
| Incident responder | Be continuously present with MEXC and Discord visible. Acknowledge the emergency-close/reconciliation procedure and the fact that market orders/stops can slip or partially fill. |
| Database owner | Confirm migrations 054 and 055 remain verified and role grants unchanged. Migration 055 is the current guardian connection-isolation migration; no new migration is required by this validation path. |

The single-slot and four-slot trials require separate artifacts and separate
operator approvals. An artifact is valid for at most 24 hours; use the shortest
practical window that includes a real funding settlement. Unknown POST outcomes
are terminal for that attempt and never auto-retried.

## Validation artifact

Store the independently approved JSON only as a Render secret file referenced by
`T100_V40_PORTFOLIO_RELEASE_EVIDENCE_PATH`. Set
`T100_V40_PORTFOLIO_RELEASE_EVIDENCE_SHA256` to the SHA-256 of the exact bytes.
`RENDER_GIT_COMMIT` and both account hashes must match. Do not commit the file or
its digest-derived approval evidence to Git.

Schema: `t100-v40-four-slot-supervised-validation-evidence/v1`.

```json
{
  "schema": "t100-v40-four-slot-supervised-validation-evidence/v1",
  "code_revision": "<exact 40-character validation commit>",
  "account_scope_sha256": "<sha256 of the dedicated read/write trial key>",
  "account_uid_sha256": "<sha256 of the dedicated futures UID>",
  "issued_at": 0,
  "expires_at": 0,
  "owner_risk_acceptance": {
    "accepted_by": "ACCOUNT_OWNER",
    "accepted_at": 0,
    "accepted_unverified_fields": [],
    "statement": "ACCOUNT_OWNER_ACCEPTS_UNVERIFIED_SUPERVISED_TRIAL_RISK"
  },
  "evidence": {
    "full_strategy_108_trade_parity_verified": true,
    "genuine_stage2_ordering_and_candidate_selection_verified": true,
    "exact_native_market_stop_lifecycle_verified": false,
    "independent_current_cross_margin_tiers_verified": true,
    "live_liquidation_survival_through_sl75_verified": false,
    "per_position_trailing_and_delayed_exit_verified": false,
    "stop_amendment_terminal_reconciliation_verified": false,
    "four_slot_positive_close_and_funding_reconciliation_verified": false,
    "emergency_exit_and_orphan_position_recovery_verified": true,
    "independent_live_release_review_verified": true,
    "operator_authorized_exact_full_portfolio_trial": true,
    "modeled_sl75_stress_collateral_surplus_usdt": "<positive decimal from current margin review>",
    "native_attached_market_stop_request_contract_reviewed": true,
    "supervised_first_full_portfolio_validation": true,
    "approved_signal_ids": [0],
    "max_open_positions": 1,
    "max_portfolio_gross_after_entry_usdt": "<positive decimal cap>"
  }
}
```

Only these five outcome fields may start `false`:

- `exact_native_market_stop_lifecycle_verified`
- `live_liquidation_survival_through_sl75_verified`
- `per_position_trailing_and_delayed_exit_verified`
- `stop_amendment_terminal_reconciliation_verified`
- `four_slot_positive_close_and_funding_reconciliation_verified`

Every other Boolean must be independently established `true`, except for a
field explicitly listed in `owner_risk_acceptance.accepted_unverified_fields`
as described below. `approved_signal_ids` contains one to four unique positive
Stage2 IDs. `max_open_positions` is 1–4. The gross cap and modeled SL75
collateral surplus must be finite positive decimals. `issued_at < expires_at <=
issued_at + 86400`; entry requires an unexpired artifact. Existing-position
management may use that same valid artifact after expiry, never a new entry.

### Explicit account-owner risk acceptance

The account owner may accept the risk of running the bounded supervised trial
without independent verification of any subset of these six substantive
pre-trade attestations:

- `full_strategy_108_trade_parity_verified`
- `genuine_stage2_ordering_and_candidate_selection_verified`
- `independent_current_cross_margin_tiers_verified`
- `emergency_exit_and_orphan_position_recovery_verified`
- `independent_live_release_review_verified`
- `native_attached_market_stop_request_contract_reviewed`

To do so, list those exact field names in
`owner_risk_acceptance.accepted_unverified_fields` and set their evidence values
to `false`. The object is strict: `accepted_by` must be `"ACCOUNT_OWNER"`, the
statement must be exactly `"ACCOUNT_OWNER_ACCEPTS_UNVERIFIED_SUPERVISED_TRIAL_RISK"`,
and `accepted_at` must be an integer inside `[issued_at, expires_at]` and not
in the future. Every listed field must actually be `false`; listing a `true`
field fails closed. An unlisted `false` field still blocks the artifact. Fields
outside the six above, the five deferred outcome fields, the operator and
supervised-scope flags, the approved signal/position/gross limits, and the
positive SL75 surplus are never waivable.

For a full six-field acceptance, set those six evidence booleans to `false`
and include:

```json
"owner_risk_acceptance": {
  "accepted_by": "ACCOUNT_OWNER",
  "accepted_at": 1766000000,
  "accepted_unverified_fields": [
    "full_strategy_108_trade_parity_verified",
    "genuine_stage2_ordering_and_candidate_selection_verified",
    "independent_current_cross_margin_tiers_verified",
    "emergency_exit_and_orphan_position_recovery_verified",
    "independent_live_release_review_verified",
    "native_attached_market_stop_request_contract_reviewed"
  ],
  "statement": "ACCOUNT_OWNER_ACCEPTS_UNVERIFIED_SUPERVISED_TRIAL_RISK"
}
```

`accepted_at` in that example is a timestamp placeholder; use the actual
current Unix time inside the artifact window.

The account owner is the authorizing authority for this bounded trial. No
separate independent-reviewer signature is required for any field listed in
`owner_risk_acceptance`; the remaining non-waived fields are the owner's
explicit authorization limits and current account/market facts.

The acceptance is a risk acceptance, not a certification. It does not change
the three release constants, does not waive the guardian latch, UID/key
permission, ledger, kill-switch, operator-confirmation, or runtime evidence
checks, and does not certify any deferred exchange outcome. The permit carries
the accepted field list and the application logs it on entry.

The validation permit is marked `supervised_validation=true` and checked again
at transport. It cannot promote a normal release, authorize another signal,
exceed its position/gross cap, or certify any deferred outcome.

### Explicit owner-authorized full real-money mode

The account owner may authorize full real-money V40 operation without any
pre-release artifact or certification:

```sh
T100_V40_OWNER_AUTHORIZED_FULL_LIVE=true
```

Combined with the existing live operator controls, caps, three separated DSNs,
dedicated key/account pins and
`T100_LIVE_OPERATOR_CONFIRM=I_UNDERSTAND_MEXC_REAL_FUNDS_AT_RISK`, this mode
issues permits for the frozen full four-slot strategy without requiring
`T100_V40_PORTFOLIO_RELEASE_EVIDENCE_PATH`/`SHA256`, an approved signal list,
an artifact position/gross cap, a modeled SL75 surplus or any pre-release
attestation.

In owner-authorized mode:

- the validation/release artifact is not consulted;
- entry and management permits are issued for any genuine Stage2 signal
  accepted by the frozen strategy, up to four slots, within the existing
  operator order, portfolio and daily-loss caps and configured leverage;
- the permit is marked `owner_authorized_full_live=true` and
  `supervised_validation=true`; logs report
  `V40_OWNER_AUTHORIZED_FULL_LIVE_ENTRY_PERMIT_ISSUED` /
  `V40_OWNER_AUTHORIZED_FULL_LIVE_MANAGEMENT_PERMIT_ISSUED`; preflight reports
  `V40_PRODUCTION_PREFLIGHT_READY_OWNER_AUTHORIZED_LIVE` when runtime checks
  pass;
- the three repository release constants remain unchanged and the normal,
  canary and legacy permit paths remain unchanged.

The runtime safety measures remain mandatory: leader fencing, signed UID
binding/bookends, hedge mode, dedicated key permissions, separated SQL roles,
fresh unlatched guardian/outbox, legacy recovery, exact-lot CROSS margin plan,
account equity/caps, displayed depth/slippage, position/stop conservation,
native attached stops, trailing/delayed exits, funding/accounting and the kill
switch. Owner mode never unlocks canary or legacy paths.

## Phase 0 — read-only production gate (zero POST)

Run from the portfolio worker's trusted Render Shell with paper, kill switch,
execution and order API disabled:

```sh
python -m app.t100_v40_portfolio_application --preflight --once --websocket
T100_V40_EUL789_FORENSIC_READONLY=true \
  python -m app.t100_v40_legacy_retirement_cli --verify-guardian
```

**Pass only when:** all source/ledger/writer role fields are true; effective
writer privileges are true; dedicated UID and current key identity are true;
guardian state is fresh, unlatched and outbox-clear; legacy recovery and
retirement consistency are true; application composition is wired; and private
WebSocket connectivity succeeds. The account must remain flat through two
signed inventory bookends with zero unowned stops/orders. Migrations 054 and
055 and the independent retirement proof remain verified.

Missing release evidence may intentionally keep aggregate preflight blocked.
That does not justify enabling execution. Record every individual blocker and
resolve it before the trial. No simulated evidence is acceptable for this gate.

## Phase 1 — one-position complete lifecycle

Create the validation artifact with one approved signal, `max_open_positions=1`,
and a current gross cap derived from the unchanged strategy lot. Do not shrink
the frozen lot to fit a cap; a signal that cannot be carried is rejected.

Use the ordinary `mexc-v40-portfolio-application` worker with its three distinct
SQL roles and the dedicated trial key. Set, only for this approved trial:

```sh
T100_EXECUTION_MODE=live
TRADING_MODE=live
EXECUTION_ENABLED=true
T100_LIVE_ORDER_API_ENABLED=true
T100_LIVE_KILL_SWITCH=false
T100_LIVE_OPERATOR_CONFIRM=I_UNDERSTAND_MEXC_REAL_FUNDS_AT_RISK
T100_V40_PORTFOLIO_RELEASE_EVIDENCE_PATH=/etc/secrets/v40-four-slot-release-evidence.json
T100_V40_PORTFOLIO_RELEASE_EVIDENCE_SHA256=<digest of exact artifact bytes>
```

Keep `T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE=3` and the original order, portfolio
and daily-loss caps. The first-canary service and its separate
`T100_V40_FIRST_REAL_SIGNAL_PRODUCTION_TRIAL_ACCEPTED` flag are not a substitute
for this artifact. `T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED` must remain
`false` while the integrated application runs.

### Pass/fail criteria

| Gate | PASS evidence | FAIL / incomplete action |
|---|---|---|
| Stage2 and VOL30 | Fresh eligible signal is the first in original `(admission_open_ts, signal_id)` order; exact 49 causal Min30 bars and original VOL30 result. | Wrong order, stale/misaligned history, wrong tier, or VOL30 mismatch: reject; no POST. |
| Sizing/capacity | Original notional, lot quantization, child split, risk caps, exact-lot CROSS plan and displayed-depth result are unchanged. | Any hidden resize, changed child quantity, changed leverage or depth substitution: halt. |
| Entry/native SL75 | Venue position quantity equals child fills; after every child, native MARKET SL75 coverage is exact at the original stop with correct side, trigger, quantity and no reverse. | Missing/duplicate/partial/wrong-side stop or conservation mismatch: REVIEW; no next child; emergency/reconcile procedure. |
| Partial fills | Genuine exchange partial fill conserves order/deal/position quantities and never causes a chase or duplicate POST. | Any inferred fill, duplicate deal, overfill or unexplained origin: fail and reconcile only. |
| Stop amendment | After an original qualifying completed bar, each child stop tightens to the same computed price with exact identity and market semantics. | Cancel/replace duplicate, loosened stop, changed side/type/quantity, missing history or ambiguous POST: fail; no retry. |
| Trailing | 14% activation and 0.5pp gap use only original completed bars and immutable state; one trailing state per position. | Intrabar/causal-history mismatch, changed activation/gap or duplicated revision: fail. |
| Delayed exit | A genuine partial native exit leaves a residual closed by original delayed-exit logic and shared 5% turnover quota; no over-cover. | Residual mismatch, excess turnover, premature cover or stop cancellation without proof: REVIEW. |
| Funding/accounting | Actual funding settlement IDs are persisted exactly once; final entry/close quantities, fees, realized P&L and funding match venue history. | No settlement in the trial window, mismatched totals, duplicate settlement or missing final record: gate remains incomplete, not a pass. |
| Reconciliation/restart | Before/after restart, exact journal, venue positions/stops, claims and quantities agree; no duplicate order or amendment. | UNKNOWN origin, claim divergence, unowned position/stop or duplicate POST: fail and reconcile only. |
| Private WebSocket | Genuine position/stop/fill events are validated, deduplicated and wake REST reconciliation; disconnect degrades to REST and reconnect causes full resync. | Private message shape failure, stale event treated as current, or WebSocket data mutating state directly: fail. |
| Discord | Actual entry/protected, amendment, exit, residual/funding and any genuine halt notices arrive with durable incident history. | Missing expected notice, misleading status, raw credential/account payload, or synthetic alert used as evidence: fail. |

A native stop trigger must be observed to claim native-stop execution
certification. If price never triggers it during the trial, attached-stop and
amendment evidence may pass but **trigger execution remains unresolved**. Do not
manipulate the market or relabel a normal close/cancel as a stop trigger.

## Phase 2 — expand to four slots

After Phase 1 is flat and every applicable gate has passed, issue a **new**
validation artifact with up to four approved signals and
`max_open_positions<=4`. Re-run Phase 0 and obtain separate operator approval.

Sequentially admit the original candidate order to four occupied slots. A fifth
candidate must remain blocked. Verify original per-position quantities and stop
coverage, shared cross-margin usage, current tiers and unchanged capacity. Run
original trailing, delayed exits and any trim decisions; the HYBRID history's
zero-trim expectation must not be replaced by an invented trim. Complete every
close and final funding/accounting record, restart the application, and confirm
no duplicate POST or slot replay. The trial ends only when all positions are
flat and terminal journal/venue history agrees.

## Phase 3 — independent release decision

Validation is not release. After all outcomes are genuinely evidenced:

1. Create the normal `t100-v40-four-slot-release-evidence/v1` artifact with every
   required Boolean true and a positive SL75 collateral-surplus value. Do not
   carry forward an unobserved trigger, funding or recovery result.
2. Through a separately reviewed code change, consider setting
   `V40_PORTFOLIO_RELEASE_STATUS=CERTIFIED_LIVE`,
   `LIVE_ADAPTER_STATUS=CERTIFIED`, and
   `LIVE_NATIVE_STOP_AMENDMENT_STATUS=CERTIFIED`. This requires the independent
   review, not an environment edit.
3. Run the complete CI matrix and require all checks to pass. Bind a fresh
   release artifact to that new commit and account. Run read-only preflight
   again and require `V40_PRODUCTION_PREFLIGHT_READY_FOR_INDEPENDENT_RELEASE_REVIEW`.
4. Only the account owner may separately enable normal live execution. There is
   no automatic promotion from validation, no scheduler change, and no new
   strategy development required to return to read-only mode.

## Emergency shutdown and ambiguous outcomes

1. **Stop new exposure immediately:** set
   `T100_V40_PORTFOLIO_APPLICATION_ENABLED=false` and restart the application.
   Keep the independent guardian running.
2. **If flat:** set `EXECUTION_ENABLED=false`,
   `T100_LIVE_ORDER_API_ENABLED=false`, `T100_LIVE_KILL_SWITCH=true`, paper mode,
   and remove the POST-capable key permission. Verify two flat bookends.
3. **If nonflat or outcome is UNKNOWN:** do not toggle protections blindly and
   never retry the same order/amendment. Keep the guardian and incident responder
   active. Reconcile the exact external OID, order/deals, native stops and
   immutable claim. Use only the existing signal/position-bound close-only
   emergency procedure when its independent ownership and one-claim checks pass.
   A generic close, second attempt or adoption of an unowned position is
   forbidden.
4. **Emergency close utility:** `python -m app.t100_v40_emergency_runner --watch`
   monitors the exact protected first-canary position; `--once` invokes only its
   existing one-claim close/reconciliation path. It is not a general portfolio
   liquidator and must not be used to bypass an unresolved origin or duplicate
   an earlier claim.
5. **Rollback:** after verified flat, disable the application, restore paper and
   the hard GET-only wrapper, and deploy the prior read-only commit. Preserve all
   claims, incident scopes, retirements and validation evidence. Do not delete
   history to obtain another attempt.

## Final configuration reference

| Setting | Read-only baseline | Supervised validation only |
|---|---|---|
| `T100_EXECUTION_MODE`, `TRADING_MODE` | both `paper` | both `live`, only during approved artifact window |
| `EXECUTION_ENABLED` | `false` | `true` only with current artifact and operator presence |
| `T100_LIVE_ORDER_API_ENABLED` | `false` | `true` only with dedicated order-read/write key |
| `T100_LIVE_KILL_SWITCH` | `true` | `false` only for the bounded trial; engage immediately afterward |
| `T100_LIVE_OPERATOR_CONFIRM` | unset | exact risk phrase for this trial only |
| `T100_V40_PORTFOLIO_APPLICATION_ENABLED` | `true` for monitoring; `false` for emergency idle | `true`; set `false` immediately for shutdown |
| `T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED` | `true` | `true` |
| `T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED` | `false` | `false` while integrated application runs |
| `T100_V40_FIRST_REAL_SIGNAL_PRODUCTION_TRIAL_ACCEPTED` | not used by full validation | Only the separate first-canary worker uses this risk-acceptance flag; it cannot create review evidence |
| `T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE` | `3` | unchanged `3`; do not change without new margin review |
| `T100_V40_PORTFOLIO_MAX_ORDER_USDT`, `..._MAX_TOTAL_USDT`, `..._MAX_DAILY_LOSS_USDT` | original reviewed caps | unchanged; must carry frozen lots and loss model |
| `T100_V40_SIGNAL_READER_DSN`, `T100_V40_EXECUTOR_RUNTIME_DSN`, `T100_V40_PORTFOLIO_WRITER_DSN` | three distinct role DSNs | same distinct DSNs; writer grants are internal journal only, not exchange authorization |
| `MEXC_API_KEY`, `MEXC_API_SECRET` | dedicated GET-only key | dedicated order-read/write key for this trial only, no withdrawal permission |
| `T100_V40_ACCOUNT_SCOPE_SHA256`, `T100_V40_ACCOUNT_UID_SHA256` | key/UID pins | must exactly match validation artifact |
| `T100_V40_PORTFOLIO_RELEASE_EVIDENCE_PATH` | no artifact required | secret validation-artifact file path |
| `T100_V40_PORTFOLIO_RELEASE_EVIDENCE_SHA256` | unset | exact artifact-byte digest |
| `RENDER_GIT_COMMIT` | deployed read-only commit | exact validation commit; required by artifact |
| `T100_V40_DISCORD_WEBHOOK_URL` | existing V40 hook | same lifecycle/incident channel; verify actual delivery |
| Guardian scope 012 | healthy and unlatched after `docs/V40_CONNECTION_ISOLATION_RECOVERY.md` | must remain fresh and clear before every permit; scope 011 remains preserved history |

Configuration switches never replace missing production evidence. Any failed
criterion restores the read-only baseline and blocks release.
