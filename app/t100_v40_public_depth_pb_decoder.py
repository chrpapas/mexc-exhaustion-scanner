"""Only the official MEXC futures Protobuf DEPTH wire fields, read-only.

Schema source: mexcdevelop/websocket-future-proto (ContractWrapper.proto,
DepthMerge.proto, DepthItem.proto). All other fields are unknown/ignored.
No private WebSocket auth, order ports or trading permit. Unknown message
variants cannot be mistaken for a valid depth update.
"""
from __future__ import annotations

from typing import Any

from google.protobuf import descriptor_pb2,descriptor_pool,message_factory
from google.protobuf.message import DecodeError

class V40PbDepthInvalid(RuntimeError):
    """Fixed nonsecret error code."""


def _descriptor_class()->Any:
    f=descriptor_pb2.FileDescriptorProto()
    f.name="v40_mexc_futures_depth_wire.proto"
    f.package="v40.depth"
    f.syntax="proto3"
    types=descriptor_pb2.FieldDescriptorProto
    def msg(name:str)->Any:
        m=f.message_type.add()
        m.name=name
        return m
    def field(m:Any,name:str,number:int,t:int,*,repeated:bool=False,
              type_name:str|None=None)->None:
        x=m.field.add()
        x.name=name;x.number=number;x.type=t
        x.label=(types.LABEL_REPEATED if repeated else types.LABEL_OPTIONAL)
        if type_name is not None:x.type_name=type_name
    item=msg("DepthItem")
    field(item,"price",1,types.TYPE_STRING)
    field(item,"vol",2,types.TYPE_STRING)
    field(item,"count",3,types.TYPE_INT32)
    merge=msg("DepthMerge")
    field(merge,"asks",1,types.TYPE_MESSAGE,repeated=True,type_name=".v40.depth.DepthItem")
    field(merge,"bids",2,types.TYPE_MESSAGE,repeated=True,type_name=".v40.depth.DepthItem")
    field(merge,"beginVersion",3,types.TYPE_INT64)
    field(merge,"endVersion",4,types.TYPE_INT64)
    field(merge,"timestamp",5,types.TYPE_INT64)
    field(merge,"cts",6,types.TYPE_INT64)
    wrapper=msg("ContractWrapper")
    field(wrapper,"symbol",1,types.TYPE_STRING)
    field(wrapper,"channel",2,types.TYPE_STRING)
    field(wrapper,"ts",3,types.TYPE_INT64)
    field(wrapper,"depthMerge",2016,types.TYPE_MESSAGE,type_name=".v40.depth.DepthMerge")
    pool=descriptor_pool.DescriptorPool()
    pool.Add(f)
    return message_factory.GetMessageClass(
        pool.FindMessageTypeByName("v40.depth.ContractWrapper")
    )


_DEPTH_WRAPPER=_descriptor_class()


def decode_mexc_futures_depth_protobuf(frame:bytes,*,symbol:str)->dict[str,Any]:
    """Decode binary `ContractWrapper.depthMerge` only.

    Refuse JSON/text, unknown oneof, wrong channel/symbol, zero versions,
    illegal timestamps, malformed levels. Version continuity is checked
    separately by V40ReadOnlyDepthBook.apply_push.
    """
    if type(frame) is not bytes or not 0<len(frame)<=262144:
        raise V40PbDepthInvalid("WS_PB_BINARY_FRAME_INVALID")
    try:
        message=_DEPTH_WRAPPER()
        message.ParseFromString(frame)
    except (DecodeError,ValueError):
        raise V40PbDepthInvalid("WS_PB_DECODE_FAILED") from None
    if message.channel!="push.depth":
        raise V40PbDepthInvalid("WS_PB_NOT_DEPTH_CHANNEL")
    if message.symbol!=symbol:
        raise V40PbDepthInvalid("WS_PB_SYMBOL_MISMATCH")
    if message.ts<=0:
        raise V40PbDepthInvalid("WS_PB_WRAPPER_TS_INVALID")
    if not message.HasField("depthMerge"):
        raise V40PbDepthInvalid("WS_PB_DEPTH_MERGE_MISSING")
    d=message.depthMerge
    if d.beginVersion<=0 or d.endVersion<d.beginVersion:
        raise V40PbDepthInvalid("WS_PB_DEPTH_VERSION_RANGE_INVALID")
    if d.timestamp<=0:
        raise V40PbDepthInvalid("WS_PB_DEPTH_TIMESTAMP_MISSING")
    if d.timestamp>message.ts+100:
        raise V40PbDepthInvalid("WS_PB_DEPTH_TIMESTAMP_FUTURE")
    if len(d.asks)>200 or len(d.bids)>200:
        raise V40PbDepthInvalid("WS_PB_DEPTH_LEVELS_OVER_LIMIT")
    def levels(records:Any)->list[list[Any]]:
        out=[]
        for item in records:
            if not item.price or not item.vol or item.count<0:
                raise V40PbDepthInvalid("WS_PB_DEPTH_LEVEL_INVALID")
            out.append([item.price,item.vol,item.count])
        return out
    return {
        "channel":"push.depth","symbol":message.symbol,"ts":message.ts,
        "data":{
            "begin":d.beginVersion,"end":d.endVersion,
            "bids":levels(d.bids),"asks":levels(d.asks),
        },
    }


def make_mexc_pb_depth_test_frame(
    *,symbol:str,ts:int,begin:int,end:int,
    bids:list[list[Any]],asks:list[list[Any]],
)->bytes:
    """Synthetic fixture only. Never used to produce trading signals."""
    m=_DEPTH_WRAPPER()
    m.channel="push.depth";m.symbol=symbol;m.ts=ts
    d=m.depthMerge
    d.beginVersion=begin;d.endVersion=end;d.timestamp=ts
    for target,levels in ((d.bids,bids),(d.asks,asks)):
        for p,v,c in levels:
            entry=target.add()
            entry.price=str(p);entry.vol=str(v);entry.count=int(c)
    return m.SerializeToString()
