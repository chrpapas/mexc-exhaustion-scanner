"""Synthetic slow REST preflight: preserve strong signed bookends but remove
unnecessary sequential GET latency. No network, SQL mutation or MEXC POST.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import time

import pytest

from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_live_v40_candidate_market_witness import (
    MexcV40CandidateMarketWitness,V40CandidateMarketHalted,
    _COUNTRY_PATH,_DEPTH_PREFIX,
)
from tests.test_t100_live_v40_candidate_market_witness import (
    START,END,SYM,Clock,Private,Public,run,
)
from tests.test_t100_v40_first_canary_risk_witness import (
    assets,key,pnl,journal,quote,signal,
)
from app.t100_v40_first_canary_risk_witness import (
    V40FirstCanaryRiskWitness,V40CanaryRiskHalted,
)


class SlowPrivate(Private):
    def __init__(self,delay=.045,*,broken=None):
        super().__init__()
        self.delay=delay
        self.active=0
        self.max_active=0
        self.completed=[]
        self.broken=broken
    async def _private_get(self,path,params=None):
        self.active+=1
        self.max_active=max(self.max_active,self.active)
        try:
            await asyncio.sleep(self.delay)
            if path==self.broken:
                raise TimeoutError("FAKE_PRIVATE_SECRET")
            return await super()._private_get(path,params)
        finally:
            self.active-=1
            self.completed.append(path)


class SlowPublic(Public):
    def __init__(self,delay=.045):
        super().__init__()
        self.delay=delay
    async def get(self,path,*,params=None):
        await asyncio.sleep(self.delay)
        return await super().get(path,params=params)


def factory(*,delay=.045,broken=None,max_cycle_ms=5000,timing_sink=None):
    private=SlowPrivate(delay,broken=broken)
    public=SlowPublic(delay)
    witness=MexcV40CandidateMarketWitness(
        private=ReadOnlyMexcProbe(private),public=public,
        clock_ms=Clock(START,END),
        max_cycle_ms=max_cycle_ms,
        timing_sink=timing_sink,
    )
    return witness,private,public


def test_slow_gets_complete_in_five_bounded_rounds_not_sixteen_serial_reads():
    measurements=[]
    witness,private,public=factory(timing_sink=measurements.append)
    before=time.perf_counter()
    q=run(witness)
    elapsed=time.perf_counter()-before
    assert private.max_active==5
    assert private.active==0
    assert len(private.calls)==14
    assert len(public.calls)==2
    assert [x[1] for x in public.calls]==[
        _COUNTRY_PATH,_DEPTH_PREFIX+SYM,
    ]
    # 16 x 45ms would require >=720ms even before per-request overhead.
    # Five GET rounds should be around 225ms, with generous CI headroom.
    assert elapsed<.65
    assert q.bookended_flat_account is True
    assert q.private_short_cross_1x_settings_bookended is True
    assert q.entry_allowed is False and q.live_authorization is False
    assert len(measurements)==1
    msg=measurements[0]
    assert msg["status"]=="V40_MARKET_GET_TIMINGS"
    assert msg["symbol"]==SYM
    assert msg["exchange_posts"]==0
    assert len(msg["requests"])==16
    assert all(x["latency_ms"]>=0 for x in msg["requests"])
    assert [x["step"] for x in msg["requests"] if x["step"].startswith("before.")] == [
        "before.positions","before.stops","before.counts",
        "before.assets","before.mode",
    ]
    assert [x["step"] for x in msg["requests"] if x["step"].startswith("after.")] == [
        "after.positions","after.stops","after.counts",
        "after.assets","after.mode",
    ]
    assert "FAKE_PRIVATE_SECRET" not in str(msg)


def test_failed_parallel_inventory_get_drains_others_before_fail_closed():
    witness,private,public=factory(
        broken="/api/v1/private/position/open_positions",
    )
    with pytest.raises(V40CandidateMarketHalted,match="MARKET_SIGNED_GET_FAILED"):
        run(witness)
    assert private.active==0
    assert len(private.completed)==5
    assert public.calls==[]
    assert private.max_active==5


def test_hard_five_second_ceiling_is_enforced_during_pending_signed_gets():
    witness,private,public=factory(delay=.2,max_cycle_ms=90)
    start=time.perf_counter()
    with pytest.raises(V40CandidateMarketHalted,match="MARKET_TOTAL_CYCLE_STALE"):
        run(witness)
    assert time.perf_counter()-start<.5
    assert private.active==0
    assert public.calls==[]


def test_timing_callback_cannot_break_market_safety_checks():
    def broken_sink(msg):
        raise RuntimeError("FAKE_LOGGER_ERROR")
    witness,private,public=factory(timing_sink=broken_sink)
    q=run(witness)
    assert q.bookended_flat_account


def test_three_independent_signed_and_sql_checks_overlap_but_assets_remain_after():
    from datetime import datetime,timezone
    from types import SimpleNamespace
    events=[]
    active=0
    peak=0
    market=object.__new__(MexcV40CandidateMarketWitness)
    async def observe(_):
        events.append("BOOKEND")
        return quote(int(datetime.now(timezone.utc).timestamp()*1000))
    async def signed_assets():
        events.append("SIGNED_ASSETS")
        return assets()
    market.observe=observe
    market.private=SimpleNamespace(raw_account_assets=signed_assets)
    async def slow(label,value):
        nonlocal active,peak
        active+=1
        peak=max(peak,active)
        events.append(label+"_START")
        try:
            await asyncio.sleep(.05)
            return value
        finally:
            active-=1
            events.append(label+"_END")
    diagnostics=[]
    witness=V40FirstCanaryRiskWitness(
        market=market,
        get_permissions=lambda:slow("KEY",key()),
        get_daily_loss=lambda:slow("LOSS",pnl()),
        get_runtime_journal=lambda:slow("JOURNAL",journal()),
        timing_sink=diagnostics.append,
    )
    live=replace(signal(),admission_open_ts=int(datetime.now(timezone.utc).timestamp())-90)
    risk,terms=asyncio.run(witness.inspect(live))
    assert peak==3 and active==0
    assert events[0]=="BOOKEND"
    assert events[1:4]==["KEY_START","LOSS_START","JOURNAL_START"]
    assert all(x.endswith("_END") for x in events[4:7])
    assert events[7:]==["SIGNED_ASSETS","BOOKEND"]
    assert risk.no_unresolved_mutations
    assert terms.private_order_permission_verified
    assert diagnostics[0]["status"]=="V40_CANARY_INDEPENDENT_READ_TIMINGS"
    assert len(diagnostics[0]["requests"])==3


def test_independent_failure_waits_for_other_checks_and_never_continues_assets():
    from datetime import datetime,timezone
    from types import SimpleNamespace
    market=object.__new__(MexcV40CandidateMarketWitness)
    completed=[]
    async def observe(_):
        return quote(int(datetime.now(timezone.utc).timestamp()*1000))
    async def signed_assets():
        raise AssertionError("MUST_NOT_READ_ASSETS_AFTER_FAILURE")
    market.observe=observe
    market.private=SimpleNamespace(raw_account_assets=signed_assets)
    async def provider(name,ret):
        await asyncio.sleep(.025)
        completed.append(name)
        if name=="LOSS":
            raise RuntimeError("SECRET_SQL_PASSWORD")
        return ret
    witness=V40FirstCanaryRiskWitness(
        market=market,
        get_permissions=lambda:provider("KEY",key()),
        get_daily_loss=lambda:provider("LOSS",pnl()),
        get_runtime_journal=lambda:provider("JOURNAL",journal()),
    )
    with pytest.raises(V40CanaryRiskHalted,match="V40_CANARY_RISK_DAILY_LOSS_UNEXPECTED") as err:
        asyncio.run(witness.inspect(signal()))
    assert sorted(completed)==["JOURNAL","KEY","LOSS"]
    assert "SECRET_SQL_PASSWORD" not in str(err.value)
