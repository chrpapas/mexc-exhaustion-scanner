"""Real-PostgreSQL four-slot emergency recovery through the isolated venue."""
from __future__ import annotations

import json
from decimal import Decimal as D

import pytest

from app import t100_live_authorization as authorization
from app.t100_v40_portfolio_emergency_recovery import V40EmergencyApproval
from tests.test_t100_v40_portfolio_application import (  # noqa: F401
    SYMBOLS, add_stage2, certify_in_test_only, issue_test_permit, world,
)

CLOSE_PATH = "/api/v1/private/order/create"
REFERENCE = "a" * 64


class RecoveryPermitProvider:
    def __init__(self):
        self.calls = 0

    async def emergency_recovery_permit(self, signal_id, symbol, **_kwargs):
        self.calls += 1
        return authorization.LiveMutationPermit(
            max_position_notional_usdt=D("10000"),
            max_total_notional_usdt=D("60000"),
            max_daily_loss_usdt=D("20000"),
            leverage=3,
            scope=authorization.V40_PORTFOLIO_SCOPE,
            signal_id=signal_id,
            symbol=symbol,
            management_only=True,
            supervised_validation=True,
            _sentinel=authorization._PERMIT_SENTINEL,
        )


async def four_review(world, monkeypatch):
    venue, build, clock, conn, notices = world
    certify_in_test_only(monkeypatch)
    for signal_id, symbol in zip(range(41, 45), SYMBOLS[:4]):
        await add_stage2(conn, signal_id, symbol)
    app = build(issue_test_permit)
    for _ in range(4):
        assert (await app.run_cycle()).status == "V40_APP_ENTRY_OPENED"
    target = await app.executor.load("v40l41")
    await conn.execute(
        "UPDATE public.t100_v40_logical_positions SET state='REVIEW', "
        "review_reason='TEST_ISOLATED_INCIDENT' WHERE logical_id=$1",
        target["logical_id"],
    )
    # Simulate missing native protection on the target only; peers retain
    # their exact attached stops and quantities.
    target = await app.executor.load(target["logical_id"])
    for stop in venue.stops.values():
        if stop["positionId"] == int(target["position_id"]):
            stop.update(state=2, isFinished=1)
    provider = RecoveryPermitProvider()
    app.permit_provider = provider
    return app, target, provider


def approval(app, target):
    return V40EmergencyApproval(
        logical_id=target["logical_id"],
        approved_by="ACCOUNT_OWNER",
        approval_reference=REFERENCE,
        approved_at_ms=app.executor.clock_ms(),
        review_reason=target["review_reason"],
    )


def peer_state(venue, target):
    return {
        p.symbol: (p.hold_vol, p.hold_avg_price)
        for p in venue.positions.values() if p.position_id != int(target["position_id"])
    }


def close_posts(venue):
    return [
        body for path, body in venue.posts
        if path == CLOSE_PATH and body.get("side") == 2
    ]


@pytest.mark.asyncio
async def test_full_close_finalizes_once_with_three_unaffected_peers(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    peers_before = peer_state(venue, target)
    venue.settle_funding(target["symbol"], "0.0001")
    result = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert result.status == "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED", result
    assert result.unchanged_peer_count == 3
    assert result.slot_released is True
    assert result.order_post_may_have_occurred is True
    assert result.further_close_post_allowed is False
    assert result.live_authorization is False
    assert peer_state(venue, target) == peers_before
    assert len(close_posts(venue)) == 1
    body = close_posts(venue)[0]
    assert body["externalOid"] == result.close_external_oid
    assert body["positionId"] == int(target["position_id"])
    assert body["vol"] == str(D(target["filled_contracts"]))
    state = await app.executor.load(target["logical_id"])
    assert state["state"] == "CLOSED"
    peers = await conn.fetch(
        "SELECT symbol,state FROM public.t100_v40_logical_positions "
        "WHERE logical_id <> $1", target["logical_id"],
    )
    assert len(peers) == 3 and all(r["state"] == "OPEN" for r in peers)
    child = await conn.fetchrow(
        "SELECT state,exit_kind,filled_contracts FROM public.t100_v40_child_orders "
        "WHERE external_oid=$1", result.close_external_oid,
    )
    assert child["exit_kind"] == "emergency_close"
    assert child["state"] == "RECONCILED"
    assert D(child["filled_contracts"]) == D(target["filled_contracts"])
    fill = await conn.fetchrow(
        "SELECT deal_volume,strategy_fully_filled_order_complete "
        "FROM public.t100_live_order_fill_sets WHERE order_id=$1", result.order_id,
    )
    assert D(fill["deal_volume"]) == D(target["filled_contracts"])
    assert fill["strategy_fully_filled_order_complete"] is True
    accounting = await conn.fetchrow(
        "SELECT * FROM public.t100_v40_logical_accounting WHERE logical_id=$1",
        target["logical_id"],
    )
    assert accounting["funding_records"] == 1
    assert accounting["closed_contracts"] == accounting["entry_contracts"]
    assert result.accounting_status == "V40_ACCOUNTING_FINAL_RECORDED"
    # Verified close is idempotent and a restart cannot mint another close.
    again = await app.run_emergency_recovery(target["logical_id"])
    assert again.status == "V40_EMERGENCY_ALREADY_CLOSED_NO_POST"
    restarted = build(issue_test_permit)
    restarted.permit_provider = provider
    third = await restarted.run_emergency_recovery(target["logical_id"])
    assert third.status == "V40_EMERGENCY_ALREADY_CLOSED_NO_POST"
    assert third.accounting_status == "V40_ACCOUNTING_ALREADY_FINAL"
    assert len(close_posts(venue)) == 1
    claim = await conn.fetchrow(
        "SELECT approved_by,approval_reference,baseline_positions,baseline_stops "
        "FROM public.t100_v40_emergency_close_claims WHERE logical_id=$1",
        target["logical_id"],
    )
    assert claim["approved_by"] == "ACCOUNT_OWNER"
    assert claim["approval_reference"] == REFERENCE
    baseline_positions = claim["baseline_positions"]
    baseline_stops = claim["baseline_stops"]
    if type(baseline_positions) is str:
        baseline_positions = json.loads(baseline_positions)
    if type(baseline_stops) is str:
        baseline_stops = json.loads(baseline_stops)
    assert len(baseline_positions) == 4
    assert len(baseline_stops) > 0
    import asyncpg
    with pytest.raises(asyncpg.exceptions.PostgresError):
        await conn.execute(
            "UPDATE public.t100_v40_emergency_close_claims SET approved_by='OTHER' "
            "WHERE logical_id=$1", target["logical_id"],
        )


@pytest.mark.asyncio
async def test_partial_close_is_evidence_only_and_never_releases_slot(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    peers_before = peer_state(venue, target)
    venue.set_asks(target["symbol"], [("100.01", "5")])
    result = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert result.status == "V40_EMERGENCY_CLOSE_PARTIAL_NO_RETRY", result
    assert result.filled_contracts == D("5")
    assert result.slot_released is False
    assert peer_state(venue, target) == peers_before
    state = await app.executor.load(target["logical_id"])
    assert state["state"] == "REVIEW"
    child = await conn.fetchrow(
        "SELECT state,filled_contracts FROM public.t100_v40_child_orders "
        "WHERE external_oid=$1", result.close_external_oid,
    )
    assert child["state"] == "RECONCILED"
    assert D(child["filled_contracts"]) == D("5")
    fill = await conn.fetchrow(
        "SELECT deal_volume,strategy_fully_filled_order_complete "
        "FROM public.t100_live_order_fill_sets WHERE order_id=$1", result.order_id,
    )
    assert D(fill["deal_volume"]) == D("5")
    assert fill["strategy_fully_filled_order_complete"] is False
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_logical_accounting WHERE logical_id=$1",
        target["logical_id"],
    ) == 0
    again = await app.run_emergency_recovery(target["logical_id"])
    assert again.status == "V40_EMERGENCY_CLOSE_PARTIAL_NO_RETRY"
    assert len(close_posts(venue)) == 1


@pytest.mark.asyncio
async def test_timeout_after_execution_recovers_by_exact_oid_after_restart(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    peers_before = peer_state(venue, target)
    venue.inject("order/create", "timeout_after")
    venue.inject("v40x41c1", "http_500")
    result = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert result.status == "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY", result
    assert result.order_post_may_have_occurred is True
    assert peer_state(venue, target) == peers_before
    assert (await app.executor.load(target["logical_id"]))["state"] == "REVIEW"
    assert len(close_posts(venue)) == 1
    # The close did execute, but its ACK/read was unknown. A restarted worker
    # reconciles the SAME externalOid, never a second close order.
    restarted = build(issue_test_permit)
    restarted.permit_provider = provider
    recovered = await restarted.run_emergency_recovery(target["logical_id"])
    assert recovered.status == "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED", recovered
    assert recovered.unchanged_peer_count == 3
    assert peer_state(venue, target) == peers_before
    assert len(close_posts(venue)) == 1


@pytest.mark.asyncio
async def test_timeout_before_execution_never_retries_or_fills(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    venue.inject("order/create", "timeout_before")
    result = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert result.status == "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY", result
    assert len(venue.positions) == 4
    assert close_posts(venue) == []
    restarted = build(issue_test_permit)
    restarted.permit_provider = provider
    again = await restarted.run_emergency_recovery(target["logical_id"])
    assert again.status == "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY"
    assert close_posts(venue) == []
    assert len(venue.positions) == 4


@pytest.mark.asyncio
async def test_approval_and_peer_protection_are_mandatory_before_any_post(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    missing = await app.run_emergency_recovery(target["logical_id"])
    assert missing.status == "V40_EMERGENCY_APPROVAL_REQUIRED"
    assert close_posts(venue) == []
    bad = approval(app, target)
    bad = V40EmergencyApproval(
        logical_id=bad.logical_id, approved_by=bad.approved_by,
        approval_reference=bad.approval_reference,
        approved_at_ms=bad.approved_at_ms + 60000,
        review_reason=bad.review_reason,
    )
    invalid = await app.run_emergency_recovery(target["logical_id"], approval=bad)
    assert invalid.status == "V40_EMERGENCY_APPROVAL_INVALID"
    assert close_posts(venue) == []
    peer = next(p for p in venue.positions.values() if p.position_id != int(target["position_id"]))
    peer.hold_vol -= D("1")
    drift = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert drift.status == "V40_EMERGENCY_PEER_PROTECTION_UNVERIFIED_NO_CLOSE"
    assert close_posts(venue) == []
