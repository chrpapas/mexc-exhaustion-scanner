"""Mock-only runtime incident writer reconnect regressions."""
import asyncio
import json

import pytest

import app.t100_v40_canary_durable_guardian as guardian
from tests.test_t100_v40_canary_durable_guardian import env,flat,exposed
from tests.test_t100_guardian_durable_incidents import FakeConnection,FakeNotifier,HOOK


class Broken(FakeConnection):
    def __init__(self, mode):
        super().__init__()
        self.mode=mode

    async def fetchrow(self,sql,*args):
        if "INSERT INTO public.t100_guardian_incident_state" in sql:
            if self.mode=="commit_then_disconnect":
                await super().fetchrow(sql,*args)
                raise ConnectionResetError("PRIVATE_DSN")
            if self.mode=="stage":
                raise ConnectionResetError("PRIVATE_DSN")
            if self.mode=="permanent":
                raise RuntimeError("PRIVATE_DSN")
        return await super().fetchrow(sql,*args)

    async def fetch(self,sql,*args):
        if self.mode=="pending":
            raise ConnectionResetError("PRIVATE_DSN")
        return await super().fetch(sql,*args)

    async def fetchval(self,sql,*args):
        if self.mode=="ack" and "SET delivered_at" in sql:
            raise ConnectionResetError("PRIVATE_DSN")
        return await super().fetchval(sql,*args)


def scenario(mode,samples,retries=2,replacement=None):
    original=Broken(mode)
    fresh=replacement or FakeConnection()
    connects=[]
    observed=[]
    logs=[]
    notifier=FakeNotifier(HOOK)

    async def connect(*_):
        connects.append(1)
        if len(connects)==1:
            return original
        # Both sessions share the same durable DB state.
        for key in ("current","revision","latch","seq","events"):
            setattr(fresh,key,getattr(original,key))
        return fresh

    async def observe(_):
        observed.append(1)
        return samples.pop(0)

    async def pause(_):
        pass

    async def run():
        return await guardian.run(
            env(T100_V40_GUARDIAN_DB_TRANSIENT_RETRIES=str(retries)),
            connect=connect,observe=observe,pause=pause,emit=logs.append,
            notifier_factory=lambda *_a,**_k:notifier,max_cycles=1,
        )
    return run,original,fresh,connects,observed,logs,notifier


@pytest.mark.parametrize("mode",["stage","pending"])
def test_transient_runtime_failure_reconnects_with_fresh_observation(mode):
    run,old,new,connects,observed,logs,_=scenario(mode,[flat(),flat()])
    result=asyncio.run(run())
    assert len(connects)==2 and len(observed)==2
    assert old.closed and new.closed
    assert result.guardian_outbox_committed and not result.critical_latched
    assert not result.entry_allowed and not result.live_authorization
    assert json.loads(logs[0])["db_category"]=="TRANSIENT"
    assert "PRIVATE_DSN" not in repr(logs)


def test_uncertain_critical_commit_is_preserved_without_duplicate_critical_alert():
    run,old,new,connects,observed,logs,notifier=scenario(
        "commit_then_disconnect",[exposed(),flat()])
    result=asyncio.run(run())
    assert len(connects)==2 and len(observed)==2
    assert result.critical_latched and not result.entry_allowed
    assert len([e for e in new.events if e["severity"]=="critical"])==1
    assert len([e for e in notifier.sent if e[3]=="critical"])==1


@pytest.mark.parametrize("mode,retries,samples",[
    ("permanent",2,[flat()]),("stage",0,[flat()]),("ack",2,[exposed()]),
])
def test_nonretryable_or_exhausted_failure_remains_fail_closed(mode,retries,samples):
    run,old,new,connects,observed,logs,_=scenario(mode,samples,retries)
    with pytest.raises(guardian.V40DurableGuardianHalted):
        asyncio.run(run())
    assert len(connects)==1 and old.closed
    assert json.loads(logs[0])["retrying"] is False
    assert "PRIVATE_DSN" not in repr(logs)


def test_reconnect_cannot_continue_without_singleton():
    class Locked(FakeConnection):
        async def fetchval(self,sql,*args):
            if "pg_try_advisory_lock" in sql:
                return False
            return await super().fetchval(sql,*args)
    run,old,new,connects,observed,logs,_=scenario("stage",[flat()],replacement=Locked())
    with pytest.raises(guardian.V40DurableGuardianHalted):
        asyncio.run(run())
    assert len(connects)==2 and len(observed)==1
    assert old.closed and new.closed
