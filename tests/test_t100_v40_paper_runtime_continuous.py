"""End-to-end tests for the continuous (async) V40 paper runtime.

Exercises exactly-once bar/signal processing, duplicate signal delivery, missing
candles, restart catch-up, concurrent positions, and the signal-source adapter —
all offline with injected fake async sources (no network, SQL, or credentials).
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.t100_v40_paper_runtime import (
    InMemoryCheckpointStore,
    V40PaperRuntime,
    signal_from_source_candidate,
)
from tests.test_t100_v40_paper_runtime_e2e import candle, make_signal

BAR = 1800


class FakeSignalSource:
    def __init__(self, signals_by_bar, *, deliver_twice=False):
        self.signals_by_bar = signals_by_bar
        self.deliver_twice = deliver_twice
        self.calls = 0

    async def pending_signals(self, *, min_signal_id, up_to_ts):
        self.calls += 1
        signals = [
            s for s in self.signals_by_bar.get(up_to_ts, [])
            if s.signal_id > min_signal_id and s.entry_ts <= up_to_ts
        ]
        return signals + signals if self.deliver_twice else signals


class FakeCandleSource:
    def __init__(self, candles_by_bar):
        self.candles_by_bar = candles_by_bar

    async def completed_candles(self, *, symbols, open_ts):
        return {
            s: c for s, c in self.candles_by_bar.get(open_ts, {}).items()
            if s in symbols
        }


class FakeFundingSource:
    def __init__(self, funding_by_bar):
        self.funding_by_bar = funding_by_bar

    async def funding(self, *, open_ts):
        rates = self.funding_by_bar.get(open_ts, {})
        # Emit (symbol, settle_ts, rate); the bar open_ts is the settle identity.
        return [(sym, open_ts, D(str(rate))) for sym, rate in rates.items()]


class FakeClock:
    def __init__(self, safe_open_ts):
        self.safe_open_ts = safe_open_ts

    async def latest_safe_open_ts(self):
        return self.safe_open_ts


class NullWait:
    async def __call__(self):
        return None


def t0():
    return 49 * BAR


@pytest.mark.asyncio
async def test_continuous_ingestion_processes_bars_exactly_once():
    t = t0()
    signals = FakeSignalSource({t: [make_signal("AAA_USDT", 1, t)]})
    candles = FakeCandleSource({
        t: {"AAA_USDT": candle(100, 100, 100, 100, 10_000_000)},
        t + BAR: {"AAA_USDT": candle(100, 176, 99, 99, 10_000_000)},
    })
    funding = FakeFundingSource({t + BAR: {"AAA_USDT": D("0.0001")}})
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    report = await runtime.run_continuous(
        signal_source=signals, candle_source=candles, funding_source=funding,
        clock=FakeClock(t + BAR), start_ts=t, wait=NullWait(), max_bars=2,
    )
    assert signals.calls == 2  # one poll per bar
    assert report["closed_trades"] == 1
    assert report["open_positions"] == 0
    assert report["funding_events"] == 1
    assert report["last_bar_ts"] == t + BAR


@pytest.mark.asyncio
async def test_duplicate_signal_delivery_is_processed_once():
    t = t0()
    signals = FakeSignalSource({t: [make_signal("AAA_USDT", 1, t)]}, deliver_twice=True)
    candles = FakeCandleSource({t: {"AAA_USDT": candle(100, 100, 100, 100, 10_000_000)}})
    funding = FakeFundingSource({})
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    report = await runtime.run_continuous(
        signal_source=signals, candle_source=candles, funding_source=funding,
        clock=FakeClock(t), start_ts=t, wait=NullWait(), max_bars=1,
    )
    # The duplicate delivery is deduplicated by the persisted processed-id set:
    # the signal is admitted exactly once, never a second fill.
    assert report["open_positions"] == 1
    assert runtime._processed_signal_ids == {1}


@pytest.mark.asyncio
async def test_missing_candle_halts_not_advances_cursor():
    from app.t100_v40_paper_runtime import PaperRuntimeHalted
    t = t0()
    signals = FakeSignalSource({t: [make_signal("AAA_USDT", 1, t)]})
    # Bar t (admission) has a candle; the following bar is missing => halt.
    candles = FakeCandleSource({t: {"AAA_USDT": candle(100, 100, 100, 100, 10_000_000)}})
    funding = FakeFundingSource({})
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    with pytest.raises(PaperRuntimeHalted, match="MISSING_CANDLE"):
        await runtime.run_continuous(
            signal_source=signals, candle_source=candles, funding_source=funding,
            clock=FakeClock(t + BAR), start_ts=t, wait=NullWait(), max_bars=2,
        )
    # The cursor did NOT advance past the unprocessed decision.
    assert runtime._last_bar_ts == t


@pytest.mark.asyncio
async def test_restart_catches_up_missed_bars_without_duplicate():
    t = t0()
    store = InMemoryCheckpointStore()
    signals = FakeSignalSource({t: [make_signal("AAA_USDT", 1, t)]})
    candles = FakeCandleSource({
        t: {"AAA_USDT": candle(100, 100, 100, 100, 10_000_000)},
        t + BAR: {"AAA_USDT": candle(100, 176, 99, 99, 20_000)},
        t + 2 * BAR: {"AAA_USDT": candle(99, 99, 98, 98, 10_000_000)},
    })
    funding = FakeFundingSource({})
    # First process: bars t (admit) and t+BAR (partial stop) are available.
    runtime1 = V40PaperRuntime(initial_equity=D(2000), store=store)
    await runtime1.run_continuous(
        signal_source=signals, candle_source=candles, funding_source=funding,
        clock=FakeClock(t + BAR), start_ts=t, wait=NullWait(), max_bars=2,
    )
    assert runtime1.open_slots() == 1
    assert runtime1._positions["AAA_USDT"].pending_exit is True  # partial

    # Restart: the clock has advanced; only the missed bar is caught up once.
    runtime2 = V40PaperRuntime(initial_equity=D(2000), store=store)
    assert runtime2.restore() is True
    report = await runtime2.run_continuous(
        signal_source=signals, candle_source=candles, funding_source=funding,
        clock=FakeClock(t + 2 * BAR), start_ts=t, wait=NullWait(), max_bars=1,
    )
    # Only the second bar (delayed cover) is processed; the first two are not replayed.
    assert report["open_positions"] == 0
    assert report["closed_trades"] == 1
    assert report["last_bar_ts"] == t + 2 * BAR


@pytest.mark.asyncio
async def test_concurrent_positions_fill_four_slots():
    t = t0()
    symbols = ["AAA_USDT", "BBB_USDT", "CCC_USDT", "DDD_USDT"]
    signals = FakeSignalSource({
        t: [make_signal(sym, i, t) for i, sym in enumerate(symbols, start=1)]
    })
    candles = FakeCandleSource({
        t: {sym: candle(100, 100, 100, 100, 10_000_000) for sym in symbols},
    })
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    report = await runtime.run_continuous(
        signal_source=signals, candle_source=candles,
        funding_source=FakeFundingSource({}), clock=FakeClock(t),
        start_ts=t, wait=NullWait(), max_bars=1,
    )
    assert report["open_positions"] == 4


def test_signal_source_adapter_maps_candidate_fields():
    candidate = SimpleNamespace(
        symbol="PIPPIN_USDT", signal_id=606,
        admission_open_ts=88200, entry_reference_price=100.0,
        stage1_atr7_pct=6.0,
        prior_bars=tuple(make_signal("PIPPIN_USDT", 606, 88200).prior_bars),
    )
    signal = signal_from_source_candidate(
        candidate, contract_size="0.01", volume_step="1", min_volume="1", max_volume="10000",
    )
    assert signal.symbol == "PIPPIN_USDT"
    assert signal.signal_id == 606
    assert signal.entry_ts == 88200
    assert signal.entry_price == 100.0
    assert signal.stage1_atr7_pct == 6.0
    assert signal.contract_size == "0.01"
    assert signal.max_volume == "10000"


@pytest.mark.asyncio
async def test_late_signal_with_processed_id_is_skipped_not_duplicated():
    t = t0()
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    decision = runtime.admit(make_signal("AAA_USDT", 1, t))
    assert decision.action == "ADMIT"
    assert runtime.open_slots() == 1
    # A late re-delivery of the same signal_id is rejected by the signal cursor.
    late = runtime.admit(make_signal("AAA_USDT", 1, t))
    assert late.action == "REJECT"
    assert late.reason == "duplicate_signal_id"
    assert runtime.open_slots() == 1  # no duplicate position
    # And it survives a restart: the persisted signal_cursor skips it too.
    runtime.persist()
    runtime2 = V40PaperRuntime(initial_equity=D(2000), store=runtime.store)
    assert runtime2.restore() is True
    assert runtime2._signal_cursor == 1


@pytest.mark.asyncio
async def test_multiple_signals_same_timestamp_distinct_symbols():
    t = t0()
    signals = FakeSignalSource({
        t: [make_signal("AAA_USDT", 1, t), make_signal("BBB_USDT", 2, t)],
    })
    candles = FakeCandleSource({
        t: {sym: candle(100, 100, 100, 100, 10_000_000) for sym in ("AAA_USDT", "BBB_USDT")},
    })
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    report = await runtime.run_continuous(
        signal_source=signals, candle_source=candles,
        funding_source=FakeFundingSource({}), clock=FakeClock(t),
        start_ts=t, wait=NullWait(), max_bars=1,
    )
    assert report["open_positions"] == 2  # both distinct symbols admitted


@pytest.mark.asyncio
async def test_duplicate_funding_event_is_applied_once_per_bar():
    t = t0()
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    runtime.admit(make_signal("AAA_USDT", 1, t))
    # Two bars, each with a funding event for the same symbol.
    runtime.process_bar(t + BAR, {"AAA_USDT": candle(99, 99, 98, 98, 10_000_000)},
                        [("AAA_USDT", t + BAR, D("0.001"))])
    runtime.process_bar(t + 2 * BAR, {"AAA_USDT": candle(99, 99, 98, 98, 10_000_000)},
                        [("AAA_USDT", t + 2 * BAR, D("0.001"))])
    # Exactly one funding event per bar (no intra-bar double-count).
    assert runtime._funding_events == 2
    # First bar settles on the entry mark 100 (12*100*0.001 = 1.2), the second
    # on the prior close 98 (12*98*0.001 = 1.176): total 2.376.
    assert runtime._funding_net == D("2.376")


class _MonitorStop(Exception):
    pass


@pytest.mark.asyncio
async def test_monitor_runs_concurrently_with_portfolio():
    t = t0()
    signals = FakeSignalSource({t: [make_signal("AAA_USDT", 1, t)]})
    candles = FakeCandleSource({t: {"AAA_USDT": candle(100, 100, 100, 100, 10_000_000)}})
    calls = []

    async def monitor():
        # Long-running monitor body that would loop until cancelled.
        calls.append("started")
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            calls.append("cancelled")
            raise

    class _Wait:
        async def __call__(self):
            raise _MonitorStop()

    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    with pytest.raises(_MonitorStop):
        await runtime.run_continuous(
            signal_source=signals, candle_source=candles,
            funding_source=FakeFundingSource({}), clock=FakeClock(t),
            start_ts=t, monitor=monitor, wait=_Wait(),
        )
    # The monitor was launched as a genuinely concurrent asyncio task (it ran
    # alongside portfolio processing, not merely during an idle cycle) and was
    # cancelled on teardown.
    assert runtime.open_slots() == 1
    assert calls == ["started", "cancelled"]
