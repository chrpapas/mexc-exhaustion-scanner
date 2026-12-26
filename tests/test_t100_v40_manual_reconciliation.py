"""Offline regression: manual reconciliation coordinator (no exchange or DB)."""
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.t100_v40_manual_reconciliation import (
    enabled,
    match_unowned_position,
    verify_non_native_close_orders,
)


def reservation(symbol="ALPHA_USDT", **overrides):
    row = dict(signal_id=41, symbol=symbol, contracts=D("5"), stop_price=D("175"),
               leverage=3, price_tick=D("0.01"), observed_at_s=1798000000,
               expiry_s=1798001800)
    row.update(overrides)
    return row


def position(pid="10", symbol="ALPHA_USDT"):
    return dict(positionId=pid, symbol=symbol)


def test_flag_is_off_by_default():
    assert enabled({}) is False
    assert enabled({"T100_V40_MANUAL_RECONCILIATION_ENABLED": "false"}) is False
    assert enabled({"T100_V40_MANUAL_RECONCILIATION_ENABLED": "true"}) is True


def test_single_unowned_match_is_returned():
    r = reservation()
    p = position()
    assert match_unowned_position(r, [p], owned_position_ids=set()) == p


def test_owned_position_is_never_matched():
    r = reservation()
    p = position()
    assert match_unowned_position(r, [p], owned_position_ids={"10"}) is None


def test_wrong_symbol_is_not_matched():
    r = reservation(symbol="ALPHA_USDT")
    p = position(symbol="BETA_USDT")
    assert match_unowned_position(r, [p], owned_position_ids=set()) is None


def test_ambiguous_two_matches_are_not_matched():
    r = reservation()
    p1, p2 = position("10"), position("11")
    assert match_unowned_position(r, [p1, p2], owned_position_ids=set()) is None


def test_no_matches_is_none():
    r = reservation()
    assert match_unowned_position(r, [], owned_position_ids=set()) is None


@pytest.mark.asyncio
async def test_verify_non_native_close_orders_excludes_native_stops():
    stops = [
        dict(positionId="10", state=3, placeOrderId="200"),
        dict(positionId="11", state=3, placeOrderId="999"),
    ]
    # Two complete stable reads: page 1 then the empty page, twice.
    probe = SimpleNamespace(raw_stop_page=AsyncMock(side_effect=[stops, [], stops, []]))
    result = await verify_non_native_close_orders(
        probe, position_id="10", unknown_order_ids={"101", "200", "300"},
    )
    assert result == frozenset({"101", "300"})
    assert probe.raw_stop_page.await_count == 4


@pytest.mark.asyncio
async def test_unstable_native_stop_history_fails_closed():
    """A missing/unstable stop page can never mark a native close as manual."""
    from app.t100_v40_manual_reconciliation import ManualEvidenceError

    # The first read sees a native close; the second read misses it.
    probe = SimpleNamespace(raw_stop_page=AsyncMock(side_effect=[
        [dict(positionId="10", state=3, placeOrderId="200")], [],
        [], [],
    ]))
    with pytest.raises(ManualEvidenceError, match="STOP_HISTORY_UNSTABLE"):
        await verify_non_native_close_orders(
            probe, position_id="10", unknown_order_ids={"200"},
        )


@pytest.mark.asyncio
async def test_verify_non_native_close_orders_rejects_malformed_and_bounds():
    from app.t100_v40_manual_reconciliation import ManualEvidenceError

    # A malformed stop row is ignored by the native collector (never crashes).
    probe = SimpleNamespace(raw_stop_page=AsyncMock(side_effect=[[
        dict(positionId="10", state=3, placeOrderId=""),  # empty ID ignored
        dict(positionId="10", state=2, placeOrderId="400"),  # not triggered
    ], [], [
        dict(positionId="10", state=3, placeOrderId=""),
        dict(positionId="10", state=2, placeOrderId="400"),
    ], []]))
    result = await verify_non_native_close_orders(
        probe, position_id="10", unknown_order_ids={"400"},
    )
    assert result == frozenset({"400"})

    # A never-ending stop history fails closed.
    probe = SimpleNamespace(raw_stop_page=AsyncMock(return_value=[dict(positionId="10", state=3, placeOrderId="1")]))
    with pytest.raises(ManualEvidenceError, match="STOP_HISTORY_NOT_COMPLETE"):
        await verify_non_native_close_orders(
            probe, position_id="10", unknown_order_ids={"1"},
        )
