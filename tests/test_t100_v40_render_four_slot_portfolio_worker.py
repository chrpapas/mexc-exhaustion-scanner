"""Four-slot portfolio worker composition: config gate, frozen context, lifecycle.

Offline only: no real MEXC POST, no SQL pool, no live permit. Verifies that the
missing application-level composition (build_portfolio_post_context + the
gated worker cycle) binds the exact frozen lot/plan and fails closed.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.t100_v40_exchange_leverage_plan import (
    STATUS_FEASIBLE,
    V40CrossLeveragePlan,
)
from app.t100_v40_render_four_slot_portfolio_worker import (
    FEE_RESERVE_RATIO,
    V40PortfolioWorkerStatus,
    build_portfolio_post_context,
    run_portfolio_cycle,
    validate_portfolio_config,
)
from tests.test_t100_live_v40_entry_coordinator import candidate
from tests.test_t100_v40_live_portfolio_supervisor import clean_flat


def _env(**overrides):
    env = {
        "T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED": "true",
        "T100_V40_ACCOUNT_PROFILE": "DEDICATED_WEB_PILOT",
        "T100_EXECUTION_MODE": "paper",
        "TRADING_MODE": "paper",
        "T100_LIVE_KILL_SWITCH": "true",
        "T100_LIVE_ORDER_API_ENABLED": "false",
        "EXECUTION_ENABLED": "false",
        "T100_V40_SIGNAL_READER_DSN": "postgresql://r1:pw@h/signal",
        "T100_V40_EXECUTOR_RUNTIME_DSN": "postgresql://r2:pw@h/runtime",
        "T100_V40_PORTFOLIO_WRITER_DSN": "postgresql://r3:pw@h/writer",
        "MEXC_API_KEY": "k" * 12,
        "MEXC_API_SECRET": "s" * 16,
    }
    env.update(overrides)
    return env


def _plan(signal, *, notional="100"):
    return V40CrossLeveragePlan(
        STATUS_FEASIBLE,
        signal_id=signal.signal_id, symbol=signal.symbol,
        exact_order_notional_usdt=D(notional),
        portfolio_gross_after_entry_usdt=D(notional),
        observed_equity_usdt=D("50"),
        portfolio_effective_gross_multiple=D("2"),
        selected_exchange_cross_leverage=2,
        required_initial_margin_usdt=D(notional) / D(2),
        remaining_margin_after_order_and_fees_usdt=D("5"),
        nominal_initial_margin_fits=True,
        frozen_strategy_notional_unchanged=True,
        account_observations_verified=True,
    )


# ---------------------------------------------------------------------------
# Config gate (fail-closed)
# ---------------------------------------------------------------------------
def test_portfolio_worker_halts_without_activation():
    env = _env(T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED="false")
    out = validate_portfolio_config(env)
    assert out.status == "V40_PORTFOLIO_WORKER_ACCOUNT_OR_KILL_ISOLATION_HALT"
    assert out.live_authorization is False


def test_portfolio_worker_requires_three_separated_sql_roles():
    env = _env(T100_V40_EXECUTOR_RUNTIME_DSN="postgresql://r1:pw@h/signal")
    out = validate_portfolio_config(env)
    assert out.status == "V40_PORTFOLIO_WORKER_SQL_ROLES_NOT_SEPARATED"


def test_portfolio_worker_rejects_legacy_live_or_canary_overlap():
    env = _env(T100_LIVE_ORDER_API_ENABLED="true")
    assert validate_portfolio_config(env).status.endswith("ISOLATION_HALT")
    env = _env(T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED="true")
    assert validate_portfolio_config(env).status.endswith("ISOLATION_HALT")
    env = _env(DATABASE_URL="postgresql://owner:pw@h/db")
    assert validate_portfolio_config(env).status.endswith("ISOLATION_HALT")


def test_portfolio_worker_config_verifies_when_fully_safe():
    out = validate_portfolio_config(_env())
    assert out.status == "V40_PORTFOLIO_WORKER_RELEASE_CONFIG_VERIFIED"
    assert out.release_config_verified is True
    assert out.live_authorization is False


# ---------------------------------------------------------------------------
# Frozen context builder (single authoritative notional / plan binding)
# ---------------------------------------------------------------------------
async def _flat_snapshot():
    return await clean_flat()


@pytest.mark.asyncio
async def test_build_context_binds_frozen_lot_and_plan():
    signal = candidate()
    snapshot = await _flat_snapshot()
    plan = _plan(signal, notional="100")
    quote = SimpleNamespace(exact_cross_leverage_plan=plan)
    intent = SimpleNamespace(notional_usdt=D("100"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    ctx = build_portfolio_post_context(
        signal=signal, snapshot=snapshot, quote=quote, intent=intent,
    )
    # The frozen lot notional is never resized; the plan is bound to the signal.
    assert ctx.frozen_order_notional_usdt == D("100")
    assert ctx.leverage_plan is plan
    assert ctx.leverage_plan.exact_order_notional_usdt == ctx.frozen_order_notional_usdt
    assert ctx.frozen_portfolio_gross_after_entry_usdt == plan.portfolio_gross_after_entry_usdt
    assert ctx.frozen_equity_at_plan_usdt == plan.observed_equity_usdt
    assert ctx.protected_remaining_margin_headroom_usdt == (
        plan.remaining_margin_after_order_and_fees_usdt
    )
    assert ctx.fee_reserve_usdt == D("100") * FEE_RESERVE_RATIO
    assert ctx.expected_occupied_slots == snapshot.occupied_slots


@pytest.mark.asyncio
async def test_build_context_rejects_resized_or_unfeasible_plan():
    signal = candidate()
    snapshot = await _flat_snapshot()
    plan = _plan(signal, notional="100")
    quote = SimpleNamespace(exact_cross_leverage_plan=plan)
    # A plan that resizes the frozen lot must never bind to the context.
    intent = SimpleNamespace(notional_usdt=D("200"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    with pytest.raises(ValueError, match="FROZEN_PLAN_UNVERIFIED"):
        build_portfolio_post_context(
            signal=signal, snapshot=snapshot, quote=quote, intent=intent,
        )
    # An infeasible / foreign-signal plan must not bind either.
    foreign = replace(plan, signal_id=signal.signal_id + 1)
    quote2 = SimpleNamespace(exact_cross_leverage_plan=foreign)
    intent = SimpleNamespace(notional_usdt=D("100"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    with pytest.raises(ValueError, match="FROZEN_PLAN_UNVERIFIED"):
        build_portfolio_post_context(
            signal=signal, snapshot=snapshot, quote=quote2, intent=intent,
        )


@pytest.mark.asyncio
async def test_build_context_requires_owned_ids_match_occupied_slots():
    signal = candidate()
    snapshot = await _flat_snapshot()
    # Simulate a nonflat snapshot whose occupied count is inconsistent with the
    # owned-id set: the context must not silently accept it.
    bad = replace(snapshot, occupied_slots=2)
    plan = _plan(signal)
    quote = SimpleNamespace(exact_cross_leverage_plan=plan)
    intent = SimpleNamespace(notional_usdt=D("100"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    with pytest.raises(ValueError, match="OWNED_IDS_MISMATCH"):
        build_portfolio_post_context(
            signal=signal, snapshot=bad, quote=quote, intent=intent,
        )


# ---------------------------------------------------------------------------
# Worker cycle driver (fail-closed, routes injected action)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cycle_halts_before_network_when_unactivated():
    # The config gate runs first: an unactivated worker halts before any
    # network/SQL import or exchange client is created.
    env = _env(T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED="false")
    out = await run_portfolio_cycle(env)
    assert out.status == "V40_PORTFOLIO_WORKER_ACCOUNT_OR_KILL_ISOLATION_HALT"
    assert out.release_config_verified is False
    assert out.order_post_may_have_occurred is False


@pytest.mark.asyncio
async def test_cycle_routes_injected_action_and_propagates_status():
    async def act(env):
        return V40PortfolioWorkerStatus(
            "V40_PORTFOLIO_WORKER_WAIT_GENUINE_STAGE2",
            release_config_verified=True, genuine_signal_observed=True,
        )
    out = await run_portfolio_cycle(_env(), act=act)
    assert out.status == "V40_PORTFOLIO_WORKER_WAIT_GENUINE_STAGE2"
    assert out.genuine_signal_observed is True


@pytest.mark.asyncio
async def test_cycle_never_retries_ambiguous_action():
    async def act(env):
        raise RuntimeError("V40_PORTFOLIO_ACTION_UNKNOWN_HALT")
    out = await run_portfolio_cycle(_env(), act=act)
    assert out.status == "V40_PORTFOLIO_WORKER_ACT_UNKNOWN_HALT"
    assert out.order_post_may_have_occurred is True
