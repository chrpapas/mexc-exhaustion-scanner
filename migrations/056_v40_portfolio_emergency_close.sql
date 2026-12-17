-- V40 four-slot emergency-close once-only claim and exact baseline.
--
-- CREATE/ALTER only: no order, permit, approval or recovery is created by this
-- migration. A claim is inserted before any possible close POST and preserves
-- the account-owner approval plus exact pre-incident peer inventory needed for
-- restart-safe finalization. Immutable rows prevent a second close attempt.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_live_executor_runtime') IS NULL
       OR to_regclass('public.t100_v40_logical_positions') IS NULL THEN
        RAISE EXCEPTION 'V40_EMERGENCY_CLOSE_DATABASE_OR_ROLE_INVALID';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.t100_v40_emergency_close_claims (
    logical_id TEXT PRIMARY KEY
        REFERENCES public.t100_v40_logical_positions(logical_id),
    position_id TEXT NOT NULL UNIQUE
        CHECK (position_id ~ '^[1-9][0-9]*$'),
    close_external_oid TEXT NOT NULL UNIQUE
        CHECK (close_external_oid ~ '^v40x[0-9]+c[0-9]+$'),
    approved_by TEXT NOT NULL CHECK (approved_by = 'ACCOUNT_OWNER'),
    approval_reference TEXT NOT NULL CHECK (approval_reference ~ '^[a-f0-9]{64}$'),
    approved_at_ms BIGINT NOT NULL CHECK (approved_at_ms > 0),
    review_reason TEXT NOT NULL CHECK (length(review_reason) BETWEEN 1 AND 200),
    baseline_positions JSONB NOT NULL
        CHECK (jsonb_typeof(baseline_positions) = 'array'),
    baseline_stops JSONB NOT NULL
        CHECK (jsonb_typeof(baseline_stops) = 'array'),
    claim_status TEXT NOT NULL DEFAULT 'POST_MAY_HAVE_OCCURRED'
        CHECK (claim_status = 'POST_MAY_HAVE_OCCURRED'),
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
);

CREATE OR REPLACE FUNCTION public.t100_v40_portfolio_emergency_claim_deny_change()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'V40_PORTFOLIO_EMERGENCY_CLAIM_IMMUTABLE' USING ERRCODE='23514';
END
$$;

DROP TRIGGER IF EXISTS t100_v40_portfolio_emergency_claim_immutable
  ON public.t100_v40_emergency_close_claims;
CREATE TRIGGER t100_v40_portfolio_emergency_claim_immutable
BEFORE UPDATE OR DELETE ON public.t100_v40_emergency_close_claims
FOR EACH ROW EXECUTE FUNCTION public.t100_v40_portfolio_emergency_claim_deny_change();

ALTER TABLE public.t100_v40_child_orders
    DROP CONSTRAINT IF EXISTS t100_v40_child_orders_exit_kind_check;
ALTER TABLE public.t100_v40_child_orders
    DROP CONSTRAINT IF EXISTS t100_v40_child_orders_check1;
ALTER TABLE public.t100_v40_child_orders
    ADD CONSTRAINT t100_v40_child_orders_exit_kind_check
    CHECK (exit_kind IS NULL OR
           (purpose='EXIT' AND
            exit_kind IN ('normal_exit','delayed_exit','trim',
                          'emergency_close','emergency_residual')));

REVOKE ALL ON TABLE public.t100_v40_emergency_close_claims FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
  ON TABLE public.t100_v40_emergency_close_claims FROM t100_live_executor_runtime;
GRANT SELECT, INSERT ON TABLE public.t100_v40_emergency_close_claims
  TO t100_live_executor_runtime;
GRANT SELECT ON TABLE public.t100_v40_emergency_close_claims
  TO t100_v40_guardian_reader;

COMMENT ON TABLE public.t100_v40_emergency_close_claims IS
  'V40 four-slot: immutable owner-approved one-time emergency-close fence and exact pre-close peer baseline; not a fill or flatness certificate.';
COMMIT;
