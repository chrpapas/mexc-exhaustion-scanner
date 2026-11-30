"""Real disposable PostgreSQL serializable V40 TAG 756 abort contract.

RUN ONLY in ephemeral CI postgres supplied by integration workflow. No
production or external MEXC credentials are read, and no MEXC POST exists.
"""
import asyncio
import os

import pytest

import app.t100_v40_tag756_no_dispatch_abort as m

pytestmark=pytest.mark.skipif(
    os.environ.get("V40_EPHEMERAL_PG_ABORT_TEST")!="1",
    reason="Ephemeral CI PostgreSQL ONLY",
)


SCHEMA_SQL="""
CREATE TABLE public.t100_live_v40_slot_reservations(
 signal_id bigint PRIMARY KEY,symbol text,external_oid text,
 state text,holder_id text,fencing_token bigint,
 updated_at timestamptz
);
CREATE TABLE public.t100_live_order_intents(
 signal_id bigint PRIMARY KEY,symbol text,external_oid text,
 state text,exchange_order_id text,failure_reason text,
 updated_at timestamptz
);
CREATE TABLE public.t100_live_v40_dispatch_claims(
 signal_id bigint PRIMARY KEY
);
CREATE TABLE public.t100_live_position_checkpoints(
 signal_id bigint,lifecycle_state text
);
CREATE TABLE public.t100_live_position_checkpoint_revisions(
 id bigint
);
CREATE TABLE public.t100_live_stop_amendments(state text);
CREATE TABLE public.t100_live_vol30_parents(status text);
CREATE TABLE public.t100_live_vol30_children(state text);
CREATE TABLE public.t100_live_executor_leases(
 lease_name text,lease_expires_at timestamptz
);
INSERT INTO public.t100_live_v40_slot_reservations
 (signal_id,symbol,external_oid,state,holder_id,fencing_token,updated_at)
 VALUES(756,'TAG_USDT',$1,'SUBMITTING','v40-first-canary-render-once',
        1,clock_timestamp()-interval '10 minutes');
INSERT INTO public.t100_live_order_intents
 (signal_id,symbol,external_oid,state,exchange_order_id,failure_reason,updated_at)
 VALUES(756,'TAG_USDT',$1,'SUBMITTING',NULL,NULL,
        clock_timestamp()-interval '10 minutes');
INSERT INTO public.t100_live_executor_leases(lease_name,lease_expires_at)
 VALUES('t100-live-executor',clock_timestamp()-interval '5 minutes');
GRANT USAGE ON SCHEMA public TO t100_live_executor_runtime;
GRANT SELECT ON ALL TABLES IN SCHEMA public
 TO t100_live_executor_runtime;
GRANT UPDATE ON public.t100_live_v40_slot_reservations,
 public.t100_live_order_intents TO t100_live_executor_runtime;
"""


@pytest.mark.asyncio
async def test_ephemeral_real_pg_serializable_abort_never_needs_mexc():
    import asyncpg
    admin=os.environ["V40_EPHEMERAL_PG_ADMIN_DSN"]
    runtime=os.environ["V40_EPHEMERAL_PG_RUNTIME_DSN"]
    conn=await asyncpg.connect(dsn=admin)
    try:
        await conn.execute("""
          CREATE ROLE t100_live_executor_runtime LOGIN PASSWORD 'testonly';
        """)
        # asyncpg execute cannot use $1 bind across multiple commands:
        # fixed fixture OID is generated deterministically by the SUT.
        await conn.execute(SCHEMA_SQL.replace(
            "$1","'"+m.EXACT_OID+"'"
        ))
    finally:
        await conn.close()
    pool=await asyncpg.create_pool(dsn=runtime,min_size=1,max_size=1)
    try:
        clean={
            "status":"V40_TAG756_TWO_SIGNED_HISTORY_AND_ACCOUNT_GETS_EMPTY_READONLY",
            "signal_id":756,"symbol":"TAG_USDT",
            "signed_two_passes":True,
            "all_order_states_observed":True,
            "all_account_positions_and_orders_flat":True,
            "mexc_posts":0,"database_writes":0,
        }
        report=await m.transition_tag756_preclaim_to_reviewed_abort(
            pool,signed_venue_evidence=clean,
        )
        assert report.status=="V40_TAG756_REVIEWED_ABORT_NO_DISPATCH_COMMITTED"
        assert report.database_writes==2 and report.mexc_posts==0
        certificate=await m.read_verified_tag_abort(pool)
        assert certificate.verified
        assert certificate.status=="V40_TAG756_SINGLE_REVIEWED_ABORT_NO_DISPATCH_CERTIFIED_READONLY"
        # A second call may NOT create a new trade or mutate again.
        repeated=await m.transition_tag756_preclaim_to_reviewed_abort(
            pool,signed_venue_evidence=clean,
        )
        assert repeated.database_writes==0
        assert repeated.mexc_posts==0
    finally:
        await pool.close()
