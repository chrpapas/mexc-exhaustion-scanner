-- V40 supervised residual emergency close attempts.
--
-- A partial emergency close is not permission for a blind retry. Each residual
-- attempt needs a new exact owner approval and quantity, with its own immutable
-- claim, baseline and deterministic child externalOid. CREATE/ALTER only.
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='15s';
DO $$
BEGIN
    IF current_database() <> 'mexc_exhaustion'
       OR to_regrole('t100_live_executor_runtime') IS NULL
       OR to_regclass('public.t100_v40_logical_positions') IS NULL THEN
        RAISE EXCEPTION 'V40_RESIDUAL_CLOSE_DATABASE_OR_ROLE_INVALID';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS public.t100_v40_emergency_residual_claims (
    logical_id TEXT NOT NULL
        REFERENCES public.t100_v40_logical_positions(logical_id),
    residual_index INTEGER NOT NULL CHECK (residual_index > 0),
    position_id TEXT NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    close_external_oid TEXT NOT NULL UNIQUE
        CHECK (close_external_oid ~ '^v40x[0-9]+c[0-9]+$'),
    residual_of_order_id TEXT NOT NULL CHECK (residual_of_order_id ~ '^[1-9][0-9]*$'),
    residual_contracts NUMERIC NOT NULL CHECK (residual_contracts > 0),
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
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (logical_id, residual_index)
);

CREATE OR REPLACE FUNCTION public.t100_v40_residual_claim_deny_change()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'V40_RESIDUAL_CLAIM_IMMUTABLE' USING ERRCODE='23514';
END
$$;

DROP TRIGGER IF EXISTS t100_v40_residual_claim_immutable
  ON public.t100_v40_emergency_residual_claims;
CREATE TRIGGER t100_v40_residual_claim_immutable
BEFORE UPDATE OR DELETE ON public.t100_v40_emergency_residual_claims
FOR EACH ROW EXECUTE FUNCTION public.t100_v40_residual_claim_deny_change();

REVOKE ALL ON TABLE public.t100_v40_emergency_residual_claims FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
  ON TABLE public.t100_v40_emergency_residual_claims FROM t100_live_executor_runtime;
GRANT SELECT, INSERT ON TABLE public.t100_v40_emergency_residual_claims
  TO t100_live_executor_runtime;
GRANT SELECT ON TABLE public.t100_v40_emergency_residual_claims
  TO t100_v40_guardian_reader;

COMMENT ON TABLE public.t100_v40_emergency_residual_claims IS
  'V40 four-slot: immutable owner-supervised residual close attempts; each requires new approval and exact residual quantity, never a blind retry.';
COMMIT;
