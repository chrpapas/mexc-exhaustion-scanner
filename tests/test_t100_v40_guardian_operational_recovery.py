import pytest

from app.t100_v40_guardian_operational_recovery import (
    is_transient_exchange_connectivity, operational_recovery_status,
)


@pytest.mark.parametrize("detail,expected", [
    ("V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT", "DEGRADED_DATABASE_CONNECTIVITY"),
    ("V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT", "DEGRADED_DATABASE_CONNECTIVITY"),
    ("V40_GUARDIAN_INVENTORY_FIRST_POSITIONS_HTTP_429_HALT", "DEGRADED_EXCHANGE_CONNECTIVITY"),
    ("V40_GUARDIAN_INVENTORY_FIRST_POSITIONS_HTTP_5XX_HALT", "DEGRADED_EXCHANGE_CONNECTIVITY"),
    ("V40_GUARDIAN_INVENTORY_FIRST_POSITIONS_HTTP_REQUEST_TIMEOUT_HALT", "DEGRADED_EXCHANGE_CONNECTIVITY"),
    ("V40_GUARDIAN_INVENTORY_FIRST_POSITIONS_HTTP_CLIENT_HALT", "INCIDENT_REVIEW_REQUIRED"),
    ("V40_GUARDIAN_HEDGE_POSITION_MODE_TIMEOUT_HALT", "DEGRADED_EXCHANGE_CONNECTIVITY"),
    ("V40_GUARDIAN_INVENTORY_FIRST_POSITIONS_HTTP_OTHER_HALT", "INCIDENT_REVIEW_REQUIRED"),
    ("V40_GUARDIAN_INVENTORY_FIRST_POSITIONS_HTTP_403_HALT", "INCIDENT_REVIEW_REQUIRED"),
    ("V40_GUARDIAN_NONFLAT_OR_PENDING_ORDER_UNKNOWN_OWNER_HALT", "INCIDENT_REVIEW_REQUIRED"),
    ("V40_GUARDIAN_OWNED_CROSS_OR_NATIVE_SL_UNVERIFIED_HALT", "INCIDENT_REVIEW_REQUIRED"),
    ("V40_GUARDIAN_DB_ROLE_OR_PERMISSION_HALT", "INCIDENT_REVIEW_REQUIRED"),
    ("unknown", "INCIDENT_REVIEW_REQUIRED"),
])
def test_failure_classification(detail, expected):
    assert operational_recovery_status(
        observer_detail=detail, healthy=False, critical_latched=True,
        pending_count=0,
    ) == expected


@pytest.mark.parametrize("latched,pending,expected", [
    (True, 0, "HEALTHY_CRITICAL_HISTORY_REVIEW_REQUIRED"),
    (False, 0, "HEALTHY_NO_LATCH"),
    (True, 1, "HEALTHY_INCIDENT_DELIVERY_PENDING"),
])
def test_healthy_is_not_latch_clearance(latched, pending, expected):
    assert operational_recovery_status(
        observer_detail="V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING",
        healthy=True, critical_latched=latched, pending_count=pending,
    ) == expected


@pytest.mark.parametrize("detail", [
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_429_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_5XX_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_REQUEST_TIMEOUT_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_TIMEOUT_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_NETWORK_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_API_RATE_LIMIT_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_API_SERVER_HALT",
    "V40_GUARDIAN_HEDGE_POSITION_MODE_HTTP_429_HALT",
    "V40_GUARDIAN_HEDGE_POSITION_MODE_API_RATE_LIMIT_HALT",
])
def test_transient_exchange_classes_are_recognized(detail):
    assert is_transient_exchange_connectivity(detail) is True


@pytest.mark.parametrize("detail", [
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_400_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_404_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_OTHER_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_API_AUTH_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_API_PERMISSION_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_SCHEMA_HALT",
    "V40_GUARDIAN_HEDGE_POSITION_MODE_HTTP_403_HALT",
    "V40_GUARDIAN_INDEPENDENT_DB_OR_VENUE_GET_FAILED_HALT",
    "unknown",
])
def test_safety_and_unclassified_classes_are_not_transient(detail):
    assert is_transient_exchange_connectivity(detail) is False


def test_invalid_evidence_fails_closed():
    assert operational_recovery_status(
        observer_detail="unknown", healthy=True, critical_latched=False,
        pending_count=-1,
    ) == "RECOVERY_EVIDENCE_INVALID"
