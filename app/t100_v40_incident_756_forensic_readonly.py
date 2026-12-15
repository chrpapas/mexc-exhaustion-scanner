"""Incident-specific read-only V40 reservation/claim forensics.

This observer does not reset a latch, release a slot, read secrets, post to
MEXC, grant a permit, or infer 'no order' merely from empty SQL rows.
It uses an independently READ ONLY, REPEATABLE READ transaction on the
existing narrowly scoped executor runtime pool. Only fixed names/state
codes and aggregate counts are printed: never external_oid, holder_id,
position/order ID, balance, credentials or raw SQL exceptions.
"""
from __future__ import annotations

from typing import Any

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE

# SELECT field lists and relations are compile-time constants. Only the
# integer signal identifier is bound; no dynamic SQL interpolation.
_SLOT_SQL = """
SELECT state FROM public.t100_live_v40_slot_reservations
WHERE signal_id=$1 ORDER BY state LIMIT 3
"""
_INTENT_SQL = """
SELECT state FROM public.t100_live_order_intents
WHERE signal_id=$1 ORDER BY state LIMIT 3
"""
_CLAIM_SQL = """
SELECT state FROM public.t100_live_v40_dispatch_claims
WHERE signal_id=$1 ORDER BY state LIMIT 3
"""
_SPEC_SQL = """
SELECT COUNT(*)::int AS n
FROM public.t100_live_v40_entry_contract_specs
WHERE signal_id=$1
"""
_TAG_CHECKPOINT_SQL = """
SELECT COUNT(*)::int AS n FROM public.t100_live_position_checkpoints
WHERE symbol='TAG_USDT' AND lifecycle_state<>'CLOSED'
"""
_TAG_ACTIVE_SQL = """
SELECT COUNT(*)::int AS n
FROM public.t100_live_v40_slot_reservations
WHERE symbol='TAG_USDT' AND state<>'RELEASED'
"""
_UNRESOLVED_INTENTS_SQL = """
SELECT COUNT(*)::int AS n FROM public.t100_live_order_intents
WHERE state IN ('PREPARED','SUBMITTING','UNKNOWN','REVIEW')
"""
_UNRESOLVED_RESERVATIONS_SQL = """
SELECT COUNT(*)::int AS n FROM public.t100_live_v40_slot_reservations
WHERE state IN ('RESERVED','SUBMITTING','UNKNOWN','ACK','HALTED')
"""
_STATES=frozenset({
    "RESERVED","SUBMITTING","UNKNOWN","RELEASED","PROTECTED","PREPARED",
    "ACK","HALTED","CLOSED","VERIFIED","REVIEW","POST_POSSIBLE_UNRESOLVED",
    "PENDING","COMMITTED","REJECTED","CLAIMED","POSTED",
})


def _safe_states(records:Any)->list[str]:
    states:list[str]=[]
    for row in records:
        value=row["state"]
        states.append(
            value if type(value) is str and value in _STATES else "UNCLASSIFIED"
        )
    return sorted(states)


async def audit_tag756_ledger_readonly(pool:Any)->dict[str,Any]:
    """Inspect immutable evidence for 756; NEVER authorize or reconcile."""
    report:dict[str,Any]={
        "status":"V40_INCIDENT_756_READONLY_UNVERIFIED",
        "signal_id":756,"read_only":True,
        "exchange_posts":0,"database_writes":0,
        "entry_allowed":False,"live_authorization":False,
        "latch_clear_authorized":False,
        "retry_allowed":False,
    }
    if pool is None:
        report["status"]="V40_INCIDENT_756_POOL_UNAVAILABLE"
        return report
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(
                isolation="repeatable_read",readonly=True,
            ):
                ctx=await conn.fetchrow("""
                    SELECT current_user AS role,
                           current_database() AS db,
                           current_setting('transaction_read_only') AS ro,
                           current_setting('transaction_isolation') AS isolation
                """)
                if (
                    ctx is None
                    or ctx["role"]!=TARGET_ROLE
                    or ctx["db"]!=EXPECTED_DATABASE
                    or ctx["ro"]!="on"
                    or ctx["isolation"]!="repeatable read"
                ):
                    report["status"]="V40_INCIDENT_756_DB_READONLY_ROLE_UNVERIFIED"
                    return report
                slot=_safe_states(await conn.fetch(_SLOT_SQL,756))
                intent=_safe_states(await conn.fetch(_INTENT_SQL,756))
                claim=_safe_states(await conn.fetch(_CLAIM_SQL,756))
                specs=await conn.fetchval(_SPEC_SQL,756)
                checkpoints=await conn.fetchval(_TAG_CHECKPOINT_SQL)
                active=await conn.fetchval(_TAG_ACTIVE_SQL)
                unresolved_intents=await conn.fetchval(_UNRESOLVED_INTENTS_SQL)
                unresolved_reservations=await conn.fetchval(
                    _UNRESOLVED_RESERVATIONS_SQL
                )
                counts=(
                    specs,checkpoints,active,unresolved_intents,
                    unresolved_reservations,
                )
                if (
                    any(type(x) is not int or x<0 for x in counts)
                    or len(slot)>3 or len(intent)>3 or len(claim)>3
                ):
                    report["status"]="V40_INCIDENT_756_DB_COUNT_UNVERIFIED"
                    return report
                report.update({
                    "slot_states":slot,
                    "intent_states":intent,
                    "dispatch_claim_states":claim,
                    "entry_contract_spec_count":specs,
                    "tag_open_checkpoint_count":checkpoints,
                    "tag_active_reservation_count":active,
                    "account_unresolved_intent_count":unresolved_intents,
                    "account_unresolved_reservation_count":unresolved_reservations,
                })
                if claim:
                    code="V40_INCIDENT_756_CLAIM_DURABLE_POST_OUTCOME_UNRESOLVED"
                elif intent:
                    code="V40_INCIDENT_756_INTENT_WITHOUT_DISPATCH_CLAIM"
                elif slot:
                    code="V40_INCIDENT_756_RESERVATION_WITHOUT_DISPATCH_CLAIM"
                elif specs:
                    code="V40_INCIDENT_756_CONTRACT_SPEC_WITHOUT_ATTEMPT"
                else:
                    code="V40_INCIDENT_756_NO_ATTEMPT_ROW_FOUND"
                report["status"]=code
    except Exception:
        # Never leak raw SQL/role/database errors or imply absence of a claim.
        report["status"]="V40_INCIDENT_756_READONLY_SQL_FAILED"
    return report


async def run_tag756_forensic_once_from_env(env:Any)->dict[str,Any]:
    """Open GET-only DB connection and close; only when explicitly flagged."""
    if env.get("T100_V40_TAG756_FORENSIC_READONLY")!="true":
        return {
            "status":"V40_INCIDENT_756_FORENSIC_DISABLED",
            "entry_allowed":False,"live_authorization":False,
            "exchange_posts":0,"database_writes":0,
        }
    import asyncpg
    from app.t100_v40_render_real_canary_worker import RUNTIME_DSN
    pool=None
    try:
        pool=await asyncpg.create_pool(
            dsn=env[RUNTIME_DSN],ssl="require",
            min_size=1,max_size=1,timeout=12,command_timeout=12,
            server_settings={"default_transaction_read_only":"on"},
        )
        return await audit_tag756_ledger_readonly(pool)
    except Exception:
        return {
            "status":"V40_INCIDENT_756_FORENSIC_CONNECTION_FAILED",
            "signal_id":756,"entry_allowed":False,
            "live_authorization":False,"exchange_posts":0,
            "database_writes":0,"read_only":True,
        }
    finally:
        if pool is not None:
            await pool.close()
