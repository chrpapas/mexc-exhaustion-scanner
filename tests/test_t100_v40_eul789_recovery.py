"""No-network incident recovery regressions. No exchange mutation interface."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from app import t100_v40_eul789_recovery as r
from app.t100_live_four_slot_snapshot_coordinator import LedgerSnapshot,_ledger_digest,_venue_digest
from app.t100_live_v40_protected_commit import ProtectedCommitResult

def snapshot_and_row():
    tag=dict(symbol="TAG_USDT",external_oid=r.TAG_OID,exchange_order_id=None,state="REVIEW",
             volume_contracts=Decimal("1"),stop_price=Decimal("1"))
    eul=dict(symbol=r.SYMBOL,external_oid=r.OID,exchange_order_id=None,state="SUBMITTING",
             volume_contracts=Decimal("1"),stop_price=Decimal("1.7364"))
    snap=LedgerSnapshot([],[],[tag,eul],[],True)
    row=dict(signal_id=789,symbol=r.SYMBOL,external_oid=r.OID,slot_state="SUBMITTING",
             intent_state="SUBMITTING",exchange_order_id=None,claim_state="POST_POSSIBLE_UNRESOLVED",
             claim_oid=r.OID,claim_holder="old",claim_token=5,holder_id="old",fencing_token=5,
             ledger_sha256=_ledger_digest(LedgerSnapshot([],[],[tag],[],True)),
             inventory_sha256=_venue_digest([],[]),snapshot_observed_at=datetime.now(timezone.utc),
             reference_price="0.9922",notional_usdt="1",volume_contracts="1",stop_price="1.7364",
             modeled_notional_usdt="2")
    return snap,row

def test_reconstruct_only_exact_original_hash():
    snap,row=snapshot_and_row()
    pre=r.reconstruct_historical_witness(snap,row)
    assert pre.ledger_hash==row["ledger_sha256"]
    assert pre.occupied_slots==0
    assert not pre.live_authorization
    with pytest.raises(ValueError,match="HASH_MISMATCH"):
        r.reconstruct_historical_witness(snap,{**row,"ledger_sha256":"0"*64})
    with pytest.raises(ValueError):
        r.reconstruct_historical_witness(replace(snap,intents=snap.intents+[snap.intents[1]]),row)

def test_config_disallows_all_trade_modes():
    env={r.FLAG:"true","T100_V40_ACCOUNT_PROFILE":"DEDICATED_WEB_PILOT"}
    assert r.config_valid(env)
    for flag in r.MUTATION_FLAGS:
        assert not r.config_valid({**env,flag:"true"})
    assert not r.config_valid({**env,"T100_V40_ACCOUNT_PROFILE":"OTHER"})

@pytest.mark.asyncio
async def test_active_lease_never_reconciles_or_writes(monkeypatch):
    snap,row=snapshot_and_row()
    counts=dict(slots=2,intents=2,claims=1,checkpoints=0,revisions=0,fill_sets=0,fills=0)
    monkeypatch.setattr(r,"_read_sql",AsyncMock(return_value=([row],counts,{"unexpired":True,"fencing_token":5},True)))
    ledger=SimpleNamespace(audit_tag756_retained_nontrade_history=AsyncMock(return_value=SimpleNamespace(verified=True)))
    monkeypatch.setattr(r,"PostgresFourSlotLedgerReader",lambda _:ledger)
    monkeypatch.setattr(r,"_components",lambda _:(object(),object()))
    monkeypatch.setattr(r,"FourSlotSnapshotCoordinator",lambda **_:object())
    writer=AsyncMock()
    monkeypatch.setattr(r,"PostgresProtectedV40Commit",writer)
    result=await r.recover_once(pool=object(),signed_get=object(),commit_approved=True)
    assert result["status"]=="V40_EUL789_STAGED_TOPOLOGY_OR_LEASE_UNVERIFIED"
    assert result["database_writes"]==0
    writer.assert_not_called()

@pytest.mark.asyncio
@pytest.mark.parametrize("approved",[False,True])
async def test_get_only_claim_preparation_then_exact_optional_commit(monkeypatch,approved):
    snap,row=snapshot_and_row()
    counts=dict(slots=2,intents=2,claims=1,checkpoints=0,revisions=0,fill_sets=0,fills=0)
    monkeypatch.setattr(r,"_read_sql",AsyncMock(return_value=([row],counts,{"unexpired":False,"fencing_token":5},True)))
    ledger=SimpleNamespace(audit_tag756_retained_nontrade_history=AsyncMock(return_value=SimpleNamespace(verified=True)),
                           read_snapshot=AsyncMock(return_value=snap))
    monkeypatch.setattr(r,"PostgresFourSlotLedgerReader",lambda _:ledger)
    venue=SimpleNamespace(probe=SimpleNamespace(raw_position_mode=AsyncMock(return_value=1)))
    monkeypatch.setattr(r,"_components",lambda _:(venue,object()))
    recovered=SimpleNamespace(status="NONFLAT_PROVENANCE_MATCHED_NONAUTHORIZING",occupied_slots=1,
                            recovery=SimpleNamespace(recovered=[SimpleNamespace(symbol=r.SYMBOL)]))
    monkeypatch.setattr(r,"FourSlotSnapshotCoordinator",lambda **_:SimpleNamespace(inspect=AsyncMock(return_value=recovered)))
    monkeypatch.setattr(r,"PostgresFourSlotDispatchClaimReader",lambda _:object())
    prepared=SimpleNamespace(status="PROTECTED_GET_BATCH_PREPARED_NONAUTHORIZING",dispatch_claims_verified=True,
                            two_bookends_equal=True,prepared_batch=object())
    monkeypatch.setattr(r,"observe_claimed_staged_protection_get_only",AsyncMock(return_value=prepared))
    commit=AsyncMock(return_value=ProtectedCommitResult("V40_PROTECTED_RECORDS_ATOMICALLY_PERSISTED_NONAUTHORIZING",1,True))
    monkeypatch.setattr(r,"PostgresProtectedV40Commit",lambda _:SimpleNamespace(persist_eul789_recovery=commit))
    result=await r.recover_once(pool=object(),signed_get=object(),commit_approved=approved)
    assert result["mexc_posts"]==0 and not result["guardian_latch_reset"]
    if approved:
        assert result["status"]=="V40_EUL789_CHECKPOINT_RECOVERED_VERIFIED"
        commit.assert_awaited_once()
        assert commit.call_args.kwargs["reservation_observed_at"]==row["snapshot_observed_at"]
    else:
        assert result["status"]=="V40_EUL789_PROTECTED_FILL_PREPARED_READONLY"
        commit.assert_not_awaited()
