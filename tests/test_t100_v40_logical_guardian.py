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


# Pure synthetic four-slot fault matrix. No network, exchange mutations,
# production DB, permit issuance, or simulated evidence of a real trade.
def _four_slot_snapshot(count=4):
    from app.t100_v40_logical_guardian import V40LogicalLedgerSnapshot
    rows, children, positions, stops = [], [], [], []
    for n in range(1, count + 1):
        logical, symbol, pid = f"v40l{n}", f"TEST{n}_USDT", 100 + n
        rows.append({
            "logical_id": logical, "symbol": symbol, "state": "OPEN",
            "position_id": str(pid), "native_stop_price": D("175"),
        })
        children.append({
            "logical_id": logical, "purpose": "ENTRY", "state": "RECONCILED",
            "planned_contracts": D("10"), "filled_contracts": D("10"),
            "external_oid": f"v40e{n}c1",
        })
        positions.append({
            "symbol": symbol, "positionId": pid, "positionType": 2,
            "openType": 2, "state": 1, "holdVol": "10",
        })
        stops.append({
            "symbol": symbol, "positionId": pid, "id": 200 + n,
            "state": 1, "vol": "10", "stopLossPrice": "175",
            "takeProfitPrice": None,
        })
    return V40LogicalLedgerSnapshot(rows, children, [], [], [], True), positions, stops


def _four_slot_assess(snapshot, positions, stops):
    from app.t100_v40_logical_guardian import assess_logical_guardian
    out = assess_logical_guardian(
        snapshot, positions=positions, stops=stops, orders={},
    )
    assert out.entry_allowed is out.live_authorization is out.emergency_close_allowed is False
    assert out.mexc_posts == out.database_writes == 0
    return out


def test_four_owned_slots_observation_remains_non_authorizing():
    snapshot, positions, stops = _four_slot_snapshot()
    out = _four_slot_assess(snapshot, positions, stops)
    assert out.owned_cross_positions_count == 4
    assert out.all_owned_cross_native_market_sl_verified is True
    assert out.incident_alert is False


@pytest.mark.parametrize("slot", range(4))
@pytest.mark.parametrize("fault,status", [
    ("foreign_id", "V40_GUARDIAN_LOGICAL_UNOWNED_EXPOSURE_HALT"),
    ("isolated", "V40_GUARDIAN_LOGICAL_UNOWNED_EXPOSURE_HALT"),
    ("undercoverage", "V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT"),
    ("unknown_child", "V40_GUARDIAN_LOGICAL_UNKNOWN_CHILD_HALT"),
    ("review", "V40_GUARDIAN_LOGICAL_REVIEW_HALT"),
])
def test_four_slot_guardian_halts_for_fault_in_any_slot(slot, fault, status):
    snapshot, positions, stops = _four_slot_snapshot()
    if fault == "foreign_id":
        # A same-symbol, same-quantity replacement with its own stop is
        # not proof that the durable logical position owns the new ID.
        positions[slot]["positionId"] = 999
        stops[slot]["positionId"] = 999
    elif fault == "isolated":
        positions[slot]["openType"] = 1
    elif fault == "undercoverage":
        stops[slot]["vol"] = "9"
    elif fault == "unknown_child":
        snapshot.children[slot]["state"] = "UNKNOWN"
    elif fault == "review":
        snapshot.positions[slot]["state"] = "REVIEW"
    out = _four_slot_assess(snapshot, positions, stops)
    assert out.status == status
    assert out.incident_alert is True


def test_fifth_slot_is_not_a_valid_four_slot_observation():
    out = _four_slot_assess(*_four_slot_snapshot(5))
    assert out.status == "V40_GUARDIAN_LOGICAL_CONSERVATION_HALT"
    assert out.incident_alert is True


def test_four_slot_duplicate_native_stop_id_halts():
    snapshot, positions, stops = _four_slot_snapshot()
    stops[3]["id"] = stops[0]["id"]
    out = _four_slot_assess(snapshot, positions, stops)
    assert out.status == "V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT"
    assert out.incident_alert is True


def test_four_slot_orphan_ledger_child_halts():
    snapshot, positions, stops = _four_slot_snapshot()
    snapshot.children[3]["logical_id"] = "missing-logical"
    out = _four_slot_assess(snapshot, positions, stops)
    assert out.status == "V40_GUARDIAN_LOGICAL_CONSERVATION_HALT"
    assert out.incident_alert is True


def test_four_slot_proven_partial_residual_observed_without_close_permission():
    snapshot, positions, stops = _four_slot_snapshot()
    snapshot.positions[2].update(state="CLOSING", normal_exit_bar_ts=T0)
    positions[2]["holdVol"] = "4"
    snapshot.native_fills.append({
        "logical_id": snapshot.positions[2]["logical_id"],
        "filled_contracts": D("6"),
    })
    stops.pop(2)
    out = _four_slot_assess(snapshot, positions, stops)
    assert out.status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
    assert out.owned_cross_positions_count == 4
    assert out.all_owned_cross_native_market_sl_verified is False
    assert out.incident_alert is False


def test_incident_observation_reports_concurrent_slot_faults_without_authorization():
    from app.t100_v40_logical_incident_observation import observe_incident_snapshot
    snapshot, positions, stops = _four_slot_snapshot()
    stops[0]["vol"] = "9"
    snapshot.children[1]["state"] = "UNKNOWN"
    positions[2]["positionId"] = 999
    stops[2]["positionId"] = 999
    report = observe_incident_snapshot(
        snapshot, positions=positions, stops=stops, orders={},
    )
    assert len(report.slots) == 4
    assert report.slots[0].guardian_status == "V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT"
    assert report.slots[1].unknown_children == 1
    assert report.slots[2].guardian_status == "V40_GUARDIAN_LOGICAL_UNOWNED_EXPOSURE_HALT"
    assert report.slots[3].guardian_status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
    assert "stopLossType" in report.slots[3].stop_field_issues
    assert report.live_authorization is report.entry_allowed is report.emergency_close_allowed is False
    assert report.native_stop_execution_certified is False
    assert report.database_writes == report.mexc_posts == 0


def test_incident_observation_preserves_global_orphan_stop_halt():
    from app.t100_v40_logical_incident_observation import observe_incident_snapshot
    snapshot, positions, stops = _four_slot_snapshot()
    stops.append(dict(stops[0], symbol="ORPHAN_USDT", id=999, positionId=999))
    report = observe_incident_snapshot(
        snapshot, positions=positions, stops=stops, orders={},
    )
    assert report.account_status == "V40_GUARDIAN_LOGICAL_ORPHAN_STOP_HALT"
    assert len(report.slots) == 4
    assert report.emergency_close_allowed is False


def test_incident_observation_refuses_unverified_snapshot():
    from dataclasses import replace
    from app.t100_v40_logical_incident_observation import observe_incident_snapshot
    snapshot, positions, stops = _four_slot_snapshot()
    report = observe_incident_snapshot(
        replace(snapshot, readonly_repeatable_read=False),
        positions=positions, stops=stops, orders={},
    )
    assert report.account_status == "V40_INCIDENT_SNAPSHOT_UNVERIFIED"
    assert not report.slots


def test_incident_observation_no_false_market_execution_certificate():
    from app.t100_v40_logical_incident_observation import observe_incident_snapshot
    snapshot, positions, stops = _four_slot_snapshot()
    for stop in stops:
        stop.update(triggerSide=0, isFinished=0, positionType=2, errorCode=0,
                    stopLossType=0, stopLossReverse=2, lossTrend=1, volType=1,
                    profitLossVolType="SAME", orderId=0)
    report = observe_incident_snapshot(
        snapshot, positions=positions, stops=stops, orders={},
    )
    assert all(not slot.stop_field_issues for slot in report.slots)
    assert report.native_stop_execution_certified is False
    assert report.live_authorization is False


def test_incident_observation_reports_residual_and_pending_child_without_close_authority():
    from app.t100_v40_logical_incident_observation import observe_incident_snapshot
    snapshot, positions, stops = _four_slot_snapshot()
    snapshot.positions[2].update(state="CLOSING", normal_exit_bar_ts=T0)
    positions[2]["holdVol"] = "4"
    snapshot.native_fills.append({
        "logical_id": snapshot.positions[2]["logical_id"],
        "filled_contracts": D("6"),
    })
    stops.pop(2)
    snapshot.children.append({
        "logical_id": snapshot.positions[2]["logical_id"], "purpose": "EXIT",
        "state": "SUBMITTING", "recent_submitting": True,
        "external_oid": "v40x3c1", "planned_contracts": D("4"),
    })
    report = observe_incident_snapshot(
        snapshot, positions=positions, stops=stops, orders={},
    )
    assert report.slots[2].state == "CLOSING"
    assert report.slots[2].active_stops == 0
    assert report.slots[2].submitting_children == 1
    assert report.emergency_close_allowed is False



def _snapshot_with_closed_same_symbol():
    snapshot, positions, stops = _four_slot_snapshot()
    symbol = snapshot.positions[0]["symbol"]
    snapshot.positions.insert(0, {
        "logical_id": "v40l99", "symbol": symbol, "state": "CLOSED",
        "position_id": "999", "native_stop_price": D("175"),
    })
    snapshot.children.extend([
        {"logical_id": "v40l99", "purpose": purpose, "state": "RECONCILED",
         "planned_contracts": D("10"), "filled_contracts": D("10")}
        for purpose in ("ENTRY", "EXIT")
    ])
    snapshot.accounting.append({
        "logical_id": "v40l99", "position_id": "999", "symbol": symbol,
        "entry_contracts": D("10"), "closed_contracts": D("10"),
        "funding_records": 0,
    })
    return snapshot, positions, stops


def test_same_symbol_history_is_reconciled_without_authorizing_any_action():
    from app.t100_v40_logical_incident_observation import observe_incident_snapshot
    snapshot, positions, stops = _snapshot_with_closed_same_symbol()
    report = observe_incident_snapshot(snapshot, positions=positions, stops=stops, orders={})
    assert report.account_status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
    assert len(report.slots) == 4
    assert len(report.historical_symbol_observations) == 1
    assert report.historical_symbol_observations[0].issues == ()
    assert report.live_authorization is report.emergency_close_allowed is False
    assert report.database_writes == report.mexc_posts == 0


@pytest.mark.parametrize("fault,issue", [
    ("reused_id", "historical_position_id_still_present"),
    ("old_stop", "historical_position_has_active_stop"),
    ("unresolved_child", "unresolved_historical_child"),
    ("quantity", "historical_quantity_mismatch"),
    ("accounting", "historical_accounting_mismatch"),
    ("funding", "historical_funding_identity_mismatch"),
    ("native", "historical_native_fill_identity_mismatch"),
    ("nonfinite", "historical_quantity_unverified"),
])
def test_same_symbol_history_reports_actual_unresolved_evidence(fault, issue):
    from app.t100_v40_logical_incident_observation import observe_incident_snapshot
    snapshot, positions, stops = _snapshot_with_closed_same_symbol()
    if fault == "reused_id":
        snapshot.positions[0]["position_id"] = str(positions[0]["positionId"])
    elif fault == "old_stop":
        stops.append(dict(stops[0], id=999, positionId=999))
    elif fault == "unresolved_child":
        snapshot.children[-1]["state"] = "UNKNOWN"
    elif fault == "quantity":
        snapshot.children[-1]["filled_contracts"] = D("9")
    elif fault == "accounting":
        snapshot.accounting[0]["closed_contracts"] = D("9")
    elif fault == "funding":
        snapshot.funding.append({
            "logical_id": "v40l99", "position_id": "101",
            "symbol": snapshot.positions[0]["symbol"],
        })
    elif fault == "native":
        snapshot.native_fills.append({
            "logical_id": "v40l99", "position_id": "101",
            "symbol": snapshot.positions[0]["symbol"], "filled_contracts": D("1"),
        })
    elif fault == "nonfinite":
        snapshot.children[-1]["filled_contracts"] = D("NaN")
    report = observe_incident_snapshot(snapshot, positions=positions, stops=stops, orders={})
    assert issue in report.historical_symbol_observations[0].issues
    assert report.account_status.endswith("_HALT")
    assert report.live_authorization is report.emergency_close_allowed is False
    assert report.database_writes == report.mexc_posts == 0


@pytest.mark.parametrize("historical_first", [True, False])
def test_guardian_distinguishes_closed_and_current_same_symbol_regardless_of_order(historical_first):
    snapshot, positions, stops = _snapshot_with_closed_same_symbol()
    if not historical_first:
        snapshot.positions.reverse()
    out = _four_slot_assess(snapshot, positions, stops)
    assert out.status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
    assert out.owned_cross_positions_count == 4
    assert out.incident_alert is False


@pytest.mark.parametrize("fault", [
    "missing_id", "old_position_live", "old_stop_live", "missing_accounting",
    "duplicate_accounting", "unresolved_child", "missing_fill_quantity",
    "native_wrong_identity", "funding_wrong_identity", "negative_native_quantity",
    "historical_residual", "old_id_reused", "historical_duplicate_id",
])
def test_guardian_preserves_halt_for_unresolved_historical_identity(fault):
    snapshot, positions, stops = _snapshot_with_closed_same_symbol()
    old = snapshot.positions[0]
    if fault == "missing_id":
        old["position_id"] = None
    elif fault == "old_position_live":
        positions[0]["positionId"] = 999
        stops[0]["positionId"] = 999
    elif fault == "old_stop_live":
        stops.append(dict(stops[0], id=999, positionId=999))
    elif fault == "missing_accounting":
        snapshot.accounting.clear()
    elif fault == "duplicate_accounting":
        snapshot.accounting.append(dict(snapshot.accounting[0]))
    elif fault == "unresolved_child":
        snapshot.children[-1]["state"] = "SUBMITTING"
        snapshot.children[-1]["recent_submitting"] = True
    elif fault == "missing_fill_quantity":
        snapshot.children[-1]["filled_contracts"] = None
    elif fault == "native_wrong_identity":
        snapshot.children[-1]["filled_contracts"] = D("9")
        snapshot.native_fills.append({
            "logical_id": "v40l99", "position_id": "101",
            "symbol": old["symbol"], "filled_contracts": D("1"),
        })
    elif fault == "funding_wrong_identity":
        snapshot.accounting[0]["funding_records"] = 1
        snapshot.funding.append({
            "logical_id": "v40l99", "position_id": "101",
            "symbol": old["symbol"],
        })
    elif fault == "negative_native_quantity":
        snapshot.children[-2]["filled_contracts"] = D("9")
        snapshot.native_fills.append({
            "logical_id": "v40l99", "position_id": "999",
            "symbol": old["symbol"], "filled_contracts": D("-1"),
        })
    elif fault == "historical_residual":
        snapshot.children[-1]["filled_contracts"] = D("9")
    elif fault == "old_id_reused":
        old["position_id"] = str(positions[0]["positionId"])
    elif fault == "historical_duplicate_id":
        snapshot.positions.append(dict(old, logical_id="v40l98"))
    out = _four_slot_assess(snapshot, positions, stops)
    assert out.status.endswith("_HALT")
    assert out.incident_alert is True


def test_guardian_zero_fill_closed_attempt_does_not_own_later_same_symbol_position():
    snapshot, positions, stops = _four_slot_snapshot()
    symbol = snapshot.positions[0]["symbol"]
    snapshot.positions.insert(0, {
        "logical_id": "v40l99", "symbol": symbol, "state": "CLOSED",
        "position_id": None, "native_stop_price": D("175"),
    })
    snapshot.children.append({
        "logical_id": "v40l99", "purpose": "ENTRY", "state": "RECONCILED",
        "planned_contracts": D("10"), "filled_contracts": D("0"),
    })
    out = _four_slot_assess(snapshot, positions, stops)
    assert out.status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
    assert out.owned_cross_positions_count == 4
    assert not out.incident_alert


# Four-slot restart bookends: fake venue and ledger observations only.
# Exercise the production read-only observer orchestration, not an executor
# or permit path. No network, credentials, database writes or venue posts.
@pytest.mark.asyncio
@pytest.mark.parametrize("scenario,expected", [
    ("four_open", "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"),
    ("mixed_lifecycle", "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"),
    ("ledger_drift", "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT"),
    ("position_drift", "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT"),
    ("stop_drift", "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT"),
    ("incomplete_inventory", "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT"),
    ("count_mismatch", "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT"),
    ("foreign_open_order", "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT"),
    ("unknown_child", "V40_GUARDIAN_LOGICAL_UNKNOWN_CHILD_HALT"),
    ("stale_missing_order", "V40_GUARDIAN_LOGICAL_CHILD_ORIGIN_HALT"),
    ("wrong_exit_side", "V40_GUARDIAN_LOGICAL_CHILD_ORIGIN_HALT"),
    ("order_get_failure", "V40_GUARDIAN_LOGICAL_LEDGER_OR_VENUE_UNAVAILABLE_HALT"),
    ("wrong_position_mode", "V40_GUARDIAN_ACCOUNT_HEDGE_MODE_UNVERIFIED_HALT"),
])
async def test_four_slot_restart_readonly_bookends(monkeypatch, scenario, expected):
    from copy import deepcopy
    import app.t100_v40_logical_guardian as guardian
    import app.t100_v40_guardian_account_and_owned as account
    snapshot, positions, stops = _four_slot_snapshot()
    orders = {}
    origin_calls = []
    reads = []

    if scenario == "mixed_lifecycle":
        # Two fully open slots, one proven partial native exit with a
        # delayed residual, and one durable but not-yet-visible entry.
        snapshot.positions[2].update(state="CLOSING", normal_exit_bar_ts=T0)
        positions[2]["holdVol"] = "4"
        snapshot.native_fills.append({
            "logical_id": "v40l3", "filled_contracts": D("6"),
            "position_id": "103", "symbol": "TEST3_USDT",
        })
        stops.pop(2)
        snapshot.positions[3].update(state="ENTERING", position_id=None)
        snapshot.children[3].update(state="SUBMITTING", recent_submitting=True,
                                    filled_contracts=None)
        positions.pop(3)
        stops.pop(2)
    elif scenario == "unknown_child":
        snapshot.children[2]["state"] = "UNKNOWN"
    elif scenario in ("stale_missing_order", "wrong_exit_side", "order_get_failure"):
        child = {
            "logical_id": "v40l3", "purpose": "EXIT", "state": "SUBMITTING",
            "recent_submitting": False, "external_oid": "v40x3c1",
            "planned_contracts": D("4"),
        }
        snapshot.children.append(child)
        if scenario == "wrong_exit_side":
            orders["v40x3c1"] = {"side": 4, "dealVol": "0"}

    second = deepcopy(snapshot)
    after_positions = deepcopy(positions)
    after_stops = deepcopy(stops)
    if scenario == "ledger_drift":
        second.children[0]["filled_contracts"] = D("9")
    elif scenario == "position_drift":
        after_positions[1]["holdVol"] = "9"
    elif scenario == "stop_drift":
        after_stops[1]["stopLossPrice"] = "176"

    counts = {
        "account_wide_completeness_verified": scenario != "incomplete_inventory",
        "critical_inventory_equal_across_witness_window": True,
        "before_positions": len(positions), "after_positions": len(after_positions),
        "before_current_tpsl": len(stops), "after_current_tpsl": len(after_stops),
        "open_order_counts": {
            "sumCount": len(stops), "stopOrderCount": len(stops),
            "limitOrderCount": 0, "planOrderCount": 0, "trackOrderCount": 0,
        },
    }
    if scenario == "count_mismatch":
        counts["after_positions"] += 1
    if scenario == "foreign_open_order":
        counts["open_order_counts"]["limitOrderCount"] = 1
        counts["open_order_counts"]["sumCount"] += 1

    ledger_frames = iter((snapshot, second))
    position_frames = iter((positions, after_positions))
    stop_frames = iter((stops, after_stops))

    async def read_snapshot(self):
        reads.append("ledger")
        return deepcopy(next(ledger_frames))

    class Venue:
        async def open_positions(self):
            reads.append("positions")
            return deepcopy(next(position_frames))

        async def open_stop_orders(self):
            reads.append("stops")
            return deepcopy(next(stop_frames))

        async def order_by_external_oid(self, symbol, oid):
            origin_calls.append((symbol, oid))
            if scenario == "order_get_failure":
                raise RuntimeError("synthetic GET failure")
            return deepcopy(orders.get(oid))

    class Completeness:
        async def inspect(self):
            reads.append("completeness")
            return deepcopy(counts)

    async def mode_get(*args, **kwargs):
        return 2 if scenario == "wrong_position_mode" else 1

    # Deliberately no live clients or pool methods are supplied.
    reader = guardian.V40LogicalGuardianReader(
        object(), expected_role=V40_GUARDIAN_READER_ROLE,
    )
    signed = GetOnlyMexcTransport(
        object(), api_key="synthetic-test-key", api_secret="synthetic-test-secret",
    )
    monkeypatch.setattr(guardian.V40LogicalGuardianReader, "read_snapshot", read_snapshot)
    monkeypatch.setattr(guardian, "_components", lambda _: (Venue(), Completeness()))
    monkeypatch.setattr(account, "_hedge_mode_bounded_get", mode_get)
    out = await guardian.observe_v40_logical_guardian(reader=reader, signed_get=signed)
    assert out.status == expected
    assert out.entry_allowed is out.live_authorization is out.emergency_close_allowed is False
    assert out.mexc_posts == out.database_writes == 0
    if scenario == "wrong_position_mode":
        assert not reads and not origin_calls
    elif scenario == "order_get_failure":
        assert origin_calls == [("TEST3_USDT", "v40x3c1")]
    else:
        assert reads == [
            "ledger", "positions", "stops", "completeness",
            "ledger", "positions", "stops",
        ]
    if scenario == "mixed_lifecycle":
        assert origin_calls == [("TEST4_USDT", "v40e4c1")]
        assert out.owned_cross_positions_count == 3
        assert out.all_owned_cross_native_market_sl_verified is False
    if scenario == "four_open":
        assert out.owned_cross_positions_count == 4
        assert not origin_calls
    if expected.endswith("_HALT"):
        assert out.incident_alert is True


@pytest.mark.asyncio
async def test_four_slot_restart_real_postgres_reader_and_mock_http_no_posts(world):
    """Direct fixture seed, not executor dispatch or production evidence."""
    from tests.v40_isolated_venue import Position
    venue, _build, _clock, conn, _notices = world
    symbols = ("ALPHA_USDT", "BRAVO_USDT", "CHARLIE_USDT", "DELTA_USDT")
    for n, symbol in enumerate(symbols, 1):
        signal_id, pid, oid = 100 + n, 200 + n, 300 + n
        lid = f"v40l{signal_id}"
        await conn.execute("""
            INSERT INTO public.t100_v40_logical_positions
              (logical_id,signal_id,symbol,planned_contracts,child_count,
               position_id,entry_price,filled_contracts,filled_at_ts,
               native_stop_price,state)
            VALUES ($1,$2,$3,10,1,$4,100,10,$5,175,'OPEN')
        """, lid, signal_id, symbol, str(pid), T0)
        await conn.execute("""
            INSERT INTO public.t100_v40_child_orders
              (external_oid,logical_id,purpose,child_index,planned_contracts,
               state,exchange_order_id,filled_contracts,avg_price,fee_usdt,
               bar_open_ts)
            VALUES ($1,$2,'ENTRY',1,10,'RECONCILED',$3,10,100,0.4,$4)
        """, f"v40e{signal_id}c1", lid, str(oid), T0)
        position = Position(pid, symbol, D("10"), D("100"), 3,
                            D("100"), venue.now_ms())
        venue.positions[pid] = position
        venue._place_stop(position, D("10"), D("175"), oid)

    # No executor or permit provider is instantiated or invoked. Use a new
    # restricted pool and new signed GET transport for each observation.
    snapshots = []
    for _ in range(2):
        pool = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
        try:
            reader = V40LogicalGuardianReader(pool, expected_role=V40_GUARDIAN_READER_ROLE)
            snapshots.append(await reader.read_snapshot())
            async with venue.client() as client:
                signed = GetOnlyMexcTransport(client, api_key=KEY, api_secret=SECRET)
                out = await observe_v40_logical_guardian(reader=reader, signed_get=signed)
            assert out.status == "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
            assert out.owned_cross_positions_count == 4
            assert out.incident_alert is False
            assert out.entry_allowed is out.live_authorization is out.emergency_close_allowed is False
            assert out.database_writes == out.mexc_posts == 0
        finally:
            await pool.close()
    assert snapshots[0] == snapshots[1]
    assert len(snapshots[0].positions) == 4
    assert len(snapshots[0].children) == 4

    # One degraded stop in the fourth slot must be visible after another
    # reader restart, without modifying the ledger or mock venue.
    target = next(s for s in venue.stops.values() if s["symbol"] == symbols[-1])
    target["vol"] = 9
    pool = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        reader = V40LogicalGuardianReader(pool, expected_role=V40_GUARDIAN_READER_ROLE)
        async with venue.client() as client:
            signed = GetOnlyMexcTransport(client, api_key=KEY, api_secret=SECRET)
            out = await observe_v40_logical_guardian(reader=reader, signed_get=signed)
        assert out.status == "V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT"
        assert out.incident_alert is True
        assert out.entry_allowed is out.live_authorization is out.emergency_close_allowed is False
        assert out.database_writes == out.mexc_posts == 0
        assert await reader.read_snapshot() == snapshots[0]
    finally:
        await pool.close()
    assert venue.posts == []
    assert venue.requests and all(method == "GET" for method, _ in venue.requests)
