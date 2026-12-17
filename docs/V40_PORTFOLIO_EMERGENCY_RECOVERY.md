# V40 four-slot emergency close and orphan-position recovery

**Implementation note: no production emergency outcome is certified here. No
new entry, normal release, adapter certification or native-stop amendment
certification is enabled.**

## PR review boundary (#169–#176)

- #169–#175 added REVIEW monitoring, inventory comparison, terminal record
  validation, exact recorded fill evidence and atomic final accounting. They
  deliberately stop at read-only evidence.
- #176 is an isolated rehearsal of that read-only evidence path. It does not
  submit an emergency order or transition REVIEW to CLOSED.
- This change completes the execution/finalization path without changing the
  frozen strategy, four slots, SL75, sizing, exits or release constants.

## Architectural conflict and resolution

Ordinary `V40ProductionPermitProvider.__call__(management=True)` requires an
exact `ENTERING/OPEN/CLOSING` row and completed
`emergency_exit_and_orphan_position_recovery_verified` evidence. A REVIEW close
therefore could not be authorized before the recovery it was supposed to
perform.

The new recovery-only path resolves that without weakening the normal path:

- `V40FourSlotEmergencyRecoveryEvidence` retains current account ownership,
  guardian/outbox, immutable journal/fencing, API-key scope and owner approval.
- `review_release_artifact(..., for_emergency_recovery=True)` excludes only the
  completed-recovery attestation for this bounded action. Every other
  substantive artifact field and the supervised-validation schema remain
  required.
- `emergency_recovery_permit()` returns `management_only=True` and
  `supervised_validation=True`; it cannot open a position and is rechecked by
  `require_certified_transport_permit`.
- Ordinary management and normal release still require the completed-recovery
  attestation and independent release review.

## Durable execution design

`migrations/056_v40_portfolio_emergency_close.sql` adds one immutable claim per
logical position and the `emergency_close` child kind.

1. The target must be REVIEW with exact durable position identity. A fully
  protected target uses normal management, not the emergency path. Every peer
  must retain exact position/stop identity and full native protection.
2. `V40EmergencyApproval` requires `ACCOUNT_OWNER`, a 64-hex runbook reference,
  an approval timestamp within 15 minutes and the exact REVIEW reason. An
  existing claim needs no new approval; it is reconciled only.
3. Claim + `SUBMITTING` child commit atomically before any POST. The child OID
  is deterministic: `v40x<signal_id>c<next-exit-index>`. The claim stores the
  approval and exact pre-close position/stop baseline for restart-safe peer
  comparison. Immutable triggers prevent update/delete.
4. After a fresh UID bookend, leader fence and legacy-recovery check, the
  recovery-specific permit is required. Critical target/peer fields are
  compared again (PnL drift is ignored). Only then may one exact-position
  market CLOSE_SHORT be attempted.
5. Any error, timeout, cancellation or ambiguity is never retried. The existing
  external OID is read back; the same child is marked RECONCILED or UNKNOWN.
  The standalone CLI acquires the leader lease itself; a fresh application
  instance cannot rely on a prior normal cycle.
6. Partial fills are persisted as exact order/deal evidence only. The logical
  row remains REVIEW, no accounting row is created and the slot is not
  released. No second close is allowed without a new, exact supervised
  residual approval.

## Verified finalization

`app/t100_v40_portfolio_emergency_recovery.py` requires all of the following
before changing state:

- final order identity, side, position, mode, volume and exact deal set;
- append-only immutable fill-set persistence, idempotent on replay;
- target absence with every peer position/stop unchanged and no unrelated open
  orders;
- exact closed-position record (`state=3`, `closeVol` equal to the logical entry
  quantity, `holdVol=0`, positive close price/time and finite economics);
- complete funding history with the persisted total equal to venue `holdFee`;
- only then `REVIEW -> CLOSED` and the existing atomic funding/final accounting
  (`V40LogicalAccounting.finalize`).

The REVIEW -> CLOSED transition, funding rows and final accounting row commit
in **one** role-verified transaction (`finalize_emergency_close`). A failure
rolls back every write, so a slot is never released before accounting commits.
A subsequent invocation or restart returns `ALREADY_CLOSED` and never posts
again. If final accounting cannot complete, the closed row remains available to
the existing idempotent accounting path; no close is repeated.

## Operator-supervised residual recovery

A partial close is not a license for another attempt. The residual procedure is
a new, separately approved action, not a retry:

1. Reconcile the original partial order and require its final order/deal state.
   If any newer emergency child is SUBMITTING or UNKNOWN, no older partial can
   be used for a new residual approval; only that exact newer OID may be
   reconciled.
2. Require the venue residual quantity to equal `planned - filled` exactly and
   the peer inventory/protection to be unchanged.
3. Obtain a new `V40ResidualApproval` with the exact residual index, quantity,
   prior close order ID, REVIEW reason, owner and runbook reference. An index
   mismatch or quantity mismatch blocks before any POST.
4. Create a distinct immutable residual claim and deterministic child OID
   (`emergency_residual`), then repeat the same identity, authorization,
   pre/post inventory and one-POST rules. Each later partial requires another
   explicit approval; there is no automatic next attempt.
5. Finalize only when the whole original position is closed and the terminal
   record/funding verify, using the same atomic accounting transaction.

CLI:

```sh
python -m app.t100_v40_portfolio_application \
  --emergency-residual v40l<exact-signal-id> \
  --approval-reference <sha256-of-reviewed-recovery-runbook> \
  --residual-index 1 \
  --residual-contracts <exact-remaining-contracts> \
  --residual-of-order-id <previous-close-order-id>
```

Omitting approval permits only reconciliation of an existing residual claim.

## Isolated lifecycle regression

`tests/test_t100_v40_portfolio_emergency_recovery.py` runs real PostgreSQL and
the signed isolated venue with four protected positions:

- full close with funding/final accounting and three unchanged peers;
- partial fill persisted as evidence only, no slot release and no retry;
- timeout after execution, restart reconciliation by the same external OID;
- timeout before execution, no fill and no retry;
- fresh-application leader-lease acquisition and lease-conflict refusal;
- accounting failure rollback with REVIEW/slot preserved, then restart completion;
- supervised residual completion, repeated partial residuals requiring new
  approval, and restart authorization/identity-drift refusals;
- immutable claim/baseline and idempotent already-closed behavior.

`tests/test_t100_v40_emergency_recovery_permit.py` additionally proves that the
recovery path works without completed-recovery certification while ordinary
management still requires it, and that guardian, strategy, Stage2, margin and
native-stop prerequisites are not waived.

## Operator invocation

Only after current supervised-validation evidence, guardian and preflight are
valid, and the incident responder is present:

```sh
python -m app.t100_v40_portfolio_application \
  --emergency-recover v40l<exact-signal-id> \
  --approval-reference <sha256-of-reviewed-recovery-runbook>
```

Optional `--approved-at-ms` supplies the approval time; otherwise the current
executor clock is used. The approval is for one exact REVIEW logical row and is
stored durably. For an existing claim, omit the reference to perform GET-only
reconciliation; no second approval or close is possible.

The normal supervised-validation live controls, exact caps, dedicated account,
separated SQL roles and release evidence are still required. This command does
not promote a release or enable a normal trial.

## Still unverified in production

- Real MEXC acceptance of the exact close payload and full/partial fills,
  including the separately supervised residual procedure.
- Real native-stop behavior and any close that races a stop trigger.
- Venue closed-position and funding-history parity on the dedicated account.
- Actual account inventory with three unaffected peer positions.
- A genuine timeout/restart, standalone-CLI lease acquisition and
  concurrent-worker recovery drill.
- An isolated running emergency worker and incident-responder acknowledgement.

Those items require dated production evidence. The implementation and isolated
tests do not establish them and no emergency recovery certification is asserted.
