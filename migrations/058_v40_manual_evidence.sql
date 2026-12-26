-- V40 manual intervention: append-only exchange fill evidence staging.
--
-- Staging only: these tables bind observed exchange order/deal identities to a
-- signal and venue position in one idempotent, append-only transaction. They
-- never authorize adoption, open/close a position or issue a permit. The
-- runtime role holds INSERT (append) and SELECT but no UPDATE/DELETE, so a
-- staged digest is immutable. The manual lifecycle (059) consumes the evidence
-- digest when a reserved zero-fill entry is adopted or an external close is
-- journaled.
-- Tables and grants only; no exchange order.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_live_executor_runtime') IS NULL THEN
        RAISE EXCEPTION 'V40_MANUAL_EVIDENCE_DATABASE_OR_ROLE_INVALID';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.t100_v40_manual_order_evidence (
    order_id text PRIMARY KEY CHECK (order_id ~ '^[1-9][0-9]*$'),
    signal_id bigint NOT NULL CHECK (signal_id > 0),
    position_id text NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    fill_digest text NOT NULL CHECK (fill_digest ~ '^[0-9a-f]{64}$')
);
CREATE TABLE IF NOT EXISTS public.t100_v40_manual_deal_evidence (
    trade_id text PRIMARY KEY CHECK (length(trade_id) > 0),
    order_id text NOT NULL REFERENCES public.t100_v40_manual_order_evidence(order_id)
);
CREATE TABLE IF NOT EXISTS public.t100_v40_manual_evidence (
    digest text PRIMARY KEY CHECK (digest ~ '^[0-9a-f]{64}$'),
    signal_id bigint NOT NULL CHECK (signal_id > 0),
    position_id text NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT, INSERT ON TABLE public.t100_v40_manual_order_evidence
    TO t100_live_executor_runtime;
GRANT SELECT, INSERT ON TABLE public.t100_v40_manual_deal_evidence
    TO t100_live_executor_runtime;
GRANT SELECT, INSERT ON TABLE public.t100_v40_manual_evidence
    TO t100_live_executor_runtime;
COMMIT;
