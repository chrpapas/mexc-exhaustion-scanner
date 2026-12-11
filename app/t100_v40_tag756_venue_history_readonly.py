"""TAG #756 production MEXC evidence: read-only signed all-state order history.

Venue history and all-account double bookends are more useful than UI's
current open-orders view alone. This is a diagnostic ONLY, not a release,
reconciliation, authorization, stop adjustment, or MEXC order. Even if
zero orders are observed, prior immutable SQL dispatch claims and guardian
latches remain unchanged. The history endpoint is scoped to TAG_USDT and
all five documented states, with strict pagination.
"""
from __future__ import annotations

import asyncio
from typing import Any,Mapping

from app.t100_v40_executor_assembly import V40FirstPilotGetOnly
from app.t100_live_readonly_probe import ReadOnlyMexcProbe

PATH="/api/v1/private/order/list/history_orders"
SYM="TAG_USDT"
STATES="1,2,3,4,5"


class V40TagHistoryGetOnly(V40FirstPilotGetOnly):
    @classmethod
    def _allowed(cls,path:str)->bool:
        return path==PATH or super()._allowed(path)

    async def _private_get(
        self,path:str,params:dict[str,Any]|None=None,
    )->Any:
        if path==PATH and (
            type(params) is not dict
            or params!={
                "symbol":SYM,"states":STATES,
                "page_num":1,"page_size":100,
            }
        ):
            raise ValueError("TAG756_HISTORY_QUERY_NOT_ALLOWLISTED")
        return await super()._private_get(path,params)

    async def all_state_history(self)->Any:
        return await self._private_get(PATH,{
            "symbol":SYM,"states":STATES,
            "page_num":1,"page_size":100,
        })


def _zero_history(payload:Any)->bool:
    if type(payload) is list:
        return len(payload)==0
    if type(payload) is dict:
        records=payload.get("resultList")
        total=payload.get("totalCount")
        pages=payload.get("totalPage")
        if (
            type(records) is list and records==[]
            and type(total) is int and total==0
            and type(pages) is int and pages in (0,1)
        ):
            return True
    return False


def _no_open_exposure(
    positions:Any,stops:Any,counts:Any,mode:Any,
)->bool:
    keys=("sumCount","limitOrderCount","planOrderCount",
          "trackOrderCount","stopOrderCount")
    return (
        type(positions) is list and positions==[]
        and type(stops) is list and stops==[]
        and type(counts) is dict
        and all(type(counts.get(k)) is int and counts[k]==0 for k in keys)
        and type(mode) is int and mode==1
    )


async def audit_tag_venue_signed_get(reader:Any)->dict[str,Any]:
    result={
        "status":"V40_TAG756_VENUE_HISTORY_UNKNOWN",
        "symbol":SYM,"signal_id":756,
        "all_order_states_observed":False,
        "all_account_positions_and_orders_flat":False,
        "signed_two_passes":False,
        "read_only":True,"mexc_posts":0,"database_writes":0,
        "live_authorization":False,"entry_allowed":False,
        "abort_or_latch_release_authorized":False,
    }
    try:
        for _ in (0,1):
            hist=await reader.all_state_history()
            if not _zero_history(hist):
                result["status"]="V40_TAG756_HISTORY_NONEMPTY_OR_SCHEMA_UNKNOWN"
                return result
            probe=ReadOnlyMexcProbe(reader)
            pos=await probe.raw_open_positions()
            stops=await probe.raw_open_stops()
            counts=await probe.raw_open_order_counts()
            mode=await probe.raw_position_mode()
            if not _no_open_exposure(pos,stops,counts,mode):
                result["status"]="V40_TAG756_ACCOUNT_FLATNESS_UNVERIFIED"
                return result
        result.update({
            "status":"V40_TAG756_TWO_SIGNED_HISTORY_AND_ACCOUNT_GETS_EMPTY_READONLY",
            "all_order_states_observed":True,
            "all_account_positions_and_orders_flat":True,
            "signed_two_passes":True,
        })
    except Exception:
        result["status"]="V40_TAG756_SIGNED_VENUE_GET_UNAVAILABLE"
    return result


async def audit_tag_history_with_owned_positions_signed_get(reader:Any)->dict[str,Any]:
    """Two signed TAG-only history/exposure passes beside OWNED V40 positions.

    The original abort certificate above still requires a completely flat
    account. This narrower retained-history check is only for an application
    that has already proved every other current position/stop is owned by its
    integrated logical ledger. It never treats those other positions as flat.
    """
    result={
        "status":"V40_TAG756_RETAINED_HISTORY_UNKNOWN",
        "symbol":SYM,"signal_id":756,
        "all_order_states_observed":False,
        "all_account_positions_and_orders_flat":False,
        "tag_position_and_stops_absent":False,
        "other_exposure_owned_by_integrated_application_required":True,
        "signed_two_passes":False,
        "read_only":True,"mexc_posts":0,"database_writes":0,
        "live_authorization":False,"entry_allowed":False,
    }
    try:
        for _ in (0,1):
            if not _zero_history(await reader.all_state_history()):
                result["status"]="V40_TAG756_HISTORY_NONEMPTY_OR_SCHEMA_UNKNOWN"
                return result
            probe=ReadOnlyMexcProbe(reader)
            if (
                await probe.raw_open_positions(SYM)!=[]
                or await probe.raw_open_stops(SYM)!=[]
                or await probe.raw_position_mode()!=1
            ):
                result["status"]="V40_TAG756_CURRENT_EXPOSURE_OR_HEDGE_UNVERIFIED"
                return result
        result.update({
            "status":"V40_TAG756_RETAINED_HISTORY_EMPTY_BESIDE_OWNED_POSITIONS_READONLY",
            "all_order_states_observed":True,
            "tag_position_and_stops_absent":True,
            "signed_two_passes":True,
        })
    except Exception:
        result["status"]="V40_TAG756_SIGNED_VENUE_GET_UNAVAILABLE"
    return result


async def run_tag756_venue_forensic_once(env:Mapping[str,str])->dict[str,Any]:
    if env.get("T100_V40_TAG756_VENUE_FORENSIC_READONLY")!="true":
        return {
            "status":"V40_TAG756_VENUE_FORENSIC_DISABLED",
            "mexc_posts":0,"database_writes":0,
            "entry_allowed":False,"live_authorization":False,
        }
    try:
        import httpx
        if env.get("T100_V40_ACCOUNT_PROFILE")!="DEDICATED_WEB_PILOT":
            raise ValueError("ACCOUNT_NOT_PINNED")
        async with httpx.AsyncClient(
            base_url="https://api.mexc.com",trust_env=False,
            follow_redirects=False,timeout=httpx.Timeout(8.0),
        ) as client:
            reader=V40TagHistoryGetOnly(
                client,api_key=env["MEXC_API_KEY"],
                api_secret=env["MEXC_API_SECRET"],
            )
            return await asyncio.wait_for(
                audit_tag_venue_signed_get(reader),timeout=35.0,
            )
    except Exception:
        return {
            "status":"V40_TAG756_VENUE_AUDIT_CONNECTION_OR_TIMEOUT",
            "symbol":SYM,"signal_id":756,
            "mexc_posts":0,"database_writes":0,
            "entry_allowed":False,"live_authorization":False,
            "abort_or_latch_release_authorized":False,
        }
