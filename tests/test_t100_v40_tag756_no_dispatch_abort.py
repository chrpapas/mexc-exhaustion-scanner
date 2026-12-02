"""No MEXC POST: TAG 756 exact unclaimed staged attempt aborts as REVIEW."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from decimal import Decimal as D

import pytest

import app.t100_v40_tag756_no_dispatch_abort as m
from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE


def venue(*,proven=True):
    return {
        "status":(
            "V40_TAG756_TWO_SIGNED_HISTORY_AND_ACCOUNT_GETS_EMPTY_READONLY"
            if proven else "V40_TAG756_HISTORY_NONEMPTY_OR_SCHEMA_UNKNOWN"
        ),
        "signal_id":756,"symbol":"TAG_USDT",
        "signed_two_passes":proven,
        "all_order_states_observed":proven,
        "all_account_positions_and_orders_flat":proven,
        "mexc_posts":0,"database_writes":0,
    }


class FakeDB:
    def __init__(self,**changed):
        self.row={
            "signal_id":756,"symbol":"TAG_USDT",
            "external_oid":m.EXACT_OID,
            "slot_state":"SUBMITTING","intent_state":"SUBMITTING",
            "exchange_order_id":None,"failure_reason":None,
            "holder_id":"v40-first-canary-render-once",
            "fencing_token":1,"lease_expired":True,
            "age_s":D("300"),
            "slot_total":1,"intent_total":1,"claim_total":0,
            "checkpoint_total":0,"revision_total":0,
            "unresolved_stop_total":0,"legacy_parent_total":0,
            "legacy_child_total":0,
        }
        self.row.update(changed)
        self.events=[]
        self.locked=False
    @asynccontextmanager
    async def transaction(self,*,isolation,readonly=False):
        assert isolation=="serializable"
        assert not readonly
        original=deepcopy(self.row)
        try:
            yield
        except Exception:
            self.row=original
            raise
    async def fetchval(self,sql,*args):
        if "current_user" in sql:return TARGET_ROLE
        if "current_database" in sql:return EXPECTED_DATABASE
        if "transaction_read_only" in sql:return "off"
        if "transaction_isolation" in sql:return "serializable"
        if sql==m._UPDATE_SLOT:
            self.events.append("slot_update")
            assert self.locked and args==(m.EXACT_OID,)
            if self.row["slot_state"]!="SUBMITTING":return None
            self.row["slot_state"]="RELEASED"
            return 756
        if sql==m._UPDATE_INTENT:
            self.events.append("intent_update")
            assert self.locked and args==(m.EXACT_OID,m.ABORT_REASON)
            if self.row["intent_state"]!="SUBMITTING":return None
            self.row["intent_state"]="REVIEW"
            self.row["failure_reason"]=m.ABORT_REASON
            return 756
        raise AssertionError("UNEXPECTED_MUTATING_SQL")
    async def execute(self,sql,*args):
        assert sql==m._ACCOUNT_LOCK and not args
        self.locked=True
        self.events.append("advisory_lock")
    async def fetchrow(self,sql,*args):
        if sql==m._ABORT_PRECHECK_SQL:
            assert self.locked
            assert not args
            return self.row
        if sql==m.ABORTED_CERT_SQL:
            assert args==(m.EXACT_OID,m.ABORT_REASON)
            return {
                "slot_total":self.row["slot_total"],
                "intent_total":self.row["intent_total"],
                "claim_total":self.row["claim_total"],
                "checkpoint_total":self.row["checkpoint_total"],
                "revision_total":self.row["revision_total"],
                "unresolved_stop_total":self.row["unresolved_stop_total"],
                "legacy_parent_total":self.row["legacy_parent_total"],
                "legacy_child_total":self.row["legacy_child_total"],
                "exact_released_slot":int(
                    self.row["slot_state"]=="RELEASED"),
                "exact_reviewed_unsubmitted_intent":int(
                    self.row["intent_state"]=="REVIEW"
                    and self.row["failure_reason"]==m.ABORT_REASON
                    and self.row["exchange_order_id"] is None),
            }
        raise AssertionError("UNEXPECTED_SQL_READ")


class Pool:
    def __init__(self,conn):
        self.conn=conn
    @asynccontextmanager
    async def acquire(self):
        yield self.conn


def test_live_preclaim_abort_only_two_existing_state_changes_no_delete_or_post():
    db=FakeDB()
    report=asyncio.run(m.transition_tag756_preclaim_to_reviewed_abort(
        Pool(db),signed_venue_evidence=venue(),
    ))
    assert report.status=="V40_TAG756_REVIEWED_ABORT_NO_DISPATCH_COMMITTED"
    assert report.verified and report.database_writes==2
    assert report.mexc_posts==0
    assert report.entry_allowed is False and report.live_authorization is False
    assert report.latch_clear_authorized is False
    assert report.retry_tag_allowed is False
    assert db.events==["advisory_lock","slot_update","intent_update"]
    assert db.row["slot_state"]=="RELEASED"
    assert db.row["intent_state"]=="REVIEW"
    assert db.row["failure_reason"]==m.ABORT_REASON


@pytest.mark.parametrize("bad",[
    {"claim_total":1},{"slot_total":2},{"intent_total":2},
    {"checkpoint_total":1},{"revision_total":1},
    {"unresolved_stop_total":1},{"legacy_parent_total":1},
    {"lease_expired":False},{"age_s":D("30")},
    {"slot_state":"ACK"},{"intent_state":"UNKNOWN"},
    {"holder_id":"other-trader"},{"fencing_token":0},
    {"exchange_order_id":"412312312"},
    {"external_oid":"bad-from-other-signal"},
    {"failure_reason":"secret_unverified_reason"},
])
def test_any_competing_claim_history_fence_or_unverified_origin_never_updates(bad):
    db=FakeDB(**bad)
    report=asyncio.run(m.transition_tag756_preclaim_to_reviewed_abort(
        Pool(db),signed_venue_evidence=venue(),
    ))
    assert report.status=="V40_TAG756_ABORT_UNEXPECTED_JOURNAL_OR_FENCE"
    assert "slot_update" not in db.events
    assert "intent_update" not in db.events
    assert report.database_writes==0
    assert report.mexc_posts==0


def test_no_signed_venue_proof_must_not_acquire_db_or_touch_any_account():
    db=FakeDB()
    report=asyncio.run(m.transition_tag756_preclaim_to_reviewed_abort(
        Pool(db),signed_venue_evidence=venue(proven=False),
    ))
    assert report.status=="V40_TAG756_ABORT_SIGNED_MEXC_PROOF_REQUIRED"
    assert db.events==[]
    assert not report.latch_clear_authorized


def test_abort_certificate_is_not_a_closed_trade_and_no_claim_present():
    db=FakeDB(slot_state="RELEASED",intent_state="REVIEW",
              failure_reason=m.ABORT_REASON)
    a=asyncio.run(m.select_verified_tag_abort(db))
    assert a.status=="V40_TAG756_SINGLE_REVIEWED_ABORT_NO_DISPATCH_CERTIFIED_READONLY"
    assert a.verified is True and a.mexc_posts==0
    assert not a.entry_allowed and not a.retry_tag_allowed
    db.row["claim_total"]=1
    b=asyncio.run(m.select_verified_tag_abort(db))
    assert b.verified is False


def test_disabled_abort_has_no_database_or_mexc_calls():
    out=asyncio.run(m.run_tag756_one_shot_abort_from_env({}))
    assert out.status=="V40_TAG756_ABORT_DISABLED"
    assert out.mexc_posts==out.database_writes==0
