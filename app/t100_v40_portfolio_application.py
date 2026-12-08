"""Integrated V40 four-slot portfolio application: one fenced cycle (gated).

Composition of existing components; no new strategy logic:

  account guard   signed /api/v3/uid binding to the operator pin, hedge mode,
                  every venue position/stop owned by an open logical position,
                  no logical position awaiting operator REVIEW
  management      per logical position (ENTERING/CLOSING reconciled; OPEN
                  advanced over every newly completed Min30 candle with the
                  frozen exit policy: one trailing state, uniform child-stop
                  amendments, stop-touch reconciliation, delayed forced exits
                  of residuals, slot release when flat)
  accounting      venue funding records per logical position, equity
  risk trim       frozen prior-close shock-buffer trim; a required trim is
                  escalated (resizing per-child native stops after a partial
                  reduction is unverified venue behaviour)
  entry           genuine Stage2 (restricted source role) in frozen order,
                  shared frozen-rejection queue, VOL30 skip, frozen admission
                  (4 slots, sizing, liquidity cap), integer-lot quantization,
                  child split, existing risk limits, exact-lot CROSS plan at the
                  configured leverage, displayed-depth slippage check, then a
                  typed portfolio permit (``permit_provider``) and the logical
                  executor. Without a permit the decision ends at
                  V40_APP_ENTRY_PERMIT_UNAVAILABLE and nothing is posted.

The application never issues or fabricates a permit. In this repository the
portfolio release, adapter and native-stop statuses are uncertified, so the
production permit provider returns none and no exchange mutation is possible.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from app.t100_live_execution import EntryIntent, LiveCaps, displayed_vwap
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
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
from app.t100_v40_exchange_leverage_plan import (
    STATUS_FEASIBLE,
    V40CrossLeverageInputs,
    assess_exact_v40_cross_leverage,
)
from app.t100_v40_logical_position import frozen_risk_trim_notional, plan_child_volumes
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
# Ordinary outcomes the continuous monitor may repeat after.
ORDINARY = frozenset({
    "V40_APP_CYCLE_COMPLETE", "V40_APP_WAIT_GENUINE_STAGE2",
    "V40_APP_FOUR_SLOTS_OCCUPIED", "V40_APP_VOL30_SKIP",
    "V40_APP_FROZEN_ADMISSION_REJECTED", "V40_APP_ENTRY_PERMIT_UNAVAILABLE",
    "V40_APP_ENTRY_NOT_FILLED",
})


class V40PortfolioApplicationHalted(RuntimeError):
    """Fixed nonsecret status codes only."""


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
    trim_required_usdt: str | None = None
    account_identity_verified: bool = False
    order_post_may_have_occurred: bool = False
    live_authorization: bool = False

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
    ) -> None:
        if type(caps) is not LiveCaps or cost_bps not in (100.0, 200.0):
            raise V40PortfolioApplicationHalted("V40_APP_CONFIGURATION_INVALID")
        self.env, self.caps, self.cost_bps = env, caps, cost_bps
        self.client, self.public_get = client, public_get
        self.probe = ReadOnlyMexcProbe(client)
        self.clock_s = clock_s or time.time
        self.executor = V40LogicalPositionExecutor(
            pool=runtime_pool, client=client,
            clock_ms=lambda: int(self.clock_s() * 1000),
        )
        self.source_pool = source_pool
        self.source = PostgresV40Stage2Source(source_pool, restricted_source_reader=True)
        self.permit_provider = permit_provider or (lambda signal_id, symbol: None)
        self.notifier = notifier
        self.daily_loss = daily_loss or self._venue_daily_loss
        self.frozen_rejections: dict[int, V40FrozenRejection] = {}

    # ------------------------------------------------------------------
    async def _notify(self, kind: str, **payload: Any) -> None:
        if self.notifier is not None:
            try:
                await self.notifier(kind, payload)
            except Exception:
                pass                    # notices never change trading state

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

    async def _logicals(self) -> list[dict[str, Any]]:
        async with self.executor.pool.acquire() as conn:
            return [dict(r) for r in await conn.fetch(
                "SELECT * FROM public.t100_v40_logical_positions "
                "WHERE state <> 'CLOSED' ORDER BY logical_id",
            )]

    async def _contract(self, symbol: str) -> dict[str, Any]:
        row = await self.client._public_get("/api/v1/contract/detail", {"symbol": symbol})
        if type(row) is not dict or row.get("symbol") != symbol or row.get("apiAllowed") is not True:
            raise V40PortfolioApplicationHalted("V40_APP_CONTRACT_TERMS_UNVERIFIED")
        return row

    async def _completed_bars(self, row: dict[str, Any], now_s: int) -> list[V40CompletedBar]:
        first = (
            row["last_completed_open_ts"] + BAR_SECONDS
            if row["last_completed_open_ts"] is not None
            else ((int(row["filled_at_ts"]) + BAR_SECONDS - 1) // BAR_SECONDS) * BAR_SECONDS
        )
        last = ((now_s - BAR_FINALITY_SECONDS) // BAR_SECONDS - 1) * BAR_SECONDS
        if last < first:
            return []
        async with self.source_pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                rows = await conn.fetch(
                    CANDLES_SQL, row["symbol"],
                    datetime.fromtimestamp(first, timezone.utc),
                    datetime.fromtimestamp(last, timezone.utc),
                )
        bars = [V40CompletedBar(
            int(r["open_time"].timestamp()), D(str(r["open"])), D(str(r["high"])),
            D(str(r["low"])), D(str(r["close"])),
        ) for r in rows]
        expected = list(range(first, first + BAR_SECONDS * len(bars), BAR_SECONDS))
        if [b.open_ts for b in bars] != expected:
            # A missing candle never advances the trailing state past it.
            raise V40PortfolioApplicationHalted("V40_APP_COMPLETED_CANDLE_GAP")
        return bars

    async def _equity_and_available(self) -> tuple[D, D]:
        [asset] = [a for a in await self.probe.raw_account_assets() if a.get("currency") == "USDT"]
        return D(str(asset["equity"])), D(str(asset["availableBalance"]))

    async def _marked_gross(self, positions: list[dict[str, Any]]) -> D:
        gross = D(0)
        for position in positions:
            row = await self._contract(position["symbol"])
            ticker = await self.client._public_get(
                "/api/v1/contract/ticker", {"symbol": position["symbol"]},
            )
            gross += (
                D(str(position["holdVol"])) * D(str(row["contractSize"]))
                * D(str(ticker["fairPrice"]))
            )
        return gross

    async def _funding_total(self, position_id: str) -> D:
        total, page = D(0), 1
        while True:
            raw = await self.probe.raw_funding_page(position_id, page=page, size=100)
            total += sum((D(str(r["funding"])) for r in raw["resultList"]), D(0))
            if page >= int(raw.get("totalPage") or 1):
                return total
            page += 1

    # ------------------------------------------------------------------
    async def run_cycle(self) -> V40AppCycleReport:
        report = V40AppCycleReport("V40_APP_CYCLE_COMPLETE")
        now_s = int(self.clock_s())
        # Account guard: binding, mode, ownership of every venue exposure.
        binding = await read_v40_account_uid_binding(
            key=self.env.get("MEXC_API_KEY", ""), secret=self.env.get("MEXC_API_SECRET", ""),
            pinned_uid_sha256=self.env.get("T100_V40_ACCOUNT_UID_SHA256", ""),
            client=self.public_get,
        )
        if binding.account_uid_bound is not True:
            report.status = "V40_APP_ACCOUNT_UID_BINDING_NOT_VERIFIED"
            return report
        report.account_identity_verified = True
        if await self.probe.raw_position_mode() != 1:
            report.status = "V40_APP_HEDGE_MODE_REQUIRED"
            return report
        logicals = await self._logicals()
        if any(r["state"] == "REVIEW" for r in logicals):
            report.status = "V40_APP_OPERATOR_REVIEW_REQUIRED"
            report.slots_in_use = len(logicals)
            await self._notify("review", logical=[r["logical_id"] for r in logicals
                                                  if r["state"] == "REVIEW"])
            return report
        owned = {r["symbol"] for r in logicals}
        positions = await self.probe.raw_open_positions()
        stops = await self.probe.raw_open_stops()
        if any(p["symbol"] not in owned for p in positions) or any(
            s["symbol"] not in owned for s in stops if s.get("state") == 1
        ):
            report.status = "V40_APP_UNOWNED_VENUE_EXPOSURE"
            return report

        # Position management before any entry (frozen ordering).
        for row in logicals:
            permit = self.permit_provider(row["signal_id"], row["symbol"])
            try:
                outcomes: list[V40LogicalOutcome] = []
                if row["state"] in ("ENTERING", "CLOSING"):
                    outcomes.append(await self.executor.reconcile(permit, row["logical_id"]))
                elif row["state"] == "OPEN":
                    tick = D(str((await self._contract(row["symbol"]))["priceUnit"]))
                    for bar in await self._completed_bars(row, now_s):
                        out = await self.executor.process_completed_bar(
                            permit, row["logical_id"], bar, price_tick=tick, now_ts=now_s,
                        )
                        outcomes.append(out)
                        if out.state != "OPEN":
                            break
            except V40LogicalPositionExecutorHalted as error:
                report.status = "V40_APP_MANAGEMENT_HALT"
                report.events.append(f"{row['logical_id']}:{error}")
                await self._notify("halt", logical=row["logical_id"], code=str(error))
                return report
            for out in outcomes:
                report.events.append(f"{out.logical_id}:{out.status}")
                report.order_post_may_have_occurred |= out.order_post_may_have_occurred
                if out.state in ("CLOSED", "REVIEW", "CLOSING") or (
                    out.status == "V40_LOGICAL_TRAILING_STATE_ADVANCED"
                    and out.order_post_may_have_occurred
                ):
                    await self._notify(out.status, logical=out.logical_id,
                                       stop=str(out.native_stop_price))
                if out.state == "REVIEW":
                    report.status = "V40_APP_OPERATOR_REVIEW_REQUIRED"
                    return report

        logicals = await self._logicals()
        report.slots_in_use = len(logicals)
        positions = await self.probe.raw_open_positions()
        for row in logicals:
            if row["state"] == "OPEN" and row["position_id"]:
                report.funding_by_logical[row["logical_id"]] = str(
                    await self._funding_total(row["position_id"]),
                )

        equity, available = await self._equity_and_available()
        gross = await self._marked_gross(positions)
        trim = frozen_risk_trim_notional(
            equity=equity, gross=gross, cost_bps=D(str(self.cost_bps)),
        )
        if trim > 0:
            report.status = "V40_APP_RISK_TRIM_REQUIRED_STOP_RESIZE_UNVERIFIED"
            report.trim_required_usdt = str(trim)
            await self._notify("trim_required", notional=str(trim))
            return report

        if report.slots_in_use >= MAX_POSITIONS:
            report.status = "V40_APP_FOUR_SLOTS_OCCUPIED"
            return report
        return await self._entry(report, owned={r["symbol"] for r in logicals},
                                 equity=equity, available=available, gross=gross,
                                 now_s=now_s)

    async def _entry(self, report: V40AppCycleReport, *, owned: set[str], equity: D,
                     available: D, gross: D, now_s: int) -> V40AppCycleReport:
        batch = await self.source.latest_candidates(
            observed_at=datetime.fromtimestamp(now_s, timezone.utc),
        )
        unheld = tuple(sorted(
            (c for c in batch.candidates if c.symbol not in owned),
            key=lambda c: (c.admission_open_ts, c.signal_id),
        ))
        try:
            eligible, _ = frozen_eligible_queue(
                unheld, frozenset(self.frozen_rejections.values()),
            )
        except V40CoordinatorHalted:
            report.status = "V40_APP_FROZEN_REJECTION_EVIDENCE_INVALID"
            return report
        if not eligible:
            report.status = "V40_APP_WAIT_GENUINE_STAGE2"
            return report
        signal = eligible[0]
        report.signal_id, report.symbol = signal.signal_id, signal.symbol
        if signal.pre24_vol_pct >= VOL_SKIP_THRESHOLD:
            self.frozen_rejections[signal.signal_id] = frozen_rejection_for(
                signal, action="SKIP", reason="vol_ge_30",
            )
            report.status = "V40_APP_VOL30_SKIP"
            return report
        decision = admission(
            prior_bars=signal.prior_bars, admission_open_ts=signal.admission_open_ts,
            equity_usdt=float(equity), marked_existing_usdt=float(gross),
            stage1_atr7_pct=signal.stage1_atr7_pct, active_positions=report.slots_in_use,
            already_open_symbol=False, cost_bps=self.cost_bps,
        )
        if decision.action != "ADMIT":
            self.frozen_rejections[signal.signal_id] = frozen_rejection_for(
                signal, action="REJECT", reason=FROZEN_ADMISSION_REJECT,
            )
            report.status = "V40_APP_FROZEN_ADMISSION_REJECTED"
            return report
        report.modeled_notional_usdt = decision.modeled_notional_usdt
        row = await self._contract(signal.symbol)
        terms = {k: D(str(row[f])) for k, f in (
            ("size", "contractSize"), ("unit", "volUnit"), ("min", "minVol"),
            ("max", "maxVol"), ("tick", "priceUnit"),
        )}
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
        report.order_contracts = str(intent.volume_contracts)
        report.child_count = len(children)
        limit = frozen_lot_risk_limit_exceeded(intent, SimpleNamespace(
            portfolio_notional_usdt=gross, current_account_equity_usdt=equity,
            realized_today_loss_usdt=await self.daily_loss(),
        ), self.caps)
        if limit is not None:
            report.status = "V40_APP_" + limit
            return report
        settings = await self.probe.raw_position_leverage(signal.symbol)
        short = [r for r in settings if r["positionType"] == 2]
        if len(short) != 1 or short[0]["openType"] != 2 or short[0]["leverage"] != self.caps.leverage:
            report.status = "V40_APP_ACCOUNT_LEVERAGE_NOT_CONFIGURED_LEVERAGE"
            return report
        plan = assess_exact_v40_cross_leverage(V40CrossLeverageInputs(
            signal_id=signal.signal_id, symbol=signal.symbol,
            frozen_lot_notional_usdt=intent.notional_usdt,
            executable_intent_notional_usdt=intent.notional_usdt,
            current_gross_notional_usdt=gross, account_equity_usdt=equity,
            signed_available_initial_margin_usdt=available,
            independent_fee_reserve_usdt=intent.notional_usdt * D("0.02"),
            required_remaining_margin_headroom_usdt=equity * D("0.05"),
            observed_contract_max_cross_leverage=int(row["maxLeverage"]),
            observed_account_max_cross_leverage=int(row["maxLeverage"]),
            operator_max_cross_leverage=self.caps.leverage,
            required_exchange_cross_leverage=self.caps.leverage,
            account_cross_mode_verified=True, account_identity_bookended_verified=True,
            available_margin_private_signed_get_verified=True,
            per_contract_and_private_leverage_tiers_verified=True,
            frozen_strategy_lot_and_signal_verified=True,
        ))
        if plan.status != STATUS_FEASIBLE:
            report.status = "V40_APP_EXACT_LOT_NO_MARGIN_PLAN_AT_CONFIGURED_LEVERAGE"
            return report
        depth = await self.client._public_get(f"/api/v1/contract/depth/{signal.symbol}")
        vwap, filled = displayed_vwap(
            levels=[[D(str(p)), D(str(v))] for p, v, *_ in depth["bids"]],
            contract_size=terms["size"], requested_contracts=intent.volume_contracts,
            side="sell",
        )
        slip = (intent.reference_price - vwap) / intent.reference_price * D(10000)
        if filled != intent.volume_contracts or slip > self.caps.max_slippage_bps:
            report.status = "V40_APP_DISPLAYED_DEPTH_OR_SLIPPAGE_INSUFFICIENT"
            return report
        permit = self.permit_provider(signal.signal_id, signal.symbol)
        if permit is None:
            report.status = "V40_APP_ENTRY_PERMIT_UNAVAILABLE"
            return report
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
            return report
        report.events.append(f"{out.logical_id}:{out.status}")
        report.order_post_may_have_occurred = out.order_post_may_have_occurred
        report.slots_in_use = await self.executor.open_slots_in_use()
        await self._notify(out.status, logical=out.logical_id, symbol=signal.symbol,
                           contracts=str(out.filled_contracts), children=out.children_posted)
        report.status = {
            "V40_LOGICAL_POSITION_OPEN_PROTECTED": "V40_APP_ENTRY_OPENED",
            "V40_LOGICAL_ENTRY_NOT_FILLED": "V40_APP_ENTRY_NOT_FILLED",
        }.get(out.status, "V40_APP_OPERATOR_REVIEW_REQUIRED")
        return report


def portfolio_notice(kind: str, payload: dict[str, Any]):
    """Discord notice for significant lifecycle events (existing transport)."""
    from app.t100_live_ops_notifier import OpsNotice

    severity = (
        "error" if kind in ("review", "halt", "trim_required") or "REVIEW" in kind
        else "success" if kind.endswith(("OPEN_PROTECTED", "SLOT_RELEASED"))
        else "info"
    )
    safe = {k: str(v)[:120] for k, v in payload.items()}
    return OpsNotice(
        key=f"v40-app-{kind.lower()}"[:120].replace("_", "-"),
        title=f"V40 portfolio: {kind}"[:200],
        description=", ".join(f"{k}={v}" for k, v in sorted(safe.items()))[:900] or kind,
        severity=severity,
    )


INTERVAL_SECONDS = 15
APP_FLAG = "T100_V40_PORTFOLIO_APPLICATION_ENABLED"


def production_permit_provider(signal_id: int, symbol: str) -> None:
    """Permits are never created here. Issuance requires the operator release
    workflow (issue_v40_four_slot_portfolio_permit with independent release
    evidence and certified statuses), which this repository does not grant."""
    return None


async def run_application_monitor(
    env: dict[str, str], *, max_cycles: int | None = None,
    pause: Callable[[float], Awaitable[Any]] | None = None,
) -> int:
    """Gated continuous loop: ordinary outcomes repeat, anything else halts."""
    import asyncio
    import json
    from dataclasses import asdict

    import asyncpg
    import httpx

    from app.mexc_trade import MexcTradeClient
    from app.t100_v40_discord_events import send_v40_notice
    from app.t100_v40_render_four_slot_portfolio_worker import (
        SOURCE_DSN,
        WRITER_DSN,
        _caps_from_env,
        validate_portfolio_config,
    )

    configured = validate_portfolio_config(env)
    if not configured.release_config_verified or env.get(APP_FLAG) != "true":
        print(json.dumps({"status": configured.status if not
                          configured.release_config_verified else
                          "V40_APP_NOT_ENABLED"}), flush=True)
        return 2
    pause = pause or asyncio.sleep
    source = await asyncpg.create_pool(
        dsn=env[SOURCE_DSN], ssl="require", min_size=1, max_size=1,
        server_settings={"default_transaction_read_only": "on"},
    )
    runtime = await asyncpg.create_pool(dsn=env[WRITER_DSN], ssl="require",
                                        min_size=1, max_size=2)
    client = MexcTradeClient("https://api.mexc.com", api_key=env["MEXC_API_KEY"],
                             api_secret=env["MEXC_API_SECRET"])
    public = httpx.AsyncClient(base_url="https://api.mexc.com", trust_env=False,
                               follow_redirects=False, timeout=httpx.Timeout(10.0))

    async def notify(kind: str, payload: dict[str, Any]) -> None:
        await send_v40_notice(env, portfolio_notice(kind, payload))

    app = V40PortfolioApplication(
        env=env, source_pool=source, runtime_pool=runtime, client=client,
        public_get=public, caps=_caps_from_env(env),
        permit_provider=production_permit_provider, notifier=notify,
    )
    count = 0
    try:
        while True:
            try:
                report = await app.run_cycle()
            except Exception as error:  # noqa: BLE001 - redacted halt
                report = V40AppCycleReport(
                    "V40_APP_UNEXPECTED_HALT", events=[type(error).__name__],
                    order_post_may_have_occurred=True,
                )
            print(json.dumps(asdict(report), sort_keys=True, default=str), flush=True)
            if not report.ordinary:
                await notify("halt", status=report.status)
                return 2
            count += 1
            if max_cycles is not None and count >= max_cycles:
                return 0
            await pause(float(INTERVAL_SECONDS))
    finally:
        await public.aclose()
        await client.close()
        await source.close()
        await runtime.close()


def main() -> int:
    import argparse
    import asyncio
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    return asyncio.run(run_application_monitor(
        dict(os.environ), max_cycles=1 if args.once else None,
    ))


if __name__ == "__main__":
    raise SystemExit(main())
