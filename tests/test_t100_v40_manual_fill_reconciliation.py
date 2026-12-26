"""No real exchange, database or credentials."""
from decimal import Decimal as D
from unittest.mock import AsyncMock
from types import SimpleNamespace
import pytest

from app.t100_live_fill_ledger import build_verified_order_fill_set
from app.t100_v40_manual_fill_reconciliation import (
    ManualEvidenceError, assess_position_fills, observe_position_fills,
)

def order(oid="100", side=3, qty=5, avg=100):
    return dict(orderId=oid, positionId="10", symbol="ALPHA_USDT", side=side,
                state=3, dealVol=qty, dealAvgPrice=avg, feeCurrency="USDT")

def deal(oid="100", tid="1", side=3, qty=5, avg=100, ts=1000):
    return dict(id=tid, orderId=oid, symbol="ALPHA_USDT", side=side,
                vol=qty, price=avg, fee=0.1, feeCurrency="USDT", timestamp=ts, category=1)

def fills(oid="100", tid="1", side=3, qty=5, avg=100, ts=1000):
    return build_verified_order_fill_set(order_id=oid, order=order(oid,side,qty,avg),
                                         fills=[deal(oid,tid,side,qty,avg,ts)])

def position(hold=5):
    return dict(positionId="10", symbol="ALPHA_USDT", positionType=2,
                state=1, openType=2, leverage=3, holdVol=hold, holdAvgPrice=100)

def stops(hold=5):
    return [dict(id="55", positionId="10", symbol="ALPHA_USDT", state=1,
                 vol=hold, stopLossPrice=175, takeProfitPrice=0)]

def assess(**changes):
    args=dict(signal_id=41, position_id="10", symbol="ALPHA_USDT",
              position=position(), stops=stops(), fill_sets=(fills(),),
              known_order_ids=frozenset(), planned_contracts=D(5), expected_stop=D(175),
              expected_leverage=3, price_tick=D(".01"),
              earliest_fill_ms=1000, latest_fill_ms=2000)
    return assess_position_fills(**(args | changes))

def test_manual_entry_and_partial_full_close_conservation():
    entry=assess()
    assert entry.kind == "OPEN_POSITION_OBSERVED"
    assert entry.hold_contracts == 5 and entry.unknown_order_ids == ("100",)
    partial=assess(position=position(3), stops=stops(3),
                   fill_sets=(fills(),fills("101","2",2,2,90,1200)),
                   known_order_ids=frozenset({"100"}))
    assert partial.kind == "PARTIAL_CLOSE_OBSERVED" and partial.hold_contracts == 3
    assert partial.unknown_order_ids == ("101",)
    closed=assess(position=None, stops=[],
                  fill_sets=(fills(),fills("101","2",2,5,90,1200)),
                  known_order_ids=frozenset({"100"}))
    assert closed.kind == "FULL_CLOSE_OBSERVED" and closed.hold_contracts == 0
    assert not entry.live_authorization and not closed.live_authorization

@pytest.mark.parametrize("changes", [
    {"planned_contracts":D(4)}, {"position":position(4)}, {"stops":stops(4)},
    {"known_order_ids":frozenset({"999"})},
    {"known_order_ids":frozenset({"100"})},
    {"earliest_fill_ms":1001},
    {"position":dict(position(),leverage=2)},
    {"position":dict(position(),openType=1)},
    {"fill_sets":(fills(),fills())},
    {"fill_sets":(fills(),fills("101","1",2,1,90,1200))},
    {"position":None}, {"stops":[]},
])
def test_ambiguous_or_inconsistent_evidence_rejected(changes):
    with pytest.raises(ManualEvidenceError):
        assess(**changes)

def probe(history=None, *, positions=None):
    if history is None:
        history=dict(pageSize=100,totalCount=1,totalPage=1,currentPage=1,resultList=[order()])
    return SimpleNamespace(
        raw_open_positions=AsyncMock(return_value=[position()] if positions is None else positions),
        raw_open_stops=AsyncMock(return_value=stops()),
        raw_open_order_counts=AsyncMock(return_value=dict(limitOrderCount=0,planOrderCount=0,
                                                          trackOrderCount=0,stopOrderCount=1,sumCount=1)),
        raw_scoped_history_orders_page=AsyncMock(return_value=history),
        raw_order_by_id=AsyncMock(return_value=order()),
        raw_order_deal_details=AsyncMock(return_value=[deal()]),
    )

async def observe(p):
    return await observe_position_fills(p,position_id="10",symbol="ALPHA_USDT",signal_id=41,
                                       known_order_ids=frozenset(),planned_contracts=D(5),
                                       expected_stop=D(175),expected_leverage=3,price_tick=D(".01"),
                                       earliest_fill_ms=1000,latest_fill_ms=2000)

@pytest.mark.asyncio
async def test_stable_signed_read_contract():
    p=probe()
    e=await observe(p)
    assert e.digest == assess().digest
    assert p.raw_order_by_id.await_count == 2
    assert p.raw_scoped_history_orders_page.await_count == 2
    for call in p.raw_scoped_history_orders_page.await_args_list:
        assert call.kwargs == dict(symbol="ALPHA_USDT",start_ms=1000,end_ms=2000,page=1,size=100)

@pytest.mark.asyncio
async def test_bare_history_array_is_positive_order_evidence():
    # Verified exchange evidence (PR #194): the dedicated T100 MEXC subaccount
    # returns a bare array without pagination metadata. A short bare page is
    # exhausted and its orders are positive evidence; absence is never inferred.
    p = probe()
    p.raw_scoped_history_orders_page = AsyncMock(return_value=[order()])
    e = await observe(p)
    assert e.kind == "OPEN_POSITION_OBSERVED"
    assert e.unknown_order_ids == ("100",)
    assert p.raw_scoped_history_orders_page.await_count == 2  # stable double-read kept


@pytest.mark.asyncio
async def test_empty_bare_history_array_fails_closed_without_fills():
    p = probe()
    p.raw_scoped_history_orders_page = AsyncMock(return_value=[])
    with pytest.raises(ManualEvidenceError, match="FILL_HISTORY_EMPTY"):
        await observe(p)


@pytest.mark.asyncio
async def test_malformed_bare_history_array_rejected():
    p = probe()
    p.raw_scoped_history_orders_page = AsyncMock(return_value=[order(), "not-a-dict"])
    with pytest.raises(ManualEvidenceError, match="ROW_INVALID"):
        await observe(p)


@pytest.mark.asyncio
async def test_full_bare_page_requests_next_page():
    from app.t100_v40_manual_fill_reconciliation import _PAGE_SIZE, _census

    seen = []
    async def page(symbol, start_ms, end_ms, page, size):
        seen.append(page)
        if page == 1:
            return [order(str(1000 + i)) for i in range(_PAGE_SIZE)]
        return []

    rows = await _census(SimpleNamespace(raw_scoped_history_orders_page=page),
                         symbol="ALPHA_USDT", start_ms=1000, end_ms=2000)
    assert seen == [1, 2]              # a full bare page cannot prove exhaustion
    assert len(rows) == _PAGE_SIZE

@pytest.mark.asyncio
async def test_changed_inventory_and_pending_order_block():
    p=probe()
    p.raw_open_positions.side_effect=[[position()],[position(4)]]
    with pytest.raises(ManualEvidenceError,match="WITNESS_CHANGED"):
        await observe(p)
    p=probe()
    p.raw_open_order_counts.return_value=dict(limitOrderCount=1,planOrderCount=0,
                                              trackOrderCount=0,stopOrderCount=1,sumCount=2)
    with pytest.raises(ManualEvidenceError,match="PENDING_ORDER"):
        await observe(p)

@pytest.mark.asyncio
async def test_history_request_scope_is_explicit_and_get_only():
    from app.t100_live_readonly_probe import ReadOnlyMexcProbe
    client=SimpleNamespace(_private_get=AsyncMock(return_value=[]))
    probe=ReadOnlyMexcProbe(client)
    await probe.raw_scoped_history_orders_page(symbol="ALPHA_USDT",start_ms=1000,end_ms=2000,page=1,size=100)
    client._private_get.assert_awaited_once_with("/api/v1/private/order/list/history_orders",
        {"symbol":"ALPHA_USDT","states":"1,2,3,4,5","start_time":1000,"end_time":2000,"page_num":1,"page_size":100})
