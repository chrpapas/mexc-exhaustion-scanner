-- V40 logical positions: durable funding settlements and final accounting.
-- Exactly-once funding rows keyed by the venue settlement identity and one
-- final accounting row per logical position. Tables and grants only.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_live_executor_runtime') IS NULL
       OR to_regclass('public.t100_v40_logical_positions') IS NULL THEN
        RAISE EXCEPTION 'V40_LOGICAL_FUNDING_DATABASE_OR_ROLE_INVALID';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.t100_v40_funding_settlements (
    position_id text NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    record_id text NOT NULL CHECK (record_id ~ '^[1-9][0-9]*$'),
    logical_id text NOT NULL REFERENCES public.t100_v40_logical_positions(logical_id),
    symbol text NOT NULL CHECK (symbol ~ '^[A-Z0-9]+_USDT$'),
    settle_time_ms bigint NOT NULL CHECK (settle_time_ms > 0),
    rate numeric NOT NULL,
    position_value_usdt numeric NOT NULL CHECK (position_value_usdt >= 0),
    amount_usdt numeric NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (position_id, record_id)
);

CREATE TABLE IF NOT EXISTS public.t100_v40_logical_accounting (
    logical_id text PRIMARY KEY REFERENCES public.t100_v40_logical_positions(logical_id),
    position_id text NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    symbol text NOT NULL,
    entry_contracts numeric NOT NULL CHECK (entry_contracts > 0),
    entry_price numeric NOT NULL CHECK (entry_price > 0),
    closed_contracts numeric NOT NULL CHECK (closed_contracts = entry_contracts),
    close_avg_price numeric NOT NULL CHECK (close_avg_price > 0),
    realised_usdt numeric NOT NULL,
    fees_usdt numeric NOT NULL CHECK (fees_usdt >= 0),
    funding_usdt numeric NOT NULL,
    funding_records integer NOT NULL CHECK (funding_records >= 0),
    closed_at_ms bigint NOT NULL CHECK (closed_at_ms > 0),
    recorded_at timestamptz NOT NULL DEFAULT now()
);

-- Shared 5% turnover quota bookkeeping: the Min30 bar each child executed in.
ALTER TABLE public.t100_v40_child_orders
    ADD COLUMN IF NOT EXISTS bar_open_ts bigint
    CHECK (bar_open_ts IS NULL OR (bar_open_ts > 0 AND bar_open_ts % 1800 = 0));

GRANT SELECT, INSERT ON TABLE public.t100_v40_funding_settlements
    TO t100_live_executor_runtime;
GRANT SELECT, INSERT ON TABLE public.t100_v40_logical_accounting
    TO t100_live_executor_runtime;
COMMIT;
