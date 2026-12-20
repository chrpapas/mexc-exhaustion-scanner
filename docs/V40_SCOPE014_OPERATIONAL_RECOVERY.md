# V40 scope-014 operational recovery after the scope-013 HTTP-client incident

**NONAUTHORIZING. No latch is cleared, no history is deleted or relabelled, no
exchange order is submitted, and no historical MEXC completeness is certified.**

## Scope-013 incident reviewed for this generation

The active guardian generation at the time was scope 013
(`51f4e0e5ed9e092f7feccb1f73296e43551fac4e4cff6759d0f5b8b5f9bbb645`). It
recorded exactly one critical outbox event:

| seq | code | created_at (UTC) | delivery |
|---:|---|---|---|
| 51 | `OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID` | `2026-12-18T09:42:28.133034+00:00` | delivered at `2026-12-18T09:42:28.406602+00:00` |

Guardian detail: `V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_CLIENT_HALT`
(stage `FIRST_STOPS`, category `HTTP_CLIENT`; the first stops GET received an
HTTP 4xx client/contract response). The account was flat and the guardian
returned to `OBSERVER_V40_CANARY_FLAT_DOUBLE_GET` immediately after the event.
Scope 013 remains sticky with `critical_latched=true` and
`operational_recovery_status=HEALTHY_CRITICAL_HISTORY_REVIEW_REQUIRED`.
All earlier scopes and outbox rows remain unchanged.

The portfolio application also saw a `VenueReadHalted` on its next cycle at
`2026-12-18T09:42:30.496Z`, halted and was restarted by Render. There were no
logical positions and no exchange position; the subsequent cycle reports have
`order_post_may_have_occurred=false` and remain at
`V40_APP_WAIT_GENUINE_STAGE2`. The signed GET endpoints used by the guardian
and application were verified returning HTTP 200 / `success=true` during the
review.

## Exact initialization predicate for scope 014

`select_fourteenth_reviewed_scope()` runs only inside the durable guardian's
exclusive PostgreSQL singleton and requires all of the following:

1. `T100_V40_GUARDIAN_AUDITED_ROLLOVER=true` and every explicit operator
   approval from 005 through 014, including
   `T100_V40_GUARDIAN_RECOVERY_014_OPERATOR_APPROVED=true`.
2. Every predecessor scope 002–012 still exists with its sticky critical
   latch and the exact reviewed critical counts/rows, including the exact
   delivered scope-012 rows 46 and 48.
3. Scope 013 still exists with `critical_latched=true`, `last_alert=false`,
   `last_status` in the recognized healthy/historic states, revision >= 2,
   exactly one critical outbox row (seq 51, exact code, severity, timestamp and
   delivery), zero pending notifications in every reviewed scope, and zero
   critical rows with `seq>51` in any scope.
4. Two fresh independent observations, with a 3-second pause, each prove:
   pinned-UID signed `GET /api/v3/uid` match; healthy retired flat account;
   immutable-ledger provenance; retirement archive verified; zero unexpected
   positions, stops, orders or owned/fenced-position claims; no incident alert;
   no entry or live authorization; zero MEXC POSTs and database writes.
5. Scope 014 is initialized once through `GuardianIncidentOutbox` with
   `AUDIT_STATUS`, `alert=false`, `revision=1` and `critical_latched=false`.
   The successful reason is
   `NEW_RECOVERY_014_AFTER_REVIEWED_SCOPE013_CRITICAL_AND_TWO_VERIFIED_FLAT`.
   If scope 014 already exists, its sticky state is returned as
   `EXISTING_RECOVERY_014_SCOPE_STICKY`; a later critical in 014 is never
   replayed or reset.

The earlier scope-012 history-limited limitation remains in force and is not
re-certified by this recovery. The active flat, emergency-nonflat and
unreleased-nonflat gates now read `ACTIVE_REVIEWED_SCOPE` from recovery 014;
the legacy retirement forensic path remains pinned to its historical scope.
Strategy, sizing, SL75, trailing, funding and four-slot behavior are unchanged.

## Operator verification (after deployment)

Deploy the reviewed commit to the guardian and application, ensure approval
014 and the predecessor approvals 005–013 are true, and verify the guardian
reports the new scope and `HEALTHY_NO_LATCH`. Re-run the read-only preflight
before considering entries. Any new critical, identity mismatch, unexpected
exchange activity, inconsistent ledger, failed retirement proof, pending alert
or failed observation remains a genuine unresolved safety condition; stop and
review rather than replaying recovery.

## Scope-014 resilience policy

The guardian and application now treat pure exchange transport/rate-limit
failures as degraded freshness rather than permanent safety incidents:

- Signed GETs retry only clearly transient classes with fresh signatures and
  bounded backoff: timeout/network, HTTP 408/429/5xx, and MEXC API codes
  500/501/510/604/801. Auth/permission, unknown API codes, HTTP 400/404/409/422
  contract responses without a recognized transient code, schema faults and
  inventory/identity/ledger inconsistencies are never retried.
- Non-2xx response bodies are parsed only for fixed status/API classification;
  raw response text is never logged or stored, and exact fixed HTTP status
  classes (e.g. `HTTP_400`, `HTTP_404`, `HTTP_429`, `API_RATE_LIMIT`) appear
  in the safe observer detail.
- A transient exchange failure in the guardian marks the observation degraded
  (entries remain blocked by the post gate) but does not set the sticky
  `critical_latched`; two fresh healthy observations restore `HEALTHY_NO_LATCH`.
- Identity, inventory/ownership, protection, ledger/retirement, schema and
  unclassified failures remain sticky critical incidents requiring an explicit
  reviewed recovery scope.
- The integrated application client uses the same bounded transient GET retry
  policy, and both guardian and application add small loop jitter to reduce
  synchronized request bursts.
