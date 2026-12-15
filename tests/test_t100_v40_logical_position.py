"""Pure logical-position rules: child split parity and aggregate protection."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from app.t100_v40_logical_position import (
    FLAT,
    FOREIGN_STOP,
    OVER_PROTECTED,
    PRICE_DIVERGENT,
    PROTECTED,
    UNDER_PROTECTED,
    V40LogicalPositionHalted,
    assess_protection,
    plan_child_volumes,
)
from app.t100_v40_simulated_position import SimulatedShortPosition


@pytest.mark.parametrize("total,mx,mn,unit", [
    ("12", "5", "1", "1"), ("10", "5", "1", "1"), ("7", "100", "1", "1"),
    ("1000", "333", "10", "10"), ("4.5", "2", "0.5", "0.5"), ("64", "1", "1", "1"),
])
def test_child_split_conserves_quantity_and_matches_frozen_child_count(total, mx, mn, unit):
    children = plan_child_volumes(D(total), min_vol=D(mn), max_vol=D(mx), vol_unit=D(unit))
    assert sum(children) == D(total)
    assert all(D(mn) <= c <= D(mx) and c % D(unit) == 0 for c in children)
    frozen = SimulatedShortPosition._order_children(
        D(total), (D(1), D(unit), D(mn), D(mx)),
    )
    assert len(children) == frozen


@pytest.mark.parametrize("total,mx,mn,unit", [
    ("10.5", "5", "1", "1"),      # not whole units
    ("5", "3", "3", "1"),         # 2 children would each need >= 3
    ("0", "5", "1", "1"),
    ("65", "1", "1", "1"),        # more than 64 children
])
def test_unsplittable_lots_halt_instead_of_resizing(total, mx, mn, unit):
    with pytest.raises(V40LogicalPositionHalted):
        plan_child_volumes(D(total), min_vol=D(mn), max_vol=D(mx), vol_unit=D(unit))


def _pos(hold="12"):
    return {"symbol": "A_USDT", "positionId": 7, "positionType": 2, "state": 1,
            "holdVol": hold}


def _stop(i, vol, price="175", pid=7):
    return {"symbol": "A_USDT", "positionId": pid, "id": i, "state": 1,
            "stopLossPrice": price, "vol": vol, "takeProfitPrice": None}


@pytest.mark.parametrize("stops,status", [
    ([_stop(1, 4), _stop(2, 4), _stop(3, 4)], PROTECTED),         # per child
    ([_stop(1, 12)], PROTECTED),                                  # venue-merged
    ([_stop(1, 4), _stop(2, 4)], UNDER_PROTECTED),
    ([_stop(1, 12), _stop(2, 4)], OVER_PROTECTED),
    ([_stop(1, 6), _stop(2, 6, "176")], PRICE_DIVERGENT),
    ([_stop(1, 6), _stop(2, 6, pid=8)], FOREIGN_STOP),
])
def test_aggregate_protection_layouts(stops, status):
    out = assess_protection(position=_pos(), stops=stops, symbol="A_USDT",
                            logical_stop_price=D("175"))
    assert out.status == status
    assert out.protected is (status == PROTECTED)


def test_flat_with_or_without_leftover_stops():
    assert assess_protection(position=None, stops=[], symbol="A_USDT",
                             logical_stop_price=D(175)).status == FLAT
    assert assess_protection(position=None, stops=[_stop(1, 4)], symbol="A_USDT",
                             logical_stop_price=D(175)).status == FOREIGN_STOP
