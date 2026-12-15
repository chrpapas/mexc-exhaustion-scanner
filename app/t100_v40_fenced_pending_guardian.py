"""Read-only proof of exactly one short-lived, fenced V40 pending entry.

A normal SUBMITTING journal row cannot pass the generic empty-journal
witness. This witness is used ONLY by the independent guardian and by
the final, signal-bound order POST guard. It never releases or changes the
journal, authorizes another entry, reads MEXC keys, or sends any order.
An expired attempt, missing/extra claim, expired leader, another slot or
intent, unexpected state, wrong account, or DB error fails closed.

The independent guardian must ALSO have a complete, stable, FLAT full-account
signed-GET bookend. The POST guard must ALSO read a fresh, unlatched durable
guardian and zero pending critical notifications. Neither SQL observation
alone authorizes order placement.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_guardian_ledger_reader import V40_GUARDIAN_READER_ROLE


# No mutable business parameters. The DB transaction snapshots one exact
# tuple and proves there is *no other* active or historical V40 attempt.
# MAX age is 8 seconds from its UPDATE, not from when we observed it. Only the
# separately certified TAG nontrade and exact immutable retirement may coexist
# as history; every other active or historical attempt remains a blocker.
_PENDING_SQL="""
SELECT
    s.signal_id, s.symbol, s.external_oid,
    s.state AS slot_state, i.state AS intent_state,
    i.exchange_order_id AS intent_exchange_order_id,
    c.state AS claim_state,
    c.external_oid AS claim_external_oid,
    c.holder_id AS claim_holder_id,
    c.fencing_token AS claim_fencing_token,
    l.holder_id AS lease_holder_id,
    l.fencing_token AS lease_fencing_token,
    l.lease_expires_at > clock_timestamp() AS lease_current,
    EXTRACT(EPOCH FROM(clock_timestamp()-s.updated_at)) AS slot_age_s,
    EXTRACT(EPOCH FROM(clock_timestamp()-i.updated_at)) AS intent_age_s,
    (SELECT count(*) FROM public.t100_live_v40_slot_reservations)::int AS slot_count,
    (SELECT count(*) FROM public.t100_live_order_intents)::int AS intent_count,
    (SELECT count(*) FROM public.t100_live_v40_dispatch_claims)::int AS claim_count,
    (SELECT count(*)::int
       FROM public.t100_live_order_intents AS previous
       JOIN public.t100_live_v40_slot_reservations AS oldslot
         ON oldslot.signal_id=previous.signal_id
        AND oldslot.symbol=previous.symbol
        AND oldslot.external_oid=previous.external_oid
       WHERE previous.signal_id=756 AND previous.symbol='TAG_USDT'
         AND previous.external_oid='__TAG756_OID__'
         AND previous.state='REVIEW'
         AND previous.failure_reason='__TAG756_ABORT_REASON__'
         AND previous.exchange_order_id IS NULL
         AND oldslot.state='RELEASED'
         AND NOT EXISTS (
           SELECT 1 FROM public.t100_live_v40_dispatch_claims AS oldclaim
            WHERE oldclaim.signal_id=756
         )
         AND NOT EXISTS (
           SELECT 1 FROM public.t100_live_position_checkpoints AS oldcp
            WHERE oldcp.external_oid=previous.external_oid
         )) AS prior_verified_nontrade_count,
    (SELECT count(*)::int
       FROM public.t100_v40_legacy_retirements AS retired
       JOIN public.t100_live_order_intents AS oldintent
         ON oldintent.signal_id=retired.signal_id
        AND oldintent.external_oid=retired.external_oid
       JOIN public.t100_live_v40_slot_reservations AS oldreservation
         ON oldreservation.signal_id=retired.signal_id
        AND oldreservation.external_oid=retired.external_oid
      WHERE oldreservation.state='RELEASED'
        AND oldintent.exchange_order_id IS NULL
        AND (
          (retired.classification='PROVEN_COMPLETED_TRADE'
           AND oldintent.state='CLOSED'
           AND oldintent.failure_reason LIKE 'V40_LEGACY_RETIRED_COMPLETED_TRADE_%')
          OR
          (retired.classification='PROVEN_NONTRADE'
           AND oldintent.state='REVIEW'
           AND oldintent.failure_reason LIKE 'V40_LEGACY_RETIRED_NONTRADE_%')
        )) AS retired_history_count,
    (SELECT count(*)::int
       FROM public.t100_v40_legacy_retirements AS retired
       JOIN public.t100_live_v40_dispatch_claims AS oldclaim
         ON oldclaim.signal_id=retired.signal_id
        AND oldclaim.external_oid=retired.external_oid
      WHERE oldclaim.state='POST_POSSIBLE_UNRESOLVED')
       AS retired_claim_count,
    (SELECT count(*) FROM public.t100_live_position_checkpoints
       WHERE lifecycle_state<>'CLOSED')::int AS checkpoint_count,
    (SELECT count(*) FROM public.t100_live_stop_amendments
       WHERE state<>'VERIFIED')::int AS unresolved_stops,
    (SELECT count(*) FROM public.t100_live_vol30_parents
       WHERE status IN ('ACTIVE','HALTED'))::int AS legacy_parents,
    (SELECT count(*) FROM public.t100_live_vol30_children
       WHERE state IN ('PREPARED','SUBMITTING','UNKNOWN','ACK','PARTIAL','HALTED'))
       ::int AS legacy_children
FROM public.t100_live_v40_slot_reservations AS s
JOIN public.t100_live_order_intents AS i
  ON i.signal_id=s.signal_id AND i.symbol=s.symbol
 AND i.external_oid=s.external_oid
LEFT JOIN public.t100_live_v40_dispatch_claims AS c
  ON c.signal_id=s.signal_id
JOIN public.t100_live_executor_leases AS l
  ON l.lease_name='t100-live-executor'
 AND l.holder_id=s.holder_id AND l.fencing_token=s.fencing_token
WHERE s.state='SUBMITTING' AND i.state='SUBMITTING'
ORDER BY s.signal_id
LIMIT 2
"""


# The sole historical REVIEW is a certified nontrade, never a live slot.
from app.t100_v40_tag756_no_dispatch_abort import EXACT_OID, ABORT_REASON
_PENDING_SQL=_PENDING_SQL.replace("__TAG756_OID__",EXACT_OID).replace(
    "__TAG756_ABORT_REASON__",ABORT_REASON,
)


@dataclass(frozen=True)
class V40FencedPendingProof:
    status:str
    signal_id:int|None=None
    symbol:str|None=None
    exact_pre_post_staged:bool=False
    exact_post_claimed:bool=False
    age_seconds:float|None=None
    read_only:bool=True
    entry_allowed:bool=False
    live_authorization:bool=False
    mexc_posts:int=0
    database_writes:int=0



def classify_verified_pending_rows(
    rows:Any,*,signal_id:int|None=None,
    external_oid:str|None=None,require_claim:bool=False,
)->V40FencedPendingProof:
    """Pure, explicit exact-owner proof; can run in ONE existing DB snapshot."""
    halt=lambda code:V40FencedPendingProof(code)
    if type(rows) not in (list,tuple) or len(rows)!=1:
        return halt("V40_FENCED_PENDING_NOT_UNIQUE")
    r=rows[0]
    if (
        type(r["signal_id"]) is not int
        or r["signal_id"]<=0
        or type(r["symbol"]) is not str
        or not r["symbol"].endswith("_USDT")
        or type(r["external_oid"]) is not str
        or not 8<=len(r["external_oid"])<=128
        or (signal_id is not None and
            r["signal_id"]!=signal_id)
        or (external_oid is not None and
            r["external_oid"]!=external_oid)
        or r["slot_state"]!="SUBMITTING"
        or r["intent_state"]!="SUBMITTING"
        or r["intent_exchange_order_id"] not in (None,"")
        or r["lease_current"] is not True
        or type(r["lease_holder_id"]) is not str
        or not r["lease_holder_id"]
        or type(r["lease_fencing_token"]) is not int
        or r["lease_fencing_token"]<=0
    ):
        return halt("V40_FENCED_PENDING_OWNER_OR_STATE_INVALID")
    try:
        slot_age=float(r["slot_age_s"])
        intent_age=float(r["intent_age_s"])
    except (TypeError,ValueError):
        return halt("V40_FENCED_PENDING_CLOCK_INVALID")
    if not (
        -1<=slot_age<=8 and -1<=intent_age<=8
    ):
        return halt("V40_FENCED_PENDING_EXPIRED")
    claimed=(
        r["claim_state"]=="POST_POSSIBLE_UNRESOLVED"
        and r["claim_external_oid"]==r["external_oid"]
        and r["claim_holder_id"]==r["lease_holder_id"]
        and type(r["claim_fencing_token"]) is int
        and r["claim_fencing_token"]==r["lease_fencing_token"]
    )
    no_claim=(
        r["claim_state"] is None
        and r["claim_external_oid"] is None
        and r["claim_holder_id"] is None
        and r["claim_fencing_token"] is None
    )
    if (
        not (claimed or no_claim)
        or type(r["slot_count"]) is not int
        or type(r["prior_verified_nontrade_count"]) is not int
        or type(r.get("retired_history_count",0)) is not int
        or type(r.get("retired_claim_count",0)) is not int
        or (
            r["slot_count"]==1
            and (r["intent_count"]!=1
                 or r["prior_verified_nontrade_count"]!=0
                 or r.get("retired_history_count",0)!=0)
        )
        or (
            r["slot_count"]==2
            and (r["intent_count"]!=2
                 or r["signal_id"]==756
                 or not (
                     (r["prior_verified_nontrade_count"]==1
                      and r.get("retired_history_count",0)==0)
                     or
                     (r["prior_verified_nontrade_count"]==0
                      and r.get("retired_history_count",0)==1)
                 ))
        )
        or (
            r["slot_count"]==3
            and (r["intent_count"]!=3
                 or r["prior_verified_nontrade_count"]!=1
                 or r.get("retired_history_count",0)!=1)
        )
        or r["slot_count"] not in (1,2,3)
        or type(r["intent_count"]) is not int
        or type(r["claim_count"]) is not int
        or r.get("retired_claim_count",0)!=r.get("retired_history_count",0)
        or r["claim_count"]!=(
            r.get("retired_claim_count",0)+(1 if claimed else 0)
        )
        or any(
            type(r[name]) is not int or r[name]!=0
            for name in (
                "checkpoint_count","unresolved_stops",
                "legacy_parents","legacy_children",
            )
        )
    ):
        return halt("V40_FENCED_PENDING_COMPETING_MUTATION")
    if require_claim and not claimed:
        return halt("V40_FENCED_PENDING_MISSING_DISPATCH_CLAIM")
    return V40FencedPendingProof(
        "V40_FENCED_PENDING_SINGLE_FRESH_CLAIM_OBSERVED"
        if claimed else "V40_FENCED_PENDING_SINGLE_FRESH_STAGED",
        signal_id=r["signal_id"],symbol=r["symbol"],
        exact_pre_post_staged=True,exact_post_claimed=claimed,
        age_seconds=max(slot_age,intent_age),
    )


async def read_fenced_pending_proof(
    pool:Any,*,signal_id:int|None=None,
    external_oid:str|None=None,require_claim:bool=False,
)->V40FencedPendingProof:
    """Never accept a truthy claim without matching an actual DB record."""
    halt=lambda code:V40FencedPendingProof(code)
    if (
        pool is None
        or type(require_claim) is not bool
        or (signal_id is not None and
            (type(signal_id) is not int or signal_id<=0))
        or (external_oid is not None and (
            type(external_oid) is not str or
            not 8<=len(external_oid)<=128
        ))
        or require_claim and (signal_id is None or external_oid is None)
    ):
        return halt("V40_FENCED_PENDING_INPUT_UNVERIFIED")
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(
                isolation="repeatable_read",readonly=True,
            ):
                role=await conn.fetchval("SELECT current_user")
                if (
                    role not in (TARGET_ROLE,V40_GUARDIAN_READER_ROLE)
                    or await conn.fetchval("SELECT current_database()")
                        !=EXPECTED_DATABASE
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_read_only')"
                    )!="on"
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_isolation')"
                    )!="repeatable read"
                ):
                    return halt("V40_FENCED_PENDING_RESTRICTED_ROLE_INVALID")
                # Independent guardian reader must never possess mutation
                # rights, even if the login has inherited additional grants.
                if role==V40_GUARDIAN_READER_ROLE:
                    grants=await conn.fetchval("""
                        SELECT has_table_privilege(
                           current_user,'public.t100_live_order_intents',
                           'INSERT,UPDATE,DELETE,TRUNCATE'
                        )
                    """)
                    if grants is not False:
                        return halt("V40_FENCED_PENDING_GUARDIAN_ROLE_UNSAFE")
                rows=await conn.fetch(_PENDING_SQL)
                return classify_verified_pending_rows(
                    rows,signal_id=signal_id,
                    external_oid=external_oid,require_claim=require_claim,
                )
    except Exception:
        return halt("V40_FENCED_PENDING_SQL_UNAVAILABLE")
