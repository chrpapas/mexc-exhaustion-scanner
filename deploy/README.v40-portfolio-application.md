# V40 Four-Slot Portfolio Application — Operator Runbook

Strategy: frozen `V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID` (parameters unchanged).
Entry point: `python -m app.t100_v40_portfolio_application --run`
Blueprint: `deploy/v40-portfolio-application.render.yaml` (separate, `autoDeployTrigger: off`).

**Status: integrated and tested against isolated fixtures; NOT released for real
orders.** Real exchange mutation is impossible from this repository: the code's
release statuses (`V40_PORTFOLIO_RELEASE_STATUS`, `LIVE_ADAPTER_STATUS`,
`LIVE_NATIVE_STOP_AMENDMENT_STATUS`) are uncertified. The production provider now
collects strict independent/current evidence and calls the existing issuer, but
those unchanged code gates still make every permit request fail closed.

## 1. What one cycle does (frozen chronological order)

| Step | Behaviour |
|---|---|
| Fencing | the existing executor leader lease (`t100_live_executor_leases`, same lease as the legacy coordinator): a second instance reports `V40_APP_LEADER_LEASE_HELD` and never mutates; the fencing token is re-checked before any durable entry/trim write and before EVERY exchange POST |
| Account guard | signed `GET /api/v3/uid` == `T100_V40_ACCOUNT_UID_SHA256`, bookended at cycle start, immediately before planning/POST and at cycle end; hedge mode; every venue position/stop owned by an open logical position; no logical position in REVIEW |
| 1. Exits | every logical position is reconciled EVERY cycle (stop-outs between candles); then every completed Min30 candle, checked for interior gaps and missing trailing candles (pending within 120 s of the close, halt after), through the frozen `propose_next_completed_bar` (one trailing state; SL75, trail at 14 %, gap 0.5 pp); all child stops amended to one level and re-verified |
| 2. Accounting | funding settlements persisted exactly once by venue identity after two complete, strictly paginated passes; final accounting row once per closed logical position (close price, realised, fees, funding == venue holdFee) |
| 3. Risk plan | frozen prior-close shock-buffer plan over every held position, largest-first with deterministic symbol ties; planned fractions are preserved while delayed exits execute |
| 4. Delayed exits, then trims | pending residuals cover first, then planned trims apply to remaining inventory, exactly as `replay_v12.risk_open`; both use integer lots/dust rules and the shared 5 % turnover quota. Native fills are included from their durable journal; once a normal exit is recognized, remaining stops are cancelled and verified so a pending residual is not over-covered. OPEN-position trims still require exact post-trim stop coverage, otherwise escalate before POST |
| 5. Entry | genuine Stage2 via the restricted reader role, frozen order and shared rejection queue, consumed signals never re-admitted, durable VOL30/capacity/duplicate/admission rejection identities survive restart, frozen `admission` with same-bar quota usage, integer lots (an unquantizable lot is a frozen rejection), child split, risk limits, observed leverage evidence (account short-CROSS setting, account risk tier, contract and country limits, bookended margin and identity), exact-lot CROSS plan, displayed depth, typed permit → executor (aggregate protection verified after EVERY child) |
| Events | private WebSocket (existing `observe_private_ws`): verified position/stop/fill events, de-duplicated, stale ones dropped, wake an immediate REST cycle; disconnects degrade to REST-only with a full resync after reconnect; WebSocket data never changes state |
| Notices | Discord (`T100_V40_DISCORD_WEBHOOK_URL`) for entries, closes, residual exits, trims, amendments, REVIEW, halts |

## 2. Database schema and grants (owner, idempotent)

Production operator evidence reported on 2026-12-11: PostgreSQL 17.12,
database `mexc_exhaustion`, owner `mexc_scanner`, with migrations and grants
through `050_v40_native_stop_fills.sql` applied and the reconciliation verifier
returning `"verified": true`. This is operator-supplied production evidence,
not an action performed by the offline tests. This change adds
`051_v40_guardian_logical_position_grants.sql` (SELECT-only logical-ledger grants
to the existing guardian reader), which must be reviewed/applied before the
logical guardian can use its dedicated role. Always take a fresh `--verify`
before deployment; do not rerun adopted create-only migrations or let the
scanner reach an unreconciled `Database.migrate()` state.

Use the reconciliation procedure `app/t100_v40_schema_reconciliation.py`
(owner DSN only from `T100_V40_SCHEMA_OWNER_DSN`, never a flag):

1. `python -m app.t100_v40_schema_reconciliation --verify` - read-only
   (`READ ONLY, REPEATABLE READ`). Compares the live catalog with the pinned
   per-step expected catalog `deploy/v40_schema_expected_catalog.json`
   (tables, view definitions, column types/nullability/defaults, valid indexes,
   constraints, function identity/properties, complete/enabled triggers, and
   grant options of the five V40 roles). Source hashes pin every migration and
   operator grant body. Production order includes the signal-reader baseline
   before 045 and runtime/journal grants last. Only complete, reviewed V40
   DDL/grant migrations 031–047 and the four explicitly SHA-pinned create-only
   migrations 027–030 are adoptable: unrecorded `PRESENT` -> **RECORD**
   without re-running SQL. Wholly `ABSENT` -> **APPLY**. `PARTIAL`,
   `RECORDED_DRIFT`, unprovable DML-only steps, and `BLOCKED` -> **HALT**; the tool
   never replays a migration against populated data to attempt repair. Effective
   privilege checks reject runtime scanner reads, reader writes (including PUBLIC
   or inherited grants), unsafe role attributes, and reader CREATE privileges.
2. Review the JSON plan. After the reported commissioning through 050, the
   only new action should be APPLY for 051, followed by `"verified": true`.
   Any new HALT, BLOCKED, PARTIAL, drift or isolation violation stops the
   deployment for an owner decision; do not mark partial objects as applied,
   replay create-only SQL, or repair a populated table by rerunning a migration.
3. `--apply --confirm "RECONCILE V40 SCHEMA AND GRANTS"` - takes the same advisory
   lock as `Database.migrate`, refuses on any isolation violation, executes and
   replans in order after every step, and stops before anything following a HALT
   or newly detected isolation breach. The journal-grant step retains its existing
   owner/empty-table/role/trigger commissioning checks. A second
   run executes nothing; `Database.migrate()` afterwards has nothing to run.
4. Run `--verify` again and keep the JSON (`"verified": true`).

Schema through `050_v40_native_stop_fills.sql` includes the native stop-fill journal for
the shared quota, `normal_exit_bar_ts` on logical positions, `fee_usdt` and
`exit_kind` (`normal_exit`/`delayed_exit`/`trim`) on child orders, and durable
`t100_v40_candidate_decisions` for restart-safe frozen rejections; grants to the
runtime role only). Migration 051 adds no runtime/trading permission: it grants
only SELECT on the five logical position/child/native-fill/accounting/funding
tables to `t100_v40_guardian_reader`.

Tested on isolated PostgreSQL 16.2 (`tests/test_t100_v40_schema_reconciliation.py`):
catalog regenerated from the migrations equals the pinned file; a production-like
database (reviewed 027-047 present but unrecorded, 048-050 absent, roles and grants present)
is adopted/applied exactly once and is idempotent; partial/drifted and unprovable
DML-only steps halt before later steps; direct and PUBLIC/inherited isolation
breaches are refused; dropped defaults are detected; an empty database is built
in production order. PostgreSQL 17 catalog output is expected to be identical but
is production-only evidence (the first `--verify` shows it).

After an intentional migration or grant change, regenerate the pinned catalog only from
an empty isolated PostgreSQL 16 harness (environment from
`.github/workflows/t100-v40-postgres-isolated.yml`) with
`T100_V40_WRITE_SCHEMA_CATALOG=yes python -m pytest -q
tests/test_t100_v40_schema_reconciliation.py::test_expected_catalog_is_current`, then rerun
that test without the write flag. Never generate or accept a catalog from production.

> Caution: the scanner runs `Database.migrate()` at start. Reconcile first; never
> deploy a branch containing unrecorded-but-present migrations to the scanner.

## 3. Deployment (no orders possible)

1. Render → New → Blueprint → path `deploy/v40-portfolio-application.render.yaml`.
2. Fill every `sync: false` value in the Blueprint: the three distinct
   `T100_V40_SIGNAL_READER_DSN`, `T100_V40_EXECUTOR_RUNTIME_DSN` and
   `T100_V40_PORTFOLIO_WRITER_DSN` (`sslmode=require`); dedicated V40
   `MEXC_API_KEY`/`MEXC_API_SECRET` (never BOXWAVE);
   `T100_V40_ACCOUNT_SCOPE_SHA256` = sha256(key) and
   `T100_V40_ACCOUNT_UID_SHA256` = sha256(that sub-account UID);
   `T100_V40_PORTFOLIO_MAX_ORDER_USDT`, `..._MAX_TOTAL_USDT` and
   `..._MAX_DAILY_LOSS_USDT` at values that carry the frozen lot; and
   `T100_V40_DISCORD_WEBHOOK_URL`. Keep the Blueprint's leverage and all frozen
   strategy parameters unchanged.
3. Disabled operation: with `T100_V40_PORTFOLIO_APPLICATION_ENABLED=false`, the
   process emits `V40_APP_DISABLED` and idles without SQL/network connections;
   it does not crash-loop. `--once` returns 0 for an intentional disable.
4. Shadow operation: set `T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED=true` and
   `T100_V40_PORTFOLIO_APPLICATION_ENABLED=true`, keep paper/kill-switch values.
   Each cycle verifies the account, ingests Stage2, makes the frozen decision and
   ends at `V40_APP_ENTRY_PERMIT_UNAVAILABLE` (logged JSON, no POST). Live-shaped
   configuration is also validated explicitly, but live flags never substitute
   for permit evidence or the three code certification statuses.

## 4. The single operator-controlled activation workflow

This is the only supported activation route. The assistant/test suite must not
perform the real-order steps. Every stage fails closed and can be rolled back to
the disabled idle state.

1. **Deploy the exact reviewed commit disabled.** Keep `autoDeployTrigger: off`,
   paper mode, kill switch on, order API disabled and the application flag false.
   Set the worker flag true only for validation. Run the read-only preflight:

   ```sh
   python -m app.t100_v40_portfolio_application --preflight --once --websocket
   ```

   It checks all three actual PostgreSQL logins, read-only isolation, effective
   writer privileges, signed dedicated-UID binding, current key scopes, guardian
   freshness/outbox, legacy recovery, concrete application wiring and optional
   private-WebSocket connectivity. SQL sessions are READ ONLY, no lease is
   acquired, and the exchange wrapper rejects POST. Individual booleans remain
   useful when an expected missing release artifact makes the aggregate BLOCKED.
2. **Resolve legacy evidence, never erase it.** Any non-TAG PREPARED/SUBMITTING/
   UNKNOWN/REVIEW intent produces `V40_APP_LEGACY_RECOVERY_REQUIRED`; new exposure
   stays blocked. Use the existing exact-origin GET/recovery procedures and keep
   every original row. For the exact TAG756 pre-dispatch case only, use the
   separately approved no-dispatch abort in `deploy/README.v40-real-canary.md`;
   it requires two empty signed history/account passes and preserves a REVIEW
   record. The application accepts that retained record only after its exact SQL
   certificate and fresh signed venue recheck. A missing origin remains UNKNOWN,
   never proof that no POST occurred. General unresolved SUBMITTING recovery is
   still an operator prerequisite, not an automatic reset performed by this app.
3. **Obtain genuine independent venue/release evidence.** Complete the MEXC
   behaviour checks in §6, strategy/release review and current margin/SL75 review.
   Store the resulting attestation as a Render secret file
   `/etc/secrets/v40-four-slot-release-evidence.json`; do not synthesize it from
   environment flags. The strict schema is
   `t100-v40-four-slot-release-evidence/v1` with exactly these top-level keys:
   `schema`, `code_revision` (exact `RENDER_GIT_COMMIT`),
   `account_scope_sha256`, `account_uid_sha256`, `issued_at`, `expires_at`
   (maximum 24-hour window), and `evidence`. The evidence object contains
   `modeled_sl75_stress_collateral_surplus_usdt` and the eleven independently
   reviewed fields: full 108-trade parity, Stage2 ordering, native stop lifecycle,
   current cross-margin tiers, SL75 survival, trailing/delayed exits, terminal
   stop-amendment reconciliation, positive close/funding reconciliation,
   emergency/orphan recovery, independent release review, and explicit operator
   authorization. Set `T100_V40_PORTFOLIO_RELEASE_EVIDENCE_SHA256` to the exact
   file digest (`shasum -a 256 <file>`). Invalid JSON, extra/missing fields,
   false attestations, wrong account/commit or wrong digest are non-authorizing
   for every purpose. An expired window always blocks NEW entries.

   **Renewal and open-position recovery.** Renew the independently reviewed
   artifact before its entry expiry, retaining overlap for validation and
   restart. Keep the last valid artifact until every logical position is closed.
   After entry expiry, that same otherwise-valid digest/account/commit-bound
   artifact may issue ONLY `management_only` permits for an exact existing
   ENTERING/OPEN/CLOSING row, with fresh guardian, key, account and journal
   evidence. It never authorizes another entry or reuses the old margin plan.
   Entry expiry is not a reason to abandon native protection. A missing/corrupt
   renewal, changed digest/account/commit, false attestation, guardian failure
   or lost SQL evidence blocks management POSTs too; existing venue-native stops
   are left untouched and the independent guardian keeps observing/alerting.
   Restart reconstructs management permits from the durable row, including for
   positions open for several days. Before any code deployment with open
   positions, stage a valid artifact for the NEW commit; a commit mismatch is not
   a recovery exception. Preflight reports entry and recovery evidence separately
   as `release_artifact_schema_verified` and
   `management_recovery_evidence_verified`.
4. **Independent code certification.** Only after review of that genuine evidence,
   make a separately reviewed code change setting `V40_PORTFOLIO_RELEASE_STATUS`,
   `LIVE_ADAPTER_STATUS` and `LIVE_NATIVE_STOP_AMENDMENT_STATUS`, run CI, deploy
   the exact new commit and regenerate the artifact binding. They remain
   uncertified in this change; the new provider calls
   `issue_v40_four_slot_portfolio_permit` for entries and
   `issue_v40_four_slot_management_permit` for recovery/exits/trims. Management
   permits are signal-bound and marked `management_only`; the executor rejects
   them for entries and they require no initial-margin headroom to reduce risk.
5. **Operator activation.** Re-run the preflight to
   `V40_PRODUCTION_PREFLIGHT_READY_FOR_INDEPENDENT_RELEASE_REVIEW`, then set both
   worker/application flags true, `T100_EXECUTION_MODE=live`,
   `TRADING_MODE=live`, `EXECUTION_ENABLED=true`,
   `T100_LIVE_ORDER_API_ENABLED=true`, `T100_LIVE_KILL_SWITCH=false`, and
   `T100_LIVE_OPERATOR_CONFIRM=I_UNDERSTAND_MEXC_REAL_FUNDS_AT_RISK`. Manually
   restart the one dedicated worker. Missing current evidence still ends at
   `V40_APP_ENTRY_PERMIT_UNAVAILABLE` with redacted `permit:`/`permit_failures:`
   diagnostics; there is no unconditional or bulk permit.

## 5. Operating

- REVIEW latches the whole application. Resolve the listed logical position with
  authenticated venue evidence and the reviewed recovery procedure; never clear
  the state merely to restart. Legacy unresolved records likewise remain intact.
- Restart is safe: journaled children are reconciled by exact externalOid; unsent
  children of a past bar are never sent; open positions continue trailing. A
  management permit is re-collected from fresh evidence after restart.
- Exit code 2 means a non-ordinary/configuration outcome; inspect the last JSON
  line and its fixed `diagnostics`. An intentional disable is exit 0 with
  `--once`, or an idle no-connection process in continuous mode.

## 6. Completed engineering versus production-only evidence

**Completed and tested offline** (isolated HTTP venue + real PostgreSQL 16.2):
logical positions with child orders and per-child stops (exact aggregate coverage
checked after every child), one trailing state, stop amendment of every child,
delayed exits and trims sized by the frozen model under the shared turnover quota,
durable exactly-once funding and final accounting, restart recovery, leader-lease
fencing and concurrency, UID-bookended account binding, observed leverage evidence,
WebSocket event integration with REST reconciliation, the full cycle and monitor.
The delayed-exit-then-planned-trim path also has a positive exact-quantity test;
a pending trim is refused while any live stop exists for the symbol (a foreign
stop can never authorize a POST), and a flat crossed-trail close with a live or
orphaned stop enters REVIEW instead of releasing the slot. The 100 bps HYBRID
history itself correctly has zero trims.

**Production runtime integration implemented but not activated:** explicit
paper/live configuration validation with existing execution controls; redacted
startup diagnostics; idle disabled mode; strict account/commit/digest-bound
release-artifact validation; fresh guardian/key evidence collection;
signal-specific entry and management-only permit issuance through the existing
authorization boundary; and read-only legacy recovery gating. Regression tests
prove invalid/missing/expired evidence never authorizes, uncertified release
statuses still block every permit, a management-only permit cannot enter, a
legacy SUBMITTING row remains unchanged while blocking new exposure, and the
three role logins/effective privileges pass on isolated PostgreSQL 16.2. The
preflight is implemented for production but has not been run here against the
production account because no production credentials are present in this test
environment.

**Existing guardian compatibility (migration 051 required for its dedicated
role):** the current durable guardian worker—not a new service—selects the
logical-ledger path once 048 contains a row. Repeated restricted SQL snapshots
and signed account bookends cover multiple child orders, aggregate native stop
quantity/price, partial native reductions, delayed residual provenance, orphan
stops, bounded fresh SUBMITTING visibility, stale/UNKNOWN recovery and final
funding/accounting. A healthy logical
lifecycle maps to `OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED`; every mismatch is
critical and the permit gate fails closed. Tests cover restart, three-child
aggregate protection, partial delayed exits, closed accounting, undercoverage,
orphan stops and UNKNOWN/REVIEW. Real MEXC multi-stop behavior is still not
claimed proven by these fixtures.

**Application historical replay (local pinned evidence, isolated PostgreSQL):**
with the harness environment from `.github/workflows/t100-v40-postgres-isolated.yml`,
run `T100_V40_APP_HISTORICAL_REPLAY=yes python -m pytest -q -s
tests/test_t100_v40_application_historical_replay.py`. The real application is driven
through all 146 candidates in frozen chronological order (funding; opening risk plan;
delayed covers; planned trims; entries; high observation; normal exits; close observation). The
comparator pins every candidate decision, entry/exit kind and quantity, child counts,
partial/delayed identity, native-fill journal, funding/fees, 44 monthly equity points,
high/close drawdown, final open inventory and terminal equity. For symbols with
pinned real contract specs, native stop ticks use an independent tick-aware expected
quantity/price cascade with **zero** allowed mismatches; raw HYBRID drift remains
visible rather than being hidden by a looser aggregate tolerance. Pass-through HYBRID
symbols retain their original comparison bound. The historical files remain local-only
and are never uploaded; CI skips only this long replay when they are
absent, while all its defect regressions still run.

**Requires authorized production verification (cannot be produced offline):**
- MEXC behaviour for several attached SL orders on one hedge position: kept, merged
  or replaced; whether one trigger closes more than its own volume; whether stop
  volumes follow a partial reduction. The application accepts only exact aggregate
  coverage and escalates otherwise; the venue fixture's modes are not evidence.
- `stoporder/change_plan_price` per child stop and `stoporder/cancel` semantics.
- Real market-order partial-fill/price-protection behaviour, funding-record and
  history-position pagination and fields, private WebSocket message shapes.
- Finished-stop history under sustained activity: the client pages through an
  explicit empty page and rejects repeated/unstable pages, but MEXC's undocumented
  history retention and multi-deal order timestamps require production evidence.
  A native stop is autonomous: the shared quota journals its fill and throttles
  subsequent application orders; it is not a venue-enforced cap on the stop itself.
  Verify fills racing the application's quota read and every order's deal timing.
- Current account/contract terms and margin tiers at deployment. The frozen replay's
  contract snapshot is CURRENT, not point-in-time historical; its 5×/5%/5% margin
  model is a research proxy, not liquidation evidence. No OOS or historical venue
  execution claim is made by this runbook.
- The independent release review and the three certification statuses (§4).

**Not demonstrated by offline tests:** current Render environment/deployed
versions, production guardian freshness/WebSocket connectivity, or real MEXC
behaviour. The production PostgreSQL 17 catalog/grants through 050 are
operator-supplied verified findings (§2), not changes made by this implementation;
051 is a new owner-applied prerequisite introduced here.
Before activation, run the fresh read-only preflight and verify the new service's
Render settings and dedicated account binding. No production infrastructure or
real order mutation is part of the replay, preflight implementation or tests.
