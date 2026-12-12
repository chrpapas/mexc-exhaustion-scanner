# V40 isolated fresh-start verification

This is a test-only fresh generation. It uses the existing application PostgreSQL
harness, current migrations (including 053), the actual portfolio application,
the guardian's dedicated SELECT-only reader, and an in-memory MEXC venue. No
production database, credentials, orders, latch reset, or release permit are
involved. Production incident history is retained unchanged.

## Verification

The existing CI workflow `t100-v40-postgres-isolated.yml` runs
`tests/test_t100_v40_portfolio_application.py`. Its new fresh-start test checks:

- a completely empty incident, order, reservation, dispatch, epoch and logical
  position journal after provisioning the full schema;
- the real guardian's signed GET and PostgreSQL snapshot paths for an empty
  simulated wallet;
- a genuine scanner-shaped Stage2 signal with the real default permit provider
  (no permit, no order POST);
- fail-closed behavior when the simulated account is not in hedge mode.

The existing full-lifecycle test in the same suite separately exercises the
four-slot application with simulated exchange I/O, including VOL30, split native
stops, trailing and partial/delayed exit handling. The isolated harness uses
synthetic inputs, not the complete frozen historical data. Neither a successful
fresh-start test nor the lifecycle test constitutes live venue certification
or authorization.

## Safety boundary

Run only with the repository's disposable loopback CI PostgreSQL harness.
Never point the test harness at Render or a production database. It recreates
the disposable public schema, and its existing guard requires the isolated CI
environment. The fresh-start test does not override release statuses or
construct a permit. No changes to production execution or strategy code.
