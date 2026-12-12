-- V40 logical positions: durable journal of native (attached) stop fills.
--
-- A triggered native stop is executed by the venue, not by a journaled child
-- order, yet its fill consumes the same frozen 5% turnover quota of its
-- (symbol, Min30 bar) as entry, delayed-exit and trim children. One row per
-- venue close order created by a stop trigger, keyed by that order id, with
-- the bar in which it filled, and its venue fee. Also records, per logical
-- position, the bar of its frozen NORMAL exit (native stop or crossed trail),
-- and each journal child's normal/delayed/trim identity:
-- the frozen model admits a bar's candidates BEFORE that bar's exit, so such
-- a position still occupies its slot and symbol for that bar's admission.
-- Tables, columns and grants only; no exchange order.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_live_executor_runtime') IS NULL
       OR to_regclass('public.t100_v40_logical_positions') IS NULL THEN
        RAISE EXCEPTION 'V40_NATIVE_STOP_FILLS_DATABASE_OR_ROLE_INVALID';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.t100_v40_native_stop_fills (
    order_id text PRIMARY KEY CHECK (order_id ~ '^[1-9][0-9]*$'),
    stop_id text NOT NULL CHECK (stop_id ~ '^[1-9][0-9]*$'),
    logical_id text NOT NULL REFERENCES public.t100_v40_logical_positions(logical_id),
    position_id text NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    symbol text NOT NULL CHECK (symbol ~ '^[A-Z0-9]+_USDT$'),
    filled_contracts numeric NOT NULL CHECK (filled_contracts >= 0),
    avg_price numeric CHECK (avg_price IS NULL OR avg_price > 0),
    fee_usdt numeric CHECK (fee_usdt IS NULL OR fee_usdt >= 0),
    filled_at_ms bigint NOT NULL CHECK (filled_at_ms > 0),
    bar_open_ts bigint NOT NULL CHECK (bar_open_ts > 0 AND bar_open_ts % 1800 = 0),
    recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS t100_v40_native_stop_fills_symbol_bar
    ON public.t100_v40_native_stop_fills (symbol, bar_open_ts);

CREATE TABLE IF NOT EXISTS public.t100_v40_candidate_decisions (
    signal_id bigint PRIMARY KEY CHECK (signal_id > 0),
    symbol text NOT NULL CHECK (symbol ~ '^[A-Z0-9]+_USDT$'),
    admission_open_ts bigint NOT NULL CHECK (admission_open_ts > 0),
    pre24_vol_pct double precision NOT NULL CHECK (pre24_vol_pct >= 0),
    action text NOT NULL CHECK (action IN ('SKIP','REJECT')),
    reason text NOT NULL CHECK (reason IN ('vol_ge_30','frozen_admission_reject')),
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.t100_v40_logical_positions
    ADD COLUMN IF NOT EXISTS normal_exit_bar_ts bigint
    CHECK (normal_exit_bar_ts IS NULL OR
           (normal_exit_bar_ts > 0 AND normal_exit_bar_ts % 1800 = 0));
ALTER TABLE public.t100_v40_child_orders
    ADD COLUMN IF NOT EXISTS fee_usdt numeric
    CHECK (fee_usdt IS NULL OR fee_usdt >= 0);
ALTER TABLE public.t100_v40_child_orders
    ADD COLUMN IF NOT EXISTS exit_kind text
    CHECK (exit_kind IS NULL OR
           (purpose='EXIT' AND exit_kind IN ('normal_exit','delayed_exit','trim')));

GRANT SELECT, INSERT ON TABLE public.t100_v40_native_stop_fills
    TO t100_live_executor_runtime;
GRANT SELECT, INSERT ON TABLE public.t100_v40_candidate_decisions
    TO t100_live_executor_runtime;
GRANT UPDATE (normal_exit_bar_ts) ON TABLE public.t100_v40_logical_positions
    TO t100_live_executor_runtime;
GRANT UPDATE (fee_usdt) ON TABLE public.t100_v40_child_orders
    TO t100_live_executor_runtime;
COMMIT;
