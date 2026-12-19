# V40 scope-015 operational recovery after the scope-014 DB-transient incident

**NONAUTHORIZING. No latch is cleared, no history is deleted or relabelled, no
exchange order is submitted, and no historical MEXC completeness is certified.**

## Scope-014 incident reviewed for this generation

The active guardian generation at the time was scope 014
(`608a5d27e861f8c300bf22e72c8e0e48f2a129fc756168f4d7180b539c9762d0`). It
recorded exactly one critical outbox event:

| seq | code | created_at (UTC) | delivery |
|---:|---|---|---|
| 54 | `OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID` | `2026-12-19T00:49:18.837018+00:00` | delivered at `2026-12-19T00:49:19.119421+00:00` |

Guardian detail: `V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT`
(operational recovery status `DEGRADED_DATABASE_CONNECTIVITY`). The guardian's
bounded database connection retries were exhausted across observations at
`00:49:19Z`, `00:49:53Z` and `00:50:27Z`; the next observation at
`00:51:01Z` returned to `OBSERVER_V40_CANARY_FLAT_DOUBLE_GET` with
`legacy_retirement_archive_verified=true`, but the critical latch is
intentionally sticky. Scope 014 remains sticky with `critical_latched=true`
and `operational_recovery_status=HEALTHY_CRITICAL_HISTORY_REVIEW_REQUIRED`.
All earlier scopes and outbox rows remain unchanged.

No order, position, stop, or account mutation was involved: the guardian
reports `mexc_posts=0`, `trading_database_writes=0`; the account remained flat.

## Exact initialization predicate for scope 015

`select_fifteenth_reviewed_scope()` runs only inside the durable guardian's
exclusive PostgreSQL singleton and requires all of the following:

1. `T100_V40_GUARDIAN_AUDITED_ROLLOVER=true` and every explicit operator
   approval from 005 through 015, including
   `T100_V40_GUARDIAN_RECOVERY_015_OPERATOR_APPROVED=true`.
2. Every predecessor scope 002–012 still exists with its sticky critical
   latch and the exact reviewed critical counts/rows, including the exact
   delivered scope-012 rows 46 and 48.
3. Scope 013 remains sticky with `critical_latched=true`, its exact reviewed
   state and critical row 51 still delivered, and zero pending notifications.
4. Scope 014 still exists with `critical_latched=true`, `last_alert=false`,
   `last_status` in the recognized healthy/historic states, revision >= 2,
   exactly one critical outbox row (seq 54, exact code, severity, timestamp and
   delivery), and zero pending notifications in every reviewed scope.
5. There are zero critical rows with global `seq>54` in any scope.
6. Two fresh independent observations, with a 3-second pause, each prove:
   pinned-UID signed `GET /api/v3/uid` match; healthy retired flat account;
   immutable-ledger provenance; retirement archive verified; zero unexpected
   positions, stops, orders or owned/fenced-position claims; no incident alert;
   no entry or live authorization; zero MEXC POSTs and database writes.
7. Scope 015 is initialized once through `GuardianIncidentOutbox` with
   `AUDIT_STATUS`, `alert=false`, `revision=1` and `critical_latched=false`.
   The successful reason is
   `NEW_RECOVERY_015_AFTER_REVIEWED_SCOPE014_CRITICAL_AND_TWO_VERIFIED_FLAT`.
   If scope 015 already exists, its sticky state is returned as
   `EXISTING_RECOVERY_015_SCOPE_STICKY`; a later critical in 015 is never
   replayed or reset.

The earlier scope-012 history-limited limitation remains in force and is not
re-certified by this recovery. The active flat, emergency-nonflat and
unreleased-nonflat gates now read `ACTIVE_REVIEWED_SCOPE` from recovery 015.
Strategy, sizing, SL75, trailing, funding and four-slot behavior are unchanged.

## Operator verification (after deployment)

Deploy the reviewed commit to the guardian and application, ensure approval
015 and predecessor approvals 005–014 are true, and verify the guardian
reports the new scope and `HEALTHY_NO_LATCH`. Re-run the read-only preflight
before considering entries. Any new critical, identity mismatch, unexpected
exchange activity, inconsistent ledger, failed retirement proof, pending alert
or failed observation remains a genuine unresolved safety condition; stop and
review rather than replaying recovery.

This recovery is intentionally separate from the per-order leverage correction
so each change can be reviewed independently.
