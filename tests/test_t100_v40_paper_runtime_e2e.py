"""End-to-end integration tests for the unified V40 paper-trading runtime.

Drives ``V40PaperRuntime`` through the full lifecycle — multiple signals, four
occupied slots, fifth-candidate rejection, duplicate rejection, partial/delayed
exits, slot release, restart reconstruction from a persistent checkpoint, and
depth-monitor disconnection/recovery — entirely offline (no network, no SQL,
no credentials, no order submission).
"""
from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from app.t100_v40_admission import PriorBar
from app.t100_v40_paper_runtime import (
    JsonFileCheckpointStore,
    PaperSignal,
    V40PaperRuntime,
)
from tests.test_t100_v40_depth_ws_monitor import (
    FakeConnect,
    FakeHTTP,
    FakeWs,
    push,
)

BAR = 1800


def make_signal(symbol, signal_id, entry_ts, *, entry=100.0, atr=6.0, amount=200_000.0):
    bars = tuple(
        PriorBar(
            open_ts=entry_ts - (49 - i) * BAR,
            high=entry, close=entry, amount_usdt=amount,
        )
        for i in range(49)
    )
    return PaperSignal(
        symbol=symbol, signal_id=signal_id, entry_ts=entry_ts, entry_price=entry,
        stage1_atr7_pct=atr, prior_bars=bars,
        contract_size="1", volume_step="1", min_volume="1", max_volume="10000",
    )


def bar(ts, *, candles, funding=None):
    return {"ts": ts, "signals": [], "candles": candles, "funding": funding or {}}


def candle(o, h, l, c, turnover):
    return (D(str(o)), D(str(h)), D(str(l)), D(str(c)), D(str(turnover)))


def test_four_slots_fifth_rejection_and_duplicate():
    runtime = V40PaperRuntime(initial_equity=D(2000))
    t = 49 * BAR
    symbols = ["AAA_USDT", "BBB_USDT", "CCC_USDT", "DDD_USDT"]
    for i, sym in enumerate(symbols, start=1):
        decision = runtime.admit(make_signal(sym, i, t))
        assert decision.action == "ADMIT", (sym, decision.reason)
    assert runtime.open_slots() == 4

    # Fifth candidate is rejected by the four-slot limit.
    fifth = runtime.admit(make_signal("EEE_USDT", 5, t))
    assert fifth.action == "REJECT"
    assert fifth.reason == "four_slot_limit"
    assert runtime.open_slots() == 4

    # Duplicate symbol is rejected without consuming a slot.
    dup = runtime.admit(make_signal("AAA_USDT", 6, t))
    assert dup.action == "REJECT"
    assert dup.reason == "duplicate_symbol"
    assert runtime.open_slots() == 4

    report = runtime.report()
    assert report["open_positions"] == 4
    assert report["live_authorization"] is False
    assert report["exchange_posts"] == 0


def test_partial_then_delayed_exit_and_slot_release():
    notices = []
    runtime = V40PaperRuntime(
        initial_equity=D(2000),
        notice_sender=lambda env, n: notices.append(n.key),
    )
    t0 = 49 * BAR
    decision = runtime.admit(make_signal("PIPPIN_USDT", 1, t0))
    assert decision.action == "ADMIT"
    # 1250 USDT desired / (contractSize 1 * entry 100) = 12.5 -> floor 12 contracts.
    assert runtime._positions["PIPPIN_USDT"].contracts == 12
    assert runtime.open_slots() == 1

    # Bar 1: SL75 triggers at 175; a 5%-quota of 1000 USDT allows 5 contracts.
    events = runtime.process_bar(
        t0 + BAR,
        {"PIPPIN_USDT": candle(100, 176, 99, 99, 20_000)},
        [("PIPPIN_USDT", t0 + BAR, D("0.0001"))],
    )
    assert len(events) == 1
    assert events[0]["reason"] == "pretrail_stop_partial"
    assert events[0]["contracts"] == 5
    assert events[0]["partial"] is True
    assert runtime.open_slots() == 1  # still open (pending)

    # Bar 2: the pending cover completes at the open (delayed forced exit).
    events2 = runtime.process_bar(
        t0 + 2 * BAR,
        {"PIPPIN_USDT": candle(99, 99, 98, 98, 10_000_000)},
        {},
    )
    assert len(events2) == 1
    assert events2[0]["reason"] == "delayed_forced_exit"
    assert events2[0]["contracts"] == 7
    assert events2[0]["partial"] is False
    assert runtime.open_slots() == 0  # slot released

    # Entry and exit notices were delivered through the runtime.
    assert any(k.startswith("v40-paper-entry") for k in notices)
    assert any(k.startswith("v40-paper-exit") for k in notices)


def test_restart_reconstruction_preserves_positions(tmp_path):
    checkpoint = tmp_path / "checkpoint.json"
    t0 = 49 * BAR
    # First process: open two positions and partially close one.
    runtime1 = V40PaperRuntime(
        initial_equity=D(2000), store=JsonFileCheckpointStore(str(checkpoint)),
    )
    runtime1.admit(make_signal("AAA_USDT", 1, t0))
    runtime1.admit(make_signal("BBB_USDT", 2, t0))
    runtime1.process_bar(
        t0 + BAR,
        {
            "AAA_USDT": candle(100, 176, 99, 99, 20_000),
            "BBB_USDT": candle(100, 100, 100, 100, 10_000_000),
        },
        [],
    )
    assert runtime1.open_slots() == 2
    assert runtime1._positions["AAA_USDT"].pending_exit is True

    # Simulate process termination and restart from the persisted checkpoint.
    runtime2 = V40PaperRuntime(
        initial_equity=D(2000), store=JsonFileCheckpointStore(str(checkpoint)),
    )
    assert runtime2.restore() is True
    assert runtime2.open_slots() == 2
    assert set(runtime2._positions) == {"AAA_USDT", "BBB_USDT"}
    # The pending partial cover survived restart with the same residual.
    assert runtime2._positions["AAA_USDT"].remaining_contracts == \
        runtime1._positions["AAA_USDT"].remaining_contracts
    assert runtime2._positions["AAA_USDT"].pending_exit is True

    # Finish the delayed cover after restart, releasing the slot.
    events = runtime2.process_bar(
        t0 + 2 * BAR,
        {
            "AAA_USDT": candle(99, 99, 98, 98, 10_000_000),
            "BBB_USDT": candle(99, 99, 99, 99, 10_000_000),
        },
        [],
    )
    assert events and events[0]["reason"] == "delayed_forced_exit"
    assert runtime2.open_slots() == 1  # BBB_USDT remains open
    # The checkpoint on disk now reflects the closed position.
    runtime3 = V40PaperRuntime(
        initial_equity=D(2000), store=JsonFileCheckpointStore(str(checkpoint)),
    )
    assert runtime3.restore() is True
    assert runtime3.open_slots() == 1
    assert set(runtime3._positions) == {"BBB_USDT"}


def test_checkpoint_save_is_atomic_and_prior_state_survives(tmp_path, monkeypatch):
    import os

    checkpoint = tmp_path / "ck.json"
    store = JsonFileCheckpointStore(str(checkpoint))
    store.save({"k": "v1"})
    assert store.load() == {"k": "v1"}

    # Fault injection: the atomic rename fails mid-save (e.g. disk full).
    monkeypatch.setattr(os, "replace", lambda src, dst: (_ for _ in ()).throw(OSError("disk full")))

    with pytest.raises(OSError):
        store.save({"k": "v2"})

    # The durable checkpoint is intact — the temp file never clobbered it.
    assert store.load() == {"k": "v1"}


def test_checkpoint_survives_abrupt_sigkill(tmp_path):
    import json
    import subprocess
    import sys
    import time
    from pathlib import Path

    checkpoint = tmp_path / "ck.json"
    root = Path(__file__).resolve().parents[1]
    # A worker loop that keeps overwriting the checkpoint with complete states.
    script = (
        "import sys\n"
        "from app.t100_v40_paper_runtime import JsonFileCheckpointStore\n"
        "s = JsonFileCheckpointStore(sys.argv[1])\n"
        "i = 0\n"
        "while True:\n"
        "    s.save({'iteration': i, 'payload': 'x' * 4096})\n"
        "    i += 1\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(checkpoint)],
        cwd=str(root),
    )
    # Let it write several atomic checkpoints, then terminate abruptly (SIGKILL).
    time.sleep(0.6)
    proc.kill()
    proc.wait()

    # The durable checkpoint must be a complete, valid state — never a partial
    # or corrupted write, regardless of where SIGKILL landed.
    data = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert isinstance(data["iteration"], int)
    assert len(data["payload"]) == 4096


@pytest.mark.asyncio
async def test_runtime_monitor_integration_emits_connection_notices():
    delivered = []

    async def capture(env, notice):
        delivered.append(notice.key)
        return True

    runtime = V40PaperRuntime(notice_sender=capture, env={"T100_V40_DEPTH_MONITOR_ENABLED": "true",
        "T100_EXECUTION_MODE": "paper", "T100_LIVE_ORDER_API_ENABLED": "false",
        "T100_LIVE_KILL_SWITCH": "true", "EXECUTION_ENABLED": "false",
        "TRADING_MODE": "paper"})
    first = FakeWs([push(begin=11, end=11), ConnectionError("closed")])
    second = FakeWs([push(begin=11, end=11)])
    connect = FakeConnect([first, second])

    class NullSleep:
        async def __call__(self, _s):
            return None

    report = await runtime.run_monitor(
        symbol="EXAMPLE_USDT", http=FakeHTTP(), connect=connect,
        clock_ms=lambda: 2100, sleep=NullSleep(), max_events=5,
    )
    assert report.status == "V40_DEPTH_MONITOR_COMPLETED_READONLY"
    assert report.connection_failures == 1
    assert report.connection_recoveries == 1
    # Failure/recovery notices flowed through the same runtime notice transport.
    assert "v40-conn-failure-WS_DEPTH_MONITOR" in delivered
    assert "v40-conn-recovery-WS_DEPTH_MONITOR" in delivered


@pytest.mark.asyncio
async def test_async_notice_transport_delivers_and_deduplicates():
    delivered = []

    async def async_sender(env, notice):
        delivered.append(notice.key)
        return True

    runtime = V40PaperRuntime(initial_equity=D(2000), notice_sender=async_sender)
    runtime.notice_cooldown_seconds = 3600  # long window for deterministic dedup

    t = 49 * BAR
    runtime.admit(make_signal("AAA_USDT", 1, t))  # emits an async entry notice
    await asyncio.sleep(0)  # drain the scheduled delivery task
    assert delivered == ["v40-paper-entry-AAA_USDT-1"]

    # A repeated emit of the same notice key within the cooldown is suppressed.
    runtime._emit("entry", "AAA_USDT", 1, notional=100.0)
    await asyncio.sleep(0)
    assert delivered == ["v40-paper-entry-AAA_USDT-1"]  # still exactly one


@pytest.mark.asyncio
async def test_async_notice_delivery_is_best_effort_on_failure():
    delivered = []

    async def failing_sender(env, notice):
        delivered.append(notice.key)
        raise RuntimeError("webhook down")

    runtime = V40PaperRuntime(initial_equity=D(2000), notice_sender=failing_sender)
    t = 49 * BAR
    runtime.admit(make_signal("AAA_USDT", 1, t))
    await asyncio.sleep(0)  # the scheduled task raises, but is swallowed
    # The notice was attempted exactly once and the error did not propagate.
    assert delivered == ["v40-paper-entry-AAA_USDT-1"]
