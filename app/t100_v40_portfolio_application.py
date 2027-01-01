"""Integrated V40 four-slot portfolio application: one fenced cycle (gated).

Composition of existing components; no new strategy logic:

  fencing         the existing executor leader lease (one mutating instance;
                  the token is re-checked before every exchange POST)
  account guard   signed /api/v3/uid binding to the operator pin, bookended
                  (cycle start, immediately before planning/POST, cycle end),
                  hedge mode, every venue position/stop owned by an open
                  logical position, no logical position awaiting REVIEW
  1 exits         every position reconciled EVERY cycle (stop-outs between
                  candles); then every completed Min30 candle, gap- and
                  tail-checked, through the frozen exit policy (one trailing
                  state, uniform child-stop amendments)
  2 accounting    durable exactly-once funding settlements; final accounting
                  once per closed logical position
  3 risk trim     frozen prior-close shock-buffer trim, integer lots under the
                  shared 5% turnover quota, child-stop coverage restored exactly
  4 delayed exit  residuals covered at the frozen integer-lot quantity within
                  the bar's remaining shared quota, pending otherwise
  entry           genuine Stage2 (restricted source role) in frozen order,
                  shared frozen-rejection queue, VOL30 skip, frozen admission
                  (4 slots, sizing, liquidity cap), integer-lot quantization,
                  child split, existing risk limits, exact-lot CROSS plan at the
                  configured leverage, displayed-depth slippage check, then a
                  typed portfolio permit (``permit_provider``) and the logical
                  executor. Without a permit the decision ends at
                  V40_APP_ENTRY_PERMIT_UNAVAILABLE and nothing is posted.

The application never fabricates a permit. Its production provider collects a
digest-pinned independent artifact plus fresh guardian, key, recovery and
exact-lot evidence, then calls the existing signal-specific issuer. In this
repository the portfolio release, adapter and native-stop statuses remain
uncertified, so every permit request still fails closed and no exchange
mutation is authorized.
"""
from __future__ import annotations

import inspect
import random
import time
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from app.t100_live_execution import EntryIntent, LiveCaps, displayed_vwap
from app.t100_live_readonly_probe import ReadOnlyMexcProbe, VenueReadHalted
from app.t100_live_v40_entry_coordinator import (
    FROZEN_ADMISSION_REJECT,
    V40CoordinatorHalted,
    V40FrozenRejection,
    frozen_eligible_queue,
    frozen_rejection_for,
)
from app.t100_live_v40_stage2_source import PostgresV40Stage2Source
from app.t100_v40_account_uid_binding import read_v40_account_uid_binding
from app.t100_v40_admission import MAX_POSITIONS, VOL_SKIP_THRESHOLD, admission
from app.t100_v40_entry_leverage_policy import (
    STATUS_EVIDENCE_INCOMPLETE,
    assess_v40_entry_leverage,
)
from app.t100_v40_exchange_leverage_plan import (
    STATUS_FEASIBLE,
    V40CrossLeverageInputs,
    assess_exact_v40_cross_leverage,
)
from app.t100_v40_logical_position import (
    assess_protection, frozen_risk_trim_notional, plan_child_volumes,
)
from app.t100_v40_portfolio_emergency_observation import compare_emergency_inventory
from app.t100_v40_manual_intervention import (
    entry_plan_snapshot, entry_observation_status, unowned_inventory_observations,
)
from app.t100_v40_logical_accounting import (
    V40OpenFundingTotalMismatch, validate_closed_position_record,
)
from app.t100_v40_logical_position_executor import (
    V40LogicalOutcome,
    V40LogicalPositionExecutor,
    V40LogicalPositionExecutorHalted,
)
from app.t100_v40_render_four_slot_portfolio_worker import frozen_lot_risk_limit_exceeded
from app.t100_v40_unreleased_exit_policy import BAR_SECONDS, V40CompletedBar

CANDLES_SQL = """
SELECT open_time, open, high, low, close FROM public.candles
WHERE symbol=$1 AND interval='Min30' AND open_time >= $2 AND open_time <= $3
ORDER BY open_time
"""
BAR_FINALITY_SECONDS = 8
# A completed candle missing longer than this (scanner ingestion lag) halts.
CANDLE_INGESTION_GRACE_SECONDS = 120
TURNOVER_FRACTION = D("0.05")
PRECHECK_READ_DEGRADED = "V40_APP_PRECHECK_READ_DEGRADED"
PRECHECK_RECOVERY_LIMIT = 3
_PRECHECK_READ_REASONS = {
    "POSITION_MODE": "POSITION_MODE_GET_FAILED",
    "OPEN_POSITIONS": "POSITIONS_GET_FAILED",
    "OPEN_STOPS": "OPEN_STOPS_GET_FAILED",
}
_SAFE_VENUE_READ_REASONS = frozenset((
    "ACCOUNT_ASSETS_GET_FAILED",
    "ACCOUNT_ASSETS_RESPONSE_UNVERIFIED",
    "EXACT_OPEN_POSITION_DUPLICATE",
    "EXACT_OPEN_POSITION_FILTER_BROKEN",
    "EXACT_OPEN_POSITION_GET_FAILED",
    "EXACT_OPEN_POSITION_RESPONSE_UNVERIFIED",
    "EXTERNAL_ORDER_GET_FAILED",
    "EXTERNAL_ORDER_IDENTITY_INVALID",
    "EXTERNAL_ORDER_IDENTITY_MISMATCH",
    "EXTERNAL_ORDER_RESPONSE_INVALID",
    "FUNDING_PAGE_GET_FAILED",
    "FUNDING_PAGE_RESPONSE_UNVERIFIED",
    "FUNDING_PAGE_ROWS_UNVERIFIED",
    "HISTORY_POSITIONS_GET_FAILED",
    "HISTORY_POSITIONS_METADATA_UNVERIFIED",
    "HISTORY_POSITIONS_PAGINATION_CONTRADICTION",
    "HISTORY_POSITIONS_RESPONSE_UNVERIFIED",
    "HISTORY_POSITIONS_ROWS_UNVERIFIED",
    "HISTORY_POSITION_ARRAY_ROWS_UNVERIFIED",
    "INVALID_EXACT_POSITION_ID",
    "INVALID_FUNDING_PAGE_ARGUMENTS",
    "INVALID_HISTORY_ORDER_PAGE_ARGUMENTS",
    "INVALID_HISTORY_POSITION_PAGE_ARGUMENTS",
    "INVALID_ORDER_ID",
    "INVALID_POSITION_LEVERAGE_SYMBOL",
    "INVALID_POSITION_SYMBOL_FILTER",
    "INVALID_RISK_LIMIT_SYMBOL_FILTER",
    "INVALID_STOP_PAGE_ARGUMENTS",
    "INVALID_STOP_SYMBOL_FILTER",
    "OPEN_ORDER_COUNTS_GET_FAILED",
    "OPEN_ORDER_COUNTS_RESPONSE_UNVERIFIED",
    "OPEN_ORDER_COUNTS_SUM_MISMATCH",
    "OPEN_STOPS_GET_FAILED",
    "OPEN_STOPS_RESPONSE_UNVERIFIED",
    "ORDER_DEALS_GET_FAILED",
    "ORDER_DEALS_RESPONSE_UNVERIFIED",
    "ORDER_GET_FAILED",
    "ORDER_RESPONSE_UNVERIFIED",
    "POSITIONS_GET_FAILED",
    "POSITIONS_RESPONSE_UNVERIFIED",
    "POSITION_LEVERAGE_GET_FAILED",
    "POSITION_LEVERAGE_RESPONSE_UNVERIFIED",
    "POSITION_LEVERAGE_ROW_UNVERIFIED",
    "POSITION_MODE_GET_FAILED",
    "POSITION_MODE_RESPONSE_UNVERIFIED",
    "RISK_LIMIT_DUPLICATE_POSITION_SIDE",
    "RISK_LIMIT_GET_FAILED",
    "RISK_LIMIT_RESPONSE_UNVERIFIED",
    "RISK_LIMIT_ROW_UNVERIFIED",
    "RISK_LIMIT_SYMBOL_MISMATCH",
    "STOP_PAGE_GET_FAILED",
    "STOP_PAGE_OVERFLOW",
    "STOP_PAGE_RESPONSE_UNVERIFIED",
))


def safe_venue_read_reason(error: BaseException) -> str | None:
    reason = error.args[0] if type(error) is VenueReadHalted and len(error.args) == 1 else None
    return reason if type(reason) is str and reason in _SAFE_VENUE_READ_REASONS else None

# Ordinary outcomes the continuous monitor may repeat after.
ORDINARY = frozenset({
    "V40_APP_CYCLE_COMPLETE", "V40_APP_WAIT_GENUINE_STAGE2",
    "V40_APP_FOUR_SLOTS_OCCUPIED", "V40_APP_VOL30_SKIP",
    "V40_APP_FROZEN_ADMISSION_REJECTED", "V40_APP_ENTRY_PERMIT_UNAVAILABLE",
    "V40_APP_ENTRY_NOT_FILLED", "V40_APP_COMPLETED_CANDLE_PENDING",
    "V40_APP_LEADER_LEASE_HELD", "V40_APP_FROZEN_LOT_UNQUANTIZABLE_REJECTED",
    "V40_APP_LEGACY_RECOVERY_REQUIRED",
    "V40_APP_OPEN_FUNDING_RECONCILIATION_PENDING",
})


class V40PortfolioApplicationHalted(RuntimeError):
    """Fixed nonsecret status codes only."""


class V40ReadOnlyMexcClient:
    """Paper-mode transport boundary: forward GETs, reject every private POST."""
    def __init__(self,delegate:Any)->None:
        self.delegate=delegate

    async def _private_get(self,path:str,params:Any=None)->Any:
        return await self.delegate._private_get(path,params)

    async def _public_get(self,path:str,params:Any=None)->Any:
        return await self.delegate._public_get(path,params)

    async def _private_post(self,*_args:Any,**_kwargs:Any)->Any:
        raise V40PortfolioApplicationHalted("V40_APP_READ_ONLY_POST_FORBIDDEN")

    async def close(self)->None:
        await self.delegate.close()


@dataclass
class V40AppCycleReport:
    status: str
    slots_in_use: int = 0
    events: list[str] = field(default_factory=list)
    signal_id: int | None = None
    symbol: str | None = None
    modeled_notional_usdt: float | None = None
    order_contracts: str | None = None
    child_count: int | None = None
    funding_by_logical: dict[str, str] = field(default_factory=dict)
    funding_pending: dict[str, dict[str, Any]] = field(default_factory=dict)
    trim_required_usdt: str | None = None
    account_identity_verified: bool = False
    order_post_may_have_occurred: bool = False
    # No cycle grants blanket live authorization. Report the signal-specific
    # entry permit separately, without claiming that a venue order was posted.
    live_authorization: bool = False
    entry_permit_result: str = "NOT_REQUESTED"
    review_monitor_only: bool = False
    review_inventory: dict[str, Any] = field(default_factory=dict)
    observed_entry_plan: dict[str, Any] = field(default_factory=dict)
    entry_outcome: dict[str, Any] = field(default_factory=dict)
    unowned_inventory: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ordinary(self) -> bool:
        """A verified, non-ambiguous outcome the monitor may repeat after."""
        return self.status in ORDINARY or self.status == "V40_APP_ENTRY_OPENED"


class V40PortfolioApplication:
    def __init__(
        self, *, env: dict[str, str], source_pool: Any, runtime_pool: Any,
        client: Any, public_get: Any, caps: LiveCaps,
        permit_provider: Callable[[int, str], Any] | None = None,
        notifier: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
        daily_loss: Callable[[], Awaitable[D]] | None = None,
        clock_s: Callable[[], float] | None = None, cost_bps: float = 100.0,
        holder_id: str = "v40-portfolio-application",
        position_events: Any = None,
    ) -> None:
        from app.t100_live_leader_fencing import (
            LeaderLeaseCoordinator,
            PostgresLeaderLeaseStore,
        )
        from app.t100_v40_logical_accounting import V40LogicalAccounting

        if type(caps) is not LiveCaps or cost_bps not in (100.0, 200.0):
            raise V40PortfolioApplicationHalted("V40_APP_CONFIGURATION_INVALID")
        self.env, self.caps, self.cost_bps = env, caps, cost_bps
        self.client, self.public_get = client, public_get
        self.probe = ReadOnlyMexcProbe(client)
        self.clock_s = clock_s or time.time
        # The existing executor lease: one mutating executor per account,
        # shared with the legacy single-order coordinator (same lease name).
        self.leases = LeaderLeaseCoordinator(PostgresLeaderLeaseStore(runtime_pool))
        self.holder_id = holder_id
        self.lease = None
        self.executor = V40LogicalPositionExecutor(
            pool=runtime_pool, client=client,
            clock_ms=lambda: int(self.clock_s() * 1000), fence=self._fence,
        )
        self.accounting = V40LogicalAccounting(executor=self.executor)
        self.executor.notification_events = []
        self._expiry_notified: set[int] = set()
        self._funding_pending_notified: set[str] = set()
        self.source_pool = source_pool
        self.source = PostgresV40Stage2Source(source_pool, restricted_source_reader=True)
        self.permit_provider = permit_provider or (lambda signal_id, symbol: None)
        self.notifier = notifier
        self.daily_loss = daily_loss or self._venue_daily_loss
        self.position_events = position_events
        self.frozen_rejections: dict[int, V40FrozenRejection] = {}
        # Process-local observation only; never reconstruct a pre-incident snapshot.
        self._review_baseline: tuple | None = None
        from app.t100_v40_legacy_recovery_guard import V40LegacyRecoveryGuard
        self.legacy_recovery = V40LegacyRecoveryGuard(pool=runtime_pool, client=client)

    # ------------------------------------------------------------------
    async def _fence(self) -> None:
        if self.lease is None:
            raise V40PortfolioApplicationHalted("V40_APP_NO_LEADER_LEASE")
        await self.leases.require_current(self.lease)

    async def _notify(self, kind: str, **payload: Any) -> None:
        if self.notifier is not None:
            try:
                await self.notifier(kind, payload)
            except Exception:  # noqa: BLE001 - notices never change state
                pass

    async def _permit(
        self, signal_id: int, symbol: str, *, management: bool = True,
        exchange_leverage_plan: Any = None,
        projected_open_position_count_after_entry: int | None = None,
        current_contract_lots_ticks_and_liquidity_verified: bool = False,
        strategy_entry_contracts: D | None = None,
    ) -> Any:
        """Collect a permit without changing legacy two-argument test providers."""
        if getattr(self.permit_provider, "contextual_permit_provider", False) is True:
            strategy_context = (
                {"strategy_entry_contracts": strategy_entry_contracts}
                if self.caps.strategy_sizing_only and not management else {}
            )
            result = self.permit_provider(
                signal_id, symbol, management=management,
                exchange_leverage_plan=exchange_leverage_plan,
                projected_open_position_count_after_entry=(
                    projected_open_position_count_after_entry
                ),
                # run_cycle's signed UID/hedge/full-ownership guard has already
                # succeeded. Management also has the durable row and leader
                # lease; entry additionally passes the legacy recovery gate.
                account_ownership_verified=True,
                legacy_recovery_verified=True,
                current_contract_lots_ticks_and_liquidity_verified=(
                    current_contract_lots_ticks_and_liquidity_verified
                ),
                **strategy_context,
            )
        else:
            result = self.permit_provider(signal_id, symbol)
        if inspect.isawaitable(result):
            result = await result
        return result

    async def _venue_daily_loss(self) -> D:
        from app.t100_v40_canary_daily_loss import V40HistoryGetOnly, observe_daily_loss
        reader = V40HistoryGetOnly(
            self.public_get, api_key=self.env["MEXC_API_KEY"],
            api_secret=self.env["MEXC_API_SECRET"],
        )
        evidence = await observe_daily_loss(
            reader, now=datetime.fromtimestamp(self.clock_s(), timezone.utc),
        )
        if evidence.complete_history_verified is not True or evidence.realized_today_loss_usdt is None:
            raise V40PortfolioApplicationHalted("V40_APP_DAILY_LOSS_NOT_VERIFIED")
        return D(str(evidence.realized_today_loss_usdt))

    async def _bound(self, *, retry_transient: bool = True) -> bool:
        binding = await read_v40_account_uid_binding(
            key=self.env.get("MEXC_API_KEY", ""), secret=self.env.get("MEXC_API_SECRET", ""),
            pinned_uid_sha256=self.env.get("T100_V40_ACCOUNT_UID_SHA256", ""),
            client=self.public_get,
            **({"retry_transient": True} if retry_transient else {}),
        )
        self._uid_read_transient = (
            binding.account_uid_bound is not True
            and getattr(binding, "transient_read_unavailable", False) is True
        )
        return binding.account_uid_bound is True

    async def _logicals(self, *, include_closed_unaccounted: bool = False) -> list[dict[str, Any]]:
        async with self.executor.pool.acquire() as conn:
            if include_closed_unaccounted:
                rows = await conn.fetch(
                    "SELECT p.* FROM public.t100_v40_logical_positions p "
                    "LEFT JOIN public.t100_v40_logical_accounting a USING (logical_id) "
                    "WHERE p.state='CLOSED' AND p.position_id IS NOT NULL "
                    "AND a.logical_id IS NULL ORDER BY p.logical_id",
                )
            else:
                rows = await conn.fetch(
                    "SELECT * FROM public.t100_v40_logical_positions "
                    "WHERE state <> 'CLOSED' ORDER BY logical_id",
                )
        return [dict(r) for r in rows]

    async def _contract(self, symbol: str) -> dict[str, Any]:
        row = await self.client._public_get("/api/v1/contract/detail", {"symbol": symbol})
        if type(row) is not dict or row.get("symbol") != symbol or row.get("apiAllowed") is not True:
            raise V40PortfolioApplicationHalted("V40_APP_CONTRACT_TERMS_UNVERIFIED")
        return row

    async def _candles(self, symbol: str, first: int, last: int) -> list[Any]:
        async with self.source_pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                return await conn.fetch(
                    CANDLES_SQL, symbol, datetime.fromtimestamp(first, timezone.utc),
                    datetime.fromtimestamp(last, timezone.utc),
                )

    async def _completed_bars(
        self, row: dict[str, Any], now_s: int,
    ) -> tuple[list[V40CompletedBar], bool]:
        """Every completed Min30 candle since the last processed one.

        Returns (bars, pending). An interior gap, or a missing candle older
        than the ingestion grace period, halts; a missing candle within the
        grace period is pending (processed bars stop before it)."""
        first = (
            row["last_completed_open_ts"] + BAR_SECONDS
            if row["last_completed_open_ts"] is not None
            else ((int(row["filled_at_ts"]) + BAR_SECONDS - 1) // BAR_SECONDS) * BAR_SECONDS
        )
        last = ((now_s - BAR_FINALITY_SECONDS) // BAR_SECONDS - 1) * BAR_SECONDS
        if last < first:
            return [], False
        rows = await self._candles(row["symbol"], first, last)
        bars = [V40CompletedBar(
            int(r["open_time"].timestamp()), D(str(r["open"])), D(str(r["high"])),
            D(str(r["low"])), D(str(r["close"])),
        ) for r in rows]
        expected = list(range(first, last + BAR_SECONDS, BAR_SECONDS))
        got = [b.open_ts for b in bars]
        if got == expected:
            return bars, False
        if got != expected[:len(got)]:
            raise V40PortfolioApplicationHalted("V40_APP_COMPLETED_CANDLE_GAP")
        missing_close = expected[len(got)] + BAR_SECONDS
        if now_s - missing_close > CANDLE_INGESTION_GRACE_SECONDS:
            raise V40PortfolioApplicationHalted("V40_APP_COMPLETED_CANDLE_MISSING")
        return bars, True

    async def _assets(self) -> dict[str, Any]:
        rows = [a for a in await self.probe.raw_account_assets() if a.get("currency") == "USDT"]
        if len(rows) != 1:
            raise V40PortfolioApplicationHalted("V40_APP_USDT_WALLET_NOT_UNIQUE")
        return rows[0]

    async def _quota(self, symbol: str, bar_open: int) -> tuple[D, D]:
        """Frozen shared 5% turnover quota for (symbol, bar): (free, used).

        Quota = 5% of the strictly-prior completed bar's turnover; usage is
        the value of every fill already executed in this bar: entry, delayed
        exit, trim and trail-exit children (durable child journal) AND native
        stop fills (durable stop-fill journal, migration 050)."""
        async with self.source_pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                amount = await conn.fetchval(
                    "SELECT amount FROM public.candles WHERE symbol=$1 AND "
                    "interval='Min30' AND open_time=$2", symbol,
                    datetime.fromtimestamp(bar_open - BAR_SECONDS, timezone.utc),
                )
        if amount is None:
            raise V40PortfolioApplicationHalted("V40_APP_PRIOR_TURNOVER_UNAVAILABLE")
        size = D(str((await self._contract(symbol))["contractSize"]))
        async with self.executor.pool.acquire() as conn:
            invalid = await conn.fetchval(
                "SELECT count(*) FROM public.t100_v40_child_orders c "
                "JOIN public.t100_v40_logical_positions p USING (logical_id) "
                "WHERE p.symbol=$1 AND c.bar_open_ts=$2 "
                "AND c.state='RECONCILED' AND c.filled_contracts>0 AND "
                "(c.avg_price IS NULL OR c.avg_price<=0 OR c.fee_usdt IS NULL)", symbol, bar_open,
            ) + await conn.fetchval(
                "SELECT count(*) FROM public.t100_v40_native_stop_fills WHERE symbol=$1 "
                "AND bar_open_ts=$2 AND (filled_contracts<0 OR "
                "(filled_contracts=0 AND avg_price IS NOT NULL) OR "
                "(filled_contracts>0 AND (avg_price IS NULL OR avg_price<=0 "
                "OR fee_usdt IS NULL)))", symbol, bar_open,
            )
            if invalid:
                raise V40PortfolioApplicationHalted("V40_APP_FILL_ECONOMICS_UNVERIFIED")
            used = await conn.fetchval(
                "SELECT coalesce(sum(c.filled_contracts * c.avg_price), 0) "
                "FROM public.t100_v40_child_orders c JOIN public.t100_v40_logical_positions p "
                "USING (logical_id) WHERE p.symbol=$1 AND c.bar_open_ts=$2 "
                "AND c.state='RECONCILED'", symbol, bar_open,
            )
            stopped = await conn.fetchval(
                "SELECT coalesce(sum(filled_contracts * avg_price), 0) "
                "FROM public.t100_v40_native_stop_fills WHERE symbol=$1 "
                "AND bar_open_ts=$2", symbol, bar_open,
            )
        used = (D(str(used)) + D(str(stopped))) * size
        quota = D(str(amount)) * TURNOVER_FRACTION
        return max(D(0), quota - used), used

    # ------------------------------------------------------------------
    async def _review_reconciliation(
        self, logicals: list[dict[str, Any]], positions: list[dict[str, Any]],
        stops: list[dict[str, Any]], *, verified_sets: list | None = None,
    ) -> dict[str, Any]:
        """Observe a position-specific disappearance; never settle or release it."""
        ids = tuple(sorted(str(r["position_id"]) for r in logicals if r.get("position_id")))
        if not ids or len(ids) != len(logicals) or len(set(ids)) != len(ids):
            self._review_baseline = None
            return {"status": "LEDGER_IDENTITIES_INCOMPLETE"}
        ledger_symbols = {str(r["position_id"]): r["symbol"] for r in logicals}
        current = {str(p.get("positionId")) for p in positions}
        if any(ledger_symbols.get(str(p.get("positionId"))) != p.get("symbol")
               for p in positions):
            self._review_baseline = None
            return {"status": "POSITION_IDENTITY_OR_SYMBOL_DRIFT"}
        if len(current) == len(positions) and current == set(ids):
            self._review_baseline = (ids, deepcopy(positions), deepcopy(stops))
            return {"status": "BASELINE_OBSERVED_NONAUTHORIZING"}
        baseline = self._review_baseline
        if baseline is None or baseline[0] != ids:
            return {"status": "NO_MATCHING_PRIOR_OBSERVATION"}
        missing = set(ids) - current
        if len(missing) != 1:
            self._review_baseline = None
            return {"status": "MULTIPLE_OR_NO_TARGET_ABSENCES"}
        pid = next(iter(missing))
        row = next(r for r in logicals if str(r["position_id"]) == pid)
        if row["state"] != "REVIEW":
            self._review_baseline = None
            return {"status": "ABSENT_POSITION_NOT_IN_REVIEW"}
        observed = compare_emergency_inventory(
            target_position_id=pid, ledger_position_ids=ids,
            before_positions=baseline[1], before_stops=baseline[2],
            after_positions=positions, after_stops=stops,
        )
        report = asdict(observed)
        report["logical_id"] = row["logical_id"]
        if not observed.target_absent_observed:
            self._review_baseline = None
            return report
        # Exact closed-position history and funding reads are supplementary
        # evidence, not order/deal reconciliation or a durable accounting write.
        try:
            record = await self.accounting._closed_record(row)
            validate_closed_position_record(row, record)
            funding = await self.accounting.collect_funding(pid, row["symbol"])
            observed_funding = sum((D(str(r["funding"])) for r in funding), D(0))
            venue_funding = D(str(record["holdFee"]))
            if (
                not observed_funding.is_finite() or not venue_funding.is_finite()
                or abs(observed_funding - venue_funding) > D("0.00000001")
            ):
                raise ValueError("funding mismatch")
            report["closed_record_and_funding_observed"] = True
            report["recorded_close_fills"] = await self.accounting.observe_recorded_close_fills(
                row, record, verified_sets=verified_sets,
            )
        except Exception:
            report["closed_record_and_funding_observed"] = False
        return report

    async def _observe_review_inventory(
        self, logicals: list[dict[str, Any]], report: V40AppCycleReport,
    ) -> None:
        """Venue GET-only monitoring while REVIEW blocks all execution.

        Verified fills may be journaled; coverage is not stop certification.
        Never mutate position state or infer ownership from symbol alone.
        """
        report.review_monitor_only = True
        try:
            positions = await self.probe.raw_open_positions()
            stops = await self.probe.raw_open_stops()
            orders = await self.probe.raw_open_order_counts()
            if not await self._bound():
                report.account_identity_verified = False
                self._review_baseline = None
                report.review_inventory = {"status": "ACCOUNT_IDENTITY_DRIFT"}
                return
            owned = {r["symbol"] for r in logicals}
            live_stops = [s for s in stops if s.get("state") == 1]
            details = []
            for row in logicals:
                symbol = row["symbol"]
                matches = [p for p in positions if p.get("symbol") == symbol]
                if len(matches) > 1:
                    status = "AMBIGUOUS_POSITION"
                elif matches and (
                    not row.get("position_id")
                    or str(matches[0].get("positionId")) != str(row["position_id"])
                ):
                    status = "POSITION_IDENTITY_UNVERIFIED"
                else:
                    try:
                        result = assess_protection(
                            position=matches[0] if matches else None,
                            stops=live_stops, symbol=symbol,
                            logical_stop_price=D(row["native_stop_price"]),
                        )
                        status = result.status
                    except Exception:
                        status = "STOP_COVERAGE_UNVERIFIED"
                details.append({
                    "logical_id": row["logical_id"],
                    "symbol": symbol,
                    "ledger_state": row["state"],
                    "observed_positions": len(matches),
                    "observed_live_stops": sum(
                        s.get("symbol") == symbol for s in live_stops
                    ),
                    "coverage_status": status,
                })
            verified_sets = []
            report.review_inventory = {
                "status": "OBSERVED_NONAUTHORIZING",
                "positions": len(positions),
                "live_stops": len(live_stops),
                "open_orders": orders["sumCount"],
                "unowned_symbol_positions": sum(
                    p.get("symbol") not in owned for p in positions
                ),
                "unowned_symbol_stops": sum(
                    s.get("symbol") not in owned for s in live_stops
                ),
                "logicals": details,
                "reconciliation": await self._review_reconciliation(
                    logicals, positions, live_stops, verified_sets=verified_sets,
                ),
            }
            if not await self._bound():
                report.account_identity_verified = False
                self._review_baseline = None
                report.review_inventory = {"status": "ACCOUNT_IDENTITY_DRIFT"}
                return
            if verified_sets:
                await self._fence()
                from app.t100_live_fill_ledger import PostgresVerifiedFillLedger
                ledger = PostgresVerifiedFillLedger(self.executor.pool)
                # Each order and its deals commit atomically. Partial batches
                # remain valid evidence, never a completed recovery claim.
                for fill_set in verified_sets:
                    await ledger.persist(fill_set)
                report.review_inventory["reconciliation"]["recorded_fill_sets_persisted"] = len(verified_sets)
        except Exception:
            self._review_baseline = None
            report.review_inventory = {"status": "INVENTORY_UNVERIFIED"}

    async def run_emergency_recovery(
        self, logical_id: str, *, approval: Any = None,
    ) -> Any:
        """Explicit owner-approved REVIEW recovery; never called by run_cycle."""
        from app.t100_v40_portfolio_emergency_recovery import (
            V40PortfolioEmergencyRecovery,
        )
        return await V40PortfolioEmergencyRecovery(self).recover(
            logical_id, approval=approval,
        )

    async def run_emergency_residual(
        self, logical_id: str, *, approval: Any = None,
    ) -> Any:
        """Separately supervised residual recovery; never an automatic retry."""
        from app.t100_v40_portfolio_emergency_recovery import (
            V40PortfolioEmergencyRecovery,
        )
        return await V40PortfolioEmergencyRecovery(self).recover_residual(
            logical_id, approval=approval,
        )

    async def _precheck_read_degraded(
        self, report: V40AppCycleReport, error: VenueReadHalted, *,
        endpoint: str, logicals: list[dict[str, Any]] | None = None,
        positions: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Only a classified transient pre-management GET may defer a cycle.

        Empty durable inventory is a prerequisite, NOT proof the venue is flat.
        Do not enter management/admission or mark REST reconciled. A subsequent
        cycle must re-read UID, mode, durable inventory, positions and stops.
        All known exposure, unknown rejection, schema/identity and post-order
        failures retain the existing hard halt.
        """
        from app.mexc_trade import get_failure_evidence

        failure = get_failure_evidence(error)
        if (failure is None or not failure.retryable or failure.endpoint != endpoint
                or endpoint not in _PRECHECK_READ_REASONS
                or safe_venue_read_reason(error) != _PRECHECK_READ_REASONS[endpoint]
                or report.order_post_may_have_occurred):
            return False
        if logicals is None:
            logicals = await self._logicals()
        if logicals or positions:
            return False
        self._review_baseline = None
        report.status = PRECHECK_READ_DEGRADED
        report.events.append("precheck:" + failure.endpoint + ":" + failure.failure_class)
        return True

    async def run_cycle(self) -> V40AppCycleReport:
        from app.t100_live_leader_fencing import LeaderLeaseHalted

        report = V40AppCycleReport("V40_APP_CYCLE_COMPLETE")
        now_s = int(self.clock_s())
        bar_open = (now_s // BAR_SECONDS) * BAR_SECONDS
        try:
            self.lease = await self.leases.acquire(self.holder_id)
        except LeaderLeaseHalted:
            self.lease = None
            report.status = "V40_APP_LEADER_LEASE_HELD"
            return report
        if self.position_events is not None:
            report.events.extend(self.position_events.drain_report())
        # Every UID bookend needs a fresh matching response; bounded retries
        # are GET-only. On a flat ledger, a classified read outage uses the
        # existing bounded degraded-monitor loop without allowing any POST.
        if not await self._bound(retry_transient=True):
            self._review_baseline = None
            report.status = "V40_APP_ACCOUNT_UID_BINDING_NOT_VERIFIED"
            if getattr(self, "_uid_read_transient", False) and not await self._logicals():
                report.status = PRECHECK_READ_DEGRADED
                report.events.append("precheck:ACCOUNT_UID:TRANSIENT_READ_UNAVAILABLE")
            return report
        report.account_identity_verified = True
        try:
            mode = await self.probe.raw_position_mode()
        except VenueReadHalted as error:
            if await self._precheck_read_degraded(report, error, endpoint="POSITION_MODE"):
                return report
            raise
        if mode != 1:
            report.status = "V40_APP_HEDGE_MODE_REQUIRED"
            return report
        logicals = await self._logicals()
        if any(r["state"] == "REVIEW" for r in logicals):
            report.status = "V40_APP_OPERATOR_REVIEW_REQUIRED"
            report.slots_in_use = len(logicals)
            await self._observe_review_inventory(logicals, report)
            await self._notify(
                "review", logical=[r["logical_id"] for r in logicals
                                  if r["state"] == "REVIEW"],
                inventory_status=report.review_inventory["status"],
                positions=report.review_inventory.get("positions", "unverified"),
                coverage=[r["coverage_status"]
                          for r in report.review_inventory.get("logicals", [])],
            )
            return report
        self._review_baseline = None
        owned = {r["symbol"] for r in logicals}
        try:
            positions = await self.probe.raw_open_positions()
        except VenueReadHalted as error:
            if await self._precheck_read_degraded(
                report, error, endpoint="OPEN_POSITIONS", logicals=logicals,
            ):
                return report
            raise
        try:
            stops = await self.probe.raw_open_stops()
        except VenueReadHalted as error:
            if await self._precheck_read_degraded(
                report, error, endpoint="OPEN_STOPS", logicals=logicals, positions=positions,
            ):
                return report
            raise
        # Flag-gated manual reconciliation: adopt an unowned venue position that
        # exactly matches a durably reserved zero-fill attempt. A failed or
        # ambiguous adoption leaves the unowned-exposure halt in place; a
        # successful adoption re-owns the symbol and the cycle continues.
        if self._manual_reconciliation_enabled() and any(
            p["symbol"] not in owned for p in positions
        ):
            adopted = await self._adopt_manual_entries(report, positions)
            if any(r.get("result") == "ADOPTED_PROTECTED" for r in adopted):
                logicals = await self._logicals()
                owned = {r["symbol"] for r in logicals}
        # Reporting only: one notice per unconsumed reservation whose
        # admission bar has ended. Never changes a reservation or a decision.
        if self._manual_reconciliation_enabled():
            await self._report_expired_reservations()
        if any(p["symbol"] not in owned for p in positions) or any(
            s["symbol"] not in owned for s in stops if s.get("state") == 1
        ):
            report.status = "V40_APP_UNOWNED_VENUE_EXPOSURE"
            report.unowned_inventory = unowned_inventory_observations(logicals, positions, stops)
            return report

        pending_candles = False
        try:
            # 1. Flag-gated manual reconciliation: journal verified external
            #    (manual) closes BEFORE normal management, so a manual close is
            #    journaled while the logical is still OPEN and the subsequent
            #    reconcile sees an already-closed row (no-op). A native-stop
            #    close is excluded via the stable finished-stop history and is
            #    journaled by the normal path instead.
            if self._manual_reconciliation_enabled():
                await self._reconcile_manual_exits(report, positions)
            # 2. Exit decisions of every completed bar (and reconciliation of
            #    every position EVERY cycle, candle or not).
            for row in logicals:
                if await self._manage(row, report, now_s, bar_open) == "PENDING":
                    pending_candles = True
                if report.status != "V40_APP_CYCLE_COMPLETE":
                    return report
            # 3. Funding settlements (durable) and final accounting.
            for row in await self._logicals():
                if row["state"] in ("OPEN", "CLOSING") and row["position_id"]:
                    logical_id = row["logical_id"]
                    try:
                        _new, total = await self.accounting.sync_funding(row)
                    except V40OpenFundingTotalMismatch as error:
                        # Known, owned open position; complete GETs disagree on
                        # monetary total. Retry without publishing unverified
                        # funding or admitting new exposure. Existing position
                        # reconciliation and protection continue every cycle.
                        report.funding_pending[logical_id] = {
                            "symbol": row["symbol"], **error.diagnostic,
                        }
                        report.events.append(f"{logical_id}:V40_OPEN_FUNDING_RECONCILIATION_PENDING")
                        if logical_id not in self._funding_pending_notified:
                            self._funding_pending_notified.add(logical_id)
                            await self._notify("funding_accounting_mismatch",
                                logical=logical_id, symbol=row["symbol"], code=str(error))
                        continue
                    report.funding_by_logical[logical_id] = str(total)
                    if logical_id in self._funding_pending_notified:
                        self._funding_pending_notified.discard(logical_id)
                        await self._notify("funding_accounting_recovered",
                            logical=logical_id, symbol=row["symbol"])
            for row in await self._logicals(include_closed_unaccounted=True):
                accounting_status = await self.accounting.finalize(row)
                report.events.append(f"{row['logical_id']}:{accounting_status}")
                if accounting_status == "V40_ACCOUNTING_FINAL_RECORDED":
                    await self._notify(
                        "accounting_finalized",
                        **await self._accounting_notice_payload(row, report.slots_in_use),
                    )
        except V40LogicalPositionExecutorHalted as error:
            return await self._halt(report, "V40_APP_MANAGEMENT_HALT", str(error))
        except V40PortfolioApplicationHalted as error:
            report.status = str(error)
            return report
        except Exception as error:
            from app.t100_v40_logical_accounting import V40LogicalAccountingHalted
            if isinstance(error, V40LogicalAccountingHalted):
                return await self._halt(report, "V40_APP_ACCOUNTING_HALT", str(error))
            raise
        if pending_candles:
            # A completed candle is not ingested yet: no trim/admission may
            # run before that bar's exit decision (frozen ordering).
            report.status = "V40_APP_COMPLETED_CANDLE_PENDING"
            report.slots_in_use = len(await self._logicals())
            return report

        # 3. Preserve the prior-close plan; 4. delayed exits, then its trims;
        # 5. admission. This is replay_v12.risk_open's exact internal order.
        try:
            trim_plans = await self._risk_trim_plan(report, bar_open)
            for row in await self._logicals():
                if row["state"] == "CLOSING":
                    free, _used = await self._quota(row["symbol"], bar_open)
                    out = await self.executor.reconcile(
                        await self._permit(row["signal_id"], row["symbol"]),
                        row["logical_id"], reference_price=await self._fair(row["symbol"]),
                        quota_free_usdt=free,
                    )
                    await self._record(report, out, symbol=row["symbol"], extra={
                        "position_id": str(row["position_id"]) if row.get("position_id") else None,
                        "original_contracts": str(row["filled_contracts"]),
                        "previous_stop": str(row["native_stop_price"]),
                        "intended_close_contracts": str(out.filled_contracts),
                        "closed_contracts": str(out.filled_contracts),
                        "remaining_contracts": str(out.hold_contracts),
                        "venue_hold_contracts": str(out.hold_contracts),
                    })
                    if out.state == "REVIEW":
                        return report
            trimmed = await self._execute_risk_trims(report, trim_plans, bar_open)
            if trimmed is not None:
                return trimmed
        except V40LogicalPositionExecutorHalted as error:
            return await self._halt(report, "V40_APP_MANAGEMENT_HALT", str(error))
        except V40PortfolioApplicationHalted as error:
            report.status = str(error)
            return report

        logicals = await self._logicals()
        report.slots_in_use = len(logicals)
        if report.funding_pending:
            # Funding economics are not settled: keep admission paused, not
            # the position manager. Normal exit/trim logic above remains intact.
            report.status = "V40_APP_OPEN_FUNDING_RECONCILIATION_PENDING"
        else:
            await self._entry(report, owned={r["symbol"] for r in logicals},
                              now_s=now_s, bar_open=bar_open)
        if report.status == PRECHECK_READ_DEGRADED:
            return report
        # Bookend 2: the same pinned account after everything above.
        if report.ordinary and not await self._bound():
            report.status = "V40_APP_ACCOUNT_UID_BINDING_DRIFT"
            report.account_identity_verified = False
            if (getattr(self, "_uid_read_transient", False)
                    and not report.order_post_may_have_occurred
                    and report.slots_in_use == 0):
                report.status = PRECHECK_READ_DEGRADED
                report.events.append("precheck:ACCOUNT_UID:TRANSIENT_READ_UNAVAILABLE")
            return report
        report.account_identity_verified = report.status != "V40_APP_ACCOUNT_UID_BINDING_DRIFT"
        return report

    async def _halt(self, report: V40AppCycleReport, status: str, code: str) -> V40AppCycleReport:
        report.status = status
        report.events.append(code)
        await self._notify("halt", code=code)
        return report

    async def _record(self, report: V40AppCycleReport, out: V40LogicalOutcome,
                      *, symbol: str | None = None,
                      extra: dict[str, Any] | None = None) -> None:
        report.events.append(f"{out.logical_id}:{out.status}")
        report.order_post_may_have_occurred |= out.order_post_may_have_occurred
        if out.state in ("CLOSED", "REVIEW", "CLOSING") or out.order_post_may_have_occurred:
            payload = {
                "logical": out.logical_id,
                "symbol": symbol or report.symbol or "unknown",
                "state": out.state, "stop": str(out.native_stop_price),
                "filled_contracts": str(out.filled_contracts),
                "hold_contracts": str(out.hold_contracts),
                "status": out.status,
                "children_posted": str(out.children_posted),
                "order_post_may_have_occurred": out.order_post_may_have_occurred,
            }
            if extra:
                payload.update(extra)
            await self._notify(out.status, **payload)
        if out.state == "REVIEW":
            report.status = "V40_APP_OPERATOR_REVIEW_REQUIRED"

    async def _fair(self, symbol: str) -> D:
        ticker = await self.client._public_get("/api/v1/contract/ticker", {"symbol": symbol})
        return D(str(ticker["fairPrice"]))

    async def _manage(self, row: dict[str, Any], report: V40AppCycleReport,
                      now_s: int, bar_open: int) -> str | None:
        permit = await self._permit(row["signal_id"], row["symbol"])

        def _row_extra(current: dict[str, Any], out: V40LogicalOutcome) -> dict[str, Any]:
            """Pass-through reporting facts; never a fresh calculation."""
            return {
                "position_id": str(current["position_id"]) if current.get("position_id") else None,
                "original_contracts": str(current["filled_contracts"]),
                "previous_stop": str(current["native_stop_price"]),
                "intended_close_contracts": str(out.filled_contracts),
                "closed_contracts": str(out.filled_contracts),
                "remaining_contracts": str(out.hold_contracts),
                "venue_hold_contracts": str(out.hold_contracts),
                "verified_stop": str(out.native_stop_price),
            }

        if row["state"] in ("ENTERING", "OPEN"):
            async def quota() -> D:
                return (await self._quota(row["symbol"], bar_open))[0]

            out = await self.executor.reconcile(
                permit, row["logical_id"], reference_price=await self._fair(row["symbol"]),
                quota_free_usdt=quota,
            )
            if out.status not in ("V40_LOGICAL_POSITION_PROTECTED", "V40_LOGICAL_NO_ACTION"):
                await self._record(report, out, symbol=row["symbol"],
                                   extra=_row_extra(row, out))
            if out.state != "OPEN":
                return None
        if row["state"] == "CLOSING":
            return None
        state = await self.executor.load(row["logical_id"])
        bars, pending = await self._completed_bars(state, now_s)
        tick = D(str((await self._contract(row["symbol"]))["priceUnit"]))

        async def quota_now() -> D:
            return (await self._quota(row["symbol"], bar_open))[0]

        current = state
        for bar in bars:
            # A fresh venue price resolves a tightened level the market has
            # already crossed (frozen exit at the open, never a halt).
            out = await self.executor.process_completed_bar(
                permit, row["logical_id"], bar, price_tick=tick, now_ts=now_s,
                market_price=await self._fair(row["symbol"]), quota_free_usdt=quota_now,
            )
            extra = _row_extra(current, out)
            fresh = await self.executor.load(row["logical_id"])
            extra.update({
                "protected_contracts": str(fresh["filled_contracts"]),
                "best_profit_pct": str(fresh["best_profit_pct"]),
                "trail_armed": fresh["trail_armed"] is True,
            })
            await self._record(report, out, symbol=row["symbol"], extra=extra)
            current = fresh
            if out.state != "OPEN" or report.status != "V40_APP_CYCLE_COMPLETE":
                return None
        return "PENDING" if pending else None

    async def _risk_trim_plan(
        self, report: V40AppCycleReport, bar_open: int,
    ) -> list[tuple[dict[str, Any], D]]:
        """Frozen prior-close plan over every held position, largest first."""
        logicals = [r for r in await self._logicals() if r["state"] in ("OPEN", "CLOSING")]
        if not logicals:
            return []
        asset = await self._assets()
        positions = {p["symbol"]: p for p in await self.probe.raw_open_positions()}
        marks, equity, gross = {}, D(str(asset["cashBalance"])), D(0)
        for row in logicals:
            position = positions.get(row["symbol"])
            if position is None:
                # Normal reconciliation ran first; a flat logical will be
                # finalized and cannot receive an opening trim.
                continue
            prior = await self._candles(row["symbol"], bar_open - BAR_SECONDS, bar_open - BAR_SECONDS)
            if not prior:
                raise V40PortfolioApplicationHalted("V40_APP_PRIOR_CLOSE_UNAVAILABLE")
            close = D(str(prior[0]["close"]))
            size = D(str((await self._contract(row["symbol"]))["contractSize"]))
            hold, avg = D(str(position["holdVol"])), D(str(position["holdAvgPrice"]))
            marks[row["logical_id"]] = hold * size * close
            gross += hold * size * close
            equity += (avg - close) * hold * size
        reduce = frozen_risk_trim_notional(
            equity=equity, gross=gross, cost_bps=D(str(self.cost_bps)),
        )
        report.trim_required_usdt = str(reduce)
        if reduce <= 0:
            return []
        await self._notify("trim_required", notional=str(reduce))
        plans = []
        for row in sorted(logicals, key=lambda r: (-marks.get(r["logical_id"], D(0)), r["symbol"])):
            marked = marks.get(row["logical_id"], D(0))
            if reduce <= 0 or marked <= 0:
                continue
            fraction = min(D(1), reduce / marked)
            plans.append((row, fraction))
            reduce -= marked * fraction
        return plans

    async def _execute_risk_trims(
        self, report: V40AppCycleReport, plans: list[tuple[dict[str, Any], D]], bar_open: int,
    ) -> V40AppCycleReport | None:
        """Apply the preserved fractions to inventory left after delayed exits."""
        for row, fraction in plans:
            state = await self.executor.load(row["logical_id"])
            if state["state"] == "CLOSED":
                continue
            free, _used = await self._quota(row["symbol"], bar_open)
            out = await self.executor.trim(
                await self._permit(row["signal_id"], row["symbol"]), row["logical_id"],
                fraction=fraction, price=await self._fair(row["symbol"]),
                quota_free_usdt=free,
            )
            await self._record(report, out)
            if out.state == "REVIEW":
                return report
        return None

    async def _latch(self, signal: Any) -> None:
        """Durably record one frozen duplicate/capacity/admission rejection."""
        skip = signal.pre24_vol_pct >= VOL_SKIP_THRESHOLD
        record = frozen_rejection_for(
            signal, action="SKIP" if skip else "REJECT",
            reason="vol_ge_30" if skip else FROZEN_ADMISSION_REJECT,
        )
        await self.executor._execute(
            "INSERT INTO public.t100_v40_candidate_decisions (signal_id, symbol, "
            "admission_open_ts, pre24_vol_pct, action, reason) VALUES "
            "($1,$2,$3,$4,$5,$6) ON CONFLICT (signal_id) DO NOTHING",
            record.signal_id, record.symbol, record.admission_open_ts,
            record.pre24_vol_pct, record.action, record.reason,
        )
        self.frozen_rejections[record.signal_id] = record

    async def _entry(self, report: V40AppCycleReport, *, owned: set[str],
                     now_s: int, bar_open: int) -> None:
        batch = await self.source.latest_candidates(
            observed_at=datetime.fromtimestamp(now_s, timezone.utc),
        )
        async with self.executor.pool.acquire() as conn:
            stored = await conn.fetch(
                "SELECT * FROM public.t100_v40_candidate_decisions ORDER BY signal_id")
            for row in stored:
                record = V40FrozenRejection(
                    signal_id=row["signal_id"], symbol=row["symbol"],
                    admission_open_ts=row["admission_open_ts"],
                    pre24_vol_pct=row["pre24_vol_pct"], action=row["action"],
                    reason=row["reason"],
                )
                existing = self.frozen_rejections.get(record.signal_id)
                if existing is not None and existing != record:
                    report.status = "V40_APP_FROZEN_REJECTION_EVIDENCE_INVALID"
                    return
                self.frozen_rejections[record.signal_id] = record
            consumed = {r["signal_id"] for r in await conn.fetch(
                "SELECT signal_id FROM public.t100_v40_logical_positions",
            )}
            # Frozen order within a bar: admission precedes that bar's normal
            # exits (native stop or crossed trail, both at the open here). A
            # position so exited in THIS bar still holds its slot and symbol,
            # and is valued at its exit fill (= the open), before exit costs.
            exited = await conn.fetch(
                "SELECT p.logical_id, p.symbol, p.state, "
                "coalesce((SELECT sum(f.filled_contracts * coalesce(f.avg_price, 0)) "
                "  FROM public.t100_v40_native_stop_fills f WHERE f.logical_id=p.logical_id "
                "  AND f.bar_open_ts=$1), 0) + coalesce((SELECT sum(c.filled_contracts * "
                "  coalesce(c.avg_price, 0)) FROM public.t100_v40_child_orders c WHERE "
                "  c.logical_id=p.logical_id AND c.purpose='EXIT' "
                "AND c.exit_kind='normal_exit' AND c.bar_open_ts=$1 "
                "  AND c.state='RECONCILED'), 0) AS closed_value, "
                "coalesce((SELECT sum(coalesce(f.fee_usdt, 0)) FROM "
                "  public.t100_v40_native_stop_fills f WHERE f.logical_id=p.logical_id "
                "  AND f.bar_open_ts=$1), 0) + coalesce((SELECT sum(coalesce(c.fee_usdt, 0)) "
                "  FROM public.t100_v40_child_orders c WHERE c.logical_id=p.logical_id "
                "  AND c.purpose='EXIT' AND c.exit_kind='normal_exit' "
                "AND c.bar_open_ts=$1), 0) AS closed_fees "
                "FROM public.t100_v40_logical_positions p WHERE p.normal_exit_bar_ts=$1",
                bar_open,
            )
        exited_closed = [r for r in exited if r["state"] == "CLOSED"]
        owned = owned | {r["symbol"] for r in exited_closed}
        report.slots_in_use += len(exited_closed)
        # A signal that already produced a logical position is consumed:
        # never re-admitted after its position closes (exactly once).
        pending = tuple(sorted(
            (c for c in batch.candidates if c.signal_id not in consumed),
            key=lambda c: (c.admission_open_ts, c.signal_id),
        ))
        try:
            # Frozen decisions are made ONCE, when the signal is first
            # evaluated (its admission open): a signal for a held symbol is
            # a duplicate rejection and a signal meeting four occupied slots
            # a capacity rejection. Both are latched, so a slot or symbol
            # freed later in the bar (e.g. by a native stop) never admits it.
            undecided, _ = frozen_eligible_queue(
                pending, frozenset(self.frozen_rejections.values()),
            )
            # Flag-gated: an open manual zero-fill reservation occupies a slot
            # for admission, matching the lifecycle capacity check. A reserved
            # signal therefore blocks a frozen capacity decision exactly like a
            # live logical position does. Liveness follows the application
            # clock, the same source the reservation's bar is defined in.
            reserved_slots = 0
            if self._manual_reconciliation_enabled():
                async with self.executor.pool.acquire() as conn:
                    reserved_slots = await conn.fetchval(
                        "SELECT count(*) FROM public.t100_v40_manual_reservations "
                        "WHERE consumed_at IS NULL AND expires_at > "
                        "to_timestamp($1::double precision)",
                        int(self.clock_s()),
                    )
            full = report.slots_in_use + reserved_slots >= MAX_POSITIONS
            for c in undecided:
                if full or c.symbol in owned:
                    await self._latch(c)
            eligible, _ = frozen_eligible_queue(
                pending, frozenset(self.frozen_rejections.values()),
            )
        except V40CoordinatorHalted:
            report.status = "V40_APP_FROZEN_REJECTION_EVIDENCE_INVALID"
            return
        if full:
            report.status = "V40_APP_FOUR_SLOTS_OCCUPIED"
            return
        if not eligible:
            report.status = "V40_APP_WAIT_GENUINE_STAGE2"
            return
        signal = eligible[0]
        report.signal_id, report.symbol = signal.signal_id, signal.symbol
        if signal.pre24_vol_pct >= VOL_SKIP_THRESHOLD:
            await self._latch(signal)
            report.status = "V40_APP_VOL30_SKIP"
            return
        first_assets = await self._assets()
        equity = D(str(first_assets["equity"]))
        positions = await self.probe.raw_open_positions()
        gross = D(0)
        for row in exited:
            size = D(str((await self._contract(row["symbol"]))["contractSize"]))
            gross += D(str(row["closed_value"])) * size
            equity += D(str(row["closed_fees"]))
        for position in positions:
            size = D(str((await self._contract(position["symbol"]))["contractSize"]))
            gross += D(str(position["holdVol"])) * size * await self._fair(position["symbol"])
        _free, used = await self._quota(signal.symbol, bar_open)
        decision = admission(
            prior_bars=signal.prior_bars, admission_open_ts=signal.admission_open_ts,
            equity_usdt=float(equity), marked_existing_usdt=float(gross),
            stage1_atr7_pct=signal.stage1_atr7_pct, active_positions=report.slots_in_use,
            already_open_symbol=False, used_same_bar_usdt=float(used),
            cost_bps=self.cost_bps,
        )
        if decision.action != "ADMIT":
            await self._latch(signal)
            report.status = "V40_APP_FROZEN_ADMISSION_REJECTED"
            return
        report.modeled_notional_usdt = decision.modeled_notional_usdt
        row = await self._contract(signal.symbol)
        terms = {k: D(str(row[f])) for k, f in (
            ("size", "contractSize"), ("unit", "volUnit"), ("min", "minVol"),
            ("max", "maxVol"), ("tick", "priceUnit"),
        )}
        try:
            intent = EntryIntent.build(
                signal_id=signal.signal_id, symbol=signal.symbol,
                reference_price=D(str(signal.entry_reference_price)),
                notional_usdt=D(str(decision.modeled_notional_usdt)),
                contract_size=terms["size"], volume_step=terms["unit"],
                min_volume=terms["min"], max_volume=D("1e30"), price_tick=terms["tick"],
            )
            children = plan_child_volumes(
                intent.volume_contracts, min_vol=terms["min"], max_vol=terms["max"],
                vol_unit=terms["unit"],
            )
        except (ValueError, ArithmeticError):
            # Frozen V39.1: a lot that cannot be quantized is not entered.
            await self._latch(signal)
            report.status = "V40_APP_FROZEN_LOT_UNQUANTIZABLE_REJECTED"
            return
        report.order_contracts = str(intent.volume_contracts)
        report.child_count = len(children)
        limit = frozen_lot_risk_limit_exceeded(intent, SimpleNamespace(
            portfolio_notional_usdt=gross, current_account_equity_usdt=equity,
            realized_today_loss_usdt=(
                None if self.caps.strategy_sizing_only else await self.daily_loss()
            ),
        ), self.caps)
        if limit is not None:
            report.status = "V40_APP_" + limit
            return
        # Per-order leverage policy: MEXC's order/create accepts and requires
        # the explicit leverage when opening a position.  The current
        # position/leverage preference may still be an unopened contract's
        # default 1x; only contract/risk support for the configured 3x CROSS
        # order is authoritative here.  No account setting is mutated.
        settings = await self.probe.raw_position_leverage(signal.symbol)
        short = [r for r in settings if r["positionType"] == 2]
        tiers = (await self.probe.raw_account_risk_limits(signal.symbol))[signal.symbol]
        tier = [t for t in tiers if t["positionType"] == 2]
        if len(short) != 1 or len(tier) != 1:
            report.status = STATUS_EVIDENCE_INCOMPLETE
            return
        leverage_assessment = assess_v40_entry_leverage(
            configured_leverage=self.caps.leverage,
            contract_row=row,
            leverage_short_row=short[0],
            risk_short_row=tier[0],
        )
        if not leverage_assessment.feasible:
            report.status = leverage_assessment.status
            return
        cross_mode = leverage_assessment.contract_cross_verified
        # Bookend: the pinned account again, immediately before planning/POST.
        identity_bookended = await self._bound()
        if not identity_bookended:
            report.status = "V40_APP_ACCOUNT_UID_BINDING_DRIFT"
            report.account_identity_verified = False
            if (getattr(self, "_uid_read_transient", False)
                    and not report.order_post_may_have_occurred
                    and report.slots_in_use == 0):
                report.status = PRECHECK_READ_DEGRADED
                report.events.append("precheck:ACCOUNT_UID:TRANSIENT_READ_UNAVAILABLE")
            return
        second_assets = await self._assets()
        margin_bookended = all(
            first_assets.get(k) == second_assets.get(k)
            for k in ("equity", "availableBalance", "cashBalance", "positionMargin")
        )
        plan = assess_exact_v40_cross_leverage(V40CrossLeverageInputs(
            signal_id=signal.signal_id, symbol=signal.symbol,
            frozen_lot_notional_usdt=intent.notional_usdt,
            executable_intent_notional_usdt=intent.notional_usdt,
            current_gross_notional_usdt=gross, account_equity_usdt=equity,
            signed_available_initial_margin_usdt=D(str(second_assets["availableBalance"])),
            independent_fee_reserve_usdt=intent.notional_usdt * D("0.02"),
            required_remaining_margin_headroom_usdt=equity * D("0.05"),
            observed_contract_max_cross_leverage=(
                leverage_assessment.contract_max_cross_leverage
            ),
            observed_account_max_cross_leverage=(
                leverage_assessment.account_max_cross_leverage
            ),
            operator_max_cross_leverage=self.caps.leverage,
            required_exchange_cross_leverage=self.caps.leverage,
            account_cross_mode_verified=cross_mode,
            account_identity_bookended_verified=identity_bookended,
            available_margin_private_signed_get_verified=margin_bookended,
            per_contract_and_private_leverage_tiers_verified=(
                leverage_assessment.leverage_tiers_verified
            ),
            frozen_strategy_lot_and_signal_verified=(
                intent.signal_id == signal.signal_id and intent.symbol == signal.symbol
                and sum(children) == intent.volume_contracts
            ),
        )) if margin_bookended else None
        if plan is None or plan.status != STATUS_FEASIBLE:
            report.status = "V40_APP_EXACT_LOT_NO_MARGIN_PLAN_AT_CONFIGURED_LEVERAGE"
            return
        depth = await self.client._public_get(f"/api/v1/contract/depth/{signal.symbol}")
        vwap, filled = displayed_vwap(
            levels=[[D(str(p)), D(str(v))] for p, v, *_ in depth["bids"]],
            contract_size=terms["size"], requested_contracts=intent.volume_contracts,
            side="sell",
        )
        slip = (intent.reference_price - vwap) / intent.reference_price * D(10000)
        if filled != intent.volume_contracts or slip > self.caps.max_slippage_bps:
            report.status = "V40_APP_DISPLAYED_DEPTH_OR_SLIPPAGE_INSUFFICIENT"
            return
        # Legacy REVIEW/SUBMITTING records are reconciled by exact SQL and
        # signed venue evidence before any new exposure. Only the certified
        # TAG756 nontrade may be retained; every other ambiguity stays blocked.
        legacy = await self.legacy_recovery.inspect(
            integrated_open_positions=report.slots_in_use,
        )
        if legacy.verified is not True:
            report.status = "V40_APP_LEGACY_RECOVERY_REQUIRED"
            report.events.append(
                f"legacy:{legacy.status},unresolved={legacy.unresolved_intents},"
                f"origins_checked={legacy.origin_rows_checked},"
                f"stable={legacy.origin_observations_stable}"
            )
            return
        # Reporting only: use the already calculated exact lot and margin plan.
        # Never make notification delivery a dependency of order execution.
        try:
            report.observed_entry_plan = entry_plan_snapshot(
                intent, plan, children=children, contract_size=terms["size"],
                leverage=self.caps.leverage, slots_in_use=report.slots_in_use,
                observed_at_s=int(self.clock_s()),
            )
        except Exception:
            report.events.append("V40_MANUAL_PLAN_REPORT_UNAVAILABLE")
        permit = await self._permit(
            signal.signal_id, signal.symbol, management=False,
            exchange_leverage_plan=plan,
            projected_open_position_count_after_entry=report.slots_in_use + 1,
            current_contract_lots_ticks_and_liquidity_verified=True,
            strategy_entry_contracts=intent.volume_contracts,
        )
        report.entry_permit_result = (
            "UNAVAILABLE" if permit is None else "RETURNED"
        )
        if permit is None:
            report.status = "V40_APP_ENTRY_PERMIT_UNAVAILABLE"
            diagnostic = getattr(self.permit_provider, "last_status", None)
            if type(diagnostic) is str:
                report.events.append(f"permit:{diagnostic}")
            failures = getattr(self.permit_provider, "last_failures", ())
            if failures:
                report.events.append("permit_failures:" + ",".join(failures)[:900])
            return
        diagnostic = getattr(self.permit_provider, "last_status", None)
        if type(diagnostic) is str:
            report.events.append(f"permit:{diagnostic}")
        accepted = getattr(
            permit, "owner_risk_accepted_unverified_fields", frozenset(),
        )
        if accepted:
            report.events.append(
                "permit_risk_accepted_unverified:"
                + ",".join(sorted(accepted))[:900]
            )
        try:
            out = await self.executor.open_logical_position(
                permit, signal_id=signal.signal_id, symbol=signal.symbol,
                total_contracts=intent.volume_contracts,
                reference_price=intent.reference_price, stop_price=intent.stop_price,
                min_vol=terms["min"], max_vol=terms["max"], vol_unit=terms["unit"],
                price_tick=terms["tick"], leverage=self.caps.leverage,
            )
        except V40LogicalPositionExecutorHalted as error:
            report.status = "V40_APP_ENTRY_HALT"
            report.events.append(str(error))
            return
        report.slots_in_use = await self.executor.open_slots_in_use()
        report.status = {
            "V40_LOGICAL_POSITION_OPEN_PROTECTED": "V40_APP_ENTRY_OPENED",
            "V40_LOGICAL_ENTRY_NOT_FILLED": "V40_APP_ENTRY_NOT_FILLED",
        }.get(out.status, "V40_APP_OPERATOR_REVIEW_REQUIRED")
        # Reporting only: capture the reconciled fill facts for the entry
        # notice. Never changes the execution outcome or the reservation path.
        entry_extra: dict[str, Any] = {}
        try:
            filled_state = await self.executor.load(out.logical_id)
            entry_extra = {
                "position_id": str(filled_state["position_id"]) if filled_state.get("position_id") else None,
                "verified_stop": str(filled_state["native_stop_price"]),
                "protected_contracts": str(filled_state["filled_contracts"]),
            }
            report.entry_outcome = {
                "status": out.status,
                "filled_contracts": str(out.filled_contracts),
                "avg_fill_price": (str(filled_state["entry_price"])
                                   if filled_state.get("entry_price") else None),
                "native_stop_price": str(filled_state["native_stop_price"]),
            }
        except Exception:
            report.entry_outcome = {
                "status": out.status,
                "filled_contracts": str(out.filled_contracts),
            }
        await self._record(report, out, extra=entry_extra or None)
        # Flag-gated manual reconciliation: reserve a confirmed zero-fill
        # attempt within its original admission bar so a manually opened
        # replacement can later be adopted. Never automatic; a failed reserve
        # never changes the cycle's outcome or the existing halt behaviour.
        if (
            report.status == "V40_APP_ENTRY_NOT_FILLED"
            and report.observed_entry_plan
            and self._manual_reconciliation_enabled()
        ):
            await self._reserve_manual_zero_fill(report)

    # ------------------------------------------------------------------
    # Manual intervention reconciliation (flag-gated; never automatic)
    # ------------------------------------------------------------------
    def _manual_reconciliation_enabled(self) -> bool:
        from app.t100_v40_manual_reconciliation import enabled
        return enabled(self.env)

    async def _report_expired_reservations(self) -> None:
        """Reporting only: notice unconsumed reservations that expired.

        Uses the application clock, the same source the reservation's bar is
        defined in. One notice per signal per process; never changes any
        reservation, capacity decision or trading outcome.
        """
        try:
            async with self.executor.pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT signal_id, symbol, contracts, stop_price, "
                    "extract(epoch from expires_at)::bigint AS expiry_s "
                    "FROM public.t100_v40_manual_reservations "
                    "WHERE consumed_at IS NULL AND expires_at <= "
                    "to_timestamp($1::double precision)",
                    int(self.clock_s()),
                )
        except Exception:
            return
        for r in rows:
            key = int(r["signal_id"])
            if key in self._expiry_notified:
                continue
            self._expiry_notified.add(key)
            await self._notify("manual_reservation_expired", **{
                "signal_id": key, "symbol": r["symbol"],
                "contracts": str(r["contracts"]), "stop_price": str(r["stop_price"]),
                "reservation_expires_at_s": int(r["expiry_s"]),
            })

    async def _accounting_notice_payload(
        self, row: dict[str, Any], slots_in_use: int,
    ) -> dict[str, Any]:
        """Pass-through reporting facts from the finalized accounting record."""
        payload: dict[str, Any] = {
            "logical": row["logical_id"], "symbol": row["symbol"],
            "status": "V40_ACCOUNTING_FINAL_RECORDED",
            "leverage": str(self.caps.leverage),
            "slots_in_use": str(slots_in_use),
        }
        try:
            state = await self.executor.load(row["logical_id"])
            children = state.get("children") or []
            if any(str(c.get("external_oid") or "").startswith("v40m")
                   for c in children):
                payload["manual"] = True
        except Exception:
            pass
        try:
            async with self.executor.pool.acquire() as conn:
                record = await conn.fetchrow(
                    "SELECT entry_contracts, entry_price, closed_contracts, "
                    "close_avg_price, realised_usdt, fees_usdt, funding_usdt, "
                    "funding_records, closed_at_ms FROM public.t100_v40_logical_accounting "
                    "WHERE logical_id=$1", row["logical_id"],
                )
            if record is not None:
                payload.update({
                    "entry_contracts": str(record["entry_contracts"]),
                    "entry_price": str(record["entry_price"]),
                    "closed_contracts": str(record["closed_contracts"]),
                    "close_avg_price": str(record["close_avg_price"]),
                    "realised_usdt": str(record["realised_usdt"]),
                    "fees_usdt": str(record["fees_usdt"]),
                    "funding_usdt": str(record["funding_usdt"]),
                    "closed_at_ms": int(record["closed_at_ms"]),
                })
                if row.get("filled_at_ts"):
                    payload["duration_s"] = str(
                        max(0, int(record["closed_at_ms"]) // 1000 - int(row["filled_at_ts"])),
                    )
        except Exception:
            pass
        return payload

    async def _reserve_manual_zero_fill(self, report: V40AppCycleReport) -> None:
        """Reserve a confirmed zero-fill attempt; never changes the outcome."""
        from app.t100_v40_manual_reconciliation import reserve_zero_fill
        from app.t100_v40_manual_fill_reconciliation import ManualEvidenceError
        plan = report.observed_entry_plan
        try:
            tick = D(str((await self._contract(plan["symbol"]))["priceUnit"]))
            status = await reserve_zero_fill(self, plan, tick)
            report.events.append("manual:" + status)
            extra: dict[str, Any] = {}
            try:  # Reporting-only read of the durable reservation row.
                async with self.executor.pool.acquire() as conn:
                    expires = await conn.fetchval(
                        "SELECT extract(epoch from expires_at)::bigint FROM "
                        "public.t100_v40_manual_reservations WHERE signal_id=$1",
                        plan["signal_id"],
                    )
                if expires is not None:
                    extra["reservation_expires_at_s"] = int(expires)
                    extra["reservation_status"] = "RESERVED_ZERO_FILL"
            except Exception:
                pass
            await self._notify("manual_reconciled", **{
                "signal_id": plan["signal_id"], "symbol": plan["symbol"],
                "contracts": str(plan["order_contracts"]),
                "stop_price": str(plan["stop"]),
                "status": status, **extra,
            })
        except ManualEvidenceError as error:
            report.events.append("manual:reserve:" + str(error))
            await self._notify("manual_reconciled", **{
                "signal_id": plan["signal_id"], "symbol": plan["symbol"],
                "status": "RESERVE_FAILED:" + str(error),
            })
        except Exception:
            report.events.append("manual:reserve:unavailable")
            await self._notify("manual_reconciled", **{
                "signal_id": plan["signal_id"], "symbol": plan["symbol"],
                "status": "RESERVE_FAILED:unavailable",
            })

    async def _adopt_manual_entries(
        self, report: V40AppCycleReport, positions: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Adopt unowned positions matching an open reservation; never halts."""
        from app.t100_v40_manual_reconciliation import adopt_matching_entries
        # Only venue positions already bound to an open logical row are owned.
        logicals = await self._logicals()
        owned_position_ids = {str(r["position_id"]) for r in logicals if r.get("position_id")}
        results = []
        try:
            results = await adopt_matching_entries(
                self, positions=positions, owned_position_ids=owned_position_ids,
            )
        except Exception:
            pass
        for item in results:
            report.events.append("manual:" + str(item.get("result")))
            await self._notify("manual_reconciled", **{
                "signal_id": item.get("signal_id"), "symbol": item.get("symbol"),
                "position_id": item.get("position_id"), "status": item.get("result"),
                "contracts": str(item.get("contracts")) if item.get("contracts") is not None else None,
                "stop_price": str(item.get("stop_price")) if item.get("stop_price") is not None else None,
                "reservation_expires_at_s": item.get("reservation_expires_at_s"),
            })
        return results

    async def _reconcile_manual_exits(
        self, report: V40AppCycleReport, positions: list[dict[str, Any]],
    ) -> None:
        """Journal verified external (manual) closes; never changes the outcome.

        Runs for OPEN logicals whose venue position disappeared or was reduced
        outside the journal (a fast hold comparison skips unchanged positions).
        A stable native-stop history is required: a missing or unstable stop
        page fails closed, so an automated close can never be journaled as a
        manual one. A fully journaled close (bot children or native stop) is a
        no-op.
        """
        from app.t100_v40_manual_reconciliation import reconcile_external_close
        from app.t100_v40_manual_fill_reconciliation import ManualEvidenceError

        async with self.executor.pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM public.t100_v40_logical_positions "
                "WHERE state='OPEN' AND position_id IS NOT NULL "
                "AND filled_contracts>0 ORDER BY logical_id",
            )
            candidates = [dict(r) for r in rows]
        for row in candidates:
            venue_position = next(
                (p for p in positions
                 if str(p.get("positionId")) == str(row["position_id"])), None,
            )
            if venue_position is not None and D(str(venue_position.get("holdVol"))) \
                    == row["filled_contracts"]:
                continue                 # unchanged venue hold: nothing to journal
            try:
                state = await self.executor.load(row["logical_id"])
                known = frozenset(
                    str(c["exchange_order_id"]) for c in state["children"]
                    if c.get("exchange_order_id")
                    and D(c["filled_contracts"] or 0) > 0
                )
                async with self.executor.pool.acquire() as conn:
                    native_rows = await conn.fetch(
                        "SELECT order_id FROM public.t100_v40_native_stop_fills "
                        "WHERE logical_id=$1", row["logical_id"],
                    )
                known = known | frozenset(str(n["order_id"]) for n in native_rows)
                tick = D(str((await self._contract(row["symbol"]))["priceUnit"]))
                status = await reconcile_external_close(
                    self, logical=row, known_order_ids=known, price_tick=tick,
                    earliest_fill_ms=int(row["filled_at_ts"]) * 1000 - BAR_SECONDS * 1000,
                    latest_fill_ms=int(self.clock_s()) * 1000,
                )
                report.events.append("manual:" + status)
                extra: dict[str, Any] = {}
                if venue_position is not None:
                    extra["venue_hold_contracts"] = str(venue_position.get("holdVol"))
                if status.startswith("EXTERNAL_"):
                    try:  # Reporting-only read of the journaled exit children.
                        async with self.executor.pool.acquire() as conn:
                            closed = await conn.fetchval(
                                "SELECT COALESCE(sum(filled_contracts),0) FROM "
                                "public.t100_v40_child_orders WHERE logical_id=$1 "
                                "AND purpose='EXIT'", row["logical_id"],
                            )
                        extra["journaled_exit_contracts"] = str(closed)
                    except Exception:
                        pass
                await self._notify("manual_reconciled", **{
                    "signal_id": row["signal_id"], "symbol": row["symbol"],
                    "position_id": row["position_id"], "status": status, **extra,
                })
            except ManualEvidenceError as error:
                # No unjournaled fill, native close already journaled, or an
                # unverifiable stop history: the existing journal is unchanged.
                report.events.append("manual:exit_unverified:" + str(error))
                await self._notify("manual_reconciled", **{
                    "signal_id": row["signal_id"], "symbol": row["symbol"],
                    "position_id": row["position_id"],
                    "status": "exit_unverified:" + str(error),
                })
            except Exception:
                report.events.append("manual:exit_unavailable")
                await self._notify("manual_reconciled", **{
                    "signal_id": row["signal_id"], "symbol": row["symbol"],
                    "position_id": row["position_id"],
                    "status": "exit_unverified:MANUAL_EXIT_RECONCILIATION_UNAVAILABLE",
                })


def portfolio_notice(kind: str, payload: dict[str, Any]):
    """Rich private embed for significant lifecycle events (existing transport).

    Every reported value comes from the strategy plan, order payload, reconciled
    venue evidence, ledger row or final accounting record already produced by
    the execution cycle; nothing is recalculated here and a failure to render
    can never change a trading outcome.
    """
    from app.t100_v40_trader_embeds import build_notice
    return build_notice(kind, payload)


INTERVAL_SECONDS = 15
APP_FLAG = "T100_V40_PORTFOLIO_APPLICATION_ENABLED"


def production_permit_provider(
    env: dict[str, str], *, runtime_pool: Any, public_get: Any,
) -> Any:
    """Build the fail-closed evidence collector and signal-specific issuer.

    No permit exists merely because this provider is constructed. Each request
    needs a valid independent artifact, fresh guardian/key evidence, current
    application evidence and the existing certified release statuses.
    """
    from app.t100_v40_production_permit_provider import V40ProductionPermitProvider
    return V40ProductionPermitProvider(
        env, runtime_pool=runtime_pool, public_get=public_get,
    )


def release_evidence_startup_diagnostic(
    env: dict[str, str], *, clock_s: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Read local evidence only; never issue permits or touch SQL/exchange."""
    from app.t100_live_authorization import owner_authorized_full_live
    from app.t100_v40_production_permit_provider import review_release_artifact

    if owner_authorized_full_live(env):
        return {
            "status": "V40_APP_STARTUP_OWNER_AUTHORIZED_FULL_LIVE_READONLY",
            "release_evidence_status": (
                "V40_OWNER_AUTHORIZED_FULL_LIVE_NO_PRERELEASE_ARTIFACT_REQUIRED"
            ),
            "release_evidence_verified": False,
            "owner_authorized_full_live": True,
            "blockers": [],
            "owner_risk_accepted_unverified_fields": [],
            "live_authorization": False,
            "entry_permit_result": "NOT_REQUESTED",
        }
    try:
        review = review_release_artifact(env, clock_s=clock_s)
        evidence_status = review.status
        verified = review.verified is True
        failures = list(review.failures)
        accepted = sorted(review.owner_risk_accepted_unverified_fields)
    except Exception:  # noqa: BLE001 - diagnostic must not disrupt management
        evidence_status = "V40_RELEASE_ARTIFACT_REVIEW_UNAVAILABLE"
        verified = False
        failures = ["unexpected_artifact_review_failure"]
        accepted = []
    return {
        "status": "V40_APP_STARTUP_RELEASE_EVIDENCE_READONLY",
        "release_evidence_status": evidence_status,
        "release_evidence_verified": verified,
        "owner_authorized_full_live": False,
        "blockers": failures,
        "owner_risk_accepted_unverified_fields": accepted,
        "live_authorization": False,
        "entry_permit_result": "NOT_REQUESTED",
    }


async def run_application_monitor(
    env: dict[str, str], *, max_cycles: int | None = None,
    pause: Callable[[float], Awaitable[Any]] | None = None,
) -> int:
    """Gated loop: only ordinary outcomes and bounded precheck read recovery repeat."""
    import asyncio
    import json
    from dataclasses import asdict

    import asyncpg
    import httpx

    from app.mexc_trade import MexcTradeClient
    from app.t100_v40_notification_routing import portfolio_route, send_routed
    from app.t100_v40_render_four_slot_portfolio_worker import (
        SOURCE_DSN,
        WRITER_DSN,
        _caps_from_env,
        application_strategy_sizing_only,
        validate_portfolio_config,
    )

    if max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1):
        return 2
    pause = pause or asyncio.sleep
    if env.get(APP_FLAG) != "true":
        # Safe default: idle without SQL/network connections rather than
        # returning a failure that makes Render restart an intentional disable.
        print(json.dumps({
            "status": "V40_APP_DISABLED", "live_authorization": False,
            "order_post_may_have_occurred": False,
        }, sort_keys=True), flush=True)
        if max_cycles is not None:
            return 0
        while True:
            await pause(3600.0)
    strategy_sizing_only = application_strategy_sizing_only(env)
    configured = validate_portfolio_config(env, strategy_sizing_only=strategy_sizing_only)
    if not configured.release_config_verified:
        print(json.dumps(asdict(configured), sort_keys=True), flush=True)
        return 2
    print(json.dumps(release_evidence_startup_diagnostic(env), sort_keys=True), flush=True)
    # Explicit nonsecret observation of validated mode; never an order permit.
    print(json.dumps({
        "status": "V40_APP_EXECUTION_MODE_OBSERVED",
        "execution_mode": env.get("T100_EXECUTION_MODE", "paper"),
        "trading_mode": env.get("TRADING_MODE", "paper"),
        "execution_enabled": env.get("EXECUTION_ENABLED") == "true",
        "strategy_sizing_only": strategy_sizing_only,
        "live_kill_switch": env.get("T100_LIVE_KILL_SWITCH") == "true",
        "live_order_api_enabled": env.get("T100_LIVE_ORDER_API_ENABLED") == "true",
    }, sort_keys=True), flush=True)
    # TEST ONLY notification drill: send clearly labelled sample embeds exactly
    # once when the explicit gate is set. No exchange, database or trading
    # action; a failure never affects the monitoring loop.
    if env.get("T100_V40_SAMPLE_EMBEDS_ONCE") == "true":
        try:
            from app.t100_v40_sample_embeds import send_sample_embeds
            sample_results = await send_sample_embeds(env)
            print(json.dumps({
                "status": "V40_SAMPLE_EMBEDS_SENT",
                "test_only": True,
                "results": sample_results,
            }, sort_keys=True), flush=True)
        except Exception:
            print(json.dumps({"status": "V40_SAMPLE_EMBEDS_UNAVAILABLE"},
                             sort_keys=True), flush=True)
    source = runtime = None
    try:
        source = await asyncpg.create_pool(
            dsn=env[SOURCE_DSN], ssl="require", min_size=1, max_size=1,
            server_settings={"default_transaction_read_only": "on"},
        )
        # One runtime connection per application worker. Two rolling instances
        # fit within the role's limit of four without starving the guardian,
        # which always uses its own dedicated reader/incident-writer roles.
        runtime = await asyncpg.create_pool(dsn=env[WRITER_DSN], ssl="require",
                                            min_size=1, max_size=1)
    except Exception:
        print(json.dumps({
            "status": "V40_APP_STARTUP_SQL_CONNECTION_FAILED",
            "diagnostics": ["check_separated_role_dsns_tls_and_role_grants"],
            "live_authorization": False,
        }, sort_keys=True), flush=True)
        if runtime is not None:
            await runtime.close()
        if source is not None:
            await source.close()
        return 2
    raw_client = MexcTradeClient(
        "https://api.mexc.com",api_key=env["MEXC_API_KEY"],
        api_secret=env["MEXC_API_SECRET"],
        get_retries=2,
        public_get_retries=2,
    )
    client = (
        V40ReadOnlyMexcClient(raw_client)
        if env.get("T100_EXECUTION_MODE")=="paper" else raw_client
    )
    public = httpx.AsyncClient(base_url="https://api.mexc.com", trust_env=False,
                               follow_redirects=False, timeout=httpx.Timeout(10.0))

    async def notify(kind: str, payload: dict[str, Any]) -> None:
        await send_routed(env, portfolio_route(kind, payload), portfolio_notice(kind, payload))

    from app.t100_v40_position_events import V40PositionEventChannel

    events = V40PositionEventChannel(
        api_key=env["MEXC_API_KEY"], api_secret=env["MEXC_API_SECRET"],
    )
    app = V40PortfolioApplication(
        env=env, source_pool=source, runtime_pool=runtime, client=client,
        public_get=public, caps=_caps_from_env(env, strategy_sizing_only=strategy_sizing_only),
        permit_provider=production_permit_provider(
            env, runtime_pool=runtime, public_get=public,
        ),
        notifier=notify,
        holder_id=env.get("RENDER_INSTANCE_ID", "v40-portfolio-application"),
        position_events=events,
    )
    observer = asyncio.create_task(events.run())
    count = 0
    degraded_streak = 0
    notified_skips: set[tuple[int, str]] = set()
    notified_plans: set[tuple[int, str]] = set()
    last_get_metrics = time.monotonic()
    try:
        while True:
            try:
                report = await app.run_cycle()
            except Exception as error:  # noqa: BLE001 - redacted halt
                from app.mexc_trade import get_failure_evidence
                safe_events = [type(error).__name__]
                reason = safe_venue_read_reason(error)
                if reason is not None:
                    safe_events.append("venue_reason:" + reason)
                failure = get_failure_evidence(error)
                if failure is not None:
                    safe_events.append("venue_read:" + failure.endpoint + ":" + failure.failure_class)
                report = V40AppCycleReport(
                    "V40_APP_UNEXPECTED_HALT", events=safe_events,
                    order_post_may_have_occurred=True,
                )
            print(json.dumps(asdict(report), sort_keys=True, default=str), flush=True)
            # Reporting only: drain newly committed native stop fills after
            # the execution cycle, including when a later step halted.
            # No new venue or SQL calls; failures never change a cycle result.
            try:
                pending = getattr(getattr(app, "executor", None), "notification_events", None)
                if pending:
                    items = pending[:]
                    pending.clear()
                    for item in items:
                        await notify("native_stop_fill", item)
                if report.observed_entry_plan:
                    classification = entry_observation_status(
                        report.status, report.order_post_may_have_occurred,
                    )
                    plan_key = (report.observed_entry_plan["signal_id"], classification)
                    if plan_key not in notified_plans:
                        if len(notified_plans) >= 2048:
                            notified_plans.clear()
                        notified_plans.add(plan_key)
                        payload = dict(report.observed_entry_plan)
                        # Send private fixed fields; do not dump lists or raw venue data.
                        payload["child_contracts"] = ":".join(payload["child_contracts"])
                        # Reconciled entry fill facts captured during the entry
                        # step itself; never a fresh calculation or venue call.
                        # The classification must win over the raw outcome code.
                        payload.update(report.entry_outcome)
                        payload["status"] = classification
                        await notify("entry_plan_observed", payload)
                for item in report.unowned_inventory:
                    await notify("manual_inventory_observed", item)
                if (report.signal_id is not None and report.ordinary
                        and report.status not in ("V40_APP_ENTRY_OPENED", "V40_APP_ENTRY_NOT_FILLED",
                                                  "V40_APP_WAIT_GENUINE_STAGE2",
                                                  "V40_APP_CYCLE_COMPLETE",
                                                  "V40_APP_COMPLETED_CANDLE_PENDING",
                                                  "V40_APP_LEADER_LEASE_HELD")):
                    key = (report.signal_id, report.status)
                    if key not in notified_skips:
                        if len(notified_skips) >= 2048:
                            notified_skips.clear()
                        notified_skips.add(key)
                        await notify("signal_skipped", {
                            "signal_id": report.signal_id, "symbol": report.symbol,
                            "status": report.status,
                        })
            except Exception:
                print('{"status":"V40_NOTIFICATION_OBSERVATION_FAILED"}', flush=True)
            # No extra requests, no effect on the strategy or evidence checks.
            now_metrics = time.monotonic()
            if now_metrics - last_get_metrics >= 60.0 or not report.ordinary:
                try:
                    counters = raw_client.take_get_metrics()
                    if counters:
                        print(json.dumps({
                            "status": "MEXC_GET_METRICS",
                            "window_seconds": round(now_metrics - last_get_metrics, 2),
                            "endpoints": counters,
                        }, sort_keys=True), flush=True)
                except Exception:
                    print('{"status":"MEXC_GET_METRICS_UNAVAILABLE"}', flush=True)
                last_get_metrics = now_metrics
            if report.status == PRECHECK_READ_DEGRADED and not report.order_post_may_have_occurred:
                degraded_streak += 1
                count += 1
                if degraded_streak >= PRECHECK_RECOVERY_LIMIT or (
                    max_cycles is not None and count >= max_cycles
                ):
                    try:
                        await notify("halt", {"status": "V40_APP_PRECHECK_RECOVERY_EXHAUSTED"})
                    except Exception:
                        pass
                    return 2
                if degraded_streak == 1:
                    try:
                        await notify("read_degraded", {"status": report.status,
                                                      "reason": ",".join(report.events[-1:])})
                    except Exception:
                        pass
                await pause(5.0 * 2 ** (degraded_streak - 1) + random.uniform(0.0, 1.0))
                continue
            if not report.ordinary and not report.review_monitor_only:
                try:
                    await notify("halt", {"status": report.status})
                except Exception:
                    pass
                return 2
            if report.ordinary:
                if not degraded_streak or report.account_identity_verified:
                    events.mark_rest_reconciled(int(app.clock_s() * 1000))
                if degraded_streak and report.account_identity_verified:
                    degraded_streak = 0
                    try:
                        await notify("read_recovered", {"status": report.status})
                    except Exception:
                        pass
            count += 1
            if max_cycles is not None and count >= max_cycles:
                return 2 if report.review_monitor_only or degraded_streak else 0
            # A verified private WebSocket event wakes the next REST cycle
            # early; otherwise the fixed cadence applies.
            try:
                await asyncio.wait_for(
                    events.wake.wait(),
                    timeout=float(INTERVAL_SECONDS) + random.uniform(0.0, 2.0),
                )
            except asyncio.TimeoutError:
                pass
    finally:
        observer.cancel()
        await public.aclose()
        await client.close()
        await source.close()
        await runtime.close()


def main() -> int:
    import argparse
    import asyncio
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", action="store_true")
    mode.add_argument("--preflight", action="store_true")
    mode.add_argument("--emergency-recover", metavar="LOGICAL_ID")
    mode.add_argument("--emergency-residual", metavar="LOGICAL_ID")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--websocket", action="store_true")
    parser.add_argument("--approval-reference")
    parser.add_argument("--approved-at-ms", type=int)
    parser.add_argument("--residual-index", type=int)
    parser.add_argument("--residual-contracts")
    parser.add_argument("--residual-of-order-id")
    args = parser.parse_args()
    if args.emergency_residual:
        import json
        from decimal import Decimal as D
        from app.t100_v40_portfolio_emergency_recovery import (
            V40ResidualApproval, run_application_emergency_recovery,
        )
        if (
            not args.approval_reference or not args.residual_index
            or not args.residual_contracts or not args.residual_of_order_id
        ):
            print(json.dumps({
                "status": "V40_EMERGENCY_RESIDUAL_APPROVAL_INVALID",
                "live_authorization": False,
            }), flush=True)
            return 2
        result = asyncio.run(run_application_emergency_recovery(
            dict(os.environ), logical_id=args.emergency_residual,
            approval_reference=args.approval_reference,
            approved_at_ms=args.approved_at_ms,
            residual_approval=V40ResidualApproval(
                logical_id=args.emergency_residual,
                approved_by="ACCOUNT_OWNER",
                approval_reference=args.approval_reference,
                approved_at_ms=args.approved_at_ms or 0,
                review_reason="",
                residual_index=args.residual_index,
                residual_contracts=D(args.residual_contracts),
                residual_of_order_id=args.residual_of_order_id,
            ),
        ))
        print(json.dumps(result, sort_keys=True, default=str), flush=True)
        return 0 if result.get("status") in {
            "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED",
            "V40_EMERGENCY_ALREADY_CLOSED_NO_POST",
        } else 2
    if args.emergency_recover:
        import json
        from app.t100_v40_portfolio_emergency_recovery import (
            run_application_emergency_recovery,
        )
        result = asyncio.run(run_application_emergency_recovery(
            dict(os.environ), logical_id=args.emergency_recover,
            approval_reference=args.approval_reference,
            approved_at_ms=args.approved_at_ms,
        ))
        print(json.dumps(result, sort_keys=True, default=str), flush=True)
        return 0 if result.get("status") in {
            "V40_EMERGENCY_CLOSE_AND_ACCOUNTING_VERIFIED",
            "V40_EMERGENCY_ALREADY_CLOSED_NO_POST",
        } else 2
    if args.preflight:
        import json
        from dataclasses import asdict
        from app.t100_v40_production_runtime_preflight import run_production_preflight
        try:
            report = asyncio.run(run_production_preflight(
                dict(os.environ), check_websocket=args.websocket,
            ))
        except Exception:
            print(json.dumps({
                "status": "V40_PRODUCTION_PREFLIGHT_BLOCKED",
                "blockers": ["unexpected_preflight_failure"],
                "live_authorization": False,
            }, sort_keys=True), flush=True)
            return 2
        print(json.dumps(asdict(report), sort_keys=True), flush=True)
        return 0 if (
            report.status.endswith("READY_FOR_INDEPENDENT_RELEASE_REVIEW")
            or report.status.endswith("READY_OWNER_AUTHORIZED_LIVE")
        ) else 2
    return asyncio.run(run_application_monitor(
        dict(os.environ), max_cycles=1 if args.once else None,
    ))


if __name__ == "__main__":
    raise SystemExit(main())
