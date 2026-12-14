# Substantive pre-trade verification and Render read-only diagnostics

**NON-AUTHORIZING. No exchange outcome is certified by this document. No
command below may submit an order, stop, amendment, cancellation, leverage
change, migration, latch reset or Render service change.**

Current source baseline for the administrative supervised-trial policy:
`31e93035e5f92f54e78e4f2e708c384fd4ce323e`. Any eventual artifact must bind
the actual deployed SHA, not automatically this documentation revision.

## 1. Substantive requirements verifiable from existing evidence today

| Requirement | Concrete finding today | Still required before an artifact |
|---|---|---|
| Strategy implementation/parity | Existing current-baseline replay and exact reconciliation account for all 108 positions, all 67 quantity differences and the final-equity gap to a `-0.0000058013098` residual. No further backtest is needed for this evidence set. | Owner or technical reviewer must accept that evidence as `full_strategy_108_trade_parity_verified`; tolerance is not exact full-path parity and is not live execution certification. |
| Administrative release approval | `independent_live_release_review_verified` is administrative, not an exchange outcome. At `31e9303`, explicit owner supervised-trial authorization and risk acceptance can replace it **only** in the supervised-validation schema. Normal release still requires independent review. | Exact owner-approved signal IDs/slots/caps/windows and actual deployed-SHA binding. No waiver of substantive evidence. |
| Native attached-stop request contract | Code and current docs separate documented request fields from venue outcomes: position-origin/`orderId=0` or exact verified filled-entry origin, `state=1`, `isFinished=0`, `positionType=2`, `triggerSide=0`, `errorCode=0`, `stopLossType=0`, `stopLossReverse=2`, `lossTrend=1`, explicit volume modes and full effective quantity. Amendments construct only `change_plan_price` with `stopPlanOrderId`, `stopLossPrice`, `lossTrend=1`, `stopLossReverse=2`, durable SUBMITTING and no retry. | Owner/reviewer may attest the documented request contract after reading it. Do **not** mark `exact_native_market_stop_lifecycle_verified` or `stop_amendment_terminal_reconciliation_verified` true. |
| Emergency owned-close mechanics | Implementation matches its documented narrow scope: one checkpoint-owned CROSS 1x short, immutable revisions and ACK intent, exact filled origin, two equal signed frames with exactly one position and zero stops/orders, one durable claim, one exact-position market CLOSE_SHORT, no `reduceOnly`, no retry, exact deal set plus two flat account/symbol GETs before CLOSED. | Emergency attestation and incident-responder acknowledgement. No live drill, full-portfolio recovery or orphan adoption is claimed. Migration 033 being applied is not a running emergency worker. |
| Exchange-outcome fields | Native-stop lifecycle, live SL75 survival, trailing/delayed exit, amendment terminal reconciliation and four-slot close/funding have no genuine production evidence. | All five remain `false`; no existing engineering evidence should be used to flip them. |

### Native-stop findings that remain unresolved

- Exact live position-stop `id` to `stopPlanOrderId` mapping has not been
  witnessed.
- Placement prose says total stop quantity must be strictly less than closable
  quantity, conflicting with required full-volume protection and the reported
  greater-than rejection. One isolated BTC one-contract acceptance does not
  settle CROSS or other symbols/volumes.
- Market-stop limit-price documentation is inconsistent; ACK meaning and
  same-price ID reuse/asynchronous volume behavior are unverified.
- Entry fill to verified active protection is non-atomic; no measured maximum
  uncovered interval exists.
- Trigger execution, amendment retained semantics, cancellation envelope and
  terminal-history agreement are unobserved.
- `LIVE_NATIVE_STOP_AMENDMENT_STATUS="UNVERIFIED_CURRENT_DOCS"` remains active;
  the concrete stop transports still halt before GET/POST. This must not be
  changed to make an experiment pass.

### Emergency findings that remain unresolved

- This is not a shared-account/full-portfolio liquidator: any additional
  manual/foreign position, stop or open order fails closed. Orphan/manual
  positions are never adopted.
- Partial closes are never certified; an ACK, missing position or HTTP success
  alone is not flat proof.
- No isolated running emergency worker or genuine missing-stop close/restart/
  concurrent-claimant/partial-fill drill has been evidenced.
- `python -m app.t100_v40_emergency_runner --once` and `--watch` are **not**
  read-only: with their required live controls they can submit a close. Do not
  use them for the diagnostics below.

## 2. Production data that is still required

Unfinished substantive items are limited to:

1. Exact approved Stage2 signal selection and production row/49-bar/CURRENT
   epoch proof (`genuine_stage2_ordering_and_candidate_selection_verified`).
2. Current account/CROSS-tier/equity/contract evidence and exact unchanged lot
   plan (`independent_current_cross_margin_tiers_verified` and the positive
   `modeled_sl75_stress_collateral_surplus_usdt`).
3. Entry-time guardian/account/key/journal evidence and the exact owner scope
   values (signal IDs, slots, gross cap, loss window, artifact window).
4. Emergency responder acknowledgement and honest emergency attestation.

## 3. Render Shell: common safe controls

Use **Render → `mexc-v40-portfolio-application` → Shell** for the application
commands. Do not run them from the scanner or a manual-position service.
Credentials and DSNs must already be present in that service's secret
configuration. Do not print or save them in Git.

```sh
export T100_EXECUTION_MODE=paper
export TRADING_MODE=paper
export EXECUTION_ENABLED=false
export T100_LIVE_ORDER_API_ENABLED=false
export T100_LIVE_KILL_SWITCH=true
export T100_V40_EXECUTOR_DISABLED_WORKER=true
export T100_V40_EXECUTOR_KEY_PREFLIGHT_ENABLED=true
```

Keep `T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED=false`. Save command outputs
outside Git and record their SHA-256.

## 4. Stage2 and account-intake diagnostic

Service: **`mexc-v40-portfolio-application` Shell**.

```sh
python -m app.t100_v40_render_signal_intake --once
```

Required output:

- `fresh_source_verified = true`
- the selected `signal_id`, `symbol`, `tier` and `pre24_vol_pct` (VOL30 must be
  below 30)
- `current_flat_account_verified = true`
- `account_equity_usdt` and `theoretical_v40_notional_usdt`
- `exact_lot_and_cross_risk_verified`, `native_stop_execution_verified`,
  `durable_entry_claim_verified`, `native_trailing_exit_verified` remain false

A valid empty batch means no fresh signal is currently selectable; do not use
an older row to manufacture eligibility. If a candidate is selected, retain its
ID for the next diagnostic.

### Exact row, epoch and 49-bar proof for that selected ID

Set `SIG_ID` to the selected positive ID. This uses only the restricted reader
DSN and SELECT statements:

```sh
export SIG_ID=<selected-positive-stage2-id>
python - <<'PY'
import asyncio, json, os
import asyncpg

async def main():
    pool = await asyncpg.create_pool(
        os.environ["T100_V40_SIGNAL_READER_DSN"], min_size=1, max_size=1,
        server_settings={"default_transaction_read_only": "on"},
    )
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                epoch = await conn.fetch(
                    "SELECT epoch_id,activated_at,live_execution_activated_at,status "
                    "FROM public.t100_v40_execution_epochs WHERE status='CURRENT'"
                )
                signal = await conn.fetchrow(
                    "SELECT id,strategy_id,symbol,p2_at,feature_at,entry_price,"
                    "physical_episode_seq,stage_no,stage1_return_24h,stage1_atr7_pct,"
                    "stage1_strict365,stage1_eligible,t100_tier,eligible_stage2,created_at "
                    "FROM public.t100_p2_signals WHERE id=$1", int(os.environ["SIG_ID"])
                )
                bars = await conn.fetch(
                    "SELECT open_time,high,close,amount FROM public.candles "
                    "WHERE symbol=$1 AND interval='Min30' AND open_time<$2 "
                    "ORDER BY open_time DESC LIMIT 49",
                    signal["symbol"], signal["p2_at"],
                )
                print(json.dumps({
                    "current_epoch_count": len(epoch),
                    "epochs": [dict(r) for r in epoch],
                    "signal": dict(signal),
                    "prior_bar_count": len(bars),
                    "prior_bars": [dict(r) for r in bars],
                }, default=str, sort_keys=True))
    finally:
        await pool.close()

asyncio.run(main())
PY
```

Required review: exactly one CURRENT epoch, NULL
`live_execution_activated_at`, `p2_at > activated_at`, aligned
`feature_at = p2_at - 30 minutes`, exactly 49 contiguous completed bars, correct
strategy/Stage1/tier fields and entry-price anchor to the newest prior close.
This is the raw evidence for the Stage2 attestation, not a permit.

## 5. Current CROSS tier and exact-candidate diagnostic

Service: **`mexc-v40-portfolio-application` Shell**.

Use the selected symbol and the exact unchanged frozen contract quantity:

```sh
export SYMBOL=<selected-symbol>
export CONTRACTS=<exact-frozen-contract-quantity>
python -m app.t100_live_candidate_tier_observer_cli \
  --symbol "$SYMBOL" --contracts "$CONTRACTS"
```

Required output:

- `status = CANDIDATE_CURRENT_PRIVATE_TIER_COMPARED_NONAUTHORIZING`
- `public_contract_eligible = true`
- `public_metadata_two_get_consistent = true`
- `private_short_tier_observed = true`
- `private_risk_two_get_consistent = true`
- `private_cross_mode_observed = true`
- `candidate_quantity_evaluated = true`
- `current_private_mmr_not_below_public = true`
- `private_current_volume_cap_covers_candidate = true`

If `higher_tier_requires_recheck` is true or any of those fields is false, the
exact candidate/tier evidence is not acceptable. The CLI's false liquidation,
native-stop and authorization flags are expected; do not reinterpret this as a
live certificate.

## 6. Current account inventory and ownership

Service: **`mexc-v40-portfolio-application` Shell**.

```sh
python -m app.t100_live_current_inventory_cli
```

Required output:

- `account_reconciliation_status = FLAT_ACCOUNT_RECONCILED_NONATOMIC`
- `account_reconciled = true`
- zero open-position/stop/limit/plan/track counts in the allowlisted fields
- no `observed_nonflat_without_current_tpsl`, unrelated in-flight orders or
  unowned stop/order blocker

The output is deliberately non-atomic and non-authorizing. Any manual/foreign
position is a blocker for the dedicated trial account, not a position to adopt.

For the restricted SQL plus GET-only restart/provenance audit:

```sh
python -m app.t100_live_four_slot_readonly_cli --restart-preflight
```

Supply the existing restricted runtime DB password and Render PostgreSQL
External URL only at the hidden prompts. Required output is flat or an exact
owned/managed provenance match (`FLAT_OBSERVED_NONAUTHORIZING` or exact managed
equivalent). `UNOWNED_OR_MISSING_CHECKPOINTS`, stop/count mismatch, changed
bookends or an ambiguous origin is a blocker.

## 7. Guardian, retirement and full preflight

Service: **`mexc-v40-portfolio-application` Shell**, using the independent
guardian-reader DSN already configured for `mexc-t100-v40-canary-guardian`.
Do not use the guardian's incident-writer DSN for this check.

```sh
T100_V40_EUL789_FORENSIC_READONLY=true \
  python -m app.t100_v40_legacy_retirement_cli --verify-guardian
```

Required output includes `verified=true`, `epoch_current=true`,
`live_execution_activated=false` and status
`V40_EUL789_RETIREMENT_CONSISTENCY_VERIFIED_NONAUTHORIZING`.

Then:

```sh
python -m app.t100_v40_portfolio_application --preflight --once --websocket
```

Required output before considering an artifact:

- `configuration_validated`, `source_role_verified`, `ledger_role_verified`,
  `writer_role_verified`, `writer_privileges_verified` all true
- `account_uid_binding_verified`, `api_key_permissions_verified`,
  `guardian_ready`, `legacy_recovery_verified`,
  `retirement_consistency_verified_by_runtime_reader`,
  `integrated_application_wired`, `websocket_verified` all true
- every blocker and `artifact_failures` recorded, not only
  `artifact_path_or_digest_missing`

No field in this output is native-stop exchange certification or live
authorization.

## 8. Exact remaining operator actions

1. Select and approve one exact current Stage2 signal, its unchanged frozen lot,
   `max_open_positions=1`, gross cap, daily-loss cap and shortest artifact
   window; do not resize to fit 1x.
2. Run sections 3–7 and retain the raw redacted outputs/hashes for Stage2,
   CURRENT epoch, 49 bars, CROSS tier, account ownership, guardian and
   retirement/preflight evidence.
3. Independently compute and record the positive SL75 collateral-surplus
   decimal using that current snapshot and exact lot. If it is not positive or
   the exact lot cannot fit 1x, stop; do not reduce the lot.
4. Obtain the incident responder's acknowledgement of the exact owned-close
   runbook and partial-fill/slippage risk. Emergency attestation must not claim
   an unobserved drill or orphan recovery.
5. Only then have the owner/reviewer populate substantive fields in the
   supervised-validation artifact from that evidence. Keep the five deferred
   outcome fields `false`; owner risk acceptance may replace only the
   administrative independent release-review field at `31e9303`.
6. Bind the artifact to the actual deployed SHA, store it only as a Render
   secret file, and re-run preflight with its path/digest. Any blocker still
   returns no permit.
