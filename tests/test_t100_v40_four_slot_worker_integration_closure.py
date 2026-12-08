"""Four-slot worker integration closure: regression tests written test-first.

I1 four-slot candidate witness for a verified FLAT account (first entry),
   followed by candidate evaluation with one, two and three occupied slots
I2 one frozen candidate selection shared by worker, supervisor and coordinator
I3 configured CROSS leverage versus frozen notional and existing risk limits
I4 native-stop preflight binding/validation and account identity evidence

Isolated, non-executing fixtures only: an in-memory MEXC venue serving signed
and public GET responses for one account state (any POST or unknown request
fails the test), account frames produced by the real snapshot coordinator,
and the existing test-only coordinator harness. No certification, permit or
production authorization evidence is created.
"""
from __future__ import annotations

import json
import time
from dataclasses import replace
from decimal import Decimal as D

import pytest

import app.t100_live_v40_entry_coordinator as coordinator
import app.t100_v40_render_four_slot_portfolio_worker as worker
from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_execution import modeled_short_loss_at_native_stop
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_exchange_leverage_plan import (
    STATUS_FEASIBLE,
    V40CrossLeverageInputs,
    assess_exact_v40_cross_leverage,
)
from app.t100_v40_live_portfolio_supervisor import V40PortfolioSupervisor
from app.t100_v40_owned_cross_candidate_witness import (
    V40OwnedCrossCandidateHalted,
    V40OwnedCrossCandidateWitness,
)
from app.t100_v40_render_four_slot_portfolio_worker import (
    run_portfolio_cycle,
    run_portfolio_monitor,
)
from tests.test_t100_live_v40_entry_coordinator import (
    _portfolio_permit_for,
    controller,
    patch_release_gates_and_mutations,
)
from tests.test_t100_live_v40_entry_coordinator import (
    caps as coordinator_caps,
)
from tests.test_t100_live_v40_entry_coordinator import (
    risk as coordinator_risk,
)
from tests.test_t100_live_v40_entry_coordinator import (
    terms as coordinator_terms,
)
from tests.test_t100_v40_live_portfolio_supervisor import Ports, active
from tests.test_t100_v40_render_four_slot_portfolio_worker import (
    _API_KEY,
    _MARKED,
    _VOLATILE,
    _capture_signal_graphs,
    _Client,
    _deps,
    _direct_frozen,
    _direct_lot,
    _env,
    _frame,
    _FramePin,
    _IsolatedWitness,
    _no_pause,
    _Pool,
    _Public,
    _stage2,
    _terms,
    candidate,
)

_PERMIT_UNAVAILABLE = (
    "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
)
_WITNESS_HALT = "V40_PORTFOLIO_WORKER_CANDIDATE_WITNESS_HALT"
_RISK_LIMIT_HALT = "V40_PORTFOLIO_WORKER_FROZEN_LOT_EXCEEDS_RISK_LIMIT_HALT"
# Operator limits consistent with the frozen strategy on a 10,000 USDT account:
# the frozen lot (<= 62.5% equity), portfolio gross (<= equity x leverage) and
# modeled SL75 loss all fit, so only the missing permit blocks an entry.
_CONSISTENT = {
    "T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE": "3",
    "T100_V40_PORTFOLIO_MAX_ORDER_USDT": "10000",
    "T100_V40_PORTFOLIO_MAX_TOTAL_USDT": "40000",
    "T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT": "10000",
}


def _consistent_env(**overrides):
    return _env(**{**_CONSISTENT, **overrides})


def worker_deps(witness):
    """Injected isolated pools/clients plus one candidate witness."""
    return _deps() + (witness,)


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def _envelope(data):
    return {"success": True, "code": 0, "data": data}


class _Venue:
    """Isolated MEXC account fixture for ONE account state.

    Serves MEXC-shaped signed and public GET responses, records each request,
    and fails on any POST or unrecognised request. It is not a venue proof.
    """

    def __init__(self, *, equity="10000", available="8000", leverage=3,
                 key_access=_API_KEY,
                 permissions="CONTRACT_ACCOUNT_READ,CONTRACT_DEAL_READ,"
                             "CONTRACT_DEAL_WRITE",
                 uid="73000001", uid_sequence=None):
        self.equity, self.available = equity, available
        self.leverage = leverage
        self.key_access, self.permissions = key_access, permissions
        self.uids = list(uid_sequence) if uid_sequence else None
        self.uid = uid
        self.requests = []
        self.posts = []

    async def private_get(self, path, params=None):
        self.requests.append(path)
        symbol = (params or {}).get("symbol")
        if path == "/api/v1/private/position/position_mode":
            return {"positionMode": 1}
        if path == "/api/v1/private/account/assets":
            return [{
                "currency": "USDT", "equity": self.equity,
                "availableBalance": self.available, "cashBalance": self.equity,
                "frozenBalance": "0", "positionMargin": "0", "unrealized": "0",
                "debtAmount": "0", "contributeMarginAmount": "0", "bonus": "0",
            }]
        if path == "/api/v1/private/position/leverage":
            return [
                {"positionType": side, "openType": 2,
                 "leverage": self.leverage, "maxLeverageView": 5}
                for side in (1, 2)
            ]
        if path == "/api/v1/private/account/risk_limit":
            return {symbol: [{
                "positionType": 2, "symbol": symbol, "level": 1,
                "maxVol": "1000000", "openType": 2,
                "leverage": self.leverage, "maxLeverage": 5,
            }]}
        raise AssertionError("isolated venue: unexpected signed GET")

    async def private_post(self, *args, **kwargs):
        self.posts.append(args)
        raise AssertionError("isolated venue: order submission is impossible")

    async def public_get(self, path, params=None, headers=None):
        self.requests.append(path.split("?")[0])
        if path.startswith("/api/v3/apiKeyInfo?"):
            assert headers == {"X-MEXC-APIKEY": _API_KEY}
            return _Resp({
                "accessKey": self.key_access, "status": "VALID",
                "remainingValidity": -999, "permissions": self.permissions,
            })
        if path.startswith("/api/v3/uid?"):
            assert headers == {"X-MEXC-APIKEY": _API_KEY}
            uid = self.uids.pop(0) if self.uids else self.uid
            return _Resp({"uid": uid})
        if path == "/api/v1/private/position/list/history_positions":
            page = dict(params)["page_num"]
            return _Resp(_envelope({
                "resultList": [], "totalCount": 0, "totalPage": 1,
                "currentPage": page, "pageSize": 100,
            }))
        if path == "/api/v1/contract/detail/country":
            return _Resp(_envelope({
                "symbol": params["symbol"], "apiAllowed": True, "state": 0,
                "quoteCoin": "USDT", "settleCoin": "USDT", "futureType": 1,
                "positionOpenType": 2, "priceUnit": "0.01", "volUnit": "1",
                "minVol": "1", "maxVol": "1000000", "contractSize": "1",
                "maxLeverage": 5, "countryConfigContractMaxLeverage": 5,
            }))
        if path.startswith("/api/v1/contract/depth/"):
            return _Resp(_envelope({
                "timestamp": int(time.time() * 1000) - 100, "version": 7,
                "bids": [["99.99", "1000000"]], "asks": [["100.01", "1000000"]],
            }))
        raise AssertionError("isolated venue: unexpected public GET")


def _install_venue(monkeypatch, venue):
    """Route ONLY the default path's network/SQL constructors to the fixture."""
    created = {"pools": [], "clients": [], "public": []}

    async def create_pool(**kwargs):
        pool = _Pool()
        pool.kwargs = kwargs
        created["pools"].append(pool)
        return pool

    class Client:
        def __init__(self, base_url, *, api_key, api_secret):
            assert base_url == "https://api.mexc.com" and api_key == _API_KEY
            created["clients"].append(self)

        async def _private_get(self, path, params=None):
            return await venue.private_get(path, params)

        async def _private_post(self, *args, **kwargs):
            return await venue.private_post(*args, **kwargs)

        async def close(self):
            return None

    class Public:
        def __init__(self, *, base_url, **kwargs):
            self.base_url = base_url
            created["public"].append(self)

        async def get(self, path, *, params=None, headers=None):
            return await venue.public_get(path, params, headers)

        async def aclose(self):
            return None

    import app.t100_v40_canary_daily_loss as daily
    real_daily = daily.observe_daily_loss

    async def observe_daily_loss(reader, *, now, pause=None):
        # The real two-pass history validation, without its 1 s pause.
        return await real_daily(reader, now=now, pause=_no_pause)

    monkeypatch.setattr("asyncpg.create_pool", create_pool)
    monkeypatch.setattr("app.mexc_trade.MexcTradeClient", Client)
    monkeypatch.setattr("httpx.AsyncClient", Public)
    monkeypatch.setattr(daily, "observe_daily_loss", observe_daily_loss)
    return created


def _owned_account_risk(monkeypatch, *, slots, equity="10000", marked="0"):
    """Same-signer 1..3-slot current risk (typed fixture); FLAT must not read it."""
    from app.t100_v40_unreleased_current_portfolio_risk import V40PortfolioCurrentRisk
    from app.t100_v40_unreleased_same_signer_risk_reader import (
        V40SameSignerCurrentRiskReader,
    )

    async def observe_current(self):
        assert slots > 0, "a FLAT account has no owned positions to risk-read"
        return V40PortfolioCurrentRisk(
            "V40_CURRENT_EXACT_FOUR_SLOT_FAIR_AND_TIER_RESEARCH_NONAUTHORIZING",
            slots=slots, observed_account_equity_usdt=D(equity),
            current_gross_fair_notional_usdt=D(marked),
            all_owned_positions_and_native_stops_verified=True,
            same_venue_inventory_in_both_readers=True,
            current_private_public_tiers_verified=True,
        )

    monkeypatch.setattr(
        V40SameSignerCurrentRiskReader, "observe_current", observe_current,
    )


def _record_witness(monkeypatch):
    """Record (not replace) the real witness's GET-derived outputs."""
    real_inspect = V40OwnedCrossCandidateWitness.inspect
    real_quote = V40OwnedCrossCandidateWitness.quote_exact_intent
    seen = {"inspect": [], "quote": []}

    async def inspect(self, signal):
        out = await real_inspect(self, signal)
        seen["inspect"].append((signal, out))
        return out

    async def quote_exact_intent(self, signal, intent, *, max_slippage_bps):
        out = await real_quote(
            self, signal, intent, max_slippage_bps=max_slippage_bps,
        )
        seen["quote"].append((signal, intent, out))
        return out

    monkeypatch.setattr(V40OwnedCrossCandidateWitness, "inspect", inspect)
    monkeypatch.setattr(
        V40OwnedCrossCandidateWitness, "quote_exact_intent", quote_exact_intent,
    )
    return seen


def _assert_coordinator_accepts(seen, *, frame, context, caps):
    """The SAME witness evidence passes the coordinator's existing gates."""
    (_signal, (risk, terms)) = seen["inspect"][-1]
    (signal, intent, (quote, depth)) = seen["quote"][-1]
    sized = coordinator.verify_fresh_exact_depth(
        signal=signal, intent=intent, risk=risk, terms=terms, caps=caps,
        quote=quote, depth=depth, now_ms=quote.observed_at_ms,
    )
    prepared = coordinator.prepare_candidate(
        signal=signal, witness=frame.snapshot, risk=risk, terms=terms,
        cost_bps=100.,
    )
    assert prepared.intent == intent
    assert sized.cross_leverage_plan is context.leverage_plan
    assert coordinator.verified_exact_portfolio_post_context(
        snapshot=frame.snapshot, selected=prepared, sized_risk=sized,
        caps=caps, context=context,
    ) is True
    return quote, sized


# ---------------------------------------------------------------------------
# I1: first entry from a verified FLAT account, then 1, 2 and 3 slots
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_i1_first_entry_from_verified_flat_account_then_one_to_three_slots(
    monkeypatch,
):
    seen = _record_witness(monkeypatch)
    graphs = _capture_signal_graphs(monkeypatch)
    pin = None
    env = _consistent_env()
    caps = worker._caps_from_env(env)
    sequence = (
        (0, candidate()),
        (1, _stage2(43, "SECOND_USDT")),
        (2, _stage2(44, "THIRD_USDT")),
        (3, _stage2(45, "FOURTH_USDT")),
    )
    for occupied, signal in sequence:
        venue = _Venue()
        _install_venue(monkeypatch, venue)
        _owned_account_risk(
            monkeypatch, slots=occupied, marked=_MARKED[occupied],
        )
        frame = await _frame(occupied, (signal,))
        if pin is None:
            pin = _FramePin(monkeypatch, frame)
        pin.frame = frame
        graphs.clear()
        seen["inspect"].clear()
        seen["quote"].clear()

        out = await run_portfolio_cycle(env)  # default witness and pools

        assert out.status == _PERMIT_UNAVAILABLE, (occupied, out)
        assert out.signal_id == out.supervisor_signal_id == signal.signal_id
        assert out.observed_slots == occupied
        direct = _direct_frozen(
            signal, equity="10000", marked=_MARKED[occupied], occupied=occupied,
        )
        lot = _direct_lot(signal, direct.modeled_notional_usdt, _terms())
        assert out.modeled_notional_usdt == direct.modeled_notional_usdt
        assert D(out.order_notional_usdt) == lot.notional_usdt
        (_s, (risk, _terms_seen)) = seen["inspect"][-1]
        (_s, _i, (quote, _depth)) = seen["quote"][-1]
        assert risk.current_owned_positions == occupied
        assert risk.portfolio_notional_usdt == D(_MARKED[occupied])
        assert quote.owned_protected_positions_bookended == occupied
        assert quote.bookended_flat_account is (occupied == 0)
        plan = quote.exact_cross_leverage_plan
        assert plan.status == STATUS_FEASIBLE
        assert plan.selected_exchange_cross_leverage == caps.leverage
        assert plan.exact_order_notional_usdt == lot.notional_usdt
        context = graphs[0]["context"]
        assert context.expected_occupied_slots == occupied
        _assert_coordinator_accepts(seen, frame=frame, context=context, caps=caps)
        assert venue.posts == []
        assert out.order_post_may_have_occurred is False
        assert out.entry_allowed is False and out.live_authorization is False
        # Signed GET /api/v3/uid matched the operator UID pin this cycle.
        assert out.account_identity_verified is True


@pytest.mark.asyncio
async def test_i1_flat_witness_requires_a_verified_flat_snapshot(monkeypatch):
    # A FLAT-looking account that the snapshot coordinator did NOT verify
    # (here an uncertified reviewed abort) is never treated as flat.
    import httpx

    from app import mexc_trade
    from app.t100_live_four_slot_snapshot_coordinator import FourSlotSnapshotResult

    venue = _Venue()
    _install_venue(monkeypatch, venue)
    _owned_account_risk(monkeypatch, slots=0)
    frame = await _frame(0, (candidate(),))
    _FramePin(monkeypatch, replace(frame, snapshot=FourSlotSnapshotResult(
        "FLAT_REVIEWED_ABORT_NOT_CERTIFIED_NO_AUTHORIZATION",
    )))
    env = _consistent_env()
    client = mexc_trade.MexcTradeClient(
        "https://api.mexc.com", api_key=_API_KEY, api_secret="s" * 16,
    )
    witness = await worker._build_witness(  # built exactly as the worker does
        env, source_pool=_Pool(), ledger_pool=_Pool(), client=client,
        probe=ReadOnlyMexcProbe(client),
        public_get=httpx.AsyncClient(base_url="https://api.mexc.com"),
        caps=worker._caps_from_env(env),
    )
    with pytest.raises(
        V40OwnedCrossCandidateHalted, match="VERIFIED_FLAT_OR_ONE_TO_THREE",
    ):
        await witness.inspect(candidate())
    # The worker never reaches an entry decision from that observation.
    out = await run_portfolio_cycle(env)
    assert out.status != _PERMIT_UNAVAILABLE
    assert venue.posts == []


# ---------------------------------------------------------------------------
# I2: worker, supervisor and coordinator agree after an ordinary rejection
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("first_kind", ["vol30_skip", "admission_reject"])
@pytest.mark.asyncio
async def test_i2_after_ordinary_rejection_worker_and_supervisor_pin_same_next(
    monkeypatch, capsys, first_kind,
):
    first = (
        _stage2(42, "FIRST_USDT", closes=_VOLATILE)
        if first_kind == "vol30_skip"
        else _stage2(42, "FIRST_USDT", amount=1e-7)
    )
    second, third = _stage2(43, "SECOND_USDT"), _stage2(44, "THIRD_USDT")
    frame = await _frame(0, (first, second, third))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="0", available="10000",
        operator_max_leverage=3,
    )

    async def cycle(env, **monitor_state):
        # The monitor's rejection memory is forwarded unchanged.
        return await run_portfolio_cycle(
            env, deps=worker_deps(witness), **monitor_state,
        )

    code = await run_portfolio_monitor(
        _consistent_env(), max_cycles=2, cycle=cycle, pause=_no_pause,
    )
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    expected_first = (
        "V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP" if first_kind == "vol30_skip"
        else "V40_PORTFOLIO_WORKER_FROZEN_ADMISSION_REJECTED"
    )
    assert [x["status"] for x in lines] == [expected_first, _PERMIT_UNAVAILABLE]
    assert lines[0]["signal_id"] == 42
    assert lines[1]["signal_id"] == 43
    assert lines[1]["supervisor_signal_id"] == 43
    assert code == 0


def _frozen_rejection(signal, action):
    reason = "vol_ge_30" if action == "SKIP" else coordinator.FROZEN_ADMISSION_REJECT
    return coordinator.frozen_rejection_for(signal, action=action, reason=reason)


@pytest.mark.asyncio
async def test_i2_supervisor_and_coordinator_select_the_worker_candidate(
    monkeypatch,
):
    first = _stage2(42, "FIRST_USDT", amount=1e-7)          # frozen REJECT
    second, third = _stage2(43, "SECOND_USDT"), _stage2(44, "THIRD_USDT")
    frame = await _frame(0, (first, second, third))
    records = frozenset({_frozen_rejection(first, "REJECT")})

    # Worker selection.
    assert worker._frozen_first_candidate(frame, records) is second
    # Supervisor selection (permit absent: the typed gate still blocks).
    supervisor = V40PortfolioSupervisor(
        Ports(frame), caps=worker._caps_from_env(_consistent_env()),
        parity_report={}, holder_id="v40-agreement-test",
    )
    report = await supervisor.run_one(permit=None, frozen_rejections=records)
    assert report.status == "V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
    assert report.signal_id == second.signal_id
    # Coordinator's pinned selector over its own tape.
    tape = frame.source
    chosen = coordinator.select_frozen_portfolio_pinned_candidate(
        tape, frame.snapshot, signal_id=43, symbol="SECOND_USDT",
        tier=second.tier, frozen_rejections=records,
    )
    assert chosen is second
    for other in (first, third):
        with pytest.raises(coordinator.V40CoordinatorHalted):
            coordinator.select_frozen_portfolio_pinned_candidate(
                tape, frame.snapshot, signal_id=other.signal_id,
                symbol=other.symbol, tier=other.tier, frozen_rejections=records,
            )
    # Without the record the existing first-unheld protection is unchanged.
    with pytest.raises(coordinator.V40CoordinatorHalted, match="NOT_FIRST_UNHELD"):
        coordinator.select_frozen_portfolio_pinned_candidate(
            tape, frame.snapshot, signal_id=43, symbol="SECOND_USDT",
            tier=second.tier,
        )


class _AnyRisk:
    """Coordinator-harness witness for any Stage2 (records each inspection)."""

    def __init__(self, log):
        self.log = log

    async def inspect(self, signal):
        self.log.append(f"risk:{signal.signal_id}")
        return coordinator_risk(), coordinator_terms()


def _coordinator_run(monkeypatch, log, events, records, pinned):
    patch_release_gates_and_mutations(monkeypatch, log)  # test-only harness
    ctrl = controller(log, events=list(events))
    ctrl.witness = _AnyRisk(log)
    import asyncio
    return asyncio.run(ctrl.run_one(
        permit=_portfolio_permit_for(pinned), caps=coordinator_caps(),
        parity_report={}, holder_id="frozen-agreement-test",
        monitored_signal_id=pinned.signal_id, monitored_symbol=pinned.symbol,
        monitored_tier=pinned.tier, frozen_rejections=records,
    ))


def test_i2_coordinator_reverifies_rejection_then_takes_next_candidate(monkeypatch):
    first = _stage2(42, "FIRST_USDT", amount=1e-7)          # still REJECT now
    second = _stage2(43, "SECOND_USDT")
    log = []
    result = _coordinator_run(
        monkeypatch, log, (first, second),
        frozenset({_frozen_rejection(first, "REJECT")}), second,
    )
    # Selected and prepared the second candidate; it stops only at the
    # missing real per-signal order context (no stage, claim or POST).
    assert result.signal_id == second.signal_id
    assert result.status == "V40_PORTFOLIO_CONTEXT_MARGIN_MISMATCH_BEFORE_STAGE"
    assert log.index("risk:42") < log.index("risk:43")
    assert "reserve" not in log and "dispatch" not in log


def test_i2_coordinator_never_skips_an_admissible_earlier_candidate(monkeypatch):
    first = _stage2(42, "FIRST_USDT")                       # admissible NOW
    second = _stage2(43, "SECOND_USDT")
    log = []
    result = _coordinator_run(
        monkeypatch, log, (first, second),
        frozenset({_frozen_rejection(first, "REJECT")}), second,
    )
    assert result.status == "V40_PORTFOLIO_FROZEN_REJECTION_NOT_REPRODUCED"
    assert result.signal_id == first.signal_id
    assert "risk:43" not in log
    assert "reserve" not in log and "dispatch" not in log


@pytest.mark.parametrize("fault", ["skip_without_vol30", "identity_drift"])
def test_i2_invalid_rejection_evidence_fails_closed(monkeypatch, fault):
    first, second = _stage2(42, "FIRST_USDT"), _stage2(43, "SECOND_USDT")
    # Typed records the issuing helper itself refuses to create.
    if fault == "skip_without_vol30":                       # pre24 is 0 < 30
        record = coordinator.V40FrozenRejection(
            signal_id=42, symbol="FIRST_USDT",
            admission_open_ts=first.admission_open_ts,
            pre24_vol_pct=first.pre24_vol_pct, action="SKIP", reason="vol_ge_30",
        )
        with pytest.raises(coordinator.V40CoordinatorHalted):
            _frozen_rejection(first, "SKIP")
    else:
        record = replace(_frozen_rejection(first, "REJECT"), symbol="OTHER_USDT")
    log = []
    with pytest.raises(coordinator.V40CoordinatorHalted, match="FROZEN_REJECTION"):
        _coordinator_run(
            monkeypatch, log, (first, second), frozenset({record}), second,
        )
    assert "reserve" not in log and "dispatch" not in log


@pytest.mark.asyncio
async def test_i2_worker_refuses_invalid_or_untyped_rejection_evidence(monkeypatch):
    first, second = _stage2(42, "FIRST_USDT"), _stage2(43, "SECOND_USDT")
    frame = await _frame(0, (first, second))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="0", available="10000",
        operator_max_leverage=3,
    )
    drifted = replace(_frozen_rejection(first, "REJECT"), symbol="OTHER_USDT")
    for evidence in (
        frozenset({drifted}),                       # contradicts the tape row
        frozenset({42}),                            # bare signal id
        {_frozen_rejection(first, "REJECT")},       # mutable container
    ):
        out = await run_portfolio_cycle(
            _consistent_env(), deps=worker_deps(witness),
            frozen_rejections=evidence,
        )
        assert out.status == (
            "V40_PORTFOLIO_WORKER_FROZEN_REJECTION_EVIDENCE_INVALID_HALT"
        ), out
        assert out.status not in worker._REPEAT_STATUSES
        assert out.order_post_may_have_occurred is False
    assert witness.calls == []


@pytest.mark.asyncio
async def test_i2_supervisor_reports_all_frozen_rejected_and_bad_evidence():
    first = _stage2(42, "FIRST_USDT", closes=_VOLATILE)
    frame = await _frame(1, (first,))
    supervisor = V40PortfolioSupervisor(
        Ports(frame), caps=worker._caps_from_env(_consistent_env()),
        parity_report={}, holder_id="v40-agreement-test",
    )
    done = await supervisor.run_one(
        permit=None, frozen_rejections=frozenset({_frozen_rejection(first, "SKIP")}),
    )
    assert done.status == "V40_SUPERVISOR_ALL_STAGE2_FROZEN_REJECTED"
    assert done.must_reconcile_before_next_cycle is False
    bad = await supervisor.run_one(
        permit=None, frozen_rejections=frozenset({
            replace(_frozen_rejection(first, "SKIP"), pre24_vol_pct=1.0),
        }),
    )
    assert bad.status == "V40_SUPERVISOR_FROZEN_REJECTION_EVIDENCE_INVALID"
    default = await supervisor.run_one(permit=None)
    assert default.status == "V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
    assert default.signal_id == first.signal_id


# ---------------------------------------------------------------------------
# I3: configured CROSS leverage, frozen notional and existing risk limits
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_i3_plan_uses_the_configured_leverage_not_the_minimum_feasible(
    monkeypatch,
):
    # 1x is nominally feasible (ample margin), but permit issuance, dispatch,
    # coordinator and transport all require the configured 2x.
    env = _consistent_env(T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE="2")
    caps = worker._caps_from_env(env)
    venue = _Venue(available="9000", leverage=2)
    _install_venue(monkeypatch, venue)
    _owned_account_risk(monkeypatch, slots=1, marked=_MARKED[1])
    frame = await _frame(1, (candidate(),))
    _FramePin(monkeypatch, frame)
    seen = _record_witness(monkeypatch)
    graphs = _capture_signal_graphs(monkeypatch)

    out = await run_portfolio_cycle(env)

    assert graphs, out
    plan = graphs[0]["context"].leverage_plan
    assert plan.selected_exchange_cross_leverage == caps.leverage == 2
    assert plan.required_initial_margin_usdt == plan.exact_order_notional_usdt / 2
    assert plan.exact_order_notional_usdt == D(out.order_notional_usdt)
    _assert_coordinator_accepts(
        seen, frame=frame, context=graphs[0]["context"], caps=caps,
    )
    assert out.status == _PERMIT_UNAVAILABLE


def _plan_inputs(**overrides):
    values = dict(
        signal_id=42, symbol="EXAMPLE_USDT",
        frozen_lot_notional_usdt=D("5000"),
        executable_intent_notional_usdt=D("5000"),
        current_gross_notional_usdt=D("2000"),
        account_equity_usdt=D("10000"),
        signed_available_initial_margin_usdt=D("9000"),
        independent_fee_reserve_usdt=D("100"),
        required_remaining_margin_headroom_usdt=D("500"),
        observed_contract_max_cross_leverage=5,
        observed_account_max_cross_leverage=5,
        operator_max_cross_leverage=5,
        account_cross_mode_verified=True,
        account_identity_bookended_verified=True,
        available_margin_private_signed_get_verified=True,
        per_contract_and_private_leverage_tiers_verified=True,
        frozen_strategy_lot_and_signal_verified=True,
    )
    values.update(overrides)
    return V40CrossLeverageInputs(**values)


@pytest.mark.parametrize("required", [0, 126, "2", 2.0, True])
def test_i3_required_leverage_must_be_a_valid_integer(required):
    from app.t100_v40_exchange_leverage_plan import V40LeveragePlanHalted

    with pytest.raises(V40LeveragePlanHalted, match="SOURCE_OR_LIMITS_INVALID"):
        assess_exact_v40_cross_leverage(
            _plan_inputs(required_exchange_cross_leverage=required),
        )


def test_i3_required_leverage_above_the_ceiling_is_never_substituted():
    plan = assess_exact_v40_cross_leverage(_plan_inputs(
        required_exchange_cross_leverage=4, operator_max_cross_leverage=3,
    ))
    assert plan.status != STATUS_FEASIBLE
    assert plan.selected_exchange_cross_leverage is None
    assert plan.exact_order_notional_usdt == D("5000")


@pytest.mark.parametrize("required,available,expected", [
    (2, "9000", 2),      # 1x also fits, but the configured 2x is planned
    (3, "9000", 3),
    (2, "2000", None),   # 2500 margin + reserve exceed 2000: infeasible at 2x
    (3, "2300", 3),      # feasible only from 3x: planned at the configured 3x
])
def test_i3_required_leverage_plan_keeps_frozen_notional(required, available, expected):
    plan = assess_exact_v40_cross_leverage(_plan_inputs(
        required_exchange_cross_leverage=required,
        signed_available_initial_margin_usdt=D(available),
    ))
    assert plan.exact_order_notional_usdt == D("5000")
    assert plan.frozen_strategy_notional_unchanged is True
    assert plan.selected_exchange_cross_leverage == expected
    if expected is None:
        assert plan.status != STATUS_FEASIBLE
    else:
        assert plan.status == STATUS_FEASIBLE
        assert plan.required_initial_margin_usdt == D("5000") / D(expected)
        assert (
            plan.remaining_margin_after_order_and_fees_usdt
            == D(available) - D("5000") / D(expected) - D("100")
        )


@pytest.mark.asyncio
async def test_i3_account_leverage_other_than_configured_fails_closed(monkeypatch):
    venue = _Venue(leverage=5)          # account configured 5x, operator 3x
    _install_venue(monkeypatch, venue)
    _owned_account_risk(monkeypatch, slots=1, marked=_MARKED[1])
    _FramePin(monkeypatch, await _frame(1, (candidate(),)))
    graphs = _capture_signal_graphs(monkeypatch)
    out = await run_portfolio_cycle(_consistent_env())
    assert out.status == _WITNESS_HALT
    assert out.precheck_failure_code == (
        "V40_OWNED_CROSS_ACCOUNT_LEVERAGE_NOT_CONFIGURED_LEVERAGE"
    )
    assert out.order_post_may_have_occurred is False
    assert graphs == [] and venue.posts == []


@pytest.mark.asyncio
async def test_i3_infeasible_margin_at_configured_leverage_never_resizes(monkeypatch):
    # 5000 frozen lot at 3x needs 1666.67 + 100 reserve + 500 headroom.
    venue = _Venue(available="2000")
    _install_venue(monkeypatch, venue)
    _owned_account_risk(monkeypatch, slots=1, marked=_MARKED[1])
    _FramePin(monkeypatch, await _frame(1, (candidate(),)))
    graphs = _capture_signal_graphs(monkeypatch)
    out = await run_portfolio_cycle(_consistent_env())
    assert out.status == _WITNESS_HALT
    assert out.precheck_failure_code == (
        "V40_OWNED_CROSS_EXACT_FROZEN_LOT_NO_NOMINAL_MARGIN_PLAN"
    )
    # The decision output still states the unchanged frozen lot.
    assert D(out.order_notional_usdt) == D("5000")
    assert graphs == [] and venue.posts == []


@pytest.mark.parametrize("limit,override", [
    ("MAX_ORDER", {"T100_V40_PORTFOLIO_MAX_ORDER_USDT": "4999"}),
    ("MAX_PORTFOLIO", {"T100_V40_PORTFOLIO_MAX_TOTAL_USDT": "6999"}),
    ("LEVERAGE_CAPACITY", {
        "T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE": "1",
    }),
    ("DAILY_LOSS", {"T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT": "3000"}),
])
@pytest.mark.asyncio
async def test_i3_existing_risk_limits_bind_the_frozen_lot(monkeypatch, limit, override):
    env = _consistent_env(**override)
    caps = worker._caps_from_env(env)
    frame = await _frame(1, (candidate(),))
    _FramePin(monkeypatch, frame)
    marked = "9000" if limit == "LEVERAGE_CAPACITY" else _MARKED[1]
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked=marked, available="9000",
        operator_max_leverage=caps.leverage,
    )
    graphs = _capture_signal_graphs(monkeypatch)
    out = await run_portfolio_cycle(env, deps=worker_deps(witness))
    assert out.status == _RISK_LIMIT_HALT, out
    assert out.precheck_failure_code == f"V40_FROZEN_LOT_EXCEEDS_{limit}"
    assert D(out.order_notional_usdt) > 0          # the lot is never resized
    assert graphs == []
    assert out.order_post_may_have_occurred is False


def test_i3_daily_loss_limit_uses_the_existing_sl75_model():
    from app.t100_live_execution import EntryIntent
    lot = EntryIntent.build(
        signal_id=42, symbol="EXAMPLE_USDT", reference_price=D("100"),
        notional_usdt=D("5000"), contract_size=D("1"), volume_step=D("1"),
        min_volume=D("1"), max_volume=D("1000000"), price_tick=D(".01"),
    )
    loss = modeled_short_loss_at_native_stop(lot, max_adverse_slippage_bps=D("100"))
    assert D("3000") < loss < D("10000")


# ---------------------------------------------------------------------------
# I4: native-stop preflight dependency and account identity evidence
# ---------------------------------------------------------------------------
class _AsyncContext:
    def __init__(self, value=None):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *exc):
        return False


class _ReadOnlyLedgerPool(_Pool):
    """Isolated SELECT-only ledger session for the protected-signal lookup."""

    def __init__(self, *, role=TARGET_ROLE, rows=({"signal_id": 42},)):
        super().__init__()
        self.role, self.rows = role, rows
        self.statements = []

    def acquire(self):
        pool = self

        class Connection:
            def transaction(self, **kwargs):
                assert kwargs == {"isolation": "repeatable_read", "readonly": True}
                return _AsyncContext()

            async def fetchval(self, sql):
                pool.statements.append(sql)
                if "current_user" in sql:
                    return pool.role
                if "current_database" in sql:
                    return EXPECTED_DATABASE
                if "transaction_read_only" in sql:
                    return "on"
                raise AssertionError("unexpected SQL")

            async def fetch(self, sql, *args):
                pool.statements.append(sql)
                assert sql.lstrip().upper().startswith("SELECT")
                return [dict(r) for r in pool.rows]

        return _AsyncContext(Connection())


async def _signal_graph(monkeypatch, *, public, ledger_pool):
    """Assemble the worker's real signal graph (flat admit, isolated witness)."""
    frame = await _frame(0, (candidate(),))
    _FramePin(monkeypatch, frame)
    witness = _IsolatedWitness(
        frame.snapshot, equity="10000", marked="0", available="10000",
        operator_max_leverage=3,
    )
    graphs = _capture_signal_graphs(monkeypatch)
    client = _Client()
    deps = (
        _Pool(), ledger_pool, _Pool(), client, ReadOnlyMexcProbe(client), public,
        witness,
    )
    out = await run_portfolio_cycle(_consistent_env(), deps=deps)
    assert out.status == _PERMIT_UNAVAILABLE, out
    return graphs[0], deps


@pytest.mark.asyncio
async def test_i4_signal_graph_stop_preflight_is_bound_to_the_cycle_account(
    monkeypatch,
):
    from app.t100_v40_real_current_stop_preflight import V40RealCurrentStopPreflight
    from tests.test_t100_v40_real_current_stop_preflight import Public

    captured, deps = await _signal_graph(
        monkeypatch, public=Public(), ledger_pool=_ReadOnlyLedgerPool(),
    )
    graph, preflight = captured["graph"], captured["graph"].stop.preflight
    assert type(preflight) is V40RealCurrentStopPreflight
    assert preflight.ledger is graph.ledger and preflight.ledger.pool is deps[1]
    assert preflight.venue is graph.venue and preflight.venue.probe is deps[4]
    assert preflight.snapshots is graph.snapshots
    assert preflight.public_get is deps[5]
    assert preflight.owned_bars.scanner_pool is deps[0]


def _stop_preflight(*, scanner_pool, ledger_pool, probe, completeness_probe,
                    public_get):
    """A typed, internally consistent real preflight over the given readers."""
    from app.t100_live_four_slot_ledger_reader import PostgresFourSlotLedgerReader
    from app.t100_live_four_slot_mexc_readonly import (
        FourSlotMexcCompleteness,
        FourSlotMexcReadVenue,
    )
    from app.t100_live_four_slot_snapshot_coordinator import (
        FourSlotSnapshotCoordinator,
    )
    from app.t100_v40_owned_completed_bar_reader import PostgresV40OwnedBarReader
    from app.t100_v40_real_current_stop_preflight import V40RealCurrentStopPreflight

    ledger = PostgresFourSlotLedgerReader(ledger_pool)
    venue = FourSlotMexcReadVenue(probe)
    completeness = FourSlotMexcCompleteness(completeness_probe, venue)
    return V40RealCurrentStopPreflight(
        ledger=ledger,
        snapshots=FourSlotSnapshotCoordinator(
            ledger=ledger, venue=venue, completeness=completeness,
        ),
        venue=venue, completeness=completeness,
        owned_bars=PostgresV40OwnedBarReader(
            scanner_pool=scanner_pool, runtime_pool=ledger_pool,
            public_get=public_get,
        ),
        public_get=public_get, now_ms=lambda: 1,
    )


@pytest.mark.parametrize("foreign", [
    None, "ledger_pool", "probe", "completeness_probe", "public_get",
    "scanner_pool",
])
def test_i4_factory_binds_an_injected_stop_preflight_to_the_graph_account(foreign):
    from app.t100_v40_concrete_portfolio_factory import (
        V40ConcreteAssemblyHalted,
        assemble_concrete_v40_signal_graph,
    )
    from tests.test_t100_v40_concrete_portfolio_factory import fixture

    args = fixture(occupied=0)
    readers = {
        "scanner_pool": args["source_pool"], "ledger_pool": args["ledger_pool"],
        "probe": args["probe"], "completeness_probe": args["probe"],
        "public_get": args["public_get"],
    }
    if foreign is not None:
        # Exactly one reader belongs to another account / connection.
        other_probe = ReadOnlyMexcProbe(_Client())
        readers[foreign] = {
            "scanner_pool": _Pool(), "ledger_pool": _Pool(),
            "probe": other_probe, "completeness_probe": other_probe,
            "public_get": _Public(),
        }[foreign]
    preflight = _stop_preflight(**readers)
    supplied = {**args, "current_stop_preflight": preflight}
    if foreign is None:
        graph = assemble_concrete_v40_signal_graph(**supplied)
        assert graph.stop.preflight is preflight
    else:
        with pytest.raises(V40ConcreteAssemblyHalted):
            assemble_concrete_v40_signal_graph(**supplied)


@pytest.mark.parametrize("fault", [
    None, "sql_role", "two_protected_rows", "stale_ticker", "stop_bookend_drift",
])
@pytest.mark.asyncio
async def test_i4_bound_stop_preflight_validation_with_isolated_fixtures(
    monkeypatch, fault,
):
    from app.t100_v40_portfolio_stop_supervisor_port import (
        V40FourSlotStopPortHalted,
        V40LiveStopReadback,
    )
    from app.t100_v40_real_current_stop_preflight import V40RealStopPreflightHalted
    from tests import test_t100_v40_real_current_stop_preflight as stop_fixture

    data = stop_fixture.make()
    ledger_pool = _ReadOnlyLedgerPool(
        role="wrong_role" if fault == "sql_role" else TARGET_ROLE,
        rows=(
            ({"signal_id": 42}, {"signal_id": 43})
            if fault == "two_protected_rows" else ({"signal_id": 42},)
        ),
    )
    captured, _deps = await _signal_graph(
        monkeypatch, public=data.public, ledger_pool=ledger_pool,
    )
    preflight = captured["graph"].stop.preflight
    # Same fixture data as the stand-alone preflight tests, attached to the
    # instance the worker's signal graph actually built.
    preflight.snapshots.inspect = data.port.snapshots.inspect
    preflight.ledger.read_snapshot = data.port.ledger.read_snapshot
    preflight.venue.open_positions = data.port.venue.open_positions
    preflight.venue.open_stop_orders = data.port.venue.open_stop_orders
    preflight.completeness.inspect = data.port.completeness.inspect
    preflight.owned_bars.observe = data.port.owned_bars.observe
    clock = [stop_fixture.NOW_MS - x for x in (1900, 1500, 1000, 400, 0)]
    if fault == "stale_ticker":
        clock = [stop_fixture.NOW_MS + 9000 - x for x in (1900, 1500, 1000, 400, 0)]
    monkeypatch.setattr(worker, "_now_ms", lambda: clock.pop(0) if clock else 0)
    if fault == "stop_bookend_drift":
        data.stops[0]["stopLossPrice"] = "123"

    if fault is None:
        readback = await preflight.observe(stop_fixture.PID)
        assert type(readback) is V40LiveStopReadback
        assert readback.target_signal_id == 42
        assert readback.preflight.live_stop_mutation_allowed is False
        assert readback.preflight.live_authorization is False
        assert ledger_pool.statements[:3] == [
            "SELECT current_user", "SELECT current_database()",
            "SELECT current_setting('transaction_read_only')",
        ]
    else:
        with pytest.raises(V40RealStopPreflightHalted):
            await preflight.observe(stop_fixture.PID)
    # Certification is never fabricated: the bound stop port refuses first.
    due = active(2, low="86", with_candidate=False).completed_exit
    with pytest.raises(V40FourSlotStopPortHalted, match="CONTRACT_UNCERTIFIED"):
        await captured["graph"].stop.tighten_one_stop(due, permit=object())


@pytest.mark.parametrize("evidence", ["foreign_access_key", "no_order_write_scope"])
@pytest.mark.asyncio
async def test_i4_api_key_identity_evidence_failure_halts_precisely(
    monkeypatch, evidence,
):
    venue = (
        _Venue(key_access="z" * 12) if evidence == "foreign_access_key"
        else _Venue(permissions="CONTRACT_ACCOUNT_READ,CONTRACT_DEAL_READ")
    )
    _install_venue(monkeypatch, venue)
    _owned_account_risk(monkeypatch, slots=1, marked=_MARKED[1])
    _FramePin(monkeypatch, await _frame(1, (candidate(),)))
    graphs = _capture_signal_graphs(monkeypatch)
    out = await run_portfolio_cycle(_consistent_env())
    assert out.status == _WITNESS_HALT, out
    assert out.precheck_failure_code == (
        "V40_OWNED_CROSS_API_KEY_OR_DAILY_PNL_NOT_VERIFIED"
    )
    # A GET-only evidence failure cannot have posted an order.
    assert out.order_post_may_have_occurred is False
    assert out.credential_scope_consistent is True
    assert out.account_identity_verified is False
    assert graphs == [] and venue.posts == []


@pytest.mark.asyncio
async def test_i4_account_identity_comes_only_from_the_signed_uid_binding(
    monkeypatch,
):
    venue = _Venue()
    _install_venue(monkeypatch, venue)
    _owned_account_risk(monkeypatch, slots=0)
    _FramePin(monkeypatch, await _frame(0, (candidate(),)))
    out = await run_portfolio_cycle(_consistent_env())
    # Scope pin == sha256(key) and key-info accessKey == key prove credential
    # consistency; the signed /api/v3/uid matching the operator pin binds the
    # key to the pinned account. Enrolling the right UID is an operator step.
    assert "/api/v3/apiKeyInfo" in venue.requests
    assert "/api/v3/uid" in venue.requests
    assert out.credential_scope_consistent is True
    assert out.account_identity_verified is True
    assert "VENUE_ACCOUNT_IDENTITY_EVIDENCE" not in worker.UNRESOLVED_DEPENDENCIES
    assert "NATIVE_STOP_AMENDMENT_CERTIFICATION" in worker.UNRESOLVED_DEPENDENCIES
