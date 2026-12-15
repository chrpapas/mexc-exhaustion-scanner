"""Incident-preserving 011 requires retired-flat proof, never a latch reset."""
from dataclasses import replace
from pathlib import Path
import pytest

from app import t100_v40_guardian_recovery_011 as m
from app.t100_v40_guardian_recovery_010 import RECOVERY_SCOPE_010
from tests.test_t100_v40_canary_durable_guardian import flat


class DB:
    def __init__(self):
        self.states={
            scope:dict(last_status=m.GOOD_STATUS,last_alert=False,
                       critical_latched=True,revision=200)
            for scope,_ in m._OLD_SCOPES
        }
        self.states[RECOVERY_SCOPE_010]=dict(
            last_status=m.HISTORIC_CRITICAL,last_alert=True,
            critical_latched=True,revision=5,
        )
        self.states[m.RECOVERY_SCOPE_011]=None
        self.outboxes={
            scope:dict(total=n or 2,observer_critical=n or 2,
                       other_critical=0,pending=0)
            for scope,n in m._OLD_SCOPES
        }
        self.inserted=[]

    async def fetchrow(self,sql,*args):
        if "INSERT INTO public.t100_guardian_incident_state" in sql:
            assert args==(m.RECOVERY_SCOPE_011,m.AUDIT_STATUS,False)
            self.inserted.append(args)
            return dict(revision=1,critical_latched=False)
        if "FROM public.t100_guardian_incident_state" in sql:
            return self.states[args[0]]
        if "FROM public.t100_guardian_incident_outbox" in sql:
            assert args[1]==m.HISTORIC_CRITICAL
            return self.outboxes[args[0]]
        raise AssertionError("unexpected SQL")

    async def fetch(self,*args):
        return []

    async def fetchval(self,*args):
        return 0


def env():
    result={"T100_V40_GUARDIAN_AUDITED_ROLLOVER":"true"}
    for n in ("005","006","007","008","009","010","011"):
        result[f"T100_V40_GUARDIAN_RECOVERY_{n}_OPERATOR_APPROVED"]="true"
    return result


def retired_flat():
    return replace(
        flat(),ledger_provenance_verified=True,
        legacy_retirement_archive_verified=True,
    )


async def recover(db,*,readings=None,overrides=None):
    seen=[]
    readings=iter(readings or [retired_flat(),retired_flat()])
    async def observer(_):
        seen.append("fresh_signed_get")
        return next(readings)
    async def pause(_):
        seen.append("pause")
    result=await m.select_eleventh_reviewed_scope(
        db,env=overrides or env(),observe=observer,pause=pause,
    )
    return result,seen


@pytest.mark.asyncio
async def test_delivered_history_and_two_retired_flat_reads_create_clean_scope():
    db=DB()
    before={k:v.copy() for k,v in db.states.items() if v is not None}
    result,events=await recover(db)
    assert result[0]==m.RECOVERY_SCOPE_011
    assert result[1].startswith("NEW_RECOVERY_011")
    assert events==["fresh_signed_get","pause","fresh_signed_get"]
    assert len(db.inserted)==1
    assert all(db.states[k]==v for k,v in before.items())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault",[
    "approval","pending","unlatched","other_critical","retirement","nonflat",
])
async def test_missing_history_or_current_protection_fails_closed(fault):
    db=DB()
    readings=None
    overrides=None
    if fault=="approval":
        overrides=env()
        del overrides["T100_V40_GUARDIAN_RECOVERY_011_OPERATOR_APPROVED"]
    if fault=="pending":
        db.outboxes[RECOVERY_SCOPE_010]["pending"]=1
    if fault=="unlatched":
        db.states[RECOVERY_SCOPE_010]["critical_latched"]=False
    if fault=="other_critical":
        db.outboxes[RECOVERY_SCOPE_010]["other_critical"]=1
    if fault=="retirement":
        bad=replace(retired_flat(),legacy_retirement_archive_verified=False)
        readings=[bad,bad]
    if fault=="nonflat":
        bad=replace(retired_flat(),monitored_account_flat=False)
        readings=[bad,bad]
    with pytest.raises(m.V40GuardianRecovery011Halted):
        await recover(db,readings=readings,overrides=overrides)
    assert db.inserted==[]


@pytest.mark.asyncio
async def test_existing_scope_is_sticky_and_does_not_run_another_reset():
    db=DB()
    db.states[m.RECOVERY_SCOPE_011]=dict(
        last_status=m.HISTORIC_CRITICAL,last_alert=True,critical_latched=True,
    )
    result,events=await recover(db)
    assert result==(m.RECOVERY_SCOPE_011,"EXISTING_RECOVERY_011_SCOPE_STICKY")
    assert events==[] and db.inserted==[]


def test_render_blueprints_preserve_complete_read_only_monitoring_controls():
    root=Path(__file__).resolve().parents[1]
    guardian=(root/"deploy/v40-canary-guardian.render.yaml").read_text()
    application=(root/"deploy/v40-portfolio-application.render.yaml").read_text()
    for text in (guardian,application):
        assert "autoDeployTrigger: off" in text
        assert "T100_EXECUTION_MODE\n        value: paper" in text
        assert "T100_LIVE_ORDER_API_ENABLED\n        value: \"false\"" in text
        assert "T100_LIVE_KILL_SWITCH\n        value: \"true\"" in text
    assert "T100_V40_GUARDIAN_REUSE_V40_RUNTIME_DB\n        value: \"false\"" in guardian
    assert "T100_V40_GUARDIAN_LEDGER_READONLY_DSN\n        sync: false" in guardian
    assert "T100_V40_GUARDIAN_RECOVERY_011_OPERATOR_APPROVED\n        value: \"true\"" in guardian
    assert "T100_V40_GUARDIAN_RECOVERY_012_OPERATOR_APPROVED\n        value: \"true\"" in guardian
    assert "T100_V40_GUARDIAN_DB_TRANSIENT_RETRIES\n        value: \"2\"" in guardian
    assert "T100_V40_PORTFOLIO_APPLICATION_ENABLED\n        value: \"true\"" in application
    assert "T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED\n        value: \"true\"" in application
    assert "EXECUTION_ENABLED\n        value: \"false\"" in application
