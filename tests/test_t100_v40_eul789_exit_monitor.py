from decimal import Decimal as D
from app.t100_v40_eul789_exit_monitor import valid_config,policy_replay,report,FLAG
from app.t100_v40_unreleased_exit_policy import V40CompletedBar,V40ExitCheckpoint

def checkpoint():
    return V40ExitCheckpoint("100","EUL_USDT",D("100"),1801,D("175"))

def test_monitor_excludes_mutation_modes():
    env={FLAG:"true","T100_V40_ACCOUNT_PROFILE":"DEDICATED_WEB_PILOT"}
    assert valid_config(env)
    for key in ("T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED","T100_V40_EMERGENCY_EXIT_ENABLED",
                "T100_V40_EUL789_RECOVERY_ENABLED","T100_V40_EUL789_SQL_COMMIT_APPROVED",
                "T100_V40_FULL_PORTFOLIO_WIRING_ENABLED"):
        assert not valid_config({**env,key:"true"})
    assert report("TEST")["mexc_posts"]==0
    assert not report("TEST")["actual_exit_management_active"]

def test_wait_and_hold_then_trail_proposal_no_assumed_amendment():
    cp=checkpoint()
    assert policy_replay(cp,[],tick=D(".01"),now_ts=3600)["policy_status"]=="WAIT_FIRST_COMPLETE_POST_FILL_MIN30"
    hold=V40CompletedBar(3600,D("100"),D("101"),D("90"),D("95"))
    arm=V40CompletedBar(5400,D("95"),D("96"),D("85"),D("85.1"))
    later=V40CompletedBar(7200,D("85.1"),D("90"),D("80"),D("81"))
    r=policy_replay(cp,[hold,arm,later],tick=D(".01"),now_ts=9000)
    assert r["policy_status"]=="NATIVE_STOP_TIGHTENING_PROPOSED_UNAUTHORIZED"
    assert r["completed_bars_processed"]==2
    assert D(r["modeled_stop"])==D("85.5")
    assert r["requires_real_exchange_readback"]

def test_adverse_first_and_gap():
    cp=checkpoint()
    b=V40CompletedBar(3600,D("100"),D("175"),D("80"),D("90"))
    r=policy_replay(cp,[b],tick=D(".01"),now_ts=5400)
    assert r["policy_status"]=="NATIVE_STOP_MAY_HAVE_TRIGGERED_RECONCILE_ONLY"
    assert D(r["modeled_exit_price"])==D("175")
    gap=V40CompletedBar(5400,D("100"),D("101"),D("90"),D("95"))
    assert policy_replay(cp,[gap],tick=D(".01"),now_ts=7200)["policy_status"]=="FROZEN_V40_GAP_OR_PRE_ENTRY_CANDLE_HALT"

def test_public_completed_min30_fallback_is_exact_and_gap_free():
    from app.t100_v40_eul789_exit_monitor import parse_public_bars
    import pytest
    data={"time":[3600,5400],"open":[100,95],"high":[101,96],"low":[90,85],"close":[95,85.1]}
    payload={"success":True,"data":data}
    bars=parse_public_bars(payload,due=[3600,5400],now_ts=7208)
    assert len(bars)==2
    assert bars[1].close==D("85.1")
    assert D(policy_replay(checkpoint(),bars,tick=D(".01"),now_ts=7208)["modeled_stop"])==D("85.5")
    with pytest.raises(ValueError,match="NOT_FINAL"):
        parse_public_bars(payload,due=[3600,5400],now_ts=7207)
    with pytest.raises(ValueError,match="GAP"):
        parse_public_bars(payload,due=[3600,5400,7200],now_ts=9008)
    with pytest.raises(ValueError,match="TIMESTAMP"):
        parse_public_bars({"success":True,"data":{**data,"time":[3600,3600]}},due=[3600],now_ts=7208)

def test_operator_market_assumption_never_overrides_explicit_limit_or_other_stop_errors(monkeypatch):
    from app import t100_v40_eul789_exit_monitor as m
    from types import SimpleNamespace
    def audit(**kwargs):
        s=kwargs["stop"]
        return SimpleNamespace(active_native_full_volume_market_sl_observed=s.get("stopLossType")==0 and s.get("errorCode")==0)
    monkeypatch.setattr(m,"assess_native_short_market_stop_row",audit)
    row={"id":99,"stopLossPrice":"1.7364","errorCode":0}
    def run(a,b,c):
        return m.operator_market_observation(open_stops=[a,b],listed_stop=c,
            symbol=m.SYMBOL,position_id="1",quantity=D("125"),stop_price=D("1.7364"),entry_order_id="2")
    assert run(row,row,row)=="MARKET_OPERATOR_CONFIRMED_API_OMITTED"
    assert "stopLossType" not in row
    assert run(row,row,{**row,"stopLossType":1})=="CONTRADICTORY_TYPE"
    assert run(row,row,{**row,"stopLossType":None})=="CONTRADICTORY_TYPE"
    assert run(row,row,{**row,"errorCode":7})=="OTHER_STOP_FIELDS_UNVERIFIED"
    assert run(row,row,{**row,"id":100})=="UNVERIFIED"

def test_operator_checkpoint_candidate_reconstructs_entry_without_persisting_or_mutating():
    from app import t100_v40_eul789_exit_monitor as m
    from types import SimpleNamespace
    import pytest
    order=dict(externalOid=m.OID,orderId="100",symbol=m.SYMBOL,side=3,state=3,
               positionId="10",dealVol=D("125"),dealAvgPrice=D(".9875"))
    position=dict(positionId="10",symbol=m.SYMBOL,positionType=2,state=1,
                  openType=2,leverage=1,holdVol=D("125"),holdAvgPrice=D(".9875"))
    stop=dict(id="99",positionId="10",symbol=m.SYMBOL,state=1,
              stopLossPrice=D("1.7364"),vol=D("125"))
    fill=SimpleNamespace(side="OPEN_SHORT",strategy_fully_filled_order_complete=True,
         symbol=m.SYMBOL,order_id="100",position_id="10",deal_volume=D("125"),
         average_price=D(".9875"),fills=[SimpleNamespace(timestamp_ms=1801000)])
    args=dict(order=order,position=position,stop=stop,fill_set=fill,
              operator_observation="MARKET_OPERATOR_CONFIRMED_API_OMITTED",
              volume=D("125"),intended_stop=D("1.7364"))
    cp,policy=m.prepare_operator_checkpoint_candidate(**args)
    assert cp.checkpoint_version==1 and cp.lifecycle_state=="OPEN"
    assert cp.contracts==D("125") and cp.entry_price==D(".9875")
    assert policy.filled_at_ts==1801
    assert "stopLossType" not in stop
    bar=V40CompletedBar(3600,D(".99"),D("1.01"),D(".97"),D(".98"))
    assert m.policy_replay(policy,[bar],tick=D(".0001"),now_ts=5400)["policy_status"]=="KEEP_VERIFIED_NATIVE_STOP"
    assert m.prepare_operator_checkpoint_candidate(**args)==(cp,policy)
    with pytest.raises(ValueError,match="OPERATOR_STOP_OBSERVATION_UNVERIFIED"):
        m.prepare_operator_checkpoint_candidate(**{**args,"operator_observation":"UNVERIFIED"})
    with pytest.raises(ValueError,match="RECOVERY_CHECKPOINT_FILL_DRIFT"):
        m.prepare_operator_checkpoint_candidate(**{**args,"fill_set":SimpleNamespace(**{**vars(fill),"deal_volume":D("124")})})

def test_scanner_public_parity_requires_exact_each_ohlc_field():
    from app.t100_v40_eul789_exit_monitor import compare_completed_bar_sources
    from dataclasses import replace
    import pytest
    bar=V40CompletedBar(3600,D("100"),D("101"),D("90"),D("95"))
    same=compare_completed_bar_sources([bar],[bar])
    assert same["scanner_public_parity_verified"]
    assert same["scanner_public_bars_compared"]==1
    for field,value in (("open_ts",5400),("open",D("99")),("high",D("102")),
                        ("low",D("89")),("close",D("96"))):
        result=compare_completed_bar_sources([bar],[replace(bar,**{field:value})])
        assert not result["scanner_public_parity_verified"]
        assert result["scanner_public_first_mismatch"]=={"open_ts":3600,"fields":[field]}
    with pytest.raises(ValueError,match="WINDOW_MISMATCH"):
        compare_completed_bar_sources([bar],[])
