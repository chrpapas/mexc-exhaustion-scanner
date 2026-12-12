"""Offline integration tests for the depth-monitor worker runtime.

Verifies the continuous monitor is driven by a real worker loop and that Discord
notices are delivered through the runtime (not just the notice builders), with
paper/kill-latched scope enforcement and per-episode failure deduplication.
No network, no credentials, no webhook, no order submission.
"""
from __future__ import annotations

import pytest

from app.t100_v40_depth_monitor_worker import (
    DepthMonitorWorkerReport,
    run_depth_monitor_worker,
)
from tests.test_t100_v40_depth_ws_monitor import (
    FakeConnect,
    FakeHTTP,
    FakeWs,
    push,
)

SYM = "EXAMPLE_USDT"


def monitor_env(**overrides):
    env = {
        "T100_V40_DEPTH_MONITOR_ENABLED": "true",
        "T100_EXECUTION_MODE": "paper",
        "T100_LIVE_ORDER_API_ENABLED": "false",
        "T100_LIVE_KILL_SWITCH": "true",
        "EXECUTION_ENABLED": "false",
        "TRADING_MODE": "paper",
    }
    env.update(overrides)
    return env


class _NullSleep:
    async def __call__(self, _seconds):
        return None


@pytest.mark.asyncio
async def test_worker_halt_without_paper_kill_scope():
    report = await run_depth_monitor_worker(
        {}, symbol=SYM, http=FakeHTTP(), connect=FakeConnect([]),
        sleep=_NullSleep(), max_events=1,
    )
    assert report.status == "V40_DEPTH_MONITOR_PAPER_KILL_OR_SCOPE_HALT"
    assert report.events_seen == 0
    assert report.exchange_posts == 0
    assert report.live_authorization is False


@pytest.mark.asyncio
async def test_worker_drives_monitor_and_delivers_failure_and_recovery_notices():
    first = FakeWs([push(begin=11, end=11), ConnectionError("closed")])
    second = FakeWs([push(begin=11, end=11)])
    connect = FakeConnect([first, second])
    delivered = []

    async def capture(env, notice):
        delivered.append(notice.key)
        return True

    report = await run_depth_monitor_worker(
        monitor_env(), symbol=SYM, http=FakeHTTP(), connect=connect,
        clock_ms=lambda: 2100, sleep=_NullSleep(), notice_sender=capture, max_events=5,
    )
    assert report.status == "V40_DEPTH_MONITOR_COMPLETED_READONLY"
    assert report.events_seen == 5
    assert report.connection_failures == 1
    assert report.connection_recoveries == 1
    assert report.notices_sent == 2
    # One failure notice, then one recovery notice — delivered via the runtime.
    assert delivered == ["v40-conn-failure-WS_DEPTH_MONITOR",
                         "v40-conn-recovery-WS_DEPTH_MONITOR"]
    # Subscription restoration happened across the reconnect.
    assert first.sent == [{"method": "sub.depth", "param": {"symbol": SYM, "compress": True}}]
    assert second.sent == [{"method": "sub.depth", "param": {"symbol": SYM, "compress": True}}]
    assert connect.calls == 2


@pytest.mark.asyncio
async def test_failure_notice_is_deduplicated_per_episode():
    # A session that emits a gap (INVALIDATED) and then a disconnect: both belong
    # to one failure episode, so only one failure notice is delivered.
    first = FakeWs([push(begin=13, end=13), ConnectionError("closed")])
    second = FakeWs([push(begin=11, end=11)])
    connect = FakeConnect([first, second])
    delivered = []

    async def capture(env, notice):
        delivered.append(notice.key)
        return True

    report = await run_depth_monitor_worker(
        monitor_env(), symbol=SYM, http=FakeHTTP(commits=[
            {"version": 11, "bids": [], "asks": []},
            {"version": 12, "bids": [], "asks": []},
        ]), connect=connect, clock_ms=lambda: 2100,
        sleep=_NullSleep(), notice_sender=capture, max_events=6,
    )
    assert report.connection_failures == 1
    assert report.connection_recoveries == 1
    assert delivered == ["v40-conn-failure-WS_DEPTH_MONITOR",
                         "v40-conn-recovery-WS_DEPTH_MONITOR"]


def test_report_never_authorizes_trading():
    report = DepthMonitorWorkerReport("V40_DEPTH_MONITOR_COMPLETED_READONLY")
    assert report.read_only is True
    assert report.entry_allowed is False
    assert report.live_authorization is False
    assert report.exchange_posts == 0
    assert report.database_writes == 0
