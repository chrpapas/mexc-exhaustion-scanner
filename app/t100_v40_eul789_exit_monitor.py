"""EUL #789 incident observation and frozen exit-policy shadow.

Read-only SQL pools and signed GET-only transport, plus optional isolated incident archive. No position adoption,
checkpoint write, exchange mutation, guardian reset or entry authorization.
Replay only consecutive completed scanner Min30 bars from the exact fill.
Stop at the first modeled action requiring real exchange readback: never
pretend that an unsubmitted trailing amendment or close has taken place.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime,timezone
from decimal import Decimal as D
import json
import time
from typing import Any,Mapping

from app.t100_v40_eul789_recovery import (
    SYMBOL,OID,SIGNAL_ID,MUTATION_FLAGS,_read_sql,
)
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_live_four_slot_snapshot_coordinator import _venue_digest,_hash_rows
from app.t100_live_fill_ledger import build_verified_order_fill_set
from app.t100_live_native_stop_execution_audit import assess_native_short_market_stop_row
from app.t100_v40_unreleased_exit_policy import (
    V40ExitCheckpoint,V40CompletedBar,propose_next_completed_bar,
    V40ExitPolicyHalted,BAR_SECONDS,
)
from app.t100_v40_owned_completed_bar_reader import (
    PostgresV40OwnedBarReader,_bar_from_scanner_row,
)
from app.t100_live_v40_stage2_source import RESTRICTED_V40_SIGNAL_READER_ROLE
from app.t100_200_strategy import STOP_PCT,TRAIL_ACTIVATION_PCT,TRAIL_GAP_PCT

FLAG="T100_V40_EUL789_EXIT_MONITOR_ENABLED"

def valid_config(env:Mapping[str,str])->bool:
    return (env.get(FLAG)=="true"
        and env.get("T100_V40_ACCOUNT_PROFILE")=="DEDICATED_WEB_PILOT"
        and env.get("T100_V40_EUL789_RECOVERY_ENABLED")!="true"
        and env.get("T100_V40_EUL789_SQL_COMMIT_APPROVED")!="true"
        and all(env.get(k)!="true" for k in MUTATION_FLAGS))

def report(status:str,**kw)->dict:
    return dict(status=status,signal_id=SIGNAL_ID,symbol=SYMBOL,
        shadow_only=True,entry_allowed=False,live_authorization=False,
        database_writes=(1 if kw.get("incident_archive_status")=="ARCHIVED" else
                         None if kw.get("incident_archive_status")=="ARCHIVE_FAILED_OR_UNVERIFIED" else 0),
        mexc_posts=0,guardian_latch_reset=False,
        actual_exit_management_active=False,
        stop_pct=STOP_PCT,trail_activation_pct=TRAIL_ACTIVATION_PCT,
        trail_gap_percentage_points=TRAIL_GAP_PCT,**kw)

def operator_market_observation(*,open_stops:list,listed_stop:dict,
        symbol:str,position_id:str,quantity:D,stop_price:D,entry_order_id:str)->str:
    """EUL #789 screenshot: operator-confirmed market type, not API proof.

    Strictly shadow-only. Never substitute the synthetic value into raw
    venue rows, a protected checkpoint, or a mutation authorization.
    """
    if symbol!=SYMBOL or len(open_stops)!=2 or type(listed_stop) is not dict:
        return "UNVERIFIED"
    rows=[*open_stops,listed_stop]
    if any(type(s) is not dict for s in rows):
        return "UNVERIFIED"
    if len({str(s.get("id")) for s in rows})!=1:
        return "UNVERIFIED"
    if any("stopLossType" in s and (type(s["stopLossType"]) is not int or s["stopLossType"]!=0) for s in rows):
        return "CONTRADICTORY_TYPE"
    try:
        if any(positive(s.get("stopLossPrice"))!=stop_price for s in rows):
            return "UNVERIFIED"
        # Check remaining native-stop fields independently without changing
        # signed source records. This is a hypothetical audit for monitoring.
        checks=[assess_native_short_market_stop_row(
            stop={**s,"stopLossType":0},symbol=symbol,position_id=position_id,
            position_quantity=quantity,maximum_short_stop_price=stop_price,
            verified_filled_entry_order_id=entry_order_id) for s in rows]
        if not all(a.active_native_full_volume_market_sl_observed for a in checks):
            return "OTHER_STOP_FIELDS_UNVERIFIED"
    except Exception:
        return "UNVERIFIED"
    return "MARKET_OPERATOR_CONFIRMED_API_OMITTED" if any("stopLossType" not in s for s in rows) else "MARKET_API_VERIFIED"

def positive(x:Any)->D:
    if x is None or type(x) is bool:raise ValueError("INVALID_NUMBER")
    d=D(str(x))
    if not d.is_finite() or d<=0:raise ValueError("INVALID_NUMBER")
    return d

def prepare_operator_checkpoint_candidate(*,order:dict,position:dict,stop:dict,
        fill_set,operator_observation:str,volume:D,intended_stop:D):
    """Reconstruct the actual version-1 row for review, not SQL persistence.

    Keep operator-confirmed stop provenance explicit, and never call the
    protected batch commit path with an inferred exchange field.
    """
    from app.t100_live_checkpoint_journal import (
        build_initial_checkpoint,validate_checkpoint_transition,ENTRY_PROTECTED)
    if operator_observation not in ("MARKET_OPERATOR_CONFIRMED_API_OMITTED","MARKET_API_VERIFIED"):
        raise ValueError("OPERATOR_STOP_OBSERVATION_UNVERIFIED")
    if (order.get("externalOid")!=OID or order.get("symbol")!=SYMBOL
        or position.get("symbol")!=SYMBOL or position.get("openType")!=2
        or position.get("leverage")!=1):
        raise ValueError("RECOVERY_POSITION_IDENTITY_INVALID")
    candidate=build_initial_checkpoint(
        intent={"symbol":SYMBOL,"external_oid":OID,"exchange_order_id":str(order["orderId"]),
                "volume_contracts":volume,"stop_price":intended_stop,"state":"ACK"},
        order=order,position=position,stop=stop)
    validate_checkpoint_transition(None,candidate,reason=ENTRY_PROTECTED)
    if (fill_set.side!="OPEN_SHORT" or not fill_set.strategy_fully_filled_order_complete
        or fill_set.symbol!=candidate.symbol or fill_set.order_id!=candidate.exchange_order_id
        or fill_set.position_id!=candidate.position_id
        or fill_set.deal_volume!=candidate.contracts
        or fill_set.average_price!=candidate.entry_price
        or not fill_set.fills or candidate.stop_price!=intended_stop):
        raise ValueError("RECOVERY_CHECKPOINT_FILL_DRIFT")
    filled_ms=max(f.timestamp_ms for f in fill_set.fills)
    policy=V40ExitCheckpoint(candidate.position_id,candidate.symbol,candidate.entry_price,
                             (filled_ms+999)//1000,candidate.stop_price)
    policy.validate()
    return candidate,policy

def policy_replay(cp:V40ExitCheckpoint,bars:list[V40CompletedBar],*,tick:D,now_ts:int)->dict:
    processed=0
    for b in bars:
        try:
            decision=propose_next_completed_bar(cp,b,price_tick=tick,now_ts=now_ts)
        except V40ExitPolicyHalted as e:
            return dict(policy_status=str(e),completed_bars_processed=processed,
                        first_action_bar_open_ts=b.open_ts,
                        best_profit_pct=str(cp.best_profit_pct),
                        trail_armed=cp.trail_armed)
        processed+=1
        if decision.status!="KEEP_VERIFIED_NATIVE_STOP":
            return dict(policy_status=decision.status,completed_bars_processed=processed,
                        first_action_bar_open_ts=b.open_ts,
                        best_profit_pct=str(decision.observed_best_profit_pct),
                        trail_armed=(decision.proposed_checkpoint.trail_armed
                                     if decision.proposed_checkpoint else cp.trail_armed),
                        modeled_stop=str(decision.proposed_native_stop_price)
                            if decision.proposed_native_stop_price is not None else None,
                        modeled_exit_price=str(decision.model_exit_price)
                            if decision.model_exit_price is not None else None,
                        requires_real_exchange_readback=True)
        cp=decision.proposed_checkpoint
    return dict(policy_status="KEEP_VERIFIED_NATIVE_STOP" if processed else "WAIT_FIRST_COMPLETE_POST_FILL_MIN30",
                completed_bars_processed=processed,best_profit_pct=str(cp.best_profit_pct),
                trail_armed=cp.trail_armed,requires_real_exchange_readback=False)

def parse_public_bars(payload:Any,*,due:list[int],now_ts:int)->list[V40CompletedBar]:
    """Exact completed trade-price Min30 series; no mark/index or gap filling."""
    if type(payload) is not dict or payload.get("success") is not True:
        raise ValueError("PUBLIC_MIN30_API_REJECTED")
    data=payload.get("data")
    fields=("time","open","high","low","close")
    if type(data) is not dict or any(type(data.get(k)) is not list for k in fields):
        raise ValueError("PUBLIC_MIN30_ARRAYS_INVALID")
    if len({len(data[k]) for k in fields})!=1 or len(data["time"])>100:
        raise ValueError("PUBLIC_MIN30_ARRAY_LENGTH_INVALID")
    by_open={}
    for t,o,h,l,c in zip(*(data[k] for k in fields)):
        if type(t) is not int or t%BAR_SECONDS or t in by_open:
            raise ValueError("PUBLIC_MIN30_TIMESTAMP_INVALID")
        by_open[t]=(o,h,l,c)
    if any(t not in by_open for t in due):
        raise ValueError("PUBLIC_MIN30_GAP")
    bars=[]
    for t in due:
        if t+BAR_SECONDS+8>now_ts:
            raise ValueError("PUBLIC_MIN30_NOT_FINAL")
        bar=V40CompletedBar(t,*(positive(v) for v in by_open[t]))
        bar.validate(now_ts)
        bars.append(bar)
    return bars

async def read_public_bars(public,*,due:list[int],now_ts:int)->list[V40CompletedBar]:
    async def one():
        r=await public.get("/api/v1/contract/kline/"+SYMBOL,
            params={"interval":"Min30","start":due[0],"end":due[-1]+BAR_SECONDS-1})
        r.raise_for_status()
        return parse_public_bars(r.json(),due=due,now_ts=now_ts)
    first=await one()
    second=await one()
    if first!=second:
        raise ValueError("PUBLIC_MIN30_BOOKEND_DRIFT")
    return second

def compare_completed_bar_sources(scanner_bars:list[V40CompletedBar],
                                  public_bars:list[V40CompletedBar])->dict:
    """Exact timestamp and OHLC comparison, never aggregate-profit parity."""
    if len(scanner_bars)!=len(public_bars) or not scanner_bars:
        raise ValueError("SCANNER_PUBLIC_MIN30_WINDOW_MISMATCH")
    mismatch=[]
    for a,b in zip(scanner_bars,public_bars):
        if a!=b:
            fields=[name for name in ("open_ts","open","high","low","close")
                    if getattr(a,name)!=getattr(b,name)]
            mismatch.append({"open_ts":a.open_ts,"fields":fields})
    return dict(scanner_public_parity_verified=not mismatch,
                scanner_public_bars_compared=len(scanner_bars),
                scanner_public_mismatch_count=len(mismatch),
                scanner_public_first_mismatch=mismatch[0] if mismatch else None)

async def _frame(probe):
    p=await probe.raw_open_positions()
    s=await probe.raw_open_stops()
    order=await probe.raw_order_by_external_oid(SYMBOL,OID)
    deals=[]
    if isinstance(order,dict):
        oid=str(order.get("orderId",""))
        if oid.isascii() and oid.isdecimal() and int(oid)>0:
            deals=await probe.raw_order_deal_details(oid)
    return p,s,order,deals

async def observe(*,runtime,scanner,probe,public,now_ts:int,archive_pool=None)->dict:
    stage="SIGNED_SQL_CLAIM"
    info={}
    try:
        rows,counts,lease,latch=await _read_sql(runtime)
        if len(rows)!=1 or latch is not True or lease is None or lease["unexpired"] is not False:
            return report("V40_EUL789_MONITOR_CLAIM_OR_FENCE_UNVERIFIED")
        row=rows[0]
        if (
            row["signal_id"]!=SIGNAL_ID or row["symbol"]!=SYMBOL
            or row["external_oid"]!=OID or row["claim_oid"]!=OID
            or row["claim_state"]!="POST_POSSIBLE_UNRESOLVED"
            or row["claim_holder"]!=row["holder_id"] or row["claim_token"]!=row["fencing_token"]
            or row["intent_state"] not in ("SUBMITTING","ACK")
            or row["slot_state"] not in ("SUBMITTING","PROTECTED")
        ):
            return report("V40_EUL789_MONITOR_EXACT_CLAIM_INVALID")
        stage="SIGNED_ACCOUNT"
        first=await _frame(probe)
        second=await _frame(probe)
        p,s,o,d=second
        if not p:
            return report("V40_EUL789_POSITION_NOT_OBSERVED_RECONCILIATION_REQUIRED",
                          account_position_count=0,account_stop_count=len(s))
        if len(p)!=1 or p[0].get("symbol")!=SYMBOL:
            return report("V40_EUL789_UNEXPECTED_ACCOUNT_INVENTORY",
                          account_position_count=len(p),account_stop_count=len(s))
        pos=p[0]; pid=str(pos.get("positionId",""))
        entry=positive(pos["holdAvgPrice"]); qty=positive(pos["holdVol"])
        info=dict(position_observed=True,entry_price=str(entry),contracts=str(qty),
                  position_direction="SHORT" if pos.get("positionType")==2 else "UNVERIFIED",
                  margin_mode="CROSS" if pos.get("openType")==2 else "UNVERIFIED",
                  leverage=pos.get("leverage"),account_stop_count=len(s),
                  position_checkpoint_present=counts["checkpoints"]==1)
        # Expose observed PnL as a changing exchange field, not immutable proof.
        pnl=pos.get("unRealizedPnl")
        if pnl is not None:
            n=D(str(pnl))
            if n.is_finite():info["unrealized_pnl_usdt"]=str(n)
        matching=[x for x in s if str(x.get("positionId"))==pid and x.get("symbol")==SYMBOL]
        if len(matching)==1:
            info["observed_native_stop_price"]=str(positive(matching[0]["stopLossPrice"]))
        if (
            _venue_digest(first[0],first[1])!=_venue_digest(p,s)
            or not isinstance(o,dict) or not isinstance(first[2],dict)
            or _hash_rows({"order":[first[2]],"deals":first[3]})!=_hash_rows({"order":[o],"deals":d})
        ):
            return report("V40_EUL789_MONITOR_BOOKEND_DRIFT",**info)
        stage="ENTRY_FILL"
        if (
            pos.get("positionType")!=2 or pos.get("openType")!=2
            or pos.get("state")!=1 or pos.get("leverage")!=1
            or o.get("externalOid")!=OID or o.get("symbol")!=SYMBOL
            or str(o.get("positionId"))!=pid or o.get("side")!=3 or o.get("state")!=3
            or positive(o["dealVol"])!=qty or qty!=positive(row["volume_contracts"])
            or positive(o["dealAvgPrice"])!=entry
        ):
            return report("V40_EUL789_MONITOR_EXACT_FILL_IDENTITY_UNVERIFIED",**info)
        info["exact_order_position_match"]=True
        try:
            fill=build_verified_order_fill_set(order_id=str(o["orderId"]),order=o,fills=d)
        except Exception as error:
            code=str(error)
            if not code.isascii() or not code.replace("_","").isalnum() or code.upper()!=code or len(code)>100:
                code="FILL_SET_UNVERIFIED"
            return report("V40_EUL789_MONITOR_FILL_DETAILS_UNVERIFIED",fill_status=code,**info)
        info["verified_fill_count"]=len(fill.fills)
        info["fill_history_verified"]=True
        intended=positive(row["stop_price"])
        if len(matching)!=1:
            return report("V40_EUL789_MONITOR_NATIVE_STOP_NOT_UNIQUE",**info)
        audits=[]
        for frame in (first,second):
            st=[x for x in frame[1] if str(x.get("positionId"))==pid and x.get("symbol")==SYMBOL]
            if len(st)!=1:
                return report("V40_EUL789_MONITOR_NATIVE_STOP_DRIFT",**info)
            audits.append(assess_native_short_market_stop_row(
                stop=st[0],symbol=SYMBOL,position_id=pid,position_quantity=qty,
                maximum_short_stop_price=intended,verified_filled_entry_order_id=str(o["orderId"])))
        info["native_stop_audit_status"]=audits[-1].status
        info["native_stop_enum_fields"]={k:matching[0].get(k) if type(matching[0].get(k)) is int else None for k in ("stopLossType","stopLossReverse","lossTrend","triggerSide","errorCode")}
        info["full_native_market_stop_verified"]=all(a.active_native_full_volume_market_sl_observed for a in audits)
        # The open-orders response may omit a documented field. Never
        # interpret omission as MARKET; look for the exact same active stop
        # in the independent signed TP/SL list endpoint, without amending it.
        if not info["full_native_market_stop_verified"]:
            def enum_shape(st):
                if "stopLossType" not in st:
                    return "ABSENT"
                v=st["stopLossType"]
                if v is None:
                    return "NULL"
                if type(v) is int and v in (0,1):
                    return "INT_"+str(v)
                if type(v) is str and v in ("0","1"):
                    return "STRING_"+v
                return "OTHER"
            info["open_stop_type_shape"]=enum_shape(matching[0])
            try:
                sid=str(matching[0]["id"])
                rows=await probe.raw_stop_page(1,100,is_finished=0)
                exact=[st for st in rows if str(st.get("id"))==sid
                       and str(st.get("positionId"))==pid and st.get("symbol")==SYMBOL]
                info["active_stop_list_exact_match_count"]=len(exact)
                if len(exact)==1:
                    candidate=exact[0]
                    info["active_stop_list_type_shape"]=enum_shape(candidate)
                    audit=assess_native_short_market_stop_row(
                        stop=candidate,symbol=SYMBOL,position_id=pid,
                        position_quantity=qty,maximum_short_stop_price=intended,
                        verified_filled_entry_order_id=str(o["orderId"]))
                    info["active_stop_list_audit_status"]=audit.status
                    info["active_stop_list_price_matches"]=positive(candidate["stopLossPrice"])==positive(matching[0]["stopLossPrice"])
                    if info["active_stop_list_price_matches"]:
                        prior=[x for x in first[1] if str(x.get("id"))==sid
                               and str(x.get("positionId"))==pid and x.get("symbol")==SYMBOL]
                        if len(prior)==1:
                            info["operator_stop_type_observation"]=operator_market_observation(
                                open_stops=[prior[0],matching[0]],listed_stop=candidate,
                                symbol=SYMBOL,position_id=pid,quantity=qty,
                                stop_price=intended,entry_order_id=str(o["orderId"]))
                            info["operator_stop_type_execution_authorization"]=False

            except Exception:
                info["active_stop_list_read_failed"]=True

        stop=positive(matching[0]["stopLossPrice"])
        # A shadow replay from the original fill cannot reconstruct unknown
        # prior stop edits. Never use a changed stop as the historical baseline.
        if stop!=intended:
            return report("V40_EUL789_MONITOR_ORIGINAL_STOP_PRICE_MISMATCH",**info)
        stage="POLICY_CHECKPOINT_VALIDATION"
        filled_ms=max(f.timestamp_ms for f in fill.fills)
        fill_ts=(filled_ms+999)//1000
        cp=V40ExitCheckpoint(pid,SYMBOL,entry,fill_ts,intended)
        cp.validate()
        provenance=info.get("operator_stop_type_observation")
        if info["full_native_market_stop_verified"]:
            provenance="MARKET_API_VERIFIED"
        if provenance in ("MARKET_OPERATOR_CONFIRMED_API_OMITTED","MARKET_API_VERIFIED"):
            stage="OFFLINE_CHECKPOINT_RECONSTRUCTION"
            try:
                candidate,initial=prepare_operator_checkpoint_candidate(
                    order=o,position=pos,stop=matching[0],fill_set=fill,
                    operator_observation=provenance,volume=qty,intended_stop=intended)
                if initial!=cp:
                    raise ValueError("RECOVERY_POLICY_CHECKPOINT_DRIFT")
                info["offline_checkpoint_candidate_prepared"]=True
                info["offline_checkpoint_candidate_version"]=candidate.checkpoint_version
                info["offline_checkpoint_candidate_provenance"]=provenance
                info["offline_checkpoint_candidate_persisted"]=False
                if archive_pool is not None:
                    from app.t100_v40_incident_recovery_evidence import persist_incident_evidence
                    try:
                        archive_status=await persist_incident_evidence(
                            archive_pool,checkpoint=candidate,fill=fill,provenance=provenance)
                        info["incident_archive_status"]=archive_status
                        info["incident_evidence_archived"]=True
                    except Exception:
                        info["incident_archive_status"]="ARCHIVE_FAILED_OR_UNVERIFIED"
                        info["incident_evidence_archived"]=False
            except Exception:
                info["offline_checkpoint_candidate_prepared"]=False
                info["offline_checkpoint_candidate_status"]="OFFLINE_RECONSTRUCTION_REJECTED"

        first_open=((fill_ts+BAR_SECONDS-1)//BAR_SECONDS)*BAR_SECONDS
        last_open=((now_ts-8)//BAR_SECONDS-1)*BAR_SECONDS
        if last_open-first_open>BAR_SECONDS*96:
            return report("V40_EUL789_MONITOR_REPLAY_WINDOW_TOO_LARGE",**info)
        stage="COMPLETED_BAR_READER_INIT"
        reader=PostgresV40OwnedBarReader(scanner_pool=scanner,runtime_pool=runtime,public_get=public)
        due=list(range(first_open,last_open+1,BAR_SECONDS))
        bars=[]
        if due:
            stage="SCANNER_CANDLE_SQL"
            scanner_error=None
            try:
                async with scanner.acquire() as conn:
                    async with conn.transaction(isolation="repeatable_read",readonly=True):
                        stage="SCANNER_ROLE_IDENTITY"
                        await reader._identity(conn,role=RESTRICTED_V40_SIGNAL_READER_ROLE)
                        stage="SCANNER_CANDLE_SQL"
                        records=await conn.fetch("""SELECT open_time,open,high,low,close
                            FROM public.candles WHERE symbol=$1 AND interval='Min30'
                            AND open_time>=to_timestamp($2) AND open_time<=to_timestamp($3)
                            ORDER BY open_time LIMIT 98""",SYMBOL,first_open,last_open)
                        if len(records)!=len(due):
                            scanner_error="SCANNER_MIN30_MISSING"
                        else:
                            stage="SCANNER_BAR_VALIDATION"
                            bars=[_bar_from_scanner_row(dict(r),expected_ts=t,now_ts=now_ts)
                                  for r,t in zip(records,due)]
            except Exception as exc:
                # Never mask role identity or invalid source bars as missing data.
                if stage!="SCANNER_CANDLE_SQL":
                    raise
                state=getattr(exc,"sqlstate",None)
                scanner_error=state if type(state) is str and len(state)==5 and state.isalnum() else "SCANNER_QUERY_FAILED"
            if scanner_error is not None:
                info["scanner_candle_read_failure"]=scanner_error
                stage="PUBLIC_MIN30_FALLBACK"
                bars=await read_public_bars(public,due=due,now_ts=now_ts)
                info["candle_source"]="MEXC_PUBLIC_TRADE_MIN30_DOUBLE_GET"
                info["scanner_public_parity_verified"]=False
            else:
                info["candle_source"]="SCANNER_MIN30"
                stage="SCANNER_PUBLIC_PARITY"
                try:
                    public_bars=await read_public_bars(public,due=due,now_ts=now_ts)
                    parity=compare_completed_bar_sources(bars,public_bars)
                    info.update(parity)
                except Exception:
                    info["scanner_public_parity_verified"]=False
                    info["scanner_public_parity_status"]="PUBLIC_COMPARISON_UNAVAILABLE"
                else:
                    if not parity["scanner_public_parity_verified"]:
                        return report("V40_EUL789_SCANNER_PUBLIC_CANDLE_DRIFT",**info)
            stage="PUBLIC_CONTRACT_TICK"
            tick=await reader._public_tick(SYMBOL)
        else:
            tick=D("1") # no bars to evaluate, no price rounding takes place
        stage="POLICY_REPLAY"
        return report("V40_EUL789_EXIT_POLICY_SHADOW_OBSERVED",
                      projection_only=True,actual_stop_amendment_verified=False,
                      **info,**policy_replay(cp,bars,tick=tick,now_ts=now_ts))
    except Exception as exc:
        from app.t100_v40_owned_completed_bar_reader import V40OwnedBarsHalted
        code=str(exc) if isinstance(exc,(V40OwnedBarsHalted,V40ExitPolicyHalted)) else None
        if stage=="PUBLIC_MIN30_FALLBACK" and isinstance(exc,ValueError) and str(exc) in ("PUBLIC_MIN30_API_REJECTED","PUBLIC_MIN30_ARRAYS_INVALID","PUBLIC_MIN30_ARRAY_LENGTH_INVALID","PUBLIC_MIN30_TIMESTAMP_INVALID","PUBLIC_MIN30_GAP","PUBLIC_MIN30_NOT_FINAL","PUBLIC_MIN30_BOOKEND_DRIFT"):
            code=str(exc)
        return report("V40_EUL789_MONITOR_READ_OR_VALIDATION_FAILED",failure_stage=stage,
                      failure_code=code,**info)

async def run_monitor(env:Mapping[str,str],*,max_cycles:int|None=None)->int:
    if not valid_config(env):
        print(json.dumps(report("V40_EUL789_MONITOR_CONFIG_REJECTED")),flush=True)
        return 2
    import asyncpg,httpx
    from app.t100_live_guardian_readonly_once import GetOnlyMexcTransport
    runtime=scanner=archive_pool=None
    try:
        runtime=await asyncpg.create_pool(dsn=env["T100_V40_EXECUTOR_RUNTIME_DSN"],
            ssl="require",min_size=1,max_size=1,timeout=12,command_timeout=15,
            server_settings={"default_transaction_read_only":"on"})
        scanner=await asyncpg.create_pool(dsn=env["T100_V40_SIGNAL_READER_DSN"],
            ssl="require",min_size=1,max_size=1,timeout=12,command_timeout=15,
            server_settings={"default_transaction_read_only":"on"})
        if env.get("T100_V40_INCIDENT_EVIDENCE_ARCHIVE_ENABLED")=="true":
            archive_pool=await asyncpg.create_pool(dsn=env["T100_V40_EXECUTOR_RUNTIME_DSN"],
                ssl="require",min_size=1,max_size=1,timeout=12,command_timeout=15)
        async with httpx.AsyncClient(base_url=GetOnlyMexcTransport.BASE_URL,
                trust_env=False,follow_redirects=False,timeout=httpx.Timeout(8.0)) as signed, \
                httpx.AsyncClient(base_url=GetOnlyMexcTransport.BASE_URL,
                trust_env=False,follow_redirects=False,timeout=httpx.Timeout(8.0)) as public:
            probe=ReadOnlyMexcProbe(GetOnlyMexcTransport(signed,api_key=env["MEXC_API_KEY"],
                api_secret=env["MEXC_API_SECRET"]))
            n=0
            while max_cycles is None or n<max_cycles:
                try:
                    result=await asyncio.wait_for(observe(runtime=runtime,scanner=scanner,
                        probe=probe,public=public,now_ts=int(time.time()),archive_pool=archive_pool),timeout=60)
                except asyncio.TimeoutError:
                    result=report("V40_EUL789_MONITOR_CYCLE_TIMEOUT")
                print(json.dumps(result,sort_keys=True),flush=True)
                n+=1
                if max_cycles is None or n<max_cycles:
                    await asyncio.sleep(30)
        return 0
    except Exception:
        print(json.dumps(report("V40_EUL789_MONITOR_CONNECTION_FAILED")),flush=True)
        return 2
    finally:
        for pool in (runtime,scanner,archive_pool):
            if pool is not None:await pool.close()
