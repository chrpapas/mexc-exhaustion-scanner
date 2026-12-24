"""Current operational health, separate from immutable incident history.

The existing active production scope is retained. The historical critical bit
and incident rows remain audit facts, not an operational latch for the
integrated owner application. New readiness codes prevent old binaries and
old healthy observations from satisfying the new gate.
"""
from __future__ import annotations

from dataclasses import dataclass
from app.t100_v40_canary_account_guardian import V40CanaryGuardianHeartbeat

RECHECK = "OBSERVER_V40_CURRENT_HEALTH_RECHECK_REQUIRED"
CURRENT_FLAT = "OBSERVER_V40_CURRENT_HEALTH_FLAT_VERIFIED"
CURRENT_LOGICAL = "OBSERVER_V40_CURRENT_HEALTH_LOGICAL_VERIFIED"
CURRENT_OWNED = "OBSERVER_V40_CURRENT_HEALTH_OWNED_PROTECTED_VERIFIED"
CURRENT_FENCED = "OBSERVER_V40_CURRENT_HEALTH_FENCED_FLAT_VERIFIED"
CURRENT_CODES = {
    "OBSERVER_V40_CANARY_FLAT_DOUBLE_GET": CURRENT_FLAT,
    "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED": CURRENT_LOGICAL,
    "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL": CURRENT_OWNED,
    "OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING": CURRENT_FENCED,
}
CURRENT_STATES = frozenset(CURRENT_CODES.values()) | {RECHECK}
CURRENT_ENTRY_STATES = frozenset({CURRENT_FLAT, CURRENT_LOGICAL})
CURRENT_CLAIM_STATES = CURRENT_ENTRY_STATES | {CURRENT_FENCED}


def independent_evidence_verified(beat: V40CanaryGuardianHeartbeat) -> bool:
    # _status_for_outbox additionally validates the exact observation type
    # and protection/fence. A UID response alone is not enough.
    return (
        type(beat) is V40CanaryGuardianHeartbeat
        and beat.account_uid_bound is True
        and beat.account_uid_read_transient is False
        and beat.inventory_two_signed_get_bookends is True
        and beat.hedge_mode_verified is True
        and beat.ledger_provenance_verified is True
        and beat.incident_alert is False
        and beat.entry_allowed is False and beat.live_authorization is False
        and beat.mexc_posts == beat.database_writes == 0
        and all(type(value) is int and value == 0 for value in (
            beat.unexpected_positions, beat.unexpected_stops, beat.unexpected_orders,
        ))
    )


@dataclass
class CurrentHealthConfirmation:
    """Two fresh consecutive complete observations after startup or failure."""
    consecutive: int = 0
    last_verified_at: float | None = None

    def reset(self) -> None:
        self.consecutive = 0
        self.last_verified_at = None

    def observe(self, code: str, *, healthy: bool, now: float) -> str:
        if not healthy or code not in CURRENT_CODES:
            self.reset()
            return code
        if (self.last_verified_at is None or
                not 0 <= now - self.last_verified_at <= 30.0):
            self.consecutive = 0
        self.last_verified_at = now
        self.consecutive = min(2, self.consecutive + 1)
        return CURRENT_CODES[code] if self.consecutive == 2 else RECHECK
