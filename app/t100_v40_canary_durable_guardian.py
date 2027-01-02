"""Independent V40 guardian, signed GET-only plus durable Discord incidents.

A dedicated Render worker for the V40 subaccount, never the old T100/225
paper shadow or BOXWAVE. It starts BEFORE the canary and observes even with
zero managed checkpoints. Any unexpected position/order, account drift,
failed MEXC GET, lost incident writer, or Discord failure is nonauthorizing.

The existing migration 035 outbox stores sticky critical events and redelivers
after restart, while a distinct minimal writer role cannot update trading
journals. This never opens/closes positions, changes a stop, or clears a
guardian latch. Position-specific native SL and trailing management remain a
separate postfill feature. A healthy standby alone cannot certify them.

Scope namespace is fixed and nonsecret; unlike the retired account enrollment
flow, no API key fingerprint is requested or stored by this worker.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict,dataclass
import hashlib
import json
import os
import random
import re
import sys
import time
from typing import Any,Awaitable,Callable,Mapping
from urllib.parse import urlsplit

from app.t100_live_guardian_durable_worker import (
    default_alert_connection,verify_alert_writer_role,
)
from app.t100_live_guardian_incident_outbox import (
    GuardianIncidentHalted,GuardianIncidentOutbox,PendingGuardianIncident,
)
from app.t100_live_ops_notifier import OpsNotice,T100LiveOpsNotifier
from app.t100_v40_canary_account_guardian import (
    V40CanaryGuardianHeartbeat,V40CanaryGuardianHalted,
    observe_v40_account_once,verify_guardian_environment,
)
from app.t100_v40_guardian_get_failure_codes import (
    SAFE_GUARDIAN_MODE_HALTS, SAFE_GUARDIAN_INVENTORY_DIAGNOSTIC_HALTS,
)

from app.t100_v40_guardian_operational_recovery import (
    is_transient_exchange_connectivity, operational_recovery_status,
)
from app.t100_v40_guardian_current_health import (
    CURRENT_STATES, RECHECK, CurrentHealthConfirmation,
    independent_evidence_verified,
)

SCOPE=hashlib.sha256(b"T100_V40_DEDICATED_FIRST_CANARY_GUARDIAN").hexdigest()


@dataclass(frozen=True)
class V40DurableGuardianStatus:
    status: str
    # Bounded fixed observer code only; never log an HTTP/SQL exception.
    observer_detail: str="NOT_OBSERVED"
    critical_latched: bool=True
    incident_pending: int=0
    discord_delivered: int=0
    account_flat_two_get: bool=False
    owned_cross_native_sl_observed: bool=False
    logical_lifecycle_observed: bool=False
    owned_cross_positions_count: int=0
    guardian_outbox_committed: bool=False
    independently_verified_by_trader: bool=False
    native_stop_lifecycle_verified: bool=False
    full_autonomous_mode: bool=False
    entry_allowed: bool=False
    live_authorization: bool=False
    mexc_posts: int=0
    trading_database_writes: int=0
    legacy_retirement_archive_verified: bool=False
    legacy_retirement_failure_predicate: str=""
    operational_recovery_status: str="NOT_ASSESSED"
    # The critical bit is retained as immutable incident history.
    persistent_latch_enforced: bool=True
    historical_critical_recorded: bool=False
    current_health_verified: bool=False


class V40DurableGuardianHalted(RuntimeError):
    pass


# Hardcoded diagnostic vocabulary. Never print exception text from asyncpg,
# httpx, MEXC, Discord or a user-controlled connection string.
_SAFE_STARTUP_REASONS=frozenset({
    "V40_GUARDIAN_READONLY_ACCOUNT_SCOPE_REQUIRED",
    "V40_GUARDIAN_READONLY_CREDENTIALS_MISSING",
    "V40_GUARDIAN_MUST_HAVE_SEPARATE_GET_KEY",
    "V40_DURABLE_ALERTS_NOT_ENABLED",
    "V40_DURABLE_ACCOUNT_OR_DB_CONFIG_INVALID",
    "V40_DURABLE_WRITER_ROLE_NOT_SEPARATE",
    "V40_CROSS_OWNED_GUARDIAN_DISTINCT_READONLY_LEDGER_REQUIRED",
    "V40_DURABLE_DISCORD_WEBHOOK_INVALID",
    "V40_DURABLE_CYCLE_LIMIT_INVALID",
    "V40_DURABLE_DATABASE_CONNECT_FAILED_SAFE_HALT",
    "V40_DURABLE_SHARED_RUNTIME_DB_FORBIDDEN",
    "V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT",
    "V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT",
    "V40_GUARDIAN_DB_AUTHENTICATION_HALT",
    "V40_GUARDIAN_DB_ROLE_OR_PERMISSION_HALT",
    "V40_GUARDIAN_DB_RETRY_CONFIG_INVALID",
    "V40_DURABLE_INCIDENT_WRITER_ROLE_FAILED_SAFE_HALT",
    "V40_DURABLE_INCIDENT_SINGLETON_FAILED_SAFE_HALT",
    "V40_DURABLE_NOTIFIER_CONSTRUCT_FAILED_SAFE_HALT",
    "V40_DURABLE_INCIDENT_PERSIST_OR_DISCORD_FAILED_SAFE_HALT",
    "V40_DURABLE_GUARDIAN_UNEXPECTED_EXIT",
    "V40_SHARED_GUARDIAN_NOT_RESTRICTED_EXECUTOR_ROLE",
    "V40_SHARED_GUARDIAN_INCIDENT_GRANTS_NOT_APPLIED",
    "V40_SHARED_GUARDIAN_DATABASE_PERMISSION_AUDIT_FAILED",
    "V40_SHARED_GUARDIAN_DATABASE_CONNECT_FAILED",
    "V40_SHARED_GUARDIAN_TLS_MODE_INVALID",
    "V40_SHARED_GUARDIAN_CONNECTION_STRING_MISSING",
    "V40_SHARED_GUARDIAN_INCIDENT_GRANTS_NOT_APPLIED",
    "V40_SHARED_GUARDIAN_DATABASE_PERMISSION_AUDIT_FAILED",
    "V40_SHARED_GUARDIAN_MIGRATION_035_MISSING",
    "V40_AUDITED_ROLLOVER_REVIEWED_STATE_INVALID",
    "V40_AUDITED_ROLLOVER_LEGACY_NOT_RECOVERED",
    "V40_AUDITED_ROLLOVER_UNREVIEWED_ALERTS",
    "V40_AUDITED_ROLLOVER_FRESH_FLAT_UNVERIFIED",
    "V40_AUDITED_ROLLOVER_NEW_SCOPE_NOT_CLEAN",
    "V40_AUDITED_ROLLOVER_DATABASE_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_003_PREDECESSOR_STATE_NOT_RECOVERED",
    "V40_RECOVERY_003_PREDECESSOR_ALERT_NOT_REVIEWED",
    "V40_RECOVERY_003_FRESH_FLAT_UNVERIFIED",
    "V40_RECOVERY_003_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_003_DATABASE_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_004_DB_CONNECTION_INVALID",
    "V40_RECOVERY_004_EXISTING_SCOPE_STATE_INVALID",
    "V40_RECOVERY_004_PREDECESSOR_STATE_NOT_REVIEWED",
    "V40_RECOVERY_004_PREDECESSOR_INCIDENT_MISMATCH",
    "V40_RECOVERY_004_FRESH_ACCOUNT_GET_OR_LEDGER_UNVERIFIED",
    "V40_RECOVERY_004_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_004_DATABASE_OR_OBSERVER_UNAVAILABLE",
    "V40_RECOVERY_005_EXPLICIT_OPERATOR_REVIEW_REQUIRED",
    "V40_RECOVERY_005_EXISTING_SCOPE_STATE_INVALID",
    "V40_RECOVERY_005_PREDECESSOR_NOT_HEALTHY_OR_STICKY",
    "V40_RECOVERY_005_INCIDENT_HISTORY_OR_DELIVERY_MISMATCH",
    "V40_RECOVERY_005_FRESH_SIGNED_GET_UNAVAILABLE",
    "V40_RECOVERY_005_FRESH_FLAT_HEDGE_LEDGER_UNVERIFIED",
    "V40_RECOVERY_005_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_005_DB_OR_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_006_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_006_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_006_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_006_CRITICAL_HISTORY_OR_DISCORD_NOT_EXACT",
    "V40_RECOVERY_006_SIGNED_GET_FAILED",
    "V40_RECOVERY_006_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_006_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_006_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_006_OUTBOX_SHAPE_INVALID",
    "V40_RECOVERY_006_005_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_006_OLDER_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_006_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_006_005_HTTP_5XX_TIME_WINDOW_MISMATCH",
    "V40_RECOVERY_006_OTHER_EPOCH_NOV19_CRITICAL_PRESENT",
    "V40_RECOVERY_006_OLD_INCIDENT_TIME_WINDOWS_MISMATCH",
    "V40_RECOVERY_007_005_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_007_005_HTTP_5XX_TIME_WINDOW_MISMATCH",
    "V40_RECOVERY_007_006_TIMEOUT_INCIDENT_MISMATCH",
    "V40_RECOVERY_007_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_007_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_007_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_007_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_007_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_007_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_007_OLDER_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_007_OLD_INCIDENT_TIME_WINDOWS_MISMATCH",
    "V40_RECOVERY_007_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_007_OTHER_EPOCH_NOV19_CRITICAL_PRESENT",
    "V40_RECOVERY_007_OUTBOX_SHAPE_INVALID",
    "V40_RECOVERY_007_SIGNED_GET_FAILED",
    "V40_RECOVERY_008_005_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_009_005_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_010_005_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_008_005_HTTP_5XX_TIME_WINDOW_MISMATCH",
    "V40_RECOVERY_009_005_HTTP_5XX_TIME_WINDOW_MISMATCH",
    "V40_RECOVERY_010_005_HTTP_5XX_TIME_WINDOW_MISMATCH",
    "V40_RECOVERY_008_006_TIMEOUT_INCIDENT_MISMATCH",
    "V40_RECOVERY_009_006_TIMEOUT_INCIDENT_MISMATCH",
    "V40_RECOVERY_010_006_TIMEOUT_INCIDENT_MISMATCH",
    "V40_RECOVERY_008_007_STOPS_5XX_INCIDENT_MISMATCH",
    "V40_RECOVERY_009_007_STOPS_5XX_INCIDENT_MISMATCH",
    "V40_RECOVERY_010_007_STOPS_5XX_INCIDENT_MISMATCH",
    "V40_RECOVERY_008_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_009_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_010_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_008_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_009_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_010_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_008_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_009_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_010_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_008_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_009_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_010_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_008_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_009_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_010_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_008_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_009_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_010_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_008_OLDER_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_009_OLDER_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_010_OLDER_CRITICAL_CLASS_OR_COUNT_MISMATCH",
    "V40_RECOVERY_008_OLD_INCIDENT_TIME_WINDOWS_MISMATCH",
    "V40_RECOVERY_009_OLD_INCIDENT_TIME_WINDOWS_MISMATCH",
    "V40_RECOVERY_010_OLD_INCIDENT_TIME_WINDOWS_MISMATCH",
    "V40_RECOVERY_008_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_009_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_010_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_008_OTHER_EPOCH_NOV19_CRITICAL_PRESENT",
    "V40_RECOVERY_009_OTHER_EPOCH_NOV19_CRITICAL_PRESENT",
    "V40_RECOVERY_010_OTHER_EPOCH_NOV19_CRITICAL_PRESENT",
    "V40_RECOVERY_008_OUTBOX_SHAPE_INVALID",
    "V40_RECOVERY_009_OUTBOX_SHAPE_INVALID",
    "V40_RECOVERY_010_OUTBOX_SHAPE_INVALID",
    "V40_RECOVERY_008_SIGNED_GET_FAILED",
    "V40_RECOVERY_009_SIGNED_GET_FAILED",
    "V40_RECOVERY_010_SIGNED_GET_FAILED",
    "V40_RECOVERY_009_008_TAG756_CRITICAL_WINDOW_MISMATCH",
    "V40_RECOVERY_010_008_TAG756_CRITICAL_WINDOW_MISMATCH",
    "V40_RECOVERY_010_009_HEDGE_TIMEOUT_CRITICAL_WINDOW_MISMATCH",
    "V40_RECOVERY_011_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_011_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_011_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_011_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH",
    "V40_RECOVERY_011_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_011_SIGNED_GET_FAILED",
    "V40_RECOVERY_011_CURRENT_FLAT_RETIREMENT_NOT_VERIFIED",
    "V40_RECOVERY_011_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_011_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_012_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_012_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_012_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_012_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH",
    "V40_RECOVERY_012_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_012_SIGNED_GET_FAILED",
    "V40_RECOVERY_012_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_012_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_012_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_013_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_013_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_013_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_013_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH",
    "V40_RECOVERY_013_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_013_REVIEWED_INCIDENT_ROWS_MISMATCH",
    "V40_RECOVERY_013_SUBSEQUENT_CRITICAL_INCIDENT",
    "V40_RECOVERY_013_SIGNED_GET_FAILED",
    "V40_RECOVERY_013_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_013_ACCOUNT_IDENTITY_NOT_VERIFIED",
    "V40_RECOVERY_013_UNEXPECTED_CURRENT_ACTIVITY",
    "V40_RECOVERY_013_HISTORICAL_REVIEW_INCOMPLETE",
    "V40_RECOVERY_013_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_013_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_014_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_014_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_014_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_014_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH",
    "V40_RECOVERY_014_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_014_REVIEWED_INCIDENT_ROWS_MISMATCH",
    "V40_RECOVERY_014_SUBSEQUENT_CRITICAL_INCIDENT",
    "V40_RECOVERY_014_SIGNED_GET_FAILED",
    "V40_RECOVERY_014_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_014_ACCOUNT_IDENTITY_NOT_VERIFIED",
    "V40_RECOVERY_014_UNEXPECTED_CURRENT_ACTIVITY",
    "V40_RECOVERY_014_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_014_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
    "V40_RECOVERY_015_EXPLICIT_OPERATOR_APPROVAL_MISSING",
    "V40_RECOVERY_015_EXISTING_SCOPE_UNKNOWN",
    "V40_RECOVERY_015_OLD_STATE_OR_STICKY_LATCH_CHANGED",
    "V40_RECOVERY_015_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH",
    "V40_RECOVERY_015_DISCORD_PENDING_INCIDENT",
    "V40_RECOVERY_015_REVIEWED_INCIDENT_ROWS_MISMATCH",
    "V40_RECOVERY_015_SUBSEQUENT_CRITICAL_INCIDENT",
    "V40_RECOVERY_015_SIGNED_GET_FAILED",
    "V40_RECOVERY_015_CURRENT_FLAT_LEDGER_NOT_VERIFIED",
    "V40_RECOVERY_015_ACCOUNT_IDENTITY_NOT_VERIFIED",
    "V40_RECOVERY_015_UNEXPECTED_CURRENT_ACTIVITY",
    "V40_RECOVERY_015_NEW_SCOPE_NOT_CLEAN",
    "V40_RECOVERY_015_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE",
})


_SAFE_OBSERVER_DETAILS=frozenset({
    "V40_GUARDIAN_CURRENT_ACCOUNT_UID_TRANSIENT_READ_HALT",
    "V40_GUARDIAN_CURRENT_HEALTH_EVIDENCE_INCOMPLETE_HALT",
    "V40_GUARDIAN_CURRENT_ACCOUNT_UID_UNVERIFIED_HALT",
    "V40_GUARDIAN_INDEPENDENT_CREDENTIAL_SCOPE_HALT",
    "V40_GUARDIAN_DISTINCT_LEDGER_READER_NOT_PROVISIONED_HALT",
    "V40_GUARDIAN_INDEPENDENT_DB_OR_VENUE_GET_FAILED_HALT",
    "V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT",
    "V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT",
    "V40_GUARDIAN_DB_AUTHENTICATION_HALT",
    "V40_GUARDIAN_DB_ROLE_OR_PERMISSION_HALT",
    "V40_GUARDIAN_DB_RETRY_CONFIG_INVALID",
    "V40_GUARDIAN_SHARED_RUNTIME_DB_FORBIDDEN",
    "V40_GUARDIAN_INDEPENDENT_READER_OR_GET_INVALID_HALT",
    "V40_GUARDIAN_ACCOUNT_HEDGE_MODE_UNVERIFIED_HALT",
    "V40_GUARDIAN_ACCOUNT_LEDGER_OR_GET_UNAVAILABLE_HALT",
    "V40_GUARDIAN_READONLY_COMPONENTS_INIT_FAILED_HALT",
    "V40_GUARDIAN_HEDGE_MODE_SIGNED_GET_FAILED_HALT",
    "V40_GUARDIAN_SNAPSHOT_RUNTIME_EXCEPTION_HALT",
    "V40_GUARDIAN_UNOWNED_OR_UNKNOWN_PENDING_MUTATION_HALT",
    "V40_GUARDIAN_FENCED_PENDING_PROVENANCE_UNVERIFIED_HALT",
    "V40_GUARDIAN_OWNED_CROSS_AUDIT_FAILED_HALT",
    "V40_GUARDIAN_OWNED_CROSS_OR_NATIVE_SL_UNVERIFIED_HALT",
    "V40_GUARDIAN_MULTI_OWNED_AUDIT_RUNTIME_HALT",
    "V40_GUARDIAN_MULTI_OWNED_CROSS_OR_NATIVE_SL_UNVERIFIED_HALT",
    "V40_GUARDIAN_TWO_TO_FOUR_OWNED_CROSS_NATIVE_SL_OBSERVED_NONAUTHORIZING",
    "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING",
    "V40_GUARDIAN_ONE_OWNED_CROSS_SHORT_NATIVE_SL_OBSERVED_NONAUTHORIZING",
    "V40_GUARDIAN_SIGNED_GET_OR_RUNTIME_FAILED_HALT",
    "V40_GUARDIAN_NONFLAT_OR_PENDING_ORDER_UNKNOWN_OWNER_HALT",
    "V40_GUARDIAN_READONLY_SCOPE_OR_KEY_INVALID_HALT",
    "V40_GUARDIAN_ACCOUNT_NETWORK_OR_TIMEOUT_HALT",
    "V40_GUARDIAN_SIGNED_GET_UNAVAILABLE_HALT",
    "V40_GUARDIAN_ACCOUNT_SHAPE_OR_HEDGE_UNVERIFIED_HALT",
    "V40_GUARDIAN_ACCOUNT_BOOKENDS_DRIFT_HALT",
    "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING",
    "V40_GUARDIAN_LOGICAL_REVIEW_HALT",
    "V40_GUARDIAN_LOGICAL_UNKNOWN_CHILD_HALT",
    "V40_GUARDIAN_LOGICAL_CHILD_ORIGIN_HALT",
    "V40_GUARDIAN_LOGICAL_ORPHAN_STOP_HALT",
    "V40_GUARDIAN_LOGICAL_CONSERVATION_HALT",
    "V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT",
    "V40_GUARDIAN_LOGICAL_UNOWNED_EXPOSURE_HALT",
    "V40_GUARDIAN_LOGICAL_ACCOUNTING_HALT",
    "V40_GUARDIAN_LOGICAL_DELAYED_EXIT_PROVENANCE_HALT",
    "V40_GUARDIAN_LOGICAL_LEDGER_OR_VENUE_UNAVAILABLE_HALT",
    "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT",
}) | SAFE_GUARDIAN_MODE_HALTS | SAFE_GUARDIAN_INVENTORY_DIAGNOSTIC_HALTS


def _safe_observer_detail(heartbeat:object)->str:
    code=heartbeat.status if type(heartbeat) is V40CanaryGuardianHeartbeat else None
    if type(code) is str and code in _SAFE_OBSERVER_DETAILS:
        return code
    if (
        type(code) is str
        and code.startswith("V40_GUARDIAN_SNAPSHOT_")
        and code.endswith("_HALT")
    ):
        # Only approved fixed coordinator codes, not exchange/SQL contents.
        from app.t100_v40_guardian_account_and_owned import (
            _SAFE_SNAPSHOT_NONREADY,
        )
        snapshot_code=code[
            len("V40_GUARDIAN_SNAPSHOT_"):-len("_HALT")
        ]
        if snapshot_code in _SAFE_SNAPSHOT_NONREADY:
            return code
    if (
        type(code) is str
        and code.startswith("V40_GUARDIAN_INVENTORY_")
        and code.endswith("_HALT")
    ):
        from app.t100_v40_guardian_account_and_owned import (
            _SAFE_INVENTORY_CERT_FAILURES,
        )
        certificate_code=code[
            len("V40_GUARDIAN_INVENTORY_"):-len("_HALT")
        ]
        if certificate_code in _SAFE_INVENTORY_CERT_FAILURES:
            return code
    if (
        type(code) is str
        and code.startswith("V40_GUARDIAN_INVENTORY_STAGE_")
        and code.endswith("_HALT")
    ):
        from app.t100_v40_guardian_account_and_owned import (
            _SAFE_INVENTORY_PROBE_STAGES,
        )
        stage=code[len("V40_GUARDIAN_INVENTORY_STAGE_"):-len("_HALT")]
        if stage in _SAFE_INVENTORY_PROBE_STAGES:
            return code
    return "V40_GUARDIAN_UNCLASSIFIED_OBSERVER_HALT"


def _safe_retirement_failure(heartbeat:object)->str:
    if type(heartbeat) is not V40CanaryGuardianHeartbeat:
        return ""
    from app.t100_v40_legacy_retirement import RETIREMENT_FAILURE_PREDICATES
    code=heartbeat.legacy_retirement_failure_predicate
    return code if code in RETIREMENT_FAILURE_PREDICATES else ""


def _redacted_startup_status(error:BaseException)->str:
    # Exact equality with a bounded constant list prevents leaking raw
    # database errors, URLs, passwords, API tokens or Discord webhook paths.
    status=str(error)
    return status if status in _SAFE_STARTUP_REASONS else (
        "V40_DURABLE_GUARDIAN_FAILED_SAFE_HALT"
    )


def config(env:Mapping[str,str])->tuple[str,str,str,int]:
    verify_guardian_environment(env)
    if env.get("T100_V40_GUARDIAN_DURABLE_ALERTS_ENABLED")!="true":
        raise V40DurableGuardianHalted("V40_DURABLE_ALERTS_NOT_ENABLED")
    shared=env.get("T100_V40_GUARDIAN_REUSE_V40_RUNTIME_DB")=="true"
    if shared:
        raise V40DurableGuardianHalted(
            "V40_DURABLE_SHARED_RUNTIME_DB_FORBIDDEN"
        )
    dsn=env.get(
        "T100_V40_GUARDIAN_SHARED_DB_DSN" if shared
        else "T100_V40_GUARDIAN_INCIDENT_DB_DSN",""
    )
    ca=(
        "USE_EXISTING_V40_RUNTIME_TLS" if shared
        else env.get("T100_V40_GUARDIAN_INCIDENT_DB_CA_FILE","")
    )
    hook=env.get("T100_V40_GUARDIAN_DISCORD_WEBHOOK_URL","")
    interval=env.get("T100_V40_CANARY_GUARDIAN_INTERVAL_SECONDS","5")
    if (
        type(dsn) is not str or not dsn.startswith(
            ("postgresql://","postgres://")
        )
        or (
            not shared and
            (type(ca) is not str or not ca.startswith("/"))
        )
        or type(hook) is not str
        or interval not in ("3","4","5")
    ):
        raise V40DurableGuardianHalted("V40_DURABLE_ACCOUNT_OR_DB_CONFIG_INVALID")
    if shared:
        # Same exact DSN as the existing V40 trader runtime, NOT the
        # database owner or scanner signal-reader login. Validate actual
        # current_user and grant shape on connection; do not trust this flag.
        if dsn==env.get("T100_V40_SIGNAL_READER_DSN") and dsn:
            raise V40DurableGuardianHalted(
                "V40_DURABLE_WRITER_ROLE_NOT_SEPARATE"
            )
    elif dsn==env.get("T100_V40_SIGNAL_READER_DSN") or dsn==env.get(
        "T100_V40_EXECUTOR_RUNTIME_DSN"
    ):
        raise V40DurableGuardianHalted("V40_DURABLE_WRITER_ROLE_NOT_SEPARATE")
    if (
        not shared and
        env.get("T100_V40_GUARDIAN_CROSS_PROTECTION_REQUIRED")=="true"
    ):
        readonly=env.get("T100_V40_GUARDIAN_LEDGER_READONLY_DSN","")
        reader_ca=env.get("T100_V40_GUARDIAN_LEDGER_CA_FILE","")
        if (
            type(readonly) is not str
            or not readonly.startswith(("postgresql://","postgres://"))
            or readonly in (
                dsn,env.get("T100_V40_SIGNAL_READER_DSN"),
                env.get("T100_V40_EXECUTOR_RUNTIME_DSN"),
            )
            or type(reader_ca) is not str
            or not reader_ca.startswith("/")
        ):
            raise V40DurableGuardianHalted(
                "V40_CROSS_OWNED_GUARDIAN_DISTINCT_READONLY_LEDGER_REQUIRED"
            )
    parsed=urlsplit(hook)
    if (
        parsed.scheme!="https"
        or parsed.hostname not in ("discord.com","discordapp.com")
        or parsed.username or parsed.password or parsed.port
        or parsed.query or parsed.fragment
        or re.fullmatch(
            r"/api/webhooks/[0-9]{10,24}/[A-Za-z0-9_-]{20,256}",
            parsed.path,
        ) is None
    ):
        raise V40DurableGuardianHalted("V40_DURABLE_DISCORD_WEBHOOK_INVALID")
    return dsn,ca,hook,int(interval)


def _status_for_outbox(heartbeat:V40CanaryGuardianHeartbeat)->str:
    # Only the independent proof of a 0-position, fully bookended account
    # with EXACT one fresh leader-fenced SQL-staged entry avoids a false
    # critical incident during the short normal dispatch transition.
    # It does NOT grant another entry or permit clearing a previous latch.
    if (
        type(heartbeat) is V40CanaryGuardianHeartbeat
        and heartbeat.status=="V40_GUARDIAN_FENCED_STAGED_FLAT_NONAUTHORIZING"
        and heartbeat.monitored_account_flat is True
        and heartbeat.inventory_two_signed_get_bookends is True
        and heartbeat.hedge_mode_verified is True
        and heartbeat.ledger_provenance_verified is True
        and heartbeat.fenced_staged_guardian_verified is True
        and heartbeat.incident_alert is False
        and heartbeat.entry_allowed is False
        and heartbeat.live_authorization is False
        and heartbeat.mexc_posts==heartbeat.database_writes==0
    ):
        return "OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING"
    if (
        type(heartbeat) is V40CanaryGuardianHeartbeat
        and heartbeat.status==
            "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING"
        and heartbeat.monitored_account_flat is True
        and heartbeat.inventory_two_signed_get_bookends is True
        and heartbeat.hedge_mode_verified is True
        and heartbeat.incident_alert is False
        and heartbeat.mexc_posts==0
        and heartbeat.database_writes==0
    ):
        return "OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    if (
        type(heartbeat) is V40CanaryGuardianHeartbeat
        and heartbeat.status==
            "V40_GUARDIAN_ONE_OWNED_CROSS_SHORT_NATIVE_SL_OBSERVED_NONAUTHORIZING"
        and heartbeat.single_owned_cross_native_sl_verified is True
        and heartbeat.ledger_provenance_verified is True
        and heartbeat.inventory_two_signed_get_bookends is True
        and heartbeat.hedge_mode_verified is True
        and heartbeat.incident_alert is False
        and heartbeat.mexc_posts==0
        and heartbeat.database_writes==0
    ):
        return "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL"
    if (
        type(heartbeat) is V40CanaryGuardianHeartbeat
        and heartbeat.status==
            "V40_GUARDIAN_TWO_TO_FOUR_OWNED_CROSS_NATIVE_SL_OBSERVED_NONAUTHORIZING"
        and type(heartbeat.owned_cross_positions_count) is int
        and 2 <= heartbeat.owned_cross_positions_count <= 4
        and heartbeat.all_owned_cross_native_market_sl_verified is True
        and heartbeat.single_owned_cross_native_sl_verified is False
        and heartbeat.ledger_provenance_verified is True
        and heartbeat.inventory_two_signed_get_bookends is True
        and heartbeat.hedge_mode_verified is True
        and heartbeat.incident_alert is False
        and heartbeat.mexc_posts==heartbeat.database_writes==0
    ):
        return "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL"
    if (
        type(heartbeat) is V40CanaryGuardianHeartbeat
        and heartbeat.status==
            "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING"
        and heartbeat.ledger_provenance_verified is True
        and heartbeat.inventory_two_signed_get_bookends is True
        and heartbeat.hedge_mode_verified is True
        and heartbeat.incident_alert is False
        and heartbeat.mexc_posts==heartbeat.database_writes==0
    ):
        return "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED"
    if (
        type(heartbeat) is V40CanaryGuardianHeartbeat
        and heartbeat.status==
           "V40_GUARDIAN_NONFLAT_OR_PENDING_ORDER_UNKNOWN_OWNER_HALT"
    ):
        return "OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER"
    return "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"


def _incident_notice(pending: PendingGuardianIncident, *, current_policy: bool) -> OpsNotice:
    """Format the recorded transition, not a claim about future order permission.

    The durable event is ACKed only after Discord acknowledges delivery.
    Legacy scopes retain their exact historical messages and severity.
    """
    code = pending.code
    severity = pending.severity
    if current_policy and code in CURRENT_STATES and code != RECHECK and severity != "critical":
        severity = "success"
        description = (code + " — account and inventory verification succeeded "
                       "after two fresh healthy observations. No persistent latch "
                       "is enforced; normal signal-specific trader checks still apply.")
    elif current_policy and code == RECHECK and severity != "critical":
        severity = "info"
        description = (code + " — first healthy observation recorded; "
                       "awaiting a second independent observation. This is a recovery progress update.")
    elif current_policy and severity == "critical":
        description = (code + " — account or inventory verification failed. "
                       "Fresh verified observations are required before new entries. "
                       "The failure is not by itself proof of a position or account fault.")
    elif current_policy:
        description = (code + " — temporary account verification issue. "
                       "New entries remain paused until fresh healthy observations.")
    else:
        description = (code + (" — durable critical account incident. "
                               "Block entries and inspect MEXC manually."
                               if severity == "critical" else
                               " — durable account guard warning. "
                               "Entries remain blocked until fresh healthy observations."))
    return OpsNotice(key="v40-canary-"+code, title="V40 DEDICATED ACCOUNT GUARDIAN",
                     description=description, severity=severity)


async def run(
    env:Mapping[str,str],
    *,
    connect:Callable[[str,str],Awaitable[Any]]=default_alert_connection,
    observe:Callable[[Mapping[str,str]],Awaitable[V40CanaryGuardianHeartbeat]]|
        None=None,
    notifier_factory:Callable[...,Any]=T100LiveOpsNotifier,
    pause:Callable[[float],Awaitable[Any]]=asyncio.sleep,
    emit:Callable[[str],object]=print,
    max_cycles:int|None=None,
)->V40DurableGuardianStatus:
    dsn,ca,hook,interval=config(env)
    shared=env.get("T100_V40_GUARDIAN_REUSE_V40_RUNTIME_DB")=="true"
    reviewed=env.get("T100_V40_GUARDIAN_AUDITED_ROLLOVER")=="true"
    if reviewed:
        from app.t100_v40_guardian_reviewed_generation import (
            V40GuardianReviewedGenerationHalted,
        )
        from app.t100_v40_guardian_recovery_004 import (
            select_fourth_reviewed_scope,V40GuardianRecovery004Halted,
        )
        from app.t100_v40_guardian_recovery_005 import (
            select_fifth_reviewed_scope,V40GuardianRecovery005Halted,
        )
        from app.t100_v40_guardian_recovery_006 import (
            select_sixth_reviewed_scope,V40GuardianRecovery006Halted,
        )
        from app.t100_v40_guardian_recovery_007 import (
            select_seventh_reviewed_scope,V40GuardianRecovery007Halted,
        )
        from app.t100_v40_guardian_recovery_008 import (
            select_eighth_reviewed_scope,V40GuardianRecovery008Halted,
        )
        from app.t100_v40_guardian_recovery_009 import (
            select_ninth_reviewed_scope,V40GuardianRecovery009Halted,
        )
        from app.t100_v40_guardian_recovery_010 import (
            select_tenth_reviewed_scope,V40GuardianRecovery010Halted,
        )
        from app.t100_v40_guardian_recovery_011 import (
            select_eleventh_reviewed_scope,V40GuardianRecovery011Halted,
        )
        from app.t100_v40_guardian_recovery_012 import (
            select_twelfth_reviewed_scope,V40GuardianRecovery012Halted,
        )
        from app.t100_v40_guardian_recovery_013 import (
            select_thirteenth_reviewed_scope,V40GuardianRecovery013Halted,
            RECOVERY_SCOPE_013,
        )
        from app.t100_v40_guardian_recovery_014 import (
            select_fourteenth_reviewed_scope,V40GuardianRecovery014Halted,
            RECOVERY_SCOPE_014,
        )
        from app.t100_v40_guardian_recovery_015 import (
            select_fifteenth_reviewed_scope,V40GuardianRecovery015Halted,
            RECOVERY_SCOPE_015,
        )
    if shared:
        from app.t100_v40_guardian_shared_db import (
            V40SharedGuardianDatabaseHalted,
            shared_guardian_connection,
            verify_existing_runtime_for_guardian,
        )
    if observe is None:
        if env.get("T100_V40_GUARDIAN_CROSS_PROTECTION_REQUIRED")=="true":
            from app.t100_v40_guardian_account_and_owned import (
                observe_v40_account_and_owned_network,
            )
            observer=observe_v40_account_and_owned_network
        else:
            observer=observe_v40_account_once
    else:
        observer=observe
    if max_cycles is not None and (
        type(max_cycles) is not int or not 1<=max_cycles<=100000
    ):
        raise V40DurableGuardianHalted("V40_DURABLE_CYCLE_LIMIT_INVALID")
    conn=None
    notifier=None
    stage="DATABASE_CONNECT"
    try:
        connector=(
            shared_guardian_connection
            if shared and connect is default_alert_connection
            else connect
        )
        from app.t100_v40_guardian_db_resilience import (
            DB_CONNECTION_LIMIT,DB_TRANSIENT,retry_count,retry_transient_db_call,
        )
        runtime_retries=retry_count(env)
        conn=await retry_transient_db_call(
            lambda:connector(dsn,ca),retries=runtime_retries,pause=pause,
        )
        stage="INCIDENT_WRITER_ROLE"
        if shared:
            await verify_existing_runtime_for_guardian(conn)
        else:
            await verify_alert_writer_role(conn)
        stage="INCIDENT_SINGLETON"
        outbox=GuardianIncidentOutbox(conn,scope_sha256=SCOPE)
        # During Render worker rollout the retiring observer can still
        # hold the same PG advisory lock briefly. Do NOT permit concurrent
        # account observation: only wait for a real singleton handoff.
        # A different singleton error or prolonged contention fails closed.
        for handoff in range(60):
            try:
                await outbox.acquire_singleton()
                break
            except GuardianIncidentHalted as error:
                if (
                    str(error)!="GUARDIAN_INCIDENT_ALREADY_RUNNING"
                    or handoff==59
                ):
                    raise
                await pause(3.0)
        if reviewed:
            # Old scope 004 remains sticky. A NEW 005 is created only
            # on an explicit one-time operator opt-in, exact full incident
            # database audit and two independent fresh signed GET/ledger
            # bookends. All five old state rows and alerts remain immutable.
            # No opt-in -> unchanged 004 behavior and no release.
            stage="AUDITED_ROLLOVER_REVIEW"
            if env.get(
                "T100_V40_GUARDIAN_RECOVERY_015_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_fifteenth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_014_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_fourteenth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_thirteenth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_012_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_twelfth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_011_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_eleventh_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_010_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_tenth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_009_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_ninth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_008_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_eighth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_007_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_seventh_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_006_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_sixth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            elif env.get(
                "T100_V40_GUARDIAN_RECOVERY_005_OPERATOR_APPROVED"
            )=="true":
                reviewed_scope,reviewed_reason=await select_fifth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            else:
                reviewed_scope,reviewed_reason=await select_fourth_reviewed_scope(
                    conn,env=env,observe=observer,pause=pause,
                )
            outbox=GuardianIncidentOutbox(
                conn,scope_sha256=reviewed_scope,
            )
            emit(json.dumps({
                "status":"V40_AUDITED_GUARDIAN_REVIEWED_SCOPE_ACTIVE",
                "reviewed_reason":reviewed_reason,
                "old_latch_untouched":True,
                "entry_allowed":False,
                "live_authorization":False,
                "mexc_posts":0,
            },sort_keys=True))
            if emit is print:
                sys.stdout.flush()
        # Opt-in one-shot SELECT-only forensic report. This does not change
        # the sticky scope, alert delivery, monitoring, or POST gate.
        if (
            reviewed and
            env.get("T100_V40_GUARDIAN_READONLY_ARCHIVE_AUDIT_ENABLED")=="true"
        ):
            try:
                from app.t100_v40_guardian_incident_archive_audit import (
                    audit_guardian_archive_readonly,
                )
                audit=await audit_guardian_archive_readonly(conn)
                emit(json.dumps(audit.safe_json(),sort_keys=True))
            except Exception:
                emit(json.dumps({
                    "status":"V40_GUARDIAN_ARCHIVE_READONLY_AUDIT_UNAVAILABLE",
                    "entry_allowed":False,"live_authorization":False,
                    "mexc_posts":0,"database_writes":0,
                },sort_keys=True))
            if emit is print:
                sys.stdout.flush()
        stage="NOTIFIER_CONSTRUCT"
        notifier=notifier_factory(hook,cooldown_seconds=0)
        stage="INCIDENT_PERSIST_OR_DISCORD"
        cycle=0
        retry_used=0
        uncommitted_nonhealthy=None
        current_policy = reviewed and reviewed_scope == RECOVERY_SCOPE_015
        confirmation = CurrentHealthConfirmation()
        unstable_streak = 0
        if current_policy:
            # Supersede any pre-restart ready marker before new observations.
            await outbox.observe(status=RECHECK, alert=False)
        while max_cycles is None or cycle<max_cycles:
            try:
                if uncommitted_nonhealthy is not None:
                    # Reassert the exact nonhealthy transition before any
                    # new observation. The database trigger suppresses an
                    # identical transition; critical latch is monotonic.
                    failed_code,failed_alert=uncommitted_nonhealthy
                    await outbox.observe(status=failed_code,alert=failed_alert)
                    uncommitted_nonhealthy=None
                try:
                    heartbeat=await asyncio.wait_for(observer(env),timeout=53)
                except Exception:
                    heartbeat=V40CanaryGuardianHeartbeat(
                        "V40_GUARDIAN_SIGNED_GET_OR_RUNTIME_FAILED_HALT"
                    )
                code=_status_for_outbox(heartbeat)
                healthy=code in (
                    "OBSERVER_V40_CANARY_FLAT_DOUBLE_GET",
                    "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL",
                    "OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING",
                    "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED",
                )
                # Scope 013/014/015 require a fresh UID binding throughout
                # monitoring, not only during initialization. Preserve existing
                # unsafe classifications; never report a healthy observation for
                # an unverified account.
                if (
                    reviewed
                    and reviewed_scope in (
                        RECOVERY_SCOPE_013, RECOVERY_SCOPE_014, RECOVERY_SCOPE_015,
                    )
                    and healthy
                    and heartbeat.account_uid_bound is not True
                ):
                    heartbeat = V40CanaryGuardianHeartbeat(
                        "V40_GUARDIAN_CURRENT_ACCOUNT_UID_TRANSIENT_READ_HALT"
                        if heartbeat.account_uid_read_transient is True
                        else "V40_GUARDIAN_CURRENT_ACCOUNT_UID_UNVERIFIED_HALT"
                    )
                    code = _status_for_outbox(heartbeat)
                    healthy = False
                if current_policy and healthy and not independent_evidence_verified(heartbeat):
                    heartbeat = V40CanaryGuardianHeartbeat(
                        "V40_GUARDIAN_CURRENT_HEALTH_EVIDENCE_INCOMPLETE_HALT",
                    )
                    code = _status_for_outbox(heartbeat)
                    healthy = False
                observer_detail = _safe_observer_detail(heartbeat)
                transient_exchange = (
                    not healthy
                    and is_transient_exchange_connectivity(observer_detail)
                )
                # Pure exchange transport/rate-limit failures degrade freshness
                # and block entries, but do not permanently latch the guardian.
                # Every deliberate safety/identity/inventory/ledger failure and
                # every unclassified failure remains a sticky critical incident.
                # A changing snapshot is not proof of unknown ownership or
                # broken protection. Keep the same nonhealthy status and
                # fresh-evidence entry gate, but in current-health mode warn
                # for the first two consecutive unstable observations.
                # Persistent instability escalates; other faults are unchanged.
                unstable = (current_policy and not healthy and observer_detail ==
                            "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT")
                unstable_streak = unstable_streak + 1 if unstable else 0
                critical_failure = ((not healthy) and not transient_exchange
                                    and not (unstable and unstable_streak < 3))
                raw_code = code
                if current_policy:
                    code = confirmation.observe(raw_code, healthy=healthy, now=time.monotonic())
                current_verified = current_policy and code in CURRENT_STATES and code != RECHECK
                # Commit incident state BEFORE Discord and before continuing.
                # Never refresh a healthy timestamp from stale signed GET evidence.
                # Preserve a nonhealthy observation if its commit is uncertain.
                uncommitted_nonhealthy=(code,critical_failure) if not healthy or code == RECHECK else None
                state=await outbox.observe(status=code,alert=critical_failure)
                uncommitted_nonhealthy=None
                delivered=0
                for pending in await outbox.pending(limit=10):
                    await outbox.mark_attempt(pending.seq)
                    try:
                        sent=await asyncio.wait_for(
                            notifier.send(_incident_notice(pending, current_policy=current_policy),
                                          force=True),
                            timeout=8,
                        )
                    except Exception:
                        sent=False
                    if sent is not True:
                        break
                    await outbox.mark_delivered(pending.seq)
                    delivered+=1
                pending_count=await outbox.pending_count()
                report=V40DurableGuardianStatus(
                    status=code,
                    operational_recovery_status=(
                        "RECHECKING_CURRENT_HEALTH" if current_policy and code == RECHECK
                        else "HEALTHY_CURRENT_VERIFIED" if current_verified and pending_count == 0
                        else operational_recovery_status(
                            observer_detail=observer_detail,
                            healthy=healthy, critical_latched=state.critical_latched and not current_policy,
                            pending_count=pending_count,
                        )
                    ),
                    persistent_latch_enforced=not current_policy,
                    historical_critical_recorded=state.critical_latched,
                    current_health_verified=current_verified,
                    observer_detail=observer_detail,
                    legacy_retirement_archive_verified=(
                        type(heartbeat) is V40CanaryGuardianHeartbeat
                        and heartbeat.legacy_retirement_archive_verified is True
                    ),
                    legacy_retirement_failure_predicate=_safe_retirement_failure(
                        heartbeat
                    ),
                    critical_latched=state.critical_latched,
                    incident_pending=pending_count,
                    discord_delivered=delivered,
                    account_flat_two_get=(
                        raw_code=="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
                        and (not current_policy or current_verified)
                    ),
                    owned_cross_native_sl_observed=(
                        raw_code=="OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL"
                        and (not current_policy or current_verified)
                    ),
                    logical_lifecycle_observed=(
                        raw_code=="OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED"
                        and (not current_policy or current_verified)
                    ),
                    owned_cross_positions_count=(
                        heartbeat.owned_cross_positions_count if (
                            type(heartbeat) is V40CanaryGuardianHeartbeat
                            and type(heartbeat.owned_cross_positions_count) is int
                            and 0<=heartbeat.owned_cross_positions_count<=4
                            and raw_code in (
                                "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL",
                                "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED",
                            )
                            and (not current_policy or current_verified)
                        ) else 0
                    ),
                    guardian_outbox_committed=True,
                )
                emit(json.dumps(asdict(report),sort_keys=True))
                if emit is print:
                    # Long-running Render Python workers can buffer stdout,
                    # hiding the guardian's 5-second GET-only heartbeats.
                    sys.stdout.flush()
                # The durable incident/outbox has already committed the
                # critical alert BEFORE this point. Do not restart this Render
                # worker for every recurrence of the *same* unsafe account
                # state: keep running independent GET/SQL observations so the
                # operator gets fresh evidence and recovery can be monitored.
                # Current-health mode requires two fresh complete readings
                # after a failure; the legacy mode retains its historic latch.
                #
                # A database/outbox failure above still raises and exits 2.
                # --once returns the current critical report (CLI exit 2).
                retry_used=0
                cycle+=1
                if max_cycles is not None and cycle>=max_cycles:
                    return report
                await pause(float(interval) + random.uniform(0.0, 1.0))
            except GuardianIncidentHalted as error:
                # The outbox exposes only a fixed operation code and a
                # sanitized DB category. Do not log original exceptions.
                operation=str(error)
                retryable=operation in (
                    "GUARDIAN_INCIDENT_STAGE_FAILED",
                    "GUARDIAN_INCIDENT_PENDING_GET_FAILED",
                    "GUARDIAN_INCIDENT_COUNT_FAILED",
                ) and error.db_category in (DB_TRANSIENT,DB_CONNECTION_LIMIT)
                will_retry=retryable and retry_used<runtime_retries
                emit(json.dumps({
                    "status":"V40_GUARDIAN_RUNTIME_OUTBOX_FAILURE",
                    "operation":operation if operation in (
                        "GUARDIAN_INCIDENT_STAGE_FAILED",
                        "GUARDIAN_INCIDENT_PENDING_GET_FAILED",
                        "GUARDIAN_INCIDENT_COUNT_FAILED",
                        "GUARDIAN_INCIDENT_ATTEMPT_FAILED",
                        "GUARDIAN_INCIDENT_DELIVERY_ACK_FAILED",
                    ) else "GUARDIAN_INCIDENT_OTHER",
                    "db_category":error.db_category if error.db_category in (
                        "TRANSIENT","CONNECTION_LIMIT","AUTH","PERMISSION","OTHER",
                    ) else "OTHER",
                    "retrying":will_retry,
                    "retry_used":retry_used,
                    "entry_allowed":False,"live_authorization":False,
                    "guardian_outbox_committed":False,"mexc_posts":0,
                },sort_keys=True))
                if emit is print:
                    sys.stdout.flush()
                if not will_retry:
                    raise
                # A failed attempt or delivery acknowledgement can have an
                # ambiguous side effect; never blindly replay those writes.
                retry_used+=1
                confirmation.reset()
                await asyncio.wait_for(conn.close(),timeout=5)
                conn=None
                await pause(min(0.5*(2**(retry_used-1)),2.0))
                conn=await connector(dsn,ca)
                if shared:
                    await verify_existing_runtime_for_guardian(conn)
                else:
                    await verify_alert_writer_role(conn)
                outbox=GuardianIncidentOutbox(
                    conn,scope_sha256=reviewed_scope if reviewed else SCOPE,
                )
                # Require exclusive lock; never proceed if another worker
                # took ownership during recovery.
                await outbox.acquire_singleton()
                if current_policy and uncommitted_nonhealthy is None:
                    await outbox.observe(status=RECHECK, alert=False)
                # Loop starts with a fresh signed observation. No stale
                # healthy timestamp, permit or latch reset is manufactured.
        raise V40DurableGuardianHalted("V40_DURABLE_GUARDIAN_UNEXPECTED_EXIT")
    except V40DurableGuardianHalted:
        raise
    except Exception as error:
        # Distinct fixed status codes may be exposed; never raw connection
        # errors, API responses, SQL parameters or Discord URLs.
        if reviewed and isinstance(error,(
            V40GuardianReviewedGenerationHalted,V40GuardianRecovery004Halted,
            V40GuardianRecovery005Halted,V40GuardianRecovery006Halted,
            V40GuardianRecovery007Halted,
            V40GuardianRecovery008Halted,V40GuardianRecovery009Halted,
            V40GuardianRecovery010Halted,V40GuardianRecovery011Halted,
            V40GuardianRecovery012Halted,V40GuardianRecovery013Halted,
            V40GuardianRecovery014Halted,V40GuardianRecovery015Halted,
        )):
            reason=str(error)
            if reason in _SAFE_STARTUP_REASONS:
                raise V40DurableGuardianHalted(reason) from None
        if shared and isinstance(error,V40SharedGuardianDatabaseHalted):
            reason=str(error)
            if reason in _SAFE_STARTUP_REASONS:
                raise V40DurableGuardianHalted(reason) from None
        if str(error)=="V40_GUARDIAN_DB_RETRY_CONFIG_INVALID":
            raise V40DurableGuardianHalted(
                "V40_GUARDIAN_DB_RETRY_CONFIG_INVALID"
            ) from None
        from app.t100_v40_guardian_db_resilience import safe_db_halt
        reason=safe_db_halt(error,"")
        if reason in _SAFE_STARTUP_REASONS:
            raise V40DurableGuardianHalted(reason) from None
        raise V40DurableGuardianHalted(
            "V40_DURABLE_"+stage+"_FAILED_SAFE_HALT"
        ) from None
    finally:
        if conn is not None:
            await conn.close()
        if notifier is not None:
            await notifier.close()


def main()->int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run",action="store_true")
    parser.add_argument("--once",action="store_true")
    args=parser.parse_args()
    if not args.run:
        print(json.dumps(asdict(V40DurableGuardianStatus(
            "V40_DURABLE_GUARDIAN_NOT_STARTED"
        )),sort_keys=True))
        return 0
    try:
        env=dict(os.environ)
        if env.get("T100_V40_ORDER_HISTORY_SHAPE_DIAGNOSTIC_ONCE")=="true" and not args.once:
            from app.t100_v40_order_history_shape_diagnostic import run_with_diagnostic
            state=asyncio.run(run_with_diagnostic(run(env),env))
        else:
            state=asyncio.run(run(env,max_cycles=1 if args.once else None))
    except (V40DurableGuardianHalted,V40CanaryGuardianHalted) as error:
        print(json.dumps(asdict(V40DurableGuardianStatus(
            _redacted_startup_status(error)
        )),sort_keys=True),flush=True)
        return 2
    except Exception:
        print(json.dumps(asdict(V40DurableGuardianStatus(
            "V40_DURABLE_GUARDIAN_FAILED_SAFE_HALT"
        )),sort_keys=True),flush=True)
        return 2
    return 0 if (
        (
            state.account_flat_two_get is True
            or state.owned_cross_native_sl_observed is True
            or state.logical_lifecycle_observed is True
        )
        and (
            state.critical_latched is False if state.persistent_latch_enforced
            else state.current_health_verified is True
        )
        and state.incident_pending==0
    ) else 2


if __name__=="__main__":
    raise SystemExit(main())
