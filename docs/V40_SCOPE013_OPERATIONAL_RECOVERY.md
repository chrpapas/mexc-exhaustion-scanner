# V40 scope-013 operational recovery (history-limited, nonauthorizing)

**Scope 013 is a new guardian incident generation. It does not clear, update,
delete or relabel scope 012 or any older incident state/outbox row. It is not
exchange certification, an entry permit or live-trading authorization.**

## Reused owner review and explicit limitation

The recovery reuses the owner-approved scope-012 review and the six evidence
SHA-256 fingerprints recorded in `docs/V40_SCOPE012_REVIEW_POLICY.md`. No new
historical export or MEXC support confirmation is requested.

The limitation is mandatory and remains unresolved:

- MEXC finished-stop/history responses do not provide the completeness metadata
  needed for an exhaustive historical census.
- `api_history_complete=False` is pinned in the recovery input.
- The required disposition is
  `SCOPE012_OWNER_REVIEWED_OPERATIONAL_RECOVERY_HISTORY_LIMITED`.
- Historical exchange absence is **not certified**. A reviewed export and
  screenshot are administrative evidence, not proof that no other venue event
  occurred.

## Exact initialization predicate

`select_thirteenth_reviewed_scope()` runs only inside the durable guardian's
exclusive PostgreSQL singleton and requires all of the following.

### 1. Explicit approvals

`T100_V40_GUARDIAN_AUDITED_ROLLOVER=true` and every operator approval from 005
through 013, including the new:

```sh
T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED=true
```

A missing predecessor approval fails closed. The flag does not reset an
existing scope.

### 2. Preserved predecessor state and delivery

Every predecessor state must still exist with its sticky critical latch. The
reviewed status/alert/revision and critical-count rules from recovery 012 remain
in force. Every scope must have zero pending notifications and zero other
critical classes.

For scope 012, counts alone are insufficient. Its critical outbox rows must be
exactly these two delivered rows, in sequence order, with no additional,
missing, altered or undelivered critical row:

| seq | code | `created_at` (UTC) | delivery |
|---:|---|---|---|
| 46 | `OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID` | `2026-12-16T02:03:37.461933+00:00` | `delivered_at` present |
| 48 | `OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID` | `2026-12-16T08:10:25.150596+00:00` | `delivered_at` present |

A later critical therefore invalidates this particular recovery review instead
of being silently included in a replay. Because the outbox sequence is global,
the selector additionally requires zero critical rows with `seq>48` in **any**
scope; this also protects the older scopes whose legacy rule allows an
open-ended historical count.

### 3. Two fresh independent current observations

The selector calls the real guardian observer twice, with a three-second pause
between calls. Each call must independently prove all of the following:

- `account_uid_bound=True`: a fresh signed `GET /api/v3/uid` with the guardian
  read-only key matches `T100_V40_ACCOUNT_UID_SHA256`;
- status `V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING`;
- flat account, two signed inventory GET bookends and hedge mode verified;
- immutable ledger provenance verified;
- independent legacy retirement archive verified with an empty failure
  predicate;
- zero unexpected positions, stops and orders, and no owned/fenced-position
  claim;
- no incident alert, no entry permission, no live authorization, zero MEXC POSTs
  and zero database writes in the observation.

The UID result is attached only to that observation. It is not reused from the
portfolio application, an earlier heartbeat, an environment assertion or a
caller-supplied readiness flag.

### 4. Nonauthorizing historical disposition

Only after those current checks does the selector call the pure
`assess_historical_review()` policy with the pinned owner review and verified
current facts. It requires:

- `historical_review_complete=True` and `operationally_recovered=True`;
- `historical_absence_certified=False`;
- `critical_latch_cleared=False`;
- `entry_allowed=False`, `live_authorization=False`, `mexc_posts=0`.

An incomplete, unexpected or authorizing disposition fails closed.

### 5. One clean new scope

Only then is scope 013 initialized through the existing incident outbox with
`AUDIT_STATUS`, `alert=False`, `revision=1` and `critical_latched=False`. The
successful selection reason is:

```text
NEW_RECOVERY_013_AFTER_REVIEWED_HISTORY_LIMITED_AND_TWO_VERIFIED_FLAT
```

If scope 013 already exists, its recognized state is returned as
`EXISTING_RECOVERY_013_SCOPE_STICKY`; no predecessor audit, fresh initialization
or latch reset is replayed. A later critical in 013 follows the ordinary sticky
incident rules.

Any approval, database-shape, exact-event, pending-delivery, identity,
inventory, ledger, retirement, observation or disposition failure raises a fixed
`V40GuardianRecovery013Halted` reason before the new scope insert. Raw SQL,
venue responses, credentials, UIDs and DSNs are never included.

## Runtime and production-gate separation

- The durable guardian selects 013 first when its approval is explicitly true,
  then retains the existing 012→004 fallback chain.
- The post gate, emergency nonflat gate and unreleased nonflat evidence adapter
  now read `ACTIVE_REVIEWED_SCOPE` from recovery 013. Their freshness, latch,
  outbox, role, read-only transaction and nonauthorizing predicates are
  unchanged.
- Historical retirement/forensic paths that intentionally pin recovery 010 are
  unchanged.
- Strategy, sizing, SL75, trailing exits, funding calculations, four-slot
  portfolio behavior, production authorization and exchange execution controls
  are unchanged.

## Operator verification (not performed by development tests)

Deploy the reviewed commit to the existing guardian with its separate
SELECT-only ledger reader and incident writer. Configure the UID pin as
`sync:false`; do not substitute the application or an order-capable key. Keep
the application's existing production permit boundary closed.

Run the bounded guardian check from the trusted environment:

```sh
python -m app.t100_v40_canary_durable_guardian --run --once
```

Require a clean new or existing scope 013, then healthy continuous heartbeats
with zero active-scope critical/pending incidents and zero MEXC POSTs. This does
not authorize the application to trade. Any new critical incident, identity
mismatch, unexpected exchange activity, inconsistent ledger, failed retirement
proof, pending alert or failed observation remains a genuine unresolved safety
condition; stop and investigate rather than replaying recovery.

The local regression suite uses synthetic SQL rows and mocked signed GETs only.
It does not contact production or MEXC, mutate the production latch, or assert
that the unresolved historical completeness limitation has been solved.
