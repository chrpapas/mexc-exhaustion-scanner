# V40 four-slot restart witness — 15 December 2026

Scope: verification only, on deployed release 08c0b4ba. No production configuration,
exchange POST, database mutation, authorization, or strategy change.

Existing coverage includes single-position integrated guardian restart, partial
native-stop residual, closed accounting, and a synthetic four-slot pure assessor
fault matrix. The first-pilot emergency runner is a separate narrow single-owned
position procedure, not a full portfolio recovery executor.

This review adds thirteen cases exercising the existing logical guardian's
read-only bookend orchestration with four logical slots and fake ledger/GET
observations. It tests four OPEN positions, a mixed OPEN/CLOSING/ENTERING
portfolio, ledger/position/stop drift, inventory incompleteness and count drift,
foreign order counts, uncertain or missing child origin, wrong exit side,
GET failure, and wrong hedge mode. All reports must remain non-authorizing.
The mixed case checks three venue positions and a fourth durable ENTERING slot;
it is not a four-live-position execution test. The synthetic completeness
report does not establish real venue completeness or atomicity.

A read-only production database count at review time showed zero active logical
positions, unresolved child orders, native stop fills, finalized logical
accounting, and V40 emergency claims. It therefore cannot supply evidence of
actual four-slot recovery, exchange finality, or emergency execution. The tests
do not certify those outcomes, and do not alter any current guardian policy.

Remaining evidence: authenticated production restart/recovery observations for
owned positions, native stop execution and partial close finality, and independent
review of the full-portfolio emergency recovery procedure. Do not substitute
synthetic cases for exchange evidence.

## Restricted PostgreSQL and HTTP fixture integration

A further CI-only test seeds four logical rows directly in the ephemeral PostgreSQL fixture and corresponding in-memory venue positions/stops, without invoking the executor or a permit provider. It reopens the actual restricted guardian pool and signed GET transport twice, checks the complete unchanged snapshot, then verifies a fourth-slot protection deficiency is detected after another reader restart. It asserts no mock HTTP POST and no observed ledger mutations. The simulated venue is not real exchange evidence; production recovery remains unverified. This test requires the existing PostgreSQL CI harness.
