"""Audited recovery from the two reviewed December 24 UID-read incidents.

Retain every predecessor's immutable state and outbox. The only approved
scope-015 criticals were seq 57 and 59, correlated to the two independent
signed UID GET HTTP 400 / MEXC 700022 failures. No general reset, no history
rewrite, no exemption for future criticals and no trading authorization.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from typing import Any, Mapping

from app.t100_live_guardian_incident_outbox import GuardianIncidentOutbox
from app.t100_v40_guardian_recovery_015 import (
    RECOVERY_SCOPE_015, SCOPE014_REVIEWED_SEQ, _utc_timestamp,
    _current_identity_flat_verified, select_fifteenth_reviewed_scope,
)
from app.t100_v40_guardian_reviewed_generation import (
    AUDIT_STATUS, GOOD_STATUS, HISTORIC_CRITICAL,
)

RECOVERY_SCOPE_016 = sha256(
    b"T100_V40_DEDICATED_GUARDIAN_REVIEWED_SCOPE015_UID_READ_700022_2026_12_24_016"
).hexdigest()
APPROVAL_KEY = "T100_V40_GUARDIAN_RECOVERY_016_OPERATOR_APPROVED"
REVIEWED = (
    (57, "2026-12-24T00:10:06.966794+00:00", "2026-12-24T00:10:08.506603+00:00"),
    (59, "2026-12-24T00:10:26.388606+00:00", "2026-12-24T00:10:26.865091+00:00"),
)
_KNOWN_STATES = frozenset({
    AUDIT_STATUS, GOOD_STATUS, HISTORIC_CRITICAL,
    "OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER",
    "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL",
    "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED",
    "OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING",
})


class V40GuardianRecovery016Halted(RuntimeError):
    """Fixed recovery reason; no raw SQL or venue data."""


def reviewed_scope_for_env(env: Mapping[str, str]) -> str:
    """No fallback to old scope once explicit 016 selection is configured."""
    return RECOVERY_SCOPE_016 if env.get(APPROVAL_KEY) == "true" else RECOVERY_SCOPE_015


def _fail(reason: str) -> None:
    raise V40GuardianRecovery016Halted("V40_RECOVERY_016_" + reason)


async def _verify_predecessor(conn: Any) -> None:
    state = await conn.fetchrow(
        """SELECT last_status,last_alert,critical_latched,revision
           FROM public.t100_guardian_incident_state WHERE scope_sha256=$1""",
        RECOVERY_SCOPE_015,
    )
    if (
        state is None or state["last_status"] != GOOD_STATUS
        or state["last_alert"] is not False or state["critical_latched"] is not True
        or type(state["revision"]) is not int or state["revision"] < 2
    ):
        _fail("PREDECESSOR_NOT_REVIEWED_FLAT_LATCHED")
    # All criticals across other scopes since the last reviewed predecessor
    # must be exactly the two recorded incidents. New-scope criticals remain
    # sticky; they are never excluded from the new-scope POST gate.
    rows = await conn.fetch(
        """SELECT seq,scope_sha256,code,severity,created_at,delivered_at
           FROM public.t100_guardian_incident_outbox
           WHERE severity='critical' AND seq>$1 AND scope_sha256<>$2
           ORDER BY seq""",
        SCOPE014_REVIEWED_SEQ, RECOVERY_SCOPE_016,
    )
    if type(rows) not in (list, tuple) or len(rows) != len(REVIEWED):
        _fail("CRITICAL_HISTORY_MISMATCH")
    for row, (seq, created, delivered) in zip(rows, REVIEWED):
        if (
            type(row["seq"]) is not int or row["seq"] != seq
            or row["scope_sha256"] != RECOVERY_SCOPE_015
            or row["code"] != HISTORIC_CRITICAL or row["severity"] != "critical"
            or _utc_timestamp(row["created_at"]) != datetime.fromisoformat(created)
            or _utc_timestamp(row["delivered_at"]) != datetime.fromisoformat(delivered)
        ):
            _fail("CRITICAL_HISTORY_MISMATCH")
    count = await conn.fetchval(
        """SELECT count(*) FROM public.t100_guardian_incident_outbox
           WHERE scope_sha256=$1 AND delivered_at IS NULL""", RECOVERY_SCOPE_015,
    )
    if type(count) is not int or count != 0:
        _fail("PREDECESSOR_DELIVERY_PENDING")


async def select_sixteenth_reviewed_scope(conn: Any, *, env: Mapping[str, str],
                                          observe: Any, pause: Any) -> tuple[str, str]:
    """Under the durable Guardian's exclusive singleton, never on a trader."""
    try:
        if env.get(APPROVAL_KEY) != "true" or not callable(observe) or not callable(pause):
            _fail("OPERATOR_APPROVAL_MISSING")
        # Validate the existing generation and its explicit approval chain.
        # The predecessor must already exist: never initialize it here.
        old = await conn.fetchrow(
            """SELECT last_status,last_alert,critical_latched,revision
               FROM public.t100_guardian_incident_state WHERE scope_sha256=$1""",
            RECOVERY_SCOPE_015,
        )
        if old is None:
            _fail("PREDECESSOR_NOT_REVIEWED_FLAT_LATCHED")
        scope, _ = await select_fifteenth_reviewed_scope(
            conn, env=env, observe=observe, pause=pause,
        )
        if scope != RECOVERY_SCOPE_015:
            _fail("PREDECESSOR_NOT_REVIEWED_FLAT_LATCHED")
        await _verify_predecessor(conn)
        existing = await conn.fetchrow(
            """SELECT last_status,last_alert,critical_latched,revision
               FROM public.t100_guardian_incident_state WHERE scope_sha256=$1""",
            RECOVERY_SCOPE_016,
        )
        if existing is not None:
            if (
                existing["last_status"] not in _KNOWN_STATES
                or type(existing["last_alert"]) is not bool
                or type(existing["critical_latched"]) is not bool
                or type(existing["revision"]) is not int or existing["revision"] < 1
            ):
                _fail("EXISTING_SCOPE_UNKNOWN")
            return RECOVERY_SCOPE_016, "EXISTING_RECOVERY_016_SCOPE_STICKY"
        for index in range(2):
            beat = await observe(env)
            if not _current_identity_flat_verified(beat):
                _fail("FRESH_PINNED_FLAT_LEDGER_UNVERIFIED")
            if index == 0:
                await pause(3.0)
        # Recheck the reviewed evidence immediately before the single new
        # state insert. This never updates the old latch.
        await _verify_predecessor(conn)
        state = await GuardianIncidentOutbox(conn, scope_sha256=RECOVERY_SCOPE_016).observe(
            status=AUDIT_STATUS, alert=False,
        )
        if state.revision != 1 or state.critical_latched is not False:
            _fail("NEW_SCOPE_NOT_CLEAN")
        return RECOVERY_SCOPE_016, "NEW_RECOVERY_016_AFTER_TWO_REVIEWED_UID_INCIDENTS_AND_VERIFIED_FLATS"
    except V40GuardianRecovery016Halted:
        raise
    except Exception:
        _fail("DB_OR_CURRENT_REVIEW_UNAVAILABLE")
