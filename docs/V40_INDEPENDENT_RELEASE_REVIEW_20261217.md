# V40 independent release review — 2026-12-17

**NONAUTHORIZING. No production artifact is installed or approved. No exchange
outcome is certified by this review.**

Production baseline reviewed: `69e13a5c5b217402f5d4119e80567b250450d6fd`.
PR #177 is merged/deployed; migrations 056 and 057 are reported applied and
verified. The independent-release decision remains pending.

## 1. Guardian incident recovery (scope 012)

### Root causes supported by repository evidence

1. **Runtime-role connection exhaustion.** The 2026-12-13 incident was
   `FATAL: too many connections for role "t100_live_executor_runtime"`.
   Overlapping workers consumed the role limit of four. The dedicated
   `t100_v40_guardian_reader` was not being used by the deployed guardian.
2. **Historical same-symbol conservation fault.** A CLOSED logical row sharing
   a symbol with a current, separately identified position could be assessed
   against the later trade rather than its own exchange position ID, producing
   a conservation halt. The same-symbol historical-row correction uses exact
   position identity instead of symbol identity.

### Corrections present and tested

- `055_v40_guardian_connection_isolation.sql` fixes per-role limits of 4/2/2;
  the guardian uses separate read-only and incident-writer roles and the
  application writer pool is capped at one connection.
- `t100_v40_guardian_recovery_012.py` requires delivered predecessor history,
  two fresh flat account + immutable-ledger observations and retirement proof.
  Scope 011 and older outbox rows remain sticky and are not cleared.
- `app/t100_v40_logical_guardian.py` checks CLOSED rows by exact exchange
  position ID, zero residual quantity, reconciled children, final accounting,
  native-fill/funding identities, no ID reuse and no active stop for that
  historical ID. Zero-fill closed attempts must have no position ID or
  native/funding/final accounting records.
- `app/t100_v40_guardian_operational_recovery.py` adds an advisory operational
  status only: degraded database/exchange connectivity, incident review,
  healthy-with-history, healthy-no-latch or delivery-pending. It never clears
  an incident latch and unknown categories fail closed.

Local guardian regression after bringing the correction onto the production
baseline: **174 tests passed**, including scope-012 recovery, same-symbol
history, post-gate and durable guardian behavior.

### Not established here

The actual December 16 incident rows/outbox are not present in this checkout.
I therefore cannot independently certify the precise two incident payloads,
their delivery timestamps or that no new critical incident occurred. Required
production evidence is the scope-012 incident-state/outbox readback and fresh
flat observations. Preserve those immutable rows; do not unlatch or delete
history to claim recovery.

## 2. Consolidated implementation evidence

| Area | What is genuinely supported | What remains unverified |
|---|---|---|
| Strategy/replay | Current-baseline application replay reproduces frozen decision/count/accounting shape; exact reconciliation covers all 108 positions and all 67 quantity differences, with a `-0.0000058013098` USDT residual. | Exact full-path parity is not live venue certification and no new backtest is needed. Independent acceptance of the tolerance is still an attestation decision. |
| Stage2 | Fail-closed execution-epoch behavior, missing/duplicate/invalid/future epoch tests, strict `p2_at > activated_at`, bounded ordered intake and 49 causal bars. Production was reported to have exactly one CURRENT epoch with no live activation timestamp. | Actual production `t100_p2_signals` row-for-row selection for a new exact approved signal. No new Stage2 signal is required for the existing implementation evidence. |
| Native-stop request contract | Documented request/GET fields, full-volume/static checks, exact `change_plan_price` body, durable SUBMITTING, one-attempt/no-retry and redacted UNKNOWN. | Live position-stop ID mapping, full-volume acceptance, ACK meaning, amendment/cancel/terminal lifecycle, entry-to-stop atomicity and trigger execution. |
| Emergency recovery | Immutable one-time claims, deterministic child OIDs, exact fill/deal reconciliation, atomic funding/final accounting, lease acquisition, partial/residual supervision, unresolved-order blocking, restart idempotence and three-peer preservation. Migrations 056/057 applied and CI green. | Real close payload acceptance, partial fills, stop-trigger races, funding parity, genuine restart/concurrent-worker drills and an isolated running emergency worker with incident-responder acknowledgement. |
| Integration tests | **150 affected recovery tests**, **10 schema reconciliation tests**, **6,174 offline tests + 1,413 subtests**, PR #177 CI 10/10. | Tests and isolated venue behavior are not MEXC execution certificates. |
| Guardian | **174 guardian tests passed** after the operational-recovery correction. | Current production incident-state/outbox and flat-account readback. |

## 3. Nonauthorizing artifact draft

`docs/evidence/v40-supervised-validation-draft-20261217.json` uses the existing
`t100-v40-four-slot-supervised-validation-evidence/v1` schema and production
commit `69e13a5`.

- Owner-declared supervised-validation scope fields are `true` only because the
  account owner explicitly accepted supervised-trial risk.
- Every substantive attestation that lacks production evidence is `false`.
- The five deferred exchange-outcome fields are `false`.
- `approved_signal_ids` is empty; no exact Stage2 signal is approved.
- Account scope/UID hashes and the 0/1 timestamps are placeholders for offline
  schema parsing only. `0.01` surplus/gross values are placeholders, not a
  margin model or a cap.
- `tests/test_v40_validation_draft_20261217.py` proves the schema loads but the
  review fails with the expected missing substantive fields and approved signal
  IDs. It must never be copied to
  `T100_V40_PORTFOLIO_RELEASE_EVIDENCE_PATH`.

### Genuinely missing before any real artifact

1. An exact approved current Stage2 signal, its 49 causal bars and row-for-row
   ordering/epoch proof.
2. Candidate-specific current CROSS tiers, equity, contract specs and a positive
   independently modeled SL75 collateral surplus at the unchanged lot/leverage.
3. Current account/key/guardian/journal/depth evidence and the exact owner-
   approved slots, gross cap, loss window and artifact window.
4. Emergency-responder acknowledgement and an honest emergency attestation;
   no live drill or orphan recovery is claimed.
5. Independent acceptance of strategy/Stage2/native-stop/emergency evidence and
   the actual deployed-SHA/digest/account binding.
6. Genuine exchange outcomes for the five deferred fields. They stay `false`
   until observed.

## Disposition

- **Complete without a new Stage2 signal:** guardian corrections and tests,
  consolidated implementation review, and a structurally valid but deliberately
  incomplete nonauthorizing draft.
- **Not complete:** production authorization, independent release approval,
  CROSS-margin verification, exact signal approval, live native-stop/emergency
  outcomes and final artifact installation.
