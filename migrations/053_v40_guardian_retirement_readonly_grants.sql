-- Independent read-only verification of the immutable legacy retirement.
-- No data writes, order permissions, latch transitions or final accounting.
GRANT SELECT ON TABLE
    public.t100_v40_execution_epochs,
    public.t100_v40_legacy_retirements,
    public.t100_v40_legacy_retirement_archives,
    public.t100_v40_legacy_completed_trade_reconciliations,
    public.t100_live_v40_slot_reservations,
    public.t100_live_v40_dispatch_claims,
    public.t100_guardian_incident_state,
    public.t100_guardian_incident_outbox
TO t100_v40_guardian_reader;
