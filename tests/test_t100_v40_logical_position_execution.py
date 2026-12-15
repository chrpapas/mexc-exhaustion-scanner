"""Logical positions over child orders: real PostgreSQL + isolated HTTP venue.

CI-only (real-PG loopback guard). The schema comes from the production
migration runner (including 048) and the executor writes as the separated
runtime role. Exchange I/O goes through the application's real MexcTradeClient
signing into the in-memory venue. Release statuses are monkeypatched INSIDE
the test process only so the real ``require_certified_transport_permit`` code
accepts a typed permit; the repository constants stay uncertified (see the
first test). Simulated venue behaviour is NOT evidence of real MEXC behaviour:
the stop-aggregation modes model the candidates the application must survive.
"""
from __future__ import annotations

from decimal import Decimal as D

import httpx
import pytest
import pytest_asyncio

from app import t100_live_authorization as authorization
from app import t100_live_guards
from app.mexc_trade import MexcTradeClient
from app.t100_v40_logical_position_executor import (
    V40LogicalPositionExecutor,
    V40LogicalPositionExecutorHalted,
)
from app.t100_v40_unreleased_exit_policy import V40CompletedBar
from tests.v40_app_postgres import provision_full_schema, reset_public_schema, role_pool
from tests.v40_isolated_venue import Contract, IsolatedMexcVenue

KEY, SECRET = "mx0isolatedkey01", "isolated-secret-0123456789"
T0 = 1_800_000_000                      # aligned Min30 open (seconds)
TICK = D("0.01")


def permit(signal_id, symbol, leverage=3):
    return authorization.LiveMutationPermit(
        max_position_notional_usdt=D("5000"), max_total_notional_usdt=D("20000"),
        max_daily_loss_usdt=D("5000"), leverage=leverage,
        scope=authorization.V40_PORTFOLIO_SCOPE, signal_id=signal_id,
        symbol=symbol, _sentinel=authorization._PERMIT_SENTINEL,
    )


def certify_in_test_only(monkeypatch):
    monkeypatch.setattr(t100_live_guards, "LIVE_ADAPTER_STATUS", "CERTIFIED")
    monkeypatch.setattr(t100_live_guards, "LIVE_NATIVE_STOP_AMENDMENT_STATUS", "CERTIFIED")
    monkeypatch.setattr(authorization, "V40_PORTFOLIO_RELEASE_STATUS", "CERTIFIED_LIVE")


@pytest_asyncio.fixture
async def app():
    await provision_full_schema()
    pool = await role_pool("t100_live_executor_runtime", readonly=False, size=3)
    venue = IsolatedMexcVenue(api_key=KEY, api_secret=SECRET, cash="100000")
    for symbol in ("ALPHA_USDT", "BRAVO_USDT"):
        venue.list_contract(
            Contract(symbol, contract_size=D("1"), max_vol=D("5"), price_unit=TICK),
            price="100", depth_vol="1000",
        )
    client = MexcTradeClient("https://api.mexc.com", api_key=KEY, api_secret=SECRET)
    client.client = venue.client(timeout=httpx.Timeout(5.0))
    executor = V40LogicalPositionExecutor(
        pool=pool, client=client, clock_ms=lambda: T0 * 1000,
    )
    try:
        yield venue, executor, pool
    finally:
        await pool.close()
        await reset_public_schema()


async def open_alpha(executor, signal_id=42, symbol="ALPHA_USDT", total="12"):
    return await executor.open_logical_position(
        permit(signal_id, symbol), signal_id=signal_id, symbol=symbol,
        total_contracts=D(total), reference_price=D("100"), stop_price=D("175"),
        min_vol=D("1"), max_vol=D("5"), vol_unit=D("1"), price_tick=TICK,
        leverage=3,
    )


def bar(i, *, open_, high, low, close):
    return V40CompletedBar(T0 + 1800 * i, D(open_), D(high), D(low), D(close))


def stops_of(venue, symbol="ALPHA_USDT"):
    return [s for s in venue.stops.values() if s["symbol"] == symbol and s["state"] == 1]


@pytest.mark.asyncio
async def test_uncertified_repository_gates_block_every_post(app):
    venue, executor, pool = app
    assert t100_live_guards.LIVE_ADAPTER_STATUS == "NOT_IMPLEMENTED"
    with pytest.raises(V40LogicalPositionExecutorHalted, match="PERMIT_NOT_CERTIFIED"):
        await open_alpha(executor)
    assert venue.posts == []
    assert await executor.open_slots_in_use() == 0


@pytest.mark.asyncio
async def test_children_form_one_logical_position_with_aggregate_coverage(app, monkeypatch):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    out = await open_alpha(executor)
    assert out.status == "V40_LOGICAL_POSITION_OPEN_PROTECTED"
    assert out.children_posted == 3                       # ceil(12 / maxVol 5)
    assert [D(str(b["vol"])) for _, b in venue.posts] == [D(4), D(4), D(4)]
    [position] = venue.positions.values()
    assert position.hold_vol == D(12)                     # quantity conserved
    stops = stops_of(venue)
    assert len(stops) == 3 and {D(str(s["stopLossPrice"])) for s in stops} == {D(175)}
    assert sum(D(str(s["vol"])) for s in stops) == D(12)
    assert await executor.open_slots_in_use() == 1        # children: one slot
    with pytest.raises(V40LogicalPositionExecutorHalted, match="SYMBOL_OPEN"):
        await open_alpha(executor, signal_id=43)          # same symbol again
    second = await open_alpha(executor, signal_id=44, symbol="BRAVO_USDT", total="3")
    assert second.children_posted == 1 and await executor.open_slots_in_use() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,status", [
    ("merge", "V40_LOGICAL_POSITION_OPEN_PROTECTED"),
    ("replace", "V40_LOGICAL_POSITION_UNDER_PROTECTED"),
])
async def test_exchange_stop_aggregation_is_assessed_not_assumed(app, monkeypatch, mode, status):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    venue.stop_aggregation = mode
    out = await open_alpha(executor)
    assert out.status == status
    if mode == "merge":                    # venue folded children into one stop
        [stop] = stops_of(venue)
        assert D(str(stop["vol"])) == D(12)
    else:                                  # earlier child stops were cancelled
        assert out.state == "REVIEW"
        assert sum(D(str(s["vol"])) for s in stops_of(venue)) == D(4)


@pytest.mark.asyncio
async def test_partial_fill_ends_entry_and_coverage_matches_the_fill(app, monkeypatch):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    venue.thin_bids("ALPHA_USDT", "7")
    out = await open_alpha(executor)
    assert out.status == "V40_LOGICAL_POSITION_OPEN_PROTECTED"
    assert out.children_posted == 2 and out.filled_contracts == D(7)   # 4 + 3, stop
    state = await executor.load("v40l42")
    assert [c["filled_contracts"] for c in state["children"]] == [D(4), D(3)]
    assert sum(D(str(s["vol"])) for s in stops_of(venue)) == D(7)


@pytest.mark.asyncio
async def test_ambiguous_child_outcomes_reconcile_by_oid_and_never_resend(app, monkeypatch):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    venue.inject("/order/create", "timeout_after")       # child 1 executed
    out = await open_alpha(executor)
    assert out.status == "V40_LOGICAL_POSITION_OPEN_PROTECTED"
    assert len(venue.posts) == 3

    venue.inject("/order/create", "timeout_before")      # child 1 never executed
    lost = await open_alpha(executor, signal_id=45, symbol="BRAVO_USDT", total="3")
    assert lost.status == "V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY"
    assert lost.state == "REVIEW"
    bravo = [b for p, b in venue.posts if b["symbol"] == "BRAVO_USDT"]
    assert bravo == []                    # the lost POST never reached the venue
    state = await executor.load("v40l45")
    assert [c["state"] for c in state["children"]] == ["UNKNOWN"]


@pytest.mark.asyncio
async def test_one_trailing_state_amends_every_child_stop_then_slot_frees(app, monkeypatch):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    await open_alpha(executor)
    entry = (await executor.load("v40l42"))["entry_price"]
    venue.move_price("ALPHA_USDT", "85.1")
    trail = await executor.process_completed_bar(
        permit(42, "ALPHA_USDT"), "v40l42",
        bar(0, open_="99", high="100", low="85", close="85.1"),
        price_tick=TICK, now_ts=T0 + 1810,
    )
    assert trail.status == "V40_LOGICAL_TRAILING_STATE_ADVANCED"
    state = await executor.load("v40l42")
    assert state["trail_armed"] is True
    assert state["best_profit_pct"] == (entry - D(85)) / entry * D(100)
    new_stop = trail.native_stop_price
    assert new_stop < D(175)
    stops = stops_of(venue)
    assert len(stops) == 3 and {D(str(s["stopLossPrice"])) for s in stops} == {new_stop}

    venue.move_price("ALPHA_USDT", str(new_stop + TICK))  # all child stops fire
    closed = await executor.process_completed_bar(
        permit(42, "ALPHA_USDT"), "v40l42",
        bar(1, open_="85.1", high=str(new_stop + 1), low="85.1",
            close=str(new_stop + 1)),
        price_tick=TICK, now_ts=T0 + 3610,
    )
    assert closed.status == "V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED"
    assert await executor.open_slots_in_use() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [None, "2"])
async def test_partial_stop_cover_leaves_residual_closed_by_delayed_exits(app, monkeypatch, cap):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    await open_alpha(executor)
    venue.set_asks("ALPHA_USDT", [("175.5", "5")])       # thin book over the stop
    venue.move_price("ALPHA_USDT", "175", rebook=False)
    [position] = venue.positions.values()
    assert position.hold_vol == D(7)                     # 12 - 5 covered
    venue.set_book("ALPHA_USDT", price="175", depth_vol="1000")
    first = await executor.reconcile(
        permit(42, "ALPHA_USDT"), "v40l42", reference_price=D("175"),
        max_close_contracts=D(cap) if cap else None,
    )
    if cap is None:
        assert first.status == "V40_LOGICAL_RESIDUAL_COVERED_SLOT_RELEASED"
    else:                                                # quota-capped bar
        assert first.status == "V40_LOGICAL_RESIDUAL_PARTIALLY_COVERED_DELAYED"
        assert first.hold_contracts == D(5)
        second = await executor.reconcile(
            permit(42, "ALPHA_USDT"), "v40l42", reference_price=D("175"),
        )
        assert second.status == "V40_LOGICAL_RESIDUAL_COVERED_SLOT_RELEASED"
    state = await executor.load("v40l42")
    exits = [c for c in state["children"] if c["purpose"] == "EXIT"]
    assert sum(c["filled_contracts"] for c in exits) == D(7)
    assert state["state"] == "CLOSED" and venue.positions == {}


@pytest.mark.asyncio
async def test_trigger_closing_whole_position_invalidates_sibling_stops(app, monkeypatch):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    venue.stop_trigger_scope = "position"
    await open_alpha(executor)
    venue.move_price("ALPHA_USDT", "176")
    assert venue.positions == {} and stops_of(venue) == []
    out = await executor.reconcile(permit(42, "ALPHA_USDT"), "v40l42")
    assert out.status == "V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED"


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["short_volume", "divergent_price"])
async def test_inconsistent_stop_quantities_or_prices_fail_closed(app, monkeypatch, tamper):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    await open_alpha(executor)
    stop = stops_of(venue)[0]
    if tamper == "short_volume":
        stop["vol"] = 2
    else:
        stop["stopLossPrice"] = 180
    posts = len(venue.posts)
    out = await executor.process_completed_bar(
        permit(42, "ALPHA_USDT"), "v40l42",
        bar(0, open_="99", high="100", low="97", close="98"),
        price_tick=TICK, now_ts=T0 + 1810,
    )
    assert out.state == "REVIEW"
    assert out.status in (
        "V40_LOGICAL_POSITION_UNDER_PROTECTED", "V40_LOGICAL_POSITION_STOP_PRICE_DIVERGENT",
    )
    assert len(venue.posts) == posts                     # nothing traded around it


@pytest.mark.asyncio
async def test_restart_recovers_entering_and_open_positions(app, monkeypatch):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    await open_alpha(executor)                           # OPEN after restart
    # A crash after child 1 of BRAVO was POSTed, before its outcome was saved.
    executor_b = V40LogicalPositionExecutor(
        pool=pool, client=executor.client, clock_ms=lambda: T0 * 1000,
    )
    await executor_b._execute(
        "INSERT INTO public.t100_v40_logical_positions (logical_id, signal_id, "
        "symbol, planned_contracts, child_count, native_stop_price, state) "
        "VALUES ('v40l46',46,'BRAVO_USDT',8,2,175,'ENTERING')",
    )
    await executor_b._execute(
        "INSERT INTO public.t100_v40_child_orders (external_oid, logical_id, purpose, "
        "child_index, planned_contracts, state) "
        "VALUES ('v40e46c1','v40l46','ENTRY',1,4,'SUBMITTING')",
    )
    await executor.client._private_post("/api/v1/private/order/create", {
        "symbol": "BRAVO_USDT", "price": "100", "vol": "4", "leverage": 3,
        "side": 3, "type": 5, "openType": 2, "positionMode": 1,
        "externalOid": "v40e46c1", "stopLossPrice": "175", "lossTrend": 1,
    })
    posts = len(venue.posts)
    restarted = V40LogicalPositionExecutor(
        pool=pool, client=executor.client, clock_ms=lambda: T0 * 1000,
    )
    outcomes = {o.logical_id: o for o in await restarted.recover(permit(46, "BRAVO_USDT"))}
    assert outcomes["v40l42"].status == "V40_LOGICAL_POSITION_PROTECTED"
    assert outcomes["v40l46"].status == "V40_LOGICAL_POSITION_OPEN_PROTECTED"
    assert outcomes["v40l46"].filled_contracts == D(4)   # unsent child 2 never sent
    assert len(venue.posts) == posts
    assert await restarted.open_slots_in_use() == 2


@pytest.mark.asyncio
async def test_funding_settlement_is_attributed_to_the_logical_position(app, monkeypatch):
    venue, executor, pool = app
    certify_in_test_only(monkeypatch)
    await open_alpha(executor)
    state = await executor.load("v40l42")
    venue.settle_funding("ALPHA_USDT", "0.0001")
    page = await executor.probe.raw_funding_page(state["position_id"], page=1, size=20)
    assert [D(str(r["funding"])) for r in page["resultList"]] == [D("0.12")]
    assert state["filled_contracts"] == D(12)
