"""Read-only manual intervention evidence, not execution authorization.

The strategy's existing quantized EntryIntent and signed margin plan are reused
without changing sizing. Unknown orders are never treated as failed orders.
The inventory classifier does not adopt positions or modify protection.
"""
from __future__ import annotations

import re
from decimal import Decimal as D, InvalidOperation
from typing import Any, Mapping

_SYMBOL = re.compile(r"[A-Z0-9]+_USDT\Z")
_ID = re.compile(r"[1-9][0-9]*\Z")


def _positive(value: Any) -> D:
    if isinstance(value, bool):
        raise ValueError("invalid numeric evidence")
    try:
        result = D(str(value))
    except (InvalidOperation, ValueError, TypeError) as error:
        raise ValueError("invalid numeric evidence") from error
    if not result.is_finite() or result <= 0:
        raise ValueError("invalid numeric evidence")
    return result


def entry_plan_snapshot(intent: Any, margin_plan: Any, *, children: list[D],
                        contract_size: D, leverage: int, slots_in_use: int,
                        observed_at_s: int) -> dict[str, Any]:
    """Capture exact previously calculated strategy values; no fresh sizing."""
    if (type(intent.signal_id) is not int or intent.signal_id <= 0
            or not _SYMBOL.fullmatch(intent.symbol)
            or type(leverage) is not int or not 1 <= leverage <= 125
            or type(slots_in_use) is not int or not 0 <= slots_in_use < 4
            or type(observed_at_s) is not int or observed_at_s <= 0
            or not children or len(children) > 64):
        raise ValueError("invalid plan identity")
    qty, price, size = map(_positive, (intent.volume_contracts, intent.reference_price, contract_size))
    notional, stop = map(_positive, (intent.notional_usdt, intent.stop_price))
    margin = _positive(margin_plan.required_initial_margin_usdt)
    if (sum(map(_positive, children), D(0)) != qty
            or qty * size * price != notional
            or stop < price * D("1.75")
            or margin_plan.exact_order_notional_usdt != notional
            or margin_plan.selected_exchange_cross_leverage != leverage
            or margin_plan.signal_id != intent.signal_id
            or margin_plan.symbol != intent.symbol):
        raise ValueError("plan evidence mismatch")
    return {
        "signal_id": intent.signal_id, "symbol": intent.symbol,
        "direction": "SHORT", "margin_mode": "CROSS", "leverage": leverage,
        "reference_price": str(price), "order_contracts": str(qty),
        "contract_size": str(size), "notional": str(notional),
        "estimated_initial_margin": str(margin), "stop": str(stop),
        "child_count": len(children), "child_contracts": [str(x) for x in children],
        "slots_in_use": slots_in_use, "slots_after_entry": slots_in_use + 1,
        "observed_at_s": observed_at_s,
    }


def entry_observation_status(status: str, post_possible: bool) -> str:
    """Never infer absence of fills from a transport error or a halted cycle."""
    if status == "V40_APP_ENTRY_OPENED":
        return "PROTECTED_ENTRY_VERIFIED"
    if status == "V40_APP_ENTRY_NOT_FILLED":
        return "NO_FILL_RECONCILED"
    if post_possible or status == "V40_APP_ENTRY_HALT":
        return "OUTCOME_UNCERTAIN_RECONCILE"
    if status == "V40_APP_ENTRY_PERMIT_UNAVAILABLE":
        return "NO_ENTRY_PERMIT"
    return "NOT_AUTHORIZED_OR_UNVERIFIED"


def unowned_inventory_observations(logicals: list[Mapping[str, Any]],
                                   positions: list[Mapping[str, Any]],
                                   stops: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Describe unowned venue inventory without guessing its origin or signal."""
    owned = {r["symbol"] for r in logicals}
    observations = []
    for position in positions:
        symbol = position.get("symbol")
        if symbol in owned:
            continue
        pid = str(position.get("positionId", ""))
        if not isinstance(symbol, str) or not _SYMBOL.fullmatch(symbol) or not _ID.fullmatch(pid):
            continue
        try:
            qty = _positive(position.get("holdVol"))
            entry = _positive(position.get("holdAvgPrice"))
            leverage = _positive(position.get("leverage"))
        except ValueError:
            continue
        attached = [s for s in stops if s.get("state") == 1
                    and str(s.get("positionId")) == pid and s.get("symbol") == symbol]
        observations.append({
            "symbol": symbol, "position_id": pid, "hold_contracts": str(qty),
            "fill_price": str(entry), "leverage": str(leverage),
            "direction": "SHORT" if position.get("positionType") == 2 else "OTHER",
            "margin_mode": "CROSS" if position.get("openType") == 2 else "OTHER",
            "observed_stop_count": len(attached),
            "status": "UNOWNED_POSITION_RECONCILIATION_REQUIRED",
        })
    return observations
