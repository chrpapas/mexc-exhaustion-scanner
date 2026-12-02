"""Offline tests for read-only MEXC FUTURES WebSocket depth continuity."""
import asyncio
import json
from copy import deepcopy

import pytest

from app.t100_v40_public_depth_ws_validator import (
    V40ReadOnlyDepthBook,V40DepthWsUntrusted,diagnose_futures_ws_depth,
)
from app.t100_v40_public_depth_pb_decoder import (
    decode_mexc_futures_depth_protobuf,make_mexc_pb_depth_test_frame,
    V40PbDepthInvalid,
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
    with pytest.raises(V40DepthWsUntrusted,match="CLOCK_STALE"):
        b.apply_push(update(ts=2100),now_ms=3700)


def test_non_depth_messages_do_not_confer_validity():
    b=seeded()
    assert b.apply_push({"channel":"pong","data":42},now_ms=2100) is False
    with pytest.raises(V40DepthWsUntrusted):
        b.validated_readonly_depth(now_ms=2100)


class FakeResponse:
    def __init__(self,depth):self.depth=deepcopy(depth)
    def raise_for_status(self):pass
    def json(self):
        return {"success":True,"code":0,"data":deepcopy(self.depth)}


class FakeHTTP:
    def __init__(self,*,second_version=11):
        self.calls=[]
        self.second_version=second_version
    async def get(self,path,*,params=None):
        self.calls.append((path,params))
        depth=deepcopy(SEED)
        if len(self.calls)==2:
            depth["version"]=self.second_version
            depth["timestamp"]=2050
        return FakeResponse(depth)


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
        if type(self.message) is str:
            return self.message
        d=self.message["data"]
        return make_mexc_pb_depth_test_frame(
            symbol=self.message["symbol"],ts=self.message["ts"],
            begin=d["begin"],end=d["end"],
            bids=d["bids"],asks=d["asks"],
        )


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
    assert urls==["wss://contract.mexc.com/edge?Trans-Protocol=Protobuf"]
    assert ws.sent==[{"method":"sub.depth","param":{"symbol":SYM,"compress":True}}]
    assert len(http.calls)==2
    assert http.calls[0][0]=="/api/v1/contract/depth/"+SYM
    assert result["status"]=="V40_DEPTH_WS_CONTIGUOUS_REST_MATCH_READONLY"
    assert result["rest_same_version"] is True
    assert result["rest_top_levels_match"] is True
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
    assert result["status"]=="WS_DEPTH_COMMITS_RESPONSE_INVALID"
    assert result["exchange_posts"]==0
    assert not result["entry_allowed"]



def test_binary_proto_depth_merges_official_wrapper_fields():
    frame=make_mexc_pb_depth_test_frame(
        symbol=SYM,ts=2050,begin=11,end=12,
        bids=[["99.9","7",2]],asks=[["100.2","5",1]],
    )
    parsed=decode_mexc_futures_depth_protobuf(frame,symbol=SYM)
    assert parsed["channel"]=="push.depth"
    assert parsed["symbol"]==SYM
    assert parsed["data"]["begin"]==11
    assert parsed["data"]["end"]==12
    assert parsed["data"]["bids"]==[["99.9","7",2]]
    assert parsed["data"]["asks"]==[["100.2","5",1]]


@pytest.mark.parametrize("frame",[
    b"",b"{}",
    make_mexc_pb_depth_test_frame(
        symbol="WRONG_USDT",ts=2050,begin=11,end=11,
        bids=[],asks=[],
    ),
    make_mexc_pb_depth_test_frame(
        symbol=SYM,ts=2050,begin=0,end=0,
        bids=[],asks=[],
    ),
])
def test_proto_binary_invalid_or_wrong_identity_never_becomes_book(frame):
    with pytest.raises(V40PbDepthInvalid):
        decode_mexc_futures_depth_protobuf(frame,symbol=SYM)


@pytest.mark.asyncio
async def test_json_depth_push_is_not_accepted_after_protobuf_migration():
    ws=FakeWs(json.dumps(update()))
    result=await diagnose_futures_ws_depth(
        SYM,http=FakeHTTP(),connect=lambda *a,**k:ws,
        clock_ms=lambda:2100,
    )
    assert result["status"]=="WS_PB_UNEXPECTED_TEXT_FRAME"
    assert result["exchange_posts"]==0
    assert not result["entry_allowed"]


@pytest.mark.asyncio
async def test_protobuf_ws_book_differs_from_rest_version_without_claiming_parity():
    ws=FakeWs(update())
    http=FakeHTTP(second_version=12)
    report=await diagnose_futures_ws_depth(
        SYM,http=http,connect=lambda *a,**k:ws,
        clock_ms=lambda:2100,
    )
    assert report["status"]=="V40_DEPTH_WS_CONTIGUOUS_REST_UNMATCHED_READONLY"
    assert report["rest_same_version"] is False
    assert report["rest_top_levels_match"] is False
    assert not report["live_authorization"]


@pytest.mark.asyncio
async def test_text_subscription_ack_does_not_count_as_market_depth():
    class AckThenPush(FakeWs):
        async def recv(self):
            if self.calls==0:
                self.calls+=1
                return json.dumps({"channel":"rs.sub.depth","data":"success"})
            return await super().recv()
    ws=AckThenPush(update())
    report=await diagnose_futures_ws_depth(
        SYM,http=FakeHTTP(),connect=lambda *a,**k:ws,
        clock_ms=lambda:2100,
    )
    assert report["status"]=="V40_DEPTH_WS_CONTIGUOUS_REST_MATCH_READONLY"
    assert not report["entry_allowed"]



@pytest.mark.asyncio
async def test_missing_pb_depth_merge_reports_fixed_sanitized_cause():
    from app.t100_v40_public_depth_pb_decoder import _DEPTH_WRAPPER
    class NoDepthBinary(FakeWs):
        async def recv(self):
            m=_DEPTH_WRAPPER()
            m.symbol=SYM
            m.channel="push.depth"
            m.ts=2050
            return m.SerializeToString()
    r=await diagnose_futures_ws_depth(
        SYM,http=FakeHTTP(),connect=lambda *a,**k:NoDepthBinary(update()),
        clock_ms=lambda:2100,
    )
    assert r["status"]=="WS_PB_DEPTH_MERGE_MISSING"
    assert r["exchange_posts"]==0
    assert not r["entry_allowed"]



def test_merged_depth_range_overlapping_rest_seed_without_a_gap_is_valid():
    b=seeded()
    # REST snapshot already includes version 10. This merged absolute
    # update also includes version 10, but covers 11 and 12. Accept it,
    # unlike a range beginning at 12 that would miss version 11.
    assert b.apply_push(update(begin=10,end=12,ts=2050,
                               bids=[[100,7,1]]),now_ms=2100)
    q=b.validated_readonly_depth(now_ms=2100)
    assert q["version"]==12
    assert q["bids"][0][:2]==["100","7"]


def test_merged_depth_range_missing_next_version_remains_fail_closed():
    b=seeded()
    with pytest.raises(V40DepthWsUntrusted,match="VERSION_GAP"):
        b.apply_push(update(begin=12,end=15,ts=2100),now_ms=2150)
    assert b.invalid_reason=="WS_DEPTH_VERSION_GAP"
    with pytest.raises(V40DepthWsUntrusted):
        b.validated_readonly_depth(now_ms=2200)


def test_compressed_depth_timestamp_regression_never_becomes_fresh_price():
    b=seeded()
    with pytest.raises(V40DepthWsUntrusted,match="TIMESTAMP_REGRESSED"):
        b.apply_push(update(begin=11,end=11,ts=1999),now_ms=2150)
    assert b.invalid_reason=="WS_DEPTH_TIMESTAMP_REGRESSED"



class RecoverCommitsHTTP:
    def __init__(self,commits,*,matched_version=14):
        self.calls=[]
        self.commits=commits
        self.matched_version=matched_version
    async def get(self,path,*,params=None):
        self.calls.append((path,params))
        if "/depth_commits/" in path:
            return FakeCommitResponse(self.commits)
        depth=deepcopy(SEED)
        if len([c for c in self.calls if "/depth/" in c[0]])>=2:
            depth["version"]=self.matched_version
            depth["timestamp"]=2100
        return FakeResponse(depth)


class FakeCommitResponse:
    def __init__(self,rows):self.rows=deepcopy(rows)
    def raise_for_status(self):pass
    def json(self):
        return {"success":True,"code":0,"data":deepcopy(self.rows)}


def commit(v,*,bids=None,asks=None):
    return {
        "version":v,
        "bids":[] if bids is None else bids,
        "asks":[] if asks is None else asks,
    }


def test_public_commits_can_bridge_only_exact_next_version():
    b=seeded()
    assert b.apply_rest_commit(commit(11))
    assert b.apply_rest_commit(commit(12,bids=[[100,7,1]]))
    assert b.version==12
    assert b.continuous_updates==0
    with pytest.raises(V40DepthWsUntrusted,match="NO_CONTIGUOUS_FRESH_BOOK"):
        b.validated_readonly_depth(now_ms=2100)
    assert b.apply_push(update(begin=13,end=14,ts=2100),now_ms=2150)
    q=b.validated_readonly_depth(now_ms=2150)
    assert q["version"]==14
    assert q["bids"][0][:2]==["100","7"]
    assert q["entry_allowed"] is False


@pytest.mark.parametrize("rows,reason",[
    ([commit(12)],"WS_DEPTH_COMMIT_NONCONTIGUOUS"),
    ([commit(11)],"WS_DEPTH_COMMIT_CATCHUP_INCOMPLETE"),
    ([commit(11),commit(13)],"WS_DEPTH_COMMIT_CATCHUP_INCOMPLETE"),
])
@pytest.mark.asyncio
async def test_missing_public_depth_commit_is_not_filled_in(rows,reason):
    ws=FakeWs(update(begin=13,end=14,ts=2100))
    http=RecoverCommitsHTTP(rows)
    result=await diagnose_futures_ws_depth(
        SYM,http=http,connect=lambda *a,**k:ws,
        clock_ms=lambda:2150,
    )
    assert result["status"]==reason
    assert len([x for x in http.calls if "/depth_commits/" in x[0]])==1
    assert result["exchange_posts"]==0
    assert result["entry_allowed"] is False


@pytest.mark.asyncio
async def test_real_shape_rest_commits_recover_pb_gap_and_match_final_rest_book():
    ws=FakeWs(update(begin=13,end=14,ts=2100))
    http=RecoverCommitsHTTP([commit(11),commit(12)],matched_version=14)
    result=await diagnose_futures_ws_depth(
        SYM,http=http,connect=lambda *a,**k:ws,
        clock_ms=lambda:2150,
    )
    assert result["status"]=="V40_DEPTH_WS_CONTIGUOUS_REST_MATCH_READONLY"
    assert result["version"]==14
    assert result["rest_same_version"] is True
    assert result["rest_top_levels_match"] is True
    assert len(http.calls)==3
    assert http.calls[1]==(
        "/api/v1/contract/depth_commits/"+SYM+"/1000",None,
    )
    assert result["exchange_posts"]==0
    assert result["entry_allowed"] is False



def test_readonly_historical_rest_seed_cannot_be_used_without_fresh_ws_push():
    b=V40ReadOnlyDepthBook(SYM)
    b.seed_rest(SEED,now_ms=5000,max_seed_age_ms=30000)
    assert b.version==10
    with pytest.raises(V40DepthWsUntrusted,match="NO_CONTIGUOUS_FRESH_BOOK"):
        b.validated_readonly_depth(now_ms=5000)
    assert b.apply_push(update(begin=11,end=11,ts=4950),now_ms=5000)
    q=b.validated_readonly_depth(now_ms=5000)
    assert q["timestamp"]==4950
    assert not q["entry_allowed"] and not q["live_authorization"]


@pytest.mark.parametrize("snapshot,now,expected",[
    ({**SEED,"version":"10"},2100,"WS_DEPTH_REST_SEED_VERSION_INVALID"),
    ({**SEED,"timestamp":"2000"},2100,"WS_DEPTH_REST_SEED_TIMESTAMP_INVALID"),
    (SEED,33001,"WS_DEPTH_REST_SEED_STALE"),
])
def test_historical_seed_never_trusts_invalid_or_more_than_30s_old_data(
    snapshot,now,expected,
):
    b=V40ReadOnlyDepthBook(SYM)
    with pytest.raises(V40DepthWsUntrusted,match=expected):
        b.seed_rest(snapshot,now_ms=now,max_seed_age_ms=30000)
    assert b.invalid_reason==expected
