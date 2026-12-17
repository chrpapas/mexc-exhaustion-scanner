# Scope-012 incident disposition — December 16, 2026 (UTC)

**NONAUTHORIZING. No critical latch is cleared, no replacement scope is created,
no exchange order is submitted and no recovery certification is asserted.**

## Incident windows

| Time (UTC) | Event | Evidence-based classification |
|---|---|---|
| 02:03:37 | PostgreSQL transient connectivity failure | `DEGRADED_DATABASE_CONNECTIVITY`; transient only, not a strategy or venue execution defect. |
| 02:04:44 | Guardian recovered | Recovery observation only; does not clear incident history. |
| 08:10:16 | Application account UID verification failure | `IDENTITY_MISMATCH`; no order or recovery may be inferred. |
| 08:10:22 | Application `VenueReadHalted` | A generic `order_post_may_have_occurred` flag is not evidence of an order. Exact external-OID/order/deal history is required. |
| 08:10:25 | Guardian `FIRST_POSITIONS_HTTP_OTHER_HALT` | HTTP_OTHER remains `INCIDENT_REVIEW_REQUIRED`, not a transient-connectivity pass and not evidence of an order. HTTP 408 is separately classified as a transient request timeout; 400/404/409/422 are client/contract failures. |
| 08:10:34 | Guardian recovered | Recovery observation only. |
| 08:10:42 | Portfolio application recovered | Recovery observation only. |

Both critical notifications were delivered. Current production inventory is flat,
with zero logical positions, emergency claims, residual claims and pending
incident notifications. Scope 012 and every earlier incident/outbox row remain
immutable.

## Implemented evidence collector

`app/t100_v40_scope012_incident_evidence.py` provides:

- `collect_incident_evidence()` — signed-GET-only historical orders, exact
  order/deal records, open and historical positions, open/finished stops,
  account assets, UID binding, position mode, leverage/margin rows and open
  order counts.
- `assess_incident_disposition()` — returns a nonauthorizing report with an
  evidence hash and no live authorization.

### Response contracts and validation

- Historical order and historical-position pages accept either metadata-bearing
  page objects or bare arrays. Only metadata-bearing pages can prove a complete
  census. Bare arrays are positive row evidence only and can never prove that
  later rows do not exist.
- The finished-stop endpoint returns bare arrays only. The collector pages until
  a short/empty page (bounded) to collect positive evidence, but always reports
  `stop_history_complete=False` for array pages. A synthetic metadata-bearing
  page may support completeness only in tests.
- Metadata-bearing pages are validated for exact `pageSize`, `currentPage`,
  `totalPage`/`totalCount` consistency, stable totals across pages, unchanged
  response shape, per-page row counts and final retrieved row count.
- Order, position, stop and deal identities are validated (positive/ASCII
  numeric identities, non-duplicate order/position/stop/trade identities) and
  timestamps must be positive integer milliseconds with nondecreasing
  create/update timestamps. Deal timestamps must not precede the order.
- Open positions, open stops, order counts, assets, leverage rows and deal rows
  are validated and summarized inside fixed-code collection barriers so
  malformed venue data becomes an explicit evidence error instead of an
  uncaught exception or raw venue text.

### Order outcome and reconciliation

`order_post_may_have_occurred` is tri-state, not a generic Boolean:

| `order_post_may_have_occurred` | Meaning |
|---|---|
| `true` | At least one actual historical order has `createTime` inside the incident window. Exact order/deal reconciliation is still required before recovery. |
| `false` | No historical order was created inside the window **and the order history is metadata-complete**. |
| `None` | Order history is incomplete or unavailable, so absence and the outcome are unknown. |

Orders created before the window whose `updateTime` falls inside the window are
treated as unresolved pre-existing activity, not as an in-window order POST.

Historical positions and finished stops are reconciled against the incident
window and the observed orders/deals:

- Positions are relevant when created/updated inside the window or linked to a
  window-touched order. Finished stops are relevant when their timestamps fall
  inside the window or when they link to a touched order/position.
- Touched orders require valid side/state, exact deal volume totals, valid deal
  timestamps/identities and an observed historical position when filled.
- Closing orders, executed stops and linked order identities must agree with the
  historical position, including symbol/position identity and close-volume
  reconciliation.
- Missing linked positions, unverified stop execution orders, incomplete
  history and inconsistent volumes are unresolved. Unaccounted closed positions,
  unaccounted finished stops, open inventory/orders/stops and inconsistent
  activity are unexpected exchange activity.
- `RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING` is returned only when UID and
  hedge mode are verified, all relevant leverage rows are CROSS, history is
  complete, order/deals/positions/stops reconcile, no unexpected exchange
  activity is present and the account is flat.
- Disposition statuses remain `UNEXPECTED_EXCHANGE_ACTIVITY`,
  `IDENTITY_MISMATCH`, `RECOVERY_EVIDENCE_INCOMPLETE` and
  `RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING`.

## Standalone read-only diagnostic CLI

`app/t100_v40_scope012_incident_evidence_cli.py` is a standalone signed-GET-only
operator diagnostic:

```text
T100_V40_SCOPE012_INCIDENT_EVIDENCE_READONLY=true
T100_V40_ACCOUNT_PROFILE=DEDICATED_WEB_PILOT
MEXC_API_KEY=...
MEXC_API_SECRET=...
T100_V40_ACCOUNT_UID_SHA256=<sha256 of the pinned decimal UID>

python -m app.t100_v40_scope012_incident_evidence_cli
python -m app.t100_v40_scope012_incident_evidence_cli --incident 1
python -m app.t100_v40_scope012_incident_evidence_cli \
    --window-start 2026-12-16T08:10:16Z \
    --window-end 2026-12-16T08:10:42Z
```

- Defaults to the two recorded December 16, 2026 UTC windows; `--incident 1`,
  `--incident 2` or explicit UTC `--window-start`/`--window-end` select a
  bounded window (maximum 24 hours).
- Extends the existing `GetOnlyMexcTransport` allowlist with only the signed GET
  `/api/v1/private/order/list/history_orders` endpoint and strict
  `page_num`/`page_size` query validation. The transport exposes no POST
  capability. No database writes, latch changes, replacement scopes or
  authorization changes occur.
- Output is redacted JSON with fixed statuses/reasons, completeness flags,
  counts and the evidence hash only — no identifiers, symbols, balances,
  credentials, URLs, raw payloads or exception text.
- Exit code `0` only when every requested window reaches
  `RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING`; any configuration error,
  unresolved/incomplete/unexpected evidence or connection failure exits `2`.
  Exit code `0` is still a nonauthorizing diagnostic result, not permission to
  trade.

## Verified findings from regression evidence

- Complete metadata history plus flat inventory reconciles without any order
  POST.
- Bare-array history is positive row evidence only and cannot prove either
  absence or recovery.
- The actual `ReadOnlyMexcProbe` finished-stop array contract is exercised:
  full array pages are paginated, never marked complete, and never yield a
  verified disposition.
- Actual-probe historical order metadata pages and bare-array historical
  position pages are covered as positive-only/completeness-distinguished
  evidence.
- Unstable pagination metadata, wrong total row counts, duplicate identities,
  non-ASCII identities and invalid/non-monotonic timestamps are rejected.
- Historical positions/stops updated or linked inside the window are
  reconciled; unaccounted positions/stops and incomplete stop/order evidence
  block verified disposition.
- UID mismatch is not recovery.
- Open positions are unexpected exchange activity, not flat recovery.
- Unavailable order/position/stop history and unavailable inventory are
  explicitly unresolved and not reported as flat.
- Exact order/deals reconcile; deal-volume, close-volume, order/position symbol
  and stop-execution-order mismatches block recovery.
- Scope 012 is mandatory; replacement scopes are rejected.
- The standalone CLI enforces existing account configuration, redacts output,
  allows only signed GETs including the history-orders census endpoint, reports
  nonauthorizing statuses and exits nonzero unless reconciled.
- HTTP 408 is classified separately as a transient request timeout, while
  400/404/409/422 are client/contract failures. No raw URL, body, credential or
  exception text is exposed.

Local tests: **25 incident-evidence tests** (including actual-probe contract and
CLI allowlist/redaction tests), plus the guardian/affected and offline suites,
pass.

## Precise remaining blockers

Production still needs read-only evidence for both incident windows:

1. Metadata-complete historical order/deal pages for the exact incident windows.
2. Current UID binding, hedge-mode and relevant CROSS leverage/margin rows.
3. Open positions, open stops and open-order counts proving flat inventory, plus
   historical position and finished-stop records with no unexpected activity
   after recovery. The current finished-stop endpoint returns bare arrays
   without pagination metadata, so stop-history completeness cannot be proven
   with that contract; verified disposition may remain impossible without an
   explicit accepted end-marker/completeness decision.
4. Incident-state/outbox readback confirming the two delivered criticals and
   zero pending notifications, without modifying or deleting those rows.
5. Incident-responder acknowledgement of the evidence-based disposition.

Until those are collected, the production disposition is **unresolved**, not
certified recovery. No authorizing artifact or live-trading permission is
created by this report.
