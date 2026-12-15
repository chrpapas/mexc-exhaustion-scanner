# Four-slot emergency incident observations (2026-12-15)

**NONAUTHORIZING — offline diagnostics and synthetic tests only.**

The integrated logical guardian checks all positions but returns its first
critical fault. The separate `observe_incident_snapshot` function retains
that account-wide result and reports each active slot independently, including
unknown/submitting child counts, active stop count, and missing or inconsistent
documented stop-market fields. It has no credentials, network, SQL writes,
order dispatch, recovery state transition, or permit output. Inputs must come
from an already obtained read-only snapshot; this tool does not authenticate
them or provide a new inventory completeness certificate. A locally consistent
slot never clears an account-wide fault.

## Remaining limitations
- The existing emergency close runner is restricted to the first single-owned
  CROSS 1x pilot; it is not a four-slot emergency executor.
- Production readback on December 15 showed no logical position, child in
  SUBMITTING/UNKNOWN, native fill, finalized logical accounting, or V40
  emergency close claim. No production four-slot recovery drill is evidenced.
- The integrated guardian's aggregate coverage test does not by itself verify
  all documented stop-market semantics. This additional static report detects
  missing/contradictory fields without altering that guardian's policy. Passing
  field checks does not prove attached origin, effective aggregate volume,
  execution, liquidation survival or recovery.
- Closed historical rows sharing an active symbol now have a proposed
  exact-position-ID guardian correction in this PR. No existing incident
  latch is cleared and no production rollout is included.
- Uncertain POST outcomes remain reconciliation-only; the report never advises
  a second order. Existing operator and independent guardian procedures remain
  in effect. No actual exchange behavior, release approval or recovery
  certification is established by this change.

## Verification
Five synthetic regression cases cover simultaneous faults, account-wide orphan
halt preservation, unverified snapshots, static stop fields without execution
certification, and a partial residual with a pending child. No production
service or trading setting is modified.

## Same-symbol historical rows

A synthetic reproduction confirms that the existing guardian returns a conservation halt when a CLOSED row shares a symbol with a current, separately identified position. The incident report now adds exact-ID historical observations for this situation, including unresolved children, unmatched quantities, accounting and funding mismatches, native-fill identity, reused position IDs and active historical stops. Nine synthetic regression cases preserve the original account-wide halt. An empty issue list is not a venue closure certificate; the live guardian, permit logic and runtime are unchanged. A reviewed correction of the actual guardian policy and independently authenticated finality evidence remain separate work.

## Proposed runtime observer correction

The guardian now verifies CLOSED records separately by their stored exchange position ID. It requires zero residual quantity, reconciled child records with explicit filled quantities, no current venue position or active stop for the historical ID, matching final accounting and native-fill/funding identities, and no ID reuse across ledger rows. Zero-fill closed attempts must have no position ID or native/funding/final accounting records. The original same-symbol synthetic reproduction is updated to expect a non-authorizing observation; negative cases preserve account-wide halts. Sixteen new synthetic regression cases exercise ordering, ID collisions, unresolved records, and zero-fill attempts. This is a proposed read-only observer correction, not an authenticated historical finality certificate. It is not deployed, does not clear any durable latch, and does not change permit issuance or trading configuration.
