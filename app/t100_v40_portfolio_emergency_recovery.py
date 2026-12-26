"""Four-slot REVIEW emergency close and verified finalization.

This is a separate, explicitly owner-approved, risk-reducing recovery action;
it is not a normal management cycle or an emergency-outcome certificate.

Safety properties:
* one deterministic externalOid and one immutable claim per logical position;
* claim + SUBMITTING child commit before any possible POST, with the exact
  pre-close peer baseline needed after a restart;
* at most one close POST, exact position ID and no retry after an error,
  timeout, cancellation, partial fill or ambiguous result;
* partial fills are durable evidence only and never release the slot;
* finalization requires exact order/deals, terminal closed-position and funding
  evidence, unchanged peers, then CLOSED state and atomic final accounting.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal as D
from typing import Any

from app.t100_live_fill_ledger import (
    PostgresVerifiedFillLedger,
    build_verified_order_fill_set,
)
from app.t100_live_four_slot_reservations import ACCOUNT_LOCK_SQL
from app.t100_v40_logical_position import assess_protection
from app.t100_v40_logical_position_executor import ORDER_PATH
from app.t100_v40_portfolio_emergency_observation import compare_emergency_inventory


class V40EmergencyRecoveryHalted(RuntimeError):
    """Fixed, nonsecret recovery status only."""


@dataclass(frozen=True)
class V40EmergencyApproval:
    logical_id: str
    approved_by: str
    approval_reference: str
    approved_at_ms: int
    review_reason: str


@dataclass(frozen=True)
class V40ResidualApproval:
    """New, separately supervised residual attempt, never a blind retry."""
    logical_id: str
    approved_by: str
    approval_reference: str
    approved_at_ms: int
    review_reason: str
    residual_index: int
    residual_contracts: D
    residual_of_order_id: str


@dataclass(frozen=True)
class V40EmergencyRecoveryResult:
    status: str
    logical_id: str
    state: str
    close_external_oid: str | None = None
    order_id: str | None = None
    filled_contracts: D = D(0)
    unchanged_peer_count: int = 0
    accounting_status: str | None = None
    slot_released: bool = False
    order_post_may_have_occurred: bool = False
    further_close_post_allowed: bool = False
    live_authorization: bool = False


class V40PortfolioEmergencyRecovery:
    """One owner-approved close and GET-only completion for one REVIEW row."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.executor = app.executor
        self.probe = app.probe
        self.accounting = app.accounting
        self._posted = False

    # ------------------------------------------------------------------
    # Small result/SQL helpers
    # ------------------------------------------------------------------
    def _result(self, status: str, state: dict[str, Any], **kwargs: Any) -> V40EmergencyRecoveryResult:
        claim = kwargs.pop("claim", None)
        return V40EmergencyRecoveryResult(
            status=status,
            logical_id=state["logical_id"],
            state=state["state"],
            order_post_may_have_occurred=self._posted or bool(claim),
            **kwargs,
        )

    async def _row(self, sql: str, *args: Any) -> Any:
        async with self.executor.pool.acquire() as conn:
            async with conn.transaction():
                await self.executor._verified(conn)
                return await conn.fetchrow(sql, *args)

    async def _claim(self, logical_id: str) -> dict[str, Any] | None:
        row = await self._row(
            "SELECT * FROM public.t100_v40_emergency_close_claims WHERE logical_id=$1",
            logical_id,
        )
        return dict(row) if row is not None else None

    @staticmethod
    def _baseline(claim: dict[str, Any]) -> tuple[list, list]:
        positions, stops = claim["baseline_positions"], claim["baseline_stops"]
        if type(positions) is str:
            positions = json.loads(positions)
        if type(stops) is str:
            stops = json.loads(stops)
        if type(positions) is not list or type(stops) is not list:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_BASELINE_INVALID")
        return positions, stops

    @staticmethod
    def _critical_positions(rows: list) -> list[tuple]:
        return sorted(
            (
                str(row.get("positionId")), row.get("symbol"),
                str(row.get("holdVol")), row.get("positionType"),
                row.get("openType"), row.get("state"), row.get("leverage"),
                str(row.get("frozenVol")),
            ) for row in rows
        )

    @staticmethod
    def _critical_stops(rows: list) -> list[tuple]:
        return sorted(
            (
                str(row.get("id")), str(row.get("positionId")), row.get("symbol"),
                str(row.get("vol")), str(row.get("stopLossPrice")), row.get("state"),
            ) for row in rows
        )

    # ------------------------------------------------------------------
    # Exact pre-close baseline and owner approval
    # ------------------------------------------------------------------
    async def _capture_baseline(self, state: dict[str, Any]) -> dict[str, Any]:
        logicals = await self.app._logicals()
        positions = await self.probe.raw_open_positions()
        stops = await self.probe.raw_open_stops()
        counts = await self.probe.raw_open_order_counts()
        ids = [str(row.get("positionId")) for row in positions]
        expected = {str(row["position_id"]): row["symbol"] for row in logicals}
        if (
            len(logicals) < 1 or len(logicals) > 4
            or any(not row.get("position_id") for row in logicals)
            or len(ids) != len(set(ids)) or set(ids) != set(expected)
            or len(positions) != len(logicals)
            or counts.get("sumCount") != sum(s.get("state") == 1 for s in stops)
            or counts.get("stopOrderCount") != counts["sumCount"]
            or any(counts.get(k) != 0 for k in (
                "limitOrderCount", "planOrderCount", "trackOrderCount",
            ))
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_BASELINE_INVENTORY_UNVERIFIED")
        for row in logicals:
            position = next(
                p for p in positions if str(p.get("positionId")) == str(row["position_id"])
            )
            protection = assess_protection(
                position=position, stops=stops, symbol=row["symbol"],
                logical_stop_price=D(row["native_stop_price"]),
            )
            if row["logical_id"] == state["logical_id"]:
                if protection.protected:
                    raise V40EmergencyRecoveryHalted(
                        "V40_EMERGENCY_TARGET_ALREADY_PROTECTED_NO_CLOSE"
                    )
            elif not protection.protected:
                raise V40EmergencyRecoveryHalted(
                    "V40_EMERGENCY_PEER_PROTECTION_UNVERIFIED_NO_CLOSE"
                )
        return {"positions": positions, "stops": stops}

    def _validate_approval(
        self, state: dict[str, Any], approval: V40EmergencyApproval,
    ) -> None:
        now = self.executor.clock_ms()
        if (
            type(approval) is not V40EmergencyApproval
            or approval.logical_id != state["logical_id"]
            or approval.approved_by != "ACCOUNT_OWNER"
            or type(approval.approval_reference) is not str
            or re.fullmatch(r"[a-f0-9]{64}", approval.approval_reference) is None
            or type(approval.approved_at_ms) is not int
            or approval.approved_at_ms <= 0
            or approval.approved_at_ms > now + 5000
            or now - approval.approved_at_ms > 900000
            or approval.review_reason != state["review_reason"]
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_APPROVAL_INVALID")

    async def _create_claim(
        self, state: dict[str, Any], baseline: dict[str, Any], approval: V40EmergencyApproval,
    ) -> dict[str, Any]:
        self._validate_approval(state, approval)
        index = 1 + sum(1 for c in state["children"] if c["purpose"] == "EXIT")
        close_oid = f"v40x{state['signal_id']}c{index}"
        async with self.executor.pool.acquire() as conn:
            async with conn.transaction(isolation="serializable"):
                await self.executor._verified(conn)
                await conn.fetchval(ACCOUNT_LOCK_SQL)
                current = await conn.fetchrow(
                    "SELECT state,position_id,symbol,filled_contracts,review_reason "
                    "FROM public.t100_v40_logical_positions WHERE logical_id=$1 FOR UPDATE",
                    state["logical_id"],
                )
                if (
                    current is None or current["state"] != "REVIEW"
                    or str(current["position_id"]) != str(state["position_id"])
                    or current["symbol"] != state["symbol"]
                    or D(current["filled_contracts"]) != D(state["filled_contracts"])
                    or current["review_reason"] != state["review_reason"]
                ):
                    raise V40EmergencyRecoveryHalted("V40_EMERGENCY_CLAIM_TARGET_DRIFT")
                await conn.execute(
                    "INSERT INTO public.t100_v40_emergency_close_claims "
                    "(logical_id,position_id,close_external_oid,approved_by,"
                    "approval_reference,approved_at_ms,review_reason,"
                    "baseline_positions,baseline_stops) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb)",
                    state["logical_id"], str(state["position_id"]), close_oid,
                    approval.approved_by, approval.approval_reference,
                    approval.approved_at_ms, approval.review_reason,
                    json.dumps(baseline["positions"], default=str),
                    json.dumps(baseline["stops"], default=str),
                )
                await conn.execute(
                    "INSERT INTO public.t100_v40_child_orders "
                    "(external_oid,logical_id,purpose,child_index,planned_contracts,"
                    "state,bar_open_ts,exit_kind) "
                    "VALUES ($1,$2,'EXIT',$3,$4,'SUBMITTING',$5,'emergency_close')",
                    close_oid, state["logical_id"], index,
                    D(state["filled_contracts"]), self.executor.bar_open_ts(),
                )
        claim = await self._claim(state["logical_id"])
        if claim is None or claim["close_external_oid"] != close_oid:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_CLAIM_COMMIT_UNCERTAIN")
        return claim

    # ------------------------------------------------------------------
    # One exact POST, then exact order/deal reconciliation
    # ------------------------------------------------------------------
    async def _require_authorization(self, state: dict[str, Any], claim: dict[str, Any]) -> None:
        """Recheck identity/ownership/authorization on every recovery path."""
        if not await self.app._bound():
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_ACCOUNT_IDENTITY_DRIFT")
        await self.app._fence()
        legacy = await self.app.legacy_recovery.inspect(
            integrated_open_positions=await self.executor.open_slots_in_use(),
        )
        if legacy.verified is not True:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_LEGACY_RECOVERY_REQUIRED")
        provider = self.app.permit_provider
        if not callable(getattr(provider, "emergency_recovery_permit", None)):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_PERMIT_UNAVAILABLE")
        permit = await provider.emergency_recovery_permit(
            state["signal_id"], state["symbol"],
            account_ownership_verified=True,
            legacy_recovery_verified=True,
            emergency_recovery_target_and_approval_verified=True,
        )
        if permit is None:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_PERMIT_UNAVAILABLE")
        before_positions, before_stops = self._baseline(claim)
        positions = await self.probe.raw_open_positions()
        stops = await self.probe.raw_open_stops()
        counts = await self.probe.raw_open_order_counts()
        logicals = await self.app._logicals()
        expected = {str(row["position_id"]): row["symbol"] for row in logicals}
        target = str(state["position_id"])
        if (
            any(str(p.get("positionId")) not in expected
                or p.get("symbol") != expected[str(p.get("positionId"))]
                for p in positions)
            or any(str(s.get("positionId")) not in expected
                   or s.get("symbol") != expected[str(s.get("positionId"))]
                   for s in stops if s.get("state") == 1)
            or counts.get("sumCount") != sum(s.get("state") == 1 for s in stops)
            or counts.get("stopOrderCount") != counts["sumCount"]
            or any(counts.get(k) != 0 for k in (
                "limitOrderCount", "planOrderCount", "trackOrderCount",
            ))
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_OWNERSHIP_DRIFT")
        if (
            self._critical_positions(
                [p for p in positions if str(p.get("positionId")) != target]
            ) != self._critical_positions(
                [p for p in before_positions if str(p.get("positionId")) != target]
            )
            or self._critical_stops(
                [s for s in stops if str(s.get("positionId")) != target]
            ) != self._critical_stops(
                [s for s in before_stops if str(s.get("positionId")) != target]
            )
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_PEER_DRIFT")

    async def _prepost_and_post(
        self, state: dict[str, Any], claim: dict[str, Any], quantity: D,
    ) -> None:
        if not await self.app._bound():
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_ACCOUNT_IDENTITY_DRIFT")
        await self.app._fence()
        legacy = await self.app.legacy_recovery.inspect(
            integrated_open_positions=await self.executor.open_slots_in_use(),
        )
        if legacy.verified is not True:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_LEGACY_RECOVERY_REQUIRED")
        provider = self.app.permit_provider
        if not callable(getattr(provider, "emergency_recovery_permit", None)):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_PERMIT_UNAVAILABLE")
        permit = await provider.emergency_recovery_permit(
            state["signal_id"], state["symbol"],
            account_ownership_verified=True,
            legacy_recovery_verified=True,
            emergency_recovery_target_and_approval_verified=True,
        )
        if permit is None:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_PERMIT_UNAVAILABLE")
        before_positions, before_stops = self._baseline(claim)
        current_positions = await self.probe.raw_open_positions()
        current_stops = await self.probe.raw_open_stops()
        if (
            self._critical_positions(current_positions) != self._critical_positions(before_positions)
            or self._critical_stops(current_stops) != self._critical_stops(before_stops)
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_PREPOST_INVENTORY_DRIFT")
        position = next(
            (p for p in await self.probe.raw_open_positions(state["symbol"])
             if str(p.get("positionId")) == str(state["position_id"])), None,
        )
        if (
            position is None
            or D(str(position["holdVol"])) != quantity
            or position.get("positionType") != 2
            or position.get("openType") != 2
            or position.get("state") != 1
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_PREPOST_POSITION_DRIFT")
        reference = await self.app._fair(state["symbol"])
        self._posted = True
        try:
            await self.executor._post(ORDER_PATH, {
                "symbol": state["symbol"],
                "price": format(reference, "f"),
                "vol": format(quantity, "f"),
                "leverage": int(position["leverage"]),
                "side": 2,
                "type": 5,
                "openType": 2,
                "positionMode": 1,
                "positionId": int(state["position_id"]),
                "externalOid": claim["close_external_oid"],
            })
        except Exception:
            # The close may have executed. Never issue a second POST; exact
            # externalOid reconciliation below decides the outcome.
            return

    async def _reconcile_order(
        self, state: dict[str, Any], claim: dict[str, Any],
    ) -> dict[str, Any]:
        child = next(
            (c for c in state["children"]
             if c["external_oid"] == claim["close_external_oid"]),
            None,
        )
        if child is None or child["exit_kind"] not in ("emergency_close", "emergency_residual"):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_CHILD_IDENTITY_INVALID")
        planned = D(child["planned_contracts"])
        try:
            order = await self.executor._order_outcome(
                state["symbol"], claim["close_external_oid"], side=2,
            )
        except Exception:
            order = None
        if order is None:
            if child["state"] == "SUBMITTING":
                await self.executor._execute(
                    "UPDATE public.t100_v40_child_orders SET state='UNKNOWN', "
                    "updated_at=now() WHERE external_oid=$1",
                    claim["close_external_oid"],
                )
            return {"status": "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY"}
        if order.get("state") not in (3, 4, 5):
            return {"status": "V40_EMERGENCY_CLOSE_PENDING_NO_RETRY"}
        if (
            str(order.get("positionId")) != str(state["position_id"])
            or order.get("symbol") != state["symbol"]
            or order.get("side") != 2
            or order.get("orderType") != 5
            or order.get("openType") != 2
            or order.get("positionMode") != 1
            or order.get("errorCode") != 0
            or order.get("feeCurrency") != "USDT"
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_CLOSE_IDENTITY_MISMATCH")
        filled = D(str(order.get("dealVol") or 0))
        if filled < 0 or filled > planned:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_CLOSE_OVERFILLED")
        if child["state"] in ("SUBMITTING", "UNKNOWN"):
            filled = await self.executor._reconcile_child(
                state["symbol"], claim["close_external_oid"], side=2, planned=planned,
            )
            if filled is None:
                return {"status": "V40_EMERGENCY_OUTCOME_UNKNOWN_NO_RETRY"}
        elif D(child["filled_contracts"]) != filled:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_CLOSE_FILL_DRIFT")
        if filled == 0:
            return {"status": "V40_EMERGENCY_CLOSE_NOT_FILLED_NO_RETRY"}
        deals = await self.probe.raw_order_deal_details(str(order["orderId"]))
        fill_set = build_verified_order_fill_set(
            order_id=str(order["orderId"]), order=order, fills=deals,
            require_strategy_fully_filled=(filled == planned),
        )
        if (
            fill_set.deal_volume != filled
            or fill_set.position_id != str(state["position_id"])
            or fill_set.symbol != state["symbol"]
            or fill_set.side != "CLOSE_SHORT"
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_CLOSE_FILL_SET_MISMATCH")
        await PostgresVerifiedFillLedger(self.executor.pool).persist(fill_set)
        if filled < planned:
            return {
                "status": "V40_EMERGENCY_CLOSE_PARTIAL_NO_RETRY",
                "order": order, "fill_set": fill_set,
            }
        return {
            "status": "FULL", "order": order, "fill_set": fill_set,
        }

    # ------------------------------------------------------------------
    # Verified finalization: unchanged peers + funding + consistent slot
    # ------------------------------------------------------------------
    async def _finalize(
        self, state: dict[str, Any], claim: dict[str, Any], order: dict[str, Any],
    ) -> V40EmergencyRecoveryResult:
        logicals = await self.app._logicals()
        before_positions, before_stops = self._baseline(claim)
        after_positions = await self.probe.raw_open_positions()
        after_stops = await self.probe.raw_open_stops()
        counts = await self.probe.raw_open_order_counts()
        observed = compare_emergency_inventory(
            target_position_id=str(state["position_id"]),
            ledger_position_ids=tuple(sorted(
                str(row["position_id"]) for row in logicals
            )),
            before_positions=before_positions, before_stops=before_stops,
            after_positions=after_positions, after_stops=after_stops,
        )
        if (
            not observed.target_absent_observed
            or counts.get("sumCount") != sum(s.get("state") == 1 for s in after_stops)
            or counts.get("stopOrderCount") != counts["sumCount"]
            or any(counts.get(k) != 0 for k in (
                "limitOrderCount", "planOrderCount", "trackOrderCount",
            ))
        ):
            return self._result(
                "V40_EMERGENCY_FINAL_INVENTORY_UNVERIFIED_NO_RETRY", state,
                close_external_oid=claim["close_external_oid"],
                order_id=str(order["orderId"]), claim=claim,
            )
        record = await self.accounting._closed_record(state)
        from app.t100_v40_logical_accounting import validate_closed_position_record
        validate_closed_position_record(state, record)
        funding = await self.accounting.collect_funding(
            str(state["position_id"]), state["symbol"],
        )
        total = sum((D(str(row["funding"])) for row in funding), D(0))
        if abs(total - D(str(record["holdFee"]))) > D("0.00000001"):
            return self._result(
                "V40_EMERGENCY_FUNDING_MISMATCH_NO_RETRY", state,
                close_external_oid=claim["close_external_oid"],
                order_id=str(order["orderId"]), claim=claim,
            )
        accounting_status = await self.accounting.finalize_emergency_close(state)
        state = await self.executor.load(state["logical_id"])
        return self._result(
            "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED", state,
            close_external_oid=claim["close_external_oid"],
            order_id=str(order["orderId"]),
            filled_contracts=D(state["filled_contracts"]),
            unchanged_peer_count=observed.unchanged_peer_count,
            accounting_status=accounting_status,
            slot_released=True,
        )

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    async def recover(
        self, logical_id: str, *, approval: V40EmergencyApproval | None = None,
    ) -> V40EmergencyRecoveryResult:
        self._posted = False
        state = await self.executor.load(logical_id)
        if self.app.lease is None:
            # A standalone --emergency-recover invocation has not run any
            # normal cycle, so it must acquire the same leader lease itself.
            from app.t100_live_leader_fencing import LeaderLeaseHalted
            try:
                self.app.lease = await self.app.leases.acquire(self.app.holder_id)
            except LeaderLeaseHalted:
                self.app.lease = None
                return self._result("V40_APP_LEADER_LEASE_HELD", state)
        if state["state"] == "CLOSED":
            try:
                status = await self.accounting.finalize(state)
            except Exception:
                return self._result(
                    "V40_EMERGENCY_ALREADY_CLOSED_ACCOUNTING_UNVERIFIED_NO_RETRY",
                    state,
                )
            return self._result(
                "V40_EMERGENCY_ALREADY_CLOSED_NO_POST", state,
                accounting_status=status, slot_released=True,
            )
        if state["state"] != "REVIEW":
            return self._result("V40_EMERGENCY_TARGET_NOT_IN_REVIEW", state)
        claim = await self._claim(logical_id)
        try:
            if claim is None:
                if approval is None:
                    return self._result("V40_EMERGENCY_APPROVAL_REQUIRED", state)
                baseline = await self._capture_baseline(state)
                claim = await self._create_claim(state, baseline, approval)
                await self._prepost_and_post(state, claim, D(state["filled_contracts"]))
            state = await self.executor.load(logical_id)
            await self._require_authorization(state, claim)
            reconciliation = await self._reconcile_order(state, claim)
            if reconciliation["status"] != "FULL":
                return self._result(
                    reconciliation["status"], state,
                    close_external_oid=claim["close_external_oid"],
                    order_id=(reconciliation.get("order") or {}).get("orderId"),
                    filled_contracts=D(str(
                        (reconciliation.get("order") or {}).get("dealVol") or 0
                    )),
                    claim=claim,
                )
            return await self._finalize(state, claim, reconciliation["order"])
        except V40EmergencyRecoveryHalted as error:
            return self._result(str(error), state, claim=claim)
        except Exception:
            return self._result(
                "V40_EMERGENCY_RECOVERY_UNVERIFIED_NO_RETRY", state, claim=claim,
            )
    async def _residual_claim(self, logical_id: str, residual_index: int) -> dict[str, Any] | None:
        row = await self._row(
            "SELECT * FROM public.t100_v40_emergency_residual_claims "
            "WHERE logical_id=$1 AND residual_index=$2",
            logical_id, residual_index,
        )
        return dict(row) if row is not None else None

    async def _latest_residual_claim(self, logical_id: str) -> dict[str, Any] | None:
        row = await self._row(
            "SELECT * FROM public.t100_v40_emergency_residual_claims "
            "WHERE logical_id=$1 ORDER BY residual_index DESC LIMIT 1",
            logical_id,
        )
        return dict(row) if row is not None else None

    def _validate_residual_approval(
        self, state: dict[str, Any], approval: V40ResidualApproval,
        residual: D, previous_order: dict[str, Any], expected_index: int,
    ) -> None:
        now = self.executor.clock_ms()
        if (
            type(approval) is not V40ResidualApproval
            or approval.logical_id != state["logical_id"]
            or approval.approved_by != "ACCOUNT_OWNER"
            or type(approval.approval_reference) is not str
            or re.fullmatch(r"[a-f0-9]{64}", approval.approval_reference) is None
            or type(approval.approved_at_ms) is not int
            or approval.approved_at_ms <= 0
            or approval.approved_at_ms > now + 5000
            or now - approval.approved_at_ms > 900000
            or approval.review_reason != state["review_reason"]
            or approval.residual_index != expected_index
            or approval.residual_contracts != residual
            or approval.residual_of_order_id != str(previous_order["orderId"])
        ):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_RESIDUAL_APPROVAL_INVALID")

    async def _create_residual_claim(
        self, state: dict[str, Any], baseline: dict[str, Any], approval: V40ResidualApproval,
    ) -> dict[str, Any]:
        latest_emergency = next(
            (c for c in reversed(state["children"])
             if c["purpose"] == "EXIT"
             and c["exit_kind"] in ("emergency_close", "emergency_residual")),
            None,
        )
        if (
            latest_emergency is not None
            and latest_emergency["state"] in ("SUBMITTING", "UNKNOWN")
        ):
            # An older RECONCILED partial must never be used to bypass a newer
            # ambiguous order. Resolve that exact order by its OID first.
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_RESIDUAL_UNRESOLVED_ORDER")
        previous = next(
            (c for c in reversed(state["children"])
             if c["purpose"] == "EXIT"
             and c["exit_kind"] in ("emergency_close", "emergency_residual")
             and c["state"] == "RECONCILED"
             and D(c["filled_contracts"]) < D(c["planned_contracts"])),
            None,
        )
        if previous is None:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_RESIDUAL_PRIOR_PARTIAL_UNVERIFIED")
        previous_order = await self.executor._order_outcome(
            state["symbol"], previous["external_oid"], side=2,
        )
        if previous_order is None or previous_order.get("state") not in (3, 4, 5):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_RESIDUAL_PRIOR_PARTIAL_UNVERIFIED")
        filled = D(str(previous_order.get("dealVol") or 0))
        if filled != D(previous["filled_contracts"]):
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_RESIDUAL_PRIOR_FILL_DRIFT")
        residual = D(previous["planned_contracts"]) - filled
        position = next(
            (p for p in await self.probe.raw_open_positions(state["symbol"])
             if str(p.get("positionId")) == str(state["position_id"])), None,
        )
        if position is None or D(str(position["holdVol"])) != residual:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_RESIDUAL_QUANTITY_MISMATCH")
        async with self.executor.pool.acquire() as conn:
            async with conn.transaction(isolation="serializable"):
                await self.executor._verified(conn)
                await conn.fetchval(ACCOUNT_LOCK_SQL)
                expected_index = 1 + await conn.fetchval(
                    "SELECT count(*) FROM public.t100_v40_emergency_residual_claims "
                    "WHERE logical_id=$1", state["logical_id"],
                )
                self._validate_residual_approval(
                    state, approval, residual, previous_order, expected_index,
                )
                index = 1 + sum(1 for c in state["children"] if c["purpose"] == "EXIT")
                close_oid = f"v40x{state['signal_id']}c{index}"
                await conn.execute(
                    "INSERT INTO public.t100_v40_emergency_residual_claims "
                    "(logical_id,residual_index,position_id,close_external_oid,"
                    "residual_of_order_id,residual_contracts,approved_by,"
                    "approval_reference,approved_at_ms,review_reason,"
                    "baseline_positions,baseline_stops) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12::jsonb)",
                    state["logical_id"], expected_index, str(state["position_id"]),
                    close_oid, str(previous_order["orderId"]), residual,
                    approval.approved_by, approval.approval_reference,
                    approval.approved_at_ms, approval.review_reason,
                    json.dumps(baseline["positions"], default=str),
                    json.dumps(baseline["stops"], default=str),
                )
                await conn.execute(
                    "INSERT INTO public.t100_v40_child_orders "
                    "(external_oid,logical_id,purpose,child_index,planned_contracts,"
                    "state,bar_open_ts,exit_kind) "
                    "VALUES ($1,$2,'EXIT',$3,$4,'SUBMITTING',$5,'emergency_residual')",
                    close_oid, state["logical_id"], index, residual,
                    self.executor.bar_open_ts(),
                )
        claim = await self._residual_claim(state["logical_id"], expected_index)
        if claim is None or claim["close_external_oid"] != close_oid:
            raise V40EmergencyRecoveryHalted("V40_EMERGENCY_RESIDUAL_CLAIM_UNCERTAIN")
        return claim

    async def recover_residual(
        self, logical_id: str, *, approval: V40ResidualApproval | None = None,
    ) -> V40EmergencyRecoveryResult:
        """Close a residual only under new exact supervision, never blindly."""
        self._posted = False
        state = await self.executor.load(logical_id)
        if self.app.lease is None:
            from app.t100_live_leader_fencing import LeaderLeaseHalted
            try:
                self.app.lease = await self.app.leases.acquire(self.app.holder_id)
            except LeaderLeaseHalted:
                self.app.lease = None
                return self._result("V40_APP_LEADER_LEASE_HELD", state)
        if state["state"] == "CLOSED":
            try:
                status = await self.accounting.finalize(state)
            except Exception:
                return self._result(
                    "V40_EMERGENCY_ALREADY_CLOSED_ACCOUNTING_UNVERIFIED_NO_RETRY",
                    state,
                )
            return self._result(
                "V40_EMERGENCY_ALREADY_CLOSED_NO_POST", state,
                accounting_status=status, slot_released=True,
            )
        if state["state"] != "REVIEW":
            return self._result("V40_EMERGENCY_TARGET_NOT_IN_REVIEW", state)
        try:
            if approval is None:
                claim = await self._latest_residual_claim(logical_id)
                if claim is None:
                    return self._result("V40_EMERGENCY_RESIDUAL_APPROVAL_REQUIRED", state)
            else:
                claim = await self._residual_claim(logical_id, approval.residual_index)
                if claim is None:
                    baseline = await self._capture_baseline(state)
                    claim = await self._create_residual_claim(state, baseline, approval)
                    await self._prepost_and_post(
                        state, claim, D(claim["residual_contracts"]),
                    )
            state = await self.executor.load(logical_id)
            await self._require_authorization(state, claim)
            reconciliation = await self._reconcile_order(state, claim)
            if reconciliation["status"] != "FULL":
                status = reconciliation["status"]
                if status == "V40_EMERGENCY_CLOSE_PARTIAL_NO_RETRY":
                    status = "V40_EMERGENCY_RESIDUAL_PARTIAL_NO_RETRY"
                return self._result(
                    status, state,
                    close_external_oid=claim["close_external_oid"],
                    order_id=(reconciliation.get("order") or {}).get("orderId"),
                    filled_contracts=D(str(
                        (reconciliation.get("order") or {}).get("dealVol") or 0
                    )),
                    claim=claim,
                )
            return await self._finalize(state, claim, reconciliation["order"])
        except V40EmergencyRecoveryHalted as error:
            return self._result(str(error), state, claim=claim)
        except Exception:
            return self._result(
                "V40_EMERGENCY_RECOVERY_UNVERIFIED_NO_RETRY", state, claim=claim,
            )


async def run_application_emergency_recovery(
    env: dict[str, str], *, logical_id: str,
    approval_reference: str | None = None,
    approved_at_ms: int | None = None,
    residual_approval: V40ResidualApproval | None = None,
) -> dict[str, Any]:
    """One explicit owner-approved recovery invocation using production wiring.

    The reference is an operator-supplied digest of the reviewed runbook, not
    an attestation or environment authorization flag. An existing immutable
    claim can always be reconciled without a new approval reference.
    """
    import asyncpg
    import httpx
    from dataclasses import asdict

    from app.mexc_trade import MexcTradeClient
    from app.t100_v40_portfolio_application import (
        V40PortfolioApplication, production_permit_provider,
    )
    from app.t100_v40_render_four_slot_portfolio_worker import (
        SOURCE_DSN, WRITER_DSN, _caps_from_env, validate_portfolio_config,
    )

    configured = validate_portfolio_config(env)
    if not configured.release_config_verified:
        return asdict(configured)
    source = runtime = raw_client = public = None
    try:
        source = await asyncpg.create_pool(
            dsn=env[SOURCE_DSN], ssl="require", min_size=1, max_size=1,
            server_settings={"default_transaction_read_only": "on"},
        )
        runtime = await asyncpg.create_pool(
            dsn=env[WRITER_DSN], ssl="require", min_size=1, max_size=1,
        )
        raw_client = MexcTradeClient(
            "https://api.mexc.com", api_key=env["MEXC_API_KEY"],
            api_secret=env["MEXC_API_SECRET"],
        )
        public = httpx.AsyncClient(
            base_url="https://api.mexc.com", trust_env=False,
            follow_redirects=False, timeout=httpx.Timeout(10.0),
        )
        app = V40PortfolioApplication(
            env=env, source_pool=source, runtime_pool=runtime, client=raw_client,
            public_get=public, caps=_caps_from_env(env),
            permit_provider=production_permit_provider(
                env, runtime_pool=runtime, public_get=public,
            ),
            holder_id=env.get("RENDER_INSTANCE_ID", "v40-emergency-recovery"),
        )
        approval = None
        if approval_reference is not None:
            current = await app.executor.load(logical_id)
            approval = V40EmergencyApproval(
                logical_id=logical_id,
                approved_by="ACCOUNT_OWNER",
                approval_reference=approval_reference,
                approved_at_ms=(
                    approved_at_ms if approved_at_ms is not None
                    else app.executor.clock_ms()
                ),
                review_reason=current["review_reason"],
            )
        if residual_approval is not None and not residual_approval.review_reason:
            from dataclasses import replace
            current = await app.executor.load(logical_id)
            residual_approval = replace(
                residual_approval, review_reason=current["review_reason"],
            )
        result = (
            await app.run_emergency_residual(logical_id, approval=residual_approval)
            if residual_approval is not None
            else await app.run_emergency_recovery(logical_id, approval=approval)
        )
        return asdict(result)
    finally:
        if public is not None:
            await public.aclose()
        if raw_client is not None:
            await raw_client.close()
        if source is not None:
            await source.close()
        if runtime is not None:
            await runtime.close()
