"""Incident preserving TAG756 009: only exact delivered prior critical and fresh FLAT."""
from dataclasses import replace
import pytest

from app import t100_v40_guardian_recovery_009 as m
from tests.test_t100_v40_canary_durable_guardian import flat


class DB:
    def __init__(self):
        self.states={
            scope:dict(
                last_status=m.GOOD_STATUS,last_alert=False,
                critical_latched=True,revision=200,recently_healthy=True,
            ) for scope,_ in m._OLD_SCOPES
        }
        self.states[m.RECOVERY_SCOPE_009]=None
        self.outboxes={
            scope:dict(
                total=n,observer_critical=n,other_critical=0,pending=0,
                nov19_open_orders_http_5xx=int(scope==m.RECOVERY_SCOPE_005),
                nov19_after_positions_http_5xx=int(scope==m.RECOVERY_SCOPE_005),
                nov21_before_positions_timeout=int(scope==m.RECOVERY_SCOPE_006),
                nov23_first_stops_http_5xx=int(scope==m.RECOVERY_SCOPE_007),
                nov30_tag_staging=int(scope==m.RECOVERY_SCOPE_008),
                nov15_window=int(scope==m.RECOVERY_SCOPE_004),
                nov16_window=int(scope==m.RECOVERY_SCOPE_004),
                nov17_window=int(scope==m.RECOVERY_SCOPE_004),
            ) for scope,n in m._OLD_SCOPES
        }
        self.inserted=[]
    async def fetchrow(self,sql,*args):
        if "INSERT INTO public.t100_guardian_incident_state" in sql:
            assert args==(m.RECOVERY_SCOPE_009,m.AUDIT_STATUS,False)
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
    for n in ("005","006","007","008","009"):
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
    x=await m.select_ninth_reviewed_scope(
        db,env=overrides or env(),observe=observer,pause=pause,
    )
    return x,seen


@pytest.mark.asyncio
async def test_exact_tag756_delivered_history_only_creates_new_unlatched_scope():
    db=DB()
    state_before={k:v.copy() for k,v in db.states.items() if v is not None}
    result,events=await recover(db)
    assert result[0]==m.RECOVERY_SCOPE_009
    assert result[1].startswith("NEW_RECOVERY_009")
    assert events==["fresh_signed_get","pause","fresh_signed_get"]
    assert len(db.inserted)==1
    assert all(db.states[k]==v for k,v in state_before.items())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault",["tag_missing","extra_critical","pending","unlatched"])
async def test_inexact_history_fails_closed(fault):
    db=DB()
    if fault=="tag_missing":
        db.outboxes[m.RECOVERY_SCOPE_008]["nov30_tag_staging"]=0
    if fault=="extra_critical":
        db.outboxes[m.RECOVERY_SCOPE_008]["total"]=2
    if fault=="pending":
        db.outboxes[m.RECOVERY_SCOPE_008]["pending"]=1
    if fault=="unlatched":
        db.states[m.RECOVERY_SCOPE_008]["critical_latched"]=False
    with pytest.raises(m.V40GuardianRecovery009Halted):
        await recover(db)
    assert db.inserted==[]


@pytest.mark.asyncio
async def test_missing_009_operator_approval_and_nonflat_are_non_authorizing():
    db=DB()
    d=env()
    del d["T100_V40_GUARDIAN_RECOVERY_009_OPERATOR_APPROVED"]
    with pytest.raises(m.V40GuardianRecovery009Halted):
        await recover(db,overrides=d)
    assert db.inserted==[]
    nonflat=replace(flat(),ledger_provenance_verified=False)
    with pytest.raises(m.V40GuardianRecovery009Halted):
        await recover(DB(),readings=[nonflat,nonflat])
