"""Connection-isolation recovery 012 preserves scope 011 and all history."""
from dataclasses import replace
import pytest

from app import t100_v40_guardian_recovery_012 as m
from app.t100_v40_guardian_recovery_011 import RECOVERY_SCOPE_011
from tests.test_t100_v40_guardian_recovery_011 import (
    DB as BaseDB, env as base_env, retired_flat,
)


class DB(BaseDB):
    async def fetchrow(self,sql,*args):
        if "INSERT INTO public.t100_guardian_incident_state" in sql:
            assert args==(m.RECOVERY_SCOPE_012,m.AUDIT_STATUS,False)
            self.inserted.append(args)
            return dict(revision=1,critical_latched=False)
        return await super().fetchrow(sql,*args)


def db():
    value=DB()
    value.states[RECOVERY_SCOPE_011]=dict(
        last_status=m.HISTORIC_CRITICAL,last_alert=True,
        critical_latched=True,revision=5,
    )
    value.states[m.RECOVERY_SCOPE_012]=None
    value.outboxes[RECOVERY_SCOPE_011]=dict(
        total=2,observer_critical=2,other_critical=0,pending=0,
    )
    return value


def env():
    value=base_env()
    value["T100_V40_GUARDIAN_RECOVERY_012_OPERATOR_APPROVED"]="true"
    return value


async def recover(connection,*,readings=None,overrides=None):
    seen=[]
    readings=iter(readings or [retired_flat(),retired_flat()])
    async def observer(_):
        seen.append("fresh_signed_get")
        return next(readings)
    async def pause(_):
        seen.append("pause")
    result=await m.select_twelfth_reviewed_scope(
        connection,env=overrides or env(),observe=observer,pause=pause,
    )
    return result,seen


@pytest.mark.asyncio
async def test_delivered_history_and_two_flat_reads_create_scope_012():
    connection=db()
    before={k:v.copy() for k,v in connection.states.items() if v is not None}
    result,events=await recover(connection)
    assert result[0]==m.RECOVERY_SCOPE_012
    assert result[1].startswith("NEW_RECOVERY_012")
    assert events==["fresh_signed_get","pause","fresh_signed_get"]
    assert len(connection.inserted)==1
    assert all(connection.states[k]==v for k,v in before.items())


@pytest.mark.asyncio
@pytest.mark.parametrize("fault",["approval","pending","unlatched","nonflat","retirement"])
async def test_missing_history_or_current_protection_fails_closed(fault):
    connection=db()
    overrides=None
    readings=None
    if fault=="approval":
        overrides=env()
        del overrides["T100_V40_GUARDIAN_RECOVERY_012_OPERATOR_APPROVED"]
    if fault=="pending":
        connection.outboxes[RECOVERY_SCOPE_011]["pending"]=1
    if fault=="unlatched":
        connection.states[RECOVERY_SCOPE_011]["critical_latched"]=False
    if fault=="nonflat":
        bad=replace(retired_flat(),monitored_account_flat=False)
        readings=[bad,bad]
    if fault=="retirement":
        bad=replace(retired_flat(),legacy_retirement_archive_verified=False)
        readings=[bad,bad]
    with pytest.raises(m.V40GuardianRecovery012Halted):
        await recover(connection,readings=readings,overrides=overrides)
    assert connection.inserted==[]


@pytest.mark.asyncio
async def test_existing_scope_012_is_sticky_without_another_reset():
    connection=db()
    connection.states[m.RECOVERY_SCOPE_012]=dict(
        last_status=m.HISTORIC_CRITICAL,last_alert=True,critical_latched=True,
    )
    result,events=await recover(connection)
    assert result==(m.RECOVERY_SCOPE_012,"EXISTING_RECOVERY_012_SCOPE_STICKY")
    assert events==[] and connection.inserted==[]
