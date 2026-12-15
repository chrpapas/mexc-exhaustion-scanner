"""Offline tests for the deterministic simulated (paper) short-position lifecycle."""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from app.t100_v40_simulated_position import (
    SimulatedPositionHalted,
    SimulatedShortPosition,
    open_simulated_short,
)


def pos(*, contracts=100, cost_bps=100.0, entry="100") -> SimulatedShortPosition:
    return SimulatedShortPosition(
        symbol="PIPPIN_USDT",
        entry_price=D(entry),
        entry_ts=0,
        contracts=contracts,
        size=D("1"),
        step=D("1"),
        minimum=D("1"),
        maximum=D("1000"),
        cost_bps=D(str(cost_bps)),
    )


def test_entry_quantization_rounds_down_to_whole_contracts():
    # 12.5 USDT notional / (contractSize 0.01 * entry 100) = 12.5 -> floor 12.
    p = open_simulated_short(
        symbol="PIPPIN_USDT", signal_id=606, entry_price=100, entry_ts=0,
        modeled_notional=12.5, contract_size=0.01, volume_step=1,
        min_volume=1, max_volume=10000,
    )
    assert p.contracts == 12
    assert p.remaining_contracts == 12
    assert not p.closed
    # A non-quantizable entry (below minimum) halts.
    with pytest.raises(SimulatedPositionHalted):
        open_simulated_short(
            symbol="PIPPIN_USDT", signal_id=606, entry_price=100, entry_ts=0,
            modeled_notional=0.5, contract_size=0.01, volume_step=1,
            min_volume=100, max_volume=10000,
        )


def test_pretrail_stop_exits_at_max_open_or_stop():
    p = pos()
    fills = p.process_bar(
        ts=1800, open_=D("100"), high=D("176"), low=D("99"), close=D("99"),
        turnover=D("10_000_000"),
    )
    assert len(fills) == 1
    assert fills[0].price == D("175")        # max(open=100, stop=175)
    assert fills[0].reason == "pretrail_stop"
    assert not fills[0].partial
    assert p.closed
    assert p.remaining_contracts == 0
    # Duplicate protection: no further exits after close.
    assert p.process_bar(
        ts=3600, open_=D("99"), high=D("99"), low=D("98"), close=D("98"),
        turnover=D("10_000_000"),
    ) == []


def test_gap_up_short_uses_open_worst_not_optimistic_trigger():
    p = pos()
    fills = p.process_bar(
        ts=1800, open_=D("180"), high=D("185"), low=D("99"), close=D("99"),
        turnover=D("10_000_000"),
    )
    assert fills[0].price == D("180")        # worse than stop 175 (gap up)
    assert fills[0].reason == "pretrail_stop"


def test_partial_fill_then_delayed_forced_exit():
    p = pos()
    # Quota = 5% * 98000 = 4900; unit_exit_notional at 175 = 175 => 28 contracts.
    fills = p.process_bar(
        ts=1800, open_=D("100"), high=D("176"), low=D("99"), close=D("99"),
        turnover=D("98000"),
    )
    assert len(fills) == 1
    assert fills[0].contracts == 28
    assert fills[0].partial is True
    assert fills[0].reason == "pretrail_stop_partial"
    assert p.remaining_contracts == 72
    assert p.pending_exit is True
    # Next bar completes the cover at open.
    fills2 = p.process_bar(
        ts=3600, open_=D("99"), high=D("99"), low=D("98"), close=D("98"),
        turnover=D("10_000_000"),
    )
    assert len(fills2) == 1
    assert fills2[0].reason == "delayed_forced_exit"
    assert fills2[0].contracts == 72
    assert not fills2[0].partial
    assert p.closed


def test_trailing_arm_then_trail_exit():
    p = pos()
    # Bar 1: favorable low arms the trail at +14% (low <= 86).
    fills = p.process_bar(
        ts=1800, open_=D("100"), high=D("100"), low=D("85"), close=D("99"),
        turnover=D("10_000_000"),
    )
    assert fills == []
    assert p.trail_armed is True
    assert p.best_profit_pct == D("15")       # (100-85)/100*100
    # Bar 2: high reaches entry*(1-(15-0.5)/100)=85.5 -> trail at 85.5.
    fills2 = p.process_bar(
        ts=3600, open_=D("85"), high=D("90"), low=D("80"), close=D("88"),
        turnover=D("10_000_000"),
    )
    assert len(fills2) == 1
    assert fills2[0].reason == "trail"
    assert fills2[0].price == D("85.5")        # max(open=85, trail=85.5)
    assert p.closed


def test_subminimum_residual_is_never_stranded():
    # minimum=10, contracts=25: a partial that would leave 5 (<10) is reduced
    # to 15 so exactly 10 remain (never a sub-minimum residual).
    p = SimulatedShortPosition(
        symbol="PIPPIN_USDT", entry_price=D("100"), entry_ts=0, contracts=25,
        size=D("1"), step=D("1"), minimum=D("10"), maximum=D("1000"),
        cost_bps=D("100"),
    )
    # Quota = 5% * 70000 = 3500 => floor(3500/175)=20 -> leaves 5 (<10) ->
    # dust guard reduces take to 15, leaving exactly 10.
    fills = p.process_bar(
        ts=1800, open_=D("100"), high=D("176"), low=D("99"), close=D("99"),
        turnover=D("70000"),
    )
    assert fills[0].contracts == 15
    assert p.remaining_contracts == 10
    assert fills[0].partial is True
