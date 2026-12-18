"""Audited guardian 014 after the reviewed scope-013 critical incident.

Scope 013 and every earlier state/outbox row remain sticky and unchanged.
Scope 013's sole reviewed critical outbox event is the delivered
``OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID`` at
2026-12-18T09:42:28.133034Z (guardian inventory FIRST_STOPS HTTP_CLIENT halt).
This module creates a separate operational monitoring generation only after
explicit owner/operator approval, exact delivered incident evidence, and TWO
fresh independent signed observations of the pinned account with flat
inventory, consistent immutable ledger and retirement proof.

It never clears a latch, deletes or relabels history, certifies historical
exchange absence, permits an entry, sends a MEXC POST or authorizes live
trading. The earlier scope-012 history-limited limitation remains unchanged
and is not re-certified here.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Awaitable, Callable, Mapping

from app.t100_live_guardian_incident_outbox import GuardianIncidentOutbox
from app.t100_v40_canary_account_guardian import V40CanaryGuardianHeartbeat
from app.t100_v40_guardian_recovery_010 import RECOVERY_SCOPE_010
from app.t100_v40_guardian_recovery_011 import (
    RECOVERY_SCOPE_011, _healthy_retired_flat,
)
from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
from app.t100_v40_guardian_recovery_013 import (
    RECOVERY_SCOPE_013,
    _OLD_SCOPES as _OLD_SCOPES_THROUGH_012,
    _read_scope012_critical_events,
)
from app.t100_v40_guardian_reviewed_generation import (
    AUDIT_STATUS, GOOD_STATUS, HISTORIC_CRITICAL,
)

RECOVERY_SCOPE_014 = sha256(
    b"T100_V40_DEDICATED_GUARDIAN_REVIEWED_SCOPE013_HTTP_CLIENT_2026_12_18_014"
).hexdigest()
ACTIVE_REVIEWED_SCOPE = RECOVERY_SCOPE_014
_OLD_SCOPES = (*_OLD_SCOPES_THROUGH_012, (RECOVERY_SCOPE_013, 1))

# Exact reviewed scope-013 critical outbox event. Warnings, including the
# preceding/following flat observations, are delivery history and remain
# immutable; only the critical event is reviewed for this generation.
SCOPE013_REVIEWED_SEQ = 51
SCOPE013_REVIEWED_CODE = HISTORIC_CRITICAL
SCOPE013_REVIEWED_CREATED_AT = datetime(
    2026, 12, 18, 9, 42, 28, 133034, tzinfo=timezone.utc,
)


class V40GuardianRecovery014Halted(RuntimeError):
    """Fixed safe code only; never raw SQL, venue or account evidence."""


def _utc_timestamp(value: Any) -> datetime | None:
    if type(value) is str:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _scope013_critical_events(
    rows: Any,
) -> tuple[tuple[int, str, str, bool], ...] | None:
    if type(rows) not in (list, tuple) or len(rows) != 1:
        return None
    row = rows[0]
    try:
        seq = row["seq"]
        code = row["code"]
        severity = row["severity"]
        created_at = _utc_timestamp(row["created_at"])
        delivered_at = row["delivered_at"]
    except (KeyError, TypeError, IndexError):
        return None
    if (
        type(seq) is not int
        or seq != SCOPE013_REVIEWED_SEQ
        or code != SCOPE013_REVIEWED_CODE
        or severity != "critical"
        or created_at != SCOPE013_REVIEWED_CREATED_AT
        or delivered_at is None
    ):
        return None
    return ((seq, code, created_at.isoformat(), True),)


async def _read_scope013_critical_events(
    conn: Any,
) -> tuple[tuple[int, str, str, bool], ...] | None:
    rows = await conn.fetch(
        """SELECT seq,code,severity,created_at,delivered_at
           FROM public.t100_guardian_incident_outbox
           WHERE scope_sha256=$1 AND severity='critical'
           ORDER BY seq""",
        RECOVERY_SCOPE_013,
    )
    return _scope013_critical_events(rows)


def _current_identity_flat_verified(beat: Any) -> bool:
    return (
        _healthy_retired_flat(beat)
        and beat.account_uid_bound is True
        and type(beat.unexpected_positions) is int
        and type(beat.unexpected_stops) is int
        and type(beat.unexpected_orders) is int
        and beat.unexpected_positions == 0
        and beat.unexpected_stops == 0
        and beat.unexpected_orders == 0
        and type(beat.owned_cross_positions_count) is int
        and beat.owned_cross_positions_count == 0
        and beat.single_owned_cross_native_sl_verified is False
        and beat.all_owned_cross_native_market_sl_verified is False
        and beat.fenced_staged_guardian_verified is False
    )


async def select_fourteenth_reviewed_scope(
    conn: Any, *, env: Mapping[str, str],
    observe: Callable[[Mapping[str, str]], Awaitable[V40CanaryGuardianHeartbeat]],
    pause: Callable[[float], Awaitable[Any]],
) -> tuple[str, str]:
    """Must run under the durable guardian's exclusive PostgreSQL singleton."""
    def fail(message: str) -> None:
        raise V40GuardianRecovery014Halted(message)

    try:
        if (
            conn is None
            or not callable(getattr(conn, "fetchrow", None))
            or not callable(getattr(conn, "fetch", None))
            or not callable(getattr(conn, "fetchval", None))
            or not callable(observe)
            or not callable(pause)
            or env.get("T100_V40_GUARDIAN_AUDITED_ROLLOVER") != "true"
            or any(env.get(
                f"T100_V40_GUARDIAN_RECOVERY_{n}_OPERATOR_APPROVED"
            ) != "true" for n in (
                "005", "006", "007", "008", "009", "010", "011", "012",
                "013", "014",
            ))
        ):
            fail("V40_RECOVERY_014_EXPLICIT_OPERATOR_APPROVAL_MISSING")

        existing = await conn.fetchrow(
            """SELECT last_status,last_alert,critical_latched
               FROM public.t100_guardian_incident_state
               WHERE scope_sha256=$1""",
            RECOVERY_SCOPE_014,
        )
        if existing is not None:
            if (
                existing["last_status"] not in (
                    AUDIT_STATUS, GOOD_STATUS, HISTORIC_CRITICAL,
                    "OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER",
                    "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL",
                    "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED",
                    "OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING",
                )
                or type(existing["last_alert"]) is not bool
                or type(existing["critical_latched"]) is not bool
            ):
                fail("V40_RECOVERY_014_EXISTING_SCOPE_UNKNOWN")
            return RECOVERY_SCOPE_014, "EXISTING_RECOVERY_014_SCOPE_STICKY"

        # Preserve the complete reviewed predecessor chain 002..012 exactly as
        # recovery 013 required; a new critical in any older scope invalidates
        # this reviewed recovery.
        for scope, expected in _OLD_SCOPES_THROUGH_012:
            state = await conn.fetchrow(
                """SELECT last_status,last_alert,critical_latched,revision
                   FROM public.t100_guardian_incident_state
                   WHERE scope_sha256=$1""",
                scope,
            )
            # Match the established per-scope revision floor.
            minimum_revision = 2 if scope in (
                RECOVERY_SCOPE_011, RECOVERY_SCOPE_012,
            ) else 3
            if (
                state is None
                or state["critical_latched"] is not True
                or type(state["revision"]) is not int
                or state["revision"] < minimum_revision
            ):
                fail("V40_RECOVERY_014_OLD_STATE_OR_STICKY_LATCH_CHANGED")
            if scope in (
                RECOVERY_SCOPE_010, RECOVERY_SCOPE_011, RECOVERY_SCOPE_012,
            ):
                if (
                    state["last_status"] not in (GOOD_STATUS, HISTORIC_CRITICAL)
                    or state["last_alert"] is not (
                        state["last_status"] == HISTORIC_CRITICAL
                    )
                ):
                    fail("V40_RECOVERY_014_OLD_STATE_OR_STICKY_LATCH_CHANGED")
            elif (
                state["last_status"] != GOOD_STATUS
                or state["last_alert"] is not False
            ):
                fail("V40_RECOVERY_014_OLD_STATE_OR_STICKY_LATCH_CHANGED")

            counts = await conn.fetchrow(
                """SELECT
                     COUNT(*) FILTER (WHERE severity='critical')::int AS total,
                     COUNT(*) FILTER (WHERE severity='critical' AND code=$2)
                       ::int AS observer_critical,
                     COUNT(*) FILTER (WHERE severity='critical' AND code<>$2)
                       ::int AS other_critical,
                     COUNT(*) FILTER (WHERE delivered_at IS NULL)::int AS pending
                   FROM public.t100_guardian_incident_outbox
                   WHERE scope_sha256=$1""",
                scope, HISTORIC_CRITICAL,
            )
            if counts is None or any(type(counts[k]) is not int for k in (
                "total", "observer_critical", "other_critical", "pending",
            )):
                fail("V40_RECOVERY_014_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH")
            if counts["pending"] != 0:
                fail("V40_RECOVERY_014_DISCORD_PENDING_INCIDENT")
            exact_prior = (
                counts["total"] == expected
                and counts["observer_critical"] == expected
            ) if expected is not None else (
                counts["total"] >= 1
                and counts["observer_critical"] == counts["total"]
            )
            if not exact_prior or counts["other_critical"] != 0:
                fail("V40_RECOVERY_014_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH")
            if scope == RECOVERY_SCOPE_012:
                if await _read_scope012_critical_events(conn) is None:
                    fail("V40_RECOVERY_014_REVIEWED_INCIDENT_ROWS_MISMATCH")

        # Scope 013 is the active predecessor with exactly one reviewed critical
        # incident; its sticky latch remains immutable.
        state013 = await conn.fetchrow(
            """SELECT last_status,last_alert,critical_latched,revision
               FROM public.t100_guardian_incident_state
               WHERE scope_sha256=$1""",
            RECOVERY_SCOPE_013,
        )
        if (
            state013 is None
            or state013["critical_latched"] is not True
            or state013["last_alert"] is not False
            or state013["last_status"] not in (GOOD_STATUS, HISTORIC_CRITICAL)
            or type(state013["revision"]) is not int
            or state013["revision"] < 2
        ):
            fail("V40_RECOVERY_014_OLD_STATE_OR_STICKY_LATCH_CHANGED")
        counts013 = await conn.fetchrow(
            """SELECT
                 COUNT(*) FILTER (WHERE severity='critical')::int AS total,
                 COUNT(*) FILTER (WHERE severity='critical' AND code=$2)
                   ::int AS observer_critical,
                 COUNT(*) FILTER (WHERE severity='critical' AND code<>$2)
                   ::int AS other_critical,
                 COUNT(*) FILTER (WHERE delivered_at IS NULL)::int AS pending
               FROM public.t100_guardian_incident_outbox
               WHERE scope_sha256=$1""",
            RECOVERY_SCOPE_013, HISTORIC_CRITICAL,
        )
        if counts013 is None or any(type(counts013[k]) is not int for k in (
            "total", "observer_critical", "other_critical", "pending",
        )):
            fail("V40_RECOVERY_014_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH")
        if counts013["pending"] != 0:
            fail("V40_RECOVERY_014_DISCORD_PENDING_INCIDENT")
        if (
            counts013["total"] != 1
            or counts013["observer_critical"] != 1
            or counts013["other_critical"] != 0
        ):
            fail("V40_RECOVERY_014_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH")
        if await _read_scope013_critical_events(conn) is None:
            fail("V40_RECOVERY_014_REVIEWED_INCIDENT_ROWS_MISMATCH")

        # The global outbox sequence makes later criticals in ANY scope visible.
        subsequent = await conn.fetchval(
            """SELECT COUNT(*)::int
               FROM public.t100_guardian_incident_outbox
               WHERE severity='critical' AND seq>$1""",
            SCOPE013_REVIEWED_SEQ,
        )
        if type(subsequent) is not int or subsequent != 0:
            fail("V40_RECOVERY_014_SUBSEQUENT_CRITICAL_INCIDENT")

        beats = []
        for n in range(2):
            try:
                beat = await observe(env)
            except Exception:
                fail("V40_RECOVERY_014_SIGNED_GET_FAILED")
            if not _healthy_retired_flat(beat):
                fail("V40_RECOVERY_014_CURRENT_FLAT_LEDGER_NOT_VERIFIED")
            if beat.account_uid_bound is not True:
                fail("V40_RECOVERY_014_ACCOUNT_IDENTITY_NOT_VERIFIED")
            if not _current_identity_flat_verified(beat):
                fail("V40_RECOVERY_014_UNEXPECTED_CURRENT_ACTIVITY")
            beats.append(beat)
            if n == 0:
                await pause(3.0)

        outbox = GuardianIncidentOutbox(conn, scope_sha256=RECOVERY_SCOPE_014)
        state = await outbox.observe(status=AUDIT_STATUS, alert=False)
        if state.critical_latched is not False or state.revision != 1:
            fail("V40_RECOVERY_014_NEW_SCOPE_NOT_CLEAN")
        return (
            RECOVERY_SCOPE_014,
            "NEW_RECOVERY_014_AFTER_REVIEWED_SCOPE013_CRITICAL_AND_TWO_VERIFIED_FLAT",
        )
    except V40GuardianRecovery014Halted:
        raise
    except Exception:
        raise V40GuardianRecovery014Halted(
            "V40_RECOVERY_014_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE"
        ) from None
