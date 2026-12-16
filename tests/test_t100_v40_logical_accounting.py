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
