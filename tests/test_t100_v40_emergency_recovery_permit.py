"""REVIEW recovery permit resolves the management/recovery circularity safely."""
from __future__ import annotations

import pytest

from app import t100_live_authorization as authorization
from app.t100_v40_production_permit_provider import review_release_artifact
from tests.test_t100_v40_production_permit_provider import (
    NOW, _env_with_artifact, _provider, _validation_artifact,
)


async def _recover(provider, signal_id=999):
    return await provider.emergency_recovery_permit(
        signal_id, "SIREN_USDT",
        account_ownership_verified=True,
        legacy_recovery_verified=True,
        emergency_recovery_target_and_approval_verified=True,
    )


@pytest.mark.asyncio
async def test_review_recovery_permit_does_not_require_completed_recovery(tmp_path):
    document = _validation_artifact()
    # This is the circular requirement being removed for this path only.
    document["evidence"]["emergency_exit_and_orphan_position_recovery_verified"] = False
    env = _env_with_artifact(tmp_path, document)
    review = review_release_artifact(env, clock_s=lambda: NOW, for_emergency_recovery=True)
    assert review.verified is True, review.failures
    provider = _provider(env)
    # A REVIEW position need not be in the current NEW-ENTRY approved ID list.
    permit = await _recover(provider, signal_id=999)
    assert permit is not None, (provider.last_status, provider.last_failures)
    assert permit.management_only is True
    assert permit.supervised_validation is True
    assert permit.signal_id == 999 and permit.symbol == "SIREN_USDT"
    assert provider.last_status == "V40_SUPERVISED_EMERGENCY_RECOVERY_PERMIT_ISSUED"
    assert authorization.require_certified_transport_permit(permit) is permit


@pytest.mark.asyncio
async def test_ordinary_management_still_requires_recovery_attestation(tmp_path):
    document = _validation_artifact()
    document["evidence"]["emergency_exit_and_orphan_position_recovery_verified"] = False
    provider = _provider(_env_with_artifact(tmp_path, document))
    assert await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    ) is None
    assert provider.last_status == "V40_SUPERVISED_VALIDATION_REVIEW_INCOMPLETE"
    assert "emergency_exit_and_orphan_position_recovery_verified" in provider.last_failures


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [
    "full_strategy_108_trade_parity_verified",
    "genuine_stage2_ordering_and_candidate_selection_verified",
    "independent_current_cross_margin_tiers_verified",
    "native_attached_market_stop_request_contract_reviewed",
])
async def test_recovery_never_waives_other_substantive_evidence(tmp_path, field):
    document = _validation_artifact()
    document["evidence"]["emergency_exit_and_orphan_position_recovery_verified"] = False
    document["evidence"][field] = False
    provider = _provider(_env_with_artifact(tmp_path, document))
    assert await _recover(provider) is None
    assert field in provider.last_failures


@pytest.mark.asyncio
async def test_guardian_failure_still_blocks_recovery(tmp_path):
    document = _validation_artifact()
    document["evidence"]["emergency_exit_and_orphan_position_recovery_verified"] = False
    provider = _provider(_env_with_artifact(tmp_path, document), guardian_ok=False)
    assert await _recover(provider) is None
    assert provider.last_status == "V40_EMERGENCY_RECOVERY_PERMIT_NOT_AUTHORIZED"
    assert any("fresh_guardian_unlatched_and_outbox_clear" in failure
               for failure in provider.last_failures)


@pytest.mark.asyncio
async def test_normal_release_artifact_is_not_an_emergency_validation_permit(tmp_path):
    from tests.test_t100_v40_production_permit_provider import _artifact
    provider = _provider(_env_with_artifact(tmp_path, _artifact()))
    assert await _recover(provider) is None
    assert provider.last_status == "V40_EMERGENCY_RECOVERY_SUPERVISED_ARTIFACT_REQUIRED"
