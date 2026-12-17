"""Real-PostgreSQL four-slot emergency recovery through the isolated venue."""
from __future__ import annotations

import json
from decimal import Decimal as D

import pytest

from app import t100_live_authorization as authorization
from app.t100_v40_portfolio_emergency_recovery import (
    V40EmergencyApproval, V40ResidualApproval,
)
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


def residual_approval(app, target, previous, *, index, contracts):
    return V40ResidualApproval(
        logical_id=target["logical_id"],
        approved_by="ACCOUNT_OWNER",
        approval_reference=REFERENCE,
        approved_at_ms=app.executor.clock_ms(),
        review_reason=target["review_reason"],
        residual_index=index,
        residual_contracts=D(contracts),
        residual_of_order_id=previous.order_id,
    )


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


@pytest.mark.asyncio
async def test_fresh_application_acquires_lease_before_any_close(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    fresh = build(issue_test_permit)
    fresh.permit_provider = provider
    assert fresh.lease is None
    result = await fresh.run_emergency_recovery(
        target["logical_id"], approval=approval(fresh, target),
    )
    assert result.status == "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED", result
    assert fresh.lease is not None
    assert len(close_posts(venue)) == 1


@pytest.mark.asyncio
async def test_fresh_application_lease_conflict_blocks_close(world, monkeypatch):
    from app.t100_live_leader_fencing import LeaderLeaseHalted
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    fresh = build(issue_test_permit)
    fresh.permit_provider = provider
    async def held(_holder):
        raise LeaderLeaseHalted("other-holder")
    fresh.leases.acquire = held
    result = await fresh.run_emergency_recovery(
        target["logical_id"], approval=approval(fresh, target),
    )
    assert result.status == "V40_APP_LEADER_LEASE_HELD"
    assert fresh.lease is None
    assert close_posts(venue) == []


@pytest.mark.asyncio
async def test_finalization_failure_leaves_review_and_slot_intact(world, monkeypatch):
    from app.t100_v40_logical_accounting import V40LogicalAccountingHalted
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    async def fail(*_args, **_kwargs):
        raise V40LogicalAccountingHalted("TEST_ACCOUNTING_COMMIT_FAILURE")
    app.accounting._persist_funding = fail
    result = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert result.status == "V40_EMERGENCY_RECOVERY_UNVERIFIED_NO_RETRY", result
    assert result.slot_released is False
    state = await app.executor.load(target["logical_id"])
    assert state["state"] == "REVIEW"
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_logical_accounting WHERE logical_id=$1",
        target["logical_id"],
    ) == 0
    # No close was repeated: a fresh worker can finish only after the venue
    # evidence and the atomic accounting transaction both verify.
    restarted = build(issue_test_permit)
    restarted.permit_provider = provider
    recovered = await restarted.run_emergency_recovery(target["logical_id"])
    assert recovered.status == "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED", recovered
    assert recovered.slot_released is True
    assert len(close_posts(venue)) == 1


@pytest.mark.asyncio
async def test_residual_close_requires_new_exact_supervision(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    venue.set_asks(target["symbol"], [("100.01", "5")])
    partial = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert partial.status == "V40_EMERGENCY_CLOSE_PARTIAL_NO_RETRY"
    assert partial.filled_contracts == D("5")
    missing = await app.run_emergency_residual(target["logical_id"])
    assert missing.status == "V40_EMERGENCY_RESIDUAL_APPROVAL_REQUIRED"
    assert len(close_posts(venue)) == 1
    wrong = residual_approval(app, target, partial, index=1, contracts="44")
    rejected = await app.run_emergency_residual(target["logical_id"], approval=wrong)
    assert rejected.status == "V40_EMERGENCY_RESIDUAL_APPROVAL_INVALID"
    assert len(close_posts(venue)) == 1
    approved = residual_approval(app, target, partial, index=1, contracts="45")
    venue.set_asks(target["symbol"], [("100.01", "45")])
    recovered = await app.run_emergency_residual(target["logical_id"], approval=approved)
    assert recovered.status == "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED", recovered
    assert recovered.unchanged_peer_count == 3
    assert recovered.slot_released is True
    kinds = await conn.fetch(
        "SELECT exit_kind,state FROM public.t100_v40_child_orders "
        "WHERE logical_id=$1 AND purpose='EXIT' ORDER BY child_index",
        target["logical_id"],
    )
    assert [r["exit_kind"] for r in kinds] == ["emergency_close", "emergency_residual"]
    assert all(r["state"] == "RECONCILED" for r in kinds)
    assert len(close_posts(venue)) == 2
    again = await app.run_emergency_residual(target["logical_id"])
    assert again.status == "V40_EMERGENCY_ALREADY_CLOSED_NO_POST"
    assert len(close_posts(venue)) == 2


@pytest.mark.asyncio
async def test_second_residual_partial_needs_another_explicit_approval(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    venue.set_asks(target["symbol"], [("100.01", "5")])
    partial = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert partial.status == "V40_EMERGENCY_CLOSE_PARTIAL_NO_RETRY"
    first = residual_approval(app, target, partial, index=1, contracts="45")
    venue.set_asks(target["symbol"], [("100.01", "5")])
    second = await app.run_emergency_residual(target["logical_id"], approval=first)
    assert second.status == "V40_EMERGENCY_RESIDUAL_PARTIAL_NO_RETRY", second
    assert second.filled_contracts == D("5")
    assert (await app.executor.load(target["logical_id"]))["state"] == "REVIEW"
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_logical_accounting WHERE logical_id=$1",
        target["logical_id"],
    ) == 0
    # Reconciling the same residual order never creates a third close by itself.
    repeated = await app.run_emergency_residual(target["logical_id"])
    assert repeated.status == "V40_EMERGENCY_RESIDUAL_PARTIAL_NO_RETRY"
    assert len(close_posts(venue)) == 2
    final = residual_approval(app, target, second, index=2, contracts="40")
    venue.set_asks(target["symbol"], [("100.01", "40")])
    recovered = await app.run_emergency_residual(target["logical_id"], approval=final)
    assert recovered.status == "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED", recovered
    assert recovered.slot_released is True
    assert len(close_posts(venue)) == 3


@pytest.mark.asyncio
async def test_restart_reconciliation_still_requires_current_authorization(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    venue.inject("order/create", "timeout_after")
    venue.inject("v40x41c1", "http_500")
    result = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert result.status == "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY"
    class Unavailable:
        async def emergency_recovery_permit(self, *_args, **_kwargs):
            return None
    restarted = build(issue_test_permit)
    restarted.permit_provider = Unavailable()
    blocked = await restarted.run_emergency_recovery(target["logical_id"])
    assert blocked.status == "V40_EMERGENCY_PERMIT_UNAVAILABLE"
    assert (await restarted.executor.load(target["logical_id"]))["state"] == "REVIEW"
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_logical_accounting WHERE logical_id=$1",
        target["logical_id"],
    ) == 0
    assert len(close_posts(venue)) == 1
    restarted.permit_provider = provider
    recovered = await restarted.run_emergency_recovery(target["logical_id"])
    assert recovered.status == "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED", recovered
    assert len(close_posts(venue)) == 1


@pytest.mark.asyncio
async def test_unresolved_residual_blocks_any_new_approval(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    venue.set_asks(target["symbol"], [("100.01", "5")])
    partial = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert partial.status == "V40_EMERGENCY_CLOSE_PARTIAL_NO_RETRY"
    first = residual_approval(app, target, partial, index=1, contracts="45")
    # The residual POST is ambiguous before execution and its readback fails.
    venue.inject("order/create", "timeout_before")
    venue.inject("v40x41c2", "http_500")
    ambiguous = await app.run_emergency_residual(target["logical_id"], approval=first)
    assert ambiguous.status == "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY", ambiguous
    children = await conn.fetch(
        "SELECT exit_kind,state FROM public.t100_v40_child_orders "
        "WHERE logical_id=$1 AND purpose='EXIT' ORDER BY child_index",
        target["logical_id"],
    )
    assert [r["state"] for r in children] == ["RECONCILED", "UNKNOWN"]
    # Another approval must not resurrect the older partial while the newer
    # emergency order is unresolved. Only that exact OID can be reconciled.
    another = residual_approval(app, target, ambiguous, index=2, contracts="45")
    blocked = await app.run_emergency_residual(target["logical_id"], approval=another)
    assert blocked.status == "V40_EMERGENCY_RESIDUAL_UNRESOLVED_ORDER", blocked
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_emergency_residual_claims "
        "WHERE logical_id=$1", target["logical_id"],
    ) == 1
    assert len(close_posts(venue)) == 1
    repeated = await app.run_emergency_residual(target["logical_id"])
    assert repeated.status == "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY"
    assert len(close_posts(venue)) == 1
    assert await conn.fetchval(
        "SELECT count(*) FROM public.t100_v40_child_orders "
        "WHERE logical_id=$1 AND purpose='EXIT'", target["logical_id"],
    ) == 2


@pytest.mark.asyncio
async def test_restart_identity_drift_blocks_reconciliation(world, monkeypatch):
    venue, build, clock, conn, notices = world
    app, target, provider = await four_review(world, monkeypatch)
    venue.inject("order/create", "timeout_after")
    venue.inject("v40x41c1", "http_500")
    result = await app.run_emergency_recovery(
        target["logical_id"], approval=approval(app, target),
    )
    assert result.status == "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY"
    restarted = build(issue_test_permit)
    restarted.permit_provider = provider
    async def drift():
        return False
    restarted._bound = drift
    blocked = await restarted.run_emergency_recovery(target["logical_id"])
    assert blocked.status == "V40_EMERGENCY_ACCOUNT_IDENTITY_DRIFT"
    assert (await restarted.executor.load(target["logical_id"]))["state"] == "REVIEW"
    assert len(close_posts(venue)) == 1
