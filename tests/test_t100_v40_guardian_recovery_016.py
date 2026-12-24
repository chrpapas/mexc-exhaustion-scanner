"""Offline reviewed UID incident generation; never modifies production."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime

import pytest

from app import t100_v40_guardian_recovery_016 as m
from tests.test_t100_v40_guardian_recovery_015 import env as prior_env, verified_flat
from tests.test_t100_v40_guardian_post_gate import FakeConnection, FakePool
from app.t100_v40_guardian_post_gate import PostgresV40GuardianPostGate


class DB:
    def __init__(self):
        self.old = dict(last_status=m.GOOD_STATUS,last_alert=False,
                        critical_latched=True,revision=42506)
        self.new = None
        self.rows = [
            dict(seq=seq, scope_sha256=m.RECOVERY_SCOPE_015, code=m.HISTORIC_CRITICAL,
                 severity="critical", created_at=datetime.fromisoformat(created),
                 delivered_at=datetime.fromisoformat(delivered))
            for seq,created,delivered in m.REVIEWED
        ]
        self.pending = 0
        self.inserts = []

    async def fetchrow(self, sql, *args):
        if "INSERT INTO public.t100_guardian_incident_state" in sql:
            assert args == (m.RECOVERY_SCOPE_016,m.AUDIT_STATUS,False)
            assert self.new is None
            self.inserts.append(args)
            self.new = dict(last_status=m.AUDIT_STATUS,last_alert=False,
                            critical_latched=False,revision=1)
            return self.new
        assert "FROM public.t100_guardian_incident_state" in sql
        assert args[0] in (m.RECOVERY_SCOPE_015,m.RECOVERY_SCOPE_016)
        return self.old if args[0] == m.RECOVERY_SCOPE_015 else self.new

    async def fetch(self, sql, *args):
        assert args == (m.SCOPE014_REVIEWED_SEQ,m.RECOVERY_SCOPE_016)
        return deepcopy(self.rows)

    async def fetchval(self, sql, *args):
        assert args == (m.RECOVERY_SCOPE_015,)
        return self.pending


def env():
    return {**prior_env(),m.APPROVAL_KEY:"true"}


async def recover(db, readings=None, values=None):
    seen=[]
    beats=iter(readings if readings is not None else [verified_flat(),verified_flat()])
    async def observe(_):
        seen.append("fresh")
        return next(beats)
    async def pause(seconds):
        assert seconds == 3.0
        seen.append("pause")
    result=await m.select_sixteenth_reviewed_scope(
        db,env=env() if values is None else values,observe=observe,pause=pause)
    return result,seen


@pytest.mark.asyncio
async def test_exact_reviewed_incidents_two_flats_and_preserved_history():
    db=DB()
    old=deepcopy(db.old)
    rows=deepcopy(db.rows)
    result,seen=await recover(db)
    assert result[0]==m.RECOVERY_SCOPE_016
    assert seen==["fresh","pause","fresh"]
    assert db.old==old and db.rows==rows and len(db.inserts)==1
    assert db.new["critical_latched"] is False
    db.new.update(last_status=m.GOOD_STATUS,critical_latched=True,revision=5)
    result,seen=await recover(db)
    assert result==(m.RECOVERY_SCOPE_016,"EXISTING_RECOVERY_016_SCOPE_STICKY")
    assert seen==[] and len(db.inserts)==1 and db.new["critical_latched"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("change",["extra","scope","date","delivery","pending","old_latch","uid","unowned","approval"])
async def test_recovery_refuses_incomplete_or_new_incident_evidence(change):
    db=DB()
    values=env()
    beats=[verified_flat(),verified_flat()]
    if change=="extra":
        db.rows.append({**db.rows[-1],"seq":61})
    elif change=="scope":
        db.rows[0]["scope_sha256"]="a"*64
    elif change=="date":
        db.rows[0]["created_at"]=db.rows[1]["created_at"]
    elif change=="delivery":
        db.rows[0]["delivered_at"]=None
    elif change=="pending":
        db.pending=1
    elif change=="old_latch":
        db.old["critical_latched"]=False
    elif change=="uid":
        beats[1]=replace(beats[1],account_uid_bound=False)
    elif change=="unowned":
        beats[1]=replace(beats[1],unexpected_orders=1)
    else:
        values.pop(m.APPROVAL_KEY)
    with pytest.raises(m.V40GuardianRecovery016Halted):
        await recover(db,beats,values)
    assert db.inserts==[] and db.new is None


class GateConnection(FakeConnection):
    async def fetchrow(self,sql,*args):
        assert args == (m.RECOVERY_SCOPE_016,)
        if "t100_guardian_incident_state" in sql:
            return self.state
        if "t100_guardian_incident_outbox" in sql:
            return self.outbox
        raise AssertionError(sql)


@pytest.mark.asyncio
async def test_gate_requires_configured_new_scope_fresh_no_latch_no_fallback():
    conn=GateConnection()
    gate=PostgresV40GuardianPostGate(FakePool(conn),reviewed_scope=m.reviewed_scope_for_env(env()))
    assert (await gate.verify()).critical_latch_absent
    conn.state["last_status"]=m.HISTORIC_CRITICAL
    assert not (await gate.verify()).critical_latch_absent
    conn.state["last_status"]=m.GOOD_STATUS
    conn.state["critical_latched"]=True
    assert not (await gate.verify()).critical_latch_absent
    conn.state=None
    assert not (await gate.verify()).critical_latch_absent
