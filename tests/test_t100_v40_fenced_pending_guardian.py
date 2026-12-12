"""Safety regression: exact V40 staged/claim provenance, never an order permit."""
from dataclasses import replace
from decimal import Decimal as D

import pytest

from app.t100_v40_fenced_pending_guardian import (
    V40FencedPendingProof,classify_verified_pending_rows,
)


def pending(*,claim=False,**changes):
    r={
        "signal_id":756,"symbol":"TAG_USDT","external_oid":"t100v1e756",
        "slot_state":"SUBMITTING","intent_state":"SUBMITTING",
        "intent_exchange_order_id":None,
        "claim_state":"POST_POSSIBLE_UNRESOLVED" if claim else None,
        "claim_external_oid":"t100v1e756" if claim else None,
        "claim_holder_id":"v40-first-canary-render-once" if claim else None,
        "claim_fencing_token":7 if claim else None,
        "lease_holder_id":"v40-first-canary-render-once",
        "lease_fencing_token":7,"lease_current":True,
        "slot_age_s":D("0.35"),"intent_age_s":D("0.35"),
        "slot_count":1,"intent_count":1,"claim_count":int(claim),
        "prior_verified_nontrade_count":0,
        "checkpoint_count":0,"unresolved_stops":0,
        "legacy_parents":0,"legacy_children":0,
    }
    r.update(changes)
    return r


def test_guardian_classifies_single_fresh_preclaim_as_NONAUTHORIZING():
    report=classify_verified_pending_rows([pending()])
    assert report.status=="V40_FENCED_PENDING_SINGLE_FRESH_STAGED"
    assert report.exact_pre_post_staged
    assert not report.exact_post_claimed
    assert report.signal_id==756
    assert not report.entry_allowed and not report.live_authorization
    assert report.mexc_posts==report.database_writes==0


def test_final_post_requires_pinned_exact_durable_claim():
    report=classify_verified_pending_rows(
        [pending(claim=True)],signal_id=756,
        external_oid="t100v1e756",require_claim=True,
    )
    assert report.status=="V40_FENCED_PENDING_SINGLE_FRESH_CLAIM_OBSERVED"
    assert report.exact_post_claimed
    assert not report.entry_allowed and not report.live_authorization
    report=classify_verified_pending_rows(
        [pending()],signal_id=756,
        external_oid="t100v1e756",require_claim=True,
    )
    assert report.status=="V40_FENCED_PENDING_MISSING_DISPATCH_CLAIM"


@pytest.mark.parametrize("overrides",[
    {"slot_count":2},
    {"intent_count":2},
    {"claim_count":2},
    {"checkpoint_count":1},
    {"unresolved_stops":1},
    {"legacy_parents":1},
    {"legacy_children":1},
    {"lease_current":False},
    {"slot_age_s":D("8.01")},
    {"intent_age_s":D("8.01")},
    {"slot_age_s":D("-2")},
    {"intent_exchange_order_id":"1234567"},
    {"slot_state":"UNKNOWN"},
    {"intent_state":"ACK"},
    {"claim_state":"POST_POSSIBLE_UNRESOLVED","claim_external_oid":"wrong"},
    {"symbol":"WRONG"},
    {"lease_fencing_token":0},
    {"claim_holder_id":"ATTACKER"},
    {"claim_fencing_token":8},
])
def test_any_mutation_drift_expired_lease_or_wrong_provenance_fails_closed(overrides):
    report=classify_verified_pending_rows([pending(claim=True,**overrides)])
    assert report.exact_pre_post_staged is False
    assert report.exact_post_claimed is False
    assert not report.entry_allowed
    assert report.mexc_posts==report.database_writes==0


def test_wrong_signal_oid_missing_claim_or_multiple_rows_refuses_post():
    for rows,signal,oid in (
        ([pending(claim=True)],755,"t100v1e756"),
        ([pending(claim=True)],756,"t100v1e755"),
        ([],756,"t100v1e756"),
        ([pending(claim=True),pending(claim=True)],756,"t100v1e756"),
    ):
        report=classify_verified_pending_rows(
            rows,signal_id=signal,external_oid=oid,require_claim=True,
        )
        assert report.exact_post_claimed is False


def test_next_signal_with_exactly_one_retained_tag756_abort_is_safe_nonauthorizing():
    row=pending(
        signal_id=757,symbol="OTHER_USDT",external_oid="t100v1e757",
        slot_count=2,intent_count=2,
        prior_verified_nontrade_count=1,
        claim_state=None,claim_external_oid=None,
        claim_holder_id=None,claim_fencing_token=None,
    )
    report=classify_verified_pending_rows([row])
    assert report.exact_pre_post_staged
    assert not report.entry_allowed and not report.live_authorization
    row.update(
        claim_state="POST_POSSIBLE_UNRESOLVED",
        claim_external_oid="t100v1e757",
        claim_holder_id="v40-first-canary-render-once",
        claim_fencing_token=7,
        claim_count=1,
    )
    claimed=classify_verified_pending_rows(
        [row],signal_id=757,external_oid="t100v1e757",require_claim=True,
    )
    assert claimed.exact_post_claimed
    for override in (
        {"prior_verified_nontrade_count":0},
        {"prior_verified_nontrade_count":2},
        {"slot_count":3},
        {"intent_count":3},
        {"signal_id":756},
        {"claim_count":2},
    ):
        bad=classify_verified_pending_rows([{**row,**override}])
        assert not bad.exact_pre_post_staged
        assert not bad.entry_allowed
