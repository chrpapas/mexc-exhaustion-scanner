"""Offline, non-authorizing V40 incident triage over supplied read-only snapshots.

Never a permit, recovery executor, inventory certificate or source of venue
finality. No I/O: the caller supplies already collected ledger and venue
observations. The existing account-wide guardian result is retained even if
individual slots appear consistent.
"""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from app.t100_v40_logical_guardian import (
    V40LogicalLedgerSnapshot, assess_logical_guardian,
)


@dataclass(frozen=True)
class SlotObservation:
    logical_id: str
    state: str
    guardian_status: str
    unknown_children: int
    submitting_children: int
    active_stops: int
    stop_field_issues: tuple[str, ...]


@dataclass(frozen=True)
class HistoricalSymbolObservation:
    logical_id: str
    issues: tuple[str, ...]


@dataclass(frozen=True)
class IncidentObservation:
    account_status: str
    slots: tuple[SlotObservation, ...] = ()
    read_only: bool = True
    live_authorization: bool = False
    entry_allowed: bool = False
    emergency_close_allowed: bool = False
    native_stop_execution_certified: bool = False
    database_writes: int = 0
    mexc_posts: int = 0
    historical_symbol_observations: tuple[HistoricalSymbolObservation, ...] = ()


def _stop_field_issues(stops: list[dict[str, Any]]) -> tuple[str, ...]:
    # Static field presence/shape only. Do not infer effective volume,
    # ownership of attached orders, execution, or venue completeness here.
    required = {
        "triggerSide": 0, "isFinished": 0, "positionType": 2,
        "errorCode": 0, "stopLossType": 0, "stopLossReverse": 2,
        "lossTrend": 1,
    }
    issues = set()
    for stop in stops:
        for field, expected in required.items():
            if type(stop.get(field)) is not int or stop[field] != expected:
                issues.add(field)
        if type(stop.get("volType")) is not int or stop["volType"] not in (1, 2):
            issues.add("volType")
        if stop.get("profitLossVolType") not in ("SAME", "SEPARATE"):
            issues.add("profitLossVolType")
        if type(stop.get("orderId")) not in (str, int):
            issues.add("orderId")
    return tuple(sorted(issues))


def _nonnegative(value: Any) -> Decimal:
    if type(value) is bool:
        raise ValueError("quantity")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("quantity") from None
    if not result.is_finite() or result < 0:
        raise ValueError("quantity")
    return result


def _id(value: Any) -> str | None:
    if type(value) not in (str, int):
        return None
    value = str(value)
    if not value.isascii() or not value.isdecimal() or value.startswith("0"):
        return None
    return value


def _historical_symbol_observations(
    snapshot: V40LogicalLedgerSnapshot,
    active: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    stops: list[dict[str, Any]],
) -> tuple[HistoricalSymbolObservation, ...]:
    """Describe same-symbol historical rows, never clear a guardian halt."""
    active_symbols = {row["symbol"] for row in active}
    result = []
    for row in snapshot.positions:
        if row["state"] != "CLOSED" or row["symbol"] not in active_symbols:
            continue
        lid, symbol = row["logical_id"], row["symbol"]
        pid = _id(row.get("position_id"))
        issues = set()
        children = [c for c in snapshot.children if c["logical_id"] == lid]
        native = [f for f in snapshot.native_fills if f["logical_id"] == lid]
        funding = [f for f in snapshot.funding if f["logical_id"] == lid]
        accounting = [a for a in snapshot.accounting if a["logical_id"] == lid]
        if any(c.get("state") != "RECONCILED" for c in children):
            issues.add("unresolved_historical_child")
        try:
            entry = Decimal(0)
            exit_qty = Decimal(0)
            for c in children:
                qty = _nonnegative(c.get("filled_contracts"))
                planned = _nonnegative(c.get("planned_contracts"))
                if planned <= 0 or qty > planned:
                    raise ValueError("child quantity")
                if c.get("purpose") == "ENTRY":
                    entry += qty
                elif c.get("purpose") == "EXIT":
                    exit_qty += qty
                else:
                    raise ValueError("child purpose")
            native_qty = sum((_nonnegative(f.get("filled_contracts")) for f in native), Decimal(0))
            if entry != exit_qty + native_qty:
                issues.add("historical_quantity_mismatch")
            if entry > 0:
                if pid is None:
                    issues.add("historical_position_id_missing")
                if len(accounting) != 1:
                    issues.add("historical_accounting_missing_or_duplicate")
                else:
                    a = accounting[0]
                    if (
                        _id(a.get("position_id")) != pid
                        or a.get("symbol") != symbol
                        or _nonnegative(a.get("entry_contracts")) != entry
                        or _nonnegative(a.get("closed_contracts")) != entry
                        or type(a.get("funding_records")) is not int
                        or a["funding_records"] != len(funding)
                    ):
                        issues.add("historical_accounting_mismatch")
            elif accounting or funding or native or pid is not None:
                issues.add("zero_fill_historical_records_unexpected")
        except ValueError:
            issues.add("historical_quantity_unverified")
        for records, label in ((native, "native_fill"), (funding, "funding")):
            if any(
                pid is None or _id(record.get("position_id")) != pid
                or record.get("symbol") != symbol
                for record in records
            ):
                issues.add("historical_" + label + "_identity_mismatch")
        if pid is not None and (
            any(_id(p.get("positionId")) == pid for p in positions)
            or any(_id(r.get("position_id")) == pid for r in active)
        ):
            issues.add("historical_position_id_still_present")
        if pid is not None and any(
            stop.get("state") == 1 and _id(stop.get("positionId")) == pid
            for stop in stops
        ):
            issues.add("historical_position_has_active_stop")
        # Even no detected issues is only an observation of supplied rows:
        # it is not an independent closed-position history certificate.
        result.append(HistoricalSymbolObservation(lid, tuple(sorted(issues))))
    return tuple(result)


def observe_incident_snapshot(
    snapshot: V40LogicalLedgerSnapshot, *, positions: list[dict[str, Any]],
    stops: list[dict[str, Any]], orders: dict[str, Any],
) -> IncidentObservation:
    """Return all active-slot observations without weakening global halts."""
    try:
        if type(snapshot) is not V40LogicalLedgerSnapshot or (
            snapshot.readonly_repeatable_read is not True
        ):
            return IncidentObservation("V40_INCIDENT_SNAPSHOT_UNVERIFIED")
        account = assess_logical_guardian(
            snapshot, positions=positions, stops=stops, orders=orders,
        )
        active = [r for r in snapshot.positions if r["state"] != "CLOSED"]
        # Avoid ambiguous per-slot attribution and unbounded incident output.
        if len(active) > 4 or len({r["logical_id"] for r in active}) != len(active):
            return IncidentObservation(account.status)
        reports = []
        for row in active:
            lid, symbol = row["logical_id"], row["symbol"]
            children = [r for r in snapshot.children if r["logical_id"] == lid]
            own_positions = [p for p in positions if p["symbol"] == symbol]
            own_stops = [s for s in stops if s["symbol"] == symbol]
            active_stops = [s for s in own_stops if s["state"] == 1]
            subset = V40LogicalLedgerSnapshot(
                [row], children,
                [r for r in snapshot.native_fills if r["logical_id"] == lid],
                [r for r in snapshot.accounting if r["logical_id"] == lid],
                [r for r in snapshot.funding if r["logical_id"] == lid],
                True,
            )
            local = assess_logical_guardian(
                subset, positions=own_positions, stops=own_stops, orders=orders,
            )
            reports.append(SlotObservation(
                lid, row["state"], local.status,
                sum(c["state"] == "UNKNOWN" for c in children),
                sum(c["state"] == "SUBMITTING" for c in children),
                len(active_stops), _stop_field_issues(active_stops),
            ))
        history = _historical_symbol_observations(snapshot, active, positions, stops)
        return IncidentObservation(
            account.status, tuple(reports), historical_symbol_observations=history,
        )
    except Exception:
        # Never echo arbitrary input, venue errors or credentials.
        return IncidentObservation("V40_INCIDENT_SNAPSHOT_UNVERIFIED")
