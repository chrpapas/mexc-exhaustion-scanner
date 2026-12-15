"""Private WebSocket position events: real observer, scripted connections.

The existing ``observe_private_ws`` (login, personal filter, payload semantics)
runs unmodified over a scripted socket; the application test (real PostgreSQL,
isolated venue) shows WebSocket events only wake REST reconciliation.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.t100_v40_position_events import V40PositionEventChannel
from tests.test_t100_v40_portfolio_application import (  # noqa: F401
    T0,
    add_stage2,
    certify_in_test_only,
    issue_test_permit,
    world,
)


def login(ok=True):
    return json.dumps({"channel": "rs.login", "data": "success" if ok else "failed"})


def position(symbol, update_time, *, state=1, hold="50", pid=1001):
    return json.dumps({
        "channel": "push.personal.position", "ts": update_time,
        "data": {"positionId": pid, "symbol": symbol, "holdVol": hold,
                 "positionType": 2, "openType": 2, "state": state,
                 "updateTime": update_time},
    })


class ScriptedSocket:
    def __init__(self, frames, *, drop):
        self.frames, self.drop, self.sent = list(frames), drop, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, message):
        self.sent.append(json.loads(message))

    async def recv(self):
        if self.frames:
            return self.frames.pop(0)
        if self.drop:
            raise ConnectionError("isolated socket dropped")
        await asyncio.sleep(10)                    # idle until the window ends


def scripted(*sessions):
    queue = list(sessions)
    opened = []

    def connect(url, **kwargs):
        frames, drop = queue.pop(0)
        sock = ScriptedSocket(frames, drop=drop)
        opened.append(sock)
        return sock

    return connect, opened


async def _no_sleep(_seconds):
    return None


def channel(connect):
    return V40PositionEventChannel(
        api_key="mx0isolatedkey01", api_secret="isolated-secret-0123456789",
        connect=connect, window_seconds=1, sleep=_no_sleep,
    )


@pytest.mark.asyncio
async def test_dedupe_stale_disconnect_reconnect_through_the_real_observer():
    connect, opened = scripted(
        ([login(), position("ALPHA_USDT", 100), position("ALPHA_USDT", 100),
          position("ALPHA_USDT", 90), position("ALPHA_USDT", 110)], True),
        ([login(), position("BRAVO_USDT", 200, pid=1002)], False),
    )
    events = channel(connect)
    await events.run(max_windows=2)
    assert opened[0].sent[0]["method"] == "login"
    assert opened[0].sent[1]["method"] == "personal.filter"
    assert (events.accepted, events.duplicates, events.stale) == (3, 1, 1)
    assert (events.disconnects, events.reconnects) == (1, 1)
    assert events.healthy is True and events.wake.is_set()
    report = events.drain_report()
    assert "ws:full_rest_resync" in report
    assert {"ws:dirty=ALPHA_USDT", "ws:dirty=BRAVO_USDT"} <= set(report)
    assert events.dirty == set() and not events.wake.is_set()
    events.mark_rest_reconciled(300)
    await events.on_event("push.personal.position", {
        "positionId": 1003, "symbol": "CHARLIE_USDT", "updateTime": 250,
    }, 250)
    assert events.stale == 2 and events.dirty == set()   # older than REST truth


@pytest.mark.asyncio
@pytest.mark.parametrize("frames", [
    [login(ok=False)],
    [login(), json.dumps({"channel": "push.personal.position", "ts": 5,
                          "data": {"positionId": 1, "symbol": "ALPHA_USDT"}})],
])
async def test_rejected_login_or_invalid_payload_degrades_to_rest(frames):
    connect, _ = scripted((frames, False))
    events = channel(connect)
    await events.run(max_windows=1)
    assert events.healthy is False and events.disconnects == 1
    assert events.accepted == 0 and events.resync_required is True
    assert events.drain_report()[0] == "ws:degraded_rest_only"


@pytest.mark.asyncio
async def test_websocket_events_only_wake_rest_reconciliation(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    await add_stage2(conn, 41, "ALPHA_USDT")
    connect, _ = scripted()
    events = channel(connect)
    app = build(issue_test_permit)
    app.position_events = events
    assert (await app.run_cycle()).status == "V40_APP_ENTRY_OPENED"

    # A WebSocket claim that the position closed, contradicted by REST.
    await events.on_event("push.personal.position", {
        "positionId": 1, "symbol": "ALPHA_USDT", "state": 3,
        "updateTime": (T0 + 60) * 1000,
    }, (T0 + 60) * 1000)
    clock["now"] = T0 + 60
    report = await app.run_cycle()
    assert "ws:dirty=ALPHA_USDT" in report.events
    assert (await app.executor.load("v40l41"))["state"] == "OPEN"   # REST truth

    venue.move_price("ALPHA_USDT", "176")                          # real stop-out
    await events.on_event("push.personal.position", {
        "positionId": 1, "symbol": "ALPHA_USDT", "state": 3,
        "updateTime": (T0 + 90) * 1000,
    }, (T0 + 90) * 1000)
    assert events.wake.is_set()
    clock["now"] = T0 + 90
    report = await app.run_cycle()
    assert "v40l41:V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED" in report.events
