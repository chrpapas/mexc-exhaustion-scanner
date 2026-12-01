"""Audited TAG #756 NO-DISPATCH cancellation, not a fictional completed trade.

This is a one-time compensating SQL state transition, never MEXC POST.
A failed TAG canary committed SUBMITTING slot+intent but never committed
the irreversible dispatch claim. The operator verified no exchange history;
the code must independently repeat TWO complete signed history/account
GET passes immediately before mutating, with frozen order identity.

Existing allowed schema states: slot='RELEASED' and intent='REVIEW' with an
exact, immutable-to-this-implementation 'no dispatch' failure reason. REVIEW
does NOT mean an executed, filled or closed position, and must only be
recognized by a separate exact SQL audit requiring zero exchange claim,
checkpoint, historical trade and all other V40 activity. All original
records remain for audit; no DELETE/TRUNCATE, no signal replay. The old
guardian critical latch is not changed by this module.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any,Mapping
import asyncio

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_live_execution import deterministic_t100_entry_oid
from app.t100_v40_tag756_venue_history_readonly import (
    run_tag756_venue_forensic_once,
)

SIGNAL_ID=756
SYMBOL="TAG_USDT"
ABORT_REASON="V40_ABORTED_BEFORE_DISPATCH_TAG756_NO_MEXC_ORDER_HISTORY"
EXACT_OID=deterministic_t100_entry_oid(SIGNAL_ID,SYMBOL)
_OK_VENUE="V40_TAG756_TWO_SIGNED_HISTORY_AND_ACCOUNT_GETS_EMPTY_READONLY"
_ALLOWED_ROLES=(TARGET_ROLE,)
_ACCOUNT_LOCK="SELECT pg_advisory_xact_lock(10040,31)"


# Exact signal, full-account singleton and immutable dispatch-claim absence.
# READ ONLY consumers use this SAME finite predicate; query returns only
# integers and fixed status state strings, never external IDs to stdout.
ABORTED_CERT_SQL="""
SELECT
    (SELECT COUNT(*)::int FROM public.t100_live_v40_slot_reservations)
      AS slot_total,
    (SELECT COUNT(*)::int FROM public.t100_live_order_intents)
      AS intent_total,
    (SELECT COUNT(*)::int FROM public.t100_live_v40_dispatch_claims)
      AS claim_total,
    (SELECT COUNT(*)::int FROM public.t100_live_position_checkpoints)
      AS checkpoint_total,
    (SELECT COUNT(*)::int FROM public.t100_live_position_checkpoint_revisions)
      AS revision_total,
    (SELECT COUNT(*)::int FROM public.t100_live_stop_amendments
       WHERE state<>'VERIFIED') AS unresolved_stop_total,
    (SELECT COUNT(*)::int FROM public.t100_live_vol30_parents
       WHERE status IN ('ACTIVE','HALTED')) AS legacy_parent_total,
    (SELECT COUNT(*)::int FROM public.t100_live_vol30_children
       WHERE state IN ('PREPARED','SUBMITTING','UNKNOWN','ACK','PARTIAL','HALTED'))
      AS legacy_child_total,
    (SELECT COUNT(*)::int FROM public.t100_live_v40_slot_reservations
       WHERE signal_id=756 AND symbol='TAG_USDT'
         AND external_oid=$1 AND state='RELEASED')
      AS exact_released_slot,
    (SELECT COUNT(*)::int FROM public.t100_live_order_intents
       WHERE signal_id=756 AND symbol='TAG_USDT'
         AND external_oid=$1 AND state='REVIEW'
         AND failure_reason=$2 AND exchange_order_id IS NULL)
      AS exact_reviewed_unsubmitted_intent
"""


@dataclass(frozen=True)
class NoDispatchAbortAudit:
    status:str
    verified:bool=False
    signal_id:int=SIGNAL_ID
    read_only:bool=True
    entry_allowed:bool=False
    live_authorization:bool=False
    retry_tag_allowed:bool=False
    latch_clear_authorized:bool=False
    mexc_posts:int=0
    database_writes:int=0


async def select_verified_tag_abort(conn:Any)->NoDispatchAbortAudit:
    """Call from independently validated READ ONLY transaction only."""
    try:
        x=await conn.fetchrow(ABORTED_CERT_SQL,EXACT_OID,ABORT_REASON)
        if x is None:
            return NoDispatchAbortAudit("V40_TAG756_ABORT_CERT_MISSING")
        counts={
            "slot_total":1,"intent_total":1,"claim_total":0,
            "checkpoint_total":0,"revision_total":0,
            "unresolved_stop_total":0,"legacy_parent_total":0,
            "legacy_child_total":0,"exact_released_slot":1,
            "exact_reviewed_unsubmitted_intent":1,
        }
        if any(type(x[k]) is not int or x[k]!=v for k,v in counts.items()):
            return NoDispatchAbortAudit("V40_TAG756_ABORT_CERT_NOT_EXACT")
        return NoDispatchAbortAudit(
            "V40_TAG756_SINGLE_REVIEWED_ABORT_NO_DISPATCH_CERTIFIED_READONLY",
            verified=True,
        )
    except Exception:
        return NoDispatchAbortAudit("V40_TAG756_ABORT_CERT_QUERY_FAILED")


async def read_verified_tag_abort(pool:Any,*,guardian_role:bool=False)->NoDispatchAbortAudit:
    from app.t100_v40_guardian_ledger_reader import V40_GUARDIAN_READER_ROLE
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(
                isolation="repeatable_read",readonly=True,
            ):
                current_role=await conn.fetchval("SELECT current_user")
                if (
                    current_role!=(
                        V40_GUARDIAN_READER_ROLE if guardian_role else TARGET_ROLE
                    )
                    or await conn.fetchval("SELECT current_database()")
                    !=EXPECTED_DATABASE
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_read_only')"
                    )!="on"
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_isolation')"
                    )!="repeatable read"
                ):
                    return NoDispatchAbortAudit(
                        "V40_TAG756_ABORT_CERT_ROLE_UNVERIFIED"
                    )
                return await select_verified_tag_abort(conn)
    except Exception:
        return NoDispatchAbortAudit("V40_TAG756_ABORT_CERT_CONNECTION_FAILED")


def _venue_proven(report:Any)->bool:
    return (
        type(report) is dict
        and report.get("status")==_OK_VENUE
        and report.get("signal_id")==SIGNAL_ID
        and report.get("symbol")==SYMBOL
        and report.get("signed_two_passes") is True
        and report.get("all_order_states_observed") is True
        and report.get("all_account_positions_and_orders_flat") is True
        and report.get("mexc_posts")==0
        and report.get("database_writes")==0
    )


# Exactly one historical TAG canary, no existing claim or other mutation.
# Holder lease MUST have expired; there can be no concurrent writer on it.
_ABORT_PRECHECK_SQL="""
SELECT
    s.signal_id,s.symbol,s.external_oid,
    s.state AS slot_state,s.holder_id,s.fencing_token,
    i.state AS intent_state,i.exchange_order_id,
    i.failure_reason,
    EXTRACT(EPOCH FROM (clock_timestamp()-s.updated_at)) AS age_s,
    (SELECT COUNT(*)::int FROM public.t100_live_v40_slot_reservations) AS slot_total,
    (SELECT COUNT(*)::int FROM public.t100_live_order_intents) AS intent_total,
    (SELECT COUNT(*)::int FROM public.t100_live_v40_dispatch_claims) AS claim_total,
    (SELECT COUNT(*)::int FROM public.t100_live_position_checkpoints) AS checkpoint_total,
    (SELECT COUNT(*)::int FROM public.t100_live_position_checkpoint_revisions) AS revision_total,
    (SELECT COUNT(*)::int FROM public.t100_live_stop_amendments
       WHERE state<>'VERIFIED') AS unresolved_stop_total,
    (SELECT COUNT(*)::int FROM public.t100_live_vol30_parents
       WHERE status IN ('ACTIVE','HALTED')) AS legacy_parent_total,
    (SELECT COUNT(*)::int FROM public.t100_live_vol30_children
       WHERE state IN ('PREPARED','SUBMITTING','UNKNOWN','ACK','PARTIAL','HALTED'))
       AS legacy_child_total,
    (SELECT lease_expires_at<=clock_timestamp()
       FROM public.t100_live_executor_leases
       WHERE lease_name='t100-live-executor') AS lease_expired
FROM public.t100_live_v40_slot_reservations s
JOIN public.t100_live_order_intents i
  ON i.signal_id=s.signal_id AND i.external_oid=s.external_oid
 AND i.symbol=s.symbol
WHERE s.signal_id=756
FOR UPDATE OF s,i
"""
_UPDATE_SLOT="""
UPDATE public.t100_live_v40_slot_reservations
SET state='RELEASED',updated_at=clock_timestamp()
WHERE signal_id=756 AND symbol='TAG_USDT' AND external_oid=$1
  AND state='SUBMITTING' RETURNING signal_id
"""
_UPDATE_INTENT="""
UPDATE public.t100_live_order_intents
SET state='REVIEW',failure_reason=$2,updated_at=clock_timestamp()
WHERE signal_id=756 AND symbol='TAG_USDT' AND external_oid=$1
  AND state='SUBMITTING' AND exchange_order_id IS NULL
RETURNING signal_id
"""


async def transition_tag756_preclaim_to_reviewed_abort(
    pool:Any,*,signed_venue_evidence:Any,
)->NoDispatchAbortAudit:
    """One all-or-nothing, irreversible-for-this-code compensating SQL tx."""
    if not _venue_proven(signed_venue_evidence):
        return NoDispatchAbortAudit(
            "V40_TAG756_ABORT_SIGNED_MEXC_PROOF_REQUIRED"
        )
    if pool is None:
        return NoDispatchAbortAudit("V40_TAG756_ABORT_DATABASE_POOL_MISSING")
    try:
        async with pool.acquire() as conn:
            # Same exclusive account writer lock as reserve/stage, plus
            # full-row FOR UPDATE and exact absence of dispatch claims.
            async with conn.transaction(isolation="serializable"):
                role=await conn.fetchval("SELECT current_user")
                if (
                    role!=TARGET_ROLE
                    or await conn.fetchval("SELECT current_database()")
                        !=EXPECTED_DATABASE
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_read_only')"
                    )!="off"
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_isolation')"
                    )!="serializable"
                ):
                    return NoDispatchAbortAudit(
                        "V40_TAG756_ABORT_WRITER_ROLE_OR_ISOLATION_INVALID"
                    )
                await conn.execute(_ACCOUNT_LOCK)
                x=await conn.fetchrow(_ABORT_PRECHECK_SQL)
                if x is None:
                    return NoDispatchAbortAudit(
                        "V40_TAG756_ABORT_STAGED_ATTEMPT_MISSING"
                    )
                good=(
                    x["signal_id"]==SIGNAL_ID
                    and x["symbol"]==SYMBOL
                    and x["external_oid"]==EXACT_OID
                    and x["slot_state"]=="SUBMITTING"
                    and x["intent_state"]=="SUBMITTING"
                    and x["exchange_order_id"] is None
                    and x["failure_reason"] is None
                    and type(x["holder_id"]) is str
                    and x["holder_id"]=="v40-first-canary-render-once"
                    and type(x["fencing_token"]) is int
                    and x["fencing_token"]>0
                    and x["lease_expired"] is True
                    and x["age_s"] is not None
                    and float(x["age_s"])>60
                    and all(
                        type(x[k]) is int and x[k]==v
                        for k,v in (
                            ("slot_total",1),("intent_total",1),
                            ("claim_total",0),("checkpoint_total",0),
                            ("revision_total",0),("unresolved_stop_total",0),
                            ("legacy_parent_total",0),("legacy_child_total",0),
                        )
                    )
                )
                if not good:
                    return NoDispatchAbortAudit(
                        "V40_TAG756_ABORT_UNEXPECTED_JOURNAL_OR_FENCE"
                    )
                slot=await conn.fetchval(_UPDATE_SLOT,EXACT_OID)
                intent=await conn.fetchval(
                    _UPDATE_INTENT,EXACT_OID,ABORT_REASON,
                )
                if slot!=SIGNAL_ID or intent!=SIGNAL_ID:
                    raise ValueError("ABORT_UPDATE_COUNTS_INVALID")
                # Verify both terminal rows and permanent ZERO claim
                # in SAME transaction before committing. Any anomaly raises
                # so the whole transaction ROLLS BACK.
                certified=await select_verified_tag_abort(conn)
                if not certified.verified:
                    raise ValueError("ABORT_CANNOT_RECONCILE_AFTER_UPDATE")
        return NoDispatchAbortAudit(
            "V40_TAG756_REVIEWED_ABORT_NO_DISPATCH_COMMITTED",
            verified=True,read_only=False,database_writes=2,
        )
    except Exception:
        return NoDispatchAbortAudit(
            "V40_TAG756_ABORT_ROLLED_BACK_OR_UNVERIFIED"
        )


async def run_tag756_one_shot_abort_from_env(env:Mapping[str,str])->NoDispatchAbortAudit:
    """Operator gated. Fail shut without any DB writes until signed venue pass."""
    if env.get("T100_V40_TAG756_NO_DISPATCH_ABORT_APPROVED")!="true":
        return NoDispatchAbortAudit("V40_TAG756_ABORT_DISABLED")
    if env.get("T100_V40_ACCOUNT_PROFILE")!="DEDICATED_WEB_PILOT":
        return NoDispatchAbortAudit("V40_TAG756_ABORT_WRONG_ACCOUNT_PROFILE")
    venue=await run_tag756_venue_forensic_once(env)
    if not _venue_proven(venue):
        return NoDispatchAbortAudit("V40_TAG756_ABORT_VENUE_PROOF_FAILED")
    import asyncpg
    dsn=env.get("T100_V40_EXECUTOR_RUNTIME_DSN","")
    if type(dsn) is not str or not dsn.startswith(("postgresql://","postgres://")):
        return NoDispatchAbortAudit("V40_TAG756_ABORT_RUNTIME_DSN_INVALID")
    pool=None
    try:
        pool=await asyncpg.create_pool(
            dsn=dsn,ssl="require",min_size=1,max_size=1,
            timeout=12,command_timeout=12,
        )
        result=await asyncio.wait_for(
            transition_tag756_preclaim_to_reviewed_abort(
                pool,signed_venue_evidence=venue,
            ),timeout=35,
        )
        if result.status!="V40_TAG756_REVIEWED_ABORT_NO_DISPATCH_COMMITTED":
            return result
        # Re-read another two signed MEXC bookends AFTER the journal
        # transition; a new account order immediately fails the audit.
        after=await run_tag756_venue_forensic_once(env)
        if not _venue_proven(after):
            return NoDispatchAbortAudit(
                "V40_TAG756_ABORT_COMMITTED_POST_VENUE_STATE_CHANGED_HALT"
            )
        readback=await read_verified_tag_abort(pool)
        if not readback.verified:
            return NoDispatchAbortAudit(
                "V40_TAG756_ABORT_COMMITTED_READBACK_FAILED_HALT"
            )
        return result
    except Exception:
        return NoDispatchAbortAudit(
            "V40_TAG756_ABORT_CONNECTION_OR_TIMEOUT_HALTED"
        )
    finally:
        if pool is not None:
            await pool.close()


# Subsequent real entries retain TAG756's immutable REVIEW record. This
# second read-only proof checks that historical record without requiring
# the *entire account* to contain only one slot and one intent.
_TAG756_RETAINED_HISTORY_SQL = """
SELECT
 (SELECT count(*)::int FROM public.t100_live_order_intents
   WHERE signal_id=756) AS tag_intent_total,
 (SELECT count(*)::int FROM public.t100_live_v40_slot_reservations
   WHERE signal_id=756) AS tag_slot_total,
 (SELECT count(*)::int FROM public.t100_live_v40_dispatch_claims
   WHERE signal_id=756) AS tag_claim_total,
 (SELECT count(*)::int FROM public.t100_live_position_checkpoints
   WHERE external_oid=$1) AS tag_checkpoint_total,
 (SELECT count(*)::int FROM public.t100_live_position_checkpoint_revisions
   WHERE external_oid=$1) AS tag_revision_total,
 (SELECT count(*)::int
   FROM public.t100_live_order_intents AS i
   JOIN public.t100_live_v40_slot_reservations AS s
      ON s.signal_id=i.signal_id AND s.symbol=i.symbol
     AND s.external_oid=i.external_oid
   WHERE i.signal_id=756 AND i.symbol='TAG_USDT'
     AND i.external_oid=$1 AND i.state='REVIEW'
     AND i.failure_reason=$2 AND i.exchange_order_id IS NULL
     AND s.state='RELEASED') AS exact_retained_abort
"""

async def read_tag756_retained_nontrade_history(
    pool:Any,*,guardian_role:bool=False,
)->NoDispatchAbortAudit:
    """Verify *only* the retained TAG nontrade; never permit a new POST."""
    from app.t100_v40_guardian_ledger_reader import V40_GUARDIAN_READER_ROLE
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read",readonly=True):
                role=(
                    V40_GUARDIAN_READER_ROLE if guardian_role else TARGET_ROLE
                )
                if not (
                    await conn.fetchval("SELECT current_user")==role
                    and await conn.fetchval("SELECT current_database()")
                        ==EXPECTED_DATABASE
                    and await conn.fetchval(
                        "SELECT current_setting('transaction_read_only')"
                    )=="on"
                    and await conn.fetchval(
                        "SELECT current_setting('transaction_isolation')"
                    )=="repeatable read"
                ):
                    return NoDispatchAbortAudit(
                        "V40_TAG756_RETAINED_NONTRADE_RESTRICTED_ROLE_REQUIRED"
                    )
                x=await conn.fetchrow(
                    _TAG756_RETAINED_HISTORY_SQL,EXACT_OID,ABORT_REASON,
                )
                expected={
                    "tag_intent_total":1,"tag_slot_total":1,
                    "tag_claim_total":0,"tag_checkpoint_total":0,
                    "tag_revision_total":0,"exact_retained_abort":1,
                }
                if x is None or any(
                    type(x[k]) is not int or x[k]!=v
                    for k,v in expected.items()
                ):
                    return NoDispatchAbortAudit(
                        "V40_TAG756_RETAINED_NONTRADE_HISTORY_NOT_EXACT"
                    )
                return NoDispatchAbortAudit(
                    "V40_TAG756_RETAINED_NO_DISPATCH_NONTRADE_CERTIFIED_READONLY",
                    verified=True,
                )
    except Exception:
        return NoDispatchAbortAudit(
            "V40_TAG756_RETAINED_NONTRADE_HISTORY_SQL_UNAVAILABLE"
        )
