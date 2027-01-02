"""Advisory operational health assessment; never a trading permit.

The incident latch and immutable incident history remain independent of
current connectivity. Unknown failure categories fail closed.
"""
from __future__ import annotations

_TRANSIENT_DB = frozenset({
    "V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT",
    "V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT",
})
_TRANSIENT_SUFFIXES = frozenset({
    "HTTP_408", "HTTP_429", "HTTP_5XX", "TIMEOUT", "NETWORK",
    "HTTP_REQUEST_TIMEOUT", "API_RATE_LIMIT", "API_SERVER",
})


def is_transient_exchange_connectivity(observer_detail: str) -> bool:
    """True only for approved exchange transport/rate-limit halt classes."""
    if type(observer_detail) is not str:
        return False
    if observer_detail == "V40_GUARDIAN_CURRENT_ACCOUNT_UID_TRANSIENT_READ_HALT":
        return True
    from app.t100_v40_guardian_get_failure_codes import (
        SAFE_GUARDIAN_INVENTORY_DIAGNOSTIC_HALTS,
        SAFE_GUARDIAN_MODE_HALTS,
    )
    if observer_detail not in (
        SAFE_GUARDIAN_INVENTORY_DIAGNOSTIC_HALTS | SAFE_GUARDIAN_MODE_HALTS
    ):
        return False
    return any(
        observer_detail.endswith("_" + suffix + "_HALT")
        for suffix in _TRANSIENT_SUFFIXES
    )


def operational_recovery_status(
    *, observer_detail: str, healthy: bool, critical_latched: bool,
    pending_count: int,
) -> str:
    """Advisory only. A recovered observation cannot clear a sticky latch."""
    if (
        type(observer_detail) is not str
        or type(healthy) is not bool
        or type(critical_latched) is not bool
        or type(pending_count) is not int
        or pending_count < 0
    ):
        return "RECOVERY_EVIDENCE_INVALID"
    if healthy:
        if pending_count:
            return "HEALTHY_INCIDENT_DELIVERY_PENDING"
        return (
            "HEALTHY_CRITICAL_HISTORY_REVIEW_REQUIRED"
            if critical_latched else "HEALTHY_NO_LATCH"
        )
    if observer_detail in _TRANSIENT_DB:
        return "DEGRADED_DATABASE_CONNECTIVITY"
    if is_transient_exchange_connectivity(observer_detail):
        return "DEGRADED_EXCHANGE_CONNECTIVITY"
    return "INCIDENT_REVIEW_REQUIRED"
