# V40 Four-Slot Portfolio Application — Operator Runbook

Strategy: frozen `V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID` (parameters unchanged).
Entry point: `python -m app.t100_v40_portfolio_application --run`
Blueprint: `deploy/v40-portfolio-application.render.yaml` (separate, `autoDeployTrigger: off`).

**Status: integrated and tested against isolated fixtures; NOT released for real
orders.** Real exchange mutation is impossible from this repository: the code's
release statuses (`V40_PORTFOLIO_RELEASE_STATUS`, `LIVE_ADAPTER_STATUS`,
`LIVE_NATIVE_STOP_AMENDMENT_STATUS`) are uncertified, and the production permit
provider never creates a permit.

## 1. What one cycle does

| Step | Component (existing unless noted) |
|---|---|
| Account guard | signed `GET /api/v3/uid` == `T100_V40_ACCOUNT_UID_SHA256`; hedge mode; every venue position/stop owned by an open logical position; no logical position in REVIEW |
| Management | per logical position: reconcile ENTERING/CLOSING; for OPEN, every newly completed Min30 candle → frozen `propose_next_completed_bar` (one trailing state; SL75, trail at 14 %, gap 0.5 pp) → all child stops amended to one level and re-verified; stop touched → reconcile; residual after a partial stop cover → exit children (delayed forced exit); flat → slot released |
| Accounting | venue funding records per logical position; signed equity |
| Risk trim | frozen prior-close shock-buffer trim; a required trim halts for the operator (see §6) |
| Entry | genuine Stage2 via the restricted reader role, frozen order and shared frozen-rejection queue, VOL30 skip, frozen `admission` (4 slots, sizing, liquidity cap), integer lots (`EntryIntent`), child split (frozen V39.1 child count; reproduces all 98 pinned HYBRID child counts), existing risk limits, exact-lot CROSS plan at the configured leverage, displayed-depth slippage, typed permit → `V40LogicalPositionExecutor` |
| Notices | Discord (`T100_V40_DISCORD_WEBHOOK_URL`) for entries, closes/slot releases, residual exits, trailing amendments, REVIEW, halts, required trims |

Ordinary outcomes repeat every 15 s; anything else exits with code 2 and is
never auto-retried. Children never take another slot and never trail on their own.

## 2. Database prerequisites (owner, in this order)

1. Create the login roles (unique passwords, `NOINHERIT`):
   `t100_live_executor_runtime`, `t100_v40_signal_reader` (and the guardian /
   paper-reader roles if those services are used).
2. Run the migrations with the production runner (`app.db.Database.migrate`, as
   an operator-run step, not through a worker deploy). It stops at
   `045_v40_exit_candle_reader_grants.sql` with
   `V40_EXIT_READER_BASELINE_GRANTS_UNVERIFIED` until step 3 is done.
3. Apply the signal-reader baseline grants:
   `python -m app.t100_v40_signal_reader_role_provision --apply` (or its `grant_sql()`).
4. Run the migrations again (045 … 048). Migration `048_v40_logical_positions_child_orders.sql`
   creates `t100_v40_logical_positions` / `t100_v40_child_orders` and grants the runtime role.
5. Runtime grants: `python -m app.t100_live_role_setup` (hash-pinned template) and
   `python -m app.t100_v40_journal_runtime_grants --apply` (031/032 journal).
6. Verify isolation: the signal reader cannot write; the runtime role cannot read `candles`.

> Caution: the scanner runs `Database.migrate()` at start. If this branch's
> migrations ever reach the scanner before steps 1 and 3, migration 045 (and the
> review-only 036/047) raise and the scanner fails to start. Apply them first.

The CI-only harness `tests/v40_app_postgres.py` performs exactly this sequence.

## 3. Deployment (no orders possible)

1. Render → New → Blueprint → path `deploy/v40-portfolio-application.render.yaml`.
2. Fill the `sync: false` secrets: three distinct DSNs (`sslmode=require`), the
   dedicated V40 sub-account key/secret (never BOXWAVE), `T100_V40_ACCOUNT_SCOPE_SHA256`
   = sha256(key), `T100_V40_ACCOUNT_UID_SHA256` = sha256(UID of that sub-account),
   caps that can carry the frozen lot, the Discord webhook.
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

## 6. Remaining blockers

**Production venue verification (cannot be obtained offline):**
- Whether MEXC accepts several attached SL orders on one hedge position, keeps,
  merges or replaces them, and whether one trigger closes more than its own volume.
  The application accepts per-order or merged layouts only when aggregate coverage
  is exact, and halts on replacement/under-coverage, but real behaviour is unknown.
- `stoporder/change_plan_price` semantics for each child stop (uncertified).
- Market-order partial-fill and price-protection behaviour, funding-record and
  history shapes against the real account.

**Implementation still open:**
- Risk trims are decided but not executed: resizing per-child native stops after a
  partial reduction depends on unverified stop-volume semantics, so a required trim
  halts (`V40_APP_RISK_TRIM_REQUIRED_STOP_RESIZE_UNVERIFIED`). Historically S100 had 0 trims.
- WebSocket position observation is not wired; reconciliation is REST-only each cycle
  (15 s cadence).
- Funding is read and reported per logical position, not persisted to a ledger.
- Live fills come from the venue, not the frozen 5 % turnover model; residual exits
  can be capped per bar (`max_close_contracts`) but the cycle does not yet derive
  that cap from prior turnover.
- No release-evidence producer / production permit provider (by design, step 3).
