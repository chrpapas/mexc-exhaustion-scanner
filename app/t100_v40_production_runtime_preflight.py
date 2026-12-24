"""Read-only production runtime preflight for the integrated V40 application.

Checks the actual separated PostgreSQL logins/effective privileges, dedicated
UID binding, current API-key scopes, fresh guardian state, legacy recovery and
concrete application composition. Optional private-WebSocket connectivity is a
bounded observation only. Every SQL session is READ ONLY and the exchange
wrapper has no usable POST method. No lease, journal, migration or order write.

A passing result means "ready for independent release review", never live
authorization. Native-stop/exchange behaviour and the release artifact's
attestations still require genuine independent evidence.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from dataclasses import asdict, dataclass
from typing import Any, Mapping

from app.t100_live_authorization import owner_authorized_full_live
from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_live_v40_stage2_source import RESTRICTED_V40_SIGNAL_READER_ROLE
from app.t100_v40_account_uid_binding import read_v40_account_uid_binding
from app.t100_v40_canary_key_permissions import read_v40_key_permissions_signed_get
from app.t100_v40_guardian_post_gate import PostgresV40GuardianPostGate
from app.t100_v40_legacy_recovery_guard import V40LegacyRecoveryGuard
from app.t100_v40_production_permit_provider import review_release_artifact
from app.t100_v40_render_four_slot_portfolio_worker import (
    LEDGER_DSN, SOURCE_DSN, WRITER_DSN, _caps_from_env, validate_portfolio_config,
)


@dataclass(frozen=True)
class V40ProductionPreflightReport:
    status: str = "V40_PRODUCTION_PREFLIGHT_BLOCKED"
    configuration_validated: bool = False
    source_role_verified: bool = False
    ledger_role_verified: bool = False
    writer_role_verified: bool = False
    writer_privileges_verified: bool = False
    account_uid_binding_verified: bool = False
    api_key_permissions_verified: bool = False
    guardian_ready: bool = False
    guardian_gate_status: str = "NOT_OBSERVED"
    legacy_recovery_verified: bool = False
    retirement_consistency_verified_by_runtime_reader: bool = False
    retirement_consistency_status: str = "NOT_OBSERVED"
    retirement_consistency_is_independent_guardian_evidence: bool = False
    integrated_application_wired: bool = False
    websocket_checked: bool = False
    websocket_verified: bool = False
    release_artifact_schema_verified: bool = False
    management_recovery_evidence_verified: bool = False
    native_stop_exchange_behavior_verified_by_this_tool: bool = False
    blockers: tuple[str, ...] = ()
    legacy_diagnostics: tuple[str, ...] = ()
    artifact_failures: tuple[str, ...] = ()
    recovery_artifact_failures: tuple[str, ...] = ()
    # Advisory facts only: runtime readiness is not a permit or certification.
    runtime_readiness_status: str = "NOT_VERIFIED"
    runtime_readiness_failures: tuple[str, ...] = ()
    entry_artifact_review_status: str = "NOT_REVIEWED"
    emergency_recovery_attestation_status: str = "NOT_ASSESSED"
    owner_authorized_full_live: bool = False
    full_production_certified_by_this_tool: bool = False
    live_authorization: bool = False
    mexc_posts: int = 0
    database_writes: int = 0


class _GetOnlyClient:
    def __init__(self, delegate: Any) -> None:
        self.delegate = delegate

    async def _private_get(self, path: str, params: Any = None) -> Any:
        return await self.delegate._private_get(path, params)

    async def _public_get(self, path: str, params: Any = None) -> Any:
        return await self.delegate._public_get(path, params)

    async def _private_post(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("V40_PREFLIGHT_POST_FORBIDDEN")

    async def close(self) -> None:
        await self.delegate.close()


async def _role(pool: Any, expected: str, *, writer: bool = False) -> tuple[bool, bool]:
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                identity = (
                    await conn.fetchval("SELECT current_user") == expected
                    and await conn.fetchval("SELECT current_database()") == EXPECTED_DATABASE
                    and await conn.fetchval("SELECT current_setting('transaction_read_only')") == "on"
                    and await conn.fetchval("SELECT current_setting('transaction_isolation')")
                    == "repeatable read"
                )
                if not identity:
                    return False, False
                if not writer:
                    source_ok = await conn.fetchval(
                        "SELECT has_column_privilege(current_user,'public.t100_p2_signals','id','SELECT') "
                        "AND has_column_privilege(current_user,'public.t100_p2_signals','symbol','SELECT') "
                        "AND has_column_privilege(current_user,'public.candles','amount','SELECT') "
                        "AND NOT has_table_privilege(current_user,'public.candles','INSERT') "
                        "AND (to_regclass('public.t100_v40_execution_epochs') IS NULL "
                        "OR has_table_privilege(current_user,"
                        "'public.t100_v40_execution_epochs','SELECT'))"
                    ) if expected == RESTRICTED_V40_SIGNAL_READER_ROLE else True
                    return source_ok is True, True
                checks = await conn.fetchrow("""
                    SELECT
                      has_table_privilege(current_user,
                        'public.t100_v40_logical_positions','SELECT') AS logical_select,
                      has_table_privilege(current_user,
                        'public.t100_v40_logical_positions','INSERT') AS logical_insert,
                      has_column_privilege(current_user,
                        'public.t100_v40_logical_positions','state','UPDATE') AS logical_update,
                      has_table_privilege(current_user,
                        'public.t100_v40_child_orders','SELECT') AS child_select,
                      has_table_privilege(current_user,
                        'public.t100_v40_child_orders','INSERT') AS child_insert,
                      has_column_privilege(current_user,
                        'public.t100_v40_child_orders','state','UPDATE') AS child_update,
                      has_table_privilege(current_user,
                        'public.t100_live_executor_leases','SELECT') AS lease_select,
                      has_table_privilege(current_user,
                        'public.t100_live_executor_leases','INSERT') AS lease_insert,
                      has_column_privilege(current_user,
                        'public.t100_live_executor_leases','fencing_token','UPDATE')
                        AS lease_update,
                      has_table_privilege(current_user,
                        'public.t100_v40_candidate_decisions','INSERT') AS decisions_insert,
                      has_table_privilege(current_user,
                        'public.t100_v40_native_stop_fills','INSERT') AS native_insert
                """)
                privileges = checks is not None and all(checks[key] is True for key in checks.keys())
                return True, privileges
    except Exception:
        return False, False


async def _open_logical_count(pool: Any) -> int:
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                value = await conn.fetchval(
                    "SELECT count(*)::int FROM public.t100_v40_logical_positions "
                    "WHERE state<>'CLOSED'"
                )
                return value if type(value) is int and 0 <= value <= 4 else 0
    except Exception:
        return 0


async def _retirement_diagnostic(pool: Any) -> tuple[bool, str]:
    """Read-only archive verification with the existing runtime-role reader.

    This is intentionally NOT independent guardian evidence or a substitute
    for native close accounting. It never changes readiness or the latch.
    """
    from app.t100_v40_legacy_retirement import read_eul789_retirement_consistency
    try:
        result = await read_eul789_retirement_consistency(pool)
        verified = all((
            result.get("verified") is True,
            result.get("claim_and_guardian_archives_intact") is True,
            result.get("epoch_current") is True,
            result.get("database_writes") == 0,
            result.get("mexc_posts") == 0,
            result.get("entry_allowed") is False,
            result.get("live_authorization") is False,
        ))
    except Exception:
        verified = False
    return (
        verified,
        "V40_RETIREMENT_RUNTIME_READBACK_VERIFIED_NONAUTHORIZING"
        if verified else "V40_RETIREMENT_RUNTIME_READBACK_UNVERIFIED",
    )


def _readiness_fields(
    *, runtime_failures: tuple[str, ...], artifact: Any,
    websocket_checked: bool, owner_authorized: bool = False,
) -> dict[str, Any]:
    """Separate observed prerequisites from release evidence without issuing permits."""
    failures = tuple(dict.fromkeys(runtime_failures + (
        () if websocket_checked else ("private_websocket_not_checked",)
    )))
    return {
        "runtime_readiness_status": (
            "RUNTIME_CHECKS_PASSED_NONAUTHORIZING" if not failures
            else "RUNTIME_CHECKS_INCOMPLETE"
        ),
        "runtime_readiness_failures": failures,
        "entry_artifact_review_status": (
            "OWNER_AUTHORIZED_FULL_LIVE_NO_PRERELEASE_ARTIFACT_REQUIRED"
            if owner_authorized else artifact.status
        ),
        "emergency_recovery_attestation_status": (
            "OWNER_AUTHORIZED_FULL_LIVE_RUNTIME_CHECKS_ONLY"
            if owner_authorized else
            "NOT_ASSESSED" if artifact.status == "V40_RELEASE_ARTIFACT_INVALID"
            else "REQUIRED_MISSING"
            if "emergency_exit_and_orphan_position_recovery_verified" in artifact.failures
            else "ATTESTATION_PRESENT_NOT_INDEPENDENTLY_VERIFIED"
        ),
    }


async def run_production_preflight(
    env: Mapping[str, str], *, check_websocket: bool = False,
) -> V40ProductionPreflightReport:
    owner_mode = owner_authorized_full_live(env)
    configured = validate_portfolio_config(env)
    if owner_mode:
        from app.t100_v40_production_permit_provider import V40ReleaseArtifactReview
        artifact = V40ReleaseArtifactReview(
            "V40_OWNER_AUTHORIZED_FULL_LIVE_NO_PRERELEASE_ARTIFACT_REQUIRED",
            verified=False, failures=(),
        )
        recovery_artifact = artifact
        blockers = []
    else:
        artifact = review_release_artifact(env)
        recovery_artifact = review_release_artifact(
            env, allow_expired_for_management=True,
        )
        blockers = list(artifact.failures)
    if not configured.release_config_verified:
        blockers.append(configured.status)
        return V40ProductionPreflightReport(
            blockers=tuple(dict.fromkeys(blockers)),
            artifact_failures=artifact.failures,
            management_recovery_evidence_verified=recovery_artifact.verified,
            recovery_artifact_failures=recovery_artifact.failures,
            owner_authorized_full_live=owner_mode,
            **_readiness_fields(
                runtime_failures=(configured.status,), artifact=artifact,
                websocket_checked=False, owner_authorized=owner_mode,
            ),
        )
    import asyncpg
    import httpx
    from app.mexc_trade import MexcTradeClient
    from app.t100_v40_portfolio_application import V40PortfolioApplication
    from app.t100_v40_position_events import V40PositionEventChannel
    from app.t100_v40_production_permit_provider import V40ProductionPermitProvider

    pools = {}
    client = public = None
    source_ok = ledger_ok = writer_ok = writer_privileges = False
    uid_ok = key_ok = guardian_ok = legacy_ok = wired = ws_ok = False
    legacy_diagnostics = ()
    guardian_gate_status = "NOT_OBSERVED"
    retirement_verified = False
    retirement_status = "NOT_OBSERVED"
    try:
        for name, dsn in (
            ("source", env[SOURCE_DSN]), ("ledger", env[LEDGER_DSN]),
            ("writer", env[WRITER_DSN]),
        ):
            pools[name] = await asyncpg.create_pool(
                dsn=dsn, ssl="require", min_size=1, max_size=1,
                timeout=10, command_timeout=12,
                server_settings={"default_transaction_read_only": "on"},
            )
        raw_client = MexcTradeClient(
            "https://api.mexc.com", api_key=env["MEXC_API_KEY"],
            api_secret=env["MEXC_API_SECRET"],
        )
        client = _GetOnlyClient(raw_client)
        public = httpx.AsyncClient(
            base_url="https://api.mexc.com", trust_env=False,
            follow_redirects=False, timeout=httpx.Timeout(10.0),
        )
        source_ok, _ = await _role(pools["source"], RESTRICTED_V40_SIGNAL_READER_ROLE)
        ledger_ok, _ = await _role(pools["ledger"], TARGET_ROLE)
        writer_ok, writer_privileges = await _role(pools["writer"], TARGET_ROLE, writer=True)
        try:
            binding = await read_v40_account_uid_binding(
                key=env["MEXC_API_KEY"], secret=env["MEXC_API_SECRET"],
                pinned_uid_sha256=env["T100_V40_ACCOUNT_UID_SHA256"], client=public,
            )
            uid_ok = binding.account_uid_bound is True
        except Exception:
            pass
        try:
            permissions = await read_v40_key_permissions_signed_get(
                key=env["MEXC_API_KEY"], secret=env["MEXC_API_SECRET"], client=public,
            )
            key_ok = all((
                permissions.api_key_identity_verified is True,
                permissions.api_key_active_verified is True,
                permissions.futures_account_read_scope_verified is True,
                permissions.futures_order_read_scope_verified is True,
                permissions.futures_order_write_scope_verified is True,
            ))
        except Exception:
            pass
        from app.t100_v40_guardian_recovery_016 import APPROVAL_KEY, reviewed_scope_for_env
        guardian = await PostgresV40GuardianPostGate(
            pools["ledger"], **({"reviewed_scope": reviewed_scope_for_env(env)}
                                if env.get(APPROVAL_KEY) == "true" else {}),
        ).verify()
        guardian_gate_status = guardian.status
        retirement_verified, retirement_status = await _retirement_diagnostic(
            pools["ledger"],
        )
        guardian_ok = all((
            guardian.state_verified is True, guardian.outbox_verified is True,
            guardian.guardian_fresh is True, guardian.critical_latch_absent is True,
        ))
        open_count = await _open_logical_count(pools["writer"])
        legacy = await V40LegacyRecoveryGuard(
            pool=pools["writer"], client=client,
        ).inspect(integrated_open_positions=open_count)
        legacy_ok = legacy.verified is True
        legacy_diagnostics = (legacy.status, legacy.operator_action) + (
            (legacy.legacy_retirement_failure_predicate,)
            if legacy.legacy_retirement_failure_predicate else ()
        )
        events = V40PositionEventChannel(
            api_key=env["MEXC_API_KEY"], api_secret=env["MEXC_API_SECRET"],
            window_seconds=5.0,
        )
        provider = V40ProductionPermitProvider(
            env, runtime_pool=pools["writer"], public_get=public,
        )
        app = V40PortfolioApplication(
            env=dict(env), source_pool=pools["source"], runtime_pool=pools["writer"],
            client=client, public_get=public, caps=_caps_from_env(env),
            permit_provider=provider, position_events=events,
        )
        wired = all((
            app.source.restricted_source_reader is True,
            app.executor.pool is pools["writer"], app.source_pool is pools["source"],
            app.position_events is events, app.legacy_recovery.pool is pools["writer"],
            app.permit_provider is provider,
        ))
        if check_websocket:
            await events.run(max_windows=1)
            ws_ok = events.healthy is True and events.disconnects == 0
    except Exception:
        # Individual false fields below retain the actionable failed domain;
        # no raw DSN, signed URL, account ID or exchange body is emitted.
        pass
    finally:
        for resource in (public, client, *pools.values()):
            if resource is not None:
                try:
                    close = resource.aclose if resource is public else resource.close
                    await close()
                except Exception:
                    pass
    checks = (
        (source_ok, "source_role_or_readonly_isolation"),
        (ledger_ok, "ledger_role_or_readonly_isolation"),
        (writer_ok, "writer_role_login"),
        (writer_privileges, "writer_effective_privileges"),
        (uid_ok, "dedicated_account_uid_binding"),
        (key_ok, "current_api_key_trade_scope"),
        (guardian_ok, "fresh_guardian_or_outbox"),
        (legacy_ok, "legacy_review_or_submitting_recovery"),
        (wired, "integrated_application_composition"),
    )
    runtime_failures = tuple(name for ok, name in checks if not ok)
    if check_websocket and not ws_ok:
        runtime_failures += ("private_websocket_connectivity",)
    blockers.extend(runtime_failures)
    ready = not blockers
    return V40ProductionPreflightReport(
        status=(
            "V40_PRODUCTION_PREFLIGHT_READY_OWNER_AUTHORIZED_LIVE"
            if ready and owner_mode else
            "V40_PRODUCTION_PREFLIGHT_READY_FOR_INDEPENDENT_RELEASE_REVIEW"
            if ready else "V40_PRODUCTION_PREFLIGHT_BLOCKED"
        ),
        configuration_validated=True,
        source_role_verified=source_ok, ledger_role_verified=ledger_ok,
        writer_role_verified=writer_ok, writer_privileges_verified=writer_privileges,
        account_uid_binding_verified=uid_ok, api_key_permissions_verified=key_ok,
        guardian_ready=guardian_ok, legacy_recovery_verified=legacy_ok,
        guardian_gate_status=guardian_gate_status,
        retirement_consistency_verified_by_runtime_reader=retirement_verified,
        retirement_consistency_status=retirement_status,
        integrated_application_wired=wired,
        websocket_checked=check_websocket, websocket_verified=ws_ok,
        release_artifact_schema_verified=artifact.verified,
        management_recovery_evidence_verified=recovery_artifact.verified,
        blockers=tuple(dict.fromkeys(blockers)),
        legacy_diagnostics=legacy_diagnostics,
        artifact_failures=artifact.failures,
        recovery_artifact_failures=recovery_artifact.failures,
        owner_authorized_full_live=owner_mode,
        **_readiness_fields(
            runtime_failures=runtime_failures, artifact=artifact,
            websocket_checked=check_websocket, owner_authorized=owner_mode,
        ),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", required=True)
    parser.add_argument("--websocket", action="store_true")
    args = parser.parse_args()
    try:
        report = asyncio.run(run_production_preflight(
            dict(os.environ), check_websocket=args.websocket,
        ))
    except Exception:
        report = V40ProductionPreflightReport(
            blockers=("unexpected_preflight_failure",),
        )
    print(json.dumps(asdict(report), sort_keys=True), flush=True)
    return 0 if (
        report.status.endswith("READY_FOR_INDEPENDENT_RELEASE_REVIEW")
        or report.status.endswith("READY_OWNER_AUTHORIZED_LIVE")
    ) else 2


if __name__ == "__main__":
    raise SystemExit(main())
