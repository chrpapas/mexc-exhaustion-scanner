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
    document["owner_risk_acceptance"] = {
        "accepted_by": "ACCOUNT_OWNER",
        "accepted_at": 100,
        "accepted_unverified_fields": [],
        "statement": authorization.OWNER_RISK_ACCEPTANCE_STATEMENT,
    }
    return document


def _owner_risk_artifact():
    document = _validation_artifact()
    for name in authorization.OWNER_RISK_ACCEPTANCE_FIELDS:
        document["evidence"][name] = False
    document["owner_risk_acceptance"]["accepted_unverified_fields"] = sorted(
        authorization.OWNER_RISK_ACCEPTANCE_FIELDS,
    )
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
async def test_owner_risk_acceptance_allows_unverified_attestations_and_marks_permit(tmp_path):
    document = _owner_risk_artifact()
    env = _env_with_artifact(tmp_path, document)
    review = review_release_artifact(env, clock_s=lambda: NOW)
    assert review.verified is True, review.failures
    assert review.status == (
        "V40_SUPERVISED_VALIDATION_ARTIFACT_VALID_OWNER_RISK_ACCEPTED_NONAUTHORIZING"
    )
    assert (
        review.owner_risk_accepted_unverified_fields
        == authorization.OWNER_RISK_ACCEPTANCE_FIELDS
    )
    provider = _provider(env)
    permit = await _entry(provider)
    assert permit is not None, (provider.last_status, provider.last_failures)
    assert permit.supervised_validation is True
    assert permit.production_trial_accepted is False
    assert (
        permit.owner_risk_accepted_unverified_fields
        == authorization.OWNER_RISK_ACCEPTANCE_FIELDS
    )
    assert provider.last_status == (
        "V40_SUPERVISED_VALIDATION_ENTRY_PERMIT_ISSUED_OWNER_RISK_ACCEPTED"
    )
    assert provider.last_owner_risk_accepted_unverified_fields == (
        authorization.OWNER_RISK_ACCEPTANCE_FIELDS
    )
    assert authorization.require_certified_transport_permit(permit) is permit

    managed = await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    )
    assert managed is not None, (provider.last_status, provider.last_failures)
    assert managed.management_only is True
    assert managed.owner_risk_accepted_unverified_fields == (
        authorization.OWNER_RISK_ACCEPTANCE_FIELDS
    )
    assert provider.last_status == (
        "V40_SUPERVISED_VALIDATION_MANAGEMENT_PERMIT_ISSUED_OWNER_RISK_ACCEPTED"
    )


@pytest.mark.asyncio
async def test_owner_risk_acceptance_is_explicit_and_not_a_blanket_waiver(tmp_path):
    # A false waivable field that is not listed still blocks.
    document = _owner_risk_artifact()
    document["owner_risk_acceptance"]["accepted_unverified_fields"].remove(
        "full_strategy_108_trade_parity_verified",
    )
    review = review_release_artifact(
        _env_with_artifact(tmp_path, document), clock_s=lambda: NOW,
    )
    assert review.verified is False
    assert "full_strategy_108_trade_parity_verified" in review.failures

    # Non-waivable fields cannot be listed.
    document = _owner_risk_artifact()
    document["owner_risk_acceptance"]["accepted_unverified_fields"].append(
        "operator_authorized_exact_full_portfolio_trial",
    )
    review = review_release_artifact(
        _env_with_artifact(tmp_path, document), clock_s=lambda: NOW,
    )
    assert review.verified is False
    assert "artifact_owner_risk_acceptance_fields_invalid" in review.failures

    # The listed field must actually be false; a true attestation is not
    # relabeled as unverified.
    document = _owner_risk_artifact()
    document["evidence"]["full_strategy_108_trade_parity_verified"] = True
    review = review_release_artifact(
        _env_with_artifact(tmp_path, document), clock_s=lambda: NOW,
    )
    assert review.verified is False
    assert "artifact_owner_risk_acceptance_field_not_unverified" in review.failures

    # Wrong owner, statement, or timestamp fails closed.
    for mutator, expected in (
        (lambda doc: doc["owner_risk_acceptance"].update(
            accepted_by="NOT_THE_OWNER"), "artifact_owner_risk_acceptance_invalid"),
        (lambda doc: doc["owner_risk_acceptance"].update(
            statement="OK"), "artifact_owner_risk_acceptance_statement_invalid"),
        (lambda doc: doc["owner_risk_acceptance"].update(
            accepted_at=201), "artifact_owner_risk_acceptance_window_invalid"),
    ):
        document = _owner_risk_artifact()
        mutator(document)
        review = review_release_artifact(
            _env_with_artifact(tmp_path, document), clock_s=lambda: NOW,
        )
        assert review.verified is False
        assert expected in review.failures


@pytest.mark.asyncio
async def test_owner_risk_acceptance_requires_supervised_and_operator_scope(tmp_path):
    for field in (
        "supervised_first_full_portfolio_validation",
        "operator_authorized_exact_full_portfolio_trial",
    ):
        document = _owner_risk_artifact()
        document["evidence"][field] = False
        review = review_release_artifact(
            _env_with_artifact(tmp_path, document), clock_s=lambda: NOW,
        )
        assert review.verified is False
        assert field in review.failures
        assert "full_strategy_108_trade_parity_verified" in review.failures

    # The normal release schema does not accept the waiver key at all.
    ordinary = _artifact()
    ordinary["owner_risk_acceptance"] = _owner_risk_artifact()[
        "owner_risk_acceptance"
    ]
    review = review_release_artifact(
        _env_with_artifact(tmp_path, ordinary), clock_s=lambda: NOW,
    )
    assert review.verified is False
    assert "artifact_schema_invalid" in review.failures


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

@pytest.mark.parametrize("case,expected", [
    ("missing", "artifact_path_or_digest_missing"),
    ("mismatch", "artifact_digest_mismatch"),
    ("expired", "artifact_authorization_window_invalid"),
    ("incomplete", "exact_native_market_stop_lifecycle_verified"),
    ("valid", None),
])
def test_startup_evidence_diagnostic_is_readonly_and_nonauthorizing(tmp_path, case, expected):
    from app.t100_v40_portfolio_application import release_evidence_startup_diagnostic

    document = _artifact()
    if case == "expired":
        document["expires_at"] = 140
    if case == "incomplete":
        document["evidence"]["exact_native_market_stop_lifecycle_verified"] = False
    env = _env_with_artifact(tmp_path, document)
    if case == "missing":
        del env[EVIDENCE_DIGEST_KEY]
    elif case == "mismatch":
        env[EVIDENCE_DIGEST_KEY] = "0" * 64
    report = release_evidence_startup_diagnostic(env, clock_s=lambda: NOW)
    assert report["status"] == "V40_APP_STARTUP_RELEASE_EVIDENCE_READONLY"
    assert report["live_authorization"] is False
    assert report["entry_permit_result"] == "NOT_REQUESTED"
    assert report["release_evidence_verified"] is (expected is None)
    if expected is None:
        assert report["blockers"] == []
    else:
        assert expected in report["blockers"]
    assert env[EVIDENCE_PATH_KEY] not in json.dumps(report)


def test_startup_evidence_diagnostic_redacts_unexpected_failures(monkeypatch):
    from app import t100_v40_production_permit_provider as module
    from app.t100_v40_portfolio_application import release_evidence_startup_diagnostic

    def fail(*args, **kwargs):
        raise RuntimeError("sensitive-detail-not-for-logs")

    monkeypatch.setattr(module, "review_release_artifact", fail)
    report = release_evidence_startup_diagnostic({})
    assert report["blockers"] == ["unexpected_artifact_review_failure"]
    assert report["release_evidence_verified"] is False
    assert report["live_authorization"] is False
    assert "sensitive-detail" not in json.dumps(report)


def _owner_env(**overrides):
    env = _live_env(
        RENDER_GIT_COMMIT=COMMIT,
        T100_V40_OWNER_AUTHORIZED_FULL_LIVE="true",
    )
    env.update(overrides)
    return env


@pytest.mark.asyncio
async def test_owner_authorized_full_live_entry_and_management_without_artifact():
    provider = _provider(_owner_env())
    permit = await _entry(provider)
    assert permit is not None, (provider.last_status, provider.last_failures)
    assert permit.scope == authorization.V40_PORTFOLIO_SCOPE
    assert permit.supervised_validation is True
    assert permit.owner_authorized_full_live is True
    assert permit.management_only is False
    assert permit.owner_risk_accepted_unverified_fields == frozenset()
    assert provider.last_status == (
        "V40_OWNER_AUTHORIZED_FULL_LIVE_ENTRY_PERMIT_ISSUED"
    )
    assert provider.last_owner_authorized_full_live is True
    assert authorization.require_certified_transport_permit(permit) is permit

    managed = await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    )
    assert managed is not None, (provider.last_status, provider.last_failures)
    assert managed.management_only is True
    assert managed.owner_authorized_full_live is True
    assert provider.last_status == (
        "V40_OWNER_AUTHORIZED_FULL_LIVE_MANAGEMENT_PERMIT_ISSUED"
    )
    assert authorization.require_certified_transport_permit(managed) is managed


@pytest.mark.asyncio
async def test_owner_authorized_full_live_keeps_guardian_key_account_and_legacy_checks():
    env = _owner_env()
    provider = _provider(env, guardian_ok=False)
    assert await _entry(provider) is None
    assert provider.last_status == "V40_OWNER_AUTHORIZED_FULL_LIVE_NOT_AUTHORIZED"
    assert "fresh_guardian_unlatched_and_outbox_clear" in provider.last_failures

    base = _provider(env)
    assert await base(
        497, "SIREN_USDT", management=False, exchange_leverage_plan=_plan(),
        projected_open_position_count_after_entry=3,
        account_ownership_verified=False, legacy_recovery_verified=True,
        current_contract_lots_ticks_and_liquidity_verified=True,
    ) is None
    assert "full_account_signed_get_ownership_verified" in base.last_failures

    base = _provider(env)
    assert await base(
        497, "SIREN_USDT", management=False, exchange_leverage_plan=_plan(),
        projected_open_position_count_after_entry=3,
        account_ownership_verified=True, legacy_recovery_verified=False,
        current_contract_lots_ticks_and_liquidity_verified=True,
    ) is None
    assert (
        "recovered_four_slot_immutable_journal_and_fence_verified"
        in base.last_failures
    )

    base = _provider(env)
    assert await base(
        497, "SIREN_USDT", management=False, exchange_leverage_plan=_plan(),
        projected_open_position_count_after_entry=3,
        account_ownership_verified=True, legacy_recovery_verified=True,
        current_contract_lots_ticks_and_liquidity_verified=False,
    ) is None
    assert (
        "current_contract_lots_ticks_and_liquidity_verified"
        in base.last_failures
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides,expected", [
    ({"T100_LIVE_OPERATOR_CONFIRM": ""}, "operator_confirmation_missing"),
    ({"T100_LIVE_KILL_SWITCH": "true"}, "kill_switch_engaged"),
    ({"T100_LIVE_ORDER_API_ENABLED": "false"}, "order_api_switch_off"),
])
async def test_owner_authorized_full_live_keeps_operator_controls(overrides, expected):
    provider = _provider(_owner_env(**overrides))
    assert await _entry(provider) is None
    assert provider.last_status == "V40_OWNER_AUTHORIZED_FULL_LIVE_NOT_AUTHORIZED"
    assert any(expected in failure for failure in provider.last_failures)


@pytest.mark.asyncio
async def test_owner_authorized_full_live_keeps_plan_occupancy_and_management_target():
    provider = _provider(_owner_env())
    assert await provider(
        497, "SIREN_USDT", management=False, exchange_leverage_plan=None,
        projected_open_position_count_after_entry=3,
        account_ownership_verified=True, legacy_recovery_verified=True,
        current_contract_lots_ticks_and_liquidity_verified=True,
    ) is None
    assert any(
        "exact_frozen_notional_exchange_leverage_unverified" in failure
        for failure in provider.last_failures
    )

    provider = _provider(_owner_env())
    assert await provider(
        497, "SIREN_USDT", management=False, exchange_leverage_plan=_plan(),
        projected_open_position_count_after_entry=5,
        account_ownership_verified=True, legacy_recovery_verified=True,
        current_contract_lots_ticks_and_liquidity_verified=True,
    ) is None
    assert any(
        "four_slot_occupancy_invalid" in failure
        for failure in provider.last_failures
    )

    provider = _provider(_owner_env())
    async def no_open_logical(signal_id, symbol):
        return 0
    provider._open_logical = no_open_logical
    assert await provider(
        497, "SIREN_USDT", management=True,
        account_ownership_verified=True, legacy_recovery_verified=True,
    ) is None
    assert any(
        "exact_open_logical_position_invalid" in failure
        for failure in provider.last_failures
    )


@pytest.mark.asyncio
async def test_owner_authorized_full_live_emergency_recovery_without_artifact():
    provider = _provider(_owner_env())
    permit = await provider.emergency_recovery_permit(
        497, "SIREN_USDT",
        account_ownership_verified=True,
        legacy_recovery_verified=True,
        emergency_recovery_target_and_approval_verified=True,
    )
    assert permit is not None, (provider.last_status, provider.last_failures)
    assert permit.management_only is True
    assert permit.owner_authorized_full_live is True
    assert provider.last_status == (
        "V40_OWNER_AUTHORIZED_FULL_LIVE_EMERGENCY_RECOVERY_PERMIT_ISSUED"
    )

    provider = _provider(_owner_env())
    assert await provider.emergency_recovery_permit(
        497, "SIREN_USDT",
        account_ownership_verified=True,
        legacy_recovery_verified=True,
        emergency_recovery_target_and_approval_verified=False,
    ) is None
    assert any(
        "emergency_recovery_target_and_approval_verified" in failure
        for failure in provider.last_failures
    )


def test_owner_authorized_startup_diagnostic_skips_artifact_requirement():
    from app.t100_v40_portfolio_application import release_evidence_startup_diagnostic

    report = release_evidence_startup_diagnostic(_owner_env(), clock_s=lambda: NOW)
    assert report["status"] == "V40_APP_STARTUP_OWNER_AUTHORIZED_FULL_LIVE_READONLY"
    assert report["owner_authorized_full_live"] is True
    assert report["release_evidence_status"] == (
        "V40_OWNER_AUTHORIZED_FULL_LIVE_NO_PRERELEASE_ARTIFACT_REQUIRED"
    )
    assert report["blockers"] == []
    assert report["live_authorization"] is False
    assert "artifact_path_or_digest_missing" not in json.dumps(report)
