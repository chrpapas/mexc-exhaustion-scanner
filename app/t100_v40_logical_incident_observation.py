"""Offline, non-authorizing V40 incident triage over supplied read-only snapshots.

Never a permit, recovery executor, inventory certificate or source of venue
finality. No I/O: the caller supplies already collected ledger and venue
observations. The existing account-wide guardian result is retained even if
individual slots appear consistent.
"""
from dataclasses import dataclass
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
        return IncidentObservation(account.status, tuple(reports))
    except Exception:
        # Never echo arbitrary input, venue errors or credentials.
        return IncidentObservation("V40_INCIDENT_SNAPSHOT_UNVERIFIED")
