"""Real V40 four-slot portfolio execution worker (gated, non-autonomous).

This is the application-level composition and lifecycle integration that drives
the exact frozen four-slot strategy end-to-end:

    idle account/stop/settlement graph -> V40PortfolioSupervisor
    -> run_v40_portfolio_supervisor

Position management is independent of new Stage2 availability: the idle graph
has NO entry coordinator, so a NONFLAT account continues to receive completed-
bar projections, exit decisions, stop/cursor commits, funding and native-close
reconciliation even when there are no new candidates. A genuine FLAT + signal
entry requires the separate signal-specific factory plus a certified four-slot
permit, neither of which is issued here.

No ``LiveMutationPermit`` is issued, no order is placed, and every verified
input (account scope, caps, leverage, parity report) must be supplied by the
operator; missing or invalid inputs fail closed rather than substituting
arbitrary placeholder values.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from dataclasses import asdict, dataclass
from decimal import Decimal as D
from typing import Any, Callable, Mapping

FLAG = "T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED"
SOURCE_DSN = "T100_V40_SIGNAL_READER_DSN"
LEDGER_DSN = "T100_V40_EXECUTOR_RUNTIME_DSN"
WRITER_DSN = "T100_V40_PORTFOLIO_WRITER_DSN"
ACCOUNT_SCOPE_KEY = "T100_V40_ACCOUNT_SCOPE_SHA256"
LEVERAGE_KEY = "T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE"
MAX_ORDER_KEY = "T100_V40_PORTFOLIO_MAX_ORDER_USDT"
MAX_TOTAL_KEY = "T100_V40_PORTFOLIO_MAX_TOTAL_USDT"
MAX_DAILY_KEY = "T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT"
PORTFOLIO_SCOPE = "T100_V40_FOUR_SLOT_PRODUCTION_TRIAL"
INTERVAL_SECONDS = 15
FEE_RESERVE_RATIO = D("0.02")

# Supervisor statuses that represent an ordinary, non-terminal outcome that
# must continue monitoring (not a genuine ambiguous/terminal incident).
_REPEAT_STATUSES = frozenset({
    "V40_SUPERVISOR_WAIT_GENUINE_STAGE2",
    "V40_SUPERVISOR_DUPLICATE_SYMBOL_SKIP",
    "V40_SUPERVISOR_FOUR_SLOTS_OCCUPIED",
    "V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE",
    "V40_SUPERVISOR_BAR_COMMITTED_REOBSERVE",
    "V40_SUPERVISOR_ONE_PROTECTED_ENTRY_REOBSERVE",
})


@dataclass(frozen=True)
class V40PortfolioWorkerStatus:
    status: str
    release_config_verified: bool = False
    genuine_signal_observed: bool = False
    order_post_may_have_occurred: bool = False
    entry_allowed: bool = False
    live_authorization: bool = False
    observed_slots: int = 0
    signal_id: int | None = None
    symbol: str | None = None
    must_reconcile_before_next_cycle: bool = False
    precheck_failure_code: str | None = None


def _redact(status: str, **kwargs: Any) -> V40PortfolioWorkerStatus:
    return V40PortfolioWorkerStatus(status=status, **kwargs)


def _positive_decimal(raw: str | None) -> D | None:
    if raw is None or raw == "":
        return None
    try:
        value = D(raw)
    except Exception:  # noqa: BLE001 - invalid decimal string yields None, never raised
        return None
    if not value.is_finite() or value <= 0:
        return None
    return value


def validate_portfolio_config(env: Mapping[str, str]) -> V40PortfolioWorkerStatus:
    """Hard paper/kill + separated-role + verified-input gate, BEFORE any I/O.

    The four-slot worker is disabled by default. It HALTS unless the operator
    explicitly enables it AND supplies the independently verified account scope,
    the frozen portfolio caps and leverage, and the three separated SQL roles.
    No flag here fabricates a permit or substitutes a placeholder value.
    """
    if not isinstance(env, Mapping):
        return _redact("V40_PORTFOLIO_WORKER_ENV_NOT_MAPPING")
    if not all((
        env.get(FLAG) == "true",
        env.get("T100_V40_EXECUTOR_DISABLED_WORKER") != "true",
        env.get("T100_V40_ACCOUNT_PROFILE") == "DEDICATED_WEB_PILOT",
        env.get("T100_EXECUTION_MODE") == "paper",
        env.get("TRADING_MODE") == "paper",
        env.get("T100_LIVE_KILL_SWITCH") == "true",
        env.get("T100_LIVE_ORDER_API_ENABLED") == "false",
        env.get("EXECUTION_ENABLED") == "false",
        not env.get("DATABASE_URL"),
        not env.get("T100_LIVE_DATABASE_URL"),
        not env.get("T100_V40_TRADER_API_KEY"),
        not env.get("T100_V40_TRADER_API_SECRET"),
        env.get("T100_V40_FIRST_CANARY_ORDER_WORKER_ENABLED") != "true",
    )):
        return _redact("V40_PORTFOLIO_WORKER_ACCOUNT_OR_KILL_ISOLATION_HALT")
    dsns = (env.get(SOURCE_DSN), env.get(LEDGER_DSN), env.get(WRITER_DSN))
    if any(
        type(d) is not str or not d.startswith(("postgresql://", "postgres://"))
        or len(d) > 3000
        for d in dsns
    ):
        return _redact("V40_PORTFOLIO_WORKER_DATABASE_ROLE_DSN_MISSING")
    if len({dsns[0], dsns[1], dsns[2]}) != 3:
        return _redact("V40_PORTFOLIO_WORKER_SQL_ROLES_NOT_SEPARATED")
    key, secret = env.get("MEXC_API_KEY"), env.get("MEXC_API_SECRET")
    if (
        type(key) is not str or len(key) < 12 or key != key.strip()
        or type(secret) is not str or len(secret) < 16 or secret != secret.strip()
    ):
        return _redact("V40_PORTFOLIO_WORKER_PILOT_ACCOUNT_KEY_MISSING")
    scope = env.get(ACCOUNT_SCOPE_KEY, "")
    if type(scope) is not str or re.fullmatch(r"[a-f0-9]{64}", scope) is None:
        return _redact("V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_UNVERIFIED")
    leverage_raw = env.get(LEVERAGE_KEY, "")
    if (
        type(leverage_raw) is not str or not leverage_raw.isdecimal()
        or not 1 <= int(leverage_raw) <= 5
    ):
        return _redact("V40_PORTFOLIO_WORKER_LEVERAGE_UNVERIFIED")
    caps = (
        _positive_decimal(env.get(MAX_ORDER_KEY)),
        _positive_decimal(env.get(MAX_TOTAL_KEY)),
        _positive_decimal(env.get(MAX_DAILY_KEY)),
    )
    if any(v is None for v in caps):
        return _redact("V40_PORTFOLIO_WORKER_CAPS_UNVERIFIED")
    return _redact(
        "V40_PORTFOLIO_WORKER_RELEASE_CONFIG_VERIFIED",
        release_config_verified=True,
    )


def build_portfolio_post_context(
    *,
    signal: Any,
    snapshot: Any,
    quote: Any,
    intent: Any,
) -> Any:
    """Construct the frozen cross-leverage order context for one candidate.

    Binds the exact frozen lot notional (never resized), the portfolio gross
    after entry, the equity observed at plan time, the protected remaining
    margin headroom, the fixed 2% fee reserve, and the feasible CROSS leverage
    plan. Pure computation: no POST, no SQL, no permit. This is used only by the
    separate signal-specific entry path (gated behind a certified permit); the
    idle worker never constructs it.
    """
    from app.t100_v40_exchange_leverage_plan import (
        STATUS_FEASIBLE,
        V40CrossLeveragePlan,
    )
    from app.t100_v40_portfolio_order_transport import V40PortfolioPostContext

    plan = getattr(quote, "exact_cross_leverage_plan", None)
    if (
        type(plan) is not V40CrossLeveragePlan
        or plan.status != STATUS_FEASIBLE
        or plan.selected_exchange_cross_leverage is None
        or plan.signal_id != signal.signal_id
        or plan.symbol != signal.symbol
        or plan.exact_order_notional_usdt != intent.notional_usdt
    ):
        raise ValueError("V40_PORTFOLIO_CONTEXT_FROZEN_PLAN_UNVERIFIED")
    occupied = int(getattr(snapshot, "occupied_slots", 0))
    owned_ids: tuple[str, ...] = ()
    recovery = getattr(snapshot, "recovery", None)
    if recovery is not None:
        recovered = getattr(recovery, "recovered", ()) or ()
        owned_ids = tuple(str(p.position_id) for p in recovered)
    if len(owned_ids) != occupied:
        raise ValueError("V40_PORTFOLIO_CONTEXT_OWNED_IDS_MISMATCH")
    return V40PortfolioPostContext(
        expected_occupied_slots=occupied,
        expected_owned_position_ids=owned_ids,
        frozen_order_notional_usdt=intent.notional_usdt,
        frozen_portfolio_gross_after_entry_usdt=plan.portfolio_gross_after_entry_usdt,
        frozen_equity_at_plan_usdt=plan.observed_equity_usdt,
        protected_remaining_margin_headroom_usdt=(
            plan.remaining_margin_after_order_and_fees_usdt
        ),
        fee_reserve_usdt=intent.notional_usdt * FEE_RESERVE_RATIO,
        leverage_plan=plan,
    )


async def _assemble_idle_and_run_one(
    env: Mapping[str, str],
    *,
    source_pool: Any,
    ledger_pool: Any,
    writer_pool: Any,
    client: Any,
    probe: Any,
    public_get: Any,
    caps: Any,
    parity_report: dict[str, Any],
    account_scope_sha256: str,
    holder_id: str,
) -> Any:
    """Real idle-graph assembly + one supervisor cycle (no entry, no permit)."""
    from app.t100_v40_concrete_idle_portfolio_factory import (
        assemble_concrete_v40_idle_portfolio_graph,
    )
    from app.t100_v40_live_portfolio_supervisor import run_v40_portfolio_supervisor

    graph = assemble_concrete_v40_idle_portfolio_graph(
        source_pool=source_pool, ledger_pool=ledger_pool, writer_pool=writer_pool,
        client=client, probe=probe, public_get=public_get,
        account_scope_sha256=account_scope_sha256, caps=caps,
        parity_report=parity_report, holder_id=holder_id,
        now_ms=lambda: int(_now_ms()),
    )
    return await run_v40_portfolio_supervisor(
        graph.supervisor, permit=None, max_cycles=1,
    )


def _now_ms() -> int:
    import time
    return int(time.time() * 1000)


def _caps_from_env(env: Mapping[str, str]) -> Any:
    from app.t100_live_execution import LiveCaps
    return LiveCaps(
        max_order_usdt=_positive_decimal(env.get(MAX_ORDER_KEY)),
        max_portfolio_usdt=_positive_decimal(env.get(MAX_TOTAL_KEY)),
        max_daily_loss_usdt=_positive_decimal(env.get(MAX_DAILY_KEY)),
        leverage=int(env.get(LEVERAGE_KEY, "1")),
        risk_profile=PORTFOLIO_SCOPE,
    )


def _parity_report() -> dict[str, Any]:
    from app.t100_v40_first_canary_parity_evidence import (
        load_verified_frozen_v40_entry_parity,
    )
    return load_verified_frozen_v40_entry_parity()


async def run_portfolio_cycle(
    env: Mapping[str, str],
    *,
    act: Any = None,
    deps: Any = None,
) -> V40PortfolioWorkerStatus:
    """One bounded, fenced portfolio pass; terminal halt on any unknown result.

    ``act`` / ``deps`` inject a synthetic action or dependency bundle for the
    offline integration tests. The default runs the REAL idle-graph composition:
    observe the current account, run the supervisor for exits/stops/cursors and
    (when FLAT) the entry decision. Position management proceeds with no new
    Stage2 signal; a genuine entry requires the separate signal-specific factory
    and a certified permit, neither of which is issued here.
    """
    configured = validate_portfolio_config(env)
    if not configured.release_config_verified:
        return configured
    if act is not None:
        try:
            outcome = await act(env)
        except Exception as error:  # noqa: BLE001 - redacted halt
            return _redact(
                "V40_PORTFOLIO_WORKER_ACT_UNKNOWN_HALT",
                release_config_verified=True,
                order_post_may_have_occurred=True,
                precheck_failure_code=_safe_code(error),
            )
        if type(outcome) is not V40PortfolioWorkerStatus:
            return _redact(
                "V40_PORTFOLIO_WORKER_RESULT_UNVERIFIED_NO_RETRY",
                release_config_verified=True,
                order_post_may_have_occurred=True,
            )
        return outcome
    return await _run_real_portfolio_cycle(env, deps=deps)


async def _run_real_portfolio_cycle(
    env: Mapping[str, str],
    *,
    deps: Any = None,
) -> V40PortfolioWorkerStatus:
    """Real source/signed-GET/idle-graph/supervisor wiring (gated)."""
    import asyncpg
    import httpx

    from app.mexc_trade import MexcTradeClient
    from app.t100_live_readonly_probe import ReadOnlyMexcProbe

    source_pool = ledger_pool = writer_pool = None
    venue_client = None
    try:
        if deps is not None:
            (
                source_pool, ledger_pool, writer_pool,
                venue_client, probe, public_get,
            ) = deps
        else:
            source_pool = await asyncpg.create_pool(
                dsn=env[SOURCE_DSN], ssl="require", min_size=1, max_size=1,
                timeout=12, command_timeout=15,
                server_settings={"default_transaction_read_only": "on"},
            )
            ledger_pool = await asyncpg.create_pool(
                dsn=env[LEDGER_DSN], ssl="require", min_size=1, max_size=1,
                timeout=12, command_timeout=15,
                server_settings={"default_transaction_read_only": "on"},
            )
            writer_pool = await asyncpg.create_pool(
                dsn=env[WRITER_DSN], ssl="require", min_size=1, max_size=1,
                timeout=12, command_timeout=15,
            )
            venue_client = MexcTradeClient(
                "https://api.mexc.com",
                api_key=env["MEXC_API_KEY"],
                api_secret=env["MEXC_API_SECRET"],
            )
            probe = ReadOnlyMexcProbe(venue_client)
            public_get = None
        if len({id(source_pool), id(ledger_pool), id(writer_pool)}) != 3:
            return _redact(
                "V40_PORTFOLIO_WORKER_SQL_POOL_COLLISION_HALT",
                release_config_verified=True,
            )
        if public_get is None:
            public_get = httpx.AsyncClient(
                base_url="https://api.mexc.com",
                trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(10.0),
            )
        try:
            parity_report = _parity_report()
        except Exception:  # noqa: BLE001 - unverified parity fails closed, never raised
            return _redact(
                "V40_PORTFOLIO_WORKER_PARITY_REPORT_UNVERIFIED",
                release_config_verified=True,
            )
        caps = _caps_from_env(env)
        report = await _assemble_idle_and_run_one(
            env,
            source_pool=source_pool, ledger_pool=ledger_pool,
            writer_pool=writer_pool, client=venue_client, probe=probe,
            public_get=public_get, caps=caps, parity_report=parity_report,
            account_scope_sha256=env[ACCOUNT_SCOPE_KEY],
            holder_id="v40-four-slot-portfolio-render",
        )
        return _map_report(report)
    except Exception as error:  # noqa: BLE001 - redacted halt
        return _redact(
            "V40_PORTFOLIO_WORKER_SIGNED_GET_OR_SQL_UNKNOWN_HALT",
            release_config_verified=True,
            order_post_may_have_occurred=True,
            precheck_failure_code=_safe_code(error),
        )
    finally:
        if public_get is not None and getattr(public_get, "aclose", None):
            try:
                await public_get.aclose()
            except Exception:  # noqa: BLE001, S110 - best-effort teardown
                pass
        if venue_client is not None and deps is None:
            try:
                await venue_client.close()
            except Exception:  # noqa: BLE001, S110 - best-effort teardown
                pass
        if deps is None:
            for pool in (source_pool, ledger_pool, writer_pool):
                if pool is not None:
                    try:
                        await pool.close()
                    except Exception:  # noqa: BLE001, S110 - best-effort teardown
                        pass


def _map_report(report: Any) -> V40PortfolioWorkerStatus:
    if report is None or type(getattr(report, "status", None)) is not str:
        return _redact(
            "V40_PORTFOLIO_WORKER_RESULT_UNVERIFIED_NO_RETRY",
            release_config_verified=True,
            order_post_may_have_occurred=True,
        )
    return _redact(
        "V40_PORTFOLIO_WORKER_SUPERVISOR_" + report.status,
        release_config_verified=True,
        genuine_signal_observed=(
            getattr(report, "signal_id", None) is not None
            or getattr(report, "observed_slots", 0) > 0
        ),
        order_post_may_have_occurred=(
            bool(getattr(report, "origin_may_have_mutated", False))
            or bool(getattr(report, "stop_post_may_have_occurred", False))
        ),
        entry_allowed=bool(getattr(report, "entries_allowed", False)),
        live_authorization=bool(getattr(report, "live_authorization", False)),
        observed_slots=int(getattr(report, "observed_slots", 0) or 0),
        signal_id=getattr(report, "signal_id", None),
        must_reconcile_before_next_cycle=bool(
            getattr(report, "must_reconcile_before_next_cycle", False)
        ),
    )


def _safe_code(error: Exception) -> str | None:
    code = str(error)
    if re.fullmatch(r"V40_[A-Z0-9_]{5,120}", code):
        return code
    return None


async def run_portfolio_monitor(
    env: Mapping[str, str], *,
    max_cycles: int | None = None,
    cycle: Callable[..., Any] = run_portfolio_cycle,
    pause: Any = asyncio.sleep,
) -> int:
    """Continuous loop. Ordinary non-entry outcomes continue; genuine terminal
    or ambiguous execution incidents halt with a non-zero exit and are never
    auto-retried.
    """
    if max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1):
        return 2
    count = 0
    while True:
        try:
            report = await cycle(env)
        except Exception as error:  # noqa: BLE001 - redacted halt
            report = _redact(
                "V40_PORTFOLIO_WORKER_UNEXPECTED_HALT",
                order_post_may_have_occurred=True,
                precheck_failure_code=_safe_code(error),
            )
        if type(report) is not V40PortfolioWorkerStatus:
            report = _redact("V40_PORTFOLIO_WORKER_UNTRUSTED_CYCLE_RESULT_HALT")
        print(json.dumps(asdict(report), sort_keys=True), flush=True)
        supervisor_status = report.status
        supervisor_status = supervisor_status.removeprefix("V40_PORTFOLIO_WORKER_SUPERVISOR_")
        ordinary = (
            supervisor_status in _REPEAT_STATUSES
            and report.must_reconcile_before_next_cycle is False
            and report.order_post_may_have_occurred is False
        )
        if not ordinary:
            # Genuine terminal / ambiguous incident: halt, never auto-retry.
            return 2
        count += 1
        if max_cycles is not None and count >= max_cycles:
            return 0
        await pause(float(INTERVAL_SECONDS))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", required=True)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.once:
        report = asyncio.run(run_portfolio_cycle(dict(os.environ)))
        print(json.dumps(asdict(report), sort_keys=True), flush=True)
        return 0 if report.release_config_verified else 2
    return asyncio.run(run_portfolio_monitor(dict(os.environ)))


if __name__ == "__main__":
    raise SystemExit(main())
