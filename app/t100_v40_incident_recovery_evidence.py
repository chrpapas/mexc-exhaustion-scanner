"""Immutable EUL incident archive. Does not enroll a managed position."""
from dataclasses import asdict
from decimal import Decimal
import hashlib
import json
from typing import Any

from app.t100_v40_eul789_recovery import SIGNAL_ID,SYMBOL,OID,EXACT_SQL,LEASE_READ_SQL,LATCH_SQL,RECOVERY_SCOPE_010
from app.t100_live_durable_recovery import PositionCheckpoint
from app.t100_live_fill_ledger import VerifiedOrderFillSet
from app.t100_live_four_slot_reservations import ACCOUNT_LOCK_SQL
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_live_db_inspect import EXPECTED_DATABASE

def canonical_evidence(*,checkpoint:PositionCheckpoint,fill:VerifiedOrderFillSet,provenance:str)->tuple[str,str]:
    if (type(checkpoint) is not PositionCheckpoint or type(fill) is not VerifiedOrderFillSet
        or provenance not in ("MARKET_OPERATOR_CONFIRMED_API_OMITTED","MARKET_API_VERIFIED")
        or checkpoint.external_oid!=OID or checkpoint.symbol!=SYMBOL or fill.symbol!=SYMBOL
        or checkpoint.position_id!=fill.position_id or checkpoint.exchange_order_id!=fill.order_id
        or checkpoint.contracts!=fill.deal_volume or checkpoint.entry_price!=fill.average_price
        or checkpoint.checkpoint_version!=1 or checkpoint.lifecycle_state!="OPEN"
        or checkpoint.armed is not False or checkpoint.best_profit_pct!=0
        or fill.side!="OPEN_SHORT" or not fill.final_order_fill_history_complete
        or not fill.strategy_fully_filled_order_complete or not fill.fills):
        raise ValueError("INCIDENT_EVIDENCE_IDENTITY_INVALID")
    def serialize(x):
        if isinstance(x,Decimal):return str(x)
        raise TypeError("INCIDENT_EVIDENCE_TYPE_INVALID")
    payload=json.dumps({"signal_id":SIGNAL_ID,"symbol":SYMBOL,"provenance":provenance,
        "live_authorization":False,"managed_checkpoint_persisted":False,
        "checkpoint_candidate":asdict(checkpoint),"verified_entry_fill":asdict(fill)},
        sort_keys=True,separators=(",",":"),default=serialize,allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest(),payload

async def persist_incident_evidence(pool:Any,*,checkpoint:PositionCheckpoint,
                                    fill:VerifiedOrderFillSet,provenance:str)->str:
    digest,payload=canonical_evidence(checkpoint=checkpoint,fill=fill,provenance=provenance)
    async with pool.acquire() as conn:
        async with conn.transaction(isolation="serializable"):
            if (await conn.fetchval("SELECT current_user")!=TARGET_ROLE
                or await conn.fetchval("SELECT current_database()")!=EXPECTED_DATABASE):
                raise ValueError("INCIDENT_ARCHIVE_ROLE_INVALID")
            await conn.execute(ACCOUNT_LOCK_SQL)
            rows=await conn.fetch(EXACT_SQL,SIGNAL_ID,SYMBOL,OID)
            lease=await conn.fetchrow(LEASE_READ_SQL)
            latch=await conn.fetchval(LATCH_SQL,RECOVERY_SCOPE_010)
            if (len(rows)!=1 or not lease or lease["unexpired"] is not False or latch is not True):
                raise ValueError("INCIDENT_ARCHIVE_FENCE_INVALID")
            row=rows[0]
            if (row["claim_state"]!="POST_POSSIBLE_UNRESOLVED" or row["claim_oid"]!=OID
                or row["claim_holder"]!=row["holder_id"] or row["claim_token"]!=row["fencing_token"]
                or row["intent_state"]!="SUBMITTING" or row["slot_state"]!="SUBMITTING"
                or row["exchange_order_id"] is not None
                or Decimal(str(row["volume_contracts"]))!=checkpoint.contracts
                or Decimal(str(row["stop_price"]))!=checkpoint.stop_price):
                raise ValueError("INCIDENT_ARCHIVE_CLAIM_DRIFT")
            previous=await conn.fetchval("""SELECT evidence_sha256
                FROM public.t100_v40_incident_recovery_evidence WHERE signal_id=$1""",SIGNAL_ID)
            if previous is not None:
                if previous!=digest:raise ValueError("INCIDENT_ARCHIVE_IMMUTABLE_DRIFT")
                return "ALREADY_ARCHIVED"
            inserted=await conn.fetchval("""INSERT INTO public.t100_v40_incident_recovery_evidence
                (signal_id,symbol,external_oid,evidence_sha256,evidence)
                VALUES($1,$2,$3,$4,$5::jsonb) RETURNING evidence_sha256""",
                SIGNAL_ID,SYMBOL,OID,digest,payload)
            if inserted!=digest:raise ValueError("INCIDENT_ARCHIVE_INSERT_UNVERIFIED")
            return "ARCHIVED"
