"""TAG 756 production forensic tests: no exchange POST and no SQL mutations."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_incident_756_forensic_readonly import (
    audit_tag756_ledger_readonly,run_tag756_forensic_once_from_env,
)


class FakeConnection:
    def __init__(self,*,slot=None,intent=None,claim=None,fail=None):
        self.rows={
            "t100_live_v40_slot_reservations":slot or [],
            "t100_live_order_intents":intent or [],
            "t100_live_v40_dispatch_claims":claim or [],
        }
        self.fail=fail
        self.queries=[]
        self.readonly=False
    @asynccontextmanager
    async def transaction(self,*,isolation,readonly):
        assert isolation=="repeatable_read" and readonly is True
        self.readonly=True
        try:
            yield
        finally:
            self.readonly=False
    async def fetchrow(self,sql,*args):
        assert self.readonly
        assert "current_user" in sql and not args
        return {
            "role":TARGET_ROLE,"db":EXPECTED_DATABASE,
            "ro":"on","isolation":"repeatable read",
        }
    async def fetch(self,sql,*args):
        assert self.readonly and args==(756,)
        assert not any(w in sql.upper() for w in
                       ("INSERT INTO","UPDATE ","DELETE FROM","FOR UPDATE"))
        self.queries.append(sql)
        for table,states in self.rows.items():
            if f"FROM public.{table}" in sql:
                if self.fail==table:
                    raise PermissionError("SQL CREDENTIALS MUST NOT APPEAR")
                return [{"state":state} for state in states]
        raise AssertionError("UNEXPECTED_QUERY")
    async def fetchval(self,sql,*args):
        assert self.readonly and not any(w in sql.upper()
                                        for w in ("INSERT ","UPDATE ","DELETE "))
        if "t100_live_v40_entry_contract_specs" in sql:
            assert args==(756,)
            return 1 if self.rows["t100_live_order_intents"] else 0
        if "t100_live_position_checkpoints" in sql:
            assert args==()
            return 0
        if "t100_live_v40_slot_reservations" in sql:
            assert args==()
            return len(self.rows["t100_live_v40_slot_reservations"])
        if "t100_live_order_intents" in sql:
            assert args==()
            return len(self.rows["t100_live_order_intents"])
        raise AssertionError("UNEXPECTED_COUNT_QUERY")


class FakePool:
    def __init__(self,conn):
        self.conn=conn
    @asynccontextmanager
    async def acquire(self):
        yield self.conn


@pytest.mark.parametrize("rows,expected",[
    ({"slot":[],"intent":[],"claim":[]},"V40_INCIDENT_756_NO_ATTEMPT_ROW_FOUND"),
    ({"slot":["RESERVED"],"intent":[],"claim":[]},
     "V40_INCIDENT_756_RESERVATION_WITHOUT_DISPATCH_CLAIM"),
    ({"slot":["SUBMITTING"],"intent":["SUBMITTING"],"claim":[]},
     "V40_INCIDENT_756_INTENT_WITHOUT_DISPATCH_CLAIM"),
    ({"slot":["SUBMITTING"],"intent":["SUBMITTING"],
      "claim":["POST_POSSIBLE_UNRESOLVED"]},
     "V40_INCIDENT_756_CLAIM_DURABLE_POST_OUTCOME_UNRESOLVED"),
])
def test_signal756_readonly_ledger_classifies_exact_persistence_boundary(rows,expected):
    conn=FakeConnection(**rows)
    outcome=asyncio.run(audit_tag756_ledger_readonly(FakePool(conn)))
    assert outcome["status"]==expected
    assert outcome["signal_id"]==756
    assert outcome["read_only"] and outcome["database_writes"]==0
    assert outcome["exchange_posts"]==0
    assert not outcome["entry_allowed"]
    assert not outcome["live_authorization"]
    assert not outcome["latch_clear_authorized"]
    assert not outcome["retry_allowed"]
    assert len(conn.queries)==3


def test_read_error_never_claims_no_dispatch_or_leaks_sql_message():
    conn=FakeConnection(slot=["RESERVED"],fail="t100_live_order_intents")
    out=asyncio.run(audit_tag756_ledger_readonly(FakePool(conn)))
    assert out["status"]=="V40_INCIDENT_756_READONLY_SQL_FAILED"
    assert "slot_states" not in out
    assert "CREDENTIALS" not in str(out)
    assert not out["retry_allowed"]


def test_forensic_is_off_by_default_without_importing_or_connecting():
    result=asyncio.run(run_tag756_forensic_once_from_env({}))
    assert result["status"]=="V40_INCIDENT_756_FORENSIC_DISABLED"
    assert not result["entry_allowed"]
    assert result["exchange_posts"]==0
    assert result["database_writes"]==0


def test_unknown_db_state_is_redacted_and_never_triggers_a_retry():
    conn=FakeConnection(
        slot=["SOME_UNREVIEWED_STATE"],intent=[],claim=[],
    )
    result=asyncio.run(audit_tag756_ledger_readonly(FakePool(conn)))
    assert result["slot_states"]==["UNCLASSIFIED"]
    assert "SOME_UNREVIEWED_STATE" not in str(result)
    assert not result["retry_allowed"]
