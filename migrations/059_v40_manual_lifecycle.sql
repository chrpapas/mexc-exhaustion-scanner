-- V40 manual intervention: durable zero-fill reservation and manual child keys.
--
-- A confirmed, durably journaled zero-fill automated entry attempt may reserve
-- its signal for manual re-adoption within the original admission bar. A
-- reservation is consumed exactly once, bound to a staged evidence digest.
-- Manual (operator-executed) fills are journaled into the existing child-order
-- ledger under local ``v40m<venue order id>`` keys: an internal ledger key, not
-- an externalOid ever sent to MEXC. The external_oid CHECK is therefore widened
-- to admit exactly that shape when the row is RECONCILED and the exchange order
-- ID matches. No exchange order, permit or stop mutation.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_live_executor_runtime') IS NULL
       OR to_regclass('public.t100_v40_logical_positions') IS NULL
       OR to_regclass('public.t100_v40_manual_evidence') IS NULL THEN
        RAISE EXCEPTION 'V40_MANUAL_LIFECYCLE_PREREQUISITES_MISSING';
    END IF;
END $$;

-- Existing automated keys (v40e<signal>c<index>, v40x<signal>c<index>) keep their
-- exact original semantics. The widened CHECK is a NEW constraint name (not a
-- redefinition of 048's column-inline CHECK): dropping the original and adding a
-- distinct name keeps the schema catalog attribution consistent with the
-- 050/056 exit_kind pattern and leaves the reconcile/apply path idempotent.
ALTER TABLE public.t100_v40_child_orders
    DROP CONSTRAINT IF EXISTS t100_v40_child_orders_external_oid_check;
ALTER TABLE public.t100_v40_child_orders
    ADD CONSTRAINT t100_v40_child_orders_external_oid_manual_check
    CHECK (external_oid ~ '^v40[ex][0-9]+c[0-9]+$' OR
           (external_oid ~ '^v40m[1-9][0-9]*$' AND state='RECONCILED'
            AND exchange_order_id IS NOT NULL
            AND external_oid='v40m'||exchange_order_id));

CREATE TABLE IF NOT EXISTS public.t100_v40_manual_reservations (
    signal_id bigint PRIMARY KEY REFERENCES public.t100_v40_logical_positions(signal_id),
    symbol text NOT NULL CHECK (symbol ~ '^[A-Z0-9]+_USDT$'),
    contracts numeric NOT NULL CHECK (contracts > 0),
    stop_price numeric NOT NULL CHECK (stop_price > 0),
    leverage integer NOT NULL CHECK (leverage BETWEEN 1 AND 125),
    price_tick numeric NOT NULL CHECK (price_tick > 0),
    observed_at_s bigint NOT NULL CHECK (observed_at_s > 0),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    consumed_digest text REFERENCES public.t100_v40_manual_evidence(digest),
    CHECK ((consumed_at IS NULL) = (consumed_digest IS NULL))
);

GRANT SELECT, INSERT ON TABLE public.t100_v40_manual_reservations
    TO t100_live_executor_runtime;
GRANT UPDATE (consumed_at, consumed_digest) ON TABLE public.t100_v40_manual_reservations
    TO t100_live_executor_runtime;
COMMIT;
