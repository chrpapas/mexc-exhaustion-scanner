"""Durable funding/final accounting and the frozen shared turnover quota.

CI-only real PostgreSQL + isolated venue, through full application cycles.
Delayed exits and trims are sized by the frozen V39.1 model itself
(SimulatedShortPosition.settle_pending / trim under the shared 5% quota).
"""
from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_FLOOR
from decimal import Decimal as D

import pytest

from app.t100_v40_logical_position import frozen_risk_trim_notional
from tests.test_t100_v40_portfolio_application import (  # noqa: F401
    SYMBOLS,
    T,
    T0,
    add_bar,
    add_stage2,
    certify_in_test_only,
    issue_test_permit,
    world,
)


async def _open(build, conn, n=1):
    for signal_id, symbol in zip(range(41, 41 + n), SYMBOLS[:n]):
        await add_stage2(conn, signal_id, symbol)
    app = build(issue_test_permit)
    for _ in range(n):
        assert (await app.run_cycle()).status == "V40_APP_ENTRY_OPENED"
    return app


async def _rows(conn, sql, *args):
    return [dict(r) for r in await conn.fetch(sql, *args)]


@pytest.mark.asyncio
async def test_funding_complete_pagination_exactly_once_and_conflicts(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open(build, conn)
    for _ in range(150):                                   # two venue pages
        venue.settle_funding("ALPHA_USDT", "0.00001")
    expected = sum(D(str(r["funding"])) for r in venue.funding)
    first = await app.run_cycle()
    assert D(first.funding_by_logical["v40l41"]) == expected
    rows = await _rows(conn, "SELECT * FROM public.t100_v40_funding_settlements")
    assert len(rows) == 150 and len({r["record_id"] for r in rows}) == 150
    again = await build(issue_test_permit).run_cycle()     # restart: exactly once
    assert D(again.funding_by_logical["v40l41"]) == expected
    assert len(await _rows(conn, "SELECT 1 FROM public.t100_v40_funding_settlements")) == 150

    venue.funding_count_lie = 1                            # incomplete history
    halted = await app.run_cycle()
    assert halted.status == "V40_APP_ACCOUNTING_HALT"
    assert "V40_FUNDING_HISTORY_INCOMPLETE_OR_FOREIGN" in halted.events
    venue.funding_count_lie = 0
    venue.funding[0]["funding"] = 999                      # identity conflict
    conflict = await app.run_cycle()
    assert "V40_FUNDING_SETTLEMENT_IDENTITY_CONFLICT" in conflict.events


@pytest.mark.asyncio
async def test_final_accounting_written_once_after_close(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open(build, conn)
    venue.settle_funding("ALPHA_USDT", "0.0001")
    venue.settle_funding("ALPHA_USDT", "-0.00005")
    venue.move_price("ALPHA_USDT", "176")                 # SL75 stop-out
    clock["now"] = T0 + 25 + 60
    report = await app.run_cycle()
    assert "v40l41:V40_ACCOUNTING_FINAL_RECORDED" in report.events
    [row] = await _rows(conn, "SELECT * FROM public.t100_v40_logical_accounting")
    [closed] = venue.history
    assert row["closed_contracts"] == row["entry_contracts"] == D(50)
    assert row["funding_usdt"] == closed.funding == sum(
        D(str(r["funding"])) for r in venue.funding)
    assert row["funding_records"] == 2
    assert row["fees_usdt"] == closed.fees > 0
    assert row["realised_usdt"] == closed.realised
    await build(issue_test_permit).run_cycle()            # restart
    assert len(await _rows(conn, "SELECT 1 FROM public.t100_v40_logical_accounting")) == 1


@pytest.mark.asyncio
async def test_delayed_exit_follows_frozen_quota_across_bars(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open(build, conn)
    venue.set_asks("ALPHA_USDT", [("175.5", "10")])       # SL covers only 10
    venue.move_price("ALPHA_USDT", "175", rebook=False)
    venue.set_book("ALPHA_USDT", price="175", depth_vol="1000")
    [position] = venue.positions.values()
    assert position.hold_vol == D(40)

    # Same bar: the entry already consumed this bar's shared quota.
    clock["now"] = T0 + 25 + 60
    same_bar = await app.run_cycle()
    assert "v40l41:V40_LOGICAL_DELAYED_EXIT_PENDING_NO_QUOTA" in same_bar.events
    holds = []
    for i in range(1, 6):                                 # bar i, quota from bar i-1
        await add_bar(conn, "ALPHA_USDT", i - 1 if i > 1 else 0,
                      open_=175, high=176, low=174, close=175) if i > 1 else None
        if i == 1:
            await conn.execute("""INSERT INTO public.candles (symbol, interval,
                open_time, open, high, low, close, volume, amount)
                VALUES ('ALPHA_USDT','Min30',$1,100,176,99,175,1,40000)""", T)
        else:
            await conn.execute("UPDATE public.candles SET amount=40000 WHERE "
                               "symbol='ALPHA_USDT' AND open_time=$1",
                               T + timedelta(minutes=30 * (i - 1)))
        clock["now"] = T0 + 1800 * i + 25
        await app.run_cycle()
        state = await app.executor.load("v40l41")
        holds.append(venue.positions[position.position_id].hold_vol
                     if position.position_id in venue.positions else D(0))
        if state["state"] == "CLOSED":
            break
        repeat = await app.run_cycle()                    # same bar: no double spend
        assert "v40l41:V40_LOGICAL_DELAYED_EXIT_PENDING_NO_QUOTA" in repeat.events
    per_bar = (D(40000) * D("0.05") / D(175)).to_integral_value(rounding=ROUND_FLOOR)
    assert per_bar == 11
    assert holds == [D(29), D(18), D(7), D(0)]            # 11, 11, 11, then all 7
    exits = await _rows(conn, "SELECT bar_open_ts, filled_contracts FROM "
                              "public.t100_v40_child_orders WHERE purpose='EXIT' "
                              "ORDER BY bar_open_ts")
    assert [r["filled_contracts"] for r in exits] == [D(11), D(11), D(11), D(7)]
    assert len({r["bar_open_ts"] for r in exits}) == 4    # one bar each


async def _four_slots_under_adverse_move(build, conn, venue, clock, *, amount):
    app = await _open(build, conn, n=4)
    for symbol in SYMBOLS[:4]:
        await conn.execute("""INSERT INTO public.candles (symbol, interval, open_time,
            open, high, low, close, volume, amount)
            VALUES ($1,'Min30',$2,100,116,99,115,1,$3)""", symbol, T, amount)
        venue.move_price(symbol, "115")
    clock["now"] = T0 + 1800 + 25
    return app


@pytest.mark.asyncio
async def test_frozen_risk_trim_executes_with_exact_child_stop_coverage(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _four_slots_under_adverse_move(build, conn, venue, clock, amount=1_000_000)
    cash = venue.cash
    positions = sorted(venue.positions.values(), key=lambda p: p.position_id)
    equity = cash + sum((p.hold_avg_price - D(115)) * p.hold_vol for p in positions)
    gross = sum(p.hold_vol * D(115) for p in positions)
    expected = frozen_risk_trim_notional(equity=equity, gross=gross, cost_bps=D(100))
    assert expected > D(5750)                              # > one full position

    report = await app.run_cycle()
    assert D(report.trim_required_usdt) == expected
    events = " ".join(report.events)
    assert "v40l41:V40_LOGICAL_RISK_TRIM_CLOSED_SLOT_RELEASED" in events
    assert "v40l42:V40_LOGICAL_RISK_TRIM_EXECUTED" in events
    second = [p for p in venue.positions.values() if p.symbol == "BRAVO_USDT"][0]
    fraction = (expected - D(5750)) / D(5750)
    requested = D(50) * second.hold_avg_price * fraction * D(115) / second.hold_avg_price
    assert second.hold_vol == D(50) - (requested / D(115)).to_integral_value(ROUND_FLOOR)
    live = [s for s in venue.stops.values()
            if s["positionId"] == second.position_id and s["state"] == 1]
    assert sum(D(str(s["vol"])) for s in live) == second.hold_vol   # exact again
    assert report.slots_in_use == 3


@pytest.mark.asyncio
async def test_trim_escalates_when_merged_stop_cannot_be_resized(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    venue.stop_aggregation = "merge"                       # one stop per position
    app = await _four_slots_under_adverse_move(build, conn, venue, clock, amount=1_000_000)
    report = await app.run_cycle()
    assert report.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    assert "v40l42:V40_LOGICAL_TRIM_STOP_COVERAGE_NOT_RESTORABLE" in report.events
    bravo = [b for _, b in venue.posts if b.get("symbol") == "BRAVO_USDT" and b["side"] == 2]
    assert bravo == []                                     # nothing sent for it


@pytest.mark.asyncio
async def test_open_funding_total_mismatch_retries_without_new_exposure(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    app = await _open(build, conn)
    await add_stage2(conn, 42, "BRAVO_USDT")
    venue.settle_funding("ALPHA_USDT", "0.0001")
    original_page = app.accounting.probe.raw_funding_page
    async def scoped_without_id(*args, **kwargs):
        raw = await original_page(*args, **kwargs)
        return dict(raw, resultList=[
            {k: v for k, v in row.items() if k != "positionId"}
            for row in raw["resultList"]
        ])
    monkeypatch.setattr(app.accounting.probe, "raw_funding_page", scoped_without_id)
    position = next(p for p in venue.positions.values() if p.symbol == "ALPHA_USDT")
    actual = position.funding
    position.funding = actual + D("0.01")
    posts = len(venue.posts)
    stops = [dict(s) for s in venue.stops.values() if s["state"] == 1]
    first = await app.run_cycle()
    assert first.status == "V40_APP_OPEN_FUNDING_RECONCILIATION_PENDING", first.events
    assert first.ordinary and first.account_identity_verified
    assert first.entry_permit_result == "NOT_REQUESTED"
    assert first.funding_pending["v40l41"]["symbol"] == "ALPHA_USDT"
    assert D(first.funding_pending["v40l41"]["records_total_usdt"]) == actual
    assert D(first.funding_pending["v40l41"]["venue_hold_fee_usdt"]) == actual + D("0.01")
    assert "v40l41" not in first.funding_by_logical
    assert not await _rows(conn, "SELECT * FROM public.t100_v40_funding_settlements")
    second = await app.run_cycle()
    assert second.status == first.status
    assert len(venue.posts) == posts
    assert [s for s in venue.stops.values() if s["state"] == 1] == stops
    assert sum(kind == "funding_accounting_mismatch" for kind, _ in notices) == 1
    position.funding = actual
    recovered = await app.run_cycle()
    assert recovered.status == "V40_APP_ENTRY_OPENED", recovered.events
    assert not recovered.funding_pending
    assert D(recovered.funding_by_logical["v40l41"]) == actual
    assert len(await _rows(conn, "SELECT * FROM public.t100_v40_funding_settlements")) == 1
    assert sum(kind == "funding_accounting_recovered" for kind, _ in notices) == 1
