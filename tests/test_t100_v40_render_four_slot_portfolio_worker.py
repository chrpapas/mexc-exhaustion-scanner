"""Four-slot portfolio worker: combined idle + signal-specific composition.

Offline only: fake SQL pools / MEXC client / witness, real idle-graph and
real signal-graph assembly, real supervisor dispatch. No real POST, no real SQL
pool, no live permit. Verifies (1) position management independent of new
Stage2, (2) the signal-specific entry composition, (3) account-scope evidence,
and (4) candidate advancement after ordinary rejection.
"""
from __future__ import annotations

import hashlib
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

_API_KEY = "k" * 12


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


def _scope():
    return hashlib.sha256(_API_KEY.encode()).hexdigest()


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
        "T100_V40_ACCOUNT_SCOPE_SHA256": _scope(),
        "T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE": "2",
        "T100_V40_PORTFOLIO_MAX_ORDER_USDT": "500",
        "T100_V40_PORTFOLIO_MAX_TOTAL_USDT": "1000",
        "T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT": "100",
        "MEXC_API_KEY": _API_KEY,
        "MEXC_API_SECRET": "s" * 16,
    }
    env.update(overrides)
    return env


def _caps():
    return LiveCaps(
        max_order_usdt=D("500"), max_portfolio_usdt=D("1000"),
        max_daily_loss_usdt=D("100"), leverage=2,
        risk_profile="T100_V40_FOUR_SLOT_PRODUCTION_TRIAL",
    )


def _patch_frame(monkeypatch, frame):
    """Patch the REAL observation dependencies (snapshot coordinator, guardian,
    source, nonflat reader) so the real ``observe()`` returns ``frame`` — rather
    than monkeypatching the entire observe() method."""
    from app.t100_live_four_slot_snapshot_coordinator import (
        FourSlotSnapshotCoordinator,
    )
    from app.t100_live_v40_stage2_source import PostgresV40Stage2Source
    from app.t100_v40_guardian_post_gate import PostgresV40GuardianPostGate
    from app.t100_v40_nonflat_exit_frame_reader import V40RealNonflatExitFrameReader

    async def _inspect(self, **kwargs):
        return frame.snapshot

    monkeypatch.setattr(FourSlotSnapshotCoordinator, "inspect", _inspect)
    if frame.snapshot.status == "NONFLAT_PROVENANCE_MATCHED_NONAUTHORIZING":
        async def _nonflat(self, **kwargs):
            return frame
        monkeypatch.setattr(V40RealNonflatExitFrameReader, "observe", _nonflat)
    else:
        async def _guardian(self):
            return frame.guardian
        async def _latest(self, *, observed_at):
            return frame.source
        monkeypatch.setattr(PostgresV40GuardianPostGate, "verify", _guardian)
        monkeypatch.setattr(PostgresV40Stage2Source, "latest_candidates", _latest)


async def _run_idle_frame(frame, *, monkeypatch, close_witness=None):
    """Assemble the REAL idle graph and run one REAL supervisor cycle, with the
    account observation dependencies pinned to ``frame`` (isolated fixture)."""
    from app.t100_v40_render_four_slot_portfolio_worker import (
        _assemble_idle_and_run_one,
    )

    _patch_frame(monkeypatch, frame)
    if close_witness is not None:
        async def _close(self, projection):
            return close_witness
        monkeypatch.setattr(V40LivePortfolioPorts, "reconcile_native_close", _close)
    source_pool, ledger_pool, writer_pool, client, probe, public_get = _deps()
    report = await _assemble_idle_and_run_one(
        {}, source_pool=source_pool, ledger_pool=ledger_pool,
        writer_pool=writer_pool, client=client, probe=probe,
        public_get=public_get, caps=_caps(), parity_report={},
        account_scope_sha256=_scope(), holder_id="v40-test",
    )
    return _map_report(report)


# ---------------------------------------------------------------------------
# Account identity evidence (scope verified against the signed key)
# ---------------------------------------------------------------------------
def test_worker_halts_without_activation():
    env = _env(T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED="false")
    assert validate_portfolio_config(env).status == (
        "V40_PORTFOLIO_WORKER_ACCOUNT_OR_KILL_ISOLATION_HALT"
    )


def test_account_scope_must_match_signed_key_not_just_hex():
    # A syntactically valid 64-hex scope that does NOT match sha256(api_key)
    # must fail closed (not be accepted as account identity evidence).
    assert validate_portfolio_config(_env(
        T100_V40_ACCOUNT_SCOPE_SHA256="b" * 64,
    )).status == "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_UNVERIFIED"
    assert validate_portfolio_config(_env(
        T100_V40_ACCOUNT_SCOPE_SHA256="not-hex",
    )).status == "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_UNVERIFIED"


def test_worker_requires_separated_roles_and_verified_inputs():
    assert validate_portfolio_config(
        _env(T100_V40_EXECUTOR_RUNTIME_DSN="postgresql://r1:pw@h/signal")
    ).status == "V40_PORTFOLIO_WORKER_SQL_ROLES_NOT_SEPARATED"
    assert validate_portfolio_config(
        _env(T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE="9")
    ).status == "V40_PORTFOLIO_WORKER_LEVERAGE_UNVERIFIED"
    assert validate_portfolio_config(
        _env(T100_V40_PORTFOLIO_MAX_ORDER_USDT="")
    ).status == "V40_PORTFOLIO_WORKER_CAPS_UNVERIFIED"


def test_worker_config_verifies_when_scope_matches_key():
    out = validate_portfolio_config(_env())
    assert out.status == "V40_PORTFOLIO_WORKER_RELEASE_CONFIG_VERIFIED"
    assert out.release_config_verified is True


# ---------------------------------------------------------------------------
# Idle lifecycle: position management independent of new Stage2
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_three_occupied_positions_no_signal_still_process(monkeypatch):
    frame = active(3, with_candidate=False)
    out = await _run_idle_frame(frame, monkeypatch=monkeypatch)
    assert out.observed_slots == 3
    assert out.status.startswith("V40_PORTFOLIO_WORKER_SUPERVISOR_")
    assert out.live_authorization is False


@pytest.mark.asyncio
async def test_four_occupied_positions_blocks_new_entry(monkeypatch):
    frame = active(4)
    frame = replace(
        frame, completed_exit=None,
        no_bar_due_ids=tuple(
            x.position_id for x in frame.snapshot.recovery.recovered
        ),
    )
    out = await _run_idle_frame(frame, monkeypatch=monkeypatch)
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_FOUR_SLOTS_OCCUPIED"
    )
    assert out.observed_slots == 4
    assert not out.entry_allowed


@pytest.mark.asyncio
async def test_flat_without_signal_is_ordinary_wait(monkeypatch):
    frame = await flat(with_candidate=False)
    out = await _run_idle_frame(frame, monkeypatch=monkeypatch)
    assert out.status == "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_WAIT_GENUINE_STAGE2"


@pytest.mark.asyncio
async def test_stop_touch_is_ambiguous_terminal_not_ordinary(monkeypatch):
    from app.t100_v40_unreleased_portfolio_native_close import V40PortfolioCloseWitness
    frame = active(1, high="180", low="80")
    out = await _run_idle_frame(
        frame, monkeypatch=monkeypatch,
        close_witness=V40PortfolioCloseWitness("V40_NATIVE_STOP_CLOSE_UNVERIFIED"),
    )
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_NATIVE_EXIT_RECONCILE_DURABLE_RELEASE_REQUIRED"
    )
    assert not out.entry_allowed


# ---------------------------------------------------------------------------
# Signal-specific composition (gated entry decision, no permit, no order)
# ---------------------------------------------------------------------------
class _Risk:
    def __init__(self):
        pass


class _Witness:
    def __init__(self, risk, terms, quote):
        self.risk = risk
        self.terms = terms
        self.quote = quote

    async def inspect(self, signal):
        return self.risk, self.terms

    async def quote_exact_intent(self, signal, intent, *, max_slippage_bps):
        return self.quote, SimpleNamespace(symbol=signal.symbol)


@pytest.mark.asyncio
async def test_signal_entry_composition_binds_context_and_halts_without_permit(monkeypatch):
    # Exercise the REAL signal-specific composition: admission -> depth ->
    # context -> assemble_concrete_v40_signal_graph -> supervisor (permit=None).
    signal = candidate()
    snapshot = await clean_flat()
    frame = await flat(with_candidate=True)
    frame = replace(frame, snapshot=snapshot)

    plan = V40CrossLeveragePlan(
        STATUS_FEASIBLE,
        signal_id=signal.signal_id, symbol=signal.symbol,
        exact_order_notional_usdt=D("100"),
        portfolio_gross_after_entry_usdt=D("100"),
        observed_equity_usdt=D("50"),
        portfolio_effective_gross_multiple=D("2"),
        selected_exchange_cross_leverage=2,
        required_initial_margin_usdt=D("50"),
        remaining_margin_after_order_and_fees_usdt=D("5"),
        nominal_initial_margin_fits=True,
        frozen_strategy_notional_unchanged=True,
        account_observations_verified=True,
    )
    quote = SimpleNamespace(exact_cross_leverage_plan=plan)
    witness = _Witness(_Risk(), SimpleNamespace(), quote)

    from app.t100_v40_render_four_slot_portfolio_worker import (
        _run_signal_entry,
    )

    def _prepared(signal, *, witness, risk, terms, cost_bps,
                  pilot_notional_ceiling=None):
        return SimpleNamespace(
            intent=SimpleNamespace(
                notional_usdt=D("100"), signal_id=signal.signal_id,
                symbol=signal.symbol, volume_contracts=1, reference_price=D("100"),
            ),
        )

    monkeypatch.setattr(
        "app.t100_live_v40_entry_coordinator.prepare_candidate",
        _prepared,
    )
    _patch_frame(monkeypatch, frame)
    deps = _deps() + (witness,)
    report = await _run_signal_entry(
        {}, frame=frame, deps=deps, caps=_caps(), parity_report={},
        account_scope=_scope(), rejected_signal_ids=frozenset(),
    )
    # The frozen context bound the lot; no permit was issued, so the supervisor
    # reports ENTRY_PERMIT_UNAVAILABLE and never enters.
    assert report.status == "V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
    assert report.entries_allowed is False
    assert report.live_authorization is False


@pytest.mark.asyncio
async def test_signal_entry_skips_vol30_and_rejected_candidate(monkeypatch):
    from app.t100_v40_render_four_slot_portfolio_worker import (
        _run_signal_entry,
    )

    frame = await flat(with_candidate=True)
    signal = frame.source.candidates[0]
    # VOL30 skip: no witness / admission / context is ever computed.
    vol_frame = replace(frame, source=replace(
        frame.source, candidates=(replace(signal, pre24_vol_pct=40.0),),
    ))
    deps = _deps() + (None,)
    report = await _run_signal_entry(
        {}, frame=vol_frame, deps=deps, caps=_caps(), parity_report={},
        account_scope=_scope(), rejected_signal_ids=frozenset(),
    )
    assert report.status == "V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP"
    # Already-rejected candidate advances rather than being re-selected.
    rejected = await _run_signal_entry(
        {}, frame=frame, deps=deps, caps=_caps(), parity_report={},
        account_scope=_scope(),
        rejected_signal_ids=frozenset({signal.signal_id}),
    )
    assert rejected.status == "V40_PORTFOLIO_WORKER_CANDIDATE_ALREADY_REJECTED"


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
# Cycle driver: fail-closed, routes injected action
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
