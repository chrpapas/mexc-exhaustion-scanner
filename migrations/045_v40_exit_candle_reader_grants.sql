-- V40 completed-candle reader: minimum missing SELECT permissions.
-- No exchange orders, ledger changes, or execution permission.
-- Apply with the existing database owner, not the runtime role.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_v40_signal_reader') IS NULL
       OR to_regrole('t100_live_executor_runtime') IS NULL
       OR to_regclass('public.candles') IS NULL THEN
        RAISE EXCEPTION 'V40_EXIT_READER_DATABASE_OR_ROLE_INVALID';
    END IF;
    IF NOT has_column_privilege('t100_v40_signal_reader','public.candles','high','SELECT')
       OR NOT has_column_privilege('t100_v40_signal_reader','public.candles','close','SELECT')
       OR NOT has_column_privilege('t100_v40_signal_reader','public.candles','open_time','SELECT')
       OR NOT has_column_privilege('t100_v40_signal_reader','public.candles','symbol','SELECT')
       OR NOT has_column_privilege('t100_v40_signal_reader','public.candles','interval','SELECT') THEN
        RAISE EXCEPTION 'V40_EXIT_READER_BASELINE_GRANTS_UNVERIFIED';
    END IF;
    IF has_table_privilege('t100_v40_signal_reader','public.candles','INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_any_column_privilege('t100_v40_signal_reader','public.candles','INSERT,UPDATE')
       OR has_any_column_privilege('t100_live_executor_runtime','public.candles','SELECT') THEN
        RAISE EXCEPTION 'V40_EXIT_READER_ISOLATION_INVALID';
    END IF;
END $$;
GRANT SELECT (open, low) ON public.candles TO t100_v40_signal_reader;
DO $$
BEGIN
    IF NOT has_column_privilege('t100_v40_signal_reader','public.candles','open','SELECT')
       OR NOT has_column_privilege('t100_v40_signal_reader','public.candles','low','SELECT')
       OR has_table_privilege('t100_v40_signal_reader','public.candles','SELECT,INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_any_column_privilege('t100_v40_signal_reader','public.candles','INSERT,UPDATE')
       OR has_any_column_privilege('t100_live_executor_runtime','public.candles','SELECT') THEN
        RAISE EXCEPTION 'V40_EXIT_READER_POST_GRANT_ISOLATION_UNVERIFIED';
    END IF;
END $$;
COMMIT;
