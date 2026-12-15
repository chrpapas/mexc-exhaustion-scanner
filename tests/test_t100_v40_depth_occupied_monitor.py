"""Offline tests for dynamic depth-monitor subscription coverage.

Verifies the read-only depth monitor dynamically subscribes a WebSocket to every
occupied simulated position and changes its subscriptions as positions open and
close. No network, credentials, webhook, or order submission: connect/http/sleep
are injected and the occupied-portfolio set is driven directly.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.t100_v40_paper_runtime import InMemoryCheckpointStore, V40PaperRuntime
from tests.test_t100_v40_paper_runtime_e2e import make_signal

BAR = 1800


def monitor_env():
    return {
        "T100_V40_DEPTH_MONITOR_ENABLED": "true",
        "T100_EXECUTION_MODE": "paper",
        "T100_LIVE_ORDER_API_ENABLED": "false",
        "T100_LIVE_KILL_SWITCH": "true",
        "EXECUTION_ENABLED": "false",
        "TRADING_MODE": "paper",
    }


class _BlockingWs:
    """Subscribes, records the symbol, then holds the subscription forever."""

    def __init__(self, record):
        self.record = record  # symbol -> ["subscribed", ("closed",)]
        self.symbol = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        if self.symbol:
            self.record.setdefault(self.symbol, []).append("closed")

    async def send(self, payload):
        parsed = json.loads(payload)
        if parsed.get("method") == "sub.depth":
            self.symbol = parsed["param"]["symbol"]
            self.record.setdefault(self.symbol, []).append("subscribed")

    async def recv(self):
        # Block on a cancellable awaitable: when the worker is cancelled the
        # subscription closes cleanly without leaving a dangling timer/future.
        await asyncio.sleep(3600)


class _BlockingConnect:
    def __init__(self, record):
        self.record = record
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return _BlockingWs(self.record)


class _FakeHTTP:
    async def get(self, path, *, params=None):
        class _Resp:
            def raise_for_status(self):
                pass

            def json(self):
                return {
                    "success": True, "code": 0, "data": {
                        "version": 10, "timestamp": 2000,
                        "bids": [[100, 8, 1]], "asks": [[100.2, 8, 1]],
                    },
                }
        return _Resp()


class _NullSleep:
    async def __call__(self, _seconds):
        return None


async def _until(predicate, *, spins=5000):
    for _ in range(spins):
        if predicate():
            return True
        await asyncio.sleep(0)
    return predicate()


@pytest.mark.asyncio
async def test_subscriptions_track_occupied_positions_on_open_and_close():
    record: dict[str, list[str]] = {}
    runtime = V40PaperRuntime(
        initial_equity=2000, store=InMemoryCheckpointStore(), env=monitor_env(),
    )
    t = 49 * BAR
    # Two occupied positions.
    runtime.admit(make_signal("AAA_USDT", 1, t))
    runtime.admit(make_signal("BBB_USDT", 2, t))
    assert runtime.open_slots() == 2

    supervisor = asyncio.create_task(
        runtime.run_occupied_depth_monitor(
            connect=_BlockingConnect(record), http=_FakeHTTP(),
            clock_ms=lambda: 2000, sleep=_NullSleep(), poll_interval=0.001,
        ),
    )

    # Both occupied symbols get a WebSocket subscription.
    assert await _until(lambda: "subscribed" in record.get("AAA_USDT", []))
    assert await _until(lambda: "subscribed" in record.get("BBB_USDT", []))

    # Release AAA_USDT: its subscription is closed; BBB_USDT stays subscribed.
    runtime._positions["AAA_USDT"].closed = True
    assert await _until(lambda: "closed" in record.get("AAA_USDT", []))
    assert "closed" not in record.get("BBB_USDT", [])

    # A newly opened position gets a fresh subscription without disturbing the
    # existing held subscription.
    runtime.admit(make_signal("CCC_USDT", 3, t))
    assert await _until(lambda: "subscribed" in record.get("CCC_USDT", []))
    assert "closed" not in record.get("BBB_USDT", [])

    # Ledger before shutdown: AAA was released (closed exactly once), while the
    # two still-open positions hold their subscriptions.
    assert record["AAA_USDT"] == ["subscribed", "closed"]
    assert record["BBB_USDT"] == ["subscribed"]
    assert record["CCC_USDT"] == ["subscribed"]

    supervisor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await supervisor

    # Shutdown closes the remaining held subscriptions exactly once.
    assert record["BBB_USDT"] == ["subscribed", "closed"]
    assert record["CCC_USDT"] == ["subscribed", "closed"]


@pytest.mark.asyncio
async def test_supervisor_reconciles_to_empty_when_all_positions_close():
    record: dict[str, list[str]] = {}
    runtime = V40PaperRuntime(
        initial_equity=2000, store=InMemoryCheckpointStore(), env=monitor_env(),
    )
    t = 49 * BAR
    runtime.admit(make_signal("AAA_USDT", 1, t))

    supervisor = asyncio.create_task(
        runtime.run_occupied_depth_monitor(
            connect=_BlockingConnect(record), http=_FakeHTTP(),
            clock_ms=lambda: 2000, sleep=_NullSleep(), poll_interval=0.001,
        ),
    )
    assert await _until(lambda: "subscribed" in record.get("AAA_USDT", []))

    runtime._positions["AAA_USDT"].closed = True
    assert await _until(lambda: "closed" in record.get("AAA_USDT", []))
    # The supervisor is still alive (reconciled to zero active subscriptions).
    assert not supervisor.done()

    supervisor.cancel()
    with pytest.raises(asyncio.CancelledError):
        await supervisor
    assert record["AAA_USDT"] == ["subscribed", "closed"]
