# V40 guardian PostgreSQL connection isolation and scope-012 recovery

## Confirmed infrastructure defect

At 2026-12-13 21:10:25 UTC, PostgreSQL rejected a guardian connection with
`FATAL: too many connections for role "t100_live_executor_runtime"`. Overlapping
rolling workers exhausted that role's `CONNECTION LIMIT` of 4. The dedicated
`t100_v40_guardian_reader` existed but was not used by the deployed guardian.
This is not a MEXC, account, strategy or retirement failure.

## Permanent correction

* Shared guardian/runtime database mode is now forbidden. Set
  `T100_V40_GUARDIAN_REUSE_V40_RUNTIME_DB=false`; do not configure
  `T100_V40_GUARDIAN_SHARED_DB_DSN`. The guardian ledger pool uses only
  `T100_V40_GUARDIAN_LEDGER_READONLY_DSN` and the incident writer uses only
  `T100_V40_GUARDIAN_INCIDENT_DB_DSN`. DSNs, CA files, API keys and Discord
  webhooks remain `sync:false` secrets.
* Every portfolio application writer pool is capped at one runtime connection.
  The signal-reader, guardian-reader and incident-writer pools remain capped at
  one each. A one-connection pool serializes SQL and does not change decisions.
* Migration `055_v40_guardian_connection_isolation.sql` pins:
  * `t100_live_executor_runtime CONNECTION LIMIT 4`;
  * `t100_v40_guardian_reader CONNECTION LIMIT 2`;
  * `t100_v40_guardian_incident_writer CONNECTION LIMIT 2`.

### Rolling-deployment budget

| Phase | Executor runtime | Guardian reader | Incident writer |
|---|---:|---:|---:|
| Old application + new application | 1 + 1 = 2 | 1 + 1 = 2 | 1 + 1 = 2 |
| New application + preflight after old stops | 1 + 2 = 3 (one free) | only as needed | only as needed |
| Hard role limit | 4 | 2 | 2 |

Do not run preflight while both application instances are active: its ledger and
writer pools would consume two more runtime slots. Stop the old application,
verify its connections drained, then run preflight beside the new instance.
PostgreSQL `max_connections` and total server count alone do not prove a role has
headroom; limits are enforced per role.

## Sanitized transient handling

`T100_V40_GUARDIAN_DB_TRANSIENT_RETRIES` defaults to `2`, allowing at most three
fresh attempts. Supported values are `0`–`3`. Backoff is capped at 0.5, 1.0 and
2.0 seconds. Every pool/client closes before the next attempt. The incident
writer uses the same bounded initial-connection policy.

| Status | Meaning and action |
|---|---|
| `V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT` | Role-local connection exhaustion. Retry only within the bound; if persistent, drain the overlapping application instance and review role budgets. |
| `V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT` | Documented connection/transport failure. Fresh bounded reconnect only. |
| `V40_GUARDIAN_DB_AUTHENTICATION_HALT` | Authentication/identity failure. No retry; correct credentials or role mapping. |
| `V40_GUARDIAN_DB_ROLE_OR_PERMISSION_HALT` | Role/grant/read-only-isolation failure. No retry; restore least-privilege grants. |
| `V40_GUARDIAN_DB_RETRY_CONFIG_INVALID` | Retry value is not an integer 0–3. No database request is made. |
| `V40_GUARDIAN_SHARED_RUNTIME_DB_FORBIDDEN` | Shared-runtime mode was requested. No shared connection is made. |

Driver messages, DSNs, role names, SQL and account data are not emitted. Venue
GET retry policies remain separate and unchanged. No authentication, permission,
SQL, strategy or configuration error is retried.

## Reviewed owner migration

Deploy the reviewed commit with application activity disabled and verify the
schema plan before applying it:

```sh
read -rs T100_V40_SCHEMA_OWNER_DSN; export T100_V40_SCHEMA_OWNER_DSN; echo
python -m app.t100_v40_schema_reconciliation --verify
python -m app.t100_v40_schema_reconciliation --apply \
  --confirm "RECONCILE V40 SCHEMA AND GRANTS"
python -m app.t100_v40_schema_reconciliation --verify
unset T100_V40_SCHEMA_OWNER_DSN
```

With production verified through 054, only 055 should be new. PARTIAL is accepted
for this migration only when some expected limits are missing or unset (`-1`);
a conflicting value, other drift, BLOCKED step or isolation violation stops the
rollout. The migration is idempotent and changes no table, order, strategy state
or incident row. Final output must be `"verified": true`.

Confirm effective values without printing any DSN:

```sql
SELECT rolname,rolconnlimit FROM pg_roles WHERE rolname = ANY (ARRAY[
  't100_live_executor_runtime','t100_v40_guardian_reader',
  't100_v40_guardian_incident_writer'
]);
-- expected: 4, 2, 2
```

## Audited scope-012 recovery

Scope 011 and every earlier incident/outbox row remain unchanged. Deploy the
corrected guardian first, with dedicated roles and
`T100_V40_GUARDIAN_RECOVERY_012_OPERATOR_APPROVED=true` in addition to the
reviewed 005–011 approvals and `T100_V40_GUARDIAN_AUDITED_ROLLOVER=true`.

Scope 012 is created only after exact delivered predecessor history and two fresh
flat account + immutable-ledger observations with independent retirement proof.
If it already exists, its sticky incident rules apply and the flag is not a
reset. Do not delete or unlatch scope 011 to force recovery.

```sh
python -m app.t100_v40_canary_durable_guardian --run --once
```

Require `OBSERVER_V40_CANARY_FLAT_DOUBLE_GET`, no active critical latch, zero
pending incidents, independent retirement proof, and zero MEXC POSTs. Then leave
the ordinary guardian running. Deploy the application with its one-connection
writer pool and restore read-only monitoring. Run preflight only after the old
application has stopped and drained.

## Persistent-exhaustion emergency action

1. Set `T100_V40_PORTFOLIO_APPLICATION_ENABLED=false` and restart the
   application to drain runtime connections. Do not retry indefinitely.
2. Keep the independently connected guardian active for account observation and
   Discord incidents. Check MEXC manually if any position/stop exists; a database
   outage never proves flatness.
3. Verify old/new pool counts and role limits. Restore one instance at a time,
   then repeat the read-only guardian and account checks.
4. If recovery is not clean, keep execution disabled and preserve all incident
   evidence. No scope deletion, latch reset, live authorization or strategy
   change is part of this procedure.

## Verification evidence

`tests/test_t100_v40_guardian_connection_limits_postgres.py` uses disposable
PostgreSQL with the real role limits: four runtime connections exhaust the
runtime role while two guardian-reader and two incident-writer connections still
succeed independently. Further guardian-role connections fail at their own
limits, and a bounded runtime retry succeeds after one slot is released. Schema
tests verify 055, partial missing-limit adoption and conflicting-limit halts.
These tests never contact production or MEXC.
