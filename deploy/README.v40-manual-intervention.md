# V40 manual intervention — staged implementation

This branch implements the reporting foundation only. It does not authorize or
adopt manual orders. The existing account ownership, fencing, guardian, and
protection requirements remain unchanged. No production configuration changes.

## Implemented
- Record the original quantized EntryIntent and signed margin feasibility plan
  after strategy admission, depth and legacy reconciliation checks.
- Send that snapshot only to private portfolio Discord after the cycle, with
  signal-specific outcome classification. Uncertain order outcomes never
  imply a confirmed failure. No manual replacement instruction is emitted.
- Report observed unowned position identity, direction, mode, size, average
  entry and stop count to private errors. Stops counted are not certified.

## Remaining implementation before manual intervention can be enabled
- Durable intent reservation and identity for manual order and partial fills;
  exactly-once transaction for exchange fill provenance and ownership.
- Confirm terminal outcome of any automated attempt, independent signed
  account inventory, paginated order/deal history, and no competing pending
  orders. Match to an eligible admitted signal; reject unrelated inventory.
- Persist actual entry fill quantity, price, fees, execution time, and verified
  native full-volume stop. Preserve reference-price strategy semantics and
  avoid retroactive trailing decisions before the actual entry.
- Reconcile manual partial/full exits with distinct immutable exchange order
  and deal identities, preserve quota and final funding/fee accounting.
- Guardian, logical executor, permit providers and restart recovery must
  agree on the same origin and conservation model. Count manual logicals
  in four-slot capacity and portfolio risk only once.
- Exercise all new paths against isolated PostgreSQL and MEXC fixtures, with
  timeouts, races, restart, duplicate fills, protection mismatches and mixed
  automated/manual slots, before any production change.

## Second stage: verified fill evidence
- The new read-only reconciliation module validates final order/deal sets
  against two stable REST inventory/history observations, verifies conservation
  of entry/exit quantities, side, cross mode, leverage, entry average and
  remaining native stop coverage. It classifies open, partial-close and
  full-close evidence without claiming adoption.
- The draft staging schema binds observed orders and deal IDs to a signal and
  venue position in one append-only transaction; retries are idempotent and
  conflicting attribution rolls back. The schema is not a production migration.
- A bare history array cannot prove absence of additional orders. Current
  isolated venue fixtures return that shape; the new tests use explicit
  metadata-bearing fixtures and reject bare arrays. Confirm the actual venue
  pagination contract before connecting this observer to the live application.
- Still required: durable admitted-intent reservation, authenticated matching
  to the signal, independently verified terminal zero-fill automated attempts,
  transactionally binding evidence to the live position/child ledger, native
  stop lifecycle, manual exit quota/fees/funding, guardian integration,
  production migration/catalog and restart/duplicate tests.

## Third stage: draft logical-ledger projection
- Fenced reservation for a confirmed, durably journaled zero-fill automated
  attempt only, within the original admission bar. No retry or order POST.
- Fenced, transactional projection of staged protected entry evidence to the
  existing logical/child ledger, counted by the normal four-slot counter.
  Explicit local manual child keys are bound to actual exchange order IDs.
- External partial/full close projection preserves trailing state and records
  quantities/fees/bar for the existing quota journal; full close enters the
  existing accounting path. Proven non-native order origins are required.
- These operations are NOT called by the production application. Draft SQL is
  intentionally outside migrations. Tests use synthetic verified fill evidence.
- Remaining: real signed evidence provenance, independent native-origin checks,
  reservation integration with admission and guardian, handling pending/ambiguous
  automated attempts, automatic WebSocket-triggered invocation, end-to-end
  accounting and stop management tests, production schema review. Arbitrary
  unmatched positions and stale entries are not adopted.

The official MEXC historical-orders endpoint lists required symbol and states,
optional time bounds and page metadata, but its example returns a bare array.
The draft observer now explicitly scopes signed GETs to symbol, all states and
the requested time window; it still rejects responses lacking page metadata.
https://www.mexc.com/api-docs/futures/account-and-trading-endpoints/get-all-historical-orders
