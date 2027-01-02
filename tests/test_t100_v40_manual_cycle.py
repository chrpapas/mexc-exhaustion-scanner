"""Cycle-level manual intervention integration against isolated PG + MEXC venue.

These tests run the REAL ``V40PortfolioApplication.run_cycle`` with
``T100_V40_MANUAL_RECONCILIATION_ENABLED=true`` against the isolated PostgreSQL
schema (all migrations) and the in-memory MEXC venue. The reservation expiry
and the venue fill timestamps are real-time based, so the application clock is
aligned to the current Min30 bar; signals and candles are shifted accordingly.
No production credentials or network access.
"""
from __future__ import annotations

from decimal import Decimal as D
import time

import pytest

from app.mexc_trade import MexcTradeClient
from tests.test_t100_live_v40_stage2_source import T
from tests.test_t100_v40_portfolio_application import (
    KEY,
    SECRET,
    add_bar,
    add_stage2,
    certify_in_test_only,
    issue_test_permit,
    world,  # noqa: F401
)

BAR = 1800


def align_clock(clock, venue) -> int:
    """Freeze the application clock 30s into the current real Min30 bar and
    return the signal offset (seconds from the frozen fixture time T).

    The venue clock is frozen in lockstep with the application clock, so every
    venue fill/stop timestamp lives in the same frozen bar space. Without this,
    a test that happens to start at a real bar edge would see venue timestamps
    outside the reservation's admission bar and fail spuriously.
    """
    real = int(time.time())
    bar_open = (real // BAR) * BAR
    clock["now"] = bar_open + 30
    venue.frozen_ms = clock["now"] * 1000
    return int(clock["now"]) - 30 - int(T.timestamp())


def advance(clock, venue, seconds: int) -> None:
    """Advance the frozen application and venue clocks together."""
    clock["now"] += seconds
    venue.frozen_ms += seconds * 1000


async def manual_open(venue, symbol, volumes, *, stop_price="175", price="100"):
    """The operator manually opens the exact planned short position."""
    client = MexcTradeClient("https://api.mexc.com", api_key=KEY, api_secret=SECRET)
    client.client = venue.client()
    for i, vol in enumerate(volumes):
        await client._private_post("/api/v1/private/order/create", {
            "symbol": symbol, "price": price, "vol": str(vol), "leverage": 3,
            "side": 3, "type": 5, "openType": 2, "positionMode": 1,
            "externalOid": f"manual{i}", "stopLossPrice": stop_price,
        })


async def manual_close(venue, symbol, pid, vol, *, price="90"):
    """The operator manually closes (part of) the position on the venue."""
    client = MexcTradeClient("https://api.mexc.com", api_key=KEY, api_secret=SECRET)
    client.client = venue.client()
    await client._private_post("/api/v1/private/order/create", {
        "symbol": symbol, "price": price, "vol": str(vol), "side": 2, "type": 5,
        "openType": 2, "positionMode": 1, "positionId": pid,
    })


async def manual_cancel_stop(venue, symbol, vol):
    """The operator cancels one live stop of exactly this volume."""
    client = MexcTradeClient("https://api.mexc.com", api_key=KEY, api_secret=SECRET)
    client.client = venue.client()
    stop_id = next(
        s["id"] for s in venue.stops.values()
        if s["symbol"] == symbol and s["state"] == 1
        and D(str(s["vol"])) == D(vol)
    )
    await client._private_post("/api/v1/private/stoporder/cancel",
                               {"orders": [{"stopPlanOrderId": stop_id}]})


@pytest.mark.asyncio
@pytest.mark.parametrize("bar_pos_s", [0, 1790])
async def test_adoption_is_independent_of_real_bar_position(world, monkeypatch, bar_pos_s):
    """Regression: the cycle must adopt a manual fill at ANY real bar position.

    This is the CI bar-boundary flake encoded as a deterministic test: with the
    application clock frozen 30s into the bar and the venue clock frozen in
    lockstep, the reservation liveness and the fill census must never depend on
    where in the real 30-minute bar the test happens to run.
    """
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    real = int(time.time())
    bar_open = (real // BAR) * BAR
    monkeypatch.setattr(time, "time", lambda: float(bar_open + bar_pos_s))
    offset_s = align_clock(clock, venue)
    await add_stage2(conn, 41, "ALPHA_USDT", offset_s=offset_s)
    app = build(issue_test_permit, manual=True)

    venue.price_protection = D(0)
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_NOT_FILLED", report.events
    venue.price_protection = D("0.05")

    await manual_open(venue, "ALPHA_USDT", [17, 17, 16])
    report = await app.run_cycle()
    assert "manual:ADOPTED_PROTECTED" in report.events, report.events
    row = await app.executor.load("v40l41")
    assert row["state"] == "OPEN" and row["filled_contracts"] == 50


@pytest.mark.asyncio
async def test_zero_fill_reservation_adoption_and_manual_close_full_cycle(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    offset_s = align_clock(clock, venue)
    await add_stage2(conn, 41, "ALPHA_USDT", offset_s=offset_s)
    app = build(issue_test_permit, manual=True)

    # 1. Automated entry posts but fills nothing: the depth check passes, the
    #    venue walk fills 0 (price protection disabled on the venue side).
    venue.price_protection = D(0)
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_NOT_FILLED", report.events
    assert report.observed_entry_plan["order_contracts"] == "50"
    venue.price_protection = D("0.05")
    # The confirmed zero-fill attempt is durably reserved within its bar.
    reservation = await conn.fetchrow(
        "SELECT * FROM public.t100_v40_manual_reservations WHERE signal_id=41")
    assert reservation is not None and reservation["consumed_at"] is None
    assert reservation["contracts"] == 50 and reservation["stop_price"] == 175

    # 2. The operator manually opens the exact planned position (3 children).
    posts_before = len(venue.posts)              # 3 automated zero-fill children
    await manual_open(venue, "ALPHA_USDT", [17, 17, 16])
    posts_after_open = len(venue.posts)          # + 3 operator orders

    # 3. The next cycle adopts the reserved manual entry into the ledger.
    report = await app.run_cycle()
    assert report.status == "V40_APP_WAIT_GENUINE_STAGE2", report.events
    assert len(venue.posts) == posts_after_open  # adoption posts nothing
    row = await app.executor.load("v40l41")
    assert row["state"] == "OPEN" and row["filled_contracts"] == 50
    assert row["position_id"] is not None
    assert await conn.fetchval(
        "SELECT consumed_at IS NOT NULL FROM public.t100_v40_manual_reservations "
        "WHERE signal_id=41") is True
    manual_children = [c for c in row["children"] if c["external_oid"].startswith("v40m")]
    assert len(manual_children) == 3
    assert await app.executor.open_slots_in_use() == 1
    assert "manual:ADOPTED_PROTECTED" in report.events

    # 4. Duplicate prevention: a further cycle never re-adopts or re-journals.
    report = await app.run_cycle()
    assert await app.executor.open_slots_in_use() == 1
    children = (await app.executor.load("v40l41"))["children"]
    assert len([c for c in children if c["external_oid"].startswith("v40m")]) == 3

    # 5. The operator manually closes the whole position.
    pid = row["position_id"]
    advance(clock, venue, 5)                   # advance before the fill: with a
    await manual_close(venue, "ALPHA_USDT", pid, 50)  # frozen venue clock the
    # close must land in a later second than the entry fills.

    # 6. The next cycle journals the verified external close and releases the
    #    slot; the venue history provides the final accounting.
    report = await app.run_cycle()
    assert report.slots_in_use == 0, report.events
    closed = await app.executor.load("v40l41")
    assert closed["state"] == "CLOSED"
    exits = [c for c in closed["children"] if c["purpose"] == "EXIT"]
    assert len(exits) == 1, (report.events, [k for k, _ in notices])
    assert exits[0]["external_oid"].startswith("v40m")
    assert exits[0]["filled_contracts"] == 50
    assert "manual:EXTERNAL_FULL_CLOSE_JOURNALED" in report.events
    assert len(venue.posts) == posts_after_open + 1  # only the operator's close

    # 7. Restart recovery: a fresh instance journals nothing new.
    restarted = build(issue_test_permit, manual=True)
    report = await restarted.run_cycle()
    assert report.status == "V40_APP_WAIT_GENUINE_STAGE2", report.events
    exits2 = [c for c in (await restarted.executor.load("v40l41"))["children"]
              if c["purpose"] == "EXIT"]
    assert len(exits2) == 1
    assert "EXTERNAL_FULL_CLOSE_JOURNALED" not in report.events


@pytest.mark.asyncio
async def test_native_stop_close_is_never_journaled_as_manual(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    offset_s = align_clock(clock, venue)
    await add_stage2(conn, 41, "ALPHA_USDT", offset_s=offset_s)
    app = build(issue_test_permit, manual=True)

    # A normal automated entry fills (3 children, stop 175).
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED", report.events
    row = await app.executor.load("v40l41")
    pid = row["position_id"]

    # The venue's native stop triggers: the close order belongs to the stop.
    advance(clock, venue, 5)
    venue.move_price("ALPHA_USDT", "176")
    assert all(s["state"] == 3 or s["state"] == 4 for s in venue.stops.values())

    # The next cycle journals the close as a NATIVE stop fill, never manual.
    report = await app.run_cycle()
    assert await app.executor.open_slots_in_use() == 0, report.events
    assert not any(e.startswith("manual:EXTERNAL") for e in report.events)
    assert any(e == "manual:exit_unverified:MANUAL_CLOSE_ORIGIN_UNPROVEN"
               or e == "manual:exit_unverified:MANUAL_NO_UNJOURNALED_FILL"
               for e in report.events)
    closed = await app.executor.load("v40l41")
    assert closed["state"] == "CLOSED"
    assert not [c for c in closed["children"] if c["purpose"] == "EXIT"]
    native = await conn.fetch(
        "SELECT * FROM public.t100_v40_native_stop_fills WHERE logical_id='v40l41'")
    assert len(native) == 3                # one fill per triggered child stop
    assert sum(D(str(n["filled_contracts"])) for n in native) == 50


@pytest.mark.asyncio
async def test_partial_manual_close_preserves_trailing_state(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    offset_s = align_clock(clock, venue)
    await add_stage2(conn, 41, "ALPHA_USDT", offset_s=offset_s)
    app = build(issue_test_permit, manual=True)

    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED", report.events
    row = await app.executor.load("v40l41")
    pid = row["position_id"]

    # One completed bar arms the trailing state and tightens the native stop.
    advance(clock, venue, 3600 + 30)
    await add_bar(conn, "ALPHA_USDT", 1, open_=99, high=100, low=85, close=85.1,
                  offset_s=offset_s)
    venue.move_price("ALPHA_USDT", "85.1")
    report = await app.run_cycle()
    row = await app.executor.load("v40l41")
    assert row["state"] == "OPEN" and row["trail_armed"] is True
    assert row["best_profit_pct"] > 0

    # The operator manually reduces the position and cancels the matching stop.
    advance(clock, venue, 5)
    await manual_close(venue, "ALPHA_USDT", pid, 16, price="85")
    await manual_cancel_stop(venue, "ALPHA_USDT", 16)

    # The next cycle journals the partial close without resetting the trail.
    report = await app.run_cycle()
    assert "manual:EXTERNAL_PARTIAL_CLOSE_JOURNALED" in report.events, report.events
    row = await app.executor.load("v40l41")
    assert row["state"] == "OPEN"
    assert row["trail_armed"] is True and row["best_profit_pct"] > 0
    assert row["filled_contracts"] == 50          # entry basis preserved
    exits = [c for c in row["children"] if c["purpose"] == "EXIT"]
    assert len(exits) == 1 and exits[0]["filled_contracts"] == 16
    assert await app.executor.open_slots_in_use() == 1
    # The guardian conservation model still counts one owned position.
    from app.t100_v40_logical_guardian import V40LogicalLedgerSnapshot, assess_logical_guardian
    snap = V40LogicalLedgerSnapshot([row], row["children"], [], [], [], True)
    positions = await app.probe.raw_open_positions()
    stops = await app.probe.raw_open_stops()
    guardian = assess_logical_guardian(snap, positions=positions, stops=stops, orders={})
    assert guardian.owned_cross_positions_count == 1 and not guardian.incident_alert


@pytest.mark.asyncio
async def test_reservation_occupies_a_portfolio_slot(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    offset_s = align_clock(clock, venue)
    for signal_id, symbol in zip(range(41, 44), ("ALPHA_USDT", "BRAVO_USDT", "CHARLIE_USDT")):
        await add_stage2(conn, signal_id, symbol, offset_s=offset_s)
    await add_stage2(conn, 44, "DELTA_USDT", offset_s=offset_s)
    app = build(issue_test_permit, manual=True)

    # Three entries fill; the fourth is a zero-fill (durably reserved).
    for _ in range(3):
        report = await app.run_cycle()
        assert report.status == "V40_APP_ENTRY_OPENED", report.events
    venue.price_protection = D(0)
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_NOT_FILLED", report.events
    venue.price_protection = D("0.05")
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_manual_reservations "
        "WHERE consumed_at IS NULL AND expires_at > "
        "to_timestamp($1::double precision)", clock["now"]) == 1

    # A fifth signal is capacity-rejected: 3 open + 1 reservation = 4 slots.
    advance(clock, venue, 5)
    await add_stage2(conn, 45, "ECHO_USDT", offset_s=offset_s)
    report = await app.run_cycle()
    assert report.status == "V40_APP_FOUR_SLOTS_OCCUPIED", report.events
    assert await app.executor.open_slots_in_use() == 3

    # After the manual position is adopted and closed, the slot frees again.
    await manual_open(venue, "DELTA_USDT", [17, 17, 16])
    advance(clock, venue, 5)
    report = await app.run_cycle()
    assert "manual:ADOPTED_PROTECTED" in report.events, report.events
    assert await app.executor.open_slots_in_use() == 4
    delta = await app.executor.load("v40l44")
    await manual_close(venue, "DELTA_USDT", delta["position_id"], 50)
    advance(clock, venue, 5)
    report = await app.run_cycle()
    assert "manual:EXTERNAL_FULL_CLOSE_JOURNALED" in report.events, report.events
    assert await app.executor.open_slots_in_use() == 3


@pytest.mark.asyncio
async def test_mixed_manual_and_automated_positions(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    offset_s = align_clock(clock, venue)
    await add_stage2(conn, 41, "ALPHA_USDT", offset_s=offset_s)
    await add_stage2(conn, 42, "BRAVO_USDT", offset_s=offset_s)
    app = build(issue_test_permit, manual=True)

    # Signal 41 is a zero-fill; 42 fills automatically.
    venue.price_protection = D(0)
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_NOT_FILLED", report.events
    venue.price_protection = D("0.05")
    report = await app.run_cycle()
    assert report.status == "V40_APP_ENTRY_OPENED", report.events

    # The operator opens the manual replacement for 41; the cycle adopts it.
    await manual_open(venue, "ALPHA_USDT", [17, 17, 16])
    advance(clock, venue, 5)
    report = await app.run_cycle()
    assert "manual:ADOPTED_PROTECTED" in report.events, report.events

    # Both positions coexist: the manual one and the automated one.
    assert await app.executor.open_slots_in_use() == 2
    alpha = await app.executor.load("v40l41")
    bravo = await app.executor.load("v40l42")
    assert alpha["state"] == "OPEN" and bravo["state"] == "OPEN"
    assert alpha["symbol"] == "ALPHA_USDT" and bravo["symbol"] == "BRAVO_USDT"
    assert any(c["external_oid"].startswith("v40m") for c in alpha["children"])
    assert not any(c["external_oid"].startswith("v40m") for c in bravo["children"])

    # The guardian sees both as owned cross positions.
    from app.t100_v40_logical_guardian import V40LogicalLedgerSnapshot, assess_logical_guardian
    snap = V40LogicalLedgerSnapshot(
        [alpha, bravo], alpha["children"] + bravo["children"], [], [], [], True)
    positions = await app.probe.raw_open_positions()
    stops = await app.probe.raw_open_stops()
    guardian = assess_logical_guardian(snap, positions=positions, stops=stops, orders={})
    assert guardian.owned_cross_positions_count == 2 and not guardian.incident_alert
