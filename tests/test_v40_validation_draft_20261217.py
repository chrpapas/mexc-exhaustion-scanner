"""Offline structural validation of the deliberately NONAUTHORIZING draft.

The draft is schema-valid but contains no substantive attestation. It must not
be installed as a production artifact. Review remains incomplete as intended.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.t100_v40_production_permit_provider import (
    EVIDENCE_DIGEST_KEY,
    EVIDENCE_PATH_KEY,
    load_release_artifact,
    review_release_artifact,
)

DRAFT = Path("docs/evidence/v40-supervised-validation-draft-20261217.json")
DEFERRED = {
    "exact_native_market_stop_lifecycle_verified",
    "live_liquidation_survival_through_sl75_verified",
    "per_position_trailing_and_delayed_exit_verified",
    "stop_amendment_terminal_reconciliation_verified",
    "four_slot_positive_close_and_funding_reconciliation_verified",
}
SUBSTANTIVE = {
    "full_strategy_108_trade_parity_verified",
    "genuine_stage2_ordering_and_candidate_selection_verified",
    "independent_current_cross_margin_tiers_verified",
    "emergency_exit_and_orphan_position_recovery_verified",
    "independent_live_release_review_verified",
    "native_attached_market_stop_request_contract_reviewed",
}
OWNER_SCOPE = {
    "operator_authorized_exact_full_portfolio_trial",
    "supervised_first_full_portfolio_validation",
}


def env(tmp_path):
    raw = DRAFT.read_bytes()
    path = tmp_path / DRAFT.name
    path.write_bytes(raw)
    return {
        EVIDENCE_PATH_KEY: str(path),
        EVIDENCE_DIGEST_KEY: hashlib.sha256(raw).hexdigest(),
        "RENDER_GIT_COMMIT": "69e13a5c5b217402f5d4119e80567b250450d6fd",
        "T100_V40_ACCOUNT_SCOPE_SHA256": "0" * 64,
        "T100_V40_ACCOUNT_UID_SHA256": "0" * 64,
    }


def test_draft_schema_loads_but_is_not_authorizing(tmp_path):
    document = load_release_artifact(env(tmp_path), clock_s=lambda: 0.5)
    assert document["schema"] == "t100-v40-four-slot-supervised-validation-evidence/v1"
    evidence = document["evidence"]
    assert evidence["max_open_positions"] == 1
    assert evidence["approved_signal_ids"] == []
    for name in DEFERRED:
        assert evidence[name] is False
    for name in SUBSTANTIVE:
        assert evidence[name] is False
    for name in OWNER_SCOPE:
        assert evidence[name] is True
    assert document["owner_risk_accepted_unverified_fields"] == frozenset()
    acceptance = json.loads(DRAFT.read_text())["owner_risk_acceptance"]
    assert acceptance["accepted_by"] == "ACCOUNT_OWNER"
    assert acceptance["accepted_unverified_fields"] == []
    review = review_release_artifact(env(tmp_path), clock_s=lambda: 0.5)
    assert review.verified is False
    assert set(review.failures) == SUBSTANTIVE | {
        "approved_signal_ids", "max_open_positions",
    }
    assert not (set(review.failures) & DEFERRED)


def test_draft_hashes_and_account_pins_are_placeholders_only(tmp_path):
    document = json.loads(DRAFT.read_text())
    assert document["account_scope_sha256"] == "0" * 64
    assert document["account_uid_sha256"] == "0" * 64
    assert document["issued_at"] == 0 and document["expires_at"] == 1
    # A real artifact needs a genuine 24h window and real account hashes.
    assert document["code_revision"] == "69e13a5c5b217402f5d4119e80567b250450d6fd"
    # Positive placeholders are only for schema parsing, not an SL75 model.
    assert document["evidence"]["modeled_sl75_stress_collateral_surplus_usdt"] == "0.01"
    assert document["evidence"]["max_portfolio_gross_after_entry_usdt"] == "0.01"
