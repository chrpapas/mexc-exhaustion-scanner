# V40 Real First-Canary Execution Worker — Operator Runbook

This document describes the **operator-controlled** activation of the real MEXC
execution worker for the FIRST V40 single-position canary trial. The worker is
non-autonomous: it HALTS at startup until every activation flag below is set and
a certified transport permit exists. It never retries an ambiguous POST, never
duplicates a consumed signal, and never touches BOXWAVE or the legacy paper/trader
services.

- Worker module: `app.t100_v40_render_real_canary_worker.py` (`--run`)
- Blueprint (DRAFT): `deploy/v40-real-canary-worker.render.yaml`
- Scope: at most ONE short, CROSS 1x, notional ≤ 12.50 USDT, native SL75 stop,
  separately routed CLOSE-ONLY emergency watch.

---

## Prerequisites (database owner / operator, not the worker)

1. **Migrations** — `031_t100_live_v40_four_slot_reservations.sql`,
   `032_t100_live_v40_dispatch_claims.sql`, and the durable-state/lease tables
   (027–030) are applied. The one-shot claim journal is created by
   `t100_v40_claim_journal_migration.py` (run once, explicitly, never from a worker).
2. **Two separated SQL roles** (never the owner/scanner DSN):
   - Source reader — SELECT-only over `t100_p2_signals`/`candles`/`funding_rates`
     (migration `045_v40_exit_candle_reader_grants.sql` and the signal-reader role
     provisioned in `t100_v40_signal_reader_role_provision.py`).
   - Executor runtime — narrowly scoped immutable-journal writes only
     (`037_v40_guardian_reuse_existing_runtime_incident_grants.sql`).
   The two DSNs MUST differ (`T100_V40_SIGNAL_READER_DSN != T100_V40_EXECUTOR_RUNTIME_DSN`);
   the worker rejects a shared DSN.
3. **Emergency close schema** — migration `040_v40_emergency_close_once_claim.sql`
   (verified at startup via `verify_runtime_first_canary_close_claim_schema`).
4. **Dedicated pilot MEXC API key** — separate from any production key; the worker
   verifies the key's permissions via a signed GET.

## Deployment

1. Sync the DRAFT blueprint `deploy/v40-real-canary-worker.render.yaml` as a
   **separate** Blueprint. `autoDeployTrigger` is `off`; all activation flags are
   `false`/`paper`/kill-switch-on, so the first deploy only HALTS with a fixed
   redacted status. It cannot place an order.
2. Fill the `sync: false` secrets in the Render Dashboard (never in the repo):
   `T100_V40_SIGNAL_READER_DSN`, `T100_V40_EXECUTOR_RUNTIME_DSN`, `MEXC_API_KEY`,
   `MEXC_API_SECRET`, `T100_V40_DISCORD_WEBHOOK_URL`.

## Activation (operator, explicitly and separately)

The account owner flips ONLY these flags when — and only when — the independent
release review is complete and they accept real funds at risk:

| Env var | Safe value | Activation value |
|---|---|---|
| `T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED` | `false` | `true` |
| `TRADING_MODE` | `paper` | `live` |
| `EXECUTION_ENABLED` | `false` | `true` |
| `T100_V40_FIRST_REAL_SIGNAL_PRODUCTION_TRIAL_ACCEPTED` | `false` | `true` |
| `T100_EXECUTION_MODE` | `paper` | `live` |
| `T100_LIVE_ORDER_API_ENABLED` | `false` | `true` |
| `T100_LIVE_KILL_SWITCH` | `true` | `false` |
| `T100_LIVE_OPERATOR_CONFIRM` | (unset) | `I_UNDERSTAND_MEXC_REAL_FUNDS_AT_RISK` |

The worker additionally requires the certified transport permit
(`require_certified_transport_permit`) and `LIVE_ADAPTER_STATUS` to be in the
canary-restricted state. No environmental boolean can fabricate those certificates.

The account owner makes this decision; nothing in this repository activates
real-money execution automatically.

## Verification before activation

```bash
# Run offline (no MEXC key, no live permit) — must report a fixed redacted HALT:
python -m app.t100_v40_render_real_canary_worker --run
# Health/status checks (read-only, no POST):
python -m app.t100_v40_render_executor_disabled_worker
```

After activation, monitor Discord for entry/exit/stop/error/connection notices,
and confirm every emitted status keeps `live_authorization`/`exchange_posts`
consistent with the single-canary scope.
