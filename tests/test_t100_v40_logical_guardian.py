"""Existing guardian worker compatibility with 048--050 logical positions."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from app.t100_live_guardian_readonly_once import GetOnlyMexcTransport
from app.t100_v40_guardian_ledger_reader import V40_GUARDIAN_READER_ROLE
from app.t100_v40_logical_guardian import (
    V40LogicalGuardianHalted, V40LogicalGuardianReader,
    _child_fill, observe_v40_logical_guardian,
)
from tests.test_t100_v40_application_replay_defects import _open_alpha
from tests.test_t100_v40_portfolio_application import (  # noqa: F401
    KEY, SECRET, T0, add_bar, certify_in_test_only, issue_test_permit, world,
)
from tests.v40_app_postgres import role_pool


def test_submitting_exit_requires_close_short_side_not_close_long():
    child = {
        "state": "SUBMITTING", "purpose": "EXIT",
        "planned_contracts": D("10"), "recent_submitting": False,
        "external_oid": "v40x41c1",
    }
    assert _child_fill(child, {
        "v40x41c1": {"side": 2, "dealVol": "4"},
    }) == D("4")
    with pytest.raises(V40LogicalGuardianHalted, match="child_origin"):
        _child_fill(child, {
            "v40x41c1": {"side": 4, "dealVol": "4"},
        })


async def _observe(venue, pool):
    reader = V40LogicalGuardianReader(pool, expected_role=V40_GUARDIAN_READER_ROLE)
    signed = GetOnlyMexcTransport(venue.client(), api_key=KEY, api_secret=SECRET)
    return await observe_v40_logical_guardian(reader=reader, signed_get=signed)


@pytest.mark.asyncio
async def test_guardian_reads_multiple_children_aggregate_stops_and_restart(world, monkeypatch):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    pool = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        reader = V40LogicalGuardianReader(pool, expected_role=V40_GUARDIAN_READER_ROLE)
        assert await reader.has_integrated_positions() is True
        out = await _observe(venue, pool)
        assert out.status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
        assert out.owned_cross_positions_count == 1
        assert out.all_owned_cross_native_market_sl_verified is True
        assert out.incident_alert is False
        assert len([s for s in venue.stops.values() if s["state"] == 1]) == 3
        # Application restart + a fresh guardian snapshot preserves the same proof.
        restarted = build(issue_test_permit)
        assert (await restarted.run_cycle()).ordinary is True
        again = await _observe(venue, pool)
        assert again.status == out.status and again.ledger_provenance_verified is True
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_guardian_accepts_conserved_partial_native_fill_and_delayed_residual(
    world, monkeypatch,
):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    await add_bar(conn, "ALPHA_USDT", 1, open_=99, high=100, low=85, close=85.1)
    clock["now"] = T0 + 3600 + 30
    venue.move_price("ALPHA_USDT", "85.1")
    assert (await app.run_cycle()).ordinary is True
    trail = min(D(str(s["stopLossPrice"])) for s in venue.stops.values()
                if s["symbol"] == "ALPHA_USDT" and s["state"] == 1)
    await add_bar(conn, "ALPHA_USDT", 2, open_=85.1, high=float(trail + 1),
                  low=85.1, close=float(trail + 1))
    venue.set_asks("ALPHA_USDT", [(str(trail + D("0.5")), "30")])
    venue.move_price("ALPHA_USDT", str(trail + D("0.5")), rebook=False)
    clock["now"] = T0 + 5400 + 30
    await app.run_cycle()
    state = await app.executor.load("v40l41")
    assert state["state"] == "CLOSING"
    assert state["normal_exit_bar_ts"] is not None
    assert not [s for s in venue.stops.values() if s["state"] == 1]
    assert next(iter(venue.positions.values())).hold_vol == D("20")
    pool = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        out = await _observe(venue, pool)
        assert out.status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
        assert out.owned_cross_positions_count == 1
        assert out.all_owned_cross_native_market_sl_verified is False
        assert out.incident_alert is False
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_guardian_closed_logical_history_requires_flat_venue_and_final_accounting(
    world, monkeypatch,
):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    venue.move_price("ALPHA_USDT", "175")
    await app.run_cycle()
    assert (await app.executor.load("v40l41"))["state"] == "CLOSED"
    assert not venue.positions
    pool = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        out = await _observe(venue, pool)
        assert out.status == "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING"
        assert out.monitored_account_flat is True
        assert out.incident_alert is False
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_guardian_bounds_fresh_submitting_visibility_and_rejects_stale(world, monkeypatch):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    await conn.execute("""
        INSERT INTO public.t100_v40_logical_positions
          (logical_id,signal_id,symbol,planned_contracts,child_count,
           native_stop_price,state)
        VALUES ('v40l41',41,'ALPHA_USDT',50,1,175,'ENTERING')
    """)
    await conn.execute("""
        INSERT INTO public.t100_v40_child_orders
          (external_oid,logical_id,purpose,child_index,planned_contracts,state,bar_open_ts)
        VALUES ('v40e41c1','v40l41','ENTRY',1,50,'SUBMITTING',$1)
    """, T0)
    pool = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        out = await _observe(venue, pool)
        assert out.status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
        assert out.monitored_account_flat is False
        assert out.owned_cross_positions_count == 0
        await conn.execute(
            "UPDATE public.t100_v40_child_orders SET "
            "created_at=clock_timestamp()-interval '9 seconds' WHERE external_oid='v40e41c1'"
        )
        assert (await _observe(venue, pool)).status == "V40_GUARDIAN_LOGICAL_CHILD_ORIGIN_HALT"
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_guardian_rejects_orphan_stop(world, monkeypatch):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    await _open_alpha(build, conn)
    own = next(s for s in venue.stops.values() if s["state"] == 1)
    orphan = dict(own)
    orphan.update(id=999999, positionId=999999, symbol="ORPHAN_USDT",
                  state=1, isFinished=0, placeOrderId=None)
    venue.stops[999999] = orphan
    pool = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        out = await _observe(venue, pool)
        assert out.status == "V40_GUARDIAN_LOGICAL_ORPHAN_STOP_HALT"
        assert out.incident_alert is True
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_guardian_rejects_undercoverage_review_and_unknown_child(world, monkeypatch):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    await _open_alpha(build, conn)
    stop = next(s for s in venue.stops.values() if s["state"] == 1)
    original_vol = stop["vol"]
    stop["vol"] = 1
    pool = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        out = await _observe(venue, pool)
        assert out.status == "V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT"
        stop["vol"] = original_vol
        await conn.execute(
            "UPDATE public.t100_v40_logical_positions SET state='REVIEW' "
            "WHERE logical_id='v40l41'"
        )
        assert (await _observe(venue, pool)).status == "V40_GUARDIAN_LOGICAL_REVIEW_HALT"
        await conn.execute(
            "UPDATE public.t100_v40_logical_positions SET state='OPEN' "
            "WHERE logical_id='v40l41'"
        )
        await conn.execute(
            "UPDATE public.t100_v40_child_orders SET state='UNKNOWN' "
            "WHERE logical_id='v40l41' AND child_index=1 AND purpose='ENTRY'"
        )
        assert (await _observe(venue, pool)).status == "V40_GUARDIAN_LOGICAL_UNKNOWN_CHILD_HALT"
    finally:
        await pool.close()
