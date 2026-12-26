"""Independent guardian's immutable incident DB must permit fresh flat scope.

All tests are networkless. No MEXC API keys or trading permissions.
"""
import asyncio

import pytest

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_guardian_recovery_015 import ACTIVE_REVIEWED_SCOPE
from app.t100_v40_guardian_post_gate import (
    PostgresV40GuardianPostGate,
)


class Context:
    def __init__(self,connection):
        self.connection=connection
    async def __aenter__(self):
        return self.connection
    async def __aexit__(self,*args):
        return False


class FakeConnection:
    def __init__(self):
        self.role=TARGET_ROLE
        self.db=EXPECTED_DATABASE
        self.readonly="on"
        self.isolation="repeatable read"
        self.state={
            "last_status":"OBSERVER_V40_CANARY_FLAT_DOUBLE_GET",
            "last_alert":False,
            "critical_latched":False,
            "revision":4,
            "fresh":True,
            "not_future":True,
        }
        self.outbox={"critical_total":0,"pending_total":0}
        self.queries=[]
        self.pending_rows=None
    def transaction(self,**kwargs):
        assert kwargs=={"isolation":"repeatable_read","readonly":True}
        return Context(self)
    async def fetchval(self,sql):
        self.queries.append(sql)
        if sql=="SELECT current_user":return self.role
        if sql=="SELECT current_database()":return self.db
        if "transaction_read_only" in sql:return self.readonly
        if "transaction_isolation" in sql:return self.isolation
        raise AssertionError("unexpected query")
    async def fetch(self,sql,*args):
        assert not args
        assert "t100_live_v40_slot_reservations" in sql
        assert self.pending_rows is not None
        self.queries.append(sql)
        return self.pending_rows
    async def fetchrow(self,sql,*args):
        assert args==(ACTIVE_REVIEWED_SCOPE,)
        self.queries.append(sql)
        if "t100_guardian_incident_state" in sql:
            assert "interval '15 seconds'" in sql
            return self.state
        if "t100_guardian_incident_outbox" in sql:
            assert "severity='critical'" in sql
            return self.outbox
        raise AssertionError("unexpected SQL")


class FakePool:
    def __init__(self,conn):
        self.conn=conn
    def acquire(self):
        return Context(self.conn)


def observe(conn):
    return asyncio.run(PostgresV40GuardianPostGate(FakePool(conn)).verify())


def test_verified_fresh_independent_guardian_is_not_itself_live_permission():
    conn=FakeConnection()
    out=observe(conn)
    assert out.state_verified and out.outbox_verified
    assert out.guardian_fresh and out.critical_latch_absent
    assert out.status=="V40_GUARDIAN_POST_GATE_CURRENT_FLAT_UNLATCHED_NONAUTHORIZING"
    assert out.entry_allowed is False and out.live_authorization is False
    assert out.mexc_posts==0 and out.database_writes==0
    assert len(conn.queries)==6


def test_fresh_logical_position_guardian_is_accepted_without_claiming_flatness():
    conn=FakeConnection()
    conn.state["last_status"]="OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED"
    out=observe(conn)
    assert out.status=="V40_GUARDIAN_POST_GATE_LOGICAL_LIFECYCLE_UNLATCHED_NONAUTHORIZING"
    assert out.guardian_fresh and out.critical_latch_absent
    assert out.entry_allowed is False and out.live_authorization is False


@pytest.mark.parametrize("field,value",[
    ("last_status","OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"),
    ("last_alert",True),
    ("critical_latched",True),
    ("revision",1),
    ("fresh",False),
    ("not_future",False),
])
def test_critical_or_stale_guardian_never_allows_post(field,value):
    conn=FakeConnection()
    conn.state[field]=value
    out=observe(conn)
    assert out.status=="V40_GUARDIAN_POST_GATE_LATCH_OR_FRESHNESS_HALT"
    assert out.state_verified is False and out.live_authorization is False


@pytest.mark.parametrize("field,value",[
    ("critical_total",1),("pending_total",1),
])
def test_any_reviewed_scope_critical_or_unacked_alert_is_a_halt(field,value):
    conn=FakeConnection()
    conn.outbox[field]=value
    out=observe(conn)
    assert out.status=="V40_GUARDIAN_POST_GATE_OUTBOX_HALT"
    assert out.critical_latch_absent is False


@pytest.mark.parametrize("field,value",[
    ("role","mexc_scanner"),
    ("db","wrong_database"),
    ("readonly","off"),
    ("isolation","read committed"),
])
def test_untrusted_database_connection_never_allows_post(field,value):
    conn=FakeConnection()
    setattr(conn,field,value)
    out=observe(conn)
    assert out.status=="V40_GUARDIAN_POST_GATE_DB_ROLE_INVALID_NO_POST"


def test_query_error_or_secret_never_leaks():
    class BrokenPool:
        def acquire(self):
            raise RuntimeError("PRIVATE_DATABASE_CONNECTION_STRING")
    out=asyncio.run(PostgresV40GuardianPostGate(BrokenPool()).verify())
    assert out.status=="V40_GUARDIAN_POST_GATE_DATABASE_UNAVAILABLE_NO_POST"
    assert "PRIVATE_DATABASE_CONNECTION_STRING" not in repr(out)
    assert out.mexc_posts==0



def _claimed_row():
    from decimal import Decimal as D
    return {
        "signal_id":756,"symbol":"TAG_USDT","external_oid":"t100v1e756",
        "slot_state":"SUBMITTING","intent_state":"SUBMITTING",
        "intent_exchange_order_id":None,
        "claim_state":"POST_POSSIBLE_UNRESOLVED",
        "claim_external_oid":"t100v1e756",
        "claim_holder_id":"v40-first-canary-render-once",
        "claim_fencing_token":7,
        "lease_holder_id":"v40-first-canary-render-once",
        "lease_fencing_token":7,"lease_current":True,
        "slot_age_s":D("0.25"),"intent_age_s":D("0.25"),
        "slot_count":1,"intent_count":1,"claim_count":1,
        "prior_verified_nontrade_count":0,
        "checkpoint_count":0,"unresolved_stops":0,
        "legacy_parents":0,"legacy_children":0,
    }


def test_post_gate_accepts_only_exact_current_claim_under_unlatched_guardian():
    conn=FakeConnection()
    conn.pending_rows=[_claimed_row()]
    conn.state["last_status"]="OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING"
    result=asyncio.run(PostgresV40GuardianPostGate(FakePool(conn)).verify(
        signal_id=756,external_oid="t100v1e756",
    ))
    assert result.status=="V40_GUARDIAN_POST_GATE_EXACT_CLAIM_UNLATCHED_NONAUTHORIZING"
    assert result.guardian_fresh and result.critical_latch_absent
    assert result.mexc_posts==result.database_writes==0
    assert not result.entry_allowed and not result.live_authorization


@pytest.mark.parametrize("bad",[
    "bad_claim","wrong_signal","extra_intent","old_claim","latched","pending_alert",
])
def test_post_gate_refuses_claim_drift_or_critical_even_if_wallet_flat(bad):
    conn=FakeConnection()
    conn.pending_rows=[_claimed_row()]
    if bad=="bad_claim":
        conn.pending_rows[0]["claim_state"]=None
    if bad=="extra_intent":
        conn.pending_rows[0]["intent_count"]=2
    if bad=="old_claim":
        conn.pending_rows[0]["slot_age_s"]=99
    if bad=="latched":
        conn.state["critical_latched"]=True
    if bad=="pending_alert":
        conn.outbox["pending_total"]=1
    result=asyncio.run(PostgresV40GuardianPostGate(FakePool(conn)).verify(
        signal_id=755 if bad=="wrong_signal" else 756,
        external_oid="t100v1e756",
    ))
    assert result.status!="V40_GUARDIAN_POST_GATE_EXACT_CLAIM_UNLATCHED_NONAUTHORIZING"
    assert not result.entry_allowed and not result.live_authorization



def test_current_health_gate_uses_fresh_verified_marker_not_historical_latch():
    from app.t100_v40_guardian_current_health import CURRENT_FLAT
    conn=FakeConnection()
    conn.state.update(last_status=CURRENT_FLAT, critical_latched=True)
    conn.outbox["critical_total"]=2
    gate=PostgresV40GuardianPostGate(FakePool(conn),current_health_only=True)
    result=asyncio.run(gate.verify())
    assert result.current_health_verified and result.critical_latch_absent
    assert result.historical_critical_recorded
    assert result.guardian_fresh and result.outbox_verified
    assert not result.entry_allowed and not result.live_authorization
    assert not observe(conn).critical_latch_absent


@pytest.mark.parametrize("bad",["old_marker","warming","mismatch","unowned","stale","future","pending","alert"])
def test_current_health_gate_never_accepts_unverified_current_state(bad):
    from app.t100_v40_guardian_current_health import CURRENT_FLAT, RECHECK
    conn=FakeConnection()
    conn.state.update(last_status=CURRENT_FLAT,critical_latched=True)
    conn.outbox["critical_total"]=2
    if bad=="old_marker":
        conn.state["last_status"]="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    if bad=="warming":
        conn.state["last_status"]=RECHECK
    if bad=="mismatch":
        conn.state["last_status"]="OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    if bad=="unowned":
        conn.state["last_status"]="OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER"
    if bad=="stale":
        conn.state["fresh"]=False
    if bad=="future":
        conn.state["not_future"]=False
    if bad=="pending":
        conn.outbox["pending_total"]=1
    if bad=="alert":
        conn.state["last_alert"]=True
    result=asyncio.run(PostgresV40GuardianPostGate(FakePool(conn),current_health_only=True).verify())
    assert not result.current_health_verified and not result.critical_latch_absent
    assert not result.entry_allowed and not result.live_authorization


def test_current_health_claim_gate_preserves_exact_fenced_claim_requirement():
    from app.t100_v40_guardian_current_health import CURRENT_FENCED
    conn=FakeConnection()
    conn.state.update(last_status=CURRENT_FENCED, critical_latched=True)
    conn.outbox["critical_total"]=2
    conn.pending_rows=[_claimed_row()]
    gate=PostgresV40GuardianPostGate(FakePool(conn),current_health_only=True)
    assert not asyncio.run(gate.verify()).critical_latch_absent
    result=asyncio.run(gate.verify(signal_id=756,external_oid="t100v1e756"))
    assert result.current_health_verified and result.critical_latch_absent
    conn.pending_rows[0]["slot_age_s"]=99
    assert not asyncio.run(gate.verify(signal_id=756,external_oid="t100v1e756")).critical_latch_absent
