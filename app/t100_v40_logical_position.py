"""One logical V40 strategy position over child orders and attached stops (pure).

The frozen strategy holds ONE position per symbol: one portfolio slot, one
entry basis, one trailing state (best profit / armed / native stop level).
When the exchange's maximum order size requires it, that position is opened
with several same-bar child orders (the frozen V39.1 model's
``_order_children`` count), each carrying its own attached SL at the SAME
logical stop price. Children are execution details: they never take another
slot and never trail independently.

Real MEXC behaviour for several attached TP/SL orders on one hedge position
is NOT verified (one stop per child, venue-side merging, replacement, or a
trigger closing more than its own volume are all plausible). This module
therefore never trusts a stop layout; it assesses AGGREGATE protection:
every untriggered stop of the position must be at the logical stop price and
their volumes must sum exactly to the held volume. Anything else halts.
No I/O, no orders.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR
from decimal import Decimal as D
from typing import Any

PROTECTED = "V40_LOGICAL_POSITION_FULLY_PROTECTED"
UNDER_PROTECTED = "V40_LOGICAL_POSITION_UNDER_PROTECTED"
OVER_PROTECTED = "V40_LOGICAL_POSITION_OVER_PROTECTED"
PRICE_DIVERGENT = "V40_LOGICAL_POSITION_STOP_PRICE_DIVERGENT"
FLAT = "V40_LOGICAL_POSITION_FLAT"
FOREIGN_STOP = "V40_LOGICAL_POSITION_FOREIGN_OR_INVALID_STOP"


class V40LogicalPositionHalted(ValueError):
    """Fixed nonsecret status codes only."""


def _dec(value: Any) -> D:
    try:
        out = D(str(value))
    except Exception:
        raise V40LogicalPositionHalted("V40_LOGICAL_POSITION_NON_DECIMAL") from None
    if not out.is_finite():
        raise V40LogicalPositionHalted("V40_LOGICAL_POSITION_NON_DECIMAL")
    return out


def plan_child_volumes(
    total: D, *, min_vol: D, max_vol: D, vol_unit: D,
) -> tuple[D, ...]:
    """Split one frozen lot into the minimum number of same-price children.

    Conserves quantity exactly, keeps every child a whole number of volume
    units within [min_vol, max_vol], and uses the frozen model's child count
    ceil(units / max_units). Halts when no such split exists (never resizes).
    """
    total, min_vol, max_vol, vol_unit = map(_dec, (total, min_vol, max_vol, vol_unit))
    if min(total, min_vol, max_vol, vol_unit) <= 0 or max_vol < min_vol:
        raise V40LogicalPositionHalted("V40_CHILD_PLAN_LOT_TERMS_INVALID")
    units = total / vol_unit
    if units != units.to_integral_value():
        raise V40LogicalPositionHalted("V40_CHILD_PLAN_NOT_WHOLE_UNITS")
    units = int(units)
    min_u = int((min_vol / vol_unit).to_integral_value(rounding=ROUND_CEILING))
    max_u = int((max_vol / vol_unit).to_integral_value(rounding=ROUND_FLOOR))
    if max_u < min_u or units < min_u:
        raise V40LogicalPositionHalted("V40_CHILD_PLAN_BELOW_MINIMUM")
    count = (units + max_u - 1) // max_u
    if count > 64 or units < count * min_u:
        raise V40LogicalPositionHalted("V40_CHILD_PLAN_UNSPLITTABLE")
    base, extra = divmod(units, count)
    children = tuple(
        vol_unit * (base + (1 if i < extra else 0)) for i in range(count)
    )
    if sum(children) != total or any(c > max_vol or c < min_vol for c in children):
        raise V40LogicalPositionHalted("V40_CHILD_PLAN_CONSERVATION_BROKEN")
    return children


def frozen_risk_trim_notional(*, equity: D, gross: D, cost_bps: D) -> D:
    """Frozen prior-close shock-buffer trim (replay_v12.risk_open), marked USDT.

    Same arithmetic as ``V40PaperRuntime._apply_risk_trim``: with
    b = 0.20 + 1.20 / (5 x 0.95) and the fee+cost rate, the portfolio must
    shed min(gross, max(0, (b*gross - 0.998*equity) / (b - cost_rate))).
    """
    equity, gross, cost_bps = map(_dec, (equity, gross, cost_bps))
    if gross <= 0:
        return D(0)
    if equity <= 0:
        return gross
    b = D("0.20") + D("1.20") / (D(5) * D("0.95"))
    cost_rate = D("0.0008") + cost_bps / D(10000)
    return min(gross, max(D(0), (b * gross - equity * D("0.998")) / (b - cost_rate)))


@dataclass(frozen=True)
class ProtectionAssessment:
    status: str
    hold_vol: D
    covered_vol: D
    stop_ids: tuple[str, ...]
    stop_prices: tuple[D, ...]

    @property
    def protected(self) -> bool:
        return self.status == PROTECTED


def assess_protection(
    *, position: dict[str, Any] | None, stops: list[dict[str, Any]],
    symbol: str, logical_stop_price: D,
) -> ProtectionAssessment:
    """Aggregate native-stop coverage of ONE logical short position."""
    logical_stop_price = _dec(logical_stop_price)
    if position is None:
        live = [s for s in stops if s.get("symbol") == symbol and s.get("state") == 1]
        status = FLAT if not live else FOREIGN_STOP
        return ProtectionAssessment(status, D(0), D(0), (), ())
    if (
        position.get("symbol") != symbol or position.get("positionType") != 2
        or position.get("state") != 1
    ):
        return ProtectionAssessment(FOREIGN_STOP, D(0), D(0), (), ())
    position_id = str(position.get("positionId"))
    hold = _dec(position.get("holdVol"))
    mine, ids, prices = [], [], []
    for stop in stops:
        if stop.get("symbol") != symbol or stop.get("state") != 1:
            continue
        if str(stop.get("positionId")) != position_id:
            return ProtectionAssessment(FOREIGN_STOP, hold, D(0), (), ())
        price, vol = _dec(stop.get("stopLossPrice")), _dec(stop.get("vol"))
        if (
            vol <= 0 or price <= 0 or stop.get("takeProfitPrice") not in (None, 0)
            or str(stop.get("id", "")) == ""
        ):
            return ProtectionAssessment(FOREIGN_STOP, hold, D(0), (), ())
        mine.append(vol)
        ids.append(str(stop["id"]))
        prices.append(price)
    covered = sum(mine, D(0))
    if any(p != logical_stop_price for p in prices):
        status = PRICE_DIVERGENT
    elif covered < hold:
        status = UNDER_PROTECTED
    elif covered > hold:
        status = OVER_PROTECTED
    else:
        status = PROTECTED
    return ProtectionAssessment(status, hold, covered, tuple(ids), tuple(prices))
