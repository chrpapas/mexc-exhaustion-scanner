"""Gated V40 four-slot portfolio worker (non-autonomous, NOT a complete integration).

One worker composes both lifecycles over one signer and three separated SQL
roles, choosing per cycle from a single fresh account observation:

    idle graph observe() ->
      invalid frame, native-close mismatch, a due completed Min30 bar,
      four occupied slots or no unheld Stage2:
          idle supervisor (completed-bar / exit / stop / cursor / funding /
          native-close reconciliation; it has no entry coordinator)
      0..3 occupied slots, no due bar, an unheld Stage2:
          frozen strategy decision for the first unheld candidate, in frozen
          (admission_open_ts, signal_id) order, that the frozen strategy has
          not already rejected in this process:
            VOL30 gate -> prepare_candidate (plan_four_slot_v40 -> admission)
            -> executable lot -> CROSS leverage context
            -> assemble_concrete_v40_signal_graph -> supervisor (permit=None)

No ``LiveMutationPermit`` is issued here, so the signal-specific supervisor
reports ``ENTRY_PERMIT_UNAVAILABLE`` and never submits an order.

Configuration inputs are operator-supplied and only validated for format and
range (caps, leverage) or consistency (scope pin); they are not independently
verified venue facts. Unresolved dependencies (``UNRESOLVED_DEPENDENCIES``),
each of which fails closed and none of which is claimed resolved:

* VENUE_ACCOUNT_IDENTITY_EVIDENCE: ``T100_V40_ACCOUNT_SCOPE_SHA256`` must equal
  sha256(``MEXC_API_KEY``). That proves credential/scope-pin consistency only
  (the configured key is the key the pin was enrolled with). It does not
  identify or verify the MEXC account (UID / sub-account) behind the key.
* FLAT_ACCOUNT_FOUR_SLOT_CANDIDATE_WITNESS: the only four-slot candidate witness
  (``V40OwnedCrossCandidateWitness``) requires 1..3 protected slots. On a FLAT
  account the default worker halts after the VOL30 gate, before any GET.
* INDEPENDENT_CURRENT_STOP_PREFLIGHT: see ``CURRENT_STOP_PREFLIGHT``.
* COORDINATOR_PINNED_GATE_AFTER_FROZEN_REJECTION: the supervisor and one-shot
  coordinator pin the FIRST unheld Stage2 of their own fresh tape and do not
  know this worker's frozen rejections. A later candidate considered after an
  earlier same-window rejection is reported as
  ``V40_PORTFOLIO_WORKER_ENTRY_GATE_PINNED_TO_REJECTED_CANDIDATE`` and cannot be
  entered, even with a permit.
* LIVE_MUTATION_PERMIT: no certified portfolio permit or transport exists.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from dataclasses import asdict, dataclass, replace
from decimal import Decimal as D
from typing import Any, Callable, Mapping, NamedTuple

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

UNRESOLVED_DEPENDENCIES: tuple[str, ...] = (
    "VENUE_ACCOUNT_IDENTITY_EVIDENCE",
    "FLAT_ACCOUNT_FOUR_SLOT_CANDIDATE_WITNESS",
    "INDEPENDENT_CURRENT_STOP_PREFLIGHT",
    "COORDINATOR_PINNED_GATE_AFTER_FROZEN_REJECTION",
    "LIVE_MUTATION_PERMIT",
)

# Unresolved dependency: this worker supplies no independently constructed or
# reviewed current-stop preflight to the signal-specific graph. With ``None``
# the factory substitutes its default ``V40RealCurrentStopPreflight`` bound to
# that graph's own readers. Stop tightening must therefore stay unreachable,
# and it fails closed before any preflight, stop journal or POST: no permit is
# issued (STOP_PERMIT_UNAVAILABLE is not ordinary, so the monitor halts), the
# ports refuse uncertified transport permits, and the stop port halts while
# LIVE_NATIVE_STOP_AMENDMENT_STATUS is not CERTIFIED.
CURRENT_STOP_PREFLIGHT: None = None

_SUPERVISOR_PREFIX = "V40_PORTFOLIO_WORKER_SUPERVISOR_"
# Supervisor statuses that represent an ordinary, non-terminal outcome that
# must continue monitoring (not a genuine ambiguous/terminal incident).
_SUPERVISOR_REPEAT_STATUSES = frozenset({
    "V40_SUPERVISOR_WAIT_GENUINE_STAGE2",
    "V40_SUPERVISOR_DUPLICATE_SYMBOL_SKIP",
    "V40_SUPERVISOR_FOUR_SLOTS_OCCUPIED",
    "V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE",
    "V40_SUPERVISOR_BAR_COMMITTED_REOBSERVE",
    "V40_SUPERVISOR_ONE_PROTECTED_ENTRY_REOBSERVE",
})
# Worker-native frozen strategy rejections. The rejected signal is never
# re-selected in this process, so a later Stage2 remains eligible.
_REJECTION_STATUSES = frozenset({
    "V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP",
    "V40_PORTFOLIO_WORKER_FROZEN_ADMISSION_REJECTED",
})
# Every ordinary worker status, exactly as reported by a cycle.
_REPEAT_STATUSES = frozenset(
    {_SUPERVISOR_PREFIX + status for status in _SUPERVISOR_REPEAT_STATUSES}
    | _REJECTION_STATUSES
    | {
        "V40_PORTFOLIO_WORKER_CANDIDATES_ALREADY_REJECTED_WAIT",
        "V40_PORTFOLIO_WORKER_ENTRY_GATE_PINNED_TO_REJECTED_CANDIDATE",
    }
)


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
    # sha256(MEXC_API_KEY) equals the scope pin. Never account identity.
    credential_scope_consistent: bool = False
    # No independent venue-account identity evidence exists; never set True.
    account_identity_verified: bool = False
    # Frozen strategy decision output for the considered candidate.
    pre24_vol_pct: float | None = None
    admission_action: str | None = None
    admission_reason: str | None = None
    modeled_notional_usdt: float | None = None
    order_notional_usdt: str | None = None
    order_volume_contracts: str | None = None
    # The candidate the supervisor's own pinned entry gate selected.
    supervisor_signal_id: int | None = None


class _WorkerDependencies(NamedTuple):
    """The resolved pools/clients of one cycle, injected or default-built."""

    source_pool: Any
    ledger_pool: Any
    writer_pool: Any
    client: Any
    probe: Any
    public_get: Any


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


def _api_key_fingerprint_matches_scope(api_key: str, scope: str) -> bool:
    """Constant-time sha256(api_key) == pinned scope (ledger ``scope_sha256``).

    Credential/scope-pin consistency ONLY: the configured signing key is the
    key the scope pin was enrolled with. It does not identify or verify the
    MEXC account (UID / sub-account) behind that key.
    """
    import hashlib
    import hmac
    digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, scope)


def validate_portfolio_config(env: Mapping[str, str]) -> V40PortfolioWorkerStatus:
    """Hard paper/kill + separated-role + input-validation gate, BEFORE any I/O.

    The four-slot worker is disabled by default. It HALTS unless the operator
    explicitly enables it AND supplies the three separated SQL roles, a scope
    pin equal to sha256(MEXC_API_KEY), and well-formed caps and leverage. A
    passing gate is configuration validation only: ``credential_scope_consistent``
    is True and ``account_identity_verified`` stays False.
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
        return _redact("V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_FORMAT_INVALID")
    if not _api_key_fingerprint_matches_scope(key, scope):
        return _redact(
            "V40_PORTFOLIO_WORKER_ACCOUNT_SCOPE_PIN_KEY_FINGERPRINT_MISMATCH"
        )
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
        credential_scope_consistent=True,
    )


def build_portfolio_post_context(
    *,
    signal: Any,
    snapshot: Any,
    quote: Any,
    intent: Any,
) -> Any:
    """Construct the frozen cross-leverage order context for one candidate."""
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
    rejected_signal_ids: frozenset[int] = frozenset(),
) -> V40PortfolioWorkerStatus:
    """One bounded, fenced portfolio pass; terminal halt on any unknown result.

    ``act`` injects a synthetic action; ``deps`` injects the pool/client
    (and optional candidate witness) bundle for the offline tests. The default
    (``deps=None``) builds the real pools/clients and runs the combined
    composition (idle position management + signal-specific entry decision).
    """
    configured = validate_portfolio_config(env)
    if not configured.release_config_verified:
        return configured
    if act is not None:
        try:
            outcome = await act(env)
        except Exception as error:  # noqa: BLE001 - redacted halt
            return _with_gate_evidence(_redact(
                "V40_PORTFOLIO_WORKER_ACT_UNKNOWN_HALT",
                release_config_verified=True,
                order_post_may_have_occurred=True,
                precheck_failure_code=_safe_code(error),
            ), configured)
        if type(outcome) is not V40PortfolioWorkerStatus:
            return _with_gate_evidence(_redact(
                "V40_PORTFOLIO_WORKER_RESULT_UNVERIFIED_NO_RETRY",
                release_config_verified=True,
                order_post_may_have_occurred=True,
            ), configured)
        return _with_gate_evidence(outcome, configured)
    return _with_gate_evidence(await _run_real_portfolio_cycle(
        env, deps=deps, rejected_signal_ids=rejected_signal_ids,
    ), configured)


def _with_gate_evidence(
    status: V40PortfolioWorkerStatus, configured: V40PortfolioWorkerStatus,
) -> V40PortfolioWorkerStatus:
    """Carry the gate's evidence level; account identity is never claimed."""
    return replace(
        status,
        credential_scope_consistent=configured.credential_scope_consistent,
        account_identity_verified=False,
    )


def _frozen_priority(candidate: Any) -> tuple[int, int]:
    return (candidate.admission_open_ts, candidate.signal_id)


def _unheld_candidates(frame: Any) -> tuple[Any, ...]:
    recovered = (
        frame.snapshot.recovery.recovered if frame.snapshot.occupied_slots else ()
    )
    held = {p.symbol for p in recovered}
    return tuple(c for c in frame.source.candidates if c.symbol not in held)


def _frozen_first_candidate(
    frame: Any, rejected_signal_ids: frozenset[int],
) -> Any:
    """First unheld Stage2 in frozen (admission_open_ts, signal_id) order that
    the frozen strategy has not already rejected in this process."""
    if type(rejected_signal_ids) is not frozenset:
        raise ValueError("V40_PORTFOLIO_WORKER_REJECTED_SIGNAL_IDS_INVALID")
    eligible = [
        c for c in _unheld_candidates(frame)
        if c.signal_id not in rejected_signal_ids
    ]
    return min(eligible, key=_frozen_priority) if eligible else None


def _signal_specific_entry_applies(frame: Any) -> bool:
    """Whether this cycle's frozen strategy decision is a new-entry decision.

    Candidates are considered with 0..3 occupied slots. Every other frame goes
    to the idle supervisor, which re-observes and applies its own gates.
    """
    from app.t100_v40_admission import MAX_POSITIONS
    from app.t100_v40_live_portfolio_supervisor import (
        V40PortfolioCycleFrame,
        V40PortfolioSupervisor,
    )

    if (
        type(frame) is not V40PortfolioCycleFrame
        # The exact frame gate the supervisor applies before any action.
        or not V40PortfolioSupervisor._frame_valid(frame)
        # Position management is serialized before any entry decision.
        or frame.completed_exit is not None
        or not 0 <= frame.snapshot.occupied_slots < MAX_POSITIONS
    ):
        return False
    unheld = _unheld_candidates(frame)
    # A source batch outside frozen order is left to the supervisor's halt.
    return bool(unheld) and list(unheld) == sorted(unheld, key=_frozen_priority)


async def _run_real_portfolio_cycle(
    env: Mapping[str, str],
    *,
    deps: Any = None,
    rejected_signal_ids: frozenset[int] = frozenset(),
) -> V40PortfolioWorkerStatus:
    """Real combined idle + signal-specific wiring (gated)."""
    import asyncpg
    import httpx

    from app.mexc_trade import MexcTradeClient
    from app.t100_live_readonly_probe import ReadOnlyMexcProbe

    source_pool = ledger_pool = writer_pool = None
    venue_client = None
    public_get = None
    probe = None
    witness = None
    owns_sql = owns_client = owns_public = False
    try:
        if deps is not None:
            (
                source_pool, ledger_pool, writer_pool,
                venue_client, probe, public_get,
            ) = deps[:6]
            witness = deps[6] if len(deps) > 6 else None
        else:
            owns_sql = True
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
            owns_client = True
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
            owns_public = True
            public_get = httpx.AsyncClient(
                base_url="https://api.mexc.com",
                trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(10.0),
            )
        # The ONE dependency bundle of this cycle, whether injected or built
        # above; the signal-specific entry never sees the raw ``deps`` argument.
        resolved = _WorkerDependencies(
            source_pool, ledger_pool, writer_pool,
            venue_client, probe, public_get,
        )
        try:
            parity_report = _parity_report()
        except Exception:  # noqa: BLE001 - unverified parity fails closed
            return _redact(
                "V40_PORTFOLIO_WORKER_PARITY_REPORT_UNVERIFIED",
                release_config_verified=True,
            )
        caps = _caps_from_env(env)
        account_scope = env[ACCOUNT_SCOPE_KEY]

        # Assemble the idle graph, then observe the current account exactly once
        # to decide which lifecycle drives this cycle.
        from app.t100_v40_concrete_idle_portfolio_factory import (
            assemble_concrete_v40_idle_portfolio_graph,
        )
        idle = assemble_concrete_v40_idle_portfolio_graph(
            source_pool=source_pool, ledger_pool=ledger_pool, writer_pool=writer_pool,
            client=venue_client, probe=probe, public_get=public_get,
            account_scope_sha256=account_scope, caps=caps,
            parity_report=parity_report, holder_id="v40-four-slot-portfolio-render",
            now_ms=lambda: int(_now_ms()),
        )
        frame = await idle.ports.observe()

        if _signal_specific_entry_applies(frame):
            # 0..3 occupied slots, no due bar, an unheld Stage2: the frozen
            # strategy's candidate decision (gated, never an order here).
            return await _run_signal_entry(
                env, frame=frame, deps=resolved, witness=witness, caps=caps,
                parity_report=parity_report, account_scope=account_scope,
                rejected_signal_ids=rejected_signal_ids,
            )
        # Position management, four slots, no unheld Stage2, native-close
        # mismatch or an invalid frame: the idle supervisor.
        from app.t100_v40_live_portfolio_supervisor import (
            run_v40_portfolio_supervisor,
        )
        report = await run_v40_portfolio_supervisor(
            idle.supervisor, permit=None, max_cycles=1,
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
        # Close only what this cycle created; injected resources stay open.
        if owns_public and public_get is not None:
            try:
                await public_get.aclose()
            except Exception:  # noqa: BLE001, S110 - best-effort teardown
                pass
        if owns_client and venue_client is not None:
            try:
                await venue_client.close()
            except Exception:  # noqa: BLE001, S110 - best-effort teardown
                pass
        if owns_sql:
            for pool in (source_pool, ledger_pool, writer_pool):
                if pool is not None:
                    try:
                        await pool.close()
                    except Exception:  # noqa: BLE001, S110 - best-effort teardown
                        pass


async def _run_signal_entry(
    env: Mapping[str, str],
    *,
    frame: Any,
    deps: _WorkerDependencies,
    witness: Any,
    caps: Any,
    parity_report: dict[str, Any],
    account_scope: str,
    rejected_signal_ids: frozenset[int],
) -> V40PortfolioWorkerStatus:
    """Frozen strategy decision for one candidate with 0..3 occupied slots.

    Every outcome is a worker-native status carrying the decision output;
    no permit is issued, so an admitted candidate ends at the supervisor's
    ENTRY_PERMIT_UNAVAILABLE gate.
    """
    from app.t100_live_v40_entry_coordinator import prepare_candidate
    from app.t100_v40_admission import VOL_SKIP_THRESHOLD
    from app.t100_v40_concrete_portfolio_factory import (
        assemble_concrete_v40_signal_graph,
    )
    from app.t100_v40_live_portfolio_supervisor import run_v40_portfolio_supervisor

    if type(deps) is not _WorkerDependencies:
        raise ValueError("V40_PORTFOLIO_WORKER_DEPENDENCIES_UNRESOLVED")
    slots = frame.snapshot.occupied_slots
    signal = _frozen_first_candidate(frame, rejected_signal_ids)
    if signal is None:
        # Every unheld Stage2 in the current window was already rejected by the
        # frozen strategy in this process: nothing new to decide.
        return _redact(
            "V40_PORTFOLIO_WORKER_CANDIDATES_ALREADY_REJECTED_WAIT",
            release_config_verified=True, observed_slots=slots,
        )
    observed = {
        "release_config_verified": True, "genuine_signal_observed": True,
        "observed_slots": slots, "signal_id": signal.signal_id,
        "symbol": signal.symbol, "pre24_vol_pct": signal.pre24_vol_pct,
    }
    if signal.pre24_vol_pct >= VOL_SKIP_THRESHOLD:
        return _redact(
            "V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP",
            admission_action="SKIP", admission_reason="vol_ge_30", **observed,
        )
    if witness is None:
        if slots == 0:
            # Unresolved dependency: V40OwnedCrossCandidateWitness requires
            # 1..3 protected slots and no four-slot FLAT witness exists. Halt
            # explicitly, before any signed GET, instead of failing inside it.
            return _redact(
                "V40_PORTFOLIO_WORKER_FLAT_CANDIDATE_WITNESS_UNAVAILABLE_HALT",
                **observed,
            )
        witness = await _build_witness(
            env, source_pool=deps.source_pool, ledger_pool=deps.ledger_pool,
            client=deps.client, probe=deps.probe, public_get=deps.public_get,
        )
    risk, terms = await witness.inspect(signal)
    planned = prepare_candidate(
        signal=signal, witness=frame.snapshot, risk=risk, terms=terms,
        cost_bps=100.0,
    )
    if planned is None:
        # VOL30 was decided above, so the frozen plan rejected this candidate.
        return _redact(
            "V40_PORTFOLIO_WORKER_FROZEN_ADMISSION_REJECTED",
            admission_action="REJECT", **observed,
        )
    decision = {
        "genuine_signal_observed": True,
        "signal_id": signal.signal_id, "symbol": signal.symbol,
        "pre24_vol_pct": signal.pre24_vol_pct,
        "admission_action": planned.plan.action,
        "admission_reason": planned.plan.reason,
        "modeled_notional_usdt": planned.plan.modeled_notional_usdt,
        "order_notional_usdt": str(planned.intent.notional_usdt),
        "order_volume_contracts": str(planned.intent.volume_contracts),
    }
    quote, _depth = await witness.quote_exact_intent(
        signal, planned.intent, max_slippage_bps=caps.max_slippage_bps,
    )
    context = build_portfolio_post_context(
        signal=signal, snapshot=frame.snapshot, quote=quote, intent=planned.intent,
    )
    graph = assemble_concrete_v40_signal_graph(
        source_pool=deps.source_pool, ledger_pool=deps.ledger_pool,
        writer_pool=deps.writer_pool, client=deps.client, probe=deps.probe,
        public_get=deps.public_get,
        account_scope_sha256=account_scope,
        signal=signal, context=context,
        entry_risk_witness=witness, depth_witness=witness,
        current_stop_preflight=CURRENT_STOP_PREFLIGHT,
        caps=caps, parity_report=parity_report,
        holder_id="v40-four-slot-portfolio-render",
        now_ms=lambda: int(_now_ms()),
    )
    report = await run_v40_portfolio_supervisor(
        graph.supervisor, permit=None, max_cycles=1,
    )
    mapped = _map_report(report)
    if not mapped.status.startswith(_SUPERVISOR_PREFIX):
        return replace(mapped, **decision)
    status = mapped.status
    if (
        report.status == "V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
        and report.signal_id != signal.signal_id
    ):
        # The supervisor's existing pinned-first-unheld gate selected another
        # Stage2 from its own fresh tape. Report it; never bypass it.
        status = (
            "V40_PORTFOLIO_WORKER_ENTRY_GATE_PINNED_TO_REJECTED_CANDIDATE"
            if report.signal_id in rejected_signal_ids
            else "V40_PORTFOLIO_WORKER_SUPERVISOR_CANDIDATE_MISMATCH_HALT"
        )
    return replace(
        mapped, status=status, supervisor_signal_id=report.signal_id, **decision,
    )


async def _build_witness(
    env: Mapping[str, str], *, source_pool: Any, ledger_pool: Any, client: Any,
    probe: Any, public_get: Any,
) -> Any:
    """Construct the real signed 1..3-owned cross-candidate witness (gated)."""
    from datetime import datetime, timezone

    from app.t100_live_four_slot_ledger_reader import PostgresFourSlotLedgerReader
    from app.t100_live_four_slot_mexc_readonly import (
        FourSlotMexcCompleteness,
        FourSlotMexcReadVenue,
    )
    from app.t100_live_four_slot_snapshot_coordinator import (
        FourSlotSnapshotCoordinator,
    )
    from app.t100_v40_canary_daily_loss import (
        V40HistoryGetOnly,
        observe_daily_loss,
    )
    from app.t100_v40_canary_key_permissions import (
        read_v40_key_permissions_signed_get,
    )
    from app.t100_v40_owned_cross_candidate_witness import (
        V40OwnedCrossCandidateWitness,
    )
    from app.t100_v40_unreleased_same_signer_risk_reader import (
        V40SameSignerCurrentRiskReader,
    )

    ledger = PostgresFourSlotLedgerReader(ledger_pool)
    venue = FourSlotMexcReadVenue(probe)
    completeness = FourSlotMexcCompleteness(probe, venue)
    snapshots = FourSlotSnapshotCoordinator(
        ledger=ledger, venue=venue, completeness=completeness,
    )
    same_signer = V40SameSignerCurrentRiskReader(
        ledger=ledger, private=probe, public=public_get,
        clock_ms=lambda: int(_now_ms()),
    )

    async def _permissions():
        return await read_v40_key_permissions_signed_get(
            key=env["MEXC_API_KEY"], secret=env["MEXC_API_SECRET"],
            client=public_get,
        )

    async def _daily_loss():
        reader = V40HistoryGetOnly(
            public_get, api_key=env["MEXC_API_KEY"],
            api_secret=env["MEXC_API_SECRET"],
        )
        return await observe_daily_loss(reader, now=datetime.now(timezone.utc))

    return V40OwnedCrossCandidateWitness(
        ledger=ledger, snapshots=snapshots, venue=venue,
        private=probe, public=public_get,
        same_signer_risk=same_signer,
        read_key_permissions=_permissions,
        read_daily_loss=_daily_loss,
        clock_ms=lambda: int(_now_ms()),
    )


def _map_report(report: Any) -> V40PortfolioWorkerStatus:
    """Map one supervisor report; worker-native statuses pass unchanged."""
    from app.t100_v40_live_portfolio_supervisor import V40PortfolioSupervisorReport

    if type(report) is V40PortfolioWorkerStatus:
        return report
    if (
        type(report) is not V40PortfolioSupervisorReport
        or type(report.status) is not str
    ):
        return _redact(
            "V40_PORTFOLIO_WORKER_RESULT_UNVERIFIED_NO_RETRY",
            release_config_verified=True,
            order_post_may_have_occurred=True,
        )
    return _redact(
        _SUPERVISOR_PREFIX + report.status,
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
    auto-retried. Rejected candidates advance and are never re-selected.
    """
    if max_cycles is not None and (type(max_cycles) is not int or max_cycles < 1):
        return 2
    count = 0
    rejected_signal_ids: set[int] = set()
    while True:
        try:
            report = await cycle(
                env, rejected_signal_ids=frozenset(rejected_signal_ids),
            )
        except Exception as error:  # noqa: BLE001 - redacted halt
            report = _redact(
                "V40_PORTFOLIO_WORKER_UNEXPECTED_HALT",
                order_post_may_have_occurred=True,
                precheck_failure_code=_safe_code(error),
            )
        if type(report) is not V40PortfolioWorkerStatus:
            report = _redact("V40_PORTFOLIO_WORKER_UNTRUSTED_CYCLE_RESULT_HALT")
        print(json.dumps(asdict(report), sort_keys=True), flush=True)
        # Advance past a frozen strategy rejection so a later genuine Stage2
        # remains eligible within the same process.
        if (
            report.status in _REJECTION_STATUSES
            and type(report.signal_id) is int and report.signal_id > 0
        ):
            rejected_signal_ids.add(report.signal_id)
        ordinary = (
            report.status in _REPEAT_STATUSES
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
