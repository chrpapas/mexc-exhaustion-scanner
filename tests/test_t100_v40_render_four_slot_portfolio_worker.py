"""Four-slot portfolio worker: combined idle + signal-specific composition.

Offline only, isolated non-executing fixtures: fake SQL pools / MEXC client /
public client raise on any connection, signed GET or POST; the REAL account
observation is pinned to typed frames by patching its dependencies (snapshot
coordinator, guardian, Stage2 source, nonflat reader); candidate witnesses
return typed account evidence without network. The frozen admission
(``prepare_candidate`` -> ``plan_four_slot_v40`` -> ``admission``), the real
idle/signal graph assembly and the real supervisor dispatch are NOT mocked.
No ``LiveMutationPermit`` exists, so no order can be submitted.

Regression tests for the reviewed defects:
  D1 entry consideration restricted to FLAT accounts (occupied_slots == 0)
  D2 the default worker path passed deps=None into the signal-specific entry
  D3 rejected signals were not excluded from the frozen candidate choice
  D4 worker-native rejections were prefixed and halted the monitor
  D5 sha256(api_key) was presented as account identity evidence
  D6 current_stop_preflight=None was an undeclared dependency
  D7 decision-output parity relied on a mocked prepare_candidate
(The follow-up closure tests are in
``test_t100_v40_four_slot_worker_integration_closure.py``.)

The default operator limits below are consistent with the frozen strategy on
the 10,000 USDT fixture account (the worker now refuses an unchanged frozen
lot that would exceed them).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

import app.t100_v40_render_four_slot_portfolio_worker as worker
from app.t100_200_strategy import STRATEGY_ID
from app.t100_live_execution import EntryIntent, LiveCaps
from app.t100_live_four_slot_snapshot_coordinator import FourSlotSnapshotCoordinator
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_live_v40_dispatch_executor import V40CurrentRiskEvidence
from app.t100_live_v40_entry_coordinator import (
    FROZEN_ADMISSION_REJECT,
    V40ContractTerms,
    frozen_rejection_for,
)
from app.t100_live_v40_stage2_source import (
    PostgresV40Stage2Source,
    inspect_stage2_candidate,
)
from app.t100_v40_admission import admission, lot_quantize_v39
from app.t100_v40_exchange_leverage_plan import (
    STATUS_FEASIBLE,
    V40CrossLeverageInputs,
    V40CrossLeveragePlan,
    assess_exact_v40_cross_leverage,
)
from app.t100_v40_full_portfolio_runtime import V40LivePortfolioPorts
from app.t100_v40_guardian_post_gate import PostgresV40GuardianPostGate
from app.t100_v40_nonflat_exit_frame_reader import V40RealNonflatExitFrameReader
from app.t100_v40_render_four_slot_portfolio_worker import (
    FEE_RESERVE_RATIO,
    V40PortfolioWorkerStatus,
    _map_report,
    build_portfolio_post_context,
    run_portfolio_cycle,
    run_portfolio_monitor,
    validate_portfolio_config,
)
from tests.test_t100_live_v40_entry_coordinator import candidate
from tests.test_t100_live_v40_stage2_source import T
from tests.test_t100_v40_live_portfolio_supervisor import (
    active,
    clean_flat,
    flat,
)

_API_KEY = "k" * 12
_PERMIT_UNAVAILABLE = (
    "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
)
_VOL30 = "V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP"
_REJECTED = "V40_PORTFOLIO_WORKER_FROZEN_ADMISSION_REJECTED"
_ALL_REJECTED_WAIT = "V40_PORTFOLIO_WORKER_CANDIDATES_ALREADY_REJECTED_WAIT"
_LEVERAGE = 3
_VOLATILE = [100.0 if i % 2 == 0 else 150.0 for i in range(49)]
# Marked exposure witnessed per occupancy. At three slots it binds the frozen
# shock budget, so the frozen lot depends on the occupied account state.
_MARKED = {0: "0", 1: "2000", 2: "6000", 3: "20000"}


class _Pool:
    def __init__(self):
        self.closed = False

    async def acquire(self):
        raise AssertionError("isolated fixture: no DB connection")

    async def fetchrow(self, *a):
        raise AssertionError("isolated fixture: no DB write")

    async def close(self):
        self.closed = True


class _Client:
    async def _private_get(self, *a, **k):
        raise AssertionError("isolated fixture: no signed GET")

    async def _private_post(self, *a, **k):
        raise AssertionError("isolated fixture: no order submission")


class _Public:
    async def get(self, *a, **k):
        raise AssertionError("isolated fixture: no public GET")


def _deps():
    client = _Client()
    return (
        _Pool(), _Pool(), _Pool(),
        client, ReadOnlyMexcProbe(client), _Public(),
    )


def _scope(key=_API_KEY):
    return hashlib.sha256(key.encode()).hexdigest()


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
        # Operator pin of the dedicated sub-account UID (fixture UID).
        "T100_V40_ACCOUNT_UID_SHA256": hashlib.sha256(b"73000001").hexdigest(),
        "T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE": str(_LEVERAGE),
        "T100_V40_PORTFOLIO_MAX_ORDER_USDT": "10000",
        "T100_V40_PORTFOLIO_MAX_TOTAL_USDT": "40000",
        "T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT": "10000",
        "MEXC_API_KEY": _API_KEY,
        "MEXC_API_SECRET": "s" * 16,
    }
    env.update(overrides)
    return env


def _caps():
    return LiveCaps(
        max_order_usdt=D("10000"), max_portfolio_usdt=D("40000"),
        max_daily_loss_usdt=D("10000"), leverage=_LEVERAGE,
        risk_profile="T100_V40_FOUR_SLOT_PRODUCTION_TRIAL",
    )


def _terms(**kw):
    args = {
        "contract_size": D("1"), "volume_step": D("1"), "min_volume": D("1"),
        "max_volume": D("1000000"), "price_tick": D(".01"),
        "private_order_permission_verified": True,
        "market_state_and_country_verified": True,
    }
    args.update(kw)
    return V40ContractTerms(**args)


def _stage2(signal_id, symbol, *, closes=None, amount=100000.0, atr=5.8):
    """Genuine typed Stage2 built by the REAL source validator (same bar as
    ``candidate()``); prior closes are newest-first."""
    closes = list(closes or [100.0] * 49)
    signal = {
        "id": signal_id, "strategy_id": STRATEGY_ID, "symbol": symbol,
        "p2_at": T, "feature_at": T - timedelta(minutes=30),
        "created_at": T + timedelta(seconds=8), "entry_price": closes[0],
        "physical_episode_seq": 2, "stage_no": 2, "stage1_return_24h": .20,
        "stage1_atr7_pct": atr, "stage1_strict365": True,
        "stage1_eligible": True,
        "t100_tier": "HIGH_225" if atr >= 5.7 else "LOW_100",
        "eligible_stage2": True, "trade_decision": "accepted",
    }
    bars = [{
        "open_time": T - timedelta(minutes=30 * i),
        "high": closes[i - 1] * 1.02, "close": closes[i - 1], "amount": amount,
    } for i in range(1, 50)]
    return inspect_stage2_candidate(
        signal, bars, observed_at=T + timedelta(seconds=25),
    )


async def _frame(occupied, candidates):
    """Typed frame with ``occupied`` protected slots and no due Min30 bar."""
    if occupied == 0:
        base = await flat(with_candidate=False)
    else:
        base = active(occupied, with_candidate=False)
        base = replace(
            base, completed_exit=None,
            no_bar_due_ids=tuple(
                p.position_id for p in base.snapshot.recovery.recovered
            ),
        )
    return replace(base, source=replace(base.source, candidates=tuple(candidates)))


class _FramePin:
    """Patch the REAL observation dependencies (snapshot coordinator, flat
    guardian, Stage2 source, nonflat reader) so every real ``observe()``
    returns ``self.frame``; the pinned frame can be swapped between cycles."""

    def __init__(self, monkeypatch, frame):
        self.frame = frame
        pin = self

        async def _inspect(self, **kwargs):
            return pin.frame.snapshot

        async def _nonflat(self, **kwargs):
            return pin.frame

        async def _guardian(self):
            return pin.frame.guardian

        async def _latest(self, *, observed_at):
            return pin.frame.source

        monkeypatch.setattr(FourSlotSnapshotCoordinator, "inspect", _inspect)
        monkeypatch.setattr(V40RealNonflatExitFrameReader, "observe", _nonflat)
        monkeypatch.setattr(PostgresV40GuardianPostGate, "verify", _guardian)
        monkeypatch.setattr(PostgresV40Stage2Source, "latest_candidates", _latest)


class _IsolatedWitness:
    """Non-executing candidate witness: typed account evidence for one observed
    snapshot, and the exact-lot CROSS plan from the REAL leverage arithmetic,
    evaluated at the configured leverage as the real witness does."""

    def __init__(self, snapshot, *, equity, marked, available, terms=None,
                 operator_max_leverage=_LEVERAGE):
        self.snapshot = snapshot
        self.equity, self.marked = D(equity), D(marked)
        self.available = D(available)
        self.terms = terms if terms is not None else _terms()
        self.operator_max_leverage = operator_max_leverage
        self.calls = []

    def risk(self):
        return V40CurrentRiskEvidence(
            current_account_equity_usdt=self.equity,
            available_margin_usdt=self.available,
            portfolio_notional_usdt=self.marked,
            realized_today_loss_usdt=D("0"),
            current_owned_positions=self.snapshot.occupied_slots,
            signal_age_seconds=25.0, book_age_ms=100,
            observed_sell_vwap=D("0"),
            inventory_bookended_complete=True,
            no_unowned_positions_or_orders=True,
            cross_collateral_verified=True,
            private_risk_tier_verified=True,
            contract_trading_access_verified=True,
            hedge_mode_verified=True,
            no_unresolved_mutations=True,
        )

    def plan(self, signal, intent):
        return assess_exact_v40_cross_leverage(V40CrossLeverageInputs(
            signal_id=signal.signal_id, symbol=signal.symbol,
            frozen_lot_notional_usdt=intent.notional_usdt,
            executable_intent_notional_usdt=intent.notional_usdt,
            current_gross_notional_usdt=self.marked,
            account_equity_usdt=self.equity,
            signed_available_initial_margin_usdt=self.available,
            independent_fee_reserve_usdt=intent.notional_usdt * D("0.02"),
            required_remaining_margin_headroom_usdt=self.equity * D("0.05"),
            observed_contract_max_cross_leverage=5,
            observed_account_max_cross_leverage=5,
            operator_max_cross_leverage=self.operator_max_leverage,
            required_exchange_cross_leverage=self.operator_max_leverage,
            account_cross_mode_verified=True,
            account_identity_bookended_verified=True,
            available_margin_private_signed_get_verified=True,
            per_contract_and_private_leverage_tiers_verified=True,
            frozen_strategy_lot_and_signal_verified=True,
        ))

    async def inspect(self, signal):
        self.calls.append(("inspect", signal.signal_id))
        return self.risk(), self.terms

    async def quote_exact_intent(self, signal, intent, *, max_slippage_bps):
        self.calls.append(("quote", signal.signal_id))
        quote = SimpleNamespace(exact_cross_leverage_plan=self.plan(signal, intent))
        return quote, SimpleNamespace(symbol=signal.symbol)


def _capture_signal_graphs(monkeypatch):
    """Record (not replace) every REAL signal-specific graph assembly."""
    import app.t100_v40_concrete_portfolio_factory as factory

    real = factory.assemble_concrete_v40_signal_graph
    captured = []

    def spy(**kwargs):
        graph = real(**kwargs)
        captured.append({"kwargs": kwargs, "context": kwargs["context"], "graph": graph})
        return graph

    monkeypatch.setattr(factory, "assemble_concrete_v40_signal_graph", spy)
    return captured


def _direct_frozen(signal, *, equity, marked, occupied):
    """The frozen V40 admission computed directly (no worker code)."""
    return admission(
        prior_bars=signal.prior_bars,
        admission_open_ts=signal.admission_open_ts,
        equity_usdt=float(equity), marked_existing_usdt=float(marked),
        stage1_atr7_pct=signal.stage1_atr7_pct,
        active_positions=occupied, already_open_symbol=False, cost_bps=100.,
    )


def _direct_lot(signal, modeled, terms):
    return EntryIntent.build(
        signal_id=signal.signal_id, symbol=signal.symbol,
        reference_price=D(str(signal.entry_reference_price)),
        notional_usdt=D(str(modeled)),
        contract_size=terms.contract_size, volume_step=terms.volume_step,
        min_volume=terms.min_volume, max_volume=terms.max_volume,
        price_tick=terms.price_tick,
    )


async def _assemble_idle_frame(frame, *, monkeypatch, close_witness=None):
    """Assemble the REAL idle graph and run one REAL supervisor cycle."""
    from app.t100_v40_render_four_slot_portfolio_worker import (
        _assemble_idle_and_run_one,
    )

    _FramePin(monkeypatch, frame)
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


async def _no_pause(_seconds):
    return None


def _rejection(signal, action="REJECT"):
    """Typed frozen rejection record, as the worker reports it."""
    reason = "vol_ge_30" if action == "SKIP" else FROZEN_ADMISSION_REJECT
    return frozen_rejection_for(signal, action=action, reason=reason)


# ---------------------------------------------------------------------------
# Configuration gate
# ---------------------------------------------------------------------------
def test_worker_without_activation_is_explicitly_disabled_not_a_crash():
    env = _env(T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED="false")
    out = validate_portfolio_config(env)
    assert out.status == "V40_PORTFOLIO_WORKER_DISABLED"
    assert out.release_config_verified is False
    assert out.diagnostics == ("worker_intentionally_disabled",)


def test_worker_requires_separated_roles_and_valid_inputs():
    assert validate_portfolio_config(
        _env(T100_V40_EXECUTOR_RUNTIME_DSN="postgresql://r1:pw@h/signal")
    ).status == "V40_PORTFOLIO_WORKER_SQL_ROLES_NOT_SEPARATED"
    assert validate_portfolio_config(
        _env(T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE="9")
    ).status == "V40_PORTFOLIO_WORKER_LEVERAGE_UNVERIFIED"
    assert validate_portfolio_config(
        _env(T100_V40_PORTFOLIO_MAX_ORDER_USDT="")
    ).status == "V40_PORTFOLIO_WORKER_CAPS_UNVERIFIED"


def _live_env(**overrides):
    from app.t100_live_guards import LIVE_CONFIRMATION
    values = dict(
        T100_EXECUTION_MODE="live", TRADING_MODE="live",
        T100_LIVE_KILL_SWITCH="false", T100_LIVE_ORDER_API_ENABLED="true",
        EXECUTION_ENABLED="true", T100_LIVE_OPERATOR_CONFIRM=LIVE_CONFIRMATION,
    )
    values.update(overrides)
    return _env(**values)


def test_live_configuration_uses_existing_operator_controls_but_is_not_authorization():
    out = validate_portfolio_config(_live_env())
    assert out.status == "V40_PORTFOLIO_WORKER_RELEASE_CONFIG_VERIFIED"
    assert out.release_config_verified is True
    assert out.live_authorization is False
    assert out.account_identity_verified is False
    assert out.diagnostics == ("live_configuration_validated_nonauthorizing",)


@pytest.mark.parametrize("overrides,failure", [
    ({"T100_LIVE_KILL_SWITCH": "true"}, "kill_switch_engaged"),
    ({"T100_LIVE_ORDER_API_ENABLED": "false"}, "order_api_switch_off"),
    ({"T100_LIVE_OPERATOR_CONFIRM": ""}, "operator_confirmation_missing"),
    ({"EXECUTION_ENABLED": "false"}, "live_execution_enabled_true_required"),
])
def test_live_configuration_fails_closed_with_actionable_control(overrides, failure):
    out = validate_portfolio_config(_live_env(**overrides))
    assert out.status == "V40_PORTFOLIO_WORKER_LIVE_AUTHORIZATION_CONFIG_HALT"
    assert failure in out.diagnostics
    assert out.release_config_verified is False
    assert out.live_authorization is False


@pytest.mark.asyncio
async def test_disabled_monitor_exits_cleanly_in_oneshot_without_calling_cycle(capsys):
    called = False

    async def cycle(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("disabled worker must not connect")

    code = await run_portfolio_monitor(
        _env(T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED="false"),
        max_cycles=1, cycle=cycle,
    )
    assert code == 0 and called is False
    assert "V40_PORTFOLIO_WORKER_DISABLED" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# D5: sha256(api_key) is credential/scope-pin consistency, not account identity
# ---------------------------------------------------------------------------
def test_d5_scope_pin_match_is_credential_consistency_not_account_identity():
    out = validate_portfolio_config(_env())
    assert out.status == "V40_PORTFOLIO_WORKER_RELEASE_CONFIG_VERIFIED"
    assert out.release_config_verified is True
    assert out.credential_scope_consistent is True
    # Configuration alone never claims the venue account; only a cycle whose
    # witness verified the signed UID binding does (test_t100_v40_account_binding).
    assert out.account_identity_verified is False


@pytest.mark.parametrize("scope,status", [
    (_scope("another-api-key-1"),
     "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_KEY_FINGERPRINT_MISMATCH"),
    ("b" * 64, "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_KEY_FINGERPRINT_MISMATCH"),
    (_scope().upper(), "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_FORMAT_INVALID"),
    (" " + _scope()[1:], "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_FORMAT_INVALID"),
    (_scope() + "0", "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_FORMAT_INVALID"),
    ("not-hex", "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_FORMAT_INVALID"),
    ("", "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_FORMAT_INVALID"),
])
def test_d5_scope_pin_validation_fails_closed(scope, status):
    out = validate_portfolio_config(_env(T100_V40_ACCOUNT_SCOPE_SHA256=scope))
    assert out.status == status
    assert out.release_config_verified is False
    assert out.credential_scope_consistent is False
    assert out.account_identity_verified is False


def test_d5_rotated_api_key_without_new_scope_pin_fails_closed():
    out = validate_portfolio_config(_env(MEXC_API_KEY="r" * 16))
    assert out.status == (
        "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_KEY_FINGERPRINT_MISMATCH"
    )
    assert out.credential_scope_consistent is False


@pytest.mark.asyncio
async def test_d5_no_cycle_result_claims_account_identity(monkeypatch):
    frame = await _frame(1, (candidate(),))
    pin = _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="2000", available="8000",
    )
    signal_path = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))
    pin.frame = await _frame(0, ())
    idle_path = await run_portfolio_cycle(_env(), deps=_deps())
    for out in (signal_path, idle_path):
        assert out.release_config_verified is True
        assert out.credential_scope_consistent is True
        assert out.account_identity_verified is False
        assert out.live_authorization is False


# ---------------------------------------------------------------------------
# Idle lifecycle: position management independent of new Stage2
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_three_occupied_positions_no_signal_still_process(monkeypatch):
    frame = active(3, with_candidate=False)
    out = await _assemble_idle_frame(frame, monkeypatch=monkeypatch)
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
    out = await _assemble_idle_frame(frame, monkeypatch=monkeypatch)
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_FOUR_SLOTS_OCCUPIED"
    )
    assert out.observed_slots == 4
    assert not out.entry_allowed


@pytest.mark.asyncio
async def test_four_occupied_positions_never_consult_candidate_witness(monkeypatch):
    frame = await _frame(4, (candidate(),))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="20000", available="8000",
    )
    out = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_FOUR_SLOTS_OCCUPIED"
    )
    assert witness.calls == []


@pytest.mark.asyncio
async def test_flat_without_signal_is_ordinary_wait(monkeypatch):
    frame = await flat(with_candidate=False)
    out = await _assemble_idle_frame(frame, monkeypatch=monkeypatch)
    assert out.status == "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_WAIT_GENUINE_STAGE2"


@pytest.mark.asyncio
async def test_stop_touch_is_ambiguous_terminal_not_ordinary(monkeypatch):
    from app.t100_v40_unreleased_portfolio_native_close import V40PortfolioCloseWitness
    frame = active(1, high="180", low="80")
    out = await _assemble_idle_frame(
        frame, monkeypatch=monkeypatch,
        close_witness=V40PortfolioCloseWitness("V40_NATIVE_STOP_CLOSE_UNVERIFIED"),
    )
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_NATIVE_EXIT_RECONCILE_DURABLE_RELEASE_REQUIRED"
    )
    assert not out.entry_allowed


@pytest.mark.asyncio
async def test_due_position_management_is_serialized_before_candidate(monkeypatch):
    # A completed Min30 bar is due: the idle supervisor manages positions
    # first; the frozen candidate decision waits for a later cycle.
    frame = active(2, low="86", with_candidate=True)
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="6000", available="8000",
    )
    out = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_STOP_PERMIT_UNAVAILABLE"
    )
    assert witness.calls == []


# ---------------------------------------------------------------------------
# D1: frozen candidate consideration with 0, 1, 2 and 3 occupied slots
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["admit", "vol30_skip", "turnover_reject"])
@pytest.mark.parametrize("occupied", [0, 1, 2, 3])
async def test_d1_frozen_decision_parity_for_zero_to_three_occupied_slots(
    monkeypatch, occupied, kind,
):
    signal = {
        "admit": candidate(),
        "vol30_skip": _stage2(42, "EXAMPLE_USDT", closes=_VOLATILE),
        "turnover_reject": _stage2(42, "EXAMPLE_USDT", amount=1e-7),
    }[kind]
    frame = await _frame(occupied, (signal,))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked=_MARKED[occupied],
        available="8000",
    )
    graphs = _capture_signal_graphs(monkeypatch)

    out = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))

    direct = _direct_frozen(
        signal, equity="10000", marked=_MARKED[occupied], occupied=occupied,
    )
    assert direct.action == {
        "admit": "ADMIT", "vol30_skip": "SKIP", "turnover_reject": "REJECT",
    }[kind]
    assert out.entry_allowed is False and out.live_authorization is False
    assert out.observed_slots == occupied, out.status
    if direct.action == "ADMIT":
        expected = _direct_lot(signal, direct.modeled_notional_usdt, _terms())
        assert witness.calls == [("inspect", 42), ("quote", 42)], out.status
        assert len(graphs) == 1
        context = graphs[0]["context"]
        assert context.frozen_order_notional_usdt == expected.notional_usdt
        assert context.expected_occupied_slots == occupied
        assert set(context.expected_owned_position_ids) == {
            p.position_id for p in (
                frame.snapshot.recovery.recovered if occupied else ()
            )
        }
        assert out.status == _PERMIT_UNAVAILABLE
        assert out.signal_id == 42
    elif direct.action == "SKIP":
        assert out.status == _VOL30, out.status
        assert out.signal_id == 42
        assert witness.calls == [] and graphs == []
    else:
        assert out.status == _REJECTED, out.status
        assert out.signal_id == 42
        assert witness.calls == [("inspect", 42)] and graphs == []


@pytest.mark.asyncio
async def test_d1_held_symbol_is_not_reconsidered(monkeypatch):
    frame = await _frame(2, ())
    held = frame.snapshot.recovery.recovered[0].symbol
    frame = replace(frame, source=replace(
        frame.source, candidates=(_stage2(42, held),),
    ))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="6000", available="8000",
    )
    out = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))
    assert out.status == (
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_DUPLICATE_SYMBOL_SKIP"
    )
    assert witness.calls == []


# ---------------------------------------------------------------------------
# D2: the default (deps=None) worker dependency-construction path
# ---------------------------------------------------------------------------
def _install_default_dependency_fakes(monkeypatch):
    """Replace only the network/SQL constructors used by the DEFAULT path."""
    created = {"pools": [], "clients": [], "public": []}

    async def create_pool(**kwargs):
        pool = _Pool()
        pool.kwargs = kwargs
        created["pools"].append(pool)
        return pool

    class FakeMexcTradeClient(_Client):
        def __init__(self, base_url, *, api_key, api_secret):
            self.base_url, self.api_key = base_url, api_key
            self.closed = False
            created["clients"].append(self)

        async def close(self):
            self.closed = True

    class FakeAsyncClient(_Public):
        def __init__(self, *, base_url, **kwargs):
            self.base_url = base_url
            self.closed = False
            created["public"].append(self)

        async def aclose(self):
            self.closed = True

    monkeypatch.setattr("asyncpg.create_pool", create_pool)
    monkeypatch.setattr("app.mexc_trade.MexcTradeClient", FakeMexcTradeClient)
    monkeypatch.setattr("httpx.AsyncClient", FakeAsyncClient)
    return created


def _assert_default_resources_created_and_closed(created, env):
    assert [p.kwargs["dsn"] for p in created["pools"]] == [
        env["T100_V40_SIGNAL_READER_DSN"],
        env["T100_V40_EXECUTOR_RUNTIME_DSN"],
        env["T100_V40_PORTFOLIO_WRITER_DSN"],
    ]
    assert [p.kwargs.get("server_settings") for p in created["pools"]] == [
        {"default_transaction_read_only": "on"},
        {"default_transaction_read_only": "on"},
        None,
    ]
    assert len(created["clients"]) == 1 and len(created["public"]) == 1
    assert created["clients"][0].api_key == env["MEXC_API_KEY"]
    assert all(p.closed for p in created["pools"])
    assert created["clients"][0].closed and created["public"][0].closed


@pytest.mark.parametrize("occupied", [0, 1])
@pytest.mark.asyncio
async def test_d2_default_path_builds_real_witness_and_signal_graph(
    monkeypatch, occupied,
):
    # deps=None, FLAT (first entry) or occupied: the default real witness is
    # built and the decision is reached; never a TypeError masked as an
    # unknown halt. (Its real GET-only validation runs in the closure tests.)
    from app.t100_v40_owned_cross_candidate_witness import (
        V40OwnedCrossCandidateWitness,
    )

    created = _install_default_dependency_fakes(monkeypatch)
    frame = await _frame(occupied, (candidate(),))
    _FramePin(monkeypatch, frame)
    isolated = _IsolatedWitness(
        frame.snapshot, equity="10000", marked=_MARKED[occupied],
        available="8000",
    )
    bound = []

    async def inspect(self, signal):  # isolates the witness's signed GETs only
        bound.append(self)
        return await isolated.inspect(signal)

    async def quote_exact_intent(self, signal, intent, *, max_slippage_bps):
        return await isolated.quote_exact_intent(
            signal, intent, max_slippage_bps=max_slippage_bps,
        )

    monkeypatch.setattr(V40OwnedCrossCandidateWitness, "inspect", inspect)
    monkeypatch.setattr(
        V40OwnedCrossCandidateWitness, "quote_exact_intent", quote_exact_intent,
    )
    graphs = _capture_signal_graphs(monkeypatch)
    env = _env()

    out = await run_portfolio_cycle(env)  # deps=None: the normal worker path

    assert out.status == _PERMIT_UNAVAILABLE, out
    assert out.signal_id == 42 and out.order_post_may_have_occurred is False
    assert len(bound) == 1, "default witness never constructed/consulted"
    witness = bound[0]
    client, public = created["clients"][0], created["public"][0]
    source_pool, ledger_pool, writer_pool = created["pools"]
    assert type(witness) is V40OwnedCrossCandidateWitness
    assert witness.private._client is client and witness.public is public
    assert witness.ledger.pool is ledger_pool
    assert witness.required_cross_leverage == _LEVERAGE
    assert witness.operator_max_cross_leverage == _LEVERAGE
    kwargs = graphs[0]["kwargs"]
    assert kwargs["source_pool"] is source_pool
    assert kwargs["ledger_pool"] is ledger_pool
    assert kwargs["writer_pool"] is writer_pool
    assert kwargs["client"] is client and kwargs["probe"]._client is client
    assert kwargs["public_get"] is public
    assert kwargs["entry_risk_witness"] is witness
    _assert_default_resources_created_and_closed(created, env)


# ---------------------------------------------------------------------------
# D3: a rejected first candidate is excluded; the second is considered
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("occupied", [0, 2])
@pytest.mark.asyncio
async def test_d3_rejected_first_candidate_excluded_second_considered(
    monkeypatch, occupied,
):
    first = _stage2(42, "FIRST_USDT", amount=1e-7)   # frozen admission REJECT
    second = _stage2(43, "SECOND_USDT")
    frame = await _frame(occupied, (first, second))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked=_MARKED[occupied],
        available="8000",
    )
    graphs = _capture_signal_graphs(monkeypatch)

    out = await run_portfolio_cycle(
        _env(), deps=_deps() + (witness,),
        frozen_rejections=frozenset({_rejection(first)}),
    )

    assert witness.calls[:1] == [("inspect", 43)], out.status
    assert [g["kwargs"]["signal"].signal_id for g in graphs] == [43]
    direct = _direct_frozen(
        second, equity="10000", marked=_MARKED[occupied], occupied=occupied,
    )
    assert graphs[0]["context"].frozen_order_notional_usdt == _direct_lot(
        second, direct.modeled_notional_usdt, _terms(),
    ).notional_usdt
    assert out.signal_id == 43 and out.symbol == "SECOND_USDT"
    assert out.modeled_notional_usdt == direct.modeled_notional_usdt
    # The supervisor applies the same records: its pinned entry gate selects
    # the same second candidate (and stops only at the missing permit).
    assert out.status == _PERMIT_UNAVAILABLE
    assert out.supervisor_signal_id == second.signal_id
    assert out.entry_allowed is False and out.live_authorization is False


@pytest.mark.asyncio
async def test_d3_unexplained_supervisor_candidate_change_halts(monkeypatch, capsys):
    # The supervisor's fresh tape gains an earlier, never-rejected Stage2
    # between the worker's observation and its own: halt, never continue.
    first, second = candidate(), _stage2(43, "SECOND_USDT")
    frame = await _frame(0, (second,))
    _FramePin(monkeypatch, frame)
    later = replace(frame.source, candidates=(first, second))
    reads = []

    async def latest(self, *, observed_at):
        reads.append(observed_at)
        return frame.source if len(reads) == 1 else later

    monkeypatch.setattr(PostgresV40Stage2Source, "latest_candidates", latest)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="0", available="10000",
    )

    async def cycle(env, *, frozen_rejections):
        return await run_portfolio_cycle(
            env, deps=_deps() + (witness,),
            frozen_rejections=frozen_rejections,
        )

    code = await run_portfolio_monitor(
        _env(), max_cycles=3, cycle=cycle, pause=_no_pause,
    )
    [line] = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert line["status"] == "V40_PORTFOLIO_WORKER_SUPERVISOR_CANDIDATE_MISMATCH_HALT"
    assert line["signal_id"] == 43 and line["supervisor_signal_id"] == 42
    assert code == 2


@pytest.mark.asyncio
async def test_d3_frozen_first_candidate_excludes_rejected_and_held():
    frame = await _frame(2, ())
    held = frame.snapshot.recovery.recovered[0].symbol
    first, third = candidate(), _stage2(44, "THIRD_USDT")
    batch = (first, _stage2(43, held), third)
    frame = replace(frame, source=replace(frame.source, candidates=batch))
    assert worker._frozen_first_candidate(frame, frozenset()).signal_id == 42
    assert worker._frozen_first_candidate(
        frame, frozenset({_rejection(first)}),
    ).signal_id == 44
    assert worker._frozen_first_candidate(
        frame, frozenset({_rejection(first), _rejection(third)}),
    ) is None


# ---------------------------------------------------------------------------
# D4: worker-native rejection statuses; successive monitor cycles
# ---------------------------------------------------------------------------
def test_d4_map_report_never_prefixes_worker_native_statuses():
    for status in (_VOL30, _REJECTED, _ALL_REJECTED_WAIT):
        native = V40PortfolioWorkerStatus(
            status, release_config_verified=True, signal_id=42,
        )
        assert _map_report(native) is native


@pytest.mark.parametrize("occupied", [0, 2])
@pytest.mark.asyncio
async def test_d4_monitor_advances_after_vol30_and_admission_rejection(
    monkeypatch, capsys, occupied,
):
    volatile = _stage2(42, "VOLATILE_USDT", closes=_VOLATILE)
    illiquid = _stage2(43, "ILLIQUID_USDT", amount=1e-7)
    frame = await _frame(occupied, (volatile, illiquid))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked=_MARKED[occupied],
        available="8000",
    )
    seen = []

    async def cycle(env, *, frozen_rejections):
        seen.append(frozen_rejections)
        return await run_portfolio_cycle(
            env, deps=_deps() + (witness,),
            frozen_rejections=frozen_rejections,
        )

    code = await run_portfolio_monitor(
        _env(), max_cycles=4, cycle=cycle, pause=_no_pause,
    )
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [x["status"] for x in lines] == [
        _VOL30, _REJECTED, _ALL_REJECTED_WAIT, _ALL_REJECTED_WAIT,
    ]
    assert [x["signal_id"] for x in lines] == [42, 43, None, None]
    skip, reject = _rejection(volatile, "SKIP"), _rejection(illiquid)
    assert [x["frozen_rejection"] for x in lines] == [
        asdict(skip), asdict(reject), None, None,
    ]
    assert seen == [
        frozenset(), frozenset({skip}), frozenset({skip, reject}),
        frozenset({skip, reject}),
    ]
    assert witness.calls == [("inspect", 43)]
    assert code == 0


@pytest.mark.asyncio
async def test_d4_rejection_status_without_its_record_is_not_ordinary(capsys):
    async def cycle(env, *, frozen_rejections):
        return V40PortfolioWorkerStatus(
            _REJECTED, release_config_verified=True, signal_id=42,
            symbol="EXAMPLE_USDT",
        )

    code = await run_portfolio_monitor(
        _env(), max_cycles=3, cycle=cycle, pause=_no_pause,
    )
    assert len(capsys.readouterr().out.splitlines()) == 1
    assert code == 2


@pytest.mark.asyncio
async def test_d4_monitor_still_halts_on_non_ordinary_outcome(monkeypatch, capsys):
    frame = active(2, low="86", with_candidate=False)  # due stop tightening
    _FramePin(monkeypatch, frame)

    async def cycle(env, *, frozen_rejections):
        return await run_portfolio_cycle(
            env, deps=_deps(), frozen_rejections=frozen_rejections,
        )

    code = await run_portfolio_monitor(
        _env(), max_cycles=5, cycle=cycle, pause=_no_pause,
    )
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [x["status"] for x in lines] == [
        "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_STOP_PERMIT_UNAVAILABLE",
    ]
    assert code == 2


# ---------------------------------------------------------------------------
# D6: the stop preflight dependency is declared and stop tightening fails closed
# ---------------------------------------------------------------------------
def test_d6_stop_preflight_default_and_uncertified_amendment_are_declared():
    # None: the factory binds its default preflight to the graph's own
    # readers (closure test I4). The native-stop amendment contract itself
    # remains uncertified and is declared unresolved, never asserted.
    assert worker.CURRENT_STOP_PREFLIGHT is None
    assert "NATIVE_STOP_AMENDMENT_CERTIFICATION" in worker.UNRESOLVED_DEPENDENCIES


@pytest.mark.asyncio
async def test_d6_signal_graph_without_current_stop_preflight_fails_closed(
    monkeypatch,
):
    from app.t100_v40_live_portfolio_supervisor import V40PortfolioSupervisor
    from app.t100_v40_portfolio_stop_supervisor_port import (
        V40FourSlotStopPortHalted,
    )
    from app.t100_v40_real_current_stop_preflight import (
        V40RealCurrentStopPreflight,
    )

    frame = await _frame(0, (candidate(),))
    pin = _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="0", available="10000",
    )
    graphs = _capture_signal_graphs(monkeypatch)
    out = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))
    assert out.status == _PERMIT_UNAVAILABLE
    assert graphs[0]["kwargs"]["current_stop_preflight"] is None
    graph = graphs[0]["graph"]

    preflight_calls = []

    async def never(self, position_id):
        preflight_calls.append(position_id)
        raise AssertionError("stop preflight must not be reached")

    monkeypatch.setattr(V40RealCurrentStopPreflight, "observe", never)
    # A fresh observation now shows a due trailing-stop tightening.
    pin.frame = active(2, low="86", with_candidate=False)
    due = pin.frame.completed_exit
    assert due.batch.proposed_stop_amendment_count == 1

    no_permit = await graph.supervisor.run_one(permit=None)
    assert no_permit.status == "V40_SUPERVISOR_STOP_PERMIT_UNAVAILABLE"

    # Even when the supervisor's own permit check is forced open, the typed
    # certified-transport permit requirement of the ports still refuses.
    monkeypatch.setattr(
        V40PortfolioSupervisor, "_permit_valid", staticmethod(lambda permit: True),
    )
    forced = await graph.supervisor.run_one(permit=object())
    assert forced.status == "V40_SUPERVISOR_STOP_UNKNOWN_RECONCILE"
    assert forced.must_reconcile_before_next_cycle is True

    # The stop port itself halts on the uncertified native-stop contract
    # before any preflight, journal or POST.
    with pytest.raises(V40FourSlotStopPortHalted, match="CONTRACT_UNCERTIFIED"):
        await graph.stop.tighten_one_stop(due, permit=object())
    assert preflight_calls == []


# ---------------------------------------------------------------------------
# D7: decision output from the ACTUAL frozen admission (no mocked planner)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("occupied", [0, 3])
@pytest.mark.asyncio
async def test_d7_decision_output_matches_actual_frozen_admission(
    monkeypatch, occupied,
):
    import app.t100_live_v40_entry_coordinator as coordinator

    assert coordinator.prepare_candidate.__module__ == coordinator.__name__
    signal = candidate()
    frame = await _frame(occupied, (signal,))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked=_MARKED[occupied],
        available="8000",
    )
    out = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))

    direct = _direct_frozen(
        signal, equity="10000", marked=_MARKED[occupied], occupied=occupied,
    )
    lot = _direct_lot(signal, direct.modeled_notional_usdt, _terms())
    v39_volume, v39_notional, _children = lot_quantize_v39(
        modeled_notional=direct.modeled_notional_usdt,
        entry_price=signal.entry_reference_price,
        contract_size="1", volume_step="1", min_volume="1", max_volume="1000000",
    )
    assert out.status == _PERMIT_UNAVAILABLE
    assert out.admission_action == "ADMIT" == direct.action
    assert out.admission_reason == direct.reason
    assert out.pre24_vol_pct == signal.pre24_vol_pct
    assert out.modeled_notional_usdt == direct.modeled_notional_usdt
    assert D(out.order_notional_usdt) == lot.notional_usdt == v39_notional
    assert D(out.order_volume_contracts) == lot.volume_contracts == v39_volume
    assert out.supervisor_signal_id == out.signal_id == signal.signal_id


@pytest.mark.asyncio
async def test_d7_rejection_decision_outputs(monkeypatch):
    volatile = _stage2(42, "EXAMPLE_USDT", closes=_VOLATILE)
    frame = await _frame(0, (volatile,))
    pin = _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="0", available="10000",
    )
    skipped = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))
    assert skipped.status == _VOL30
    assert skipped.admission_action == "SKIP"
    assert skipped.pre24_vol_pct == volatile.pre24_vol_pct >= 30
    assert skipped.modeled_notional_usdt is None

    pin.frame = await _frame(0, (_stage2(42, "EXAMPLE_USDT", amount=1e-7),))
    rejected = await run_portfolio_cycle(_env(), deps=_deps() + (witness,))
    assert rejected.status == _REJECTED
    assert rejected.admission_action == "REJECT"
    assert rejected.order_notional_usdt is None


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
        configured_leverage=2,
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
            configured_leverage=2,
        )
    foreign = replace(plan, signal_id=signal.signal_id + 1)
    quote2 = SimpleNamespace(exact_cross_leverage_plan=foreign)
    intent = SimpleNamespace(notional_usdt=D("100"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    with pytest.raises(ValueError, match="FROZEN_PLAN_UNVERIFIED"):
        build_portfolio_post_context(
            signal=signal, snapshot=snapshot, quote=quote2, intent=intent,
            configured_leverage=2,
        )


@pytest.mark.asyncio
async def test_build_context_rejects_plan_at_other_than_configured_leverage():
    signal = candidate()
    snapshot = await clean_flat()
    quote = SimpleNamespace(exact_cross_leverage_plan=_plan(signal))   # 2x
    intent = SimpleNamespace(notional_usdt=D("100"), signal_id=signal.signal_id,
                             symbol=signal.symbol)
    for configured in (1, 3, "2"):
        with pytest.raises(ValueError, match="PLAN_LEVERAGE_NOT_CONFIGURED"):
            build_portfolio_post_context(
                signal=signal, snapshot=snapshot, quote=quote, intent=intent,
                configured_leverage=configured,
            )


# ---------------------------------------------------------------------------
# Cycle driver: fail-closed, routes injected action
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cycle_halts_before_network_when_unactivated():
    env = _env(T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED="false")
    out = await run_portfolio_cycle(env)
    assert out.status == "V40_PORTFOLIO_WORKER_DISABLED"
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
