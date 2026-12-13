-- Complete the dedicated guardian's retirement-aware monitoring proofs.
-- 053 covers immutable retirement evidence. Normal closed-history finality also
-- reads final accounting; fenced staged monitoring reads the current leader
-- lease and legacy VOL30 blocker tables. SELECT only: no accounting fabrication,
-- lease mutation, order permission, latch transition or live authorization.
GRANT SELECT ON TABLE
    public.t100_live_final_position_accounting,
    public.t100_live_executor_leases,
    public.t100_live_vol30_parents,
    public.t100_live_vol30_children
TO t100_v40_guardian_reader;
