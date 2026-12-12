"""Offline tests for the continuous read-only depth WebSocket monitor.

No network, no credentials, no order submission. Every fake is in-memory and the
monitor's connect/http/clock/sleep are injected so reconnection, heartbeat
staleness, subscription restoration, REST reconciliation and reconnect-budget
exhaustion are all exercised deterministically.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.t100_v40_depth_ws_monitor import (
    DepthWsMonitorConfig,
    DepthWsMonitorEvent,
    monitor_depth_events,
)
from app.t100_v40_public_depth_pb_decoder import make_mexc_pb_depth_test_frame
from app.t100_v40_public_depth_ws_validator import V40DepthWsUntrusted

SYM = "EXAMPLE_USDT"
SEED = {
    "version": 10, "timestamp": 2000,
    "bids": [[100, 8, 1], [99.8, 12, 1]],
    "asks": [[100.2, 8, 1], [100.4, 12, 1]],
}


def push(*, begin=11, end=11, ts=2050, bids=None, asks=None):
    return make_mexc_pb_depth_test_frame(
        symbol=SYM, ts=ts, begin=begin, end=end,
        bids=[] if bids is None else bids,
        asks=[] if asks is None else asks,
    )


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class FakeHTTP:
    """Serves the REST depth seed and /depth_commits catch-up deterministically."""

    def __init__(self, *, commits=None):
        self.depth_calls = 0
        self.commit_calls = 0
        self.commits = commits or []

    async def get(self, path, *, params=None):
        if path.startswith("/api/v1/contract/depth_commits/"):
            self.commit_calls += 1
            return FakeResponse({
                "success": True, "code": 0,
                "data": self.commits,
            })
        self.depth_calls += 1
        return FakeResponse({"success": True, "code": 0, "data": dict(SEED)})


class FakeWs:
    def __init__(self, frames):
        self.sent = []
        self._frames = list(frames)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def send(self, payload):
        self.sent.append(json.loads(payload))

    async def recv(self):
        if not self._frames:
            raise ConnectionError("closed")
        item = self._frames.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeConnect:
    def __init__(self, sessions):
        self.sessions = list(sessions)
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return self.sessions[min(self.calls - 1, len(self.sessions) - 1)]


async def collect(agen, n):
    events = []
    async for event in agen:
        events.append(event)
        if len(events) >= n:
            break
    await agen.aclose()
    return events


@pytest.mark.asyncio
async def test_subscribes_seeds_and_emits_recovered_event():
    ws = FakeWs([
        json.dumps({"channel": "rs.sub.depth"}),
        push(begin=11, end=11),
    ])
    connect = FakeConnect([ws])
    events = await collect(
        monitor_depth_events(
            SYM, http=FakeHTTP(), connect=connect, clock_ms=lambda: 2100,
            sleep=lambda _: asyncio.sleep(0),
        ),
        2,
    )
    assert ws.sent == [{"method": "sub.depth", "param": {"symbol": SYM, "compress": True}}]
    assert events[0].kind == "SUBSCRIBED"
    assert events[0].detail == "CONNECTED"
    assert events[0].exchange_posts == 0
    assert events[0].entry_allowed is False
    assert events[0].live_authorization is False
    assert events[1].kind == "BOOK_RECOVERED"
    assert events[1].version == 11


@pytest.mark.asyncio
async def test_reconnects_and_restores_subscription_after_disconnect():
    # First session: one valid push then the socket drops.
    first = FakeWs([push(begin=11, end=11), ConnectionError("closed")])
    # Second session: a fresh push (its own subscribe/seed precede it).
    second = FakeWs([push(begin=11, end=11)])
    connect = FakeConnect([first, second])
    events = await collect(
        monitor_depth_events(
            SYM, http=FakeHTTP(), connect=connect, clock_ms=lambda: 2100,
            sleep=lambda _: asyncio.sleep(0),
        ),
        5,
    )
    kinds = [e.kind for e in events]
    assert kinds == ["SUBSCRIBED", "BOOK_RECOVERED", "DISCONNECTED", "RECONNECTING", "SUBSCRIBED"]
    assert events[0].detail == "CONNECTED"
    assert events[4].detail == "RECONNECTED"
    # Subscription was restored on the reconnect (each session subscribed once).
    assert first.sent == [{"method": "sub.depth", "param": {"symbol": SYM, "compress": True}}]
    assert second.sent == [{"method": "sub.depth", "param": {"symbol": SYM, "compress": True}}]
    assert connect.calls == 2


@pytest.mark.asyncio
async def test_heartbeat_timeout_emits_book_stale_then_reconnects():
    first = FakeWs([asyncio.TimeoutError()])
    second = FakeWs([push(begin=11, end=11)])
    connect = FakeConnect([first, second])
    events = await collect(
        monitor_depth_events(
            SYM, http=FakeHTTP(), connect=connect, clock_ms=lambda: 2100,
            sleep=lambda _: asyncio.sleep(0),
        ),
        3,
    )
    assert [e.kind for e in events] == ["SUBSCRIBED", "BOOK_STALE", "RECONNECTING"]
    assert events[1].detail == "WS_MONITOR_HEARTBEAT_TIMEOUT"


@pytest.mark.asyncio
async def test_gap_triggers_commit_reconciliation():
    http = FakeHTTP(commits=[
        {"version": 11, "bids": [], "asks": []},
        {"version": 12, "bids": [], "asks": []},
    ])
    # Seed version 10; first push begins at 13 -> gap -> catch up commits 11,12.
    ws = FakeWs([push(begin=13, end=13)])
    connect = FakeConnect([ws])
    events = await collect(
        monitor_depth_events(
            SYM, http=http, connect=connect, clock_ms=lambda: 2100,
            sleep=lambda _: asyncio.sleep(0),
        ),
        2,
    )
    assert http.commit_calls == 1
    assert [e.kind for e in events] == ["SUBSCRIBED", "BOOK_RECOVERED"]
    assert events[1].version == 13


@pytest.mark.asyncio
async def test_gap_reconciliation_accepts_newest_first_commits():
    # The real MEXC /depth_commits endpoint returns commits newest-first; the
    # catch-up must sort them ascending before applying the contiguous range.
    http = FakeHTTP(commits=[
        {"version": 12, "bids": [], "asks": []},
        {"version": 11, "bids": [], "asks": []},
    ])
    ws = FakeWs([push(begin=13, end=13)])
    connect = FakeConnect([ws])
    events = await collect(
        monitor_depth_events(
            SYM, http=http, connect=connect, clock_ms=lambda: 2100,
            sleep=lambda _: asyncio.sleep(0),
        ),
        2,
    )
    assert [e.kind for e in events] == ["SUBSCRIBED", "BOOK_RECOVERED"]
    assert events[1].version == 13


@pytest.mark.asyncio
async def test_reconnect_budget_exhaustion_emits_exhausted():
    connect = FakeConnect([FakeWs([ConnectionError("closed")])])
    config = DepthWsMonitorConfig(SYM, max_reconnects=2)
    events = await collect(
        monitor_depth_events(
            SYM, http=FakeHTTP(), connect=connect, config=config,
            clock_ms=lambda: 2100, sleep=lambda _: asyncio.sleep(0),
        ),
        6,
    )
    assert events[-1].kind == "EXHAUSTED"
    assert events[-1].detail == "WS_MONITOR_RECONNECT_BUDGET_EXHAUSTED"
    assert any(e.kind == "DISCONNECTED" for e in events)


def test_config_validation_rejects_bad_symbol_and_backoff():
    with pytest.raises(V40DepthWsUntrusted):
        DepthWsMonitorConfig("bad symbol")
    with pytest.raises(V40DepthWsUntrusted):
        DepthWsMonitorConfig(SYM, base_backoff=5.0, max_backoff=1.0)
    with pytest.raises(V40DepthWsUntrusted):
        DepthWsMonitorConfig(SYM, heartbeat_timeout=0)
    with pytest.raises(V40DepthWsUntrusted):
        DepthWsMonitorConfig(SYM, max_reconnects=-1)


@pytest.mark.asyncio
async def test_symbol_mismatch_between_config_and_arg_halts():
    with pytest.raises(V40DepthWsUntrusted):
        await collect(
            monitor_depth_events(
                "OTHER_USDT", http=FakeHTTP(),
                config=DepthWsMonitorConfig(SYM),
                clock_ms=lambda: 2100, sleep=lambda _: asyncio.sleep(0),
            ),
            1,
        )
