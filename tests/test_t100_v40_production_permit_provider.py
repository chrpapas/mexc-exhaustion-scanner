"""Production permit evidence collection: strict, redacted and fail-closed."""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app import t100_live_authorization as authorization
from app import t100_live_guards
from app.t100_v40_exchange_leverage_plan import (
    V40CrossLeverageInputs, assess_exact_v40_cross_leverage,
)
from app.t100_v40_logical_position_executor import (
    V40LogicalPositionExecutor, V40LogicalPositionExecutorHalted,
)
from app.t100_v40_production_permit_provider import (
    EVIDENCE_DIGEST_KEY, EVIDENCE_PATH_KEY, V40ProductionPermitProvider,
    review_release_artifact,
)
from tests.test_t100_v40_render_four_slot_portfolio_worker import _live_env

COMMIT = "a" * 40
NOW = 150.0


def _artifact():
    from app.t100_v40_production_permit_provider import _STATIC_FIELDS
    evidence = {name: True for name in _STATIC_FIELDS}
    evidence["modeled_sl75_stress_collateral_surplus_usdt"] = "10"
    return {
        "schema": "t100-v40-four-slot-release-evidence/v1",
        "code_revision": COMMIT,
        "account_scope_sha256": _live_env()["T100_V40_ACCOUNT_SCOPE_SHA256"],
        "account_uid_sha256": _live_env()["T100_V40_ACCOUNT_UID_SHA256"],
        "issued_at": 100, "expires_at": 200, "evidence": evidence,
    }


def _validation_artifact():
    document = _artifact()
    document["schema"] = "t100-v40-four-slot-supervised-validation-evidence/v1"
    for name in (
        "exact_native_market_stop_lifecycle_verified",
        "live_liquidation_survival_through_sl75_verified",
        "per_position_trailing_and_delayed_exit_verified",
        "stop_amendment_terminal_reconciliation_verified",
        "four_slot_positive_close_and_funding_reconciliation_verified",
    ):
        document["evidence"][name] = False
    document["evidence"].update({
        "native_attached_market_stop_request_contract_reviewed": True,
        "supervised_first_full_portfolio_validation": True,
        "approved_signal_ids": [497],
        "max_open_positions": 4,
        "max_portfolio_gross_after_entry_usdt": "1000",
    })
    return document


def _env_with_artifact(tmp_path, document=None):
    env = _live_env(RENDER_GIT_COMMIT=COMMIT)
    raw = json.dumps(document or _artifact(), sort_keys=True).encode()
    path = tmp_path / "release-evidence.json"
    path.write_bytes(raw)
    env[EVIDENCE_PATH_KEY] = str(path)
    env[EVIDENCE_DIGEST_KEY] = hashlib.sha256(raw).hexdigest()
    return env


class _Guardian:
    def __init__(self, ok=True):
        self.ok = ok

    async def verify(self):
        value = self.ok
        return SimpleNamespace(
            state_verified=value, outbox_verified=value, guardian_fresh=value,
            critical_latch_absent=value, live_authorization=False,
            mexc_posts=0, database_writes=0,
        )


async def _permissions(*, key, secret, client):
    return SimpleNamespace(
        api_key_identity_verified=True, api_key_active_verified=True,
        futures_account_read_scope_verified=True,
        futures_order_read_scope_verified=True,
        futures_order_write_scope_verified=True,
    )


class _Transaction:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *args):
        return None


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *args):
        return None


class _Conn:
    def transaction(self, **kwargs):
        return _Transaction(self)

    async def fetchval(self, query):
        if "current_user" in query:
            return "t100_live_executor_runtime"
        if "current_database" in query:
            return "mexc_exhaustion"
        if "transaction_read_only" in query:
            return "on"
        raise AssertionError(query)

    async def fetchrow(self, query, *args):
        return {"open_count": 2, "exact_count": 1}


class _Pool:
    def __init__(self):
        self.conn = _Conn()

    def acquire(self):
        return _Acquire(self.conn)


class _Client:
    def __init__(self):
        self.posts = []

    async def _private_post(self, *args):
        self.posts.append(args)
        raise AssertionError("must not POST")


def _provider(env, *, guardian_ok=True):
    return V40ProductionPermitProvider(
        env, runtime_pool=_Pool(), public_get=object(), clock_s=lambda: NOW,
        guardian=_Guardian(guardian_ok), key_permission_reader=_permissions,
    )


def _plan():
    return assess_exact_v40_cross_leverage(V40CrossLeverageInputs(
        signal_id=497, symbol="SIREN_USDT",
        frozen_lot_notional_usdt=D("60"), executable_intent_notional_usdt=D("60"),
        current_gross_notional_usdt=D("70"), account_equity_usdt=D("10000"),
        signed_available_initial_margin_usdt=D("60"),
        independent_fee_reserve_usdt=D("1"),
        required_remaining_margin_headroom_usdt=D("10"),
        observed_contract_max_cross_leverage=5, observed_account_max_cross_leverage=5,
        operator_max_cross_leverage=3, required_exchange_cross_leverage=3,
        account_cross_mode_verified=True, account_identity_bookended_verified=True,
        available_margin_private_signed_get_verified=True,
        per_contract_and_private_leverage_tiers_verified=True,
        frozen_strategy_lot_and_signal_verified=True,
    ))


def _certify(monkeypatch):
    monkeypatch.setattr(authorization, "V40_PORTFOLIO_RELEASE_STATUS", "CERTIFIED_LIVE")
    monkeypatch.setattr(t100_live_guards, "LIVE_ADAPTER_STATUS", "CERTIFIED")
    monkeypatch.setattr(t100_live_guards, "LIVE_NATIVE_STOP_AMENDMENT_STATUS", "CERTIFIED")


async def _entry(provider):
    return await provider(
        497, "SIREN_USDT", management=False, exchange_leverage_plan=_plan(),
        projected_open_position_count_after_entry=3,
        account_ownership_verified=True, legacy_recovery_verified=True,
        current_contract_lots_ticks_and_liquidity_verified=True,
    )


@pytest.mark.asyncio
async def test_missing_or_invalid_artifact_never_authorizes(tmp_path):
    provider = _provider(_live_env(RENDER_GIT_COMMIT=COMMIT))
    assert await _entry(provider) is None
    assert provider.last_status == "V40_PRODUCTION_PERMIT_CONFIGURATION_OR_ARTIFACT_INVALID"

    env = _env_with_artifact(tmp_path)
    env[EVIDENCE_DIGEST_KEY] = "0" * 64
    provider = _provider(env)
    assert await _entry(provider) is None
    assert "artifact_digest_mismatch" in provider.last_failures


@pytest.mark.asyncio
async def test_expired_artifact_and_false_static_proof_remain_nonauthorizing(tmp_path):
    expired = _artifact()
    expired["expires_at"] = 140
    provider = _provider(_env_with_artifact(tmp_path, expired))
    assert await _entry(provider) is None
    assert "artifact_authorization_window_invalid" in provider.last_failures

    incomplete = _artifact()
    incomplete["evidence"]["exact_native_market_stop_lifecycle_verified"] = False
    env = _env_with_artifact(tmp_path, incomplete)
    review = review_release_artifact(env, clock_s=lambda: NOW)
    assert review.verified is False
    assert "exact_native_market_stop_lifecycle_verified" in review.failures
    provider = _provider(env)
    assert await _entry(provider) is None
    assert "exact_native_market_stop_lifecycle_verified" in provider.last_failures


@pytest.mark.asyncio
async def test_valid_evidence_still_cannot_bypass_uncertified_release(tmp_path):
    provider = _provider(_env_with_artifact(tmp_path))
    assert await _entry(provider) is None
    assert provider.last_status == "V40_PRODUCTION_PERMIT_NOT_AUTHORIZED"


@pytest.mark.asyncio
async def test_expired_entry_artifact_supports_only_existing_position_recovery(
    tmp_path, monkeypatch,
):
    _certify(monkeypatch)
    expired = _artifact()
    expired["expires_at"] = 140
    env = _env_with_artifact(tmp_path, expired)
    provider = _provider(env)
    provider.clock_s = lambda: NOW + 3 * 86400.0
    assert await _entry(provider) is None
    assert "artifact_authorization_window_invalid" in provider.last_failures
    # The same open logical row is managed with fresh guardian/key evidence;
    # no initial-margin/entry authorization is reused.
    permit = await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    )
    assert permit is not None and permit.management_only is True
    # A new provider (process restart) reconstructs the same recovery permit.
    restarted = _provider(env)
    restarted.clock_s = provider.clock_s
    permit = await restarted(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    )
    assert permit is not None and permit.management_only is True


@pytest.mark.asyncio
async def test_failed_renewal_or_guardian_failure_blocks_management_post(
    tmp_path, monkeypatch,
):
    _certify(monkeypatch)
    expired = _artifact()
    expired["expires_at"] = 140
    env = _env_with_artifact(tmp_path, expired)
    provider = _provider(env, guardian_ok=False)
    provider.clock_s = lambda: NOW + 2 * 86400.0
    assert await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    ) is None
    assert "fresh_guardian_unlatched_and_outbox_clear" in provider.last_failures
    # An invalid renewal is NOT the expired-artifact recovery case.
    provider = _provider(env)
    provider.clock_s = lambda: NOW + 2 * 86400.0
    env[EVIDENCE_DIGEST_KEY] = "0" * 64
    assert await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    ) is None
    assert "artifact_digest_mismatch" in provider.last_failures


@pytest.mark.asyncio
async def test_current_guardian_failure_blocks_even_test_certified_release(tmp_path, monkeypatch):
    _certify(monkeypatch)
    provider = _provider(_env_with_artifact(tmp_path), guardian_ok=False)
    assert await _entry(provider) is None
    assert "fresh_guardian_unlatched_and_outbox_clear" in provider.last_failures


@pytest.mark.asyncio
async def test_signal_bound_entry_permit_uses_dynamic_plan_and_current_evidence(
    tmp_path, monkeypatch,
):
    _certify(monkeypatch)
    provider = _provider(_env_with_artifact(tmp_path))
    permit = await _entry(provider)
    assert permit is not None, (provider.last_status, provider.last_failures)
    assert permit.signal_id == 497 and permit.symbol == "SIREN_USDT"
    assert permit.leverage == 3 and permit.management_only is False
    assert provider.last_status == "V40_PRODUCTION_ENTRY_PERMIT_ISSUED"


@pytest.mark.asyncio
async def test_management_permit_recovers_open_lot_but_cannot_enter(
    tmp_path, monkeypatch,
):
    _certify(monkeypatch)
    provider = _provider(_env_with_artifact(tmp_path))
    permit = await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    )
    assert permit is not None and permit.management_only is True
    client = _Client()
    executor = V40LogicalPositionExecutor(pool=_Pool(), client=client)
    with pytest.raises(
        V40LogicalPositionExecutorHalted,
        match="V40_LOGICAL_MANAGEMENT_PERMIT_CANNOT_OPEN_NO_POST",
    ):
        await executor.open_logical_position(
            permit, signal_id=497, symbol="SIREN_USDT", total_contracts=D("1"),
            reference_price=D("100"), stop_price=D("75"), min_vol=D("1"),
            max_vol=D("10"), vol_unit=D("1"), price_tick=D("0.01"), leverage=3,
        )
    assert client.posts == []


@pytest.mark.asyncio
async def test_supervised_validation_defers_only_outcomes_and_marks_permit(tmp_path):
    provider = _provider(_env_with_artifact(tmp_path, _validation_artifact()))
    permit = await _entry(provider)
    assert permit is not None, (provider.last_status, provider.last_failures)
    assert permit.scope == authorization.V40_PORTFOLIO_SCOPE
    assert permit.supervised_validation is True
    assert permit.production_trial_accepted is False
    assert permit.management_only is False
    assert provider.last_status == "V40_SUPERVISED_VALIDATION_ENTRY_PERMIT_ISSUED"
    assert authorization.require_certified_transport_permit(permit) is permit

    managed = await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    )
    assert managed is not None
    assert managed.supervised_validation is True
    assert managed.management_only is True
    assert provider.last_status == "V40_SUPERVISED_VALIDATION_MANAGEMENT_PERMIT_ISSUED"


@pytest.mark.asyncio
async def test_owner_authorized_supervised_trial_can_replace_independent_review(tmp_path):
    document = _validation_artifact()
    # This is the ONLY administrative substitution: the account owner accepts
    # the bounded-trial risk. All substantive evidence remains true.
    document["evidence"]["independent_live_release_review_verified"] = False
    env = _env_with_artifact(tmp_path, document)
    review = review_release_artifact(env, clock_s=lambda: NOW)
    assert review.verified is True, review.failures
    provider = _provider(env)
    permit = await _entry(provider)
    assert permit is not None, (provider.last_status, provider.last_failures)
    assert permit.supervised_validation is True
    assert permit.management_only is False
    assert authorization.require_certified_transport_permit(permit) is permit
    managed = await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    )
    assert managed is not None and managed.management_only is True


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [
    "full_strategy_108_trade_parity_verified",
    "genuine_stage2_ordering_and_candidate_selection_verified",
    "independent_current_cross_margin_tiers_verified",
    "emergency_exit_and_orphan_position_recovery_verified",
])
async def test_owner_risk_acceptance_never_waives_substantive_safety_evidence(tmp_path, field):
    document = _validation_artifact()
    document["evidence"]["independent_live_release_review_verified"] = False
    document["evidence"][field] = False
    provider = _provider(_env_with_artifact(tmp_path, document))
    assert await _entry(provider) is None
    assert provider.last_status == "V40_SUPERVISED_VALIDATION_REVIEW_INCOMPLETE"
    assert field in provider.last_failures


@pytest.mark.asyncio
async def test_normal_release_still_requires_independent_release_review(tmp_path):
    document = _artifact()
    document["evidence"]["independent_live_release_review_verified"] = False
    env = _env_with_artifact(tmp_path, document)
    review = review_release_artifact(env, clock_s=lambda: NOW)
    assert review.verified is False
    assert "independent_live_release_review_verified" in review.failures
    provider = _provider(env)
    assert await _entry(provider) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [
    "native_attached_market_stop_request_contract_reviewed",
    "supervised_first_full_portfolio_validation",
    "operator_authorized_exact_full_portfolio_trial",
])
async def test_supervised_validation_never_omits_human_or_stop_review(tmp_path, field):
    document = _validation_artifact()
    document["evidence"][field] = False
    provider = _provider(_env_with_artifact(tmp_path, document))
    assert await _entry(provider) is None
    assert provider.last_status == "V40_SUPERVISED_VALIDATION_REVIEW_INCOMPLETE"
    assert field in provider.last_failures


@pytest.mark.asyncio
async def test_supervised_validation_still_requires_current_window_and_normal_release(tmp_path):
    document = _validation_artifact()
    document["expires_at"] = 140
    provider = _provider(_env_with_artifact(tmp_path, document))
    assert await _entry(provider) is None
    assert "artifact_authorization_window_invalid" in provider.last_failures

    ordinary = _artifact()
    ordinary["evidence"]["exact_native_market_stop_lifecycle_verified"] = False
    provider = _provider(_env_with_artifact(tmp_path, ordinary))
    assert await _entry(provider) is None
    assert "exact_native_market_stop_lifecycle_verified" in provider.last_failures


@pytest.mark.asyncio
async def test_supervised_validation_rejects_unapproved_signal_or_gross(tmp_path):
    document = _validation_artifact()
    document["evidence"]["approved_signal_ids"] = [999]
    provider = _provider(_env_with_artifact(tmp_path, document))
    assert await _entry(provider) is None
    assert provider.last_status == "V40_SUPERVISED_VALIDATION_SIGNAL_NOT_APPROVED"

    document = _validation_artifact()
    document["evidence"]["max_portfolio_gross_after_entry_usdt"] = "1"
    provider = _provider(_env_with_artifact(tmp_path, document))
    assert await _entry(provider) is None
    assert provider.last_status == "V40_SUPERVISED_VALIDATION_SCOPE_EXCEEDED"
