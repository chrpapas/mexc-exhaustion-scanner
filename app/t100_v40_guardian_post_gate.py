"""PostgreSQL-backed last-moment guardian release gate for ONE V40 canary POST.

This does not authorize a trade. It makes a *fresh*, SELECT-only, audited
check against the independent V40 guardian's immutable incident state and
outbox, using the existing least-privileged runtime DB role. The archived
first-generation critical incident is never cleared. Any new critical
incident in the reviewed generation freezes trading permanently until a
separately approved recovery process.

Never accept caller booleans, environment variables, cached heartbeats or
service uptime as substitute evidence. Failed network/DB checks fail shut.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_guardian_recovery_015 import ACTIVE_REVIEWED_SCOPE
from app.t100_v40_guardian_recovery_016 import RECOVERY_SCOPE_016

# The guardian scans at 3-5 seconds. Allow no stale (>15 sec) readiness.
_MAX_AGE_SECONDS=15


@dataclass(frozen=True)
class V40GuardianPostGateEvidence:
    status: str
    state_verified: bool=False
    outbox_verified: bool=False
    guardian_fresh: bool=False
    critical_latch_absent: bool=False
    entry_allowed: bool=False
    live_authorization: bool=False
    mexc_posts: int=0
    database_writes: int=0


class PostgresV40GuardianPostGate:
    """Check live guardian state using the restricted runtime DB connection."""

    def __init__(self,pool:Any,*,reviewed_scope:str=ACTIVE_REVIEWED_SCOPE)->None:
        if pool is None or not callable(getattr(pool,"acquire",None)):
            raise ValueError("V40_GUARDIAN_POST_GATE_POOL_REQUIRED")
        if reviewed_scope not in (ACTIVE_REVIEWED_SCOPE, RECOVERY_SCOPE_016):
            raise ValueError("V40_GUARDIAN_POST_GATE_SCOPE_INVALID")
        self.pool=pool
        self.reviewed_scope=reviewed_scope

    async def verify(
        self,*,signal_id:int|None=None,external_oid:str|None=None,
    )->V40GuardianPostGateEvidence:
        halt=lambda code:V40GuardianPostGateEvidence(code)
        # Without a pinned signal+OID this is the original FLAT standby
        # gate; no generic caller may obtain a pending entry clearance.
        claimed=signal_id is not None or external_oid is not None
        if claimed and (
            type(signal_id) is not int or signal_id<=0
            or type(external_oid) is not str
            or not 8<=len(external_oid)<=128
        ):
            return halt("V40_GUARDIAN_CLAIM_PIN_INVALID_NO_POST")
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction(
                    isolation="repeatable_read",readonly=True,
                ):
                    if (
                        await conn.fetchval("SELECT current_user")!=TARGET_ROLE
                        or await conn.fetchval(
                            "SELECT current_database()"
                        )!=EXPECTED_DATABASE
                        or await conn.fetchval(
                            "SELECT current_setting('transaction_read_only')"
                        )!="on"
                        or await conn.fetchval(
                            "SELECT current_setting('transaction_isolation')"
                        )!="repeatable read"
                    ):
                        return halt("V40_GUARDIAN_POST_GATE_DB_ROLE_INVALID_NO_POST")
                    state=await conn.fetchrow(
                        """SELECT last_status,last_alert,critical_latched,
                           revision,
                           observed_at >= clock_timestamp()
                               - interval '15 seconds' AS fresh,
                           observed_at <= clock_timestamp()
                               + interval '1 second' AS not_future
                           FROM public.t100_guardian_incident_state
                           WHERE scope_sha256=$1""",
                        self.reviewed_scope,
                    )
                    if (
                        state is None
                        or state["last_status"] not in (
                            (
                                "OBSERVER_V40_CANARY_FLAT_DOUBLE_GET",
                                "OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING",
                                "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED",
                            ) if claimed else (
                                "OBSERVER_V40_CANARY_FLAT_DOUBLE_GET",
                                "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED",
                            )
                        )
                        or state["last_alert"] is not False
                        or state["critical_latched"] is not False
                        or type(state["revision"]) is not int
                        or state["revision"]<2
                        or state["fresh"] is not True
                        or state["not_future"] is not True
                    ):
                        return halt(
                            "V40_GUARDIAN_POST_GATE_LATCH_OR_FRESHNESS_HALT"
                        )
                    outbox=await conn.fetchrow(
                        """SELECT
                             COUNT(*) FILTER (
                               WHERE severity='critical'
                             )::int AS critical_total,
                             COUNT(*) FILTER (
                               WHERE delivered_at IS NULL
                             )::int AS pending_total
                           FROM public.t100_guardian_incident_outbox
                           WHERE scope_sha256=$1""",
                        self.reviewed_scope,
                    )
                    if (
                        outbox is None
                        or outbox["critical_total"]!=0
                        or outbox["pending_total"]!=0
                    ):
                        return halt("V40_GUARDIAN_POST_GATE_OUTBOX_HALT")
                    if claimed:
                        # Same restricted, read-only REPEATABLE READ
                        # transaction as guardian and outbox checks.
                        # SQL must prove EXACTLY one active claim, one
                        # own staged intent, current leader, and <=8s age.
                        from app.t100_v40_fenced_pending_guardian import (
                            _PENDING_SQL,classify_verified_pending_rows,
                        )
                        evidence=classify_verified_pending_rows(
                            await conn.fetch(_PENDING_SQL),
                            signal_id=signal_id,external_oid=external_oid,
                            require_claim=True,
                        )
                        if not (
                            evidence.exact_pre_post_staged is True
                            and evidence.exact_post_claimed is True
                        ):
                            return halt(
                                "V40_GUARDIAN_CLAIM_OR_FENCE_UNVERIFIED_NO_POST"
                            )
            return V40GuardianPostGateEvidence(
                status=(
                    "V40_GUARDIAN_POST_GATE_EXACT_CLAIM_UNLATCHED_NONAUTHORIZING"
                    if claimed else
                    "V40_GUARDIAN_POST_GATE_LOGICAL_LIFECYCLE_UNLATCHED_NONAUTHORIZING"
                    if state["last_status"]=="OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED"
                    else "V40_GUARDIAN_POST_GATE_CURRENT_FLAT_UNLATCHED_NONAUTHORIZING"
                ),
                state_verified=True,
                outbox_verified=True,
                guardian_fresh=True,
                critical_latch_absent=True,
            )
        except Exception:
            # Do not emit SQL, connection errors, credentials or raw data.
            return halt("V40_GUARDIAN_POST_GATE_DATABASE_UNAVAILABLE_NO_POST")
