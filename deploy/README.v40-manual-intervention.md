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
