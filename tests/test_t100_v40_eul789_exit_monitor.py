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
