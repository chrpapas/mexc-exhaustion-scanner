"""Audited guardian 011 after verified EUL789 historical retirement.

Scope 010 and every older state/outbox row remain sticky and unchanged. A new
scope is created only after explicit operator approval, delivered historical
critical incidents, and TWO fresh independent flat account + immutable ledger
observations which also verify the EUL789 retirement archive. This is an
operational monitoring recovery, never a latch reset, accounting fabrication,
entry permit, exchange mutation or live-trading authorization.
"""
from __future__ import annotations

from hashlib import sha256
from typing import Any, Awaitable, Callable, Mapping

from app.t100_v40_canary_account_guardian import V40CanaryGuardianHeartbeat
from app.t100_live_guardian_incident_outbox import GuardianIncidentOutbox
from app.t100_v40_guardian_recovery_010 import (
    RECOVERY_SCOPE_010,_OLD_SCOPES as _THROUGH_009,
)
from app.t100_v40_guardian_reviewed_generation import (
    AUDIT_STATUS,GOOD_STATUS,HISTORIC_CRITICAL,
)

RECOVERY_SCOPE_011=sha256(
    b"T100_V40_DEDICATED_GUARDIAN_REVIEWED_EUL789_RETIREMENT_2026_12_12_011"
).hexdigest()
ACTIVE_REVIEWED_SCOPE=RECOVERY_SCOPE_011
_OLD_SCOPES=(*_THROUGH_009,(RECOVERY_SCOPE_010,None))


class V40GuardianRecovery011Halted(RuntimeError):
    """Fixed safe code only; never raw SQL, venue or account evidence."""


def _healthy_retired_flat(beat:Any)->bool:
    return (
        type(beat) is V40CanaryGuardianHeartbeat
        and beat.status==
            "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING"
        and beat.monitored_account_flat is True
        and beat.inventory_two_signed_get_bookends is True
        and beat.hedge_mode_verified is True
        and beat.ledger_provenance_verified is True
        and beat.legacy_retirement_archive_verified is True
        and beat.legacy_retirement_failure_predicate==""
        and beat.incident_alert is False
        and beat.entry_allowed is False
        and beat.live_authorization is False
        and beat.mexc_posts==beat.database_writes==0
    )


async def select_eleventh_reviewed_scope(
    conn:Any,*,env:Mapping[str,str],
    observe:Callable[[Mapping[str,str]],Awaitable[V40CanaryGuardianHeartbeat]],
    pause:Callable[[float],Awaitable[Any]],
)->tuple[str,str]:
    """Must run under the durable guardian's exclusive PG singleton."""
    def fail(message:str)->None:
        raise V40GuardianRecovery011Halted(message)
    try:
        if (
            conn is None or not callable(getattr(conn,"fetchrow",None))
            or not callable(observe) or not callable(pause)
            or env.get("T100_V40_GUARDIAN_AUDITED_ROLLOVER")!="true"
            or any(env.get(
                f"T100_V40_GUARDIAN_RECOVERY_{n}_OPERATOR_APPROVED"
            )!="true" for n in ("005","006","007","008","009","010","011"))
        ):
            fail("V40_RECOVERY_011_EXPLICIT_OPERATOR_APPROVAL_MISSING")
        existing=await conn.fetchrow(
            """SELECT last_status,last_alert,critical_latched
               FROM public.t100_guardian_incident_state
               WHERE scope_sha256=$1""",RECOVERY_SCOPE_011,
        )
        if existing is not None:
            if (
                existing["last_status"] not in (
                    AUDIT_STATUS,GOOD_STATUS,HISTORIC_CRITICAL,
                    "OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER",
                    "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL",
                    "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED",
                )
                or type(existing["last_alert"]) is not bool
                or type(existing["critical_latched"]) is not bool
            ):
                fail("V40_RECOVERY_011_EXISTING_SCOPE_UNKNOWN")
            return RECOVERY_SCOPE_011,"EXISTING_RECOVERY_011_SCOPE_STICKY"

        for scope,expected in _OLD_SCOPES:
            state=await conn.fetchrow(
                """SELECT last_status,last_alert,critical_latched,revision
                   FROM public.t100_guardian_incident_state
                   WHERE scope_sha256=$1""",scope,
            )
            if (
                state is None or state["critical_latched"] is not True
                or type(state["revision"]) is not int
                or state["revision"]<(2 if scope==RECOVERY_SCOPE_010 else 3)
            ):
                fail("V40_RECOVERY_011_OLD_STATE_OR_STICKY_LATCH_CHANGED")
            if scope==RECOVERY_SCOPE_010:
                if (
                    state["last_status"] not in (GOOD_STATUS,HISTORIC_CRITICAL)
                    or state["last_alert"] is not (
                        state["last_status"]==HISTORIC_CRITICAL
                    )
                ):
                    fail("V40_RECOVERY_011_OLD_STATE_OR_STICKY_LATCH_CHANGED")
            elif state["last_status"]!=GOOD_STATUS or state["last_alert"] is not False:
                fail("V40_RECOVERY_011_OLD_STATE_OR_STICKY_LATCH_CHANGED")

            counts=await conn.fetchrow(
                """SELECT
                     COUNT(*) FILTER (WHERE severity='critical')::int AS total,
                     COUNT(*) FILTER (WHERE severity='critical' AND code=$2)
                       ::int AS observer_critical,
                     COUNT(*) FILTER (WHERE severity='critical' AND code<>$2)
                       ::int AS other_critical,
                     COUNT(*) FILTER (WHERE delivered_at IS NULL)::int AS pending
                   FROM public.t100_guardian_incident_outbox
                   WHERE scope_sha256=$1""",scope,HISTORIC_CRITICAL,
            )
            if counts is None or any(type(counts[k]) is not int for k in (
                "total","observer_critical","other_critical","pending",
            )):
                fail("V40_RECOVERY_011_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH")
            if counts["pending"]!=0:
                fail("V40_RECOVERY_011_DISCORD_PENDING_INCIDENT")
            exact_prior=(
                counts["total"]==expected
                and counts["observer_critical"]==expected
            ) if expected is not None else (
                counts["total"]>=1
                and counts["observer_critical"]==counts["total"]
            )
            if not exact_prior or counts["other_critical"]!=0:
                fail("V40_RECOVERY_011_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH")

        for n in range(2):
            try:
                beat=await observe(env)
            except Exception:
                fail("V40_RECOVERY_011_SIGNED_GET_FAILED")
            if not _healthy_retired_flat(beat):
                fail("V40_RECOVERY_011_CURRENT_FLAT_RETIREMENT_NOT_VERIFIED")
            if n==0:
                await pause(3.0)
        outbox=GuardianIncidentOutbox(conn,scope_sha256=RECOVERY_SCOPE_011)
        state=await outbox.observe(status=AUDIT_STATUS,alert=False)
        if state.critical_latched is not False or state.revision!=1:
            fail("V40_RECOVERY_011_NEW_SCOPE_NOT_CLEAN")
        return (
            RECOVERY_SCOPE_011,
            "NEW_RECOVERY_011_AFTER_VERIFIED_RETIREMENT_AND_FRESH_FLAT",
        )
    except V40GuardianRecovery011Halted:
        raise
    except Exception:
        raise V40GuardianRecovery011Halted(
            "V40_RECOVERY_011_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE"
        ) from None
