-- V40 logical positions with child orders and per-child attached stops.
--
-- One LOGICAL strategy position per symbol (one portfolio slot, one trailing
-- state), however many child orders/attached stops the exchange needs.
-- Creates tables and grants only; no exchange order, no execution flag.
-- Requires the pre-provisioned runtime role t100_live_executor_runtime
-- (created before migrations, as 036/037 already require).
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_live_executor_runtime') IS NULL THEN
        RAISE EXCEPTION 'V40_LOGICAL_POSITION_DATABASE_OR_ROLE_INVALID';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.t100_v40_logical_positions (
    logical_id text PRIMARY KEY CHECK (logical_id ~ '^v40l[0-9]+$'),
    signal_id bigint NOT NULL UNIQUE CHECK (signal_id > 0),
    symbol text NOT NULL CHECK (symbol ~ '^[A-Z0-9]+_USDT$'),
    planned_contracts numeric NOT NULL CHECK (planned_contracts > 0),
    child_count integer NOT NULL CHECK (child_count BETWEEN 1 AND 64),
    position_id text CHECK (position_id IS NULL OR position_id ~ '^[1-9][0-9]*$'),
    entry_price numeric CHECK (entry_price IS NULL OR entry_price > 0),
    filled_contracts numeric NOT NULL DEFAULT 0
        CHECK (filled_contracts >= 0 AND filled_contracts <= planned_contracts),
    filled_at_ts bigint,
    native_stop_price numeric NOT NULL CHECK (native_stop_price > 0),
    best_profit_pct numeric NOT NULL DEFAULT 0 CHECK (best_profit_pct >= 0),
    trail_armed boolean NOT NULL DEFAULT false,
    last_completed_open_ts bigint,
    state text NOT NULL CHECK (state IN ('ENTERING','OPEN','CLOSING','CLOSED','REVIEW')),
    review_reason text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
-- One open logical position per symbol: children never take another slot.
CREATE UNIQUE INDEX IF NOT EXISTS t100_v40_logical_positions_one_open_per_symbol
    ON public.t100_v40_logical_positions (symbol) WHERE state <> 'CLOSED';

CREATE TABLE IF NOT EXISTS public.t100_v40_child_orders (
    external_oid text PRIMARY KEY CHECK (external_oid ~ '^v40[ex][0-9]+c[0-9]+$'),
    logical_id text NOT NULL REFERENCES public.t100_v40_logical_positions(logical_id),
    purpose text NOT NULL CHECK (purpose IN ('ENTRY','EXIT')),
    child_index integer NOT NULL CHECK (child_index >= 1),
    planned_contracts numeric NOT NULL CHECK (planned_contracts > 0),
    state text NOT NULL CHECK (state IN ('SUBMITTING','RECONCILED','UNKNOWN')),
    exchange_order_id text CHECK (exchange_order_id IS NULL OR exchange_order_id ~ '^[1-9][0-9]*$'),
    filled_contracts numeric
        CHECK (filled_contracts IS NULL OR
               (filled_contracts >= 0 AND filled_contracts <= planned_contracts)),
    avg_price numeric CHECK (avg_price IS NULL OR avg_price > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (logical_id, purpose, child_index)
);

GRANT SELECT, INSERT ON TABLE public.t100_v40_logical_positions
    TO t100_live_executor_runtime;
GRANT UPDATE (position_id, entry_price, filled_contracts, filled_at_ts,
              native_stop_price, best_profit_pct, trail_armed,
              last_completed_open_ts, state, review_reason, updated_at)
    ON TABLE public.t100_v40_logical_positions TO t100_live_executor_runtime;
GRANT SELECT, INSERT ON TABLE public.t100_v40_child_orders
    TO t100_live_executor_runtime;
GRANT UPDATE (state, exchange_order_id, filled_contracts, avg_price, updated_at)
    ON TABLE public.t100_v40_child_orders TO t100_live_executor_runtime;
COMMIT;
