"""Offline portfolio inventory comparison for emergency incident review.

No I/O, permits, target sizing, order transport or state transitions.
Inventory absence is not proof of a completed close or settled accounting.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import re
from typing import Any


@dataclass(frozen=True)
class PortfolioEmergencyObservation:
    status: str
    unchanged_peer_count: int = 0
    target_absent_observed: bool = False
    close_verified: bool = False
    slot_release_allowed: bool = False
    live_authorization: bool = False


def _identifier(value: Any) -> str:
    if type(value) not in (str, int) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ValueError("invalid identifier")
    return str(value)


def _number(value: Any) -> Decimal:
    if type(value) not in (int, float, str, Decimal):
        raise ValueError("invalid number")
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError("invalid number")
    return number


def _inventory(positions: list, stops: list) -> tuple[dict, dict]:
    if type(positions) is not list or type(stops) is not list or len(positions) > 4:
        raise ValueError("invalid inventory")
    pos, active = {}, {}
    symbols = set()
    for row in positions:
        if type(row) is not dict:
            raise ValueError("invalid position")
        pid = _identifier(row.get("positionId"))
        symbol = row.get("symbol")
        if (
            pid in pos or type(symbol) is not str
            or not re.fullmatch(r"[A-Z0-9]+_USDT", symbol)
            or symbol in symbols or type(row.get("positionType")) is not int
            or row["positionType"] != 2 or type(row.get("openType")) is not int
            or row["openType"] != 2 or type(row.get("state")) is not int
            or row["state"] != 1
        ):
            raise ValueError("ambiguous position")
        pos[pid] = (symbol, _number(row.get("holdVol")))
        symbols.add(symbol)
    for row in stops:
        if type(row) is not dict or type(row.get("state")) is not int or row["state"] != 1:
            raise ValueError("ambiguous stop state")
        sid, pid = _identifier(row.get("id")), _identifier(row.get("positionId"))
        if sid in active or pid not in pos or row.get("symbol") != pos[pid][0]:
            raise ValueError("unowned or duplicate stop")
        if row.get("takeProfitPrice") not in (None, 0):
            raise ValueError("unexpected take profit")
        active[sid] = (pid, _number(row.get("vol")), _number(row.get("stopLossPrice")))
    return pos, active


def compare_emergency_inventory(
    *, target_position_id: str, ledger_position_ids: tuple[str, ...],
    before_positions: list, before_stops: list,
    after_positions: list, after_stops: list,
) -> PortfolioEmergencyObservation:
    """Compare supplied snapshots, never attest exchange execution.

    Each peer must have the same exact identity, quantity and active stop
    inventory across the two snapshots. Independently authenticated snapshots,
    order/fill provenance and complete durable accounting are external
    requirements; this pure helper does not establish them.
    """
    blocked = PortfolioEmergencyObservation
    try:
        target = _identifier(target_position_id)
        if type(ledger_position_ids) is not tuple or not 1 <= len(ledger_position_ids) <= 4:
            raise ValueError("invalid ledger")
        expected = {_identifier(pid) for pid in ledger_position_ids}
        if len(expected) != len(ledger_position_ids) or target not in expected:
            raise ValueError("ambiguous ledger")
        before, b_stops = _inventory(before_positions, before_stops)
        after, a_stops = _inventory(after_positions, after_stops)
        if set(before) != expected:
            return blocked("BEFORE_LEDGER_INVENTORY_MISMATCH")
        if target in after:
            return blocked("TARGET_STILL_PRESENT")
        peers = expected - {target}
        if set(after) != peers:
            return blocked("PEER_INVENTORY_MISMATCH")
        if any(before[pid] != after[pid] for pid in peers):
            return blocked("PEER_POSITION_DRIFT")
        peer_stops = {sid: stop for sid, stop in b_stops.items() if stop[0] in peers}
        if peer_stops != a_stops:
            return blocked("PEER_STOP_DRIFT")
        for pid in peers:
            stops = [s for s in peer_stops.values() if s[0] == pid]
            if sum((s[1] for s in stops), Decimal(0)) != before[pid][1]:
                return blocked("PEER_STOP_COVERAGE_MISMATCH")
            if len({s[2] for s in stops}) != 1:
                return blocked("PEER_STOP_PRICE_DIVERGENCE")
        return PortfolioEmergencyObservation(
            "TARGET_ABSENCE_AND_PEER_INVENTORY_OBSERVED",
            unchanged_peer_count=len(peers), target_absent_observed=True,
        )
    except (ValueError, TypeError, ArithmeticError, KeyError):
        return blocked("INVENTORY_EVIDENCE_INVALID")
