"""Regression tests for the defects found in the integrated application review.

Written before the corrections (CI-only real PostgreSQL + isolated venue):
  R1 OPEN position reconciliation depended on a newly completed candle
  R2 completed-candle validation missed missing TRAILING candles
  R3 account identity was not bookended within the application cycle
  R4 leverage-plan evidence fields were hardcoded instead of observed
  R5 aggregate stop protection was only checked after the whole child sequence
  F  two application instances must not both mutate (leader-lease fencing)
"""
from __future__ import annotations

import pytest

from tests.test_t100_v40_portfolio_application import (  # noqa: F401
    T0,
    UID,
    add_bar,
    add_stage2,
    certify_in_test_only,
    issue_test_permit,
    world,
)


async def _open_alpha(build, conn):
    await add_stage2(conn, 41, "ALPHA_USDT")
    app = build(issue_test_permit)
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED", report
    return app


@pytest.mark.asyncio
async def test_r1_stop_out_reconciled_without_a_new_candle(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    venue.move_price("ALPHA_USDT", "176")          # SL75 fires intrabar
    clock["now"] = T0 + 25 + 60                    # same bar: no new candle
    report = await app.run_cycle()
    assert "v40l41:V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED" in report.events
    assert report.slots_in_use == 0


@pytest.mark.asyncio
async def test_r2_missing_trailing_candle_is_detected(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    await add_bar(conn, "ALPHA_USDT", 1, open_=100, high=101, low=99, close=100)
    clock["now"] = T0 + 5400 + 30                  # bars T+1800 and T+3600 done
    pending = await app.run_cycle()                # T+3600 not yet ingested
    assert pending.status == "V40_APP_COMPLETED_CANDLE_PENDING"
    state = await app.executor.load("v40l41")
    assert state["last_completed_open_ts"] == T0 + 1800   # never skips ahead
    clock["now"] = T0 + 5400 + 900                 # far past the grace period
    missing = await app.run_cycle()
    assert missing.status == "V40_APP_COMPLETED_CANDLE_MISSING"
    assert not missing.ordinary


@pytest.mark.asyncio
async def test_r3_account_uid_bookended_before_entry(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    venue.uid_sequence = [UID, "73000099", "73000099"]
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_ACCOUNT_UID_BINDING_DRIFT"
    assert venue.posts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cap,status", [
    (2, "V40_APP_EXACT_LOT_NO_MARGIN_PLAN_AT_CONFIGURED_LEVERAGE"),
    (3, "V40_APP_ENTRY_OPENED"),
])
async def test_r4_leverage_plan_uses_observed_account_tier(world, monkeypatch, cap, status):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    venue.risk_max_leverage = cap                  # account tier below/at 3x
    report = await build(issue_test_permit).run_cycle()
    assert report.status == status
    assert (venue.posts == []) is (status != "V40_APP_ENTRY_OPENED")


@pytest.mark.asyncio
async def test_r5_protection_checked_after_every_child(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    venue.stop_aggregation = "replace"             # child 2 cancels child 1's stop
    report = await build(issue_test_permit).run_cycle()
    assert report.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    assert len(venue.posts) == 2                   # child 3 never sent


@pytest.mark.asyncio
async def test_f_second_instance_never_mutates_while_lease_held(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    first = build(issue_test_permit, holder="v40-app-a")
    second = build(issue_test_permit, holder="v40-app-b")
    assert (await first.run_cycle()).status == "V40_APP_ENTRY_OPENED"
    posts = len(venue.posts)
    blocked = await second.run_cycle()
    assert blocked.status == "V40_APP_LEADER_LEASE_HELD"
    assert len(venue.posts) == posts


@pytest.mark.asyncio
async def test_f_stale_fencing_token_refuses_before_any_write_or_post(world, monkeypatch):
    from decimal import Decimal as D

    from app.t100_v40_logical_position_executor import V40LogicalPositionExecutorHalted

    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)                  # holds the lease
    await conn.execute(                                   # another holder takes over
        "UPDATE public.t100_live_executor_leases SET holder_id='other-holder', "
        "fencing_token=fencing_token+1",
    )
    posts = len(venue.posts)
    with pytest.raises(V40LogicalPositionExecutorHalted, match="FENCE_LOST"):
        await app.executor.open_logical_position(
            issue_test_permit(42, "BRAVO_USDT"), signal_id=42, symbol="BRAVO_USDT",
            total_contracts=D(10), reference_price=D(100), stop_price=D(175),
            min_vol=D(1), max_vol=D(20), vol_unit=D(1), price_tick=D("0.01"),
            leverage=3,
        )
    assert len(venue.posts) == posts
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_logical_positions WHERE signal_id=42",
    ) == 0


@pytest.mark.asyncio
async def test_f_concurrent_instances_enter_exactly_once(world, monkeypatch):
    import asyncio

    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    a = build(issue_test_permit, holder="v40-app-a")
    b = build(issue_test_permit, holder="v40-app-b")
    results = await asyncio.gather(a.run_cycle(), b.run_cycle())
    assert sorted(r.status for r in results) == [
        "V40_APP_ENTRY_OPENED", "V40_APP_LEADER_LEASE_HELD",
    ]
    assert len(venue.positions) == 1 and len(venue.posts) == 3
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_child_orders",
    ) == 3
