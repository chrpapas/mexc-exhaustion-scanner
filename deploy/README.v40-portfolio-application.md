# V40 Four-Slot Portfolio Application — Operator Runbook

Strategy: frozen `V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID` (parameters unchanged).
Entry point: `python -m app.t100_v40_portfolio_application --run`
Blueprint: `deploy/v40-portfolio-application.render.yaml` (separate, `autoDeployTrigger: off`).

**Status: integrated and tested against isolated fixtures; NOT released for real
orders.** Real exchange mutation is impossible from this repository: the code's
release statuses (`V40_PORTFOLIO_RELEASE_STATUS`, `LIVE_ADAPTER_STATUS`,
`LIVE_NATIVE_STOP_AMENDMENT_STATUS`) are uncertified, and the production permit
provider never creates a permit.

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

Production facts (inspected 2026-12-09, not repeated here): PostgreSQL 17.12,
database `mexc_exhaustion`, owner `mexc_scanner`; roles
`t100_live_executor_runtime`, `t100_v40_signal_reader`, `t100_v40_paper_reader`
exist; signal-reader column grants and executor journal/lease grants exist;
`t100_v40_logical_positions` / `t100_v40_child_orders` are absent; and
`schema_migrations` does NOT record several newer numbered migrations whose
objects already exist. `Database.migrate()` would therefore try to re-run them,
and several are not re-runnable (plain `CREATE TABLE/FUNCTION`): do not let a
worker deploy reach that state.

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
2. Review the JSON plan. Read-only production inspection on 2026-12-11
   found every attributed object of 027–030 identical to the pinned catalog,
   but their registry rows absent; several 031–047 steps are also unrecorded.
   Specifically, 033, 034, 041, 047 and 048–050 were absent. The two distinct
   guardian roles were absent, blocking 036 and 040; the existing 040 table,
   function, trigger and runtime grants matched, with only the guardian-reader
   SELECT grant missing. All existing V40 role attributes and effective
   reader/runtime isolation checks passed. These are observations, not a
   substitute for a fresh owner-connection verification.
   Before applying anything, the owner must provision the two distinct guardian
   roles with the required restricted attributes and unique secrets. Review
   the sole missing 040 grant against the pinned migration and the fresh
   catalog; if still the only difference, apply only the original guardian
   SELECT grant to the existing table, never rerun the create-only 040 SQL.
   Re-verify the full plan. Any unexplained HALT, BLOCKED or isolation violation
   must be resolved before deployment; do not mark partial objects as applied.
3. `--apply --confirm "RECONCILE V40 SCHEMA AND GRANTS"` - takes the same advisory
   lock as `Database.migrate`, refuses on any isolation violation, executes and
   replans in order after every step, and stops before anything following a HALT
   or newly detected isolation breach. The journal-grant step retains its existing
   owner/empty-table/role/trigger commissioning checks. A second
   run executes nothing; `Database.migrate()` afterwards has nothing to run.
4. Run `--verify` again and keep the JSON (`"verified": true`).

New in this change: `050_v40_native_stop_fills.sql` (native stop-fill journal for
the shared quota, `normal_exit_bar_ts` on logical positions, `fee_usdt` and
`exit_kind` (`normal_exit`/`delayed_exit`/`trim`) on child orders, and durable
`t100_v40_candidate_decisions` for restart-safe frozen rejections; grants to the
runtime role only).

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
3. Shadow operation: set `T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED=true` and
   `T100_V40_PORTFOLIO_APPLICATION_ENABLED=true`, keep paper/kill-switch values.
   Each cycle verifies the account, ingests Stage2, makes the frozen decision and
   ends at `V40_APP_ENTRY_PERMIT_UNAVAILABLE` (logged JSON, no POST).

## 4. The single operator-controlled release workflow

Real orders require ALL of the following; none can be produced by configuration:

1. **Venue verification (production, authorized, supervised):** obtain real MEXC
   evidence for the behaviours listed in §6 (several attached SL orders on one
   hedge position, their aggregation, triggering and invalidation; stop-price
   amendment of each; history/funding shapes). The single-position canary
   (`deploy/README.v40-real-canary.md`) is the existing route for first evidence.
2. **Independent review** of that evidence and of this code, recorded outside the
   repository.
3. **Reviewed code change** setting the release statuses (`V40_PORTFOLIO_RELEASE_STATUS`,
   `LIVE_ADAPTER_STATUS`, `LIVE_NATIVE_STOP_AMENDMENT_STATUS`) and supplying a
   permit provider that calls `issue_v40_four_slot_portfolio_permit` with
   independently produced `V40FourSlotReleaseEvidence`. Never set these from env.
4. **Operator activation** of the execution flags (`T100_EXECUTION_MODE=live`,
   kill switch off, order API on) on the dedicated sub-account, accepting real
   funds at risk.

## 5. Operating

- REVIEW latches the whole application; resolve the listed logical position on the
  venue and in `t100_v40_logical_positions` (set `state`/`review_reason`) before restart.
- Restart is safe: journaled children are reconciled by exact externalOid; unsent
  children of a past bar are never sent; open positions continue trailing.
- Exit code 2 means a non-ordinary outcome; inspect the last JSON line.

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

**Not demonstrated by offline tests:** the production PostgreSQL 17 catalog,
production role attributes, Render environment/deployed versions, or real MEXC behavior.
The production facts in §2 are operator-supplied findings, not changes made by this
implementation. Before deployment, run the read-only checks in §2 and verify the new
service's Render settings and dedicated account binding. No production infrastructure
or real order mutation is part of the replay or test procedure.
