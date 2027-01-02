"""Explicit historical disposition, separate from live guardian clearance.

Owner-reviewed evidence can close an administrative incident review even if
venue history is not exhaustive. This never upgrades an unknown exchange
outcome to verified absence or clears the existing guardian latch.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import re

EXPECTED_SCOPE = "fed3fc3f9c428a41d68bc07dda268a5fb0bbcfda85456d53c45f1e1795745b48"
EXPECTED_CRITICALS = (46, 48)
EXPECTED_CODE = "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
EXPECTED_DATES = (
    "2026-12-16T02:03:37.461933+00:00",
    "2026-12-16T08:10:25.150596+00:00",
)
_HEX = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class HistoricalReview:
    """Documented human findings, not an exchange attestation."""
    order_export_sha256: str
    trade_export_sha256: str
    position_export_sha256: str
    stop_screen_sha256: str
    diagnostic_hashes: tuple[str, str]
    no_order_trade_position_records_reported: bool
    no_in_window_stop_activity_visible: bool
    api_history_complete: bool
    owner_review_approved: bool


@dataclass(frozen=True)
class Disposition:
    status: str
    historical_review_complete: bool = False
    operationally_recovered: bool = False
    historical_absence_certified: bool = False
    critical_latch_cleared: bool = False
    entry_allowed: bool = False
    live_authorization: bool = False
    mexc_posts: int = 0


def assess_historical_review(
    review: HistoricalReview, *,
    scope: str, critical_events: tuple[tuple[int, str, str, bool], ...],
    pending_incidents: int, current_account_verified: bool,
    current_inventory_flat: bool, current_ledger_empty: bool,
    current_guardian_healthy: bool, observation_fresh: bool,
    unexpected_activity: bool,
) -> Disposition:
    """Separate a reviewed historical disposition from runtime clearance.

    No database mutation, network calls, scope replacement or permission
    calculation. Any new incident invalidates this specific disposition.
    Inputs are reviewed facts, not a substitute for independent gate checks.
    """
    blocked = Disposition("SCOPE012_REVIEW_INCOMPLETE")
    if type(review) is not HistoricalReview or scope != EXPECTED_SCOPE:
        return blocked
    hashes = (
        review.order_export_sha256, review.trade_export_sha256,
        review.position_export_sha256, review.stop_screen_sha256,
        *review.diagnostic_hashes,
    )
    if len(hashes) != 6 or any(
        type(h) is not str or _HEX.fullmatch(h) is None or h == "0" * 64
        for h in hashes
    ) or len(set(hashes)) != 6:
        return blocked
    if type(critical_events) is not tuple or len(critical_events) != 2:
        return blocked
    for event, seq, stamp in zip(critical_events, EXPECTED_CRITICALS, EXPECTED_DATES):
        if (
            type(event) is not tuple or len(event) != 4
            or type(event[0]) is not int or event[0] != seq
            or event[1] != EXPECTED_CODE or event[3] is not True
        ):
            return blocked
        try:
            if datetime.fromisoformat(event[2]).astimezone(timezone.utc) != datetime.fromisoformat(stamp):
                return blocked
            if datetime.fromisoformat(event[2]).tzinfo is None:
                return blocked
        except (TypeError, ValueError):
            return blocked
    if (
        type(pending_incidents) is not int or pending_incidents != 0
        or unexpected_activity is not False
        or any(flag is not True for flag in (
            current_account_verified, current_inventory_flat,
            current_ledger_empty, current_guardian_healthy, observation_fresh,
            review.no_order_trade_position_records_reported,
            review.no_in_window_stop_activity_visible,
            review.owner_review_approved,
        ))
        or review.api_history_complete is not False
    ):
        return blocked
    return Disposition(
        "SCOPE012_OWNER_REVIEWED_OPERATIONAL_RECOVERY_HISTORY_LIMITED",
        historical_review_complete=True,
        operationally_recovered=True,
    )
