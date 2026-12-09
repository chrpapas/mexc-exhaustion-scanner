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
| 3. Risk trim | frozen prior-close shock-buffer trim; quantity from the frozen model's own `trim` (integer lots, dust rule) under the shared 5 % turnover quota; child stops summing exactly to the reduction are cancelled so coverage stays exact, otherwise escalated before any POST |
| 4. Delayed exits | residuals after a partial stop cover are covered at the frozen integer-lot quantity within the bar's remaining shared quota (pending when the quota is spent); usage is reconstructed from the durable child journal (`bar_open_ts`) |
| 5. Entry | genuine Stage2 via the restricted reader role, frozen order and shared rejection queue, consumed signals never re-admitted, VOL30 skip, frozen `admission` with same-bar quota usage, integer lots (an unquantizable lot is a frozen rejection), child split, risk limits, observed leverage evidence (account short-CROSS setting, account risk tier, contract and country limits, bookended margin and identity), exact-lot CROSS plan, displayed depth, typed permit → executor (aggregate protection verified after EVERY child) |
| Events | private WebSocket (existing `observe_private_ws`): verified position/stop/fill events, de-duplicated, stale ones dropped, wake an immediate REST cycle; disconnects degrade to REST-only with a full resync after reconnect; WebSocket data never changes state |
| Notices | Discord (`T100_V40_DISCORD_WEBHOOK_URL`) for entries, closes, residual exits, trims, amendments, REVIEW, halts |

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
4. Run the migrations again (045 … 049). `048_v40_logical_positions_child_orders.sql`
   creates `t100_v40_logical_positions` / `t100_v40_child_orders`; `049_v40_logical_funding_and_accounting.sql`
   creates `t100_v40_funding_settlements` / `t100_v40_logical_accounting` and adds the
   child-order `bar_open_ts` quota key; both grant only the runtime role.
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

## 6. Completed engineering versus production-only evidence

**Completed and tested offline** (isolated HTTP venue + real PostgreSQL 16.2):
logical positions with child orders and per-child stops (exact aggregate coverage
checked after every child), one trailing state, stop amendment of every child,
delayed exits and trims sized by the frozen model under the shared turnover quota,
durable exactly-once funding and final accounting, restart recovery, leader-lease
fencing and concurrency, UID-bookended account binding, observed leverage evidence,
WebSocket event integration with REST reconciliation, the full cycle and monitor.

**Requires authorized production verification (cannot be produced offline):**
- MEXC behaviour for several attached SL orders on one hedge position: kept, merged
  or replaced; whether one trigger closes more than its own volume; whether stop
  volumes follow a partial reduction. The application accepts only exact aggregate
  coverage and escalates otherwise; the venue fixture's modes are not evidence.
- `stoporder/change_plan_price` per child stop and `stoporder/cancel` semantics.
- Real market-order partial-fill/price-protection behaviour, funding-record and
  history-position pagination and fields, private WebSocket message shapes.
- The independent release review and the three certification statuses (§4).

**Not demonstrated here:**
- A full application-level replay of the frozen 146-candidate history (driving the
  application cycle with historical candles and fills). Parity is demonstrated per
  decision: frozen admission/lot/child counts against pinned HYBRID entries, and the
  application reuses the frozen exit policy, fill quantities and trim arithmetic.
- Inspection of the production database, roles, Render services and deployed
  versions: no Render or GitHub management tools were available to the engineering
  session. CI results were read through GitHub's public API. The operator must run
  the read-only checks in §2/§3 against production before deployment.
