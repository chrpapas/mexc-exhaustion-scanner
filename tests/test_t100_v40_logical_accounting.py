"""Exact closed-position accounting evidence across MEXC response shapes."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from app.t100_v40_logical_accounting import (
    V40LogicalAccounting, V40LogicalAccountingHalted, validate_closed_position_record,
)


class History:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def raw_history_positions_page(self, symbol, *, page, size):
        self.calls.append((symbol, page, size))
        if not self.responses:
            return []
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def accounting(history):
    return V40LogicalAccounting(executor=SimpleNamespace(probe=history))


LOGICAL = {"symbol": "ALPHA_USDT", "position_id": "9001"}
CLOSED = {
    "positionId": 9001, "symbol": "ALPHA_USDT", "positionType": 2,
    "state": 3, "holdVol": 0, "closeVol": 10, "closeAvgPrice": "1.9",
    "realised": "2", "totalFee": "0.1", "holdFee": "0", "updateTime": 123,
}


def test_bare_array_exact_closed_row_is_positive_evidence_twice():
    history = History([[CLOSED], [CLOSED]])
    row = asyncio.run(accounting(history)._closed_record(LOGICAL))
    assert row == CLOSED
    assert [call[1] for call in history.calls] == [1, 1]


def test_paginated_exact_closed_row_still_requires_equal_reads():
    page = {
        "pageSize": 100, "currentPage": 1, "totalPage": 1,
        "totalCount": 1, "resultList": [CLOSED],
    }
    history = History([page, page])
    assert asyncio.run(accounting(history)._closed_record(LOGICAL)) == CLOSED


def test_bare_array_absence_is_not_accepted_as_closed_position():
    history = History([[CLOSED | {"positionId": 9002}]])
    with pytest.raises(
        V40LogicalAccountingHalted, match="V40_CLOSED_POSITION_RECORD_NOT_FOUND",
    ):
        asyncio.run(accounting(history)._closed_record(LOGICAL))


def test_closed_record_must_be_stable_across_two_reads():
    history = History([[CLOSED], [CLOSED | {"totalFee": "0.2"}]])
    with pytest.raises(
        V40LogicalAccountingHalted, match="V40_CLOSED_POSITION_RECORD_UNSTABLE",
    ):
        asyncio.run(accounting(history)._closed_record(LOGICAL))


def test_valid_terminal_record_has_exact_identity_and_quantity():
    validate_closed_position_record(LOGICAL | {"filled_contracts": "10"}, CLOSED)


@pytest.mark.parametrize("change", [
    {"positionId": 9002}, {"symbol": "BRAVO_USDT"}, {"positionType": 1},
    {"state": 1}, {"holdVol": "1"}, {"closeVol": "9"},
    {"closeAvgPrice": "0"}, {"closeAvgPrice": "NaN"}, {"updateTime": 0},
    {"holdFee": None}, {"realised": "Infinity"}, {"totalFee": None},
])
def test_terminal_economics_reject_invalid_closed_record(change):
    with pytest.raises(V40LogicalAccountingHalted, match="V40_CLOSED_POSITION_ECONOMICS_UNVERIFIED"):
        validate_closed_position_record(LOGICAL | {"filled_contracts": "10"}, CLOSED | change)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["valid", "duplicate", "wrong_volume", "missing",
                                    "wrong_position", "unknown_child", "order_drift"])
async def test_observe_exact_recorded_close_deals(scenario):
    from unittest.mock import AsyncMock

    logical = LOGICAL | {"logical_id": "v40l1", "state": "REVIEW",
                         "filled_contracts": "10"}
    order = {
        "orderId": "12345", "externalOid": "v40x1c1", "positionId": 9001,
        "symbol": "ALPHA_USDT", "side": 2, "state": 3, "dealVol": "10",
        "dealAvgPrice": "1.9", "feeCurrency": "USDT",
    }
    deal = {
        "id": "23456", "orderId": "12345", "symbol": "ALPHA_USDT",
        "side": 2, "vol": "10", "price": "1.9", "fee": "0.1",
        "feeCurrency": "USDT", "timestamp": 123, "category": 1,
    }
    child = {"purpose": "EXIT", "state": "RECONCILED",
             "filled_contracts": "10", "exchange_order_id": "12345",
             "external_oid": "v40x1c1"}
    deals = [deal]
    second = dict(order)
    if scenario == "duplicate":
        deals = [dict(deal, vol="5"), dict(deal, vol="5")]
    elif scenario == "wrong_volume":
        deals = [dict(deal, vol="9")]
    elif scenario == "missing":
        deals = []
    elif scenario == "wrong_position":
        order["positionId"] = second["positionId"] = 9002
    elif scenario == "unknown_child":
        child["state"] = "UNKNOWN"
    elif scenario == "order_drift":
        second["dealVol"] = "9"
    probe = SimpleNamespace(
        raw_order_by_id=AsyncMock(side_effect=[order, second]),
        raw_order_deal_details=AsyncMock(return_value=deals),
    )
    executor = SimpleNamespace(
        probe=probe, load=AsyncMock(return_value=logical | {"children": [child]}),
        _finished_stops=AsyncMock(return_value=[]), _execute=AsyncMock(),
    )
    verified_sets = []
    result = await V40LogicalAccounting(executor=executor).observe_recorded_close_fills(
        logical, CLOSED, verified_sets=verified_sets,
    )
    assert result["verified"] is (scenario == "valid")
    assert len(verified_sets) == (1 if scenario == "valid" else 0)
    if verified_sets:
        assert verified_sets[0].position_id == logical["position_id"]
        assert verified_sets[0].order_id == "12345"
    executor._execute.assert_not_awaited()
    if scenario == "valid":
        assert result["order_count"] == result["deal_count"] == 1


# MEXC's documented funding response is scoped by the signed position_id
# request and does not necessarily repeat positionId in each row.
FUNDING = {
    "id": 123, "symbol": "ALPHA_USDT", "positionType": 2,
    "positionValue": "5000", "funding": "0.5",
    "rate": "0.0001", "settleTime": 1798819200000,
}


def funding_page(rows, *, count=None, total_pages=None):
    n = len(rows) if count is None else count
    return {
        "pageSize": 100, "currentPage": 1,
        "totalCount": n, "totalPage": (n + 99) // 100 if total_pages is None else total_pages,
        "resultList": rows,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("include_position_id", [False, True])
async def test_position_scoped_funding_rows_without_repeated_position_id(include_position_id):
    from unittest.mock import AsyncMock
    row = FUNDING | ({"positionId": 9001} if include_position_id else {})
    probe = SimpleNamespace(raw_funding_page=AsyncMock(return_value=funding_page([row])))
    assert await accounting(probe).collect_funding("9001", "ALPHA_USDT") == [row]
    assert probe.raw_funding_page.await_count == 2
    for call in probe.raw_funding_page.await_args_list:
        assert call.args == ("9001",)
        assert call.kwargs == {"page": 1, "size": 100}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"positionId": 9002}, {"positionId": None}, {"symbol": "BRAVO_USDT"},
    {"positionType": 1}, {"positionType": None}, {"id": 0}, {"settleTime": 0},
])
async def test_scoped_funding_still_rejects_foreign_or_invalid_rows(change):
    from unittest.mock import AsyncMock
    probe = SimpleNamespace(raw_funding_page=AsyncMock(
        return_value=funding_page([FUNDING | change])))
    with pytest.raises(V40LogicalAccountingHalted,
                       match="V40_FUNDING_HISTORY_INCOMPLETE_OR_FOREIGN"):
        await accounting(probe).collect_funding("9001", "ALPHA_USDT")


@pytest.mark.asyncio
@pytest.mark.parametrize("rows,count", [([FUNDING], 2), ([FUNDING, FUNDING], 2)])
async def test_scoped_funding_rejects_missing_or_duplicate_rows(rows, count):
    from unittest.mock import AsyncMock
    probe = SimpleNamespace(raw_funding_page=AsyncMock(
        return_value=funding_page(rows, count=count)))
    with pytest.raises(V40LogicalAccountingHalted,
                       match="V40_FUNDING_HISTORY_INCOMPLETE_OR_FOREIGN"):
        await accounting(probe).collect_funding("9001", "ALPHA_USDT")


@pytest.mark.asyncio
async def test_scoped_funding_rejects_drift_between_two_passes():
    from unittest.mock import AsyncMock
    probe = SimpleNamespace(raw_funding_page=AsyncMock(side_effect=[
        funding_page([FUNDING]), funding_page([FUNDING | {"funding": "0.6"}])]))
    with pytest.raises(V40LogicalAccountingHalted,
                       match="V40_FUNDING_HISTORY_DRIFT_BETWEEN_PASSES"):
        await accounting(probe).collect_funding("9001", "ALPHA_USDT")


@pytest.mark.asyncio
@pytest.mark.parametrize("total_pages", [0, 1])
async def test_empty_funding_page_documented_variants(total_pages):
    from unittest.mock import AsyncMock
    probe = SimpleNamespace(raw_funding_page=AsyncMock(
        return_value=funding_page([], total_pages=total_pages)))
    assert await accounting(probe).collect_funding("9001", "ALPHA_USDT") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change,expected", [
    ({}, None),
    ({"holdFee": "0.4"}, "V40_FUNDING_TOTAL_DIFFERS_FROM_VENUE"),
    ({"positionId": 9002}, "V40_FUNDING_SCOPED_POSITION_UNVERIFIED"),
    ({"symbol": "BRAVO_USDT"}, "V40_FUNDING_SCOPED_POSITION_UNVERIFIED"),
    ({"positionType": 1}, "V40_FUNDING_SCOPED_POSITION_UNVERIFIED"),
    ({"holdVol": 0}, "V40_FUNDING_SCOPED_POSITION_UNVERIFIED"),
])
async def test_idless_funding_requires_exact_open_position_and_matching_holdfee(change, expected):
    from unittest.mock import AsyncMock
    row = {"positionId": 9001, "symbol": "ALPHA_USDT", "positionType": 2,
           "holdVol": 10, "holdFee": "0.5"} | change
    probe = SimpleNamespace(raw_open_positions=AsyncMock(return_value=[row]))
    if expected is None:
        await accounting(probe)._verify_scoped_open_funding_total(LOGICAL, [FUNDING])
    else:
        with pytest.raises(V40LogicalAccountingHalted, match=expected):
            await accounting(probe)._verify_scoped_open_funding_total(LOGICAL, [FUNDING])
    probe.raw_open_positions.assert_awaited_once_with("ALPHA_USDT")


@pytest.mark.asyncio
async def test_idless_funding_is_not_persisted_if_open_holdfee_conflicts():
    from unittest.mock import AsyncMock, MagicMock
    row = {"positionId": 9001, "symbol": "ALPHA_USDT", "positionType": 2,
           "holdVol": 10, "holdFee": "0.4"}
    probe = SimpleNamespace(
        raw_funding_page=AsyncMock(return_value=funding_page([FUNDING])),
        raw_open_positions=AsyncMock(return_value=[row]),
    )
    pool = MagicMock()
    instance = V40LogicalAccounting(executor=SimpleNamespace(probe=probe, pool=pool))
    with pytest.raises(V40LogicalAccountingHalted, match="V40_FUNDING_TOTAL_DIFFERS_FROM_VENUE"):
        await instance.sync_funding(LOGICAL)
    pool.acquire.assert_not_called()


@pytest.mark.parametrize("cashflow,hold_fee,expected", [
    ("-0.75086361468", "-0.7508", True),
    ("0.75086361468", "0.7508", True),
    ("-0.75086361468", "-0.7509", False),
    ("-0.75086361468", "0.7508", False),
    ("-0.75086361468", "-0.7507", False),
    ("-0.75086361468", "-0.75081", False),
    ("-0.75086361468", "-0.75086361468", True),
    ("0.00006361468", "0", True),
])
def test_holdfee_precision_observed_in_production(cashflow, hold_fee, expected):
    from decimal import Decimal as D
    from app.t100_v40_logical_accounting import funding_total_matches
    rows = [{"positionValue": "1", "rate": cashflow, "funding": cashflow}]
    assert funding_total_matches(rows, D(cashflow), D(hold_fee)) is expected


def test_holdfee_precision_requires_independent_funding_formula():
    from decimal import Decimal as D
    from app.t100_v40_logical_accounting import funding_total_matches
    rows = [{"positionValue": "1", "rate": "0.75086361468",
             "funding": "-0.75086361468"}]
    assert not funding_total_matches(rows, D("-0.75086361468"), D("-0.7508"))


@pytest.mark.asyncio
async def test_live_red_precision_allows_scoped_open_funding_verification():
    from unittest.mock import AsyncMock
    row = {"positionId": 9001, "symbol": "ALPHA_USDT", "positionType": 2,
           "holdVol": 10, "holdFee": "-0.7508"}
    funding = dict(FUNDING, positionValue="100", rate="-0.0075086361468",
                   funding="-0.75086361468")
    probe = SimpleNamespace(raw_open_positions=AsyncMock(return_value=[row]))
    await accounting(probe)._verify_scoped_open_funding_total(LOGICAL, [funding])
