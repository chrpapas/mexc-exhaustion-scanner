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
  order counts. Metadata-bearing pages are required for a complete census;
  bare arrays are positive row evidence only and cannot prove absence.
- `assess_incident_disposition()` — returns a nonauthorizing report with an
  evidence hash and no live authorization.

Order outcome is tri-state, not a generic Boolean:

| `order_post_may_have_occurred` | Meaning |
|---|---|
| `true` | At least one actual historical order exists in the incident window. Exact order/deal reconciliation is still required before recovery. |
| `false` | No historical order exists **and the history is metadata-complete**. |
| `None` | History is incomplete or unavailable, so absence and the outcome are unknown. |

`RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING` is returned only when UID and hedge
mode are verified, all relevant leverage rows are CROSS, history is complete,
order/deals reconcile, no unexpected exchange activity is present and the
account is flat. Identity mismatches, unexpected activity and unavailable
history remain explicit blockers.

## Verified findings from regression evidence

- Complete history plus flat inventory reconciles without any order POST.
- Bare-array history cannot prove either absence or recovery.
- UID mismatch is not recovery.
- Open positions are unexpected exchange activity, not flat recovery.
- Unavailable order/position/stop history is explicitly unresolved.
- Exact order/deals reconcile; deal-volume mismatch blocks recovery.
- Scope 012 is mandatory; replacement scopes are rejected.
- HTTP 408 is classified separately as a transient request timeout, while
  400/404/409/422 are client/contract failures. No raw URL, body, credential or
  exception text is exposed.

Local tests: **7 incident-evidence tests**, plus the redacted transport and
operational-recovery suites, pass.

## Precise remaining blockers

Production still needs read-only evidence for both incident windows:

1. Metadata-complete historical order/deal pages for the exact incident windows.
2. Current UID binding, hedge-mode and relevant CROSS leverage/margin rows.
3. Open positions, open stops and open-order counts proving flat inventory,
   plus historical position and finished-stop records with no unexpected
   activity after recovery.
4. Incident-state/outbox readback confirming the two delivered criticals and
   zero pending notifications, without modifying or deleting those rows.
5. Incident-responder acknowledgement of the evidence-based disposition.

Until those are collected, the production disposition is **unresolved**, not
certified recovery. No authorizing artifact or live-trading permission is
created by this report.
