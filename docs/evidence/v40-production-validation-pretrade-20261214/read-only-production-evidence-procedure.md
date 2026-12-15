# Read-only production evidence collection procedure

**NON-AUTHORIZING / NO ORDER, STOP, AMENDMENT, CANCELLATION, LEVERAGE CHANGE,
MIGRATION, ROLE CHANGE, DEPLOYMENT OR LATCH RESET.**

This procedure collects the inputs listed in `README.md` section 7 without
submitting any venue mutation. It does not create a validation artifact, does
not make any attestation true, and does not certify a live lifecycle. Any
placement, amendment, cancellation, emergency close or entry requires a
separate, explicitly approved supervised procedure and is out of scope here.

## 1. Hard controls before any command

1. Use the trusted operator environment only. Never paste raw account JSON,
   API keys, secrets, DSNs or Keychain material into Git, tickets or chat.
2. Keep the trading controls in their non-executing state for the collection
   shell and for any preflight invocation:
   - `T100_EXECUTION_MODE=paper`
   - `T100_LIVE_ORDER_API_ENABLED=false`
   - `T100_LIVE_KILL_SWITCH=true`
   - `TRADING_MODE=paper`
   - `EXECUTION_ENABLED=false`
   Do **not** run `app.t100_v40_emergency_runner` or any worker that requires
   `T100_LIVE_KILL_SWITCH=false` / live order API enabled.
3. Use a MEXC key that has read/query permission only for signed GETs. Record
   the *result* of the key-permission check, not the key. If the key can trade,
   stop and have the operator replace it before continuing.
4. For PostgreSQL use only the read-only roles
   (`t100_v40_signal_reader` for Stage2/candles/epoch, the guardian reader for
   guardian evidence). Never use the executor runtime role or scanner owner
   for a write-capable session. Set `default_transaction_read_only=on`, a
   short `statement_timeout`, and use explicit `READ ONLY` transactions.
5. Do not apply or "repair" migrations, clear guardian latches, update
   `trade_decision`, delete journals, or change Render services. Collection is
   observational; an unexpected state is evidence, not something to fix.
6. Record UTC wall-clock time, deployed revision, exact command, and SHA-256
   for every raw output file. Store raw signed-GET payloads outside Git;
   commit only redacted derivatives and hashes.

## 2. Deployed revision and preflight

Record, without printing secrets:

```sh
printf 'RENDER_GIT_COMMIT=%s\n' "$RENDER_GIT_COMMIT"
printf 'T100_V40_CODE_REVISION=%s\n' "$T100_V40_CODE_REVISION"
git rev-parse HEAD
```

The artifact must bind the exact deployed SHA. If the deployed `app/` tree
differs from reviewed baseline
`5824d1fca18fc03ae4dee4a09b375868b93079d5`, stop and request a new review.

Run the read-only preflight with the controls above and capture the complete
JSON, including every blocker rather than only the artifact failure:

```sh
python -m app.t100_v40_portfolio_application --preflight --once --websocket \
  > preflight.json
shasum -a 256 preflight.json
```

Expected current outcome remains blocked while no artifact exists
(`artifact_path_or_digest_missing`). A different blocker is a new finding and
must be reviewed, not bypassed.

## 3. Stage2 / execution-epoch evidence (SELECT only)

Use the `t100_v40_signal_reader` connection. Substitute the approved signal
IDs after the account owner selects them; until then this is a diagnostic
extract, not an approval.

```sql
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '10s';

SELECT epoch_id, activated_at, live_execution_activated_at, status, reason
FROM public.t100_v40_execution_epochs
WHERE status = 'CURRENT';

SELECT id, strategy_id, symbol, p2_at, feature_at, entry_price,
       physical_episode_seq, stage_no, stage1_return_24h, stage1_atr7_pct,
       stage1_strict365, stage1_eligible, t100_tier, eligible_stage2,
       created_at, trade_decision
FROM public.t100_p2_signals
WHERE eligible_stage2 = true
  AND p2_at >= :'observed_at'::timestamptz - interval '15 minutes'
  AND p2_at <= :'observed_at'::timestamptz
ORDER BY p2_at, id;

-- Repeat for each returned signal, using its symbol and p2_at:
SELECT open_time, high, close, amount
FROM public.candles
WHERE symbol = :'symbol'
  AND interval = 'Min30'
  AND open_time < :'p2_at'::timestamptz
ORDER BY open_time DESC
LIMIT 49;

COMMIT;
```

Required independent comparison:

- exactly 49 completed, contiguous prior bars per signal;
- `feature_at = p2_at - 30 minutes`, `stage_no = 2`, correct strategy ID,
  Stage1 flags/tier and entry-price anchor to the newest prior close;
- ordering by `(p2_at, id)` matches the frozen candidate-selection order;
- when a CURRENT epoch exists, `p2_at > activated_at` strictly; a signal at
  the boundary is excluded;
- `trade_decision` is recorded for provenance only and is not a filter or a
  write target.

Hash the raw row extract and the independent row-for-row comparison. The old
`0c80e1b9` audit alone is not a substitute for this production extract.

## 4. Account, margin and native-stop evidence (signed GET only)

Use `app.t100_live_readonly_probe.ReadOnlyMexcProbe` or equivalent signed GET
calls. No POST endpoint is in scope. Collect two bookended inventories and
require critical fields to match; PnL may move, identity/quantity may not.

Endpoints used by the repository probe:

- `GET /api/v1/private/account/assets`
- `GET /api/v1/private/position/position_mode`
- `GET /api/v1/private/position/leverage?symbol=...`
- `GET /api/v1/private/account/risk_limit`
- `GET /api/v1/private/position/open_positions`
- `GET /api/v1/private/order/open_order_total_count`
- `GET /api/v1/private/stoporder/open_orders`
- `GET /api/v1/private/stoporder/list/orders` (paginated terminal history;
  one page is not exhaustive)
- `GET /api/v1/private/position/list/history_positions` (paginated history)
- `GET /api/v1/contract/detail/country` (public contract/tier detail)

For every approved symbol, record contract size, tick/price unit, min/max
volume, current short-side tier, maxVol, MMR/IMR, leverage limits, current
leverage and openType. Reconcile positions, stops and all open-order counts;
any manual/foreign position or unmatched stop is reported, never adopted.
The 2026-11-02 ISOLATED witness is stale and cannot answer this step.

A passing static stop row still has `stop_execution_certified=false`,
`exchange_atomicity_certified=false`, `entry_allowed=false` and
`live_authorization=false`. Documented fields are not a lifecycle proof.
Do not call `stoporder/place`, `stoporder/change_plan_price`,
`stoporder/change_price`, cancellation, or `order/create` in this procedure.

## 5. Guardian / emergency evidence (SELECT only)

Read the active guardian scope and outbox without clearing anything:

```sql
BEGIN READ ONLY;
SELECT scope_sha256, last_status, last_alert, revision, critical_latched,
       observed_at
FROM public.t100_guardian_incident_state
WHERE scope_sha256 = :'active_scope_012';
SELECT seq, scope_sha256, code, severity, attempts, created_at,
       last_attempt_at, delivered_at
FROM public.t100_guardian_incident_outbox
WHERE scope_sha256 = :'active_scope_012'
ORDER BY seq;
SELECT filename, applied_at FROM public.schema_migrations
WHERE filename IN (
  '033_t100_owned_emergency_close_intents.sql',
  '054_v40_guardian_retirement_monitoring_grants.sql',
  '055_v40_guardian_connection_isolation.sql'
);
COMMIT;
```

Confirm the exact migration filenames against `migrations/` before running;
if a filename differs, record the actual applied names. Review connection
limits/role grants from a read-only catalog query. Obtain the incident
responder's separate acknowledgement; a healthy readback is not an emergency
recovery drill and is not orphan-position certification.

## 6. Stop conditions and packaging

Stop and record a blocker if any of these occurs: deployed SHA mismatch,
trade-capable key, write-capable DB role, unexpected position/order/stop,
missing 49-bar history, epoch anomaly, cross-margin tier inconsistency, a
request that would mutate venue or database state, or a raw secret in output.

Package each item as: UTC timestamp, collector, exact command/endpoint,
redacted output, raw-output SHA-256, and reviewer notes. Keep raw payloads and
secret files outside Git. This collection supplies inputs for independent
review; it does not flip any artifact field, unlock a permit, or authorize
real-money execution.
