"""Offline regressions for the integrated strategy-only monetary policy."""
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app import t100_live_authorization as auth
from app.t100_live_execution import LiveCaps
from app.t100_v40_render_four_slot_portfolio_worker import (
    application_strategy_sizing_only, validate_portfolio_config,
    portfolio_execution_controls, _caps_from_env, frozen_lot_risk_limit_exceeded,
)
from app.t100_v40_logical_position_executor import (
    V40LogicalPositionExecutor, V40LogicalPositionExecutorHalted,
)
from tests.test_t100_v40_production_permit_provider import _owner_env, _provider, _plan

KEYS = (
    "T100_V40_PORTFOLIO_MAX_ORDER_USDT",
    "T100_V40_PORTFOLIO_MAX_TOTAL_USDT",
    "T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT",
)


def env():
    values = _owner_env(T100_V40_PORTFOLIO_APPLICATION_ENABLED="true")
    for key in KEYS:
        values.pop(key, None)
    return values


def test_integrated_startup_without_monetary_caps_and_legacy_still_requires_them():
    values = env()
    assert application_strategy_sizing_only(values)
    assert validate_portfolio_config(values, strategy_sizing_only=True).release_config_verified
    assert not validate_portfolio_config(values).release_config_verified
    caps = _caps_from_env(values, strategy_sizing_only=True)
    controls = portfolio_execution_controls(values, strategy_sizing_only=True)
    assert caps.strategy_sizing_only and controls.strategy_sizing_only
    assert (caps.max_order_usdt, caps.max_portfolio_usdt, caps.max_daily_loss_usdt) == (None,None,None)
    assert controls.readiness_failures(allow_strategy_sizing=True) == ()
    assert controls.readiness_failures() == ("strategy_sizing_scope_invalid",)
    values["T100_V40_OWNER_AUTHORIZED_FULL_LIVE"] = "false"
    assert not application_strategy_sizing_only(values)
    assert not validate_portfolio_config(values, strategy_sizing_only=True).release_config_verified
    with pytest.raises(ValueError):
        _caps_from_env(values, strategy_sizing_only=True)


def test_old_cap_values_are_ignored_only_in_integrated_scope():
    values = env()
    for key in KEYS:
        values[key] = "1"
    caps = _caps_from_env(values, strategy_sizing_only=True)
    risk = SimpleNamespace(portfolio_notional_usdt=D("0"),
                           current_account_equity_usdt=D("300"),
                           realized_today_loss_usdt=None)
    intent = SimpleNamespace(notional_usdt=D("625"))
    assert frozen_lot_risk_limit_exceeded(intent,risk,caps) is None
    assert frozen_lot_risk_limit_exceeded(intent,replace_risk(risk,D("100")),caps) == "V40_FROZEN_LOT_EXCEEDS_LEVERAGE_CAPACITY"
    with pytest.raises(ValueError):
        LiveCaps(None,None,None,strategy_sizing_only=True)


def replace_risk(risk, equity):
    return SimpleNamespace(**{**vars(risk), "current_account_equity_usdt":equity})


async def entry(provider, quantity=D("7691"), **overrides):
    args = dict(management=False, exchange_leverage_plan=_plan(),
                projected_open_position_count_after_entry=3,
                account_ownership_verified=True, legacy_recovery_verified=True,
                current_contract_lots_ticks_and_liquidity_verified=True,
                strategy_entry_contracts=quantity)
    args.update(overrides)
    return await provider(497,"SIREN_USDT",**args)


@pytest.mark.asyncio
async def test_entry_permit_binds_exact_frozen_lot_and_does_not_have_daily_cap():
    provider = _provider(env())
    permit = await entry(provider)
    assert permit is not None, provider.last_failures
    assert permit.strategy_sizing_only
    assert permit.max_position_notional_usdt == _plan().exact_order_notional_usdt
    assert permit.max_total_notional_usdt == _plan().portfolio_gross_after_entry_usdt
    assert permit.max_daily_loss_usdt is None
    assert permit.strategy_entry_contracts == D("7691")
    assert auth.require_certified_transport_permit(permit) is permit
    executor = object.__new__(V40LogicalPositionExecutor)
    with pytest.raises(V40LogicalPositionExecutorHalted,match="STRATEGY_CONTRACT_QUANTITY_MISMATCH"):
        await executor.open_logical_position(
            permit,signal_id=497,symbol="SIREN_USDT",total_contracts=D("7692"),
            reference_price=D("1"),stop_price=D("1.75"),min_vol=D("1"),
            max_vol=D("10000"),vol_unit=D("1"),price_tick=D(".01"),leverage=3,
        )


@pytest.mark.asyncio
async def test_keeps_guardian_occupancy_and_frozen_plan_required():
    assert await entry(_provider(env(),guardian_ok=False)) is None
    assert await entry(_provider(env()),quantity=None) is None
    assert await entry(_provider(env()),projected_open_position_count_after_entry=5) is None
    assert await entry(_provider(env()),exchange_leverage_plan=None) is None
    assert await entry(_provider(env()),exchange_leverage_plan=replace(_plan(),observed_equity_usdt=D("1"))) is None


@pytest.mark.asyncio
async def test_management_and_emergency_recovery_do_not_require_fixed_caps():
    provider = _provider(env())
    managed = await provider(497,"SIREN_USDT",management=True,
        account_ownership_verified=True,legacy_recovery_verified=True)
    emergency = await provider.emergency_recovery_permit(497,"SIREN_USDT",
        account_ownership_verified=True,legacy_recovery_verified=True,
        emergency_recovery_target_and_approval_verified=True)
    for permit in (managed,emergency):
        assert permit is not None
        assert permit.management_only and permit.strategy_sizing_only
        assert permit.max_position_notional_usdt is None
        assert permit.max_total_notional_usdt is None
        assert permit.max_daily_loss_usdt is None
        assert auth.require_certified_transport_permit(permit) is permit
