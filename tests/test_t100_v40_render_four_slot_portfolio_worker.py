"""Four-slot portfolio worker: actual idle-graph composition + lifecycle matrix.

Offline only: fake SQL pools / MEXC client, real idle-graph assembly and real
supervisor dispatch. No real POST, no real SQL pool, no live permit. Verifies
that position management runs independently of new Stage2 availability and that
the worker maps supervisor outcomes to ordinary-repeat vs terminal-halt
correctly.
"""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.t100_live_execution import LiveCaps
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_v40_exchange_leverage_plan import (
    STATUS_FEASIBLE,
    V40CrossLeveragePlan,
)
from app.t100_v40_full_portfolio_runtime import V40LivePortfolioPorts
from app.t100_v40_render_four_slot_portfolio_worker import (
    _REPEAT_STATUSES,
    FEE_RESERVE_RATIO,
    V40PortfolioWorkerStatus,
    _map_report,
    build_portfolio_post_context,
    run_portfolio_cycle,
    validate_portfolio_config,
)
from tests.test_t100_live_v40_entry_coordinator import candidate
from tests.test_t100_v40_live_portfolio_supervisor import (
    active,
    clean_flat,
    flat,
)


class _Pool:
    async def acquire(self):
        raise AssertionError("assembly must not open a DB connection")

    async def fetchrow(self, *a):
        raise AssertionError("assembly must not write a DB")


class _Client:
    async def _private_get(self, *a, **k):
        raise AssertionError("assembly must not send a signed GET")

    async def _private_post(self, *a, **k):
        raise AssertionError("assembly must not submit an order")


class _Public:
    async def get(self, *a, **k):
        raise AssertionError("assembly must not query the public orderbook")


def _deps():
    client = _Client()
    return (
        _Pool(), _Pool(), _Pool(),
        client, ReadOnlyMexcProbe(client), _Public(),
    )


def _caps():
    return LiveCaps(
        max_order_usdt=D("500"), max_portfolio_usdt=D("1000"),
        max_daily_loss_usdt=D("100"), leverage=2,
        risk_profile="T100_V40_FOUR_SLOT_PRODUCTION_TRIAL",
    )


async def _run_frame(frame, *, monkeypatch, close_witness=None):
    """Assemble the REAL idle graph and run one REAL supervisor cycle, with the
    account observation pinned to ``frame`` (isolated fixture)."""
    from app.t100_v40_render_four_slot_portfolio_worker import (
        _assemble_idle_and_run_one,
    )

    async def _observe(self):
        return frame

    async def _close(self, projection):
        return close_witness

    monkeypatch.setattr(V40LivePortfolioPorts, "observe", _observe)
    if close_witness is not None:
        monkeypatch.setattr(
            V40LivePortfolioPorts, "reconcile_native_close", _close,
        )
    source_pool, ledger_pool, writer_pool, client, probe, public_get = _deps()
    report = await _assemble_idle_and_run_one(
        {}, source_pool=source_pool, ledger_pool=ledger_pool,
        writer_pool=writer_pool, client=client, probe=probe,
        public_get=public_get, caps=_caps(), parity_report={},
        account_scope_sha256="a" * 64, holder_id="v40-test",
    )
    return _map_report(report)


# ---------------------------------------------------------------------------
# Config gate (fail-closed on missing verified inputs)
# ---------------------------------------------------------------------------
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
        "T100_V40_ACCOUNT_SCOPE_SHA256": "a" * 64,
        "T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE": "2",
        "T100_V40_PORTFOLIO_MAX_ORDER_USDT": "500",
        "T100_V40_PORTFOLIO_MAX_TOTAL_USDT": "1000",
        "T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT": "100",
        "MEXC_API_KEY": "k" * 12,
        "MEXC_API_SECRET": "s" * 16,
    }
    env.update(overrides)
    return env


def test_worker_halts_without_activation():
    env = _env(T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED="false")
    out = validate_portfolio_config(env)
    assert out.status == "V40_PORTFOLIO_WORKER_ACCOUNT_OR_KILL_ISOLATION_HALT"
    assert out.live_authorization is False


def test_worker_requires_separated_roles_and_verified_scope():
    assert validate_portfolio_config(
        _env(T100_V40_EXECUTOR_RUNTIME_DSN="postgresql://r1:pw@h/signal")
    ).status == "V40_PORTFOLIO_WORKER_SQL_ROLES_NOT_SEPARATED"
    assert validate_portfolio_config(
        _env(T100_V40_ACCOUNT_SCOPE_SHA256="not-hex")
    ).status == "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_UNVERIFIED"
    assert validate_portfolio_config(
        _env(T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE="9")
    ).status == "V40_PORTFOLIO_WORKER_LEVERAGE_UNVERIFIED"
    assert validate_portfolio_config(
        _env(T100_V40_PORTFOLIO_MAX_ORDER_USDT="")
    ).status == "V40_PORTFOLIO_WORKER_CAPS_UNVERIFIED"


def test_worker_config_verifies_when_fully_safe():
    out = validate_portfolio_config(_env())
    assert out.status == "V40_PORTFOLIO_WORKER_RELEASE_CONFIG_VERIFIED"
    assert out.release_config_verified is True


# ---------------------------------------------------------------------------
# Position management independent of new Stage2 (idle graph + supervisor)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_three_occupied_positions_no_signal_still_process(monkeypatch):
    # 3 occupied slots, no candidate, one due unchanged-bar projection.
    frame = active(3, with_candidate=False)
    out = await _run_frame(frame, monkeypatch=monkeypatch)
    assert out.observed_slots == 3
    # No permit: the cursor commit is gated, but position observation is NOT
    # silently skipped because no Stage2 exists.
    assert out.status.startswith("V40_PORTFOLIO_WORKER_SUPERVISOR_")
    assert out.live_authorization is False


@pytest.mark.asyncio
async def test_four_occupied_positions_blocks_new_entry(monkeypatch):
    # 4 occupied slots with NO due completed-bar projection: no new entry.
    frame = active(4)
    frame = replace(
        frame, completed_exit=None,
        no_bar_due_ids=tuple(
            x.position_id for x in frame.snapshot.recovery.recovered
        ),
    )
    out = await _run_frame(frame, monkeypatch=monkeypatch)
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_FOUR_SLOTS_OCCUPIED"
    )
    assert out.observed_slots == 4
    assert not out.entry_allowed


@pytest.mark.asyncio
async def test_flat_multiple_candidates_uses_frozen_first_priority(monkeypatch):
    base = await flat()
    first = base.source.candidates[0]
    second = replace(first, signal_id=first.signal_id + 1, symbol="SECOND_USDT")
    frame = replace(base, source=replace(
        base.source, candidates=(first, second),
    ))
    out = await _run_frame(frame, monkeypatch=monkeypatch)
    # No permit is ever issued here, so the outcome is the ordinary
    # ENTRY_PERMIT_UNAVAILABLE (not a silent candidate drop), with the frozen
    # first candidate selected.
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
    )
    assert out.signal_id == first.signal_id


@pytest.mark.asyncio
async def test_flat_without_signal_is_ordinary_wait(monkeypatch):
    frame = await flat(with_candidate=False)
    out = await _run_frame(frame, monkeypatch=monkeypatch)
    assert out.status == "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_WAIT_GENUINE_STAGE2"
    assert out.observed_slots == 0
    assert not out.order_post_may_have_occurred


@pytest.mark.asyncio
async def test_stop_touch_is_ambiguous_terminal_not_ordinary(monkeypatch):
    # A candle touch is only an exit candidate: the supervisor must reconcile
    # (terminal), never silently continue.
    from app.t100_v40_unreleased_portfolio_native_close import V40PortfolioCloseWitness
    frame = active(1, high="180", low="80")
    out = await _run_frame(
        frame, monkeypatch=monkeypatch,
        close_witness=V40PortfolioCloseWitness("V40_NATIVE_STOP_CLOSE_UNVERIFIED"),
    )
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_NATIVE_EXIT_RECONCILE_DURABLE_RELEASE_REQUIRED"
    )
    # Terminal (not an ordinary repeat outcome): the worker monitor must halt,
    # never silently continue, after a suspected native exit.
    assert out.status.split("V40_SUPERVISOR_", 1)[1] not in _REPEAT_STATUSES
    assert not out.entry_allowed


# ---------------------------------------------------------------------------
# Frozen context builder (single authoritative notional / plan binding)
# ---------------------------------------------------------------------------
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


@pytest.mark.asyncio
async def test_build_context_binds_frozen_lot_and_plan():
    signal = candidate()
    snapshot = await clean_flat()
    plan = _plan(signal)
    quote = SimpleNamespace(exact_cross_leverage_plan=plan)
    intent = SimpleNamespace(notional_usdt=D("100"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    ctx = build_portfolio_post_context(
        signal=signal, snapshot=snapshot, quote=quote, intent=intent,
    )
    assert ctx.frozen_order_notional_usdt == D("100")
    assert ctx.leverage_plan is plan
    assert ctx.fee_reserve_usdt == D("100") * FEE_RESERVE_RATIO
    assert ctx.expected_occupied_slots == snapshot.occupied_slots


@pytest.mark.asyncio
async def test_build_context_rejects_resized_or_foreign_plan():
    signal = candidate()
    snapshot = await clean_flat()
    plan = _plan(signal)
    quote = SimpleNamespace(exact_cross_leverage_plan=plan)
    intent = SimpleNamespace(notional_usdt=D("200"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    with pytest.raises(ValueError, match="FROZEN_PLAN_UNVERIFIED"):
        build_portfolio_post_context(
            signal=signal, snapshot=snapshot, quote=quote, intent=intent,
        )
    foreign = replace(plan, signal_id=signal.signal_id + 1)
    quote2 = SimpleNamespace(exact_cross_leverage_plan=foreign)
    intent = SimpleNamespace(notional_usdt=D("100"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    with pytest.raises(ValueError, match="FROZEN_PLAN_UNVERIFIED"):
        build_portfolio_post_context(
            signal=signal, snapshot=snapshot, quote=quote2, intent=intent,
        )


# ---------------------------------------------------------------------------
# Cycle driver (fail-closed, routes injected action, ordinary vs terminal)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cycle_halts_before_network_when_unactivated():
    env = _env(T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED="false")
    out = await run_portfolio_cycle(env)
    assert out.status == "V40_PORTFOLIO_WORKER_ACCOUNT_OR_KILL_ISOLATION_HALT"
    assert out.order_post_may_have_occurred is False


@pytest.mark.asyncio
async def test_cycle_routes_injected_action_and_propagates_status():
    async def act(env):
        return V40PortfolioWorkerStatus(
            "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_WAIT_GENUINE_STAGE2",
            release_config_verified=True,
        )
    out = await run_portfolio_cycle(_env(), act=act)
    assert out.status.endswith("WAIT_GENUINE_STAGE2")


@pytest.mark.asyncio
async def test_cycle_never_retries_ambiguous_action():
    async def act(env):
        raise RuntimeError("V40_PORTFOLIO_ACTION_UNKNOWN_HALT")
    out = await run_portfolio_cycle(_env(), act=act)
    assert out.status == "V40_PORTFOLIO_WORKER_ACT_UNKNOWN_HALT"
    assert out.order_post_may_have_occurred is True
