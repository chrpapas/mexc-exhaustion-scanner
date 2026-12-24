"""Durable execution of ONE logical V40 position over child orders (gated).

Lifecycle of a logical position (table t100_v40_logical_positions, migration
048), with child orders journaled in t100_v40_child_orders:

  ENTERING  same-bar entry children, each durably SUBMITTING before its POST,
            each carrying an attached SL at the single logical stop price;
            a partially filled child ends the entry (never chased, never
            resized); every outcome is reconciled by exact externalOid GET
  OPEN      quantity conservation (venue holdVol == sum of child fills) and
            aggregate protection (all untriggered stops at the logical price,
            volumes summing exactly to holdVol) verified; ONE trailing state
            is advanced per completed Min30 bar by the frozen exit policy
            (propose_next_completed_bar) and every child stop is amended to
            the same level
  CLOSING   a native stop executed but the position is not flat (partial
            cover): the residual is closed by exit children over later bars
            (delayed forced exit), optionally capped per bar
  CLOSED    venue flat: the single portfolio slot is free again
  REVIEW    any inconsistency (unknown POST outcome, conservation mismatch,
            divergent or foreign stops, under-coverage without an executed
            stop): fail closed for an operator; never auto-retried

Authorization is unchanged: every POST requires a typed portfolio permit
accepted by ``require_certified_transport_permit`` and bound to this logical
position's signal and symbol. Normal production additionally requires the
certified portfolio release, exchange adapter and native-stop statuses. Only
the separate supervised-validation artifact may authorize initial evidence
collection without promoting those normal release statuses.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal as D
from typing import Any, Awaitable, Callable

from app import t100_live_authorization as authorization
from app.mexc_trade import MexcTradeRejected
from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_logical_position import (
    PROTECTED,
    UNDER_PROTECTED,
    assess_protection,
    plan_child_volumes,
)
from app.t100_v40_unreleased_exit_policy import (
    V40CompletedBar,
    V40ExitCheckpoint,
    propose_next_completed_bar,
)

ORDER_PATH = "/api/v1/private/order/create"
AMEND_PATH = "/api/v1/private/stoporder/change_plan_price"
OPEN_LONG_SIDE = 1
OPEN_SHORT_SIDE = 3
MARKET_ORDER_TYPE = 5
CROSS_OPEN_TYPE = 2
HEDGE_POSITION_MODE = 1


class V40LogicalPositionExecutorHalted(RuntimeError):
    """Fixed nonsecret status codes only."""


def build_v40_entry_order_payload(
    *, symbol: str, reference_price: D, contracts: D, leverage: int,
    side: int, external_oid: str, stop_price: D,
) -> dict[str, Any]:
    """Build one explicit MEXC open-position order.

    MEXC requires ``leverage`` when opening a position, takes ``openType=2``
    for CROSS and ``positionMode=1`` for Hedge Mode, and uses side 1/3 for
    open long/short.  The opening request always states these values
    explicitly; no account-wide leverage mutation is performed.
    """
    if side not in (OPEN_LONG_SIDE, OPEN_SHORT_SIDE):
        raise V40LogicalPositionExecutorHalted("V40_LOGICAL_ENTRY_SIDE_INVALID")
    if type(leverage) is not int or not 1 <= leverage <= 125:
        raise V40LogicalPositionExecutorHalted("V40_LOGICAL_ENTRY_LEVERAGE_INVALID")
    if (
        type(symbol) is not str
        or type(external_oid) is not str
        or any(
            type(v) is not D or not v.is_finite() or v <= 0
            for v in (reference_price, contracts, stop_price)
        )
    ):
        raise V40LogicalPositionExecutorHalted("V40_LOGICAL_ENTRY_ORDER_INVALID")
    return {
        "symbol": symbol,
        "price": format(reference_price, "f"),
        "vol": format(contracts, "f"),
        "leverage": leverage,
        "side": side,
        "type": MARKET_ORDER_TYPE,
        "openType": CROSS_OPEN_TYPE,
        "positionMode": HEDGE_POSITION_MODE,
        "externalOid": external_oid,
        "stopLossPrice": format(stop_price, "f"),
        "lossTrend": 1,
    }


@dataclass(frozen=True)
class V40LogicalOutcome:
    status: str
    logical_id: str
    state: str
    filled_contracts: D = D(0)
    hold_contracts: D = D(0)
    native_stop_price: D | None = None
    children_posted: int = 0
    order_post_may_have_occurred: bool = False
    slot_released: bool = False
    live_authorization: bool = False


def _order_fee(order: dict[str, Any]) -> D | None:
    """Venue fee of one order (taker + maker), None when not reported."""
    try:
        fees = [D(str(order[k])) for k in ("takerFee", "makerFee") if order.get(k) is not None]
    except Exception:
        return None
    if not fees or any(not f.is_finite() or f < 0 for f in fees):
        return None
    return sum(fees, D(0))


def logical_id_for(signal_id: int) -> str:
    return f"v40l{int(signal_id)}"


class V40LogicalPositionExecutor:
    def __init__(
        self, *, pool: Any, client: Any,
        clock_ms: Callable[[], int] | None = None,
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if not callable(getattr(pool, "acquire", None)) or not callable(
            getattr(client, "_private_post", None),
        ):
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_EXECUTOR_DEPENDENCIES")
        self.pool = pool
        self.client = client
        self.probe = ReadOnlyMexcProbe(client)
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        # Leader-lease fencing (existing t100_live_executor_leases): checked
        # immediately before EVERY exchange POST; a stale token never posts.
        self.fence = fence
        # Optional observation-only buffer. No network calls from execution.
        self.notification_events: list[dict[str, Any]] | None = None

    def bar_open_ts(self) -> int:
        """Open of the Min30 bar in which an action executes (quota key)."""
        return (self.clock_ms() // 1000 // 1800) * 1800

    async def _require_fence(self) -> None:
        if self.fence is not None:
            try:
                await self.fence()
            except Exception:
                raise V40LogicalPositionExecutorHalted(
                    "V40_LOGICAL_LEADER_FENCE_LOST_NO_POST",
                ) from None

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        await self._require_fence()
        return await self.client._private_post(path, body)

    async def _quantity_terms(self, symbol: str) -> dict[str, D]:
        row = await self.client._public_get("/api/v1/contract/detail", {"symbol": symbol})
        if type(row) is not dict or row.get("symbol") != symbol:
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_CONTRACT_TERMS_UNVERIFIED")
        return {k: D(str(row[f])) for k, f in (
            ("size", "contractSize"), ("unit", "volUnit"), ("min", "minVol"),
            ("max", "maxVol"), ("tick", "priceUnit"),
        )}

    async def frozen_take(
        self, state: dict[str, Any], *, hold: D, price: D, quota_free_usdt: D | None,
        kind: str, fraction: D | None = None,
    ) -> D:
        """Contracts the frozen V39.1 model would cover now (integer lots, dust
        invariant, shared turnover quota) via SimulatedShortPosition itself."""
        from app.t100_v40_simulated_position import SimulatedShortPosition

        terms = await self._quantity_terms(state["symbol"])

        class _Quota:
            def __init__(self, free: D | None) -> None:
                self._free = free

            def free(self, symbol: str) -> D:
                return D("1e30") if self._free is None else max(D(0), self._free)

            def consume(self, symbol: str, amount: D) -> D:
                take = min(amount, self.free(symbol))
                if self._free is not None:
                    self._free -= take
                return take

        position = SimulatedShortPosition(
            symbol=state["symbol"], entry_price=D(state["entry_price"]),
            entry_ts=int(state["filled_at_ts"] or 0), contracts=int(hold),
            size=terms["size"], step=terms["unit"], minimum=terms["min"],
            maximum=terms["max"], remaining_contracts=int(hold),
            pending_exit=kind == "delayed_exit",
        )
        quota = _Quota(quota_free_usdt)
        if kind == "trim":
            fills = position.trim(0, price, fraction, quota)
        else:
            fills = position.settle_pending(ts=0, open_=price, quota=quota)
        return sum((D(f.contracts) for f in fills), D(0))

    # ------------------------------------------------------------------
    # Authorization (unchanged gates)
    # ------------------------------------------------------------------
    @staticmethod
    def _require_permit(permit: Any, *, signal_id: int, symbol: str) -> Any:
        try:
            checked = authorization.require_certified_transport_permit(permit)
        except Exception:
            raise V40LogicalPositionExecutorHalted(
                "V40_LOGICAL_POSITION_PERMIT_NOT_CERTIFIED_NO_POST",
            ) from None
        if (
            checked.scope != authorization.V40_PORTFOLIO_SCOPE
            or checked.signal_id != signal_id or checked.symbol != symbol
        ):
            raise V40LogicalPositionExecutorHalted(
                "V40_LOGICAL_POSITION_PERMIT_SIGNAL_MISMATCH_NO_POST",
            )
        return checked

    # ------------------------------------------------------------------
    # Durable state
    # ------------------------------------------------------------------
    async def _verified(self, conn: Any) -> None:
        if (
            await conn.fetchval("SELECT current_user") != TARGET_ROLE
            or await conn.fetchval("SELECT current_database()") != EXPECTED_DATABASE
        ):
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_EXECUTOR_ROLE_INVALID")

    async def _execute(self, sql: str, *args: Any) -> Any:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await self._verified(conn)
                return await conn.fetchrow(sql, *args) if "RETURNING" in sql \
                    else await conn.execute(sql, *args)

    async def load(self, logical_id: str) -> dict[str, Any]:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM public.t100_v40_logical_positions WHERE logical_id=$1",
                logical_id,
            )
            children = await conn.fetch(
                "SELECT * FROM public.t100_v40_child_orders WHERE logical_id=$1 "
                "ORDER BY purpose, child_index", logical_id,
            )
        if row is None:
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_POSITION_UNKNOWN")
        return {**dict(row), "children": [dict(c) for c in children]}

    async def open_slots_in_use(self) -> int:
        async with self.pool.acquire() as conn:
            return await conn.fetchval(
                "SELECT count(*) FROM public.t100_v40_logical_positions "
                "WHERE state <> 'CLOSED'",
            )

    async def _set_state(self, logical_id: str, state: str, reason: str | None = None,
                         **columns: Any) -> None:
        assignments = ["state=$2", "review_reason=$3", "updated_at=now()"]
        values: list[Any] = [logical_id, state, reason]
        for name, value in columns.items():
            values.append(value)
            assignments.append(f"{name}=${len(values)}")
        await self._execute(
            "UPDATE public.t100_v40_logical_positions SET "
            + ", ".join(assignments) + " WHERE logical_id=$1", *values,
        )

    async def _review(self, logical_id: str, reason: str, **outcome: Any) -> V40LogicalOutcome:
        await self._set_state(logical_id, "REVIEW", reason)
        return V40LogicalOutcome(reason, logical_id, "REVIEW", **outcome)

    # ------------------------------------------------------------------
    # Venue observation
    # ------------------------------------------------------------------
    async def _observe(self, symbol: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        positions = [
            p for p in await self.probe.raw_open_positions(symbol)
            if p.get("positionType") == 2
        ]
        if len(positions) > 1:
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_DUPLICATE_VENUE_POSITION")
        stops = await self.probe.raw_open_stops(symbol)
        return (positions[0] if positions else None), stops

    async def _order_outcome(self, symbol: str, oid: str, side: int) -> dict[str, Any] | None:
        order = await self.probe.raw_order_by_external_oid(symbol, oid)
        if order is not None and int(order.get("side", 0)) != side:
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_CHILD_ORDER_SIDE_MISMATCH")
        return order

    # ------------------------------------------------------------------
    # ENTERING
    # ------------------------------------------------------------------
    async def open_logical_position(
        self, permit: Any, *, signal_id: int, symbol: str, total_contracts: D,
        reference_price: D, stop_price: D, min_vol: D, max_vol: D, vol_unit: D,
        price_tick: D, leverage: int,
    ) -> V40LogicalOutcome:
        checked = self._require_permit(permit, signal_id=signal_id, symbol=symbol)
        if checked.management_only:
            raise V40LogicalPositionExecutorHalted(
                "V40_LOGICAL_MANAGEMENT_PERMIT_CANNOT_OPEN_NO_POST",
            )
        if checked.strategy_sizing_only and (
            type(total_contracts) is not D
            or not total_contracts.is_finite()
            or total_contracts != checked.strategy_entry_contracts
        ):
            raise V40LogicalPositionExecutorHalted(
                "V40_LOGICAL_STRATEGY_CONTRACT_QUANTITY_MISMATCH_NO_POST",
            )
        await self._require_fence()             # before anything durable
        if (
            type(leverage) is not int
            or not 1 <= leverage <= 125
            or checked.leverage != leverage
        ):
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_LEVERAGE_NOT_PERMITTED")
        children = plan_child_volumes(
            total_contracts, min_vol=min_vol, max_vol=max_vol, vol_unit=vol_unit,
        )
        logical_id = logical_id_for(signal_id)
        try:
            await self._execute(
                "INSERT INTO public.t100_v40_logical_positions (logical_id, "
                "signal_id, symbol, planned_contracts, child_count, "
                "native_stop_price, state) VALUES ($1,$2,$3,$4,$5,$6,'ENTERING')",
                logical_id, signal_id, symbol, D(total_contracts), len(children),
                D(stop_price),
            )
        except V40LogicalPositionExecutorHalted:
            raise
        except Exception:
            raise V40LogicalPositionExecutorHalted(
                "V40_LOGICAL_POSITION_SYMBOL_OPEN_OR_SIGNAL_USED_NO_POST",
            ) from None
        posted, cumulative = 0, D(0)
        for index, volume in enumerate(children, start=1):
            oid = f"v40e{signal_id}c{index}"
            await self._execute(
                "INSERT INTO public.t100_v40_child_orders (external_oid, logical_id, "
                "purpose, child_index, planned_contracts, state, bar_open_ts) "
                "VALUES ($1,$2,'ENTRY',$3,$4,'SUBMITTING',$5)",
                oid, logical_id, index, volume, self.bar_open_ts(),
            )
            posted += 1
            explicitly_rejected = False
            try:
                await self._post(ORDER_PATH, build_v40_entry_order_payload(
                    symbol=symbol, reference_price=D(reference_price),
                    contracts=volume, leverage=leverage, side=OPEN_SHORT_SIDE,
                    external_oid=oid, stop_price=D(stop_price),
                ))
            except V40LogicalPositionExecutorHalted:
                raise
            except MexcTradeRejected:
                # Explicit success=false is not an ambiguous transport fault,
                # but the outcome is still reconciled by exact externalOid and
                # never re-sent.
                explicitly_rejected = True
            except Exception:
                pass                    # outcome unknown: resolved only by GET
            filled = await self._reconcile_child(symbol, oid, side=3, planned=volume)
            if filled is None:
                return await self._review(
                    logical_id,
                    (
                        "V40_LOGICAL_CHILD_POST_REJECTED_NO_RETRY"
                        if explicitly_rejected
                        else "V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY"
                    ),
                    children_posted=posted, order_post_may_have_occurred=True,
                )
            cumulative += filled
            if cumulative > 0:
                # Aggregate protection after EVERY child, before the next one.
                position, stops = await self._observe(symbol)
                hold = D(str(position["holdVol"])) if position is not None else D(0)
                protection = assess_protection(
                    position=position, stops=stops, symbol=symbol,
                    logical_stop_price=D(stop_price),
                )
                if hold != cumulative or not protection.protected:
                    return await self._review(
                        logical_id,
                        protection.status if hold == cumulative
                        else "V40_LOGICAL_CHILD_FILL_CONSERVATION_MISMATCH",
                        filled_contracts=cumulative, hold_contracts=hold,
                        children_posted=posted, order_post_may_have_occurred=True,
                    )
            if filled < volume:
                break                   # depth exhausted: never chase the lot
        return await self._finish_entry(
            logical_id, symbol=symbol, stop_price=D(stop_price),
            price_tick=D(price_tick), children_posted=posted,
        )

    async def _reconcile_child(self, symbol: str, oid: str, *, side: int,
                               planned: D) -> D | None:
        try:
            order = await self._order_outcome(symbol, oid, side)
        except V40LogicalPositionExecutorHalted:
            raise
        except Exception:
            order = None
        if order is None:
            await self._execute(
                "UPDATE public.t100_v40_child_orders SET state='UNKNOWN', "
                "updated_at=now() WHERE external_oid=$1", oid,
            )
            return None
        filled = D(str(order.get("dealVol") or 0))
        avg = D(str(order.get("dealAvgPrice") or 0))
        fee = _order_fee(order)
        if filled < 0 or filled > planned:
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_CHILD_OVERFILLED")
        if filled > 0 and (avg <= 0 or fee is None):
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_FILL_ECONOMICS_UNVERIFIED")
        await self._execute(
            "UPDATE public.t100_v40_child_orders SET state='RECONCILED', "
            "exchange_order_id=$2, filled_contracts=$3, avg_price=$4, "
            "fee_usdt=$5, updated_at=now() WHERE external_oid=$1",
            oid, str(order["orderId"]), filled, avg if avg > 0 else None, fee,
        )
        return filled

    async def _finish_entry(self, logical_id: str, *, symbol: str, stop_price: D,
                            price_tick: D, children_posted: int) -> V40LogicalOutcome:
        state = await self.load(logical_id)
        entries = [c for c in state["children"] if c["purpose"] == "ENTRY"]
        if any(c["state"] != "RECONCILED" for c in entries):
            return await self._review(
                logical_id, "V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY",
                children_posted=children_posted, order_post_may_have_occurred=True,
            )
        filled = sum((D(c["filled_contracts"]) for c in entries), D(0))
        position, stops = await self._observe(symbol)
        if filled == 0:
            if position is not None:
                return await self._review(
                    logical_id, "V40_LOGICAL_UNOWNED_VENUE_POSITION",
                    children_posted=children_posted, order_post_may_have_occurred=True,
                )
            await self._set_state(logical_id, "CLOSED", "V40_LOGICAL_ENTRY_NOT_FILLED")
            return V40LogicalOutcome(
                "V40_LOGICAL_ENTRY_NOT_FILLED", logical_id, "CLOSED",
                children_posted=children_posted, order_post_may_have_occurred=True,
                slot_released=True,
            )
        hold = D(str(position["holdVol"])) if position is not None else D(0)
        if position is None or hold != filled:
            return await self._review(
                logical_id, "V40_LOGICAL_CHILD_FILL_CONSERVATION_MISMATCH",
                filled_contracts=filled, hold_contracts=hold,
                children_posted=children_posted, order_post_may_have_occurred=True,
            )
        weighted = sum(
            (D(c["filled_contracts"]) * D(c["avg_price"]) for c in entries
             if c["filled_contracts"]), D(0),
        ) / filled
        venue_avg = D(str(position["holdAvgPrice"]))
        if abs(weighted - venue_avg) > price_tick:
            return await self._review(
                logical_id, "V40_LOGICAL_ENTRY_PRICE_MISMATCH",
                filled_contracts=filled, hold_contracts=hold,
                children_posted=children_posted, order_post_may_have_occurred=True,
            )
        protection = assess_protection(
            position=position, stops=stops, symbol=symbol,
            logical_stop_price=stop_price,
        )
        if not protection.protected:
            return await self._review(
                logical_id, protection.status, filled_contracts=filled,
                hold_contracts=hold, children_posted=children_posted,
                order_post_may_have_occurred=True,
            )
        await self._set_state(
            logical_id, "OPEN", None, position_id=str(position["positionId"]),
            entry_price=venue_avg, filled_contracts=filled,
            filled_at_ts=self.clock_ms() // 1000,
        )
        return V40LogicalOutcome(
            "V40_LOGICAL_POSITION_OPEN_PROTECTED", logical_id, "OPEN",
            filled_contracts=filled, hold_contracts=hold,
            native_stop_price=stop_price, children_posted=children_posted,
            order_post_may_have_occurred=True,
        )

    # ------------------------------------------------------------------
    # OPEN: one trailing state per logical position
    # ------------------------------------------------------------------
    async def process_completed_bar(
        self, permit: Any, logical_id: str, bar: V40CompletedBar, *,
        price_tick: D, now_ts: int, market_price: D | None = None,
        quota_free_usdt: Any = None,
    ) -> V40LogicalOutcome:
        state = await self.load(logical_id)
        if state["state"] != "OPEN":
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_POSITION_NOT_OPEN")
        symbol, stop = state["symbol"], D(state["native_stop_price"])
        position, stops = await self._observe(symbol)
        protection = assess_protection(
            position=position, stops=stops, symbol=symbol, logical_stop_price=stop,
        )
        if not protection.protected:
            # A stop fired (or the layout drifted): reconcile before any bar.
            return await self.reconcile(permit, logical_id)
        checkpoint = V40ExitCheckpoint(
            position_id=state["position_id"], symbol=symbol,
            entry_price=D(state["entry_price"]),
            filled_at_ts=int(state["filled_at_ts"]), native_stop_price=stop,
            best_profit_pct=D(state["best_profit_pct"]),
            trail_armed=bool(state["trail_armed"]),
            last_completed_open_ts=state["last_completed_open_ts"],
        )
        decision = propose_next_completed_bar(
            checkpoint, bar, price_tick=price_tick, now_ts=now_ts,
            market_price=market_price,
        )
        if decision.requires_venue_exit_reconciliation:
            return await self.reconcile(permit, logical_id)
        proposal = decision.proposed_checkpoint
        if decision.requires_market_exit:
            return await self._crossed_trail_exit(
                permit, state, position, protection, proposal,
                price=D(market_price), quota_free_usdt=quota_free_usdt,
                normal_exit_bar_ts=bar.open_ts + 1800,
            )
        if decision.requires_exchange_stop_amendment:
            self._require_permit(permit, signal_id=state["signal_id"], symbol=symbol)
            new_stop = decision.proposed_native_stop_price
            for stop_id in protection.stop_ids:
                try:
                    await self._post(AMEND_PATH, {
                        "stopPlanOrderId": int(stop_id),
                        "stopLossPrice": format(new_stop, "f"),
                        "lossTrend": 1, "stopLossReverse": 2,
                    })
                except V40LogicalPositionExecutorHalted:
                    raise
                except Exception:
                    pass                # verified only by the signed GET below
            position, stops = await self._observe(symbol)
            after = assess_protection(
                position=position, stops=stops, symbol=symbol,
                logical_stop_price=new_stop,
            )
            if not after.protected:
                return await self._review(
                    logical_id, after.status + "_AFTER_AMENDMENT",
                    hold_contracts=after.hold_vol, order_post_may_have_occurred=True,
                )
            stop = new_stop
        await self._set_state(
            logical_id, "OPEN", None, native_stop_price=stop,
            best_profit_pct=proposal.best_profit_pct,
            trail_armed=proposal.trail_armed,
            last_completed_open_ts=proposal.last_completed_open_ts,
        )
        return V40LogicalOutcome(
            "V40_LOGICAL_TRAILING_STATE_ADVANCED", logical_id, "OPEN",
            hold_contracts=protection.hold_vol, native_stop_price=stop,
            order_post_may_have_occurred=decision.requires_exchange_stop_amendment,
        )

    async def _crossed_trail_exit(
        self, permit: Any, state: dict[str, Any], position: dict[str, Any],
        protection: Any, proposal: V40ExitCheckpoint, *, price: D,
        quota_free_usdt: Any, normal_exit_bar_ts: int,
    ) -> V40LogicalOutcome:
        """The tightened trailing level is already crossed by the market.

        Frozen V39.1: the next bar's high reaches the trigger, so the position
        exits at max(open, trigger) = the market now, as a normal exit sized by
        the frozen model under the shared turnover quota (integer lots, dust
        rule). An unfilled remainder is a pending (delayed) exit: CLOSING, with
        the position's child stops cancelled exactly as the frozen pending
        state carries no stop; it is covered at later opens."""
        logical_id, symbol = state["logical_id"], state["symbol"]
        self._require_permit(permit, signal_id=state["signal_id"], symbol=symbol)
        free = quota_free_usdt
        if callable(free):
            free = await free()
        take = await self.frozen_take(
            state, hold=protection.hold_vol, price=price,
            quota_free_usdt=None if free is None else D(free), kind="delayed_exit",
        )
        # The exit decision is durable before anything is sent.
        await self._set_state(
            logical_id, "CLOSING", None,
            best_profit_pct=proposal.best_profit_pct, trail_armed=proposal.trail_armed,
            last_completed_open_ts=proposal.last_completed_open_ts,
            normal_exit_bar_ts=normal_exit_bar_ts,
        )
        posted, filled = 0, D(0)
        if take > 0:
            terms = await self._quantity_terms(symbol)
            filled, posted = await self._close_children(
                state, position, take, price=price, terms=terms, kind="normal_exit",
            )
            if filled is None:
                return await self._review(
                    logical_id, "V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY",
                    children_posted=posted, order_post_may_have_occurred=True,
                )
        position, stops = await self._observe(symbol)
        if position is None and any(s.get("state") == 1 for s in stops):
            return await self._review(logical_id, "V40_LOGICAL_ORPHAN_STOPS_AFTER_CLOSE")
        if position is None:
            await self._set_state(logical_id, "CLOSED", None)
            return V40LogicalOutcome(
                "V40_LOGICAL_TRAIL_CROSSED_EXIT_CLOSED_SLOT_RELEASED", logical_id,
                "CLOSED", filled_contracts=filled, children_posted=posted,
                order_post_may_have_occurred=True, slot_released=True,
            )
        live = [s for s in stops if s.get("state") == 1
                and str(s.get("positionId")) == state["position_id"]]
        if live:
            try:
                await self._post("/api/v1/private/stoporder/cancel", {
                    "orders": [{"stopPlanOrderId": int(s["id"])} for s in live],
                })
            except V40LogicalPositionExecutorHalted:
                raise
            except Exception:
                pass                    # verified only by the signed GET below
            position, stops = await self._observe(symbol)
            if any(s.get("state") == 1 for s in stops):
                return await self._review(
                    logical_id, "V40_LOGICAL_TRAIL_EXIT_STOPS_NOT_CANCELLED",
                    children_posted=posted, order_post_may_have_occurred=True,
                )
        if position is None:
            await self._set_state(logical_id, "CLOSED", None)
            return V40LogicalOutcome(
                "V40_LOGICAL_TRAIL_CROSSED_EXIT_CLOSED_SLOT_RELEASED", logical_id,
                "CLOSED", filled_contracts=filled, children_posted=posted,
                order_post_may_have_occurred=True, slot_released=True,
            )
        return V40LogicalOutcome(
            "V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED", logical_id, "CLOSING",
            filled_contracts=filled, hold_contracts=D(str(position["holdVol"])),
            children_posted=posted, order_post_may_have_occurred=True,
        )

    # ------------------------------------------------------------------
    # Reconciliation, residual (delayed forced) exits, restart recovery
    # ------------------------------------------------------------------
    async def _finished_stops(self) -> list[dict[str, Any]]:
        """Read through an empty page; repeated pages are not stable evidence."""
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for page in range(1, 1001):
            batch = await self.probe.raw_stop_page(page, 100, is_finished=1)
            if not batch:
                return rows
            identities = [str(stop.get("id") or "") for stop in batch]
            if any(not i.isdigit() or int(i) <= 0 for i in identities) or seen.intersection(identities):
                raise V40LogicalPositionExecutorHalted("V40_LOGICAL_STOP_HISTORY_UNSTABLE")
            seen.update(identities)
            rows.extend(batch)
        raise V40LogicalPositionExecutorHalted("V40_LOGICAL_STOP_HISTORY_NOT_COMPLETE")

    async def journal_native_stop_fills(self, state: dict[str, Any]) -> int:
        """Durably record every executed native stop of this position.

        A stop fill is executed by the venue, not by a journaled child, but it
        consumes the same frozen shared turnover quota of its (symbol, bar).
        Each venue close order created by a stop trigger is read by exact
        order id and recorded once (order id, fill, bar of the fill); a
        conflicting re-read halts. Returns the number of new rows."""
        position_id, symbol = state.get("position_id"), state["symbol"]
        if not position_id:
            return 0
        rows = await self._finished_stops()
        new = 0
        for stop in rows:
            if str(stop.get("positionId")) != position_id or stop.get("state") != 3:
                continue
            order_id = str(stop.get("placeOrderId") or "")
            if not order_id.isdigit() or int(order_id) <= 0:
                raise V40LogicalPositionExecutorHalted("V40_LOGICAL_STOP_FILL_ORDER_UNKNOWN")
            order = await self.probe.raw_order_by_id(order_id)
            try:
                filled = D(str(order.get("dealVol") or 0))
                avg = D(str(order.get("dealAvgPrice") or 0))
                fee = _order_fee(order)
                at_ms = int(order["updateTime"])
                consistent = (
                    str(order.get("orderId")) == order_id and order.get("symbol") == symbol
                    and int(order.get("side", 0)) == 2
                    and str(order.get("positionId")) == position_id
                    and filled >= 0 and at_ms > 0
                    and ((filled == 0 and avg == 0)
                         or (filled > 0 and avg > 0 and fee is not None))
                )
            except Exception:
                consistent = False
            if not consistent:
                raise V40LogicalPositionExecutorHalted("V40_LOGICAL_STOP_FILL_ORDER_MISMATCH")
            values = (
                order_id, str(stop["id"]), state["logical_id"], position_id, symbol,
                filled, avg if avg > 0 else None,
                fee if fee is not None else D(0), at_ms,
                at_ms // 1000 // 1800 * 1800,
            )
            inserted = await self._execute(
                "INSERT INTO public.t100_v40_native_stop_fills (order_id, stop_id, "
                "logical_id, position_id, symbol, filled_contracts, avg_price, "
                "fee_usdt, filled_at_ms, bar_open_ts) VALUES "
                "($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) "
                "ON CONFLICT (order_id) DO NOTHING RETURNING order_id", *values,
            )
            if inserted is not None:
                new += 1
                # The journal insert has committed; a trigger with zero fill
                # is NOT a verified stop fill. Reporting never changes the
                # reconciliation, quota, or execution decision.
                if self.notification_events is not None and filled > 0:
                    try:
                        self.notification_events.append({
                            "logical": state["logical_id"], "symbol": symbol,
                            "order_id": order_id, "filled_contracts": str(filled),
                            "fill_price": str(avg), "filled_at_ms": at_ms,
                        })
                    except Exception:
                        pass
                continue
            async with self.pool.acquire() as conn:
                existing = await conn.fetchrow(
                    "SELECT order_id, stop_id, logical_id, position_id, symbol, "
                    "filled_contracts, avg_price, fee_usdt, filled_at_ms, bar_open_ts FROM "
                    "public.t100_v40_native_stop_fills WHERE order_id=$1", order_id,
                )
            if existing is None or tuple(existing.values()) != values:
                raise V40LogicalPositionExecutorHalted(
                    "V40_LOGICAL_STOP_FILL_IDENTITY_CONFLICT",
                )
        return new

    async def _stop_executed_for(self, position_id: str) -> bool:
        rows = await self._finished_stops()
        return any(
            str(r.get("positionId")) == position_id and r.get("state") == 3
            for r in rows
        )

    async def reconcile(
        self, permit: Any, logical_id: str, *, reference_price: D | None = None,
        max_close_contracts: D | None = None, quota_free_usdt: D | None = None,
    ) -> V40LogicalOutcome:
        state = await self.load(logical_id)
        if state["state"] in ("CLOSED", "REVIEW"):
            return V40LogicalOutcome("V40_LOGICAL_NO_ACTION", logical_id, state["state"])
        symbol, stop = state["symbol"], D(state["native_stop_price"])
        position, stops = await self._observe(symbol)
        if state["state"] == "ENTERING":
            return await self._recover_entry(logical_id, state)
        exit_bar = None
        if state["state"] in ("OPEN", "CLOSING"):
            # Journal every native fill before protection/closure decisions,
            # including a partial fill whose remaining stops still cover the
            # reduced hold exactly and fills discovered while CLOSING.
            await self.journal_native_stop_fills(state)
            async with self.pool.acquire() as conn:
                exit_bar = await conn.fetchval(
                    "SELECT max(bar_open_ts) FROM public.t100_v40_native_stop_fills "
                    "WHERE logical_id=$1", logical_id,
                )
            if exit_bar is not None and state["normal_exit_bar_ts"] != exit_bar:
                await self._set_state(logical_id, state["state"], None,
                                      normal_exit_bar_ts=int(exit_bar))
        if position is None:
            live = [s for s in stops if s.get("state") == 1]
            if live:
                return await self._review(logical_id, "V40_LOGICAL_ORPHAN_STOPS_AFTER_CLOSE")
            await self._set_state(logical_id, "CLOSED", None)
            return V40LogicalOutcome(
                "V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED", logical_id, "CLOSED",
                slot_released=True,
            )
        if str(position["positionId"]) != state["position_id"]:
            return await self._review(logical_id, "V40_LOGICAL_POSITION_IDENTITY_CHANGED")
        protection = assess_protection(
            position=position, stops=stops, symbol=symbol, logical_stop_price=stop,
        )
        executed = exit_bar is not None or await self._stop_executed_for(state["position_id"])
        if protection.status == PROTECTED and state["state"] == "OPEN" and not executed:
            return V40LogicalOutcome(
                "V40_LOGICAL_POSITION_PROTECTED", logical_id, "OPEN",
                hold_contracts=protection.hold_vol, native_stop_price=stop,
            )
        if not (executed or state["state"] == "CLOSING") or (
            protection.status not in (UNDER_PROTECTED, PROTECTED)
        ):
            # Under-coverage without an executed stop (e.g. a venue that
            # replaced earlier attached stops), divergent prices or foreign
            # stops: unsafe exchange behaviour, never traded around.
            return await self._review(
                logical_id, protection.status, hold_contracts=protection.hold_vol,
            )
        # The frozen exit fired: the whole residual must be covered
        # (delayed forced exit), within this bar's cap when given.
        self._require_permit(permit, signal_id=state["signal_id"], symbol=symbol)
        await self._set_state(logical_id, "CLOSING", None)
        live = [s for s in stops if s.get("state") == 1
                and str(s.get("positionId")) == state["position_id"]]
        if live:
            try:
                await self._post("/api/v1/private/stoporder/cancel", {
                    "orders": [{"stopPlanOrderId": int(s["id"])} for s in live],
                })
            except V40LogicalPositionExecutorHalted:
                raise
            except Exception:
                pass                    # verified by signed GET below
            position, stops = await self._observe(symbol)
            if position is not None and any(s.get("state") == 1 for s in stops):
                return await self._review(
                    logical_id, "V40_LOGICAL_NORMAL_EXIT_STOPS_NOT_CANCELLED",
                )
            protection = assess_protection(
                position=position, stops=stops, symbol=symbol, logical_stop_price=stop,
            )
        residual = protection.hold_vol
        terms = await self._contract_terms(symbol)
        price = reference_price or D(str(position["holdAvgPrice"]))
        if quota_free_usdt is not None:
            # Frozen delayed forced exit: integer lots within this bar's
            # remaining shared turnover quota; zero keeps it pending. The
            # quota may be a lazy provider (read only when a cover is due).
            free = quota_free_usdt
            if callable(free):
                free = await free()
            residual = await self.frozen_take(
                state, hold=protection.hold_vol, price=price,
                quota_free_usdt=D(free), kind="delayed_exit",
            )
            if residual <= 0:
                return V40LogicalOutcome(
                    "V40_LOGICAL_DELAYED_EXIT_PENDING_NO_QUOTA", logical_id,
                    "CLOSING", hold_contracts=protection.hold_vol,
                )
        if max_close_contracts is not None:
            residual = min(residual, D(max_close_contracts))
        try:
            plan_child_volumes(
                residual, min_vol=terms["min"], max_vol=terms["max"],
                vol_unit=terms["unit"],
            )
        except Exception:
            return await self._review(logical_id, "V40_LOGICAL_RESIDUAL_UNSPLITTABLE",
                                      hold_contracts=protection.hold_vol)
        exit_kind = (
            "normal_exit" if int(exit_bar or state["normal_exit_bar_ts"] or -1)
            == self.bar_open_ts() else "delayed_exit"
        )
        filled_total, posted = await self._close_children(
            state, position, residual, price=price, terms=terms, kind=exit_kind,
        )
        if filled_total is None:
            return await self._review(
                logical_id, "V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY",
                children_posted=posted, order_post_may_have_occurred=True,
            )
        position, stops = await self._observe(symbol)
        if position is None:
            await self._set_state(logical_id, "CLOSED", None)
            return V40LogicalOutcome(
                "V40_LOGICAL_RESIDUAL_COVERED_SLOT_RELEASED", logical_id, "CLOSED",
                children_posted=posted, order_post_may_have_occurred=True,
                slot_released=True,
            )
        return V40LogicalOutcome(
            "V40_LOGICAL_RESIDUAL_PARTIALLY_COVERED_DELAYED", logical_id, "CLOSING",
            hold_contracts=D(str(position["holdVol"])), children_posted=posted,
            order_post_may_have_occurred=True,
        )

    async def trim(
        self, permit: Any, logical_id: str, *, fraction: D, price: D,
        quota_free_usdt: D | None,
    ) -> V40LogicalOutcome:
        """Frozen prior-close risk trim of an OPEN or pending logical position.

        Quantity: the frozen model's own ``trim`` (integer lots, dust rule,
        shared quota). Protection: after the reduction, child stops whose
        volumes sum EXACTLY to the reduced quantity are cancelled so the
        remaining stops cover the remaining position exactly; when no such
        subset exists (e.g. a venue-merged stop) the trim is escalated
        before anything is sent.
        """
        from itertools import combinations

        state = await self.load(logical_id)
        if state["state"] not in ("OPEN", "CLOSING"):
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_POSITION_NOT_OPEN")
        symbol, stop = state["symbol"], D(state["native_stop_price"])
        self._require_permit(permit, signal_id=state["signal_id"], symbol=symbol)
        await self._require_fence()
        position, stops = await self._observe(symbol)
        if position is None:
            return await self.reconcile(permit, logical_id)
        protection = assess_protection(
            position=position, stops=stops, symbol=symbol, logical_stop_price=stop,
        )
        live = [s for s in stops if s.get("state") == 1
                and str(s.get("positionId")) == state["position_id"]]
        pending_without_stops = (
            state["state"] == "CLOSING" and not any(s.get("state") == 1 for s in stops)
            and protection.status == UNDER_PROTECTED
        )
        if not protection.protected and not pending_without_stops:
            return await self.reconcile(permit, logical_id)
        hold = D(str(position["holdVol"]))
        take = await self.frozen_take(
            state, hold=hold, price=D(price),
            quota_free_usdt=quota_free_usdt, kind="trim", fraction=D(fraction),
        )
        if take <= 0:
            return V40LogicalOutcome(
                "V40_LOGICAL_TRIM_DEFERRED_NO_QUOTA", logical_id, state["state"],
                hold_contracts=hold, native_stop_price=stop,
            )
        vols = {
            str(s["id"]): D(str(s["vol"])) for s in stops
            if s.get("state") == 1 and str(s.get("positionId")) == state["position_id"]
        }

        def exact_subset(target: D) -> tuple[str, ...] | None:
            ids = sorted(vols)
            if len(ids) > 16:
                return None
            for size in range(1, len(ids) + 1):
                for combo in combinations(ids, size):
                    if sum((vols[i] for i in combo), D(0)) == target:
                        return combo
            return None

        if not pending_without_stops and exact_subset(take) is None:
            return await self._review(
                logical_id, "V40_LOGICAL_TRIM_STOP_COVERAGE_NOT_RESTORABLE",
                hold_contracts=protection.hold_vol,
            )
        terms = await self._quantity_terms(symbol)
        filled_total, posted = await self._close_children(
            state, position, take, price=D(price), terms=terms, kind="trim",
        )
        if filled_total is None:
            return await self._review(
                logical_id, "V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY",
                children_posted=posted, order_post_may_have_occurred=True,
            )
        cancel = exact_subset(filled_total) if filled_total > 0 and not pending_without_stops else ()
        if cancel is None:
            return await self._review(
                logical_id, "V40_LOGICAL_TRIM_PARTIAL_FILL_COVERAGE_NOT_RESTORABLE",
                children_posted=posted, order_post_may_have_occurred=True,
            )
        if cancel:
            try:
                await self._post("/api/v1/private/stoporder/cancel", {
                    "orders": [{"stopPlanOrderId": int(i)} for i in cancel],
                })
            except V40LogicalPositionExecutorHalted:
                raise
            except Exception:
                pass                    # verified only by the signed GET below
        position, stops = await self._observe(symbol)
        after = assess_protection(
            position=position, stops=stops, symbol=symbol, logical_stop_price=stop,
        )
        if position is None and after.status == "V40_LOGICAL_POSITION_FLAT":
            await self._set_state(logical_id, "CLOSED", None)
            return V40LogicalOutcome(
                "V40_LOGICAL_RISK_TRIM_CLOSED_SLOT_RELEASED", logical_id, "CLOSED",
                filled_contracts=filled_total, children_posted=posted,
                order_post_may_have_occurred=True, slot_released=True,
            )
        if pending_without_stops:
            return V40LogicalOutcome(
                "V40_LOGICAL_RISK_TRIM_PARTIAL_DELAYED", logical_id, "CLOSING",
                filled_contracts=filled_total, hold_contracts=D(str(position["holdVol"])),
                native_stop_price=stop, children_posted=posted,
                order_post_may_have_occurred=True,
            )
        if position is None or not after.protected:
            return await self._review(
                logical_id, after.status + "_AFTER_TRIM",
                hold_contracts=after.hold_vol, children_posted=posted,
                order_post_may_have_occurred=True,
            )
        return V40LogicalOutcome(
            "V40_LOGICAL_RISK_TRIM_EXECUTED", logical_id, "OPEN",
            filled_contracts=filled_total, hold_contracts=after.hold_vol,
            native_stop_price=stop, children_posted=posted,
            order_post_may_have_occurred=True,
        )

    async def _close_children(
        self, state: dict[str, Any], position: dict[str, Any], quantity: D, *,
        price: D, terms: dict[str, D], kind: str,
    ) -> tuple[D | None, int]:
        """Journal and POST close children for ``quantity`` (each durably
        SUBMITTING before its POST, reconciled by exact externalOid).
        Returns (filled, posted); filled is None when an outcome is unknown."""
        if kind not in ("normal_exit", "delayed_exit", "trim"):
            raise ValueError("V40_LOGICAL_EXIT_KIND_INVALID")
        symbol, logical_id = state["symbol"], state["logical_id"]
        index = 1 + sum(1 for c in state["children"] if c["purpose"] == "EXIT")
        filled_total, posted = D(0), 0
        for volume in plan_child_volumes(
            quantity, min_vol=terms["min"], max_vol=terms["max"], vol_unit=terms["unit"],
        ):
            oid = f"v40x{state['signal_id']}c{index}"
            index += 1
            await self._execute(
                "INSERT INTO public.t100_v40_child_orders (external_oid, logical_id, "
                "purpose, child_index, planned_contracts, state, bar_open_ts, exit_kind) "
                "VALUES ($1,$2,'EXIT',$3,$4,'SUBMITTING',$5,$6)",
                oid, logical_id, index - 1, volume, self.bar_open_ts(), kind,
            )
            posted += 1
            try:
                await self._post(ORDER_PATH, {
                    "symbol": symbol, "price": format(D(price), "f"),
                    "vol": format(volume, "f"), "leverage": int(position["leverage"]),
                    "side": 2, "type": 5, "openType": 2, "positionMode": 1,
                    "positionId": int(position["positionId"]), "externalOid": oid,
                })
            except V40LogicalPositionExecutorHalted:
                raise
            except Exception:
                pass                    # outcome unknown: resolved only by GET
            filled = await self._reconcile_child(symbol, oid, side=2, planned=volume)
            if filled is None:
                return None, posted
            filled_total += filled
            if filled < volume:
                break                   # depth exhausted: never chase
        return filled_total, posted

    async def _contract_terms(self, symbol: str) -> dict[str, D]:
        row = await self.client._public_get("/api/v1/contract/detail", {"symbol": symbol})
        if type(row) is not dict or row.get("symbol") != symbol:
            raise V40LogicalPositionExecutorHalted("V40_LOGICAL_CONTRACT_TERMS_UNVERIFIED")
        return {key: D(str(row[field])) for key, field in (
            ("min", "minVol"), ("max", "maxVol"), ("unit", "volUnit"),
            ("tick", "priceUnit"),
        )}

    async def _recover_entry(self, logical_id: str, state: dict[str, Any]) -> V40LogicalOutcome:
        """Restart during ENTERING: reconcile journaled children by exact
        externalOid; unsent children of that past bar are never sent."""
        symbol = state["symbol"]
        for child in state["children"]:
            if child["purpose"] != "ENTRY" or child["state"] == "RECONCILED":
                continue
            filled = await self._reconcile_child(
                symbol, child["external_oid"], side=3,
                planned=D(child["planned_contracts"]),
            )
            if filled is None:
                return await self._review(
                    logical_id, "V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY",
                    order_post_may_have_occurred=True,
                )
        terms = await self._contract_terms(symbol)
        return await self._finish_entry(
            logical_id, symbol=symbol, stop_price=D(state["native_stop_price"]),
            price_tick=terms["tick"], children_posted=len(state["children"]),
        )

    async def recover(self, permit: Any) -> list[V40LogicalOutcome]:
        """Restart recovery for every logical position not yet CLOSED."""
        async with self.pool.acquire() as conn:
            ids = [r["logical_id"] for r in await conn.fetch(
                "SELECT logical_id FROM public.t100_v40_logical_positions "
                "WHERE state IN ('ENTERING','OPEN','CLOSING') ORDER BY logical_id",
            )]
        return [await self.reconcile(permit, logical_id) for logical_id in ids]
