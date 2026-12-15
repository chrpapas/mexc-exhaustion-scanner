"""Offline EUL789 forensic classifier and collector regressions.

Every venue response is mocked. No credentials, network, SQL writes,
production database or exchange mutation is used.
"""
from __future__ import annotations

import asyncio

import pytest

from app.t100_v40_eul789_forensic_readonly import (
    INSUFFICIENT_EVIDENCE,
    OID,
    PROVEN_COMPLETED_TRADE,
    PROVEN_NONTRADE,
    SYMBOL,
    ExactOrderObservation,
    ForensicHalted,
    _classify,
    _collect_pass,
)


def order(
    order_id: int,
    *,
    side: int = 3,
    state: int = 3,
    deal_vol: str = "10",
    position_id: int | None = 9001,
    external_oid: str | None = None,
) -> dict:
    row = {
        "orderId": order_id,
        "symbol": SYMBOL,
        "side": side,
        "state": state,
        "dealVol": deal_vol,
        "vol": deal_vol,
        "price": "2.0",
    }
    if position_id is not None:
        row["positionId"] = position_id
    if external_oid is not None:
        row["externalOid"] = external_oid
    return row


def deal(order_id: int, trade_id: int, vol: str, price: str = "2.0") -> dict:
    return {
        "id": trade_id, "orderId": str(order_id), "symbol": SYMBOL,
        "side": 3, "vol": vol, "price": price, "fee": "0.01",
        "feeCurrency": "USDT", "category": 1,
    }


def history(rows: list[dict]) -> dict:
    return {
        "pageSize": 100,
        "totalCount": len(rows),
        "totalPage": (len(rows) + 99) // 100,
        "currentPage": 1,
        "resultList": rows,
    }


def positions(rows: list[dict]) -> dict:
    return {
        "pageSize": 100,
        "totalCount": len(rows),
        "totalPage": (len(rows) + 99) // 100,
        "currentPage": 1,
        "resultList": rows,
    }


def closed_position(contracts: str = "10") -> dict:
    return {
        "positionId": 9001,
        "symbol": SYMBOL,
        "positionType": 2,
        "state": 3,
        "holdVol": "0",
        "closeVol": contracts,
        "openAvgPrice": "2.0",
        "closeAvgPrice": "1.9",
    }


class Reader:
    def __init__(
        self,
        *,
        exact: ExactOrderObservation,
        orders: list[dict] | None = None,
        deals: dict[int, list[dict]] | None = None,
        position_rows: list[dict] | None = None,
        stop_pages: list[list[dict]] | None = None,
        open_positions: list[dict] | None = None,
        open_stops: list[dict] | None = None,
        counts: dict | None = None,
        mode: int = 1,
    ) -> None:
        self.exact = exact
        self.orders = orders or []
        self.deals = deals or {}
        self.position_rows = position_rows or []
        self.stop_pages = stop_pages or [[]]
        self.open_position_rows = open_positions or []
        self.open_stop_rows = open_stops or []
        self.counts = counts or {
            "sumCount": 0, "limitOrderCount": 0, "planOrderCount": 0,
            "trackOrderCount": 0, "stopOrderCount": 0,
        }
        self.mode = mode

    async def exact_order(self, symbol: str, external_oid: str):
        assert symbol == SYMBOL and external_oid == OID
        return self.exact

    async def order_history_page(self, symbol: str, *, page: int, size: int):
        assert symbol == SYMBOL and page == 1 and size == 100
        return history(self.orders)

    async def order_deals(self, order_id: str):
        return self.deals.get(int(order_id), [])

    async def history_positions_page(self, symbol: str, *, page: int, size: int):
        assert symbol == SYMBOL and page == 1 and size == 100
        return positions(self.position_rows)

    async def finished_stops_page(self, *, page: int, size: int):
        assert size == 100
        if page > len(self.stop_pages):
            return []
        return self.stop_pages[page - 1]

    async def open_positions(self):
        return self.open_position_rows

    async def open_stops(self):
        return self.open_stop_rows

    async def open_order_counts(self):
        return self.counts

    async def position_mode(self):
        return self.mode


SQL = {
    "status": "OK",
    "retirements": [],
    "topology_verified": True,
    "counts": {
        "checkpoints": 0, "revisions": 0, "fill_sets": 0, "fills": 0,
        "stop_amendments": 0, "final_accounting": 0,
        "legacy_parent_total": 0, "legacy_child_total": 0,
    },
}


def run(reader: Reader) -> tuple[list[dict], str, str, dict]:
    passes = [
        asyncio.run(_collect_pass(reader)),
        asyncio.run(_collect_pass(reader)),
    ]
    stable = passes[0]["digest"] == passes[1]["digest"]
    classification, reason, details = asyncio.run(
        _classify(SQL, passes, stable)
    )
    return passes, classification, reason, details


def test_exact_absence_and_empty_history_prove_nontrade():
    passes, classification, reason, details = run(Reader(
        exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"),
    ))
    assert classification == PROVEN_NONTRADE
    assert reason == "EXACT_ORIGIN_ABSENT_AND_HISTORY_EMPTY"
    assert details["order_history_rows"] == 0
    assert details["position_history_rows"] == 0
    assert all(item["account_flat"] for item in passes)


def test_not_found_with_history_order_is_insufficient():
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"),
        orders=[order(5001, external_oid=OID)],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "EXACT_LOOKUP_AND_HISTORY_DISAGREE"


def test_not_found_with_position_history_is_insufficient():
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"),
        position_rows=[closed_position()],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "POSITION_HISTORY_WITHOUT_EXACT_ORDER"


def test_open_inventory_blocks_nontrade():
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"),
        open_positions=[{"positionId": 9001, "symbol": SYMBOL}],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "ACCOUNT_NOT_FLAT_OR_HEDGE_MODE_UNVERIFIED"


def test_non_hedge_mode_blocks_nontrade():
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"), mode=2,
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "ACCOUNT_NOT_FLAT_OR_HEDGE_MODE_UNVERIFIED"


def test_canceled_zero_deal_order_proves_nontrade():
    entry = order(5001, state=4, deal_vol="0", external_oid=OID)
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry],
    ))
    assert classification == PROVEN_NONTRADE
    assert reason == "EXACT_ORIGIN_CANCELED_UNFILLED"


def test_canceled_close_short_order_is_not_an_entry_nontrade():
    entry = order(5001, side=2, state=4, deal_vol="0", external_oid=OID)
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("FOUND", entry), orders=[entry],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "CANCELED_ORDER_NOT_AN_ENTRY_SHORT"


def test_exact_lookup_and_history_order_fields_must_agree():
    exact = order(5001, external_oid=OID)
    historical = order(5001, side=2, external_oid=OID)
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("FOUND", exact),
        orders=[historical],
        deals={5001: [deal(5001, 1, "10")]},
        position_rows=[closed_position()],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "EXACT_AND_HISTORY_ORDER_CONTRADICT"


def test_canceled_order_with_deals_is_insufficient():
    entry = order(5001, state=4, deal_vol="1", external_oid=OID)
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry],
        deals={5001: [deal(5001, 1, "1")]},
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "CANCELED_ORDER_HAS_DEALS"


def test_completed_entry_and_closed_position_prove_completed_trade():
    entry = order(5001, deal_vol="10", external_oid=OID)
    close_a = order(5002, side=2, deal_vol="6")
    close_b = order(5003, side=2, deal_vol="4")
    _, classification, reason, details = run(Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry, close_a, close_b],
        deals={
            5001: [deal(5001, 1, "10")],
            5002: [deal(5002, 2, "6")],
            5003: [deal(5003, 3, "4")],
        },
        position_rows=[closed_position("10")],
    ))
    assert classification == PROVEN_COMPLETED_TRADE
    assert reason == "EXACT_ENTRY_FILLED_AND_POSITION_CLOSED"
    assert details["opened_contracts"] == "10"
    assert details["closed_contracts"] == "10"
    assert details["close_order_ids"] == ["5002", "5003"]


def test_entry_deal_volume_must_equal_deals():
    entry = order(5001, deal_vol="10", external_oid=OID)
    close_a = order(5002, side=2, deal_vol="10")
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry, close_a],
        deals={5001: [deal(5001, 1, "9")], 5002: [deal(5002, 2, "10")]},
        position_rows=[closed_position("10")],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "DEAL_VOLUME_MISMATCH"


def test_close_order_deals_must_reconcile():
    entry = order(5001, deal_vol="10", external_oid=OID)
    close_a = order(5002, side=2, deal_vol="10")
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry, close_a],
        deals={5001: [deal(5001, 1, "10")], 5002: []},
        position_rows=[closed_position("10")],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "CLOSE_ORDER_DEALS_NOT_RECONCILED"


def test_closed_position_must_match_contracts():
    entry = order(5001, deal_vol="10", external_oid=OID)
    close_a = order(5002, side=2, deal_vol="10")
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry, close_a],
        deals={5001: [deal(5001, 1, "10")], 5002: [deal(5002, 2, "10")]},
        position_rows=[closed_position("9")],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "CLOSED_POSITION_HISTORY_NOT_EXACT"


def test_nonterminal_entry_is_insufficient():
    entry = order(5001, state=1, external_oid=OID)
    _, classification, reason, _ = run(Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry],
    ))
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "EXACT_ORDER_STATE_NOT_TERMINAL"


def test_stop_pages_require_an_empty_page_for_completeness():
    reader = Reader(
        exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"),
        stop_pages=[[
            {"id": index + 1, "symbol": SYMBOL, "positionId": 9001, "state": 3}
            for index in range(100)
        ]],
    )
    passes = [asyncio.run(_collect_pass(reader)) for _ in range(2)]
    classification, reason, _ = asyncio.run(
        _classify(SQL, passes, passes[0]["digest"] == passes[1]["digest"])
    )
    assert passes[0]["finished_stops_complete"] is True
    assert len(passes[0]["finished_stops"]) == 100
    # Page 2 is empty, so the history is complete but non-empty.
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "STOP_HISTORY_WITHOUT_EXACT_ORDER"


def test_stop_history_pagination_exhaustion_fails_closed():
    reader = Reader(
        exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"),
        stop_pages=[[
            {"id": page * 100 + index + 1, "symbol": SYMBOL, "positionId": 9001}
            for index in range(100)
        ] for page in range(10)],
    )
    passes = [asyncio.run(_collect_pass(reader)) for _ in range(2)]
    assert passes[0]["finished_stops_complete"] is False
    classification, reason, _ = asyncio.run(
        _classify(SQL, passes, passes[0]["digest"] == passes[1]["digest"])
    )
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "STOP_HISTORY_INCOMPLETE"


def test_two_venue_passes_must_be_equal(monkeypatch):
    first = Reader(exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"))
    second = Reader(
        exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"),
        open_positions=[{"positionId": 1, "symbol": SYMBOL}],
    )
    readers = iter((first, second))
    passes = [
        asyncio.run(_collect_pass(next(readers))),
        asyncio.run(_collect_pass(next(readers))),
    ]
    classification, reason, _ = asyncio.run(
        _classify(SQL, passes, passes[0]["digest"] == passes[1]["digest"])
    )
    assert passes[0]["digest"] != passes[1]["digest"]
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "TWO_VENUE_PASSES_NOT_EQUAL"


class BareArrayReader(Reader):
    """Model the real venue response without pretending it has metadata."""

    def __init__(self, *, order_pages, position_pages, **kwargs):
        super().__init__(**kwargs)
        self.order_pages = order_pages
        self.position_pages = position_pages
        self.order_requests = []
        self.position_requests = []

    async def order_history_page(self, symbol, *, page, size):
        assert symbol == SYMBOL and size == 100
        self.order_requests.append(page)
        return self.order_pages[page - 1]

    async def history_positions_page(self, symbol, *, page, size):
        assert symbol == SYMBOL and size == 100
        self.position_requests.append(page)
        return self.position_pages[page - 1]


def bare_completed_reader(**overrides):
    entry = order(5001, deal_vol="125", external_oid=OID)
    close = order(5002, side=2, deal_vol="125")
    args = dict(
        exact=ExactOrderObservation("FOUND", entry),
        order_pages=[[close, entry], []],
        position_pages=[[closed_position("125")], []],
        deals={5001: [deal(5001, 1, "125")],
               5002: [deal(5002, 2, "125")]},
    )
    args.update(overrides)
    return BareArrayReader(**args)


def test_bare_array_completed_trade_requires_explicit_empty_pages():
    reader = bare_completed_reader()
    passes, classification, reason, details = run(reader)
    assert classification == PROVEN_COMPLETED_TRADE
    assert reason == "EXACT_ENTRY_FILLED_AND_POSITION_CLOSED"
    assert details["opened_contracts"] == details["closed_contracts"] == "125"
    assert reader.order_requests == reader.position_requests == [1, 2, 1, 2]
    assert all(p["order_history_complete"] and p["positions_complete"] for p in passes)
    assert all(not p["order_history_metadata"] and not p["positions_metadata"] for p in passes)


def test_bare_array_short_page_is_not_exhaustion():
    entry = order(5001, deal_vol="125", external_oid=OID)
    close = order(5002, side=2, deal_vol="125")
    reader = bare_completed_reader(order_pages=[[entry], [close], []])
    _, classification, _, _ = run(reader)
    assert classification == PROVEN_COMPLETED_TRADE
    assert reader.order_requests == [1, 2, 3, 1, 2, 3]


def test_bare_array_repeated_order_page_fails_closed():
    entry = order(5001, deal_vol="125", external_oid=OID)
    reader = bare_completed_reader(order_pages=[[entry], [entry], []])
    with pytest.raises(ForensicHalted, match="HISTORY_ORDER_ID_REPEATED"):
        asyncio.run(_collect_pass(reader))


def test_bare_array_repeated_position_page_fails_closed():
    row = closed_position("125")
    reader = bare_completed_reader(position_pages=[[row], [row], []])
    with pytest.raises(ForensicHalted, match="POSITION_HISTORY_ID_REPEATED"):
        asyncio.run(_collect_pass(reader))


def test_bare_array_format_switch_fails_closed():
    entry = order(5001, deal_vol="125", external_oid=OID)
    reader = bare_completed_reader(order_pages=[[entry], history([])])
    with pytest.raises(ForensicHalted, match="HISTORY_SHAPE_CHANGED"):
        asyncio.run(_collect_pass(reader))


def test_bare_array_without_end_marker_fails_closed():
    reader = bare_completed_reader(
        order_pages=[[order(6000 + i)] for i in range(20)]
    )
    with pytest.raises(ForensicHalted, match="HISTORY_PAGE_LIMIT"):
        asyncio.run(_collect_pass(reader))


def test_bare_array_completed_trade_still_requires_exact_close_deals():
    reader = bare_completed_reader(deals={5001: [deal(5001, 1, "125")]})
    _, classification, reason, _ = run(reader)
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "CLOSE_ORDER_DEALS_NOT_RECONCILED"


def test_bare_array_does_not_broaden_canceled_nontrade_proof():
    entry = order(5001, state=4, deal_vol="0", external_oid=OID)
    reader = BareArrayReader(
        exact=ExactOrderObservation("FOUND", entry),
        order_pages=[[entry], []], position_pages=[[]],
    )
    _, classification, reason, _ = run(reader)
    assert classification == INSUFFICIENT_EVIDENCE
    assert reason == "ORDER_HISTORY_METADATA_REQUIRED_FOR_NONTRADE"
