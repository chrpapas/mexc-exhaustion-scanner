"""Optional, bounded startup observation of MEXC order history shape.

Uses the Guardian's existing read-only key, verifies pinned UID, and logs
only structural facts. No DB connections, order writes, adoption, or change
to Guardian decisions. A sample is not a complete history proof.
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Mapping

from app.t100_live_guardian_readonly_once import GetOnlyMexcTransport
from app.t100_v40_account_uid_binding import read_v40_account_uid_binding

PATH = "/api/v1/private/order/list/history_orders"
SYMBOLS = ("ALLO_USDT", "BTC_USDT", "TAG_USDT")
PAGE_SIZE = 2
META = ("pageSize", "totalCount", "totalPage", "currentPage")


class HistoryShapeGetOnly(GetOnlyMexcTransport):
    @classmethod
    def _allowed(cls, path: str) -> bool:
        return path == PATH


def summarize(data: Any, *, page: int) -> dict[str, Any]:
    if type(data) is list:
        rows, meta, shape = data, {}, "ARRAY"
    elif type(data) is dict:
        rows, meta = data.get("resultList"), data
        shape = "OBJECT_WITH_RESULT_LIST" if type(rows) is list else "OBJECT_OTHER"
    else:
        rows, meta, shape = None, {}, "OTHER"
    valid = type(rows) is list and len(rows) <= PAGE_SIZE and all(type(r) is dict for r in rows)
    fields = {k: type(meta.get(k)) is int for k in META}
    metadata_consistent = all(fields.values()) and (
        meta["pageSize"] == PAGE_SIZE and meta["currentPage"] == page
        and meta["totalCount"] >= 0 and meta["totalPage"] >= 0
        and meta["totalPage"] == (meta["totalCount"] + PAGE_SIZE - 1) // PAGE_SIZE
        and valid and len(rows) == min(PAGE_SIZE, max(0, meta["totalCount"] - (page - 1)*PAGE_SIZE))
    )
    return {"shape": shape, "page": page, "row_count": len(rows) if valid else None,
            "metadata_fields": fields, "metadata_consistent": metadata_consistent,
            "order_id_field_present": bool(valid and rows and all("orderId" in r for r in rows)),
            "position_id_field_present": bool(valid and rows and all("positionId" in r for r in rows))}


async def _inspect(transport: Any, *, end_ms: int) -> list[dict[str, Any]]:
    samples = []
    for symbol in SYMBOLS:
        params = {"symbol": symbol, "states": "1,2,3,4,5",
                  "start_time": end_ms - 30*24*60*60*1000, "end_time": end_ms,
                  "page_num": 1, "page_size": PAGE_SIZE}
        try:
            first = await transport._private_get(PATH, params)
            sample = summarize(first, page=1)
            # Do not log account order IDs or values; compare only in memory.
            if sample["row_count"]:
                second = await transport._private_get(PATH, dict(params, page_num=2))
                repeated = await transport._private_get(PATH, params)
                s2 = summarize(second, page=2)
                rows1 = first if type(first) is list else first["resultList"]
                rows2 = second if type(second) is list else second.get("resultList", []) if type(second) is dict else []
                a = {str(r.get("orderId")) for r in rows1}
                b = {str(r.get("orderId")) for r in rows2 if type(r) is dict}
                sample["page_two"] = s2
                sample["page_one_stable"] = first == repeated
                sample["page_order_ids_disjoint"] = not bool(a.intersection(b))
            samples.append(sample)
        except Exception:
            samples.append({"shape": "SIGNED_GET_FAILED", "page": 1})
    return samples


async def diagnose(env: Mapping[str,str]) -> dict[str, Any]:
    out = {"status": "V40_ORDER_HISTORY_SHAPE_DIAGNOSTIC", "account_uid_bound": False,
           "samples": [], "full_history_certified": False, "mexc_posts": 0, "database_writes": 0}
    try:
        import httpx
        key = env["T100_V40_GUARDIAN_READONLY_API_KEY"]
        secret = env["T100_V40_GUARDIAN_READONLY_API_SECRET"]
        async with httpx.AsyncClient(base_url="https://api.mexc.com", trust_env=False,
                                     follow_redirects=False, timeout=httpx.Timeout(5.0)) as client:
            binding = await read_v40_account_uid_binding(
                key=key, secret=secret, pinned_uid_sha256=env.get("T100_V40_ACCOUNT_UID_SHA256",""),
                client=client)
            if binding.account_uid_bound is not True:
                out["result"] = "ACCOUNT_BINDING_UNVERIFIED"
                return out
            out["account_uid_bound"] = True
            transport = HistoryShapeGetOnly(client, api_key=key, api_secret=secret)
            out["samples"] = await _inspect(transport, end_ms=int(time.time()*1000))
            out["result"] = "SAMPLED"
    except Exception:
        out["result"] = "DIAGNOSTIC_UNAVAILABLE"
    return out


async def run_with_diagnostic(guardian: Any, env: Mapping[str,str]) -> Any:
    """Normal Guardian continues independently; diagnostic never gates it."""
    async def once():
        try:
            # Give normal Guardian startup priority. Do not retry failed samples.
            await asyncio.sleep(2)
            result = await asyncio.wait_for(diagnose(env), timeout=35)
        except Exception:
            result = {"status":"V40_ORDER_HISTORY_SHAPE_DIAGNOSTIC", "result":"TIMEOUT_OR_UNAVAILABLE",
                      "full_history_certified":False,"mexc_posts":0,"database_writes":0}
        print(json.dumps(result,sort_keys=True),flush=True)
    task=asyncio.create_task(once())
    try:
        return await guardian
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
