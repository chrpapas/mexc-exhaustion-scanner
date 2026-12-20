# V40 operational handover — retirement-compatible read-only monitoring

## Root cause and safety boundary

The deployed verifier compared `len(archives)` and `archive_count` with
`expected_archives`, where `expected_archives` included the guardian outbox count
from the earlier forensic SQL snapshot. A guardian transition between that
snapshot and the archival write snapshot made a valid committed archive fail the
predicate now reported as `ARCHIVE_COUNT_MATCHES_ORIGINAL_EVIDENCE`. Later
outbox growth alone is not a mismatch. The regression suite recreates the
committed-race shape and proves that a missing pre-retirement incident still
fails `GUARDIAN_OUTBOX_ARCHIVE_CONTINUITY`.

A second, independent incompatibility was the ordinary closed-history audit:
with EUL789 CLOSED plus retained TAG756, it required one checkpoint and one
final-accounting row because `intents_closed=1`, although EUL789 was deliberately
reconciled as `VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING`. That produced
`V40_ARCHIVED_HISTORY_ACCOUNTING_COUNT_MISMATCH` and then the guardian's
`...ARCHIVED_CLOSE_FINALITY_UNVERIFIED_HALT`.

Migration 053 grants the nine tables used by the retirement proof. The existing
closed-history audit additionally reads `t100_live_final_position_accounting`;
fenced staged monitoring reads `t100_live_executor_leases`,
`t100_live_vol30_parents` and `t100_live_vol30_children`. Migration 054 supplies
those four missing SELECT grants. Applied migrations 052 and 053 are not changed
or replayed.

The old generic `verified=false` payload cannot retroactively prove which
predicate a past process evaluated. The new readback exposes the bounded
`failure_predicate`; the archive-count race is the code-derived defect matching
all supplied production facts and is covered by a real PostgreSQL regression.
Use `--verify-guardian` below for direct production confirmation after deploy.

## Implemented classification

* **Normal strategy close:** requires the original CLOSED checkpoint, revision
  history, released reservation, fills and final accounting. No rule is relaxed.
* **Verified retired completed trade:** requires the full immutable retirement,
  claim, archive, current RELEASED reservation/CLOSED intent and matching venue
  reconciliation. It remains `VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING`; no checkpoint,
  fill, P&L or accounting record is synthesized and it does not increment the
  ordinary accounted-position count.
* **Verified retired nontrade:** requires the same independent proof, REVIEW
  intent and RELEASED reservation. It is excluded from open-position recovery
  only after verification. TAG756 retains its separate no-dispatch certificate.
* **Anything else:** unknown/unresolved intents, missing proof, altered claims,
  missing incident history, unresolved stops and unowned venue positions/stops
  remain critical and nonauthorizing.

Retirement verification binds guardian continuity to the scope stored in the
immutable archive, not to a later active recovery scope. New applies require
the guardian incident singleton, reject forensic/write-snapshot guardian or
lease drift, and require full post-commit consistency before reporting success.
Do not run apply for the already-retired EUL789 origin.

## Exact deployment procedure (MEXC GET-only; no live authorization)

### Configuration reference

The service definitions are `deploy/v40-canary-guardian.render.yaml` and
`deploy/v40-portfolio-application.render.yaml`; both retain
`autoDeployTrigger: off`. **Value status:** the tables below are the reviewed
nonsecret values in those files or explicit code defaults. A value marked
`sync:false / confirm` is intentionally not in Git and must be read from Render
before claiming deployment parity. Until the Render verification steps are
observed, these are intended values, not evidence of the current deployed state.

Services:

* `mexc-t100-v40-canary-guardian` —
  `python -m app.t100_v40_canary_durable_guardian --run`.
* `mexc-v40-portfolio-application` —
  `python -m app.t100_v40_portfolio_application --run`.
* Existing `mexc-exhaustion-scanner` remains the Stage2/candle producer. It is a
  dependency, not a deployment target of this change. Do not redeploy or change
  `mexc-standard-short-trader` for this rollout.

#### Guardian variables

| Environment variable | Reviewed current value | Supported values, effect and validation |
|---|---|---|
| `T100_EXECUTION_MODE` | `paper` | `paper` required for this observer; live is rejected. |
| `T100_LIVE_ORDER_API_ENABLED` | `false` | Must remain `false`; guardian has no POST transport. |
| `T100_LIVE_KILL_SWITCH` | `true` | Must remain `true`; independent of venue-native stops. |
| `T100_GUARDIAN_OBSERVER_ENABLED` | `true` | Required with the account scope for observation. |
| `T100_V40_CANARY_GUARDIAN_ENABLED` | `true` | Enables V40 account observation, never order authorization. |
| `T100_V40_GUARDIAN_DURABLE_ALERTS_ENABLED` | `true` | Required for durable incident/outbox and Discord delivery. |
| `T100_V40_GUARDIAN_CROSS_PROTECTION_REQUIRED` | `true` | Selects full account + owned-position monitoring and requires the separate reader. |
| `T100_V40_GUARDIAN_ACCOUNT_SCOPE` | `V40_DEDICATED` | Exact required isolated-account label. |
| `T100_V40_CANARY_GUARDIAN_INTERVAL_SECONDS` | `5` | `3`, `4` or `5`; PostgreSQL singleton prevents duplicate observers. |
| `T100_V40_GUARDIAN_READONLY_API_KEY` | `sync:false / confirm` | Separate futures-read key; minimum length and dedicated scope checked. Never use an order key. |
| `T100_V40_GUARDIAN_READONLY_API_SECRET` | `sync:false / confirm` | Secret for that GET-only key; never logged. |
| `T100_V40_ACCOUNT_UID_SHA256` | `sync:false / confirm` | 64 lowercase hex characters; each scope-013 observation independently requires signed `/api/v3/uid` to match this dedicated-account pin. |
| `T100_V40_GUARDIAN_REUSE_V40_RUNTIME_DB` | `false` | `false` requires the dedicated reader. `true` is legacy shared-runtime mode and is not approved for this recovery. |
| `T100_V40_GUARDIAN_SHARED_DB_DSN` | unset in dedicated mode | Used only by the unapproved shared-runtime mode; leave unset to prevent accidental credential substitution. |
| `T100_V40_GUARDIAN_LEDGER_READONLY_DSN` | `sync:false / confirm` | TLS PostgreSQL DSN whose actual login is exactly `t100_v40_guardian_reader`; read-only REPEATABLE READ and SELECT-only effective grants checked. |
| `T100_V40_GUARDIAN_LEDGER_CA_FILE` | `sync:false / confirm` | Absolute CA path; hostname verification and `CERT_REQUIRED`. |
| `T100_V40_GUARDIAN_INCIDENT_DB_DSN` | `sync:false / confirm` | Separate `t100_v40_guardian_incident_writer` DSN; must differ from reader/runtime/scanner DSNs. Only incident writes are allowed. |
| `T100_V40_GUARDIAN_INCIDENT_DB_CA_FILE` | `sync:false / confirm` | Absolute CA path for the incident writer. |
| `T100_V40_GUARDIAN_DISCORD_WEBHOOK_URL` | `sync:false / confirm` | HTTPS Discord webhook path validated; incidents commit before delivery attempts. |
| `T100_V40_GUARDIAN_AUDITED_ROLLOVER` | `true` | Enables reviewed scope selection, not a latch reset. `false` keeps the legacy sticky scope. |
| `T100_V40_GUARDIAN_RECOVERY_005_OPERATOR_APPROVED` | `true` | Existing reviewed predecessor approval; required for 011. |
| `T100_V40_GUARDIAN_RECOVERY_006_OPERATOR_APPROVED` | `true` | Existing reviewed predecessor approval; required for 011. |
| `T100_V40_GUARDIAN_RECOVERY_007_OPERATOR_APPROVED` | `true` | Existing reviewed predecessor approval; required for 011. |
| `T100_V40_GUARDIAN_RECOVERY_008_OPERATOR_APPROVED` | `true` | Existing reviewed predecessor approval; required for 011. |
| `T100_V40_GUARDIAN_RECOVERY_009_OPERATOR_APPROVED` | `true` | Existing reviewed predecessor approval; required for 011. |
| `T100_V40_GUARDIAN_RECOVERY_010_OPERATOR_APPROVED` | `true` | Existing reviewed predecessor approval; required for 011. |
| `T100_V40_GUARDIAN_RECOVERY_011_OPERATOR_APPROVED` | `true` | Historical retirement recovery scope; retained for the predecessor chain. |
| `T100_V40_GUARDIAN_RECOVERY_012_OPERATOR_APPROVED` | `true` | Creates 012 only after delivered history and two retired-flat observations with isolated database roles. Existing 012 remains sticky even if later set `false`. |
| `T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED` | `true` | Reuses the owner-reviewed, history-limited 012 disposition. Requires exact delivered 012 events 46/48 plus two fresh UID-bound retired-flat observations; never certifies historical absence or clears a latch. |
| `T100_V40_GUARDIAN_RECOVERY_014_OPERATOR_APPROVED` | `true` | Reviewed scope-013 HTTP-client incident recovery. Requires exact delivered scope-013 critical event seq 51, preserved predecessor history, zero pending/subsequent criticals and two fresh UID-bound retired-flat observations; creates a separate clean scope 014 without clearing any latch or certifying historical absence. |
| `T100_V40_GUARDIAN_RECOVERY_015_OPERATOR_APPROVED` | `true` | Reviewed scope-014 DB-transient incident recovery. Requires exact delivered scope-014 critical event seq 54 (`V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT`), preserved predecessor history, zero pending/subsequent criticals and two fresh UID-bound retired-flat observations; creates a separate clean scope 015 without clearing any latch or certifying historical absence. |
| `T100_V40_GUARDIAN_DB_TRANSIENT_RETRIES` | `2` | Integer `0`–`3`; fresh bounded reconnects only for connection-limit/transport failures, never auth/permission/config failures. |
| `T100_V40_GUARDIAN_TRANSIENT_INVENTORY_GET_RETRIES` | `0` (default) | Bounded integer retries for transient inventory GETs; zero disables extra retries. |
| `T100_V40_GUARDIAN_TRANSIENT_POSITIONS_RETRY_ENABLED` | `false` (default) | `true` enables only documented transient position GET retry, never auth/drift recovery. |
| `T100_V40_GUARDIAN_TRANSIENT_STOPS_RETRY_ENABLED` | `false` (default) | Same boundary for stop GETs. |
| `T100_V40_GUARDIAN_TRANSIENT_MODE_RETRY_ENABLED` | `false` (default) | `true` permits one bounded transient hedge-mode GET retry followed by the full observation. |
| `T100_V40_GUARDIAN_READONLY_ARCHIVE_AUDIT_ENABLED` | unset = disabled | Optional `true` emits one redacted historical incident summary; no recovery or authorization effect. |

#### Portfolio application variables

| Environment variable | Reviewed current value | Supported values, effect and validation |
|---|---|---|
| `PYTHON_VERSION` | `3.12.11` | Runtime Python version; project requires Python 3.12–3.13. |
| `T100_V40_PORTFOLIO_APPLICATION_ENABLED` | `true` for final monitoring | `false` idles without SQL/network connections and is the emergency disable. Use `false` during the migration stage, then `true` for final monitoring. |
| `T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED` | `true` | Required by configuration/preflight. `false` disables the worker validation path; application enable remains the final idle switch. |
| `T100_V40_ACCOUNT_PROFILE` | `DEDICATED_WEB_PILOT` | Exact required isolated V40 account profile. |
| `DATABASE_URL` | unset | Shared scanner DSN is forbidden by application isolation validation. The existing scanner keeps its own separate configuration. |
| `T100_LIVE_DATABASE_URL` | unset | Alternate shared DSN is also forbidden. |
| `T100_V40_TRADER_API_KEY` | unset | Legacy trader credentials are forbidden in this worker. |
| `T100_V40_TRADER_API_SECRET` | unset | Legacy trader secret is forbidden in this worker. |
| `T100_V40_EXECUTOR_DISABLED_WORKER` | unset / not `true` | `true` disables worker validation; do not combine with enabled monitoring. |
| `T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED` | unset / not `true` | Concurrent legacy canary worker is forbidden; use only the integrated application. |
| `T100_EXECUTION_MODE` | `paper` | Must equal `TRADING_MODE`; paper requires kill switch, order API and execution disabled. `live` is not permitted by this handover. |
| `TRADING_MODE` | `paper` | Must equal `T100_EXECUTION_MODE`. |
| `EXECUTION_ENABLED` | `false` | Paper requires `false`; the emergency disable boundary. |
| `T100_LIVE_ORDER_API_ENABLED` | `false` | Paper requires `false`; no MEXC POST is authorized. |
| `T100_LIVE_KILL_SWITCH` | `true` | Paper requires `true`. Do not confuse with cancelling existing native stops. |
| `T100_LIVE_OPERATOR_CONFIRM` | unset / not required | Only a separate future live process may use the exact risk confirmation; it has no effect in paper and is not supplied here. |
| `T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE` | `3` | Integer `1`–`5`; original exact-lot CROSS plan is unchanged. Any change requires new margin/release review. |
| `T100_V40_PORTFOLIO_MAX_ORDER_USDT` | `sync:false / confirm` | Positive decimal; must carry the frozen lot, never resize it. |
| `T100_V40_PORTFOLIO_MAX_TOTAL_USDT` | `sync:false / confirm` | Positive decimal portfolio cap; unchanged original capacity checks. |
| `T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT` | `sync:false / confirm` | Positive decimal daily-loss cap; modeled SL75 loss remains enforced. |
| `T100_V40_SIGNAL_READER_DSN` | `sync:false / confirm` | TLS DSN for `t100_v40_signal_reader`; read-only Stage2/candle/epoch access. Must be distinct from the other two DSNs. |
| `T100_V40_EXECUTOR_RUNTIME_DSN` | `sync:false / confirm` | TLS DSN for `t100_live_executor_runtime`, used for read-only ledger/preflight checks. Must be distinct. |
| `T100_V40_PORTFOLIO_WRITER_DSN` | `sync:false / confirm` | TLS DSN for the same runtime role with internal strategy-journal writes. It is not a MEXC or live permit. Must be distinct. |
| `MEXC_API_KEY` | `sync:false / confirm` | Dedicated V40 futures-read key for REST/private WebSocket; use no order-write scope for this rollout. |
| `MEXC_API_SECRET` | `sync:false / confirm` | Secret for the application read key; never logged. |
| `T100_V40_ACCOUNT_SCOPE_SHA256` | `sync:false / confirm` | 64 lowercase hex characters and exactly `sha256(MEXC_API_KEY)`; key consistency only, not account identity. |
| `T100_V40_ACCOUNT_UID_SHA256` | `sync:false / confirm` | 64 lowercase hex characters; signed `/api/v3/uid` hash must match the dedicated account pin. |
| `T100_V40_DISCORD_WEBHOOK_URL` | `sync:false / confirm` | Preferred V40 lifecycle/halt webhook. Legacy Discord webhook variables are only fallback aliases and are not configured by this Blueprint. |
| `T100_V40_PORTFOLIO_RELEASE_EVIDENCE_PATH` | `/etc/secrets/v40-four-slot-release-evidence.json` | Read-only monitoring does not create this file. A future live artifact must be genuine JSON bound to account/commit/digest and time window. |
| `T100_V40_PORTFOLIO_RELEASE_EVIDENCE_SHA256` | unset / not required | Future exact artifact digest; no environment value can substitute for independent evidence. |
| `LOG_LEVEL` | `INFO` | Operational logging only; secrets and raw SQL/venue error bodies remain redacted. |
| `RENDER_INSTANCE_ID` | Render-provided | Used as the leader holder ID, falling back to `v40-portfolio-application`; fencing token is rechecked before journal/exchange mutations. |
| `RENDER_GIT_COMMIT` | Render-provided reviewed commit | Future release artifacts must bind to this exact commit; record it during deployment. |

The REST fallback cadence is fixed at 15 seconds. Private WebSocket events only
wake reconciliation; they do not mutate strategy state directly. Stage2 and
Min30 candles must come from the restricted source role and satisfy the original
causal history/age rules. The private WebSocket preflight flag `--websocket` is a
CLI option, not an environment variable.

#### Dependency and restart order

1. Set application `T100_V40_PORTFOLIO_APPLICATION_ENABLED=false` and restart it;
   keep the scanner and independent guardian running. Apply/verify migration 054.
2. Deploy the reviewed commit to the guardian with the variables above. Its
   successful scope-011 initialization writes a new incident generation; the
   main loop then requires a second healthy revision and zero pending alerts.
3. Run `--verify-guardian` and guardian `--run --once`, then check continuous
   heartbeats and delivered Discord history before enabling the application.
4. Set both application monitoring flags `true` and redeploy/restart it on the
   same commit. Run preflight with `--once --websocket`, then start continuous
   monitoring. A Render environment change does not hot-reload the worker;
   explicitly restart/redeploy that service.
5. Do not restart the scanner or legacy trader solely for this change. If fresh
   Stage2/candles are absent, monitoring waits or halts according to the
   original rules; never insert synthetic signals or candles.

Migration 054 is additive SELECT-only DDL/grant activity. Migration 055 pins
role-local connection limits. Scope 012 is durable incident evidence. None is
rolled back by changing environment variables. See
`docs/V40_CONNECTION_ISOLATION_RECOVERY.md` for the connection budget and
scope-012 procedure.

### 1. Keep every execution control closed

Pause the portfolio application/writers for the rollout and let an existing
executor lease expire naturally. Do not edit the lease. Keep the independent
guardian running. On every V40 service retain:

```sh
T100_EXECUTION_MODE=paper
TRADING_MODE=paper
EXECUTION_ENABLED=false
T100_LIVE_ORDER_API_ENABLED=false
T100_LIVE_KILL_SWITCH=true
```

Use a dedicated MEXC key with futures read permission and no order-write
permission for read-only monitoring. The guardian must use its separate GET-only
key and `t100_v40_guardian_reader` DSN, not the executor/runtime credential.
Do not create a release artifact, change certification statuses, or set a live
operator confirmation.

### 2. Apply only reviewed migration 054

Deploy the reviewed commit with the application still disabled. From the
portfolio worker's Render Shell, supply the owner DSN through a hidden prompt:

```sh
git rev-parse HEAD   # record this exact reviewed commit
read -rs T100_V40_SCHEMA_OWNER_DSN; export T100_V40_SCHEMA_OWNER_DSN; echo
python -m app.t100_v40_schema_reconciliation --verify
```

Review the plan. With production verified through 053, the only new migration
step must be **APPLY** for
`054_v40_guardian_retirement_monitoring_grants.sql`. Existing 052/053 steps
must not be replayed. A 054 PARTIAL containing only missing expected SELECT
grants is eligible for the same idempotent APPLY (some grants may already have
been provisioned manually). Any differing grant, other PARTIAL, DRIFT, BLOCKED,
unexpected APPLY, isolation or role violation is a blocker; stop rather than
repairing populated tables.

```sh
python -m app.t100_v40_schema_reconciliation --apply \
  --confirm "RECONCILE V40 SCHEMA AND GRANTS"
python -m app.t100_v40_schema_reconciliation --verify
unset T100_V40_SCHEMA_OWNER_DSN
```

Require final `"verified": true`. Migration 054 grants only SELECT on final
position accounting, the executor lease and both legacy VOL30 tables to
`t100_v40_guardian_reader`; it grants no mutation or exchange permission.

### 3. Verify retirement through the independent role

With `T100_V40_GUARDIAN_LEDGER_READONLY_DSN` set to the dedicated guardian login,
run:

```sh
T100_V40_EUL789_FORENSIC_READONLY=true \
  python -m app.t100_v40_legacy_retirement_cli --verify-guardian
```

This mode opens one SELECT-only PostgreSQL pool and makes no MEXC request.
Require:

* `status=V40_EUL789_RETIREMENT_CONSISTENCY_VERIFIED_NONAUTHORIZING`;
* `verified=true`, `retirements=1`, `epoch_current=true`;
* `classification=PROVEN_COMPLETED_TRADE`;
* `accounting_status=VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING`;
* `claim_and_guardian_archives_intact=true`;
* `live_execution_activated=false`, `failure_predicate=null`;
* `mexc_posts=0`, `database_writes=0`, and both authorization flags false.

Any other predicate is a genuine blocker. Do not rewrite evidence, insert
accounting, rerun retirement apply or bypass the predicate.

### 4. Recover the guardian without clearing incident history

For the current owner-reviewed, history-limited scope-013 transition, follow
`docs/V40_SCOPE013_OPERATIONAL_RECOVERY.md`; the scope-012 steps below remain
the predecessor history and do not certify historical exchange absence.

Review that all historical critical Discord alerts are delivered and that the
current account is flat with no unowned stops. On the existing durable guardian
worker use the separate incident-writer and guardian-reader DSNs (not shared
executor mode), keep `T100_V40_GUARDIAN_AUDITED_ROLLOVER=true`, retain the
reviewed 005–010 approvals, and explicitly set:

```sh
T100_V40_GUARDIAN_RECOVERY_012_OPERATOR_APPROVED=true
```

Deploy the same reviewed commit to the guardian first. The existing trader's
old gate remains closed during this step. Scope 012 is created only after two
fresh flat account + immutable-ledger observations, each with independent
retirement proof. Scopes 000–010, their sticky latches and outbox rows are never
updated or deleted. If 011 already exists, its sticky incident rules apply and
the flag is not a reset.

Run one bounded check from the guardian's trusted environment:

```sh
python -m app.t100_v40_canary_durable_guardian --run --once
```

Then leave the ordinary guardian worker running. Require healthy logs with:

* `status=OBSERVER_V40_CANARY_FLAT_DOUBLE_GET`;
* `observer_detail=V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING`;
* `legacy_retirement_archive_verified=true` and an empty failure predicate;
* `critical_latched=false`, `incident_pending=0`;
* `account_flat_two_get=true`, `mexc_posts=0`, and no live authorization.

The old scope's critical latch intentionally remains true. It is historical
protection, not the active clean scope.

### 5. Start complete strategy monitoring without MEXC POST

Deploy the same commit to the portfolio application. Keep the controls in step 1
and set both application/worker flags true. Start the existing worker:

```sh
python -m app.t100_v40_portfolio_application --run
```

“Read-only” here means **MEXC GET-only/zero order POSTs**. Paper composition
uses `V40ReadOnlyMexcClient`, which forwards GETs and raises
`V40_APP_READ_ONLY_POST_FORBIDDEN` for every private POST independently of
permit configuration. The guardian still writes only its incident/outbox
records, and the paper application may write its internal fencing/strategy
journal. No MEXC mutation or live permit is enabled.
The original Stage2/VOL30/admission/four-slot sizing and capacity/CROSS/SL75/
trailing/delayed-exit/trim/WebSocket/Discord code is unchanged. Entry decisions
must end at `V40_APP_ENTRY_PERMIT_UNAVAILABLE` (or an ordinary VOL30/admission/
capacity rejection) with `order_post_may_have_occurred=false`.

Optionally run the bounded preflight and WebSocket check before continuous mode:

```sh
T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED=true \
  python -m app.t100_v40_portfolio_application --preflight --once --websocket
```

Its exchange wrapper rejects POST. For this read-only rollout require
`guardian_ready=true`, `legacy_recovery_verified=true`, the expected role and
composition fields, and `websocket_verified=true`. Missing live-release evidence
or read-only key trade-scope checks may still make the aggregate
`V40_PRODUCTION_PREFLIGHT_BLOCKED`; those are intentional live-release blockers,
not reasons to enable execution.

## Corrected defects versus independent release requirements

The implementation defects corrected here are the forensic/archive count race,
generic retirement failure reporting, active-scope coupling in archive
continuity, missing SELECT grants for independent close/staged monitoring,
inner joins that could hide damaged retirement rows, missing exclusion of the
incident writer during apply, retired history breaking fenced staged pending,
and the closed-history audit treating venue-only retirement as an ordinary
accounted strategy close.
The accompanying regressions exercise the actual guardian, recovery and
application composition paths; no original strategy formula or ordering changed.

Independent live-release requirements are deliberately unresolved and are not
runtime defects in read-only monitoring: real MEXC multi-stop/amendment/partial-
fill/WebSocket behavior, current contract/margin/SL75 evidence, the account and
commit-bound release artifact, independent release review, and the three code
certification statuses. Database-owner migration permission and Render deploy
access are operational permissions, not evidence of release readiness. None of
these requirements may be satisfied by environment flags alone.

## Conditions that still prevent recovery

Do not create or continue scope 012 when any of these is present: undelivered or
unexpected historical critical incidents; an altered old latch/state; a
non-flat/unowned account; orphan stops; hedge-mode/inventory drift; unresolved
stop amendments or legacy intents; wrong database/role/read-only isolation;
missing 054 SELECT grant; any failed retirement/hash/claim/archive predicate;
failed Discord persistence/delivery; stale guardian state; or unavailable
Stage2/candle/WebSocket dependencies. Resolve the actual condition and repeat
fresh evidence collection. The uncertified portfolio release, exchange adapter
and native-stop release statuses continue to block all live order permits by
design.

## Emergency shutdown and rollback

### Stop application activity immediately

1. On `mexc-v40-portfolio-application`, set
   `T100_V40_PORTFOLIO_APPLICATION_ENABLED=false` and restart/redeploy. A healthy
   intentional disable logs `V40_APP_DISABLED` and makes no SQL/network
   connections. Also retain `EXECUTION_ENABLED=false`,
   `T100_LIVE_ORDER_API_ENABLED=false` and `T100_LIVE_KILL_SWITCH=true`.
2. Keep `mexc-t100-v40-canary-guardian` running so venue changes and unowned
   exposure still generate durable Discord incidents. Do not suspend risk
   monitoring merely because the application is disabled.
3. If any position or stop is unexpectedly present, inspect MEXC manually. The
   shutdown flags do not close a position, cancel a native SL75, or prove flat.
   Do not invoke an emergency close or dispatch repair from this handover.

### Roll back code without destroying evidence

* Application first: disable it, then roll back to the previously reviewed
  commit if required. Keep the corrected guardian deployed during rollback
  assessment. Rolling back the guardian to the historical-audit defect will
  predictably restore its critical historical halt; that is fail-closed, not a
  reason to delete incidents or force a healthy status.
* Do not drop retirement/epoch tables, delete scope 012, clear scope 011 or 010, revoke
  claims, or edit archived rows. Migration 054 only adds a SELECT grant and has
  no data-plane rollback requirement. Reverting that grant while the corrected
  guardian is active simply disables its independent audit and must be treated
  as a protection outage.
* After any rollback, restart the affected service explicitly, verify the actual
  `RENDER_GIT_COMMIT`, and rerun read-only account/ledger checks before any
  application restart. All previous scopes and their latches remain auditable.
* A future return to monitoring uses the same commit verification, fresh
  retirement readback and healthy guardian checks above. No strategy code change
  is needed to switch between disabled and read-only monitoring modes.

### Independent live-release prerequisites (remain closed)

The controlled production validation sequence, validation artifact and exact
pass/fail criteria are consolidated in `docs/V40_PRODUCTION_VALIDATION.md`.
Real-money execution is outside this handover. It requires fresh MEXC behavior
evidence for multiple native stops, per-child stop amendment/cancel semantics,
partial fills and price protection, history/funding pagination and private
WebSocket shapes; current account/contract/margin-tier and SL75 survival review;
full strategy/release review; a genuine account- and commit-bound release
artifact and digest; and separately reviewed changes certifying
`V40_PORTFOLIO_RELEASE_STATUS`, `LIVE_ADAPTER_STATUS` and
`LIVE_NATIVE_STOP_AMENDMENT_STATUS`. Only after those independent steps could an
operator consider live flags, a POST-capable key and the explicit risk
confirmation. Recovery 011, migration 054, healthy monitoring, CI, Discord and
this configuration do not satisfy those requirements or authorize execution.
