"""Render-bound V40 Stage2 signal producer + STRICT read-only V40 shadow filter.

Review-only cutover entrypoint for the EXISTING 'mexc-exhaustion-scanner'
background worker. The original Stage2 detection/candle ingestion is retained
because frozen V40 requires those *fresh* native P2/Stage2 events and 49
causal 30m candles. The retired paper portfolio/daily subscriber reporting
is disabled in this entrypoint.

Only the inherited scanner's normal candle/Stage2 writes occur. The V40
post-evaluation observer opens its own READ ONLY REPEATABLE READ transaction
and emits redacted counts, no order intents, no MEXC private GET or POST,
no stop changes, no cross-margin risk claims and NO live authorization.

This is an engineering candidate, NOT deployed. Do not use the scanner-owner
DB role or its credentials as a future LIVE EXECUTOR or watcher principal.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from app.t100_200_scanner import T100Scanner
from app.t100_200_strategy import STRATEGY_ID
from app.t100_200_worker import configure_logging
from app.t100_live_v40_stage2_source import (
    HISTORY_SQL,
    MAX_BATCH,
    MAX_SIGNAL_AGE_SECONDS,
    inspect_stage2_candidate,
)
from app.t100_v40_admission import VOL_SKIP_THRESHOLD
from app.t100_v40_discord_events import stage2_notice,send_v40_notice,webhook_from_env
from app.t100_live_ops_notifier import OpsNotice
from app.t100_v40_notification_routing import SIGNALS, ERRORS, public_signal_notice, send_routed

LOGGER = logging.getLogger(__name__)


class V40RenderCutoverHalted(RuntimeError):
    pass


def require_v40_shadow_render_guards(env: Any) -> None:
    """Refuse early unless explicitly disabled for ALL real execution."""
    if (
        not hasattr(env, "get")
        or env.get("T100_V40_RENDER_SCANNER_ENABLED") != "true"
        or env.get("T100_EXECUTION_MODE") != "paper"
        or env.get("T100_LIVE_ORDER_API_ENABLED") != "false"
        or env.get("T100_LIVE_KILL_SWITCH") != "true"
        or env.get("EXECUTION_ENABLED") != "false"
        or env.get("TRADING_MODE") != "paper"
    ):
        raise V40RenderCutoverHalted("V40_SHADOW_PAPER_KILL_CONTROLS_REQUIRED")


@dataclass(frozen=True)
class V40ObservedSignal:
    """Provenance from genuine DB Stage2 + causal 49-bar/VOL30 research gate.

    This receipt is **NOT** an order or an authorization for an executor.
    """
    signal_id: int
    symbol: str
    tier: str
    p2_at: datetime
    pre24_vol_pct: float
    reference_price: float | None = None


@dataclass(frozen=True)
class V40ShadowBatch:
    status: str
    validated_stage2: int = 0
    vol30_skip: int = 0
    vol30_passed_research_only: int = 0
    passed_signals: tuple[V40ObservedSignal, ...] = ()
    eligible_signals: tuple[V40ObservedSignal, ...] = ()
    history_verified: bool = False
    source_readonly_transaction: bool = False
    source_is_scanner_owner_not_executor: bool = True
    signal_transport_to_executor_certified: bool = False
    exact_order_size_certified: bool = False
    account_risk_certified: bool = False
    native_stop_execution_certified: bool = False
    watchdog_running_certified: bool = False
    entry_allowed: bool = False
    live_authorization: bool = False
    mexc_posts: int = 0


V40_SHADOW_NEW_EVENTS_SQL = """
SELECT id,strategy_id,symbol,p2_at,feature_at,entry_price,
       physical_episode_seq,stage_no,stage1_return_24h,
       stage1_atr7_pct,stage1_strict365,stage1_eligible,
       t100_tier,eligible_stage2,created_at,trade_decision
FROM public.t100_p2_signals
WHERE eligible_stage2=true AND p2_at=$1
ORDER BY p2_at,id
LIMIT $2
"""


async def inspect_new_v40_stage2(
    pool: Any, *, eval_at: datetime, observed_at: datetime,
) -> V40ShadowBatch:
    """Pure observation of just-generated Stage2, no trading decisions.

    Any unvalidated signal rejects the WHOLE batch. Never infer live
    eligibility from the paper trader's mutable trade_decision column.
    """
    if (
        not isinstance(eval_at, datetime)
        or not isinstance(observed_at, datetime)
        or eval_at.utcoffset() is None
        or observed_at.utcoffset() is None
    ):
        return V40ShadowBatch("V40_SHADOW_INVALID_EVALUATION_CLOCK")
    age=(observed_at-eval_at).total_seconds()
    if age < 0 or age > MAX_SIGNAL_AGE_SECONDS:
        # Completed historic catch-up scans are never fresh live entries.
        return V40ShadowBatch("V40_SHADOW_EVAL_NOT_CURRENT_NO_LIVE_CANDIDATE")
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read",readonly=True):
                if (
                    await conn.fetchval("SELECT current_setting('transaction_read_only')")!="on"
                    or await conn.fetchval("SELECT current_setting('transaction_isolation')")!="repeatable read"
                    or await conn.fetchval("SELECT current_database()")!="mexc_exhaustion"
                    or await conn.fetchval("SELECT current_user")!="mexc_scanner"
                ):
                    return V40ShadowBatch("V40_SHADOW_DB_RESTRICTED_READ_CONTEXT_INVALID")
                rows=await conn.fetch(
                    V40_SHADOW_NEW_EVENTS_SQL,eval_at,MAX_BATCH+1,
                )
                if type(rows) not in (list,tuple) or len(rows)>MAX_BATCH:
                    return V40ShadowBatch("V40_SHADOW_SOURCE_BATCH_LIMIT_OR_SHAPE_INVALID")
                validated=0
                skipped=0
                passed=0
                accepted=[]
                eligible=[]
                origin_ids=set()
                for row in rows:
                    signal=dict(row)
                    sid=signal.get("id")
                    if type(sid) is not int or sid in origin_ids:
                        return V40ShadowBatch("V40_SHADOW_DUPLICATE_OR_BAD_SOURCE_ID")
                    origin_ids.add(sid)
                    candle_rows=await conn.fetch(
                        HISTORY_SQL,signal.get("symbol"),signal.get("p2_at"),
                    )
                    candidate=inspect_stage2_candidate(
                        signal,[dict(x) for x in candle_rows],
                        observed_at=observed_at,
                    )
                    validated+=1
                    receipt=V40ObservedSignal(
                        signal_id=candidate.signal_id,
                        symbol=candidate.symbol,
                        tier=candidate.tier,
                        p2_at=signal["p2_at"],
                        pre24_vol_pct=candidate.pre24_vol_pct,
                        reference_price=candidate.entry_reference_price,
                    )
                    # Public eligibility is source eligibility, independent of
                    # the private portfolio's subsequent VOL30 gate.
                    eligible.append(receipt)
                    if candidate.pre24_vol_pct>=VOL_SKIP_THRESHOLD:
                        skipped+=1
                    else:
                        passed+=1
                        accepted.append(receipt)
                return V40ShadowBatch(
                    "V40_SHADOW_FRESH_STAGE2_CAUSAL_VOL30_AUDIT_NONAUTHORIZING",
                    validated_stage2=validated,
                    vol30_skip=skipped,
                    vol30_passed_research_only=passed,
                    passed_signals=tuple(accepted),
                    eligible_signals=tuple(eligible),
                    history_verified=True,
                    source_readonly_transaction=True,
                )
    except (Exception,):
        # No SQL error/URL, account or symbol values can leak to logs.
        return V40ShadowBatch("V40_SHADOW_SIGNAL_OR_HISTORY_VALIDATION_HALTED")


class V40Stage2RenderScanner(T100Scanner):
    """Keeps source generation; replaces old dashboard with V40 shadow gate."""

    async def initialize(self) -> None:
        """No automatic migrations or paper-runtime creation on V40 cutover.

        Original scanner.initialize() invokes db.migrate() and an INSERT.
        A future integration branch can contain migrations not yet reviewed
        against production. Require the existing scanner schema and identity,
        then do ONLY the regular source scanner's market-data maintenance.
        """
        try:
            await self.db.connect()
            async with self.db.pool.acquire() as conn:
                identity=await conn.fetchrow(
                    "SELECT current_database() AS db, current_user AS role"
                )
                runtime=await conn.fetchrow(
                    "SELECT strategy_id,run_id "
                    "FROM public.t100_runtime WHERE singleton=true"
                )
                if (
                    identity is None or runtime is None
                    or identity["db"]!="mexc_exhaustion"
                    or identity["role"]!="mexc_scanner"
                    or runtime["strategy_id"]!=STRATEGY_ID
                ):
                    raise V40RenderCutoverHalted(
                        "V40_SCANNER_EXISTING_SCHEMA_OR_ROLE_INVALID"
                    )
            if os.environ.get("T100_V40_MIGRATE_EMERGENCY_040_ONCE")=="true":
                from app.t100_v40_scanner_migrate_040 import (
                    migrate_scanner_040_once,
                )
                mig=await migrate_scanner_040_once(
                    self.db.pool,dict(os.environ),
                )
                LOGGER.warning(
                    "V40_EMERGENCY_040_MIGRATION status=%s committed=%s "
                    "grants_verified=%s mexc_posts=0",
                    mig.status,mig.migration_committed,
                    mig.postflight_permissions_verified,
                )
                # A failed narrowly scoped migration is NOT a reason to
                # stop fresh Stage2 signal generation. Live executor stays
                # separately disabled until migration is observed.
            if os.environ.get("T100_V40_MIGRATE_INCIDENT_046_ONCE")=="true":
                from app.t100_v40_scanner_migrate_046 import migrate_scanner_046_once
                status=await migrate_scanner_046_once(self.db.pool,dict(os.environ))
                LOGGER.warning("V40_INCIDENT_046_MIGRATION status=%s mexc_posts=0",status)
            await self.refresh_contracts()
        except V40RenderCutoverHalted:
            raise
        except Exception:
            # Never expose database credentials or SQL errors in a log.
            raise V40RenderCutoverHalted(
                "V40_SCANNER_EXISTING_SCHEMA_READ_FAILED"
            ) from None

    async def _maybe_send_daily_dashboard(self, now: datetime) -> None:
        # Deliberately no old T100_200 portfolio/report side effects.
        return None

    async def _scanner_incident(self, scope: str, failed: bool) -> None:
        """Only fixed categories, one notice per outage and a recovery notice."""
        active = getattr(self, "_notification_incidents", set())
        self._notification_incidents = active
        if failed == (scope in active):
            return
        if failed:
            active.add(scope)
        else:
            active.discard(scope)
        if ERRORS not in os.environ:
            return
        try:
            await send_routed(dict(os.environ), "errors", OpsNotice(
                key=f"v40-scanner-{scope}-{'failure' if failed else 'recovery'}",
                title="Scanner degraded" if failed else "Scanner recovered",
                description=f"Scanner {scope}: {'failed; inspect private logs' if failed else 'completed successfully'}",
                severity="error" if failed else "success",
            ))
        except Exception:
            LOGGER.warning("V40 scanner incident notification failed")

    async def cycle(self) -> None:
        try:
            await super().cycle()
        except Exception:
            await self._scanner_incident("cycle", True)
            raise
        else:
            await self._scanner_incident("cycle", False)

    async def process_eval(self, eval_at: datetime) -> None:
        await super().process_eval(eval_at)
        result=await inspect_new_v40_stage2(
            self.db.pool,eval_at=eval_at,observed_at=datetime.now(UTC),
        )
        LOGGER.info(
            "V40 SHADOW status=%s stage2=%d vol30_skip=%d "
            "vol30_pass=%d live_authorization=false entry_allowed=false",
            result.status,result.validated_stage2,result.vol30_skip,
            result.vol30_passed_research_only,
        )
        if result.status == "V40_SHADOW_SIGNAL_OR_HISTORY_VALIDATION_HALTED":
            await self._scanner_incident("validation", True)
        elif result.history_verified:
            await self._scanner_incident("validation", False)
        # Verifiable market-signal provenance for supervised pilot operations.
        # Do NOT infer an order can be sent from this scanner receipt.
        for receipt in result.passed_signals:
            LOGGER.info(
                "V40 VERIFIED_SIGNAL signal_id=%d symbol=%s tier=%s "
                "p2_at=%s pre24_vol_pct=%.4f "
                "entry_allowed=false live_authorization=false no_order=true",
                receipt.signal_id,receipt.symbol,receipt.tier,
                receipt.p2_at.isoformat(),receipt.pre24_vol_pct,
            )
            # Yellow signal notice ONLY after signed source identity, causal
            # history and VOL30 were verified. No order implication.
        # A public source-eligible alert is NOT a private trade admission.
        # Legacy private notifications retain the old qualified subset when
        # no dedicated public route is configured.
        env = dict(os.environ)
        if SIGNALS in env:
            for receipt in result.eligible_signals:
                notice = public_signal_notice(receipt)
                if notice is not None:
                    try:
                        await send_routed(env, "signals", notice)
                    except Exception:
                        LOGGER.warning("V40 public signal notification failed")
        else:
            for receipt in result.passed_signals:
                notice = stage2_notice(receipt)
                if notice is not None:
                    await send_v40_notice(env, notice)


async def main() -> None:
    require_v40_shadow_render_guards(os.environ)
    configure_logging(os.getenv("LOG_LEVEL","INFO"))
    LOGGER.info("V40_DISCORD_CONFIG role=scanner configured=%s",
                bool(webhook_from_env(os.environ)))
    worker=V40Stage2RenderScanner()
    loop=asyncio.get_running_loop()
    for sig in (signal.SIGTERM,signal.SIGINT):
        loop.add_signal_handler(sig,worker.stop_event.set)
    await worker.run()


if __name__=="__main__":
    asyncio.run(main())
