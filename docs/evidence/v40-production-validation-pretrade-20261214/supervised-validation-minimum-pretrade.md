# Supervised V40 production validation — minimum pre-trade checklist

**NON-AUTHORIZING. No artifact, digest or signature is created by this
document. No exchange behavior is certified here.**

The account owner has completed an owner review and stated the intention to
perform supervised production testing. That supports the owner-approval path,
but it does not supply the exact approved signal IDs, caps, loss window or
artifact window, and it is not the independent reviewer’s attestation.

This checklist uses the existing release rules in
`docs/V40_PRODUCTION_VALIDATION.md` and the loader in
`app/t100_v40_production_permit_provider.py`. It does not create a new waiver,
change the strategy, native-stop protection, exposure limits, emergency
controls or release gates.

## 1. What may legitimately be deferred

Only when all of these are true in the artifact:

- schema is `t100-v40-four-slot-supervised-validation-evidence/v1`;
- `supervised_first_full_portfolio_validation = true`;
- `operator_authorized_exact_full_portfolio_trial = true`;

may the following five fields start `false`:

| Deferred outcome field | Evidence that may later change it |
|---|---|
| `exact_native_market_stop_lifecycle_verified` | Genuine placement/GET, and a separately observed trigger/terminal sequence on the exact protected position. A normal close or cancellation is not a trigger. |
| `live_liquidation_survival_through_sl75_verified` | Genuine current-venue evidence for the adverse SL75 scenario; a model projection alone is not a live certificate. |
| `per_position_trailing_and_delayed_exit_verified` | Real completed-bar trailing/amendment, genuine partial native exit and residual delayed-exit completion. |
| `stop_amendment_terminal_reconciliation_verified` | Real amendment with same identity/full-volume market protection, signed GET readback and terminal-history agreement. |
| `four_slot_positive_close_and_funding_reconciliation_verified` | Four genuinely occupied slots, positive close/accounting reconciliation, funding settlement IDs exactly once and flat terminal reconciliation. |

Consequences:

- A pre-trade artifact must keep all five `false`.
- A first, one-position trial does not require a prior native-stop trigger,
  live liquidation, trailing/delayed exit or four-slot funding certificate.
- Even after a trial, an unobserved outcome remains `false`. If price never
  triggers the stop, trigger execution remains unresolved; do not manipulate
  price or relabel a close/cancel as a trigger.
- The normal release schema has **no** such deferral. Normal release still
  requires every outcome independently established.

## 2. Mandatory pre-trade attestations (not deferrable)

The following must be honestly established **before** an entry permit can be
issued. “Review ready” means evidence exists for human review; it is not an
attestation by this package.

| Artifact field | Minimum genuine requirement still outstanding |
|---|---|
| `full_strategy_108_trade_parity_verified` | Independent reviewer accepts or rejects the existing current-baseline replay and exact equity/quantity reconciliation. No new backtest is required by this checklist. |
| `genuine_stage2_ordering_and_candidate_selection_verified` | Fresh production extract for the exact approved signal IDs: `t100_p2_signals`, 49 causal bars, original `(p2_at,id)` order and the single CURRENT epoch with strict `p2_at > activated_at`. |
| `independent_current_cross_margin_tiers_verified` | Fresh signed-GET/private tier evidence plus public contract detail for the exact symbols, current equity/mode and two account-inventory bookends. The 2026-11-02 ISOLATED witness is stale. |
| `emergency_exit_and_orphan_position_recovery_verified` | Independent reviewer accepts the exact-position owned-close runbook and recovery controls, with incident-responder acknowledgement of slippage/partial-fill risk. This package does not claim a full-portfolio live drill or orphan adoption. Under the existing gate this field cannot be deferred. |
| `independent_live_release_review_verified` | **Administrative approval, not runtime evidence:** in the supervised-validation schema only, explicit account-owner trial authorization and risk acceptance may replace independent release approval (`false` is permitted when both validation booleans are `true`). Normal release still requires independent review. |
| `operator_authorized_exact_full_portfolio_trial` | Owner supplies the exact approval: signal IDs, maximum positions, gross cap, daily-loss window and trial time window. Owner intent has been stated; those exact values are not present in this package. |
| `modeled_sl75_stress_collateral_surplus_usdt` | Positive decimal independently computed from the fresh equity/tier/fee/MMR snapshot and exact unchanged lots. The loader checks positivity only; the reviewer must check the model. |
| `native_attached_market_stop_request_contract_reviewed` | Independent review of the documented request/GET contract and fail-closed transports. This is a request-contract review, not a native-stop lifecycle certification; its lifecycle counterpart stays `false`. |
| `supervised_first_full_portfolio_validation` | Reviewer/owner scope declaration for this bounded first validation; it cannot waive any other mandatory field. |
| `approved_signal_ids` | 1–4 unique positive current Stage2 IDs selected after the Stage2/epoch check. |
| `max_open_positions` | 1–4, approved by the account owner. Start with 1 unless Phase 2 is separately approved. |
| `max_portfolio_gross_after_entry_usdt` | Positive cap from the unchanged frozen lot/risk plan; never shrink a frozen lot to fit a cap. |

The owner-risk-acceptance substitution applies only to that one administrative
release-review field. Strategy parity, Stage2 ordering, margin tiers, emergency
recovery and the native-stop request contract are substantive technical
prerequisites: they still require dated evidence and an honest technical
attestation by the owner or a reviewer; risk acceptance cannot waive them.

Artifact integrity is also mandatory: exact deployed 40-character SHA,
account scope/UID hashes, SHA-256 of the exact artifact bytes, and
`issued_at < expires_at <= issued_at + 86400`. Use the shortest practical
window that includes the intended funding observation.

## 3. Mandatory entry-time checks outside the artifact

A syntactically valid, signed artifact is still not sufficient. The permit
provider independently requires, at entry time:

- fresh, unlatched guardian with clear outbox;
- full signed-GET account ownership/inventory evidence;
- recovered immutable journal/fencing and legacy-retirement consistency;
- current key identity and futures account/order read plus order-write scope,
  with no withdrawal permission;
- current contract lots/ticks/liquidity and exact-lot CROSS leverage plan;
- observed equity, projected gross and projected position count within the
  artifact’s approved signal/slot/gross scope;
- the original Stage2/VOL30 decision, lot split, risk caps and depth check.

These are pre-trade safeguards, not deferred outcomes. If any is unavailable,
the permit returns no authorization even with a valid artifact.

## 4. Minimum supervised procedure

### A. Select scope and collect read-only inputs

1. Owner supplies the exact signal IDs, slots, gross cap, loss window and
   shortest practical artifact window. Record the actual deployed SHA;
   currently guardian and portfolio are independently confirmed at `5824d1f`.
   The newer Stage2/native-stop hardening need not be redeployed merely to
   run this checklist, but it must not be described as active unless it is
   actually deployed and reviewed.
2. Use `read-only-production-evidence-procedure.md` for the current Stage2,
   epoch, account, contract/tier, guardian and key-permission evidence. Keep
   raw payloads and secrets out of Git.
3. Independently compute the exact unchanged lot plan and SL75 surplus. No
   strategy resize, leverage substitution or depth substitution.

### B. Substantive review and artifact issuance (humans only)

1. The owner or a technical reviewer checks the mandatory substantive evidence
   in section 2 and the emergency/rollback runbook. Incident responder
   acknowledges presence and slippage/partial-fill risk. For this supervised
   trial, the owner's explicit authorization and risk acceptance may replace
   the administrative independent release-review approval; normal release
   still requires that independent review.
2. Only after every nondeferred substantive field is genuinely supportable may
   the owner/reviewer create and sign the validation artifact out of band. The
   five deferred outcome fields remain `false`.
3. Store it only as a Render secret file and bind its exact SHA-256. Never
   copy the inert `validation-artifact.template.json` into the evidence path.

### C. Phase 0 and one-position supervised trial

1. Re-run the read-only preflight and retirement verification in
   `docs/V40_PRODUCTION_VALIDATION.md`; record every blocker. Do not treat
   `artifact_path_or_digest_missing` as permission to enable execution.
2. With incident responder present, enable only the approved integrated
   worker, dedicated order-read/write key and artifact window. Keep the
   original leverage, order/portfolio/daily-loss caps, first-canary worker
   disabled and independent guardian running.
3. Start with one approved signal and `max_open_positions=1`. After every
   child fill require exact position conservation and exact native MARKET
   SL75 identity/side/trigger/full quantity/no reverse. Missing, partial,
   duplicate or wrong-side protection is REVIEW, not a pass and not a reason
   to chase the next child.
4. Any ambiguous order/amendment outcome is UNKNOWN: no retry, no blind
   protective toggle, no second attempt. Stop new exposure and reconcile the
   exact origin/order/deals/stops/claim.

### D. Terminal reconciliation and evidence update

1. Finish only after the position is flat and order/deal/stop/funding history,
   immutable journal and account inventory agree. Persist every settlement ID
   exactly once; restart without duplicate POST or slot replay.
2. Update only outcomes actually observed. Keep every unobserved deferred
   field `false`. A successful entry/attached stop is not trigger execution,
   liquidation survival, trailing completion, four-slot funding or normal
   release.
3. Re-engage the kill switch, disable order API/execution, return to paper and
   remove POST capability after verified flat. Preserve all claims, incidents,
   retirements and raw evidence; never delete history to obtain another try.

### E. Expansion and release

- Four slots require a new artifact, separate owner approval and Phase 0
  rerun after the one-position trial is flat and its applicable gates pass.
- Normal production release is a separate Phase 3 decision with no deferred
  outcomes. Supervised validation never promotes the release constants.

## 5. Only the genuinely unresolved mandatory prerequisites

1. Substantive technical attestation of the exact deployed commit, strategy
   parity, native-stop request contract and emergency/rollback procedure by
   the owner or a technical reviewer. The administrative independent release-
   review approval may be replaced by explicit owner supervised-trial risk
   acceptance; normal release still requires it.
2. Fresh Stage2 row-for-row proof for the exact approved signals, including
   the CURRENT epoch and strict boundary.
3. Fresh account/CROSS-tier/equity/contract evidence and the exact unchanged
   lot plan, producing the positive modeled SL75 surplus.
4. Owner’s exact scope values: approved signal IDs, slots, gross cap, loss
   window and artifact window.
5. Emergency-recovery attestation and incident-responder acknowledgement to
   the standard the independent reviewer requires; this package supplies no
   live-drill or orphan-recovery claim.
6. Entry-time guardian/account/key/journal/lot/leverage evidence must be
   present and passing when the first permit is requested.

Not required before the first supervised one-position trial: a native-stop
trigger, live liquidation, completed trailing/delayed exit, stop-amendment
terminal reconciliation, four-slot funding reconciliation, a normal release,
or repetition of historical backtests and completed engineering reviews.
