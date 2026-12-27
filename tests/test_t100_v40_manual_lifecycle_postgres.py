"""Draft lifecycle transaction tests: real ephemeral PG, no exchange POST."""
from decimal import Decimal as D
import time
import pytest

from app.t100_live_leader_fencing import LeaderLeaseCoordinator, PostgresLeaderLeaseStore
from app.t100_v40_manual_fill_reconciliation import PostgresManualEvidenceStore, ManualEvidenceError
from app.t100_v40_manual_lifecycle import PostgresManualLifecycle
from app.t100_v40_logical_guardian import V40LogicalLedgerSnapshot, assess_logical_guardian
from tests.test_t100_v40_manual_fill_reconciliation import assess, fills, position, stops
from tests.test_t100_v40_portfolio_application import world  # noqa: F401

@pytest.mark.asyncio
async def test_manual_entry_and_close_project_to_existing_ledger(world):
    venue,build,clock,owner,_=world
    app=build()
    pool=app.executor.pool
    # The manual evidence/reservation tables and the widened external_oid CHECK
    # are provisioned by migrations 058/059 through the production runner.
    now=int(time.time())
    ts=now*1000
    bar=now//1800*1800
    await owner.execute("""
        INSERT INTO public.t100_v40_logical_positions
        (logical_id,signal_id,symbol,planned_contracts,child_count,native_stop_price,state,review_reason)
        VALUES('v40l41',41,'ALPHA_USDT',5,1,175,'CLOSED','V40_LOGICAL_ENTRY_NOT_FILLED')
    """)
    await owner.execute("""
        INSERT INTO public.t100_v40_child_orders
        (external_oid,logical_id,purpose,child_index,planned_contracts,state,exchange_order_id,
         filled_contracts,fee_usdt,bar_open_ts)
        VALUES('v40e41c1','v40l41','ENTRY',1,5,'RECONCILED','999',0,0,$1)
    """,bar)
    leases=LeaderLeaseCoordinator(PostgresLeaderLeaseStore(pool))
    lease=await leases.acquire("manual-integration-test")
    lifecycle=PostgresManualLifecycle(pool)
    evidence_store=PostgresManualEvidenceStore(pool)
    plan=dict(signal_id=41,symbol="ALPHA_USDT",direction="SHORT",margin_mode="CROSS",
              leverage=3,order_contracts="5",stop="175",observed_at_s=now)
    assert await lifecycle.reserve_zero_fill(lease=lease,plan=plan,price_tick=D(".01"),now_s=now)=="RESERVED_ZERO_FILL"
    e=assess(fill_sets=(fills(ts=ts),),earliest_fill_ms=ts,latest_fill_ms=ts+1000)
    await evidence_store.persist(e)
    assert await lifecycle.adopt_reserved_entry(lease=lease,evidence=e,now_s=now)=="ADOPTED_PROTECTED"
    assert await lifecycle.adopt_reserved_entry(lease=lease,evidence=e,now_s=now)=="ALREADY_ADOPTED"
    assert await app.executor.open_slots_in_use()==1
    row=await app.executor.load("v40l41")
    assert row["state"]=="OPEN" and row["filled_contracts"]==5
    assert row["children"][1]["external_oid"]=="v40m100"
    assert row["filled_at_ts"]==now
    # Same ordinary Guardian conservation model counts this as one position.
    snap=V40LogicalLedgerSnapshot([row],row["children"],[],[],[],True)
    guardian=assess_logical_guardian(snap,positions=[position()],stops=stops(),orders={})
    assert guardian.owned_cross_positions_count==1 and not guardian.incident_alert
    # Advance trailing state, then reconcile a manual reduction without resetting it.
    await owner.execute("UPDATE public.t100_v40_logical_positions SET best_profit_pct=15,trail_armed=true WHERE signal_id=41")
    partial=assess(position=position(3),stops=stops(3),
                   fill_sets=(fills(ts=ts),fills("101","2",2,2,90,ts+1000)),
                   known_order_ids=frozenset({"100"}),earliest_fill_ms=ts,latest_fill_ms=ts+2000)
    await evidence_store.persist(partial)
    with pytest.raises(ManualEvidenceError,match="ORIGIN_UNPROVEN"):
        await lifecycle.reconcile_external_close(lease=lease,evidence=partial,verified_non_native_order_ids=frozenset())
    assert await lifecycle.reconcile_external_close(lease=lease,evidence=partial,verified_non_native_order_ids=frozenset({"101"}))=="EXTERNAL_PARTIAL_CLOSE_JOURNALED"
    assert await lifecycle.reconcile_external_close(lease=lease,evidence=partial,verified_non_native_order_ids=frozenset({"101"}))=="ALREADY_RECONCILED"
    row=await app.executor.load("v40l41")
    assert row["trail_armed"] and row["best_profit_pct"]==15
    snap=V40LogicalLedgerSnapshot([row],row["children"],[],[],[],True)
    guardian=assess_logical_guardian(snap,positions=[position(3)],stops=stops(3),orders={})
    assert guardian.owned_cross_positions_count==1 and not guardian.incident_alert
    closed=assess(position=None,stops=[],fill_sets=(fills(ts=ts),fills("101","2",2,2,90,ts+1000),
                   fills("102","3",2,3,85,ts+2000)),known_order_ids=frozenset({"100","101"}),
                   earliest_fill_ms=ts,latest_fill_ms=ts+3000)
    await evidence_store.persist(closed)
    assert await lifecycle.reconcile_external_close(lease=lease,evidence=closed,verified_non_native_order_ids=frozenset({"102"}))=="EXTERNAL_FULL_CLOSE_JOURNALED"
    assert await app.executor.open_slots_in_use()==0
    assert (await app.executor.load("v40l41"))["state"]=="CLOSED"
    assert not venue.posts
    await leases.release(lease)
    with pytest.raises(ManualEvidenceError,match="LEASE_STALE"):
        await lifecycle.adopt_reserved_entry(lease=lease,evidence=e,now_s=now)
