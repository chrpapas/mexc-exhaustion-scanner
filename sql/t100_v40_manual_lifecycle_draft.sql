-- DRAFT ONLY: isolated integration tests, not production migrations.
-- Existing automated externalOid keys retain their original semantics.
ALTER TABLE public.t100_v40_child_orders DROP CONSTRAINT t100_v40_child_orders_external_oid_check;
ALTER TABLE public.t100_v40_child_orders ADD CONSTRAINT t100_v40_child_orders_external_oid_check
CHECK (external_oid ~ '^v40[ex][0-9]+c[0-9]+$' OR
       (external_oid ~ '^v40m[1-9][0-9]*$' AND state='RECONCILED'
        AND exchange_order_id IS NOT NULL AND external_oid='v40m'||exchange_order_id));
CREATE TABLE public.t100_v40_manual_reservations (
    signal_id bigint PRIMARY KEY REFERENCES public.t100_v40_logical_positions(signal_id),
    symbol text NOT NULL,
    contracts numeric NOT NULL CHECK(contracts>0),
    stop_price numeric NOT NULL CHECK(stop_price>0),
    leverage integer NOT NULL CHECK(leverage BETWEEN 1 AND 125),
    price_tick numeric NOT NULL CHECK(price_tick>0),
    observed_at_s bigint NOT NULL CHECK(observed_at_s>0),
    expires_at timestamptz NOT NULL,
    consumed_at timestamptz,
    consumed_digest text REFERENCES public.t100_v40_manual_evidence(digest),
    CHECK ((consumed_at IS NULL) = (consumed_digest IS NULL))
);
GRANT SELECT, INSERT ON public.t100_v40_manual_reservations TO t100_live_executor_runtime;
GRANT UPDATE(consumed_at,consumed_digest) ON public.t100_v40_manual_reservations TO t100_live_executor_runtime;
