-- DRAFT ONLY. Not included in production migrations or application startup.
-- Review catalog, grants, ownership and lifecycle integration before rollout.
CREATE TABLE public.t100_v40_manual_order_evidence (
    order_id text PRIMARY KEY CHECK (order_id ~ '^[1-9][0-9]*$'),
    signal_id bigint NOT NULL CHECK (signal_id > 0),
    position_id text NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    fill_digest text NOT NULL CHECK (fill_digest ~ '^[0-9a-f]{64}$')
);
CREATE TABLE public.t100_v40_manual_deal_evidence (
    trade_id text PRIMARY KEY CHECK (length(trade_id) > 0),
    order_id text NOT NULL REFERENCES public.t100_v40_manual_order_evidence(order_id)
);
CREATE TABLE public.t100_v40_manual_evidence (
    digest text PRIMARY KEY CHECK (digest ~ '^[0-9a-f]{64}$'),
    signal_id bigint NOT NULL CHECK (signal_id > 0),
    position_id text NOT NULL CHECK (position_id ~ '^[1-9][0-9]*$'),
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
GRANT SELECT, INSERT ON public.t100_v40_manual_order_evidence,
    public.t100_v40_manual_deal_evidence, public.t100_v40_manual_evidence
    TO t100_live_executor_runtime;
