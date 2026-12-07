"""Real V40 four-slot portfolio execution worker (gated, non-autonomous).

This is the missing application-level composition and lifecycle integration
that drives the exact frozen four-slot strategy end-to-end:

    source observation -> frozen admission/lot -> signed cross-leverage context
    -> assemble_concrete_v40_signal_graph -> V40PortfolioSupervisor
    -> run_v40_portfolio_supervisor

It is NOT a live executor by default. Every activation flag is off, the three
SQL DSNs are separated, no ``LiveMutationPermit`` is issued here, and the
certified transport permit gate is preserved. It fails closed on any missing
guard. A brand-new concrete graph is assembled for each distinct candidate
(one signal, one frozen lot, one CROSS leverage plan); no graph is reused
across signals.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal as D
from typing import Any, Mapping

FLAG = "T100_V40_FOUR_SLOT_PORTFOLIO_WORKER_ENABLED"
SOURCE_DSN = "T100_V40_SIGNAL_READER_DSN"
LEDGER_DSN = "T100_V40_EXECUTOR_RUNTIME_DSN"
WRITER_DSN = "T100_V40_PORTFOLIO_WRITER_DSN"
PORTFOLIO_SCOPE = "T100_V40_FOUR_SLOT_PRODUCTION_TRIAL"
FEE_RESERVE_RATIO = D("0.02")
INTERVAL_SECONDS = 15

_FROZEN_SOURCE_OK = "FROZEN_V40_STAGE2_SOURCE_VALIDATED_NONAUTHORIZING"


@dataclass(frozen=True)
class V40PortfolioWorkerStatus:
    status: str
    release_config_verified: bool = False
    genuine_signal_observed: bool = False
    order_post_may_have_occurred: bool = False
    entry_allowed: bool = False
    live_authorization: bool = False
    signal_id: int | None = None
    symbol: str | None = None
    precheck_failure_code: str | None = None


def _redact(status: str, **kwargs: Any) -> V40PortfolioWorkerStatus:
    return V40PortfolioWorkerStatus(status=status, **kwargs)


def validate_portfolio_config(env: Mapping[str, str]) -> V40PortfolioWorkerStatus:
    """Hard paper/kill + separated-role + four-slot gate, BEFORE any network I/O.

    The four-slot worker is disabled by default. It HALTS unless the operator
    explicitly enables it AND keeps the legacy global order API off (the
    four-slot path uses the distinct typed portfolio permit, never the legacy
    global adapter). No flag here fabricates a permit.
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

    The context binds the exact frozen lot notional (never resized), the
    portfolio gross after entry, the equity observed at plan time, the
    protected remaining margin headroom, the fixed 2% fee reserve, and the
    selected CROSS leverage plan. It is a pure computation: no POST, no SQL,
    no permit. ``quote.exact_cross_leverage_plan`` must be the feasible frozen
    plan produced by ``V40OwnedCrossCandidateWitness.quote_exact_intent``.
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


async def run_portfolio_cycle(
    env: Mapping[str, str],
    *,
    act: Any = None,
) -> V40PortfolioWorkerStatus:
    """One bounded, fenced portfolio pass; terminal halt on any unknown result.

    ``act`` injects a synthetic action for the offline integration tests. When
    omitted, the REAL signal-specific four-slot action runs: it observes the
    current account + genuine Stage2 candidate, computes the frozen cross-
    leverage context, assembles the concrete graph, and runs one supervisor
    cycle. It is gated: no ``LiveMutationPermit`` is issued here, so the
    supervisor reports ``ENTRY_PERMIT_UNAVAILABLE`` and never places an order.
    """
    configured = validate_portfolio_config(env)
    if not configured.release_config_verified:
        return configured
    if act is not None:
        try:
            outcome = await act(env)
        except Exception as error:  # noqa: BLE001 - redacted halt, never surfaced exception text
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
    return await _run_real_portfolio_cycle(env)


async def _run_real_portfolio_cycle(
    env: Mapping[str, str],
) -> V40PortfolioWorkerStatus:
    """Real source/signed-GET/frozen-context/graph/supervisor wiring (gated)."""
    import time
    from hashlib import sha256

    import asyncpg
    import httpx

    from app.mexc_trade import MexcTradeClient
    from app.t100_live_execution import LiveCaps
    from app.t100_live_four_slot_ledger_reader import PostgresFourSlotLedgerReader
    from app.t100_live_four_slot_mexc_readonly import (
        FourSlotMexcCompleteness,
        FourSlotMexcReadVenue,
    )
    from app.t100_live_four_slot_snapshot_coordinator import (
        FourSlotSnapshotCoordinator,
    )
    from app.t100_live_readonly_probe import ReadOnlyMexcProbe
    from app.t100_live_v40_entry_coordinator import prepare_candidate
    from app.t100_live_v40_stage2_source import (
        PostgresV40Stage2Source,
        V40SourceCandidate,
    )
    from app.t100_v40_admission import VOL_SKIP_THRESHOLD
    from app.t100_v40_canary_daily_loss import (
        V40HistoryGetOnly,
        observe_daily_loss,
    )
    from app.t100_v40_canary_key_permissions import (
        read_v40_key_permissions_signed_get,
    )
    from app.t100_v40_concrete_portfolio_factory import (
        assemble_concrete_v40_signal_graph,
    )
    from app.t100_v40_guardian_post_gate import PostgresV40GuardianPostGate
    from app.t100_v40_live_portfolio_supervisor import run_v40_portfolio_supervisor
    from app.t100_v40_owned_cross_candidate_witness import (
        V40OwnedCrossCandidateWitness,
    )
    from app.t100_v40_unreleased_same_signer_risk_reader import (
        V40SameSignerCurrentRiskReader,
    )

    source_pool = ledger_pool = writer_pool = None
    venue_client = None
    try:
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
        if len({id(source_pool), id(ledger_pool), id(writer_pool)}) != 3:
            return _redact(
                "V40_PORTFOLIO_WORKER_SQL_POOL_COLLISION_HALT",
                release_config_verified=True,
            )
        signer_scope = sha256(
            b"T100_V40_PORTFOLIO_SIGNER_CORRELATION_V1\x00"
            + env["MEXC_API_KEY"].encode()
        ).hexdigest()
        venue_client = MexcTradeClient(
            "https://api.mexc.com",
            api_key=env["MEXC_API_KEY"],
            api_secret=env["MEXC_API_SECRET"],
        )
        probe = ReadOnlyMexcProbe(venue_client)
        ledger = PostgresFourSlotLedgerReader(ledger_pool)
        venue = FourSlotMexcReadVenue(probe)
        completeness = FourSlotMexcCompleteness(probe, venue)
        snapshots = FourSlotSnapshotCoordinator(
            ledger=ledger, venue=venue, completeness=completeness,
        )
        source = PostgresV40Stage2Source(
            source_pool, restricted_source_reader=True,
        )
        async with httpx.AsyncClient(
            base_url="https://api.mexc.com",
            trust_env=False, follow_redirects=False,
            timeout=httpx.Timeout(10.0),
        ) as public_http:
            same_signer = V40SameSignerCurrentRiskReader(
                ledger=ledger, private=probe, public=public_http,
                clock_ms=lambda: int(time.time() * 1000),
            )

            async def _permissions():
                return await read_v40_key_permissions_signed_get(
                    key=env["MEXC_API_KEY"], secret=env["MEXC_API_SECRET"],
                    client=public_http,
                )

            async def _daily_loss():
                reader = V40HistoryGetOnly(
                    public_http, api_key=env["MEXC_API_KEY"],
                    api_secret=env["MEXC_API_SECRET"],
                )
                return await observe_daily_loss(
                    reader, now=datetime.now(timezone.utc),
                )

            witness = V40OwnedCrossCandidateWitness(
                ledger=ledger, snapshots=snapshots, venue=venue,
                private=probe, public=public_http,
                same_signer_risk=same_signer,
                read_key_permissions=_permissions,
                read_daily_loss=_daily_loss,
                clock_ms=lambda: int(time.time() * 1000),
            )
            flat_guard = PostgresV40GuardianPostGate(ledger_pool)
            now = datetime.now(timezone.utc)
            batch = await source.latest_candidates(observed_at=now)
            candidates = [
                c for c in getattr(batch, "candidates", ())
                if type(c) is V40SourceCandidate
            ]
            if not candidates:
                return _redact(
                    "V40_PORTFOLIO_WORKER_WAIT_GENUINE_STAGE2",
                    release_config_verified=True,
                )
            signal = candidates[0]
            if signal.pre24_vol_pct >= VOL_SKIP_THRESHOLD:
                return _redact(
                    "V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP",
                    release_config_verified=True,
                    genuine_signal_observed=True,
                    signal_id=signal.signal_id, symbol=signal.symbol,
                )
            gate = await flat_guard.verify()
            if gate.status != (
                "V40_GUARDIAN_POST_GATE_CURRENT_FLAT_UNLATCHED_NONAUTHORIZING"
            ):
                return _redact(
                    "V40_PORTFOLIO_WORKER_GUARDIAN_NOT_READY",
                    release_config_verified=True,
                    genuine_signal_observed=True,
                    signal_id=signal.signal_id, symbol=signal.symbol,
                )
            snapshot = await snapshots.inspect()
            risk, terms = await witness.inspect(signal)
            planned = prepare_candidate(
                signal=signal, witness=snapshot, risk=risk, terms=terms,
                cost_bps=100.0,
            )
            if planned is None:
                return _redact(
                    "V40_PORTFOLIO_WORKER_FROZEN_ADMISSION_REJECTED",
                    release_config_verified=True,
                    genuine_signal_observed=True,
                    signal_id=signal.signal_id, symbol=signal.symbol,
                )
            caps = LiveCaps(
                max_order_usdt=D("500"), max_portfolio_usdt=D("1000"),
                max_daily_loss_usdt=D("100"), leverage=2,
                risk_profile=PORTFOLIO_SCOPE,
            )
            quote, _depth = await witness.quote_exact_intent(
                signal, planned.intent, max_slippage_bps=caps.max_slippage_bps,
            )
            context = build_portfolio_post_context(
                signal=signal, snapshot=snapshot, quote=quote,
                intent=planned.intent,
            )
            graph = assemble_concrete_v40_signal_graph(
                source_pool=source_pool, ledger_pool=ledger_pool,
                writer_pool=writer_pool, client=venue_client, probe=probe,
                public_get=public_http,
                account_scope_sha256=signer_scope,
                signal=signal, context=context,
                entry_risk_witness=witness, depth_witness=witness,
                current_stop_preflight=None,
                caps=caps, parity_report={}, holder_id="v40-four-slot-render",
                now_ms=lambda: int(time.time() * 1000),
            )
            report = await run_v40_portfolio_supervisor(
                graph.supervisor, permit=None, max_cycles=1,
            )
            if report.live_authorization or report.entries_allowed:
                return _redact(
                    "V40_PORTFOLIO_WORKER_UNEXPECTED_AUTHORIZATION_HALT",
                    release_config_verified=True,
                    order_post_may_have_occurred=report.exchange_posts > 0,
                    signal_id=signal.signal_id, symbol=signal.symbol,
                )
            return _redact(
                f"V40_PORTFOLIO_WORKER_SUPERVISOR_{report.status}",
                release_config_verified=True,
                genuine_signal_observed=True,
                signal_id=signal.signal_id, symbol=signal.symbol,
                order_post_may_have_occurred=report.exchange_posts > 0,
            )
    except Exception as error:  # noqa: BLE001 - redacted halt, never surfaced exception text
        return _redact(
            "V40_PORTFOLIO_WORKER_SIGNED_GET_OR_SQL_UNKNOWN_HALT",
            release_config_verified=True,
            order_post_may_have_occurred=True,
            precheck_failure_code=_safe_code(error),
        )
    finally:
        if venue_client is not None:
            try:
                await venue_client.close()
            except Exception:  # noqa: BLE001, S110 - best-effort teardown
                pass
        for pool in (source_pool, ledger_pool, writer_pool):
            if pool is not None:
                try:
                    await pool.close()
                except Exception:  # noqa: BLE001, S110 - best-effort teardown
                    pass


def _safe_code(error: Exception) -> str | None:
    import re
    code = str(error)
    if re.fullmatch(r"V40_[A-Z0-9_]{5,120}", code):
        return code
    return None


async def run_portfolio_monitor(
    env: Mapping[str, str], *, max_cycles: int | None = None,
    cycle: Any = run_portfolio_cycle,
    pause: Any = asyncio.sleep,
) -> int:
    if max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1):
        return 2
    count = 0
    while True:
        try:
            report = await cycle(env)
        except Exception as error:  # noqa: BLE001 - redacted halt, never surfaced exception text
            report = _redact(
                "V40_PORTFOLIO_WORKER_UNEXPECTED_HALT",
                order_post_may_have_occurred=True,
                precheck_failure_code=_safe_code(error),
            )
        if type(report) is not V40PortfolioWorkerStatus:
            report = _redact("V40_PORTFOLIO_WORKER_UNTRUSTED_CYCLE_RESULT_HALT")
        print(json.dumps(asdict(report), sort_keys=True), flush=True)
        if (
            not report.release_config_verified
            or report.status
            not in (
                "V40_PORTFOLIO_WORKER_WAIT_GENUINE_STAGE2",
                "V40_PORTFOLIO_WORKER_DUPLICATE_SYMBOL_SKIP",
                "V40_PORTFOLIO_WORKER_ENTRY_PERMIT_UNAVAILABLE",
            )
        ):
            # Terminal halt on any ambiguous/unverified outcome: never retried.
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
