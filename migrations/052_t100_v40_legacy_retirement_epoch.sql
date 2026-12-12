-- Operator-approved legacy EUL789 retirement and the first clean V40
-- execution epoch. CREATE-ONLY: this migration writes no data, releases no
-- slot and grants no order permission.
--
-- The immutable dispatch claim for EUL789 is never updated or deleted. The
-- retirement record is the separate, exact terminal classification; archives
-- preserve the original journal, lease and terminal guardian incident rows
-- before any allowed reservation/intent state transition.
--
-- Stage2 intake uses the single CURRENT epoch's activated_at as a hard lower
-- boundary: signals with p2_at <= activated_at must never be replayed as new
-- entries. The signal-reader role needs SELECT only on the epoch table.

CREATE TABLE public.t100_v40_execution_epochs (
    epoch_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- Epoch/replay-boundary activation only. This is NOT live order activation.
    activated_at TIMESTAMPTZ NOT NULL,
    -- Remains NULL during legacy archival. A separate reviewed release process
    -- may document real execution activation; this migration never sets it.
    live_execution_activated_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'CURRENT'
        CHECK (status IN ('CURRENT','SUPERSEDED')),
    reason TEXT NOT NULL CHECK (reason ~ '^V40_[A-Z0-9_]{1,80}$'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    -- No timestamptz literal CHECK here: pg_get_constraintdef renders such
    -- literals in the server timezone and would make the pinned catalog drift.
    CHECK (activated_at <= created_at + interval '5 seconds')
);

-- Exactly one current epoch. A future reviewed rollover must first move the
-- previous row to SUPERSEDED; no process may create two live boundaries.
CREATE UNIQUE INDEX t100_v40_one_current_execution_epoch
ON public.t100_v40_execution_epochs(status)
WHERE status = 'CURRENT';

CREATE TABLE public.t100_v40_legacy_retirements (
    retirement_id TEXT PRIMARY KEY
        CHECK (retirement_id ~ '^LEGACY_RETIREMENT_[A-Z0-9_]+$'),
    signal_id BIGINT NOT NULL CHECK (signal_id > 0),
    symbol TEXT NOT NULL CHECK (symbol ~ '^[A-Z0-9]+_USDT$'),
    external_oid TEXT NOT NULL UNIQUE,
    classification TEXT NOT NULL
        CHECK (classification IN ('PROVEN_NONTRADE','PROVEN_COMPLETED_TRADE')),
    evidence_sha256 TEXT NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    evidence JSONB NOT NULL CHECK (jsonb_typeof(evidence) = 'object'),
    epoch_id BIGINT NOT NULL UNIQUE
        REFERENCES public.t100_v40_execution_epochs(epoch_id),
    applied_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (signal_id, external_oid),
    CHECK (evidence->>'classification' = classification),
    CHECK (evidence->'live_authorization' IS NOT DISTINCT FROM 'false'::jsonb),
    CHECK (evidence->'entry_allowed' IS NOT DISTINCT FROM 'false'::jsonb),
    CHECK (evidence->'mexc_posts' IS NOT DISTINCT FROM '0'::jsonb),
    CHECK (evidence->'database_writes' IS NOT DISTINCT FROM '0'::jsonb)
);

CREATE TABLE public.t100_v40_legacy_retirement_archives (
    archive_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    retirement_id TEXT NOT NULL
        REFERENCES public.t100_v40_legacy_retirements(retirement_id),
    source_table TEXT NOT NULL CHECK (source_table IN (
        'public.t100_live_v40_slot_reservations',
        'public.t100_live_order_intents',
        'public.t100_live_v40_dispatch_claims',
        'public.t100_live_position_checkpoints',
        'public.t100_live_position_checkpoint_revisions',
        'public.t100_live_order_fill_sets',
        'public.t100_live_order_fills',
        'public.t100_live_stop_amendments',
        'public.t100_live_final_position_accounting',
        'public.t100_live_executor_leases',
        'public.t100_guardian_incident_state',
        'public.t100_guardian_incident_outbox'
    )),
    source_pk TEXT NOT NULL CHECK (length(source_pk) > 0),
    row_sha256 TEXT NOT NULL CHECK (row_sha256 ~ '^[0-9a-f]{64}$'),
    row_data JSONB NOT NULL CHECK (jsonb_typeof(row_data) = 'object'),
    archived_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (retirement_id, source_table, source_pk)
);

-- A completed legacy trade is reconciled as venue evidence only. This row is
-- NOT a fabricated fill set, checkpoint or final accounting certificate; the
-- account must still be flat and the immutable stop/id journal preserved.
CREATE TABLE public.t100_v40_legacy_completed_trade_reconciliations (
    retirement_id TEXT PRIMARY KEY
        REFERENCES public.t100_v40_legacy_retirements(retirement_id),
    signal_id BIGINT NOT NULL CHECK (signal_id > 0),
    symbol TEXT NOT NULL CHECK (symbol ~ '^[A-Z0-9]+_USDT$'),
    entry_order_id TEXT NOT NULL CHECK (entry_order_id ~ '^[1-9][0-9]*$'),
    position_id TEXT NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    opened_contracts NUMERIC NOT NULL CHECK (opened_contracts > 0),
    closed_contracts NUMERIC NOT NULL CHECK (closed_contracts > 0),
    close_order_ids TEXT[] NOT NULL CHECK (cardinality(close_order_ids) > 0),
    evidence_sha256 TEXT NOT NULL CHECK (evidence_sha256 ~ '^[0-9a-f]{64}$'),
    venue_evidence JSONB NOT NULL CHECK (jsonb_typeof(venue_evidence) = 'object'),
    accounting_status TEXT NOT NULL DEFAULT 'VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING'
        CHECK (accounting_status = 'VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    CHECK (opened_contracts = closed_contracts)
);

CREATE FUNCTION public.t100_v40_legacy_retirement_immutable()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'V40_LEGACY_RETIREMENT_IMMUTABLE';
END;
$$;

CREATE TRIGGER t100_v40_legacy_retirement_no_mutation
BEFORE UPDATE OR DELETE ON public.t100_v40_legacy_retirements
FOR EACH ROW EXECUTE FUNCTION public.t100_v40_legacy_retirement_immutable();

CREATE TRIGGER t100_v40_legacy_archive_no_mutation
BEFORE UPDATE OR DELETE ON public.t100_v40_legacy_retirement_archives
FOR EACH ROW EXECUTE FUNCTION public.t100_v40_legacy_retirement_immutable();

CREATE TRIGGER t100_v40_legacy_trade_no_mutation
BEFORE UPDATE OR DELETE ON public.t100_v40_legacy_completed_trade_reconciliations
FOR EACH ROW EXECUTE FUNCTION public.t100_v40_legacy_retirement_immutable();

CREATE FUNCTION public.t100_v40_execution_epoch_guard()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'V40_EXECUTION_EPOCH_NO_DELETE';
    END IF;
    IF NEW.epoch_id IS DISTINCT FROM OLD.epoch_id
       OR NEW.activated_at IS DISTINCT FROM OLD.activated_at
       OR NEW.reason IS DISTINCT FROM OLD.reason
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
       OR NEW.live_execution_activated_at
          IS DISTINCT FROM OLD.live_execution_activated_at
       OR NOT (OLD.status = 'CURRENT' AND NEW.status = 'SUPERSEDED') THEN
        RAISE EXCEPTION 'V40_EXECUTION_EPOCH_IDENTITY_OR_TRANSITION_INVALID';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER t100_v40_execution_epoch_no_delete_or_identity_change
BEFORE UPDATE OR DELETE ON public.t100_v40_execution_epochs
FOR EACH ROW EXECUTE FUNCTION public.t100_v40_execution_epoch_guard();

REVOKE ALL ON TABLE
    public.t100_v40_execution_epochs,
    public.t100_v40_legacy_retirements,
    public.t100_v40_legacy_retirement_archives,
    public.t100_v40_legacy_completed_trade_reconciliations
FROM PUBLIC;

REVOKE ALL ON SEQUENCE
    public.t100_v40_execution_epochs_epoch_id_seq,
    public.t100_v40_legacy_retirement_archives_archive_id_seq
FROM PUBLIC;

-- The existing executor runtime writes the archival transaction. It may
-- append evidence and activate the new epoch, but cannot alter or delete it.
GRANT SELECT, INSERT ON TABLE
    public.t100_v40_execution_epochs,
    public.t100_v40_legacy_retirements,
    public.t100_v40_legacy_retirement_archives,
    public.t100_v40_legacy_completed_trade_reconciliations
TO t100_live_executor_runtime;

GRANT USAGE, SELECT ON SEQUENCE
    public.t100_v40_execution_epochs_epoch_id_seq,
    public.t100_v40_legacy_retirement_archives_archive_id_seq
TO t100_live_executor_runtime;

-- Stage2 intake reads the single epoch boundary inside its existing
-- REPEATABLE READ, READ ONLY source transaction. No write privilege.
GRANT SELECT ON TABLE public.t100_v40_execution_epochs
TO t100_v40_signal_reader;
