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
not an action performed by the offline tests. Migration
`051_v40_guardian_logical_position_grants.sql` supplies the guardian reader's
SELECT-only logical-ledger grants. Migration
`052_t100_v40_legacy_retirement_epoch.sql` preserves EUL789 retirement evidence
and the Stage2 replay boundary; `053_v40_guardian_retirement_readonly_grants.sql`
covers its independent proof tables. Migration
`054_v40_guardian_retirement_monitoring_grants.sql` completes the separate
closed-history and fenced-staged audits with SELECT-only final-accounting,
executor-lease and legacy VOL30 access. `055_v40_guardian_connection_isolation.sql`
separates guardian connections from rolling runtime exhaustion. None authorizes
orders.
Always take a fresh `--verify` before deployment; do not rerun adopted
create-only migrations or let the scanner reach an unreconciled
`Database.migrate()` state.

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
   `RECORDED_DRIFT`, unprovable DML-only steps, and `BLOCKED` -> **HALT**. The
   sole grant/role-limit exceptions are 054 and 055: a PARTIAL containing only
   missing expected SELECT grants or unset role connection limits may APPLY
   those idempotent statements; any differing privilege still HALTs. No
   populated data table is repaired. Effective
   privilege checks reject runtime scanner reads, reader writes (including PUBLIC
   or inherited grants), unsafe role attributes, and reader CREATE privileges.
2. Review the JSON plan. With production already verified through 054, the only
   expected new action is APPLY for 055, followed by `"verified": true`. Older
   databases must instead show only their genuinely missing reviewed steps. Any
   unexpected migration, new HALT, BLOCKED, PARTIAL, drift or isolation violation stops the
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
tables to `t100_v40_guardian_reader`. Migration 052 creates the execution-epoch,
immutable retirement/evidence-archive and completed-trade-venue-reconciliation
tables. The executor receives SELECT/INSERT only on those tables (plus identity
sequence usage); the signal reader receives SELECT only on the epoch. Migration
053 grants the guardian SELECT only on the retirement proof, reservation, claim
and incident tables. Migration 054 adds SELECT only on final position accounting,
the executor lease and both legacy VOL30 tables, which the independent
closed-history and fenced-staged audits require. Migration 055 pins runtime,
guardian-reader and incident-writer connection limits for rolling deployments;
portfolio writer pools are separately capped at one. None grants DELETE, UPDATE,
scanner reads or exchange permissions. See
`docs/V40_CONNECTION_ISOLATION_RECOVERY.md` for the budget and scope-012 recovery.

For the one-time owner migration from the portfolio worker's Render Shell,
provide the existing owner DSN only through a hidden prompt (do not put it in
the command history or a Render environment variable), then run:

```sh
read -rs T100_V40_SCHEMA_OWNER_DSN; export T100_V40_SCHEMA_OWNER_DSN; echo
python -m app.t100_v40_schema_reconciliation --verify
python -m app.t100_v40_schema_reconciliation --apply \
  --confirm "RECONCILE V40 SCHEMA AND GRANTS"
python -m app.t100_v40_schema_reconciliation --verify
unset T100_V40_SCHEMA_OWNER_DSN
```

Tested on isolated PostgreSQL 16.16 (`tests/test_t100_v40_schema_reconciliation.py`):
catalog regenerated from the migrations equals the pinned file; a production-like
database (reviewed 027-047 present but unrecorded, later steps absent, roles and grants present)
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
2. **Resolve legacy evidence, never erase it.** Any unreconciled PREPARED/
   SUBMITTING/UNKNOWN/REVIEW intent produces
   `V40_APP_LEGACY_RECOVERY_REQUIRED`; new exposure stays blocked. For TAG756,
   retain the separately reviewed no-dispatch procedure in
   `deploy/README.v40-real-canary.md` and its exact SQL certificate plus fresh
   signed venue recheck. EUL789 has a dispatch claim, so it MUST NOT use the
   TAG756 pre-dispatch abort or infer nontrade merely from an empty SQL row.

   **EUL789 forensic preview (read-only).** After migration 052 is verified,
   disable every executor writer and let an existing lease expire naturally;
   do not edit the lease. Preview may keep the independent guardian running.
   Before the one-time apply, briefly pause its incident writer so it releases
   the guardian singleton, then resume it immediately after readback; the apply
   refuses a busy guardian lock instead of committing an incomplete incident
   archive. From the portfolio
   worker's Render Shell, using its existing dedicated-account credentials and
   restricted runtime DSN, run:

   ```sh
   T100_V40_EUL789_FORENSIC_READONLY=true \
     python -m app.t100_v40_legacy_retirement_cli --preview
   ```

   The command pins the dedicated UID, reads one SELECT-only REPEATABLE READ
   snapshot and makes two equal signed-GET passes over the exact original
   externalOid, complete EUL all-state order history, deals, position/stop
   history, account-wide open inventory and hedge mode. Only MEXC code 2040 on
   that exact external-order lookup (and `success=true,data=null`) is explicit
   origin-absence evidence; every other rejection is insufficient evidence.
   Review `classification`, `reason`, `evidence_sha256`, both pass digests and
   `retirement_preview.eligible_for_apply`. `INSUFFICIENT_EVIDENCE`, unequal
   passes, non-flat inventory, incomplete history, a live lease or missing
   migration means STOP. No EUL789 production classification is asserted by this
   repository or its tests.

   **One-time operator apply (only after reviewing a proven preview).** Choose
   exactly one confirmation matching the preview; do not run both:

   ```sh
   # Only for classification=PROVEN_NONTRADE:
   T100_V40_EUL789_FORENSIC_READONLY=true \
   T100_V40_LEGACY_RETIREMENT_APPLY_APPROVED=yes \
     python -m app.t100_v40_legacy_retirement_cli --apply \
     --confirm "RETIRE EUL789 PROVEN_NONTRADE"

   # Only for classification=PROVEN_COMPLETED_TRADE:
   T100_V40_EUL789_FORENSIC_READONLY=true \
   T100_V40_LEGACY_RETIREMENT_APPLY_APPROVED=yes \
     python -m app.t100_v40_legacy_retirement_cli --apply \
     --confirm "RETIRE EUL789 PROVEN_COMPLETED_TRADE"
   ```

   Apply repeats the complete forensics and uses the existing portfolio writer
   DSN for one transaction. It locks and compares the exact journal, requires
   the expired lease and the guardian incident singleton, inserts the retirement
   parent before its FK archives,
   preserves original slot/intent/claim/lease/guardian rows in immutable
   archives, releases only the reservation, moves the intent to REVIEW
   (nontrade) or CLOSED (completed trade), and inserts one CURRENT epoch. The
   immutable dispatch claim is never updated/deleted; completed-trade evidence
   is explicitly `VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING`, not fabricated fills or
   P&L. Any changed evidence, active lease, existing epoch or failed write
   aborts without partial archival. A post-commit uncertainty requires readback,
   not another blind apply. Then run:

   ```sh
   T100_V40_EUL789_FORENSIC_READONLY=true \
     python -m app.t100_v40_legacy_retirement_cli --verify
   T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED=true \
     python -m app.t100_v40_portfolio_application --preflight --once --websocket
   ```

   `retirement.applied_at` is the archival time. `epoch_activated_at` is only
   the Stage2 replay boundary (`p2_at` must be strictly greater); historical
   signals at/before it cannot become entries. `live_execution_activated_at`
   remains NULL and `live_execution_authorized=false`: neither timestamp is a
   production activation or release attestation. Archival also never clears a
   guardian latch. A stale/latched active incident still blocks the last-moment
   guardian gate and preflight even when legacy recovery is verified. Restore a
   fresh, healthy, unlatched guardian/outbox only through the existing reviewed
   guardian recovery procedure; never delete incident history or reset a latch
   to make preflight pass.
3. **Obtain genuine independent venue/release evidence.** For the bounded
   supervised validation sequence, artifact schema, exact pass/fail criteria,
   approvals and emergency procedure, follow
   `docs/V40_PRODUCTION_VALIDATION.md`. That validation artifact cannot promote
   the normal release or certify deferred outcomes. Complete the MEXC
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

   The supervised-validation schema
   `t100-v40-four-slot-supervised-validation-evidence/v1` additionally requires
   the top-level `owner_risk_acceptance` object and the validation scope/limit
   fields. The account owner may list any subset of the six waivable pre-trade
   attestations there; those fields may then be `false`, while every other
   check (guardian, UID, key permissions, ledger, kill switch, operator
   confirmation, exact signals/caps, positive SL75 surplus) remains mandatory.
   The three code release constants stay uncertified and the five exchange
   outcome fields stay `false`. See `docs/V40_PRODUCTION_VALIDATION.md`.

   **Explicit owner-authorized full real-money mode.** The account owner may
   instead set `T100_V40_OWNER_AUTHORIZED_FULL_LIVE=true` together with the
   existing live controls, caps, DSNs, key/account pins and
   `T100_LIVE_OPERATOR_CONFIRM`. In that mode no release/validation artifact is
   consulted and no pre-release attestation, approved signal list, artifact
   position/gross cap or modeled SL75 surplus is required. The frozen
   four-slot strategy issues permits for genuine Stage2 signals within the
   existing operator caps and exact-lot margin plan. All runtime safeguards
   (guardian, UID, key permissions, separated roles, legacy recovery, fencing,
   native stops, conservation, funding/accounting, kill switch) remain
   mandatory; the three release constants and canary/legacy paths are
   unchanged. The flag defaults to `false` in the Blueprint.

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
history itself correctly has zero trims. Final accounting accepts an exact
closed-position ID from either the paginated-object or observed bare-array
history shape, requires two identical reads, and verifies any conflicting
final-row identity. The logical guardian validates EXIT children as MEXC
CLOSE_SHORT side 2 (never CLOSE_LONG side 4).

**EUL789 retirement implemented and offline/disposable-PG tested:** exact-origin
2040 scoping, all other GET failures closed, two-pass nontrade/completed/
insufficient classification, pagination/contradiction failures, transactional
parent/archive ordering, both terminal classifications, idempotent readback,
unexpired-lease rollback, immutable dispatch/evidence triggers, guardian-latch
preservation, recovery/state-gate consistency, and Stage2 epoch filtering. These
are mocked venue and isolated database tests, not a production EUL789 finding,
not an archival performed by the assistant, and not live activation.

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
051 (if still pending) and 052 are owner-applied prerequisites introduced by the
respective reviewed changes. EUL789 preview/retirement, fresh guardian recovery,
and the fresh preflight remain operator actions; no successful production result
is claimed here. Before activation, run the fresh read-only preflight and verify the new service's
Render settings and dedicated account binding. No production infrastructure or
real order mutation is part of the replay, preflight implementation or tests.


### Independent retirement and closed-history finality

The dedicated guardian independently verifies the immutable EUL789 retirement
through its SELECT-only role and reports `legacy_retirement_archive_verified`
plus a bounded `failure_predicate`. A verified retired completed trade remains
`VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING`; it does not satisfy or replace ordinary
close/funding accounting. Normal strategy closes still require every original
checkpoint, revision, release and final-accounting row.

The closed-history audit distinguishes those normal closes from independently
verified retired completed trades and retired nontrades. Genuine unresolved
intents/stops, altered claims/archives and unowned positions remain critical.
A healthy retired-flat heartbeat is nonauthorizing and does not clear any old
incident scope. Guardian scope 012 is a separate reviewed operational recovery
requiring delivered incident history, dedicated database roles and two fresh
retired-flat observations. Scope 011 remains preserved history.

Migration 053 supplies the retirement-proof grants. Migration 054 supplies the
additional SELECT-only final-accounting grant needed by the pre-existing normal
closed-history audit. Until both are verified, the corresponding proof fails
closed. Do not give the guardian executor credentials or any mutation privilege.

See `docs/V40_OPERATIONAL_HANDOVER.md` for the root cause,
exact migration/guardian/application deployment order, verification commands,
read-only configuration and remaining blockers.
