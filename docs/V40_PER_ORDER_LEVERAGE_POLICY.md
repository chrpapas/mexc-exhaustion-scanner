# V40 per-order leverage and CROSS-margin policy

**NONAUTHORIZING policy documentation. No live order or account-setting
mutation is performed by this change.**

## Incident reconstruction (2026-12-19)

Two genuine eligible Stage 2 candidates were blocked before permit issuance:

| signal | symbol | p2_at (UTC) | stage1 ATR7 % | tier | modeled notional (USDT) | frozen lot |
|---:|---|---|---:|---|---:|---:|
| 1045 | `TAKE_USDT` | `2026-12-19T02:30:00Z` | 4.060584671393546 | `LOW_100` | 14.5239156525 | 29 contracts |
| 1059 | `NOT_USDT` | `2026-12-19T17:00:00Z` | 9.356212062510407 | `HIGH_225` | 36.30978913125 | 126 contracts |

Both reached frozen admission, integer-lot quantization and risk-limit
evaluation, then ended at
`V40_APP_ACCOUNT_LEVERAGE_NOT_CONFIGURED_LEVERAGE` with
`entry_permit_result=NOT_REQUESTED`, `order_post_may_have_occurred=false`,
zero slots and zero venue POSTs.  The old guard rejected whenever the signed
`GET /api/v1/private/position/leverage` short-CROSS row did not already equal
the configured 3x (or reported a non-CROSS preference), before the entry
permit was requested.

Read-only contract-detail checks confirmed both contracts support CROSS
(`positionOpenType=3`, `maxLeverage` 50 and 20 respectively) and 3x leverage.
At review time the signed leverage GET returned 3x/CROSS, but an unopened
contract can report its default 1x preference; that preference is not the
leverage that an opening order with an explicit `leverage` parameter uses.

## MEXC documented semantics

- `POST /api/v1/private/order/create` accepts `leverage` (required when
  opening a position), `openType` (`2` = CROSS), `positionMode` (`1` = Hedge
  Mode), and `side` (`1` open long, `3` open short).
- `GET /api/v1/private/position/leverage` reports the currently configured
  per-symbol preference and maximum view; it is observed evidence, not a
  requirement that the new order's explicit leverage be pre-configured.
- Contract detail exposes `positionOpenType` (`2` CROSS only, `3` both),
  `minLeverage`, `maxLeverage` and `countryConfigContractMaxLeverage`.

## Implemented policy

`app/t100_v40_entry_leverage_policy.py` validates:

1. Contract supports CROSS (`positionOpenType in (2, 3)`).
2. Configured 3x is within the contract's minimum/maximum and country limit.
3. Signed leverage and risk-limit rows are well formed; current configured
   leverage/open type is recorded but does not block an unopened contract.
4. Account tier maxima remain observed inputs to the existing exact-lot
   leverage plan; nothing silently substitutes a lower leverage or resizes
   the frozen lot.

The opening order built by
`t100_v40_logical_position_executor.build_v40_entry_order_payload()` always
contains the explicit configured `leverage`, `openType=2`,
`positionMode=1`, `type=5`, the correct `side`, and the attached SL75
`stopLossPrice`.  No leverage-setting endpoint is called and no account
setting is changed.

Failure codes before permit/POST are precise and fail closed:

- `V40_APP_CONTRACT_LEVERAGE_UNSUPPORTED`
- `V40_APP_CONTRACT_CROSS_MARGIN_UNSUPPORTED`
- `V40_APP_ACCOUNT_LEVERAGE_EVIDENCE_INCOMPLETE`
- `V40_APP_HEDGE_MODE_REQUIRED` (existing account guard)

If MEXC explicitly rejects an opening order (`success=false`), the existing
fenced executor reconciles by exact `externalOid`, never resends the POST,
and records REVIEW with `V40_LOGICAL_CHILD_POST_REJECTED_NO_RETRY`.
Ambiguous transport outcomes remain `V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY`
unless exact GET reconciliation finds the order.

Nothing in Stage 2 selection, ranking, admission, frozen lot sizing, four-slot
limits, CROSS 3x target, SL75 stops, permits, leader fencing, kill switch or
guardian policy changes.
