-- V40 continuous paper runtime: read-only signal/candle/funding reader role.
--
-- The paper runtime only ever SELECTs from candles, t100_p2_signals and
-- funding_rates (plus the read-only DB health probe). This role enforces that
-- boundary at the database level: no INSERT/UPDATE/DELETE/TRUNCATE, no sequence
-- usage, no DDL. Apply as the database owner, never as the runtime role.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion' THEN
        RAISE EXCEPTION 'V40_PAPER_READER_DATABASE_INVALID';
    END IF;
    IF to_regclass('public.candles') IS NULL
       OR to_regclass('public.t100_p2_signals') IS NULL
       OR to_regclass('public.funding_rates') IS NULL THEN
        RAISE EXCEPTION 'V40_PAPER_READER_TABLES_MISSING';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='t100_v40_paper_reader') THEN
        CREATE ROLE t100_v40_paper_reader LOGIN
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
END $$;
GRANT CONNECT ON DATABASE mexc_exhaustion TO t100_v40_paper_reader;
GRANT USAGE ON SCHEMA public TO t100_v40_paper_reader;
GRANT SELECT ON
    public.candles,
    public.t100_p2_signals,
    public.funding_rates
TO t100_v40_paper_reader;
DO $$
BEGIN
    IF has_table_privilege('t100_v40_paper_reader','public.candles','INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('t100_v40_paper_reader','public.t100_p2_signals','INSERT,UPDATE,DELETE,TRUNCATE')
       OR has_table_privilege('t100_v40_paper_reader','public.funding_rates','INSERT,UPDATE,DELETE,TRUNCATE') THEN
        RAISE EXCEPTION 'V40_PAPER_READER_WRITE_PRIVILEGE_PRESENT';
    END IF;
END $$;
COMMIT;
