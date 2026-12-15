"""EUL #789 incident recovery: immutable claim + signed GET, SQL-only commit.

Never sends, retries, cancels or amends exchange orders. The critical
guardian latch remains in place. The startup mode does not run the live
entry or exit workers. Recover only the exact original staged fill, with
its full active native market SL and a proven historical flat witness.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
from typing import Any, Mapping

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_live_execution import EntryIntent, deterministic_t100_entry_oid
from app.t100_live_four_slot_attempt_journal import DurableAttemptStage
from app.t100_live_four_slot_dispatch_claim_reader import PostgresFourSlotDispatchClaimReader
from app.t100_live_four_slot_ledger_reader import PostgresFourSlotLedgerReader
from app.t100_live_four_slot_mexc_readonly import _components
from app.t100_live_four_slot_protected_get_evidence import observe_claimed_staged_protection_get_only
from app.t100_live_four_slot_snapshot_coordinator import (
    FourSlotSnapshotCoordinator, FourSlotSnapshotResult, LedgerSnapshot,
    _ledger_digest, _venue_digest,
)
from app.t100_live_leader_fencing import LeaderLease
from app.t100_live_v40_protected_commit import PostgresProtectedV40Commit, ProtectedCommitHalted
from app.t100_v40_tag756_no_dispatch_abort import EXACT_OID as TAG_OID
from app.t100_v40_guardian_recovery_010 import RECOVERY_SCOPE_010

FLAG="T100_V40_EUL789_RECOVERY_ENABLED"
APPROVAL="T100_V40_EUL789_SQL_COMMIT_APPROVED"
SIGNAL_ID=789
SYMBOL="EUL_USDT"
OID=deterministic_t100_entry_oid(SIGNAL_ID,SYMBOL)
MUTATION_FLAGS=(
    "T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED",
    "T100_V40_EMERGENCY_EXIT_ENABLED",
    "T100_V40_FULL_PORTFOLIO_WIRING_ENABLED",
    "T100_V40_FOUR_SLOT_READONLY_WIRING_ENABLED",
    "T100_V40_REAL_SIGNAL_MONITOR_ENABLED",
)
EXACT_SQL="""
SELECT s.signal_id,s.symbol,s.external_oid,s.state AS slot_state,
       s.holder_id,s.fencing_token,s.ledger_sha256,s.inventory_sha256,
       s.snapshot_observed_at,s.modeled_notional_usdt,
       i.state AS intent_state,i.exchange_order_id,
       i.reference_price,i.notional_usdt,i.volume_contracts,i.stop_price,
       c.state AS claim_state,c.holder_id AS claim_holder,
       c.fencing_token AS claim_token,c.external_oid AS claim_oid
FROM public.t100_live_v40_slot_reservations s
JOIN public.t100_live_order_intents i
 ON i.signal_id=s.signal_id AND i.external_oid=s.external_oid
JOIN public.t100_live_v40_dispatch_claims c
 ON c.signal_id=s.signal_id AND c.external_oid=s.external_oid
WHERE s.signal_id=$1 AND s.symbol=$2 AND s.external_oid=$3
 AND i.symbol=s.symbol
"""
COUNTS_SQL="""
SELECT
 (SELECT count(*)::int FROM public.t100_live_v40_slot_reservations) AS slots,
 (SELECT count(*)::int FROM public.t100_live_order_intents) AS intents,
 (SELECT count(*)::int FROM public.t100_live_v40_dispatch_claims) AS claims,
 (SELECT count(*)::int FROM public.t100_live_position_checkpoints) AS checkpoints,
 (SELECT count(*)::int FROM public.t100_live_position_checkpoint_revisions) AS revisions,
 (SELECT count(*)::int FROM public.t100_live_order_fill_sets) AS fill_sets,
 (SELECT count(*)::int FROM public.t100_live_order_fills) AS fills
"""
LEASE_READ_SQL="""
SELECT fencing_token,lease_expires_at>clock_timestamp() AS unexpired
FROM public.t100_live_executor_leases WHERE lease_name='t100-live-executor'
"""
LATCH_SQL="""
SELECT critical_latched FROM public.t100_guardian_incident_state
WHERE scope_sha256=$1
"""

def report(status:str,**extra:Any)->dict[str,Any]:
    return dict(status=status,signal_id=SIGNAL_ID,symbol=SYMBOL,
                mexc_posts=0,entry_allowed=False,live_authorization=False,
                guardian_latch_reset=False,**extra)

def config_valid(env:Mapping[str,str])->bool:
    return (
        env.get(FLAG)=="true"
        and env.get("T100_V40_ACCOUNT_PROFILE")=="DEDICATED_WEB_PILOT"
        and all(env.get(k)!="true" for k in MUTATION_FLAGS)
        and env.get(APPROVAL,"false") in ("true","false")
    )

def reconstruct_historical_witness(snap:LedgerSnapshot,row:Mapping[str,Any]):
    """Reconstruct ONLY the pre-attempt digest committed by the old fence."""
    if (type(snap) is not LedgerSnapshot or snap.readonly_repeatable_read is not True
        or snap.checkpoints or snap.revisions or snap.stop_amendments
        or len(snap.intents)!=2):
        raise ValueError("EUL789_PRE_LEDGER_TOPOLOGY_INVALID")
    tag=[x for x in snap.intents if x.get("external_oid")==TAG_OID
         and x.get("symbol")=="TAG_USDT" and x.get("state")=="REVIEW"
         and x.get("exchange_order_id") is None]
    eul=[x for x in snap.intents if x.get("external_oid")==OID
         and x.get("symbol")==SYMBOL and x.get("state")=="SUBMITTING"
         and x.get("exchange_order_id") is None]
    if len(tag)!=1 or len(eul)!=1:
        raise ValueError("EUL789_PRE_LEDGER_IDENTITY_INVALID")
    historical=LedgerSnapshot([],[],tag,[],True)
    h=_ledger_digest(historical)
    flat_hash=_venue_digest([],[])
    if row["ledger_sha256"]!=h or row["inventory_sha256"]!=flat_hash:
        raise ValueError("EUL789_ORIGINAL_RESERVATION_HASH_MISMATCH")
    return FourSlotSnapshotResult("FLAT_OBSERVED_NONAUTHORIZING",
           ledger_hash=h,critical_inventory_hash=flat_hash)

async def _read_sql(pool:Any):
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="repeatable_read",readonly=True):
            if (
                await conn.fetchval("SELECT current_user")!=TARGET_ROLE
                or await conn.fetchval("SELECT current_database()")!=EXPECTED_DATABASE
                or await conn.fetchval("SELECT current_setting('transaction_read_only')")!="on"
                or await conn.fetchval("SELECT current_setting('transaction_isolation')")!="repeatable read"
            ):
                raise ValueError("EUL789_RESTRICTED_CONTEXT_REQUIRED")
            rows=await conn.fetch(EXACT_SQL,SIGNAL_ID,SYMBOL,OID)
            counts=await conn.fetchrow(COUNTS_SQL)
            lease=await conn.fetchrow(LEASE_READ_SQL)
            latch=await conn.fetchval(LATCH_SQL,RECOVERY_SCOPE_010)
            return [dict(x) for x in rows],dict(counts),dict(lease) if lease else None,latch

async def recover_once(*,pool:Any,signed_get:Any,commit_approved:bool)->dict[str,Any]:
    if type(commit_approved) is not bool or hasattr(signed_get,"_private_post"):
        return report("V40_EUL789_RECOVERY_CAPABILITY_INVALID",database_writes=0)
    stage="SQL_READ"
    try:
        rows,counts,current_lease,latch=await _read_sql(pool)
        if len(rows)!=1:
            return report("V40_EUL789_EXACT_CLAIM_UNAVAILABLE",database_writes=0,
                          exact_claim_rows=len(rows),counts=counts)
        row=rows[0]
        if (
            row["signal_id"]!=SIGNAL_ID or row["symbol"]!=SYMBOL or row["external_oid"]!=OID
            or row["claim_state"]!="POST_POSSIBLE_UNRESOLVED"
            or row["claim_oid"]!=OID or row["claim_holder"]!=row["holder_id"]
            or row["claim_token"]!=row["fencing_token"]
            or type(row["holder_id"]) is not str or not row["holder_id"]
            or type(row["fencing_token"]) is not int or row["fencing_token"]<=0
            or latch is not True
        ):
            return report("V40_EUL789_EXACT_FENCE_OR_LATCH_UNVERIFIED",database_writes=0,
                          counts=counts)
        ledger=PostgresFourSlotLedgerReader(pool)
        proof=await ledger.audit_tag756_retained_nontrade_history()
        if proof.verified is not True:
            return report("V40_EUL789_RETAINED_TAG_PROOF_FAILED",database_writes=0)
        venue,completeness=_components(signed_get)
        coordinator=FourSlotSnapshotCoordinator(ledger=ledger,venue=venue,completeness=completeness)
        # Idempotent readback on later service restarts: no second commit.
        if row["intent_state"]=="ACK" and row["slot_state"]=="PROTECTED":
            stage="ALREADY_COMMITTED_READBACK"
            snap=await coordinator.inspect()
            ok=(snap.status=="NONFLAT_PROVENANCE_MATCHED_NONAUTHORIZING"
                and snap.occupied_slots==1 and snap.recovery is not None
                and len(snap.recovery.recovered)==1
                and snap.recovery.recovered[0].symbol==SYMBOL)
            return report("V40_EUL789_ALREADY_COMMITTED_VERIFIED" if ok else
                          "V40_EUL789_ALREADY_COMMITTED_READBACK_UNVERIFIED",
                          database_writes=0,checkpoint_verified=ok,snapshot_status=snap.status)
        if (
            row["intent_state"]!="SUBMITTING" or row["slot_state"]!="SUBMITTING"
            or row["exchange_order_id"] is not None
            or counts!={"slots":2,"intents":2,"claims":1,"checkpoints":0,
                       "revisions":0,"fill_sets":0,"fills":0}
            or not current_lease or current_lease["unexpired"] is not False
            or current_lease["fencing_token"]<row["fencing_token"]
        ):
            return report("V40_EUL789_STAGED_TOPOLOGY_OR_LEASE_UNVERIFIED",
                          database_writes=0,counts=counts,
                          intent_state=row["intent_state"] if row["intent_state"] in
                          ("SUBMITTING","UNKNOWN","REVIEW","ACK","CLOSED") else "OTHER",
                          slot_state=row["slot_state"] if row["slot_state"] in
                          ("SUBMITTING","UNKNOWN","HALTED","PROTECTED","RELEASED","ACK") else "OTHER",
                          active_lease=bool(current_lease and current_lease["unexpired"]))
        stage="HISTORICAL_WITNESS"
        snap=await ledger.read_snapshot()
        pre=reconstruct_historical_witness(snap,row)
        values=[Decimal(str(row[k])) for k in ("reference_price","notional_usdt","volume_contracts","stop_price")]
        if any(not x.is_finite() or x<=0 for x in values):
            return report("V40_EUL789_INTENT_NUMERIC_INVALID",database_writes=0)
        intent=EntryIntent(SIGNAL_ID,SYMBOL,*values,OID)
        if values[1]>Decimal(str(row["modeled_notional_usdt"])):
            return report("V40_EUL789_INTENT_EXCEEDS_ORIGINAL_RESERVATION",database_writes=0)
        original_lease=LeaderLease("t100-live-executor",row["holder_id"],row["fencing_token"],30)
        attempt=DurableAttemptStage(SIGNAL_ID,OID)
        claims=PostgresFourSlotDispatchClaimReader(pool)
        stage="SIGNED_POSITION_AND_FILL_GET"
        if await venue.probe.raw_position_mode()!=1:
            return report("V40_EUL789_HEDGE_MODE_UNVERIFIED",database_writes=0)
        # Only GET reads may be retried. No entry/close/stop transport exists.
        prepared=None
        for n in range(3):
            prepared=await observe_claimed_staged_protection_get_only(
                stages=(attempt,),intents=(intent,),pre_attempt_witness=pre,
                claim_reader=claims,venue=venue,completeness=completeness,
            )
            if (
                prepared.status=="PROTECTED_GET_BATCH_PREPARED_NONAUTHORIZING"
                and prepared.dispatch_claims_verified is True
                and prepared.two_bookends_equal is True
                and prepared.prepared_batch is not None
            ):
                break
            if n<2:
                await asyncio.sleep(1)
        if not (
            prepared and prepared.status=="PROTECTED_GET_BATCH_PREPARED_NONAUTHORIZING"
            and prepared.dispatch_claims_verified is True
            and prepared.two_bookends_equal is True
            and prepared.prepared_batch is not None
        ):
            return report("V40_EUL789_SIGNED_PROTECTED_FILL_NOT_CERTIFIED",
                          database_writes=0,protection_status=prepared.status if prepared else "NO_RESULT",
                          drift_components=list(getattr(prepared,"drift_components",())))
        if await venue.probe.raw_position_mode()!=1:
            return report("V40_EUL789_HEDGE_MODE_CHANGED",database_writes=0)
        fresh=datetime.now(timezone.utc)
        if not commit_approved:
            return report("V40_EUL789_PROTECTED_FILL_PREPARED_READONLY",database_writes=0,
                          exact_claim_verified=True,full_native_stop_verified=True)
        stage="ATOMIC_CHECKPOINT_COMMIT"
        try:
            commit=await PostgresProtectedV40Commit(pool).persist_eul789_recovery(
                batch=prepared.prepared_batch,pre_attempt_witness=pre,
                original_claim_lease=original_lease,reservation_observed_at=row["snapshot_observed_at"],
                protection_observed_at=fresh,
            )
        except ProtectedCommitHalted as error:
            code=error.args[0] if len(error.args)==1 else None
            # Internal fixed codes only. Never raw database or venue errors.
            safe=code if type(code) is str and code.isascii() and code.replace("_","").isalnum() and code.upper()==code and len(code)<100 else "UNCLASSIFIED"
            return report("V40_EUL789_SQL_COMMIT_NOT_VERIFIED",database_writes=None,commit_status=safe)
        if commit.status!="V40_PROTECTED_RECORDS_ATOMICALLY_PERSISTED_NONAUTHORIZING" or commit.entries_committed!=1 or commit.db_atomic_commit_observed is not True:
            return report("V40_EUL789_SQL_COMMIT_RESULT_UNVERIFIED",database_writes=None)
        stage="INDEPENDENT_POST_COMMIT_READBACK"
        check=await coordinator.inspect()
        ok=(check.status=="NONFLAT_PROVENANCE_MATCHED_NONAUTHORIZING"
            and check.occupied_slots==1 and check.recovery is not None
            and len(check.recovery.recovered)==1
            and check.recovery.recovered[0].symbol==SYMBOL)
        return report("V40_EUL789_CHECKPOINT_RECOVERED_VERIFIED" if ok else
                      "V40_EUL789_COMMITTED_READBACK_UNVERIFIED",
                      database_writes="ATOMIC_FILL_CHECKPOINT_COMMIT",
                      checkpoint_verified=ok,snapshot_status=check.status,
                      full_native_stop_verified=True)
    except Exception:
        return report("V40_EUL789_RECOVERY_BLOCKED",database_writes=None if stage in
                      ("ATOMIC_CHECKPOINT_COMMIT","INDEPENDENT_POST_COMMIT_READBACK") else 0,
                      failure_stage=stage)

async def run_recovery_worker(env:Mapping[str,str],*,hold:bool=True)->int:
    if not config_valid(env):
        print(json.dumps(report("V40_EUL789_RECOVERY_CONFIG_INVALID",database_writes=0)),flush=True)
        return 2
    import asyncpg
    import httpx
    from app.t100_live_guardian_readonly_once import GetOnlyMexcTransport
    pool=None
    try:
        pool=await asyncpg.create_pool(dsn=env["T100_V40_EXECUTOR_RUNTIME_DSN"],
                ssl="require",min_size=1,max_size=1,timeout=12,command_timeout=15)
        async with httpx.AsyncClient(base_url=GetOnlyMexcTransport.BASE_URL,
                trust_env=False,follow_redirects=False,timeout=httpx.Timeout(8.0)) as client:
            signed=GetOnlyMexcTransport(client,api_key=env["MEXC_API_KEY"],
                                        api_secret=env["MEXC_API_SECRET"])
            outcome=await asyncio.wait_for(recover_once(pool=pool,signed_get=signed,
                       commit_approved=env.get(APPROVAL)=="true"),timeout=150)
    except Exception:
        outcome=report("V40_EUL789_RECOVERY_CONNECTION_OR_TIMEOUT",database_writes=None)
    finally:
        if pool is not None:
            await pool.close()
    print(json.dumps(outcome,sort_keys=True),flush=True)
    # Hold instead of restarting and re-entering another worker. A later
    # deployment may select a different explicitly approved mode.
    while hold:
        await asyncio.sleep(60)
    return 0
