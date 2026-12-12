"""Incident-preserving 010: only exact 009 timeout critical and fresh signed FLAT."""
from dataclasses import replace
import pytest

from app import t100_v40_guardian_recovery_010 as m
from app.t100_v40_guardian_recovery_009 import RECOVERY_SCOPE_009
from tests.test_t100_v40_canary_durable_guardian import flat


class DB:
    def __init__(self):
        self.states={
            scope:dict(
                last_status=m.GOOD_STATUS,last_alert=False,
                critical_latched=True,revision=200,recently_healthy=True,
            ) for scope,_ in m._OLD_SCOPES
        }
        self.states[m.RECOVERY_SCOPE_010]=None
        self.outboxes={
            scope:dict(
                total=n,observer_critical=n,other_critical=0,pending=0,
                nov19_open_orders_http_5xx=int(scope==m.RECOVERY_SCOPE_005),
                nov19_after_positions_http_5xx=int(scope==m.RECOVERY_SCOPE_005),
                nov21_before_positions_timeout=int(scope==m.RECOVERY_SCOPE_006),
                nov23_first_stops_http_5xx=int(scope==m.RECOVERY_SCOPE_007),
                nov30_tag_staging=int(scope==m.RECOVERY_SCOPE_008),
                dec01_hedge_mode_timeout=int(scope==RECOVERY_SCOPE_009),
                nov15_window=int(scope==m.RECOVERY_SCOPE_004),
                nov16_window=int(scope==m.RECOVERY_SCOPE_004),
                nov17_window=int(scope==m.RECOVERY_SCOPE_004),
            ) for scope,n in m._OLD_SCOPES
        }
        self.inserted=[]
    async def fetchrow(self,sql,*args):
        if "INSERT INTO public.t100_guardian_incident_state" in sql:
            assert args==(m.RECOVERY_SCOPE_010,m.AUDIT_STATUS,False)
            self.inserted.append(args)
            return dict(revision=1,critical_latched=False)
        if "FROM public.t100_guardian_incident_state" in sql:
            return self.states[args[0]]
        if "FROM public.t100_guardian_incident_outbox" in sql:
            assert args[1]==m.HISTORIC_CRITICAL
            return self.outboxes[args[0]]
        raise AssertionError("unexpected SQL")
    async def fetchval(self,*args):
        return 0
    async def fetch(self,*args):
        return []


def env():
    result={"T100_V40_GUARDIAN_AUDITED_ROLLOVER":"true"}
    for n in ("005","006","007","008","009","010"):
        result[f"T100_V40_GUARDIAN_RECOVERY_{n}_OPERATOR_APPROVED"]="true"
    return result


async def recover(db,*,readings=None,overrides=None):
    seen=[]
    readings=iter(readings or [
        replace(flat(),ledger_provenance_verified=True),
        replace(flat(),ledger_provenance_verified=True),
    ])
    async def observer(_):
        seen.append("fresh_signed_get")
        return next(readings)
    async def pause(_):
        seen.append("pause")
    x=await m.select_tenth_reviewed_scope(
        db,env=overrides or env(),observe=observer,pause=pause,
    )
    return x,seen


@pytest.mark.asyncio
async def test_exact_prior_009_timeout_delivered_history_only_creates_new_scope():
    db=DB()
    state_before={k:v.copy() for k,v in db.states.items() if v is not None}
    result,events=await recover(db)
    assert result[0]==m.RECOVERY_SCOPE_010
    assert result[1].startswith("NEW_RECOVERY_010")
    assert events==["fresh_signed_get","pause","fresh_signed_get"]
    assert len(db.inserted)==1
    assert all(db.states[k]==v for k,v in state_before.items())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault",["timeout_missing","extra_critical","pending","unlatched"])
async def test_inexact_history_fails_closed(fault):
    db=DB()
    if fault=="timeout_missing":
        db.outboxes[m.RECOVERY_SCOPE_009]["dec01_hedge_mode_timeout"]=0
    if fault=="extra_critical":
        db.outboxes[m.RECOVERY_SCOPE_009]["total"]=2
    if fault=="pending":
        db.outboxes[m.RECOVERY_SCOPE_009]["pending"]=1
    if fault=="unlatched":
        db.states[m.RECOVERY_SCOPE_009]["critical_latched"]=False
    with pytest.raises(m.V40GuardianRecovery010Halted):
        await recover(db)
    assert db.inserted==[]


@pytest.mark.asyncio
async def test_missing_010_operator_approval_and_nonflat_are_non_authorizing():
    db=DB()
    d=env()
    del d["T100_V40_GUARDIAN_RECOVERY_010_OPERATOR_APPROVED"]
    with pytest.raises(m.V40GuardianRecovery010Halted):
        await recover(db,overrides=d)
    assert db.inserted==[]
    nonflat=replace(flat(),ledger_provenance_verified=False)
    with pytest.raises(m.V40GuardianRecovery010Halted):
        await recover(DB(),readings=[nonflat,nonflat])
