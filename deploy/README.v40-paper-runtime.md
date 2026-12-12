# V40 Paper Runtime — Isolated Render Deployment

This directory contains an **isolated** Render Blueprint for the continuous V40
paper-trading runtime. It deploys exactly one new background worker and does
**not** touch the existing scanner/trader services, the BOXWAVE subaccount, or
the existing `mexc-exhaustion-db` database definition.

- Blueprint: `deploy/v40-paper-runtime.render.yaml`
- Runtime: `python -m app.t100_v40_paper_runtime --continuous --checkpoint /var/data/v40-paper-checkpoint.json --monitor-occupied`
- Branch: `integration/t100-v40-live-signal-intake-20261108`
- Automatic deployment: **off** (operator triggers the first deploy manually).
- Order submission: disabled (`T100_LIVE_ORDER_API_ENABLED=false`, kill switch `true`, paper mode).

---

## Prerequisites

1. The `mexc_exhaustion` production database already contains `candles`,
   `t100_p2_signals` and `funding_rates` (from the scanner migrations 001 + 022).
2. You can connect to the production database as the **trusted database owner**
   (the account that owns `mexc_exhaustion` and can `GRANT`; this is the Render
   database user, not the new reader role).

---

## Step 1 — Provision the dedicated read-only role (database owner)

Create the role **once**, with a strong unique password. The password is entered
only in the Render Dashboard / your secret store — never commit it to the repo
and never paste it into chat.

```sql
CREATE ROLE t100_v40_paper_reader LOGIN
    PASSWORD '<generate-a-strong-unique-password>'
    NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT;
```

`NOINHERIT` and the absent superuser/create flags are deliberate: the paper
runtime must never gain write or DDL rights.

## Step 2 — Apply migration 047 (database owner)

Migration `047_v40_paper_runtime_reader_grants.sql` grants **SELECT only** on
`candles`, `t100_p2_signals` and `funding_rates`, and refuses to run if the role
was not provisioned first or if a write privilege is detected.

```bash
psql "$OWNER_DATABASE_URL" \
  -v ON_ERROR_STOP=1 \
  -f migrations/047_v40_paper_runtime_reader_grants.sql
```

Expected output ends with `GRANT`/`DO`/`COMMIT` and no `ERROR`. If you see
`V40_PAPER_READER_ROLE_MUST_BE_PROVISIONED_FIRST`, run Step 1 first.

## Step 3 — Verify the read-only boundary

Connect **as the reader role** and confirm SELECT works while writes are denied:

```bash
# SELECT succeeds:
psql "$READER_DATABASE_URL" -c \
  "SELECT (SELECT count(*) FROM candles), (SELECT count(*) FROM t100_p2_signals), (SELECT count(*) FROM funding_rates);"

# Any write must fail:
psql "$READER_DATABASE_URL" -c \
  "INSERT INTO funding_rates (symbol,settle_time,funding_rate) VALUES ('X_USDT',now(),0.0);"
# -> ERROR: permission denied for table funding_rates
```

## Step 4 — Build the read-only DATABASE_URL

Take the existing `mexc-exhaustion-db` connection string (Render →
`Environment` → the database → **Connection String**, external or internal) and
replace only the **user** and **password** with the reader role:

```
postgresql://t100_v40_paper_reader:<PASSWORD>@<HOST>:5432/mexc_exhaustion?sslmode=require
```

- Use `sslmode=require` (external host) or Render's internal host if the worker
  runs in the same region/account. Never use `sslmode=disable`.
- Do **not** reuse the owner/scanner user or password.

## Step 5 — Configure Discord

In the worker's env vars, set `T100_V40_DISCORD_WEBHOOK_URL` to a dedicated
paper-runtime webhook (entry/exit + monitor connection notices). Do not reuse a
trading webhook.

## Step 6 — Deploy the isolated Blueprint

1. Render dashboard → **New** → **Blueprint**.
2. Select the repository and set the Blueprint path to
   `deploy/v40-paper-runtime.render.yaml` (not the root `render.yaml`).
3. Render shows a single new service `mexc-v40-paper-runtime`. Confirm no
   existing service or database is listed for modification.
4. Fill `DATABASE_URL` (Step 4) and `T100_V40_DISCORD_WEBHOOK_URL` (Step 5).
5. Trigger the first deploy manually (`autoDeployTrigger` is `off`).

## Step 7 — Verify operation

```bash
# Health check (read-only DB ping + checkpoint validity; exit 0 = healthy):
python -m app.t100_v40_paper_runtime --health-check --checkpoint /var/data/v40-paper-checkpoint.json
```

Confirm in the worker logs: `live_authorization: false`, `exchange_posts: 0`,
and (if monitoring) `V40_DISCORD_DELIVERY` lines. On restart the runtime resumes
from `/var/data/v40-paper-checkpoint.json` without re-admitting signals.
