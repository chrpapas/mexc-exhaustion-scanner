# V40 manual intervention — reconciliation implementation

Reconciles manually executed strategy trades alongside automated trades inside
the existing four-slot portfolio execution architecture. Every automated order,
permit, sizing, leverage, native-stop and trailing-exit rule is preserved. The
manual path never posts an order, issues a permit or mutates protection: it only
reserves confirmed zero-fill attempts, adopts independently verified venue fills
and journals verified external closes.

## Implemented

- **Entry plan and failure reporting** — the exact quantized `EntryIntent` and
  signed cross-margin feasibility plan are snapshotted after admission and sent
  to the private portfolio Discord channel with a signal-specific outcome
  classification (`PROTECTED_ENTRY_VERIFIED`, `NO_FILL_RECONCILED`,
  `OUTCOME_UNCERTAIN_RECONCILE`, `NO_ENTRY_PERMIT`). Unowned venue inventory is
  reported to the private errors channel without claiming adoption.
- **Fill reconciliation** (`t100_v40_manual_fill_reconciliation.py`) — verifies
  final order/deal sets against two stable REST inventory/history observations,
  checks exact conservation of entry/exit quantity, side, cross mode, leverage,
  entry average and remaining native-stop coverage, and classifies open,
  partial-close and full-close evidence.
- **Immutable evidence staging** — observed orders and deal IDs are bound to a
  signal and venue position in one append-only transaction; retries are
  idempotent and conflicting attribution rolls back (migration 058).
- **Fenced lifecycle bridge** (`t100_v40_manual_lifecycle.py`) — durable
  zero-fill reservation within the original admission bar, transactional
  projection of a verified protected entry into the logical/child ledger (counted
  once by the normal four-slot counter), and journaling of verified external
  partial/full closes without resetting trailing state (migration 059).
- **Cycle wiring** (`t100_v40_manual_reconciliation.py`) — a flag-gated
  coordinator that reserves a confirmed zero-fill entry and adopts an unowned
  venue position that exactly matches an open reservation. Off by default.

## Historical-order API discrepancy (resolved)

The production MEXC order-history shape diagnostic (PR #194, deployed to the
Guardian) confirmed that the dedicated T100 subaccount returns a **bare array**
for `GET /api/v1/private/order/list/history_orders` — no pagination metadata
(`pageSize`/`totalCount`/`totalPage`/`currentPage`). The fill census now accepts
both shapes as *positive* order evidence:

- a metadata-bearing object gives a verifiable complete paginated census;
- a bare array whose page is short (< page size) is exhausted, and a full bare
  page is followed by one more signed GET whose empty next page ends the census.

A bare array never proves absence. The caller still requires a stable second
census read, unchanged signed inventory witnesses, and the exact conservation
check before any adoption or close is journaled.

## Migration and catalog

- `migrations/058_v40_manual_evidence.sql` — `t100_v40_manual_evidence`,
  `t100_v40_manual_order_evidence`, `t100_v40_manual_deal_evidence` (append-only,
  SELECT/INSERT to `t100_live_executor_runtime`).
- `migrations/059_v40_manual_lifecycle.sql` — `t100_v40_manual_reservations` and
  a widened `t100_v40_child_orders.external_oid` CHECK that admits the local
  `v40m<venue order id>` ledger key for a RECONCILED manual child bound to its own
  exchange order ID (a strict superset of the automated `v40e`/`v40x` keys).

Regenerating the pinned schema catalog after a migration change:

```
T100_V40_WRITE_SCHEMA_CATALOG=yes python -m pytest \
  tests/test_t100_v40_schema_reconciliation.py::test_expected_catalog_is_current
```

## Enabling manual reconciliation

Manual reconciliation is gated by `T100_V40_MANUAL_RECONCILIATION_ENABLED=true`
and remains off by default so the existing unowned-exposure halt and operator
review paths are unchanged. Enable it only after the isolated PostgreSQL and
MEXC fixture integration tests pass.

## Remaining before live enablement

- Determine the positively-verified non-native order IDs for external closes
  (completed stop history plus order provenance), then call
  `reconcile_external_close`; today that set must be supplied by an operator.
- Exercise the flag-gated cycle wiring end-to-end against isolated PostgreSQL and
  MEXC fixtures, including duplicate orders, partial exits, full exits, restart
  recovery, protection mismatches and mixed automated/manual slots.
- Regenerate the pinned schema catalog and review the production migration apply.
