BEGIN;
-- Separate immutable incident evidence, not a managed-position checkpoint.
-- Never consumed by execution authorization or slot recovery.

CREATE TABLE public.t100_v40_incident_recovery_evidence (
    signal_id bigint PRIMARY KEY CHECK(signal_id=789),
    symbol text NOT NULL CHECK(symbol='EUL_USDT'),
    external_oid text NOT NULL UNIQUE,
    evidence_sha256 text NOT NULL CHECK(evidence_sha256 ~ '^[0-9a-f]{64}$'),
    evidence jsonb NOT NULL CHECK(jsonb_typeof(evidence)='object'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK(evidence ? 'provenance' AND evidence->>'provenance' IN ('MARKET_OPERATOR_CONFIRMED_API_OMITTED','MARKET_API_VERIFIED')),
    CHECK(evidence->'live_authorization' IS NOT DISTINCT FROM 'false'::jsonb),
    CHECK(evidence->'managed_checkpoint_persisted' IS NOT DISTINCT FROM 'false'::jsonb)
);
REVOKE ALL ON public.t100_v40_incident_recovery_evidence FROM PUBLIC;
GRANT SELECT,INSERT ON public.t100_v40_incident_recovery_evidence TO t100_live_executor_runtime;
CREATE FUNCTION public.t100_v40_incident_evidence_immutable()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'V40_INCIDENT_EVIDENCE_IMMUTABLE';
END;
$$;
CREATE TRIGGER t100_v40_incident_evidence_no_mutation
BEFORE UPDATE OR DELETE OR TRUNCATE ON public.t100_v40_incident_recovery_evidence
FOR EACH STATEMENT EXECUTE FUNCTION public.t100_v40_incident_evidence_immutable();


COMMIT;
