-- Independent guardian SELECT-only visibility of logical positions (048--050).
-- No trading-table write grant, exchange order, worker or release authorization.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_v40_guardian_reader') IS NULL
       OR to_regrole('t100_live_executor_runtime') IS NULL
       OR to_regclass('public.t100_v40_logical_positions') IS NULL
       OR to_regclass('public.t100_v40_child_orders') IS NULL
       OR to_regclass('public.t100_v40_native_stop_fills') IS NULL
       OR to_regclass('public.t100_v40_logical_accounting') IS NULL
       OR to_regclass('public.t100_v40_funding_settlements') IS NULL THEN
        RAISE EXCEPTION 'V40_LOGICAL_GUARDIAN_GRANT_PREREQUISITES_MISSING';
    END IF;
END $$;

GRANT SELECT ON TABLE public.t100_v40_logical_positions
    TO t100_v40_guardian_reader;
GRANT SELECT ON TABLE public.t100_v40_child_orders
    TO t100_v40_guardian_reader;
GRANT SELECT ON TABLE public.t100_v40_native_stop_fills
    TO t100_v40_guardian_reader;
GRANT SELECT ON TABLE public.t100_v40_logical_accounting
    TO t100_v40_guardian_reader;
GRANT SELECT ON TABLE public.t100_v40_funding_settlements
    TO t100_v40_guardian_reader;
COMMIT;
