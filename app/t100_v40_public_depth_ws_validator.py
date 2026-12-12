"""Experimental, non-authorizing MEXC FUTURES WebSocket depth validator.

The live trading path MUST NOT consume this book for pricing until a
separate venue-proven integration confirms depth coverage and re-seeding.
The source is REST depth(/contract/depth) + the futures JSON push.depth
channel with explicitly version-contiguous BEGIN/END updates. A snapshot
alone NEVER establishes a maintained WebSocket order book. All operations
are PUBLIC read-only (one REST GET and one WS subscribe/receive).

Gaps, clock drift, unsupported push format, stale data and changed symbols
invalidate. Never infer continuity from a larger version alone.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass,field
from decimal import Decimal as D,InvalidOperation
import json
import re
import time
from typing import Any,Callable

from app.t100_v40_public_depth_pb_decoder import (
    V40PbDepthInvalid,decode_mexc_futures_depth_protobuf,
)

_WS_HOST="wss://contract.mexc.com/edge?Trans-Protocol=Protobuf"
_DEPTH_PREFIX="/api/v1/contract/depth/"
_COMMITS_PREFIX="/api/v1/contract/depth_commits/"


class V40DepthWsUntrusted(RuntimeError):
    """Fixed redacted code, no exchange message or account data."""


def _positive(raw:Any,*,zero:bool=False)->D:
    if type(raw) not in (str,int,float):
        raise V40DepthWsUntrusted("WS_DEPTH_NUMERIC_UNVERIFIED")
    try:
        val=D(str(raw))
    except (InvalidOperation,ValueError):
        raise V40DepthWsUntrusted("WS_DEPTH_NUMERIC_UNVERIFIED") from None
    if not val.is_finite() or (val<0 if zero else val<=0):
        raise V40DepthWsUntrusted("WS_DEPTH_NUMERIC_UNVERIFIED")
    return val


def _levels(raw:Any,*,zero:bool=False)->dict[D,D]:
    if type(raw) is not list or len(raw)>200:
        raise V40DepthWsUntrusted("WS_DEPTH_LEVELS_INVALID")
    levels={}
    for row in raw:
        if type(row) is not list or len(row)<2:
            raise V40DepthWsUntrusted("WS_DEPTH_LEVELS_INVALID")
        price=_positive(row[0])
        qty=_positive(row[1],zero=zero)
        if price in levels:
            raise V40DepthWsUntrusted("WS_DEPTH_DUPLICATE_PRICE")
        levels[price]=qty
    return levels


def _book_crossed(bids:dict[D,D],asks:dict[D,D])->bool:
    return not bids or not asks or max(bids)>=min(asks)


@dataclass
class V40ReadOnlyDepthBook:
    symbol:str
    version:int=0
    timestamp:int=0
    bids:dict[D,D]=field(default_factory=dict)
    asks:dict[D,D]=field(default_factory=dict)
    continuous_updates:int=0
    invalid_reason:str|None=None

    def __post_init__(self)->None:
        if type(self.symbol) is not str or re.fullmatch(
            r"[A-Z0-9]+_USDT",self.symbol
        ) is None:
            raise V40DepthWsUntrusted("WS_DEPTH_SYMBOL_INVALID")

    def _invalidate(self,reason:str)->None:
        self.invalid_reason=reason
        self.bids.clear()
        self.asks.clear()

    def seed_rest(
        self,snapshot:dict[str,Any],*,now_ms:int,
        max_seed_age_ms:int=1500,
    )->None:
        """REST snapshot MUST be captured after the WS subscription was sent.

        A historical seed can be used ONLY by a read-only WS reconstruction.
        It never establishes a fresh tradable book: only a continuous stream
        of exchange-versioned commits and a <=1500ms final push can do that.
        """
        if self.invalid_reason is not None:
            raise V40DepthWsUntrusted("WS_DEPTH_RESEED_NEW_INSTANCE_REQUIRED")
        if (
            type(snapshot) is not dict
            or type(snapshot.get("version")) is not int
            or snapshot["version"]<=0
        ):
            self._invalidate("WS_DEPTH_REST_SEED_VERSION_INVALID")
            raise V40DepthWsUntrusted(self.invalid_reason)
        if (
            type(snapshot.get("timestamp")) is not int
            or type(now_ms) is not int
            or type(max_seed_age_ms) is not int
            or not 0<max_seed_age_ms<=30000
        ):
            self._invalidate("WS_DEPTH_REST_SEED_TIMESTAMP_INVALID")
            raise V40DepthWsUntrusted(self.invalid_reason)
        if not 0<=now_ms-snapshot["timestamp"]<=max_seed_age_ms:
            self._invalidate("WS_DEPTH_REST_SEED_STALE")
            raise V40DepthWsUntrusted(self.invalid_reason)
        try:
            bids=_levels(snapshot.get("bids"))
            asks=_levels(snapshot.get("asks"))
        except V40DepthWsUntrusted:
            self._invalidate("WS_DEPTH_REST_SEED_LEVELS_INVALID")
            raise
        if _book_crossed(bids,asks):
            self._invalidate("WS_DEPTH_REST_SEED_CROSSED")
            raise V40DepthWsUntrusted(self.invalid_reason)
        self.bids=bids
        self.asks=asks
        self.version=snapshot["version"]
        self.timestamp=snapshot["timestamp"]

    def apply_rest_commit(self,commit:dict[str,Any])->bool:
        """Public MEXC /depth_commits v+1 absolute-quantity recovery.

        A REST commit with any skipped version invalidates immediately.
        No timestamp is inferred from commits: a later genuine WS push
        MUST independently prove fresh timestamp and exact contiguous range.
        """
        if self.invalid_reason is not None or self.version<=0:
            raise V40DepthWsUntrusted("WS_DEPTH_COMMIT_BOOK_NOT_SEEDED")
        if (
            type(commit) is not dict
            or type(commit.get("version")) is not int
            or commit["version"]<=0
        ):
            self._invalidate("WS_DEPTH_COMMIT_VERSION_INVALID")
            raise V40DepthWsUntrusted(self.invalid_reason)
        version=commit["version"]
        if version<=self.version:
            return False
        if version!=self.version+1:
            self._invalidate("WS_DEPTH_COMMIT_NONCONTIGUOUS")
            raise V40DepthWsUntrusted(self.invalid_reason)
        try:
            bids=_levels(commit.get("bids"),zero=True)
            asks=_levels(commit.get("asks"),zero=True)
        except V40DepthWsUntrusted:
            self._invalidate("WS_DEPTH_COMMIT_LEVELS_INVALID")
            raise
        candidate_bids=dict(self.bids)
        candidate_asks=dict(self.asks)
        for book,changes in ((candidate_bids,bids),(candidate_asks,asks)):
            for price,qty in changes.items():
                if qty==0:
                    book.pop(price,None)
                else:
                    book[price]=qty
        if _book_crossed(candidate_bids,candidate_asks):
            self._invalidate("WS_DEPTH_COMMIT_CROSSED")
            raise V40DepthWsUntrusted(self.invalid_reason)
        self.bids=candidate_bids
        self.asks=candidate_asks
        self.version=version
        return True


    def apply_push(self,push:dict[str,Any],*,now_ms:int)->bool:
        """Apply only a complete range covering the next unseen version."""
        if self.invalid_reason is not None:
            raise V40DepthWsUntrusted("WS_DEPTH_INVALIDATED")
        if self.version<=0 or self.timestamp<=0:
            raise V40DepthWsUntrusted("WS_DEPTH_REST_SEED_REQUIRED")
        if type(push) is not dict or push.get("channel")!="push.depth":
            return False
        data=push.get("data")
        if (
            push.get("symbol")!=self.symbol
            or type(data) is not dict
            or type(data.get("begin")) is not int
            or type(data.get("end")) is not int
            or type(push.get("ts")) is not int
            or type(now_ms) is not int
        ):
            self._invalidate("WS_DEPTH_PUSH_IDENTITY_OR_SCHEMA_INVALID")
            raise V40DepthWsUntrusted(self.invalid_reason)
        begin,end,ts=data["begin"],data["end"],push["ts"]
        if end<=self.version:
            # Old push already represented by the current REST snapshot.
            return False
        # A compressed/merged update may cover earlier versions ALREADY
        # represented by the REST seed. It is still contiguous if its
        # version interval INCLUDES the exact next unrepresented version.
        # The merged quantity at each changed price is absolute at 'end'.
        # Reject an actual gap (begin>next), rather than requiring the
        # compressed range to begin exactly at next.
        if begin>self.version+1 or end<self.version+1:
            self._invalidate("WS_DEPTH_VERSION_GAP")
            raise V40DepthWsUntrusted(self.invalid_reason)
        if end<begin:
            self._invalidate("WS_DEPTH_VERSION_RANGE_INVALID")
            raise V40DepthWsUntrusted(self.invalid_reason)
        if ts<self.timestamp:
            self._invalidate("WS_DEPTH_TIMESTAMP_REGRESSED")
            raise V40DepthWsUntrusted(self.invalid_reason)
        if not 0<=now_ms-ts<=1500:
            self._invalidate("WS_DEPTH_CLOCK_STALE")
            raise V40DepthWsUntrusted(self.invalid_reason)
        try:
            bids=_levels(data.get("bids"),zero=True)
            asks=_levels(data.get("asks"),zero=True)
        except V40DepthWsUntrusted:
            self._invalidate("WS_DEPTH_PUSH_LEVELS_INVALID")
            raise
        candidate_bids=dict(self.bids)
        candidate_asks=dict(self.asks)
        for current,change in ((candidate_bids,bids),(candidate_asks,asks)):
            for price,qty in change.items():
                if qty==0:
                    current.pop(price,None)
                else:
                    current[price]=qty
        if _book_crossed(candidate_bids,candidate_asks):
            self._invalidate("WS_DEPTH_PUSH_CROSSED")
            raise V40DepthWsUntrusted(self.invalid_reason)
        self.bids=candidate_bids
        self.asks=candidate_asks
        self.version=end
        self.timestamp=ts
        self.continuous_updates+=1
        return True

    def validated_readonly_depth(self,*,now_ms:int,max_levels:int=100)->dict[str,Any]:
        """Never authorizes a trade. Caller must separately prove quantity."""
        if (
            self.invalid_reason is not None
            or self.continuous_updates<1
            or type(now_ms) is not int
            or not 0<=now_ms-self.timestamp<=1500
            or type(max_levels) is not int or not 1<=max_levels<=100
            or _book_crossed(self.bids,self.asks)
        ):
            raise V40DepthWsUntrusted("WS_DEPTH_NO_CONTIGUOUS_FRESH_BOOK")
        return {
            "symbol":self.symbol,
            "timestamp":self.timestamp,
            "version":self.version,
            "bids":[[str(p),str(q),1] for p,q in
                    sorted(self.bids.items(),reverse=True)[:max_levels]],
            "asks":[[str(p),str(q),1] for p,q in
                    sorted(self.asks.items())[:max_levels]],
            "entry_allowed":False,"live_authorization":False,
        }


async def diagnose_futures_ws_depth(
    symbol:str,*,http:Any,clock_ms:Callable[[],int]|None=None,
    connect:Any=None,timeout_s:float=4.,
)->dict[str,Any]:
    """One-shot read-only WS+REST diagnostic, NOT an execution price source.

    No bearer tokens, private subscriptions, STOP, ORDER, SQL, or MEXC POST.
    Returns only redacted fixed statuses. Never exposes raw WS/HTTP errors.
    """
    book=V40ReadOnlyDepthBook(symbol)
    clock=clock_ms or (lambda:int(time.time()*1000))
    if not 0<timeout_s<=5.:
        raise V40DepthWsUntrusted("WS_DEPTH_DIAGNOSTIC_TIMEOUT_INVALID")
    if connect is None:
        import websockets
        connect=websockets.connect
    try:
        async with connect(
            _WS_HOST,open_timeout=2.,ping_interval=15.,max_size=262144,
        ) as ws:
            await ws.send(json.dumps({
                "method":"sub.depth",
                "param":{"symbol":symbol,"compress":True},
            },separators=(",",":")))
            # After subscribe, capture a real REST snapshot. Any pushes
            # arriving during this GET queue at the WS; versions <= seed
            # are discarded; a gap forces a new independent re-seed.
            response=await http.get(_DEPTH_PREFIX+symbol,params={"limit":"100"})
            response.raise_for_status()
            raw=response.json()
            if (
                type(raw) is not dict
                or raw.get("success") is not True
                or raw.get("code")!=0
                or type(raw.get("data")) is not dict
            ):
                raise V40DepthWsUntrusted("WS_DEPTH_REST_ENVELOPE_UNVERIFIED")
            # Historical PUBLIC REST seed for version reconstruction
            # only. The maintained WS book still requires its own
            # <=1500ms timestamp and complete contiguous update chain.
            book.seed_rest(
                raw["data"],now_ms=clock(),max_seed_age_ms=30000,
            )
            deadline=time.monotonic()+timeout_s
            recovered=False
            while time.monotonic()<deadline:
                remaining=deadline-time.monotonic()
                try:
                    frame=await asyncio.wait_for(ws.recv(),timeout=remaining)
                except asyncio.TimeoutError:
                    break
                # MEXC futures migrates binary pushes to Protobuf by
                # Dec 1 2026. Client uplink still uses JSON; subscription
                # ACK and PONG may remain text, but trading depth MUST be
                # a binary ContractWrapper.depthMerge. No JSON price fallback.
                if type(frame) is str:
                    if len(frame)>8192:
                        raise V40DepthWsUntrusted("WS_PB_ACK_OVERSIZED")
                    try:
                        control=json.loads(frame)
                    except (ValueError,TypeError):
                        raise V40DepthWsUntrusted("WS_PB_CONTROL_INVALID") from None
                    if (
                        type(control) is dict and
                        control.get("channel") in (
                            "rs.sub.depth","pong",
                        )
                    ):
                        continue
                    raise V40DepthWsUntrusted("WS_PB_UNEXPECTED_TEXT_FRAME")
                try:
                    push=decode_mexc_futures_depth_protobuf(
                        frame,symbol=symbol,
                    )
                except V40PbDepthInvalid as error:
                    # Decoder errors are a finite set of code-only statuses.
                    # No exchange frame or exception body is ever logged.
                    reason=error.args[0] if len(error.args)==1 else None
                    allowed={
                        "WS_PB_BINARY_FRAME_INVALID","WS_PB_DECODE_FAILED",
                        "WS_PB_NOT_DEPTH_CHANNEL","WS_PB_SYMBOL_MISMATCH",
                        "WS_PB_WRAPPER_TS_INVALID","WS_PB_DEPTH_MERGE_MISSING",
                        "WS_PB_DEPTH_VERSION_RANGE_INVALID",
                        "WS_PB_DEPTH_TIMESTAMP_MISSING",
                        "WS_PB_DEPTH_TIMESTAMP_FUTURE",
                        "WS_PB_DEPTH_LEVELS_OVER_LIMIT",
                        "WS_PB_DEPTH_LEVEL_INVALID",
                    }
                    raise V40DepthWsUntrusted(
                        reason if type(reason) is str and reason in allowed
                        else "WS_PB_DEPTH_DECODE_UNVERIFIED"
                    ) from None
                # If the REST seed trails the first merged WS range,
                # recover ONLY with the venue's documented versioned
                # /depth_commits public endpoint. Never guess the gaps or
                # advance from server clock alone. At most one catch-up
                # request per probe and no order execution.
                delta=push.get("data",{})
                if (
                    type(delta) is dict
                    and type(delta.get("begin")) is int
                    and delta["begin"]>book.version+1
                ):
                    if recovered:
                        raise V40DepthWsUntrusted("WS_DEPTH_COMMIT_RECOVERY_EXHAUSTED")
                    recovered=True
                    catch=await http.get(
                        _COMMITS_PREFIX+symbol+"/1000",
                    )
                    catch.raise_for_status()
                    raw_catch=catch.json()
                    commits=raw_catch.get("data") if type(raw_catch) is dict else None
                    if (
                        type(raw_catch) is not dict
                        or raw_catch.get("success") is not True
                        or raw_catch.get("code")!=0
                        or type(commits) is not list
                        or not 0<len(commits)<=1000
                    ):
                        raise V40DepthWsUntrusted("WS_DEPTH_COMMITS_RESPONSE_INVALID")
                    target_version=delta["begin"]-1
                    for commit in sorted(
                        commits,
                        key=lambda c: c.get("version", 0) if isinstance(c, dict) else 0,
                    ):
                        if not (
                            type(commit) is dict
                            and type(commit.get("version")) is int
                        ):
                            raise V40DepthWsUntrusted("WS_DEPTH_COMMITS_RESPONSE_INVALID")
                        if commit["version"]>target_version:
                            break
                        book.apply_rest_commit(commit)
                        if book.version==target_version:
                            break
                    if book.version<target_version:
                        raise V40DepthWsUntrusted("WS_DEPTH_COMMIT_CATCHUP_INCOMPLETE")
                if book.apply_push(push,now_ms=clock()):
                    current=book.validated_readonly_depth(now_ms=clock())
                    # Second REST snapshot is a read-only independent check,
                    # not proof of identical book if versions differ.
                    compare=await http.get(
                        _DEPTH_PREFIX+symbol,params={"limit":"100"},
                    )
                    compare.raise_for_status()
                    rest=compare.json()
                    if (
                        type(rest) is not dict or rest.get("success") is not True
                        or rest.get("code")!=0 or type(rest.get("data")) is not dict
                    ):
                        raise V40DepthWsUntrusted("WS_REST_COMPARE_INVALID")
                    other=rest["data"]
                    same=(type(other.get("version")) is int
                          and other["version"]==book.version)
                    book_match=False
                    if same:
                        try:
                            ws_bid=current["bids"][0]
                            ws_ask=current["asks"][0]
                            rest_bid=other["bids"][0]
                            rest_ask=other["asks"][0]
                            book_match=(
                                D(str(ws_bid[0]))==D(str(rest_bid[0]))
                                and D(str(ws_bid[1]))==D(str(rest_bid[1]))
                                and D(str(ws_ask[0]))==D(str(rest_ask[0]))
                                and D(str(ws_ask[1]))==D(str(rest_ask[1]))
                            )
                        except (KeyError,IndexError,ValueError,InvalidOperation,
                                TypeError):
                            book_match=False
                    return {
                        "status":(
                            "V40_DEPTH_WS_CONTIGUOUS_REST_MATCH_READONLY"
                            if same and book_match else
                            "V40_DEPTH_WS_CONTIGUOUS_REST_UNMATCHED_READONLY"
                        ),
                        "symbol":symbol,
                        "updates":book.continuous_updates,
                        "version":book.version,
                        "book_age_ms":clock()-book.timestamp,
                        "rest_same_version":same,
                        "rest_top_levels_match":book_match,
                        "exchange_posts":0,
                        "entry_allowed":False,"live_authorization":False,
                    }
    except V40DepthWsUntrusted as e:
        return {
            "status":str(e),"symbol":symbol,"exchange_posts":0,
            "entry_allowed":False,"live_authorization":False,
        }
    except Exception:
        return {
            "status":"WS_DEPTH_TRANSPORT_UNVERIFIED",
            "symbol":symbol,"exchange_posts":0,
            "entry_allowed":False,"live_authorization":False,
        }
    return {
        "status":"WS_DEPTH_NO_CONTIGUOUS_PUSH",
        "symbol":symbol,"exchange_posts":0,
        "entry_allowed":False,"live_authorization":False,
    }
