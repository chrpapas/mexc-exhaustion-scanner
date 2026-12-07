-- V40 continuous paper-runtime: read-only signal/candle/funding reader grants.
--
-- REVIEW ONLY. NEVER auto-run from the paper runtime or any worker.
-- Requires a separately created role:
--   t100_v40_paper_reader   LOGIN, unique password, NOINHERIT
-- (the trusted database owner creates the role and sets its password; the
-- password is supplied in the Render Dashboard, never in this repository).
--
-- Grants SELECT-only over candles/t100_p2_signals/funding_rates so the paper
-- runtime can never INSERT/UPDATE/DELETE/TRUNCATE or alter the schema.
-- Apply with the trusted database owner, never as the runtime role.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion' THEN
        RAISE EXCEPTION 'V40_PAPER_READER_DATABASE_INVALID';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='t100_v40_paper_reader') THEN
        RAISE EXCEPTION 'V40_PAPER_READER_ROLE_MUST_BE_PROVISIONED_FIRST';
    END IF;
    IF to_regclass('public.candles') IS NULL
       OR to_regclass('public.t100_p2_signals') IS NULL
       OR to_regclass('public.funding_rates') IS NULL THEN
        RAISE EXCEPTION 'V40_PAPER_READER_TABLES_MISSING';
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
