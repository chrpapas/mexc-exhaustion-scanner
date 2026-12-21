"""Offline notification routing tests; no real Discord, exchange or database."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import t100_v40_discord_events as transport
from app import t100_v40_notification_routing as routing
from app.t100_live_ops_notifier import OpsNotice

ENV = {
    routing.SIGNALS: "https://discord.com/api/webhooks/111111111111111111/" + "s"*40,
    routing.TRADER: "https://discord.com/api/webhooks/222222222222222222/" + "t"*40,
    routing.ERRORS: "https://discord.com/api/webhooks/333333333333333333/" + "e"*40,
    "T100_V40_DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/444444444444444444/" + "p"*40,
    "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/555555555555555555/" + "g"*40,
}


def receipt(**changes):
    fields = dict(signal_id=42, symbol="EXAMPLE_USDT",
                  p2_at=datetime(2026, 12, 21, 10, tzinfo=timezone.utc),
                  reference_price=0.0845, tier="PRIVATE_TIER", pre24_vol_pct=34.123,
                  algorithm="PRIVATE_ALGORITHM", position_size=45678)
    return SimpleNamespace(**(fields | changes))


def notice(key="v40-app-halt"):
    return OpsNotice(key=key, title="Private event", description="Private event", severity="error")


def test_public_notice_only_contains_source_facts():
    msg = routing.public_signal_notice(receipt())
    assert msg is not None
    assert msg.key == "v40-public-signal-42"
    assert "EXAMPLE_USDT" in msg.title
    fields = {f["name"]: f["value"] for f in msg.fields}
    assert fields == {
        "Direction": "SHORT",
        "Signal ID": "42",
        "Signal time (UTC)": "2026-12-21T10:00:00+00:00",
        "Signal reference price (USDT)": "0.0845",
    }
    rendered = str(msg)
    for secret in ("PRIVATE_TIER", "34.123", "PRIVATE_ALGORITHM", "45678"):
        assert secret not in rendered
    assert "not a confirmed trade" in msg.description
    assert "private portfolio admission is separate" in msg.description


@pytest.mark.parametrize("change", [{"signal_id": 0}, {"signal_id": True},
                                  {"symbol": "bad @everyone"}, {"p2_at": datetime(2026, 1, 1)}])
def test_invalid_source_identity_not_published(change):
    assert routing.public_signal_notice(receipt(**change)) is None


@pytest.mark.parametrize("price", [None, float("nan"), float("inf"), -1, "private-value"])
def test_bad_reference_price_is_not_published(price):
    msg = routing.public_signal_notice(receipt(reference_price=price))
    assert msg is not None
    assert all(f["name"] != "Signal reference price (USDT)" for f in msg.fields)


@pytest.mark.asyncio
async def test_each_route_exposes_only_its_own_webhook(monkeypatch):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(transport, "send_v40_notice", send)
    public = routing.public_signal_notice(receipt())
    assert await routing.send_routed(ENV, "signals", public)
    assert await routing.send_routed(ENV, "trader", notice("v40-app-entry"))
    assert await routing.send_routed(ENV, "errors", notice())
    for call, key in zip(send.await_args_list, (routing.SIGNALS, routing.TRADER, routing.ERRORS)):
        assert call.args[0] == {"T100_V40_DISCORD_WEBHOOK_URL": ENV[key]}
    assert not await routing.send_routed(ENV, "signals", notice())
    assert not await routing.send_routed(ENV, "trader", public)
    assert send.await_count == 3


def test_no_cross_route_fallback_when_partial_or_missing():
    env = {routing.SIGNALS: ENV[routing.SIGNALS], routing.TRADER: ENV[routing.TRADER]}
    assert routing.route_env(env, "errors") == {"T100_V40_DISCORD_WEBHOOK_URL": ""}
    env = {routing.SIGNALS: ENV[routing.SIGNALS], routing.ERRORS: ENV[routing.ERRORS]}
    assert routing.route_env(env, "trader") == {"T100_V40_DISCORD_WEBHOOK_URL": ""}
    assert routing.route_env({"DISCORD_WEBHOOK_URL": ENV["DISCORD_WEBHOOK_URL"]}, "errors") == {
        "T100_V40_DISCORD_WEBHOOK_URL": ""}
    assert routing.route_env({"T100_V40_DISCORD_WEBHOOK_URL": ENV["T100_V40_DISCORD_WEBHOOK_URL"]}, "signals") == {
        "T100_V40_DISCORD_WEBHOOK_URL": ""}
    # Existing private configuration still works before the two private keys are added.
    assert routing.route_env({"T100_V40_DISCORD_WEBHOOK_URL": ENV["T100_V40_DISCORD_WEBHOOK_URL"]}, "trader") == {
        "T100_V40_DISCORD_WEBHOOK_URL": ENV["T100_V40_DISCORD_WEBHOOK_URL"]}


@pytest.mark.parametrize("kind,payload,route", [
    ("halt", {}, "errors"), ("review", {}, "errors"),
    ("read_degraded", {}, "errors"), ("read_recovered", {}, "errors"),
    ("V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY", {}, "errors"),
    ("V40_LOGICAL_ORPHAN_STOPS_AFTER_CLOSE", {"state": "REVIEW"}, "errors"),
    ("V40_LOGICAL_POSITION_OPEN_PROTECTED", {"state": "OPEN"}, "trader"),
    ("V40_LOGICAL_TRAILING_STATE_ADVANCED", {}, "trader"),
    ("native_stop_fill", {}, "trader"), ("accounting_finalized", {}, "trader"),
    ("signal_skipped", {}, "trader"), ("trim_required", {}, "trader"),
])
def test_portfolio_event_classification(kind, payload, route):
    assert routing.portfolio_route(kind, payload) == route


def test_private_payload_redaction():
    assert routing.private_fields({
        "symbol": "EXAMPLE_USDT", "status": "V40_APP_TEST_HALT",
        "filled_contracts": "12.5", "raw_body": "private",
        "reason": "https://discord.com/api/webhooks/secret",
        "api_key": "secret", "code": "@everyone",
    }) == {"symbol": "EXAMPLE_USDT", "status": "V40_APP_TEST_HALT", "filled_contracts": "12.5"}


@pytest.mark.asyncio
async def test_native_stop_notification_comes_only_from_new_verified_positive_fill():
    from decimal import Decimal as D
    from app.t100_v40_logical_position_executor import V40LogicalPositionExecutor
    executor = object.__new__(V40LogicalPositionExecutor)
    executor.notification_events = []
    executor._finished_stops = AsyncMock(return_value=[
        {"positionId": "100", "state": 3, "id": "10", "placeOrderId": "20"},
        {"positionId": "100", "state": 3, "id": "11", "placeOrderId": "21"},
        {"positionId": "100", "state": 1, "id": "12", "placeOrderId": "22"},
    ])
    executor.probe = SimpleNamespace(raw_order_by_id=AsyncMock(side_effect=[
        {"orderId": "20", "symbol": "EXAMPLE_USDT", "side": 2,
         "positionId": "100", "dealVol": "2", "dealAvgPrice": "99",
         "takerFee": "0.1", "updateTime": 1700000000000},
        {"orderId": "21", "symbol": "EXAMPLE_USDT", "side": 2,
         "positionId": "100", "dealVol": "0", "dealAvgPrice": "0",
         "takerFee": "0", "updateTime": 1700000000000},
    ]))
    executor._execute = AsyncMock(side_effect=[{"order_id": "20"}, {"order_id": "21"}])
    count = await executor.journal_native_stop_fills({
        "logical_id": "v40l42", "position_id": "100", "symbol": "EXAMPLE_USDT",
    })
    assert count == 2
    assert executor.notification_events == [{
        "logical": "v40l42", "symbol": "EXAMPLE_USDT", "order_id": "20",
        "filled_contracts": "2", "fill_price": "99", "filled_at_ms": 1700000000000,
    }]
    assert executor.probe.raw_order_by_id.await_count == 2
    assert executor._execute.await_count == 2
