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
