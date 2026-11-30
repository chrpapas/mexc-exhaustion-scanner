"""Offline tests for read-only MEXC FUTURES WebSocket depth continuity."""
import asyncio
import json
from copy import deepcopy

import pytest

from app.t100_v40_public_depth_ws_validator import (
    V40ReadOnlyDepthBook,V40DepthWsUntrusted,diagnose_futures_ws_depth,
)

SYM="EXAMPLE_USDT"
SEED={
    "version":10,"timestamp":2000,
    "bids":[[100,8,1],[99.8,12,1]],
    "asks":[[100.2,8,1],[100.4,12,1]],
}


def update(*,begin=11,end=11,ts=2050,symbol=SYM,bids=None,asks=None):
    return {
        "channel":"push.depth","symbol":symbol,"ts":ts,
        "data":{
            "begin":begin,"end":end,
            "bids":[] if bids is None else bids,
            "asks":[] if asks is None else asks,
        },
    }


def seeded():
    b=V40ReadOnlyDepthBook(SYM)
    b.seed_rest(deepcopy(SEED),now_ms=2050)
    return b


def test_snapshot_is_non_authorizing_until_version_contiguous_push():
    b=seeded()
    with pytest.raises(V40DepthWsUntrusted,match="NO_CONTIGUOUS_FRESH_BOOK"):
        b.validated_readonly_depth(now_ms=2050)
    assert b.apply_push(update(),now_ms=2090) is True
    q=b.validated_readonly_depth(now_ms=2200)
    assert q["version"]==11 and q["timestamp"]==2050
    assert q["entry_allowed"] is False
    assert q["live_authorization"] is False
    assert q["bids"][0][:2]==["100","8"]


def test_exact_next_version_and_absolute_volume_changes():
    b=seeded()
    assert b.apply_push(update(
        bids=[[100,0,1],[99.9,5,1]],
        asks=[[100.2,9,1]],
    ),now_ms=2100)
    depth=b.validated_readonly_depth(now_ms=2100)
    assert depth["bids"][0][:2]==["99.9","5"]
    assert depth["asks"][0][:2]==["100.2","9"]
    assert b.apply_push(update(begin=11,end=11),now_ms=2100) is False
    assert b.version==11
    assert b.apply_push(update(begin=12,end=12,ts=2100),now_ms=2150)
    assert b.version==12


@pytest.mark.parametrize("payload",[
    update(begin=12,end=12),
    update(begin=10,end=12),
    update(symbol="OTHER_USDT"),
    update(ts=1800),
    update(ts=2050,bids=[[101,3,1]]),
    update(bids=[[100,1,1],[100,2,1]]),
    update(bids=[[100,-1,1]]),
    update(asks=[[99,1,1]]),
])
def test_gap_regression_wrong_symbol_crossed_book_and_bad_levels_stickily_halt(payload):
    b=seeded()
    with pytest.raises(V40DepthWsUntrusted):
        b.apply_push(payload,now_ms=2100)
    assert b.invalid_reason is not None
    with pytest.raises(V40DepthWsUntrusted):
        b.validated_readonly_depth(now_ms=2100)
    with pytest.raises(V40DepthWsUntrusted,match="INVALIDATED"):
        b.apply_push(update(),now_ms=2200)


def test_stale_rest_seed_and_stale_push_do_not_initialize():
    b=V40ReadOnlyDepthBook(SYM)
    with pytest.raises(V40DepthWsUntrusted,match="REST_SEED_STALE"):
        b.seed_rest(SEED,now_ms=4100)
    with pytest.raises(V40DepthWsUntrusted):
        b.seed_rest(SEED,now_ms=2100)
    b=seeded()
    with pytest.raises(V40DepthWsUntrusted,match="GAP_OR_STALE_CLOCK"):
        b.apply_push(update(ts=2100),now_ms=3700)


def test_non_depth_messages_do_not_confer_validity():
    b=seeded()
    assert b.apply_push({"channel":"pong","data":42},now_ms=2100) is False
    with pytest.raises(V40DepthWsUntrusted):
        b.validated_readonly_depth(now_ms=2100)


class FakeResponse:
    def raise_for_status(self):pass
    def json(self):
        return {"success":True,"code":0,"data":deepcopy(SEED)}


class FakeHTTP:
    def __init__(self):self.calls=[]
    async def get(self,path,*,params=None):
        self.calls.append((path,params))
        return FakeResponse()


class FakeWs:
    def __init__(self,message):
        self.sent=[]
        self.message=message
        self.calls=0
    async def __aenter__(self):return self
    async def __aexit__(self,*args):return None
    async def send(self,payload):self.sent.append(json.loads(payload))
    async def recv(self):
        self.calls+=1
        return json.dumps(self.message)


@pytest.mark.asyncio
async def test_readonly_ws_diagnostic_subscribes_before_rest_and_confirms_continuity():
    ws=FakeWs(update())
    urls=[]
    def connect(url,**kwargs):
        urls.append(url)
        return ws
    http=FakeHTTP()
    result=await diagnose_futures_ws_depth(
        SYM,http=http,connect=connect,
        clock_ms=lambda:2100,
    )
    assert urls==["wss://contract.mexc.com/edge"]
    assert ws.sent==[{"method":"sub.depth","param":{"symbol":SYM,"compress":False}}]
    assert len(http.calls)==1
    assert http.calls[0][0]=="/api/v1/contract/depth/"+SYM
    assert result["status"]=="V40_DEPTH_WS_CONTIGUOUS_FRESH_READONLY"
    assert result["entry_allowed"] is False
    assert result["live_authorization"] is False
    assert result["exchange_posts"]==0


@pytest.mark.asyncio
async def test_diagnostic_rejects_gap_without_secret_or_order_mutation():
    ws=FakeWs(update(begin=13,end=13))
    result=await diagnose_futures_ws_depth(
        SYM,http=FakeHTTP(),connect=lambda *a,**k:ws,
        clock_ms=lambda:2100,
    )
    assert result["status"]=="WS_DEPTH_GAP_OR_STALE_CLOCK"
    assert result["exchange_posts"]==0
    assert not result["entry_allowed"]
