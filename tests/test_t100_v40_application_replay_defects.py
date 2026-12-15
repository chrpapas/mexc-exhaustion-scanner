"""Defects found by the application-level historical replay (written first).

CI-only real PostgreSQL + isolated venue, through full application cycles:
  H1 a native stop fill did not consume the shared (symbol, bar) turnover
     quota, so a same-bar delayed exit double-spent it
  H2 a tightened trailing level already crossed by the market halted the
     application (frozen model: exit at the next open, possibly partial)
  H3 a Stage2 deferred by four occupied slots was admitted later in the same
     bar when a native stop freed a slot (frozen: one capacity rejection)
  H4 the prior-close risk trim omitted positions whose exit was pending
"""
from __future__ import annotations

import time
from datetime import timedelta
from decimal import ROUND_FLOOR
from decimal import Decimal as D

import pytest

from app.t100_v40_logical_position import FOREIGN_STOP, frozen_risk_trim_notional
from tests.test_t100_v40_application_accounting_quota import _four_slots_under_adverse_move
from tests.test_t100_v40_portfolio_application import (  # noqa: F401
    SYMBOLS,
    T0,
    T,
    add_stage2,
    certify_in_test_only,
    issue_test_permit,
    world,
)


def _venue_clock(venue, at):
    venue._clock_offset_ms = int(at * 1000) - int(time.time() * 1000)


async def _bar(conn, symbol, index, *, open_, high, low, close, amount):
    await conn.execute("""
        INSERT INTO public.candles (symbol, interval, open_time, open, high, low,
          close, volume, amount) VALUES ($1,'Min30',$2,$3,$4,$5,$6,1,$7)""",
        symbol, T + timedelta(minutes=30 * index), open_, high, low, close, amount)


async def _open_alpha(build, conn):
    await add_stage2(conn, 41, "ALPHA_USDT")
    app = build(issue_test_permit)
    assert (await app.run_cycle()).status == "V40_APP_ENTRY_OPENED"
    return app


@pytest.mark.asyncio
async def test_h1_native_stop_fill_consumes_the_shared_bar_quota(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    # Bar T+1800: quota = 5% x 40000 = 2000 USDT, shared by every fill.
    await _bar(conn, "ALPHA_USDT", 0, open_=100, high=101, low=99, close=100, amount=40000)
    _venue_clock(venue, T0 + 1800 + 30)
    venue.set_asks("ALPHA_USDT", [("175.5", "5")])        # stop covers only 5
    venue.move_price("ALPHA_USDT", "175", rebook=False)
    venue.set_book("ALPHA_USDT", price="175", depth_vol="1000")

    clock["now"] = T0 + 1800 + 60                          # same bar as the stop
    report = await app.run_cycle()
    [row] = [dict(r) for r in await conn.fetch(
        "SELECT * FROM public.t100_v40_native_stop_fills WHERE filled_contracts > 0")]
    assert (row["filled_contracts"], row["avg_price"]) == (D(5), D("175.5"))
    assert row["bar_open_ts"] == T0 + 1800
    exits = [dict(r) for r in await conn.fetch(
        "SELECT filled_contracts, bar_open_ts FROM public.t100_v40_child_orders "
        "WHERE purpose='EXIT'")]
    remaining = D(2000) - D(5) * D("175.5")
    expected = (remaining / D(175)).to_integral_value(rounding=ROUND_FLOOR)
    assert expected == 6                                   # not 11 (= 2000 / 175)
    assert [e["filled_contracts"] for e in exits] == [expected]
    assert "v40l41:V40_LOGICAL_RESIDUAL_PARTIALLY_COVERED_DELAYED" in report.events
    again = await app.run_cycle()                          # quota now spent
    assert "v40l41:V40_LOGICAL_DELAYED_EXIT_PENDING_NO_QUOTA" in again.events
    # Restart: the journal is read again, nothing is double-counted.
    restarted = await build(issue_test_permit).run_cycle()
    assert "v40l41:V40_LOGICAL_DELAYED_EXIT_PENDING_NO_QUOTA" in restarted.events
    assert await conn.fetchval("SELECT count(*) FROM public.t100_v40_native_stop_fills") == 3


@pytest.mark.asyncio
async def test_h2_crossed_trailing_level_exits_at_market_then_delayed(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    # Completed bar T+1800 arms the trail (low 85) and closes above the new
    # level (~85.5): the frozen model exits at the next open.
    await _bar(conn, "ALPHA_USDT", 1, open_=100, high=101, low=85, close=86, amount=35000)
    _venue_clock(venue, T0 + 3600 + 20)
    venue.move_price("ALPHA_USDT", "86")
    clock["now"] = T0 + 3600 + 25
    report = await app.run_cycle()
    assert report.status == "V40_APP_WAIT_GENUINE_STAGE2", report
    assert "v40l41:V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED" in report.events
    [position] = venue.positions.values()
    assert position.hold_vol == D(30)                      # 1750 // 86 = 20 covered
    assert not [s for s in venue.stops.values() if s["state"] == 1]
    state = await app.executor.load("v40l41")
    assert state["state"] == "CLOSING" and state["trail_armed"] is True

    await _bar(conn, "ALPHA_USDT", 2, open_=86, high=87, low=85, close=86, amount=100000)
    clock["now"] = T0 + 5400 + 25
    _venue_clock(venue, clock["now"])
    report = await app.run_cycle()
    assert "v40l41:V40_LOGICAL_RESIDUAL_COVERED_SLOT_RELEASED" in report.events
    assert venue.positions == {}


@pytest.mark.asyncio
async def test_h3_capacity_rejection_is_latched_within_the_bar(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    for signal_id, symbol in zip(range(41, 46), SYMBOLS[:5]):
        await add_stage2(conn, signal_id, symbol)
    app = build(issue_test_permit)
    statuses = [(await app.run_cycle()).status for _ in range(5)]
    assert statuses == ["V40_APP_ENTRY_OPENED"] * 4 + ["V40_APP_FOUR_SLOTS_OCCUPIED"]
    restarted = build(issue_test_permit)                   # in-memory latch is gone
    clock["now"] = T0 + 300                                # ECHO still visible
    _venue_clock(venue, clock["now"])
    venue.move_price("ALPHA_USDT", "176")                  # stop frees a slot
    report = await restarted.run_cycle()
    assert "v40l41:V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED" in report.events
    assert report.status == "V40_APP_FOUR_SLOTS_OCCUPIED"
    assert "ECHO_USDT" not in {p.symbol for p in venue.positions.values()}
    assert await conn.fetchval(
        "SELECT action FROM public.t100_v40_candidate_decisions WHERE signal_id=45") == "REJECT"
    assert (await restarted.run_cycle()).status == "V40_APP_FOUR_SLOTS_OCCUPIED"


@pytest.mark.asyncio
async def test_h4_risk_trim_plan_includes_a_pending_exit(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _four_slots_under_adverse_move(build, conn, venue, clock, amount=1_000_000)
    # DELTA's stop covers only 10 of 50: its residual exit is pending.
    venue.set_asks("DELTA_USDT", [("175.5", "10")])
    venue.move_price("DELTA_USDT", "176", rebook=False)
    venue.set_book("DELTA_USDT", price="176", depth_vol="0.0001")
    venue.books["DELTA_USDT"].asks = []                    # no cover this bar
    await conn.execute("UPDATE public.candles SET high=176, close=176 WHERE "
                       "symbol='DELTA_USDT' AND open_time=$1", T)
    closes = {s: D(115) for s in SYMBOLS[:3]} | {"DELTA_USDT": D(176)}
    positions = list(venue.positions.values())
    equity = venue.cash + sum((p.hold_avg_price - closes[p.symbol]) * p.hold_vol
                              for p in positions)
    gross = sum(p.hold_vol * closes[p.symbol] for p in positions)
    expected = frozen_risk_trim_notional(equity=equity, gross=gross, cost_bps=D(100))
    report = await app.run_cycle()
    assert D(report.trim_required_usdt) == expected
    assert "v40l44:V40_LOGICAL_RISK_TRIM_PARTIAL_DELAYED" in report.events


@pytest.mark.asyncio
async def test_h5_normal_exit_at_the_open_keeps_its_slot_for_that_bar(world, monkeypatch):
    """Frozen order: a bar's candidates are admitted before that bar's exits,
    so a position stopped out at the open of bar t still fills its slot for
    the Stage2 of bar t (HYBRID AR_USDT 2025-11-08T00:30 vs DASH_USDT)."""
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    for signal_id, symbol in zip(range(41, 45), SYMBOLS[:4]):
        await add_stage2(conn, signal_id, symbol)
    app = build(issue_test_permit)
    for _ in range(4):
        assert (await app.run_cycle()).status == "V40_APP_ENTRY_OPENED"
    for symbol in SYMBOLS[:4]:
        await _bar(conn, symbol, 0, open_=100, high=101, low=99, close=100, amount=100000)
    await add_stage2(conn, 45, "ECHO_USDT", offset_s=1800)
    venue.cash += D(100000)                            # no risk trim in this test
    _venue_clock(venue, T0 + 1800 + 1)
    venue.move_price("ALPHA_USDT", "176")              # gap through SL75 at the open
    clock["now"] = T0 + 1800 + 25
    report = await app.run_cycle()
    assert "v40l41:V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED" in report.events, report
    assert report.status == "V40_APP_FOUR_SLOTS_OCCUPIED", report.events
    clock["now"] = T0 + 1800 + 300                     # still bar t: slot held
    assert (await app.run_cycle()).status == "V40_APP_FOUR_SLOTS_OCCUPIED"
    assert "ECHO_USDT" not in {p.symbol for p in venue.positions.values()}


@pytest.mark.asyncio
async def test_h6_pending_exit_then_planned_trim_has_exact_positive_quantity(world, monkeypatch):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    app = await _four_slots_under_adverse_move(build, conn, venue, clock, amount=1_000_000)
    _venue_clock(venue, clock["now"])
    venue.set_asks("DELTA_USDT", [("175.5", "10")])
    venue.move_price("DELTA_USDT", "176", rebook=False)   # native normal partial: 10 of 50
    await conn.execute("UPDATE public.candles SET high=176, close=176 WHERE "
                       "symbol='DELTA_USDT' AND open_time=$1", T)
    state = await app.executor.load("v40l44")
    await app.executor.journal_native_stop_fills(state)
    exit_bar = await conn.fetchval(
        "SELECT max(bar_open_ts) FROM public.t100_v40_native_stop_fills WHERE logical_id='v40l44'")
    await conn.execute(
        "UPDATE public.t100_v40_logical_positions SET state='CLOSING', normal_exit_bar_ts=$2 "
        "WHERE logical_id=$1", "v40l44", exit_bar)
    for symbol in SYMBOLS[:4]:
        price = 176 if symbol == "DELTA_USDT" else 115
        await _bar(conn, symbol, 1, open_=price, high=price, low=price,
                   close=price, amount=1_000_000)
    clock["now"] = T0 + 3600 + 25
    _venue_clock(venue, clock["now"])

    positions = list(venue.positions.values())
    closes = {s: D(115) for s in SYMBOLS[:3]} | {"DELTA_USDT": D(176)}
    equity = venue.cash + sum((p.hold_avg_price - closes[p.symbol]) * p.hold_vol
                              for p in positions)
    gross = sum(p.hold_vol * closes[p.symbol] for p in positions)
    required = frozen_risk_trim_notional(equity=equity, gross=gross, cost_bps=D(100))
    assert required > 0
    delta_marked = D(40) * D(176)
    assert delta_marked >= max(D(50) * D(115) for _ in SYMBOLS[:3])
    fraction = min(D(1), required / delta_marked)

    # The delayed order finds only 18 contracts. Replenish the isolated book
    # after that order so the already-planned trim has a positive executable lot.
    venue.set_asks("DELTA_USDT", [("176", "18")])
    record = venue._record_order
    replenished = False

    def replenish(*args, **kwargs):
        nonlocal replenished
        order = record(*args, **kwargs)
        if (kwargs.get("external_oid") or "").startswith("v40x44") and not replenished:
            replenished = True
            venue.set_asks("DELTA_USDT", [("176", "100")])
        return order

    monkeypatch.setattr(venue, "_record_order", replenish)
    from app import t100_v40_portfolio_application as portfolio_module
    observed = {}
    risk_function = portfolio_module.frozen_risk_trim_notional

    def observe_plan(*, equity, gross, cost_bps):
        observed.update(equity=equity, gross=gross)
        return risk_function(equity=equity, gross=gross, cost_bps=cost_bps)

    monkeypatch.setattr(portfolio_module, "frozen_risk_trim_notional", observe_plan)
    report = await app.run_cycle()
    assert D(report.trim_required_usdt) == required, (report.events, observed, equity, gross)
    events = report.events
    delayed = next(i for i, e in enumerate(events)
                   if e == "v40l44:V40_LOGICAL_RESIDUAL_PARTIALLY_COVERED_DELAYED")
    trimmed = next(i for i, e in enumerate(events)
                   if e.startswith("v40l44:V40_LOGICAL_RISK_TRIM_"))
    assert delayed < trimmed
    rows = await conn.fetch(
        "SELECT c.exit_kind, c.filled_contracts FROM public.t100_v40_child_orders c "
        "JOIN public.t100_v40_logical_positions p USING (logical_id) "
        "WHERE p.symbol='DELTA_USDT' AND c.purpose='EXIT' ORDER BY c.child_index")
    expected_trim = (D(22) * fraction).to_integral_value(ROUND_FLOOR)
    totals = {}
    for row in rows:
        totals[row["exit_kind"]] = totals.get(row["exit_kind"], D(0)) + row["filled_contracts"]
    assert totals == {"delayed_exit": D(18), "trim": expected_trim}
    assert expected_trim > 0


@pytest.mark.asyncio
async def test_h7_native_fill_with_exact_remaining_coverage_is_not_ignored(world, monkeypatch):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    _venue_clock(venue, clock["now"])
    venue.set_asks("ALPHA_USDT", [("175.5", "20")])
    stop = sorted((s for s in venue.stops.values() if s["state"] == 1),
                  key=lambda s: s["id"])[0]
    expected_native = D(str(stop["vol"]))
    venue.last["ALPHA_USDT"] = venue.fair["ALPHA_USDT"] = D(176)
    venue._trigger_stop(stop, D(176))                        # exactly one child fires
    report = await app.run_cycle()
    assert "v40l41:V40_LOGICAL_DELAYED_EXIT_PENDING_NO_QUOTA" in report.events
    state = await app.executor.load("v40l41")
    assert state["state"] == "CLOSING" and state["normal_exit_bar_ts"] is not None
    assert await conn.fetchval(
        "SELECT filled_contracts FROM public.t100_v40_native_stop_fills "
        "WHERE logical_id='v40l41'") == expected_native
    assert not [s for s in venue.stops.values() if s["state"] == 1]


@pytest.mark.asyncio
async def test_h8_foreign_stop_cannot_bypass_pending_trim_protection(world, monkeypatch):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    own = sorted((s for s in venue.stops.values() if s["state"] == 1),
                 key=lambda s: s["id"])
    orphan = dict(own[0])
    orphan.update(id=999999, positionId=999999, state=1, isFinished=0,
                  placeOrderId=None)
    venue.stops[999999] = orphan
    for stop in own:
        stop.update(state=2, isFinished=1)
    await conn.execute(
        "UPDATE public.t100_v40_logical_positions SET state='CLOSING' WHERE logical_id='v40l41'")
    posts = len(venue.posts)
    out = await app.executor.trim(
        issue_test_permit(41, "ALPHA_USDT"), "v40l41", fraction=D("0.5"),
        price=D(100), quota_free_usdt=D(10000),
    )
    assert out.state == "REVIEW" and out.status == FOREIGN_STOP
    assert len(venue.posts) == posts


@pytest.mark.asyncio
async def test_h9_flat_crossed_exit_with_orphan_stop_reviews_without_slot_release(world, monkeypatch):
    venue, build, clock, conn, _notices = world
    certify_in_test_only(monkeypatch)
    app = await _open_alpha(build, conn)
    await _bar(conn, "ALPHA_USDT", 1, open_=100, high=101, low=85, close=86,
               amount=1_000_000)
    reduce = venue._reduce
    injected = False

    def orphan_after_close(position, filled, value):
        nonlocal injected
        reduce(position, filled, value)
        if position.hold_vol <= 0 and not injected:
            injected = True
            stop = next(s for s in venue.stops.values() if s["positionId"] == position.position_id)
            stop.update(state=1, isFinished=0, placeOrderId=None)

    monkeypatch.setattr(venue, "_reduce", orphan_after_close)
    _venue_clock(venue, T0 + 3600 + 20)
    venue.move_price("ALPHA_USDT", "86")
    clock["now"] = T0 + 3600 + 25
    report = await app.run_cycle()
    assert report.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    assert "v40l41:V40_LOGICAL_ORPHAN_STOPS_AFTER_CLOSE" in report.events
    assert (await app.executor.load("v40l41"))["state"] == "REVIEW"
