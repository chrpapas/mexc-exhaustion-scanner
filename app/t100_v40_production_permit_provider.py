"""Evidence-bound production permits for the integrated V40 application.

A digest-pinned, account- and code-revision-bound secret-file artifact supplies
only independently reviewed attestations. Fresh SQL/signed-GET checks supply
current guardian and API-key evidence; the application supplies its just
observed account/journal and exact-lot plan. Missing, expired, malformed or
contradictory input always returns ``None``. This module never sends an order.

The repository's release, adapter and native-stop certification constants are
still independently enforced for normal production by
``t100_live_authorization``. A separate, strictly bound supervised-validation
artifact may authorize only the first evidence-gathering lifecycle; it cannot
promote the normal release or certify its deferred production outcomes.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from decimal import Decimal as D, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Mapping

from app.t100_live_authorization import (
    LiveAuthorizationHalted,
    OWNER_RISK_ACCEPTANCE_FIELDS,
    OWNER_RISK_ACCEPTANCE_STATEMENT,
    V40FourSlotEmergencyRecoveryEvidence,
    V40FourSlotManagementEvidence,
    V40FourSlotReleaseEvidence,
    V40OwnerAuthorizedEntryEvidence,
    V40OwnerAuthorizedManagementEvidence,
    issue_v40_four_slot_emergency_recovery_permit,
    issue_v40_four_slot_management_permit,
    issue_v40_four_slot_portfolio_permit,
    issue_v40_owner_authorized_management_permit,
    issue_v40_owner_authorized_portfolio_permit,
    owner_authorized_full_live,
)
from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_canary_key_permissions import read_v40_key_permissions_signed_get
from app.t100_v40_guardian_post_gate import PostgresV40GuardianPostGate
from app.t100_v40_render_four_slot_portfolio_worker import (
    application_strategy_sizing_only, portfolio_execution_controls,
)

EVIDENCE_PATH_KEY = "T100_V40_PORTFOLIO_RELEASE_EVIDENCE_PATH"
EVIDENCE_DIGEST_KEY = "T100_V40_PORTFOLIO_RELEASE_EVIDENCE_SHA256"
EVIDENCE_SCHEMA = "t100-v40-four-slot-release-evidence/v1"
VALIDATION_SCHEMA = "t100-v40-four-slot-supervised-validation-evidence/v1"
_VALIDATION_FIELDS = (
    "native_attached_market_stop_request_contract_reviewed",
    "supervised_first_full_portfolio_validation",
)
_VALIDATION_LIMIT_FIELDS = (
    "approved_signal_ids", "max_open_positions",
    "max_portfolio_gross_after_entry_usdt",
)
_MAX_ARTIFACT_BYTES = 65536
_MAX_TTL_SECONDS = 86400
_STATIC_FIELDS = (
    "full_strategy_108_trade_parity_verified",
    "genuine_stage2_ordering_and_candidate_selection_verified",
    "exact_native_market_stop_lifecycle_verified",
    "independent_current_cross_margin_tiers_verified",
    "live_liquidation_survival_through_sl75_verified",
    "per_position_trailing_and_delayed_exit_verified",
    "stop_amendment_terminal_reconciliation_verified",
    "four_slot_positive_close_and_funding_reconciliation_verified",
    "emergency_exit_and_orphan_position_recovery_verified",
    "independent_live_release_review_verified",
    "operator_authorized_exact_full_portfolio_trial",
)


class V40ReleaseArtifactHalted(ValueError):
    pass


@dataclass(frozen=True)
class V40ReleaseArtifactReview:
    status: str
    verified: bool = False
    failures: tuple[str, ...] = ()
    live_authorization: bool = False
    owner_risk_accepted_unverified_fields: frozenset[str] = frozenset()


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise V40ReleaseArtifactHalted("duplicate_json_keys")
    return result


def _owner_risk_accepted_fields(
    acceptance: Any, evidence: Mapping[str, Any], *,
    issued: int, expires: int, now: float,
) -> frozenset[str]:
    """Validate the explicit account-owner risk acceptance.

    The object is deliberately strict: an exact owner, a timestamp inside the
    artifact window, a fixed statement, and a unique list drawn only from the
    six waivable pre-trade attestations. Every listed field must actually be
    false in the artifact, so the acceptance cannot be used as a blanket
    override or to relabel a true attestation.
    """
    if type(acceptance) is not dict or set(acceptance) != {
        "accepted_by", "accepted_at", "accepted_unverified_fields", "statement",
    }:
        raise V40ReleaseArtifactHalted("artifact_owner_risk_acceptance_invalid")
    if acceptance["accepted_by"] != "ACCOUNT_OWNER":
        raise V40ReleaseArtifactHalted("artifact_owner_risk_acceptance_invalid")
    accepted_at = acceptance["accepted_at"]
    if (
        type(accepted_at) is not int
        or not issued <= accepted_at <= expires
        or accepted_at > now
    ):
        raise V40ReleaseArtifactHalted(
            "artifact_owner_risk_acceptance_window_invalid"
        )
    fields = acceptance["accepted_unverified_fields"]
    if (
        type(fields) is not list
        or any(
            type(field) is not str
            or field not in OWNER_RISK_ACCEPTANCE_FIELDS
            for field in fields
        )
        or len(set(fields)) != len(fields)
    ):
        raise V40ReleaseArtifactHalted(
            "artifact_owner_risk_acceptance_fields_invalid"
        )
    if acceptance["statement"] != OWNER_RISK_ACCEPTANCE_STATEMENT:
        raise V40ReleaseArtifactHalted(
            "artifact_owner_risk_acceptance_statement_invalid"
        )
    if any(evidence.get(field) is not False for field in fields):
        raise V40ReleaseArtifactHalted(
            "artifact_owner_risk_acceptance_field_not_unverified"
        )
    return frozenset(fields)


def load_release_artifact(
    env: Mapping[str, str], *, clock_s: Callable[[], float] = time.time,
    allow_expired_for_management: bool = False,
) -> dict[str, Any]:
    """Authenticate the artifact's digest, identity, schema and evidence.

    Entry calls require the current 24-hour window. A management-only call may
    use that SAME otherwise-valid artifact after expiry: expiry blocks new
    exposure, while the durable open logical row plus fresh guardian/key/SQL
    evidence is required for risk-reducing continuity. This exception never
    accepts a future, corrupt, wrongly bound, incomplete or renewed-invalid
    artifact, and never weakens the code release certifications.
    """
    if type(allow_expired_for_management) is not bool:
        raise V40ReleaseArtifactHalted("artifact_recovery_policy_invalid")
    path_value = env.get(EVIDENCE_PATH_KEY, "")
    digest = env.get(EVIDENCE_DIGEST_KEY, "")
    if (
        type(path_value) is not str or not path_value.startswith("/")
        or len(path_value) > 4096
        or type(digest) is not str or re.fullmatch(r"[a-f0-9]{64}", digest) is None
    ):
        raise V40ReleaseArtifactHalted("artifact_path_or_digest_missing")
    try:
        path = Path(path_value)
        if not path.is_file():
            raise V40ReleaseArtifactHalted("artifact_secret_file_missing")
        raw = path.read_bytes()
    except V40ReleaseArtifactHalted:
        raise
    except Exception:
        raise V40ReleaseArtifactHalted("artifact_secret_file_unreadable") from None
    if not 1 <= len(raw) <= _MAX_ARTIFACT_BYTES:
        raise V40ReleaseArtifactHalted("artifact_size_invalid")
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest):
        raise V40ReleaseArtifactHalted("artifact_digest_mismatch")
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    except Exception:
        raise V40ReleaseArtifactHalted("artifact_json_invalid") from None
    if type(document) is not dict or "schema" not in document:
        raise V40ReleaseArtifactHalted("artifact_schema_invalid")
    schema = document["schema"]
    if schema not in (EVIDENCE_SCHEMA,VALIDATION_SCHEMA):
        raise V40ReleaseArtifactHalted("artifact_schema_version_invalid")
    required = {
        "schema", "code_revision", "account_scope_sha256", "account_uid_sha256",
        "issued_at", "expires_at", "evidence",
    }
    if schema == VALIDATION_SCHEMA:
        required.add("owner_risk_acceptance")
    if set(document) != required:
        raise V40ReleaseArtifactHalted("artifact_schema_invalid")
    runtime_commit = env.get("RENDER_GIT_COMMIT") or env.get("T100_V40_CODE_REVISION")
    if (
        type(runtime_commit) is not str
        or re.fullmatch(r"[a-f0-9]{40}", runtime_commit) is None
        or document["code_revision"] != runtime_commit
    ):
        raise V40ReleaseArtifactHalted("artifact_code_revision_mismatch")
    for field, env_key in (
        ("account_scope_sha256", "T100_V40_ACCOUNT_SCOPE_SHA256"),
        ("account_uid_sha256", "T100_V40_ACCOUNT_UID_SHA256"),
    ):
        if (
            type(document[field]) is not str
            or re.fullmatch(r"[a-f0-9]{64}", document[field]) is None
            or not hmac.compare_digest(document[field], env.get(env_key, ""))
        ):
            raise V40ReleaseArtifactHalted("artifact_account_binding_mismatch")
    issued, expires = document["issued_at"], document["expires_at"]
    now = clock_s()
    if (
        type(issued) is not int or type(expires) is not int
        or issued < 0 or not issued < expires <= issued + _MAX_TTL_SECONDS
        or type(now) is not float or now < issued
        or (now > expires and not allow_expired_for_management)
    ):
        raise V40ReleaseArtifactHalted("artifact_authorization_window_invalid")
    evidence = document["evidence"]
    expected_evidence_fields=set(_STATIC_FIELDS)|{
        "modeled_sl75_stress_collateral_surplus_usdt",
    }
    if document["schema"]==VALIDATION_SCHEMA:
        expected_evidence_fields.update(_VALIDATION_FIELDS+_VALIDATION_LIMIT_FIELDS)
    if type(evidence) is not dict or set(evidence) != expected_evidence_fields:
        raise V40ReleaseArtifactHalted("artifact_evidence_fields_invalid")
    boolean_fields=_STATIC_FIELDS+(
        _VALIDATION_FIELDS if document["schema"]==VALIDATION_SCHEMA else ()
    )
    if any(type(evidence.get(name)) is not bool for name in boolean_fields):
        raise V40ReleaseArtifactHalted("artifact_evidence_boolean_invalid")
    try:
        surplus = D(str(evidence["modeled_sl75_stress_collateral_surplus_usdt"]))
    except (InvalidOperation, ValueError):
        raise V40ReleaseArtifactHalted("artifact_stress_surplus_invalid") from None
    if not surplus.is_finite() or surplus <= 0:
        raise V40ReleaseArtifactHalted("artifact_stress_surplus_invalid")
    converted={**evidence,
        "modeled_sl75_stress_collateral_surplus_usdt": surplus,
    }
    accepted = frozenset()
    if schema==VALIDATION_SCHEMA:
        try:
            gross_limit=D(str(evidence["max_portfolio_gross_after_entry_usdt"]))
        except (InvalidOperation,ValueError,KeyError):
            raise V40ReleaseArtifactHalted(
                "artifact_validation_scope_invalid"
            ) from None
        if not gross_limit.is_finite() or gross_limit<=0:
            raise V40ReleaseArtifactHalted("artifact_validation_scope_invalid")
        converted["max_portfolio_gross_after_entry_usdt"]=gross_limit
        accepted = _owner_risk_accepted_fields(
            document["owner_risk_acceptance"], evidence,
            issued=issued, expires=expires, now=now,
        )
    return {
        **document, "evidence": converted,
        "owner_risk_accepted_unverified_fields": accepted,
    }


def review_release_artifact(
    env: Mapping[str, str], *, clock_s: Callable[[], float] = time.time,
    allow_expired_for_management: bool = False,
    for_emergency_recovery: bool = False,
) -> V40ReleaseArtifactReview:
    try:
        artifact = load_release_artifact(
            env, clock_s=clock_s,
            allow_expired_for_management=allow_expired_for_management,
        )
    except V40ReleaseArtifactHalted as error:
        code = str(error)
        return V40ReleaseArtifactReview(
            "V40_RELEASE_ARTIFACT_INVALID", failures=(code,),
        )
    validation=artifact["schema"]==VALIDATION_SCHEMA
    evidence=artifact["evidence"]
    accepted=(
        artifact.get("owner_risk_accepted_unverified_fields", frozenset())
        if validation else frozenset()
    )
    deferred=frozenset()
    if (
        validation
        and evidence["supervised_first_full_portfolio_validation"] is True
        and evidence["operator_authorized_exact_full_portfolio_trial"] is True
    ):
        deferred=frozenset({
            "exact_native_market_stop_lifecycle_verified",
            "live_liquidation_survival_through_sl75_verified",
            "per_position_trailing_and_delayed_exit_verified",
            "stop_amendment_terminal_reconciliation_verified",
            "four_slot_positive_close_and_funding_reconciliation_verified",
        }) | accepted
    if for_emergency_recovery and validation and deferred:
        # A REVIEW close is the action that may establish recovery. Requiring
        # the completed-recovery attestation here would be circular; every
        # other substantive prerequisite still applies.
        deferred = deferred | frozenset({
            "emergency_exit_and_orphan_position_recovery_verified",
        })
    failures = tuple(
        name for name in _STATIC_FIELDS
        if name not in deferred and evidence[name] is not True
    )
    if validation:
        failures += tuple(
            name for name in _VALIDATION_FIELDS
            if name not in deferred and evidence[name] is not True
        )
        approved=evidence.get("approved_signal_ids")
        max_slots=evidence.get("max_open_positions")
        if (
            type(approved) is not list or not 1<=len(approved)<=4
            or any(type(signal) is not int or signal<=0 for signal in approved)
            or len(set(approved))!=len(approved)
            or type(max_slots) is not int or not 1<=max_slots<=4
        ):
            failures += ("approved_signal_ids","max_open_positions")
    return V40ReleaseArtifactReview(
        (
            "V40_SUPERVISED_VALIDATION_ARTIFACT_VALID_OWNER_RISK_ACCEPTED_NONAUTHORIZING"
            if validation and not failures and accepted else
            "V40_SUPERVISED_VALIDATION_ARTIFACT_VALID_NONAUTHORIZING"
            if validation and not failures else
            "V40_SUPERVISED_VALIDATION_ARTIFACT_INCOMPLETE"
            if validation else
            "V40_RELEASE_ARTIFACT_VALID_NONAUTHORIZING" if not failures
            else "V40_RELEASE_ARTIFACT_EVIDENCE_INCOMPLETE"
        ),
        verified=not failures, failures=failures,
        owner_risk_accepted_unverified_fields=accepted,
    )


class V40ProductionPermitProvider:
    """Async contextual provider; two-arg legacy test providers stay supported."""

    contextual_permit_provider = True

    def __init__(
        self, env: Mapping[str, str], *, runtime_pool: Any, public_get: Any,
        clock_s: Callable[[], float] = time.time,
        guardian: Any = None, key_permission_reader: Any = None,
    ) -> None:
        self.env = env
        self.runtime_pool = runtime_pool
        self.public_get = public_get
        self.clock_s = clock_s
        from app.t100_v40_guardian_recovery_016 import APPROVAL_KEY, reviewed_scope_for_env
        self.guardian = guardian or PostgresV40GuardianPostGate(
            runtime_pool, **({"reviewed_scope": reviewed_scope_for_env(env)}
                             if env.get(APPROVAL_KEY) == "true" else {}),
        )
        self.key_permission_reader = key_permission_reader or read_v40_key_permissions_signed_get
        self.last_status = "V40_PRODUCTION_PERMIT_NOT_REQUESTED"
        self.last_failures: tuple[str, ...] = ()
        self.last_owner_risk_accepted_unverified_fields: frozenset[str] = frozenset()
        self.last_owner_authorized_full_live = False

    def _fail(self, status: str, *failures: str) -> None:
        self.last_status = status
        self.last_failures = tuple(failures)[:24]

    async def _current_evidence(self) -> tuple[bool, bool]:
        guardian = await self.guardian.verify()
        guardian_ok = all((
            guardian.state_verified is True, guardian.outbox_verified is True,
            guardian.guardian_fresh is True, guardian.critical_latch_absent is True,
            guardian.live_authorization is False, guardian.mexc_posts == 0,
            guardian.database_writes == 0,
        ))
        permissions = await self.key_permission_reader(
            key=self.env.get("MEXC_API_KEY", ""),
            secret=self.env.get("MEXC_API_SECRET", ""), client=self.public_get,
        )
        key_ok = all((
            permissions.api_key_identity_verified is True,
            permissions.api_key_active_verified is True,
            permissions.futures_account_read_scope_verified is True,
            permissions.futures_order_read_scope_verified is True,
            permissions.futures_order_write_scope_verified is True,
        ))
        return guardian_ok, key_ok

    async def _open_logical(self, signal_id: int, symbol: str) -> int:
        async with self.runtime_pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                if (
                    await conn.fetchval("SELECT current_user") != TARGET_ROLE
                    or await conn.fetchval("SELECT current_database()") != EXPECTED_DATABASE
                    or await conn.fetchval("SELECT current_setting('transaction_read_only')") != "on"
                ):
                    return 0
                row = await conn.fetchrow(
                    "SELECT count(*) FILTER (WHERE state<>'CLOSED')::int AS open_count, "
                    "count(*) FILTER (WHERE signal_id=$1 AND symbol=$2 "
                    "AND state IN ('ENTERING','OPEN','CLOSING'))::int AS exact_count "
                    "FROM public.t100_v40_logical_positions", signal_id, symbol,
                )
        if row is None or row["exact_count"] != 1:
            return 0
        count = row["open_count"]
        return count if type(count) is int and 1 <= count <= 4 else 0

    async def _owner_authorized_call(
        self, signal_id: int, symbol: str, *, management: bool,
        exchange_leverage_plan: Any,
        projected_open_position_count_after_entry: int | None,
        account_ownership_verified: bool,
        legacy_recovery_verified: bool,
        current_contract_lots_ticks_and_liquidity_verified: bool,
        strategy_entry_contracts: D | None = None,
    ) -> Any:
        """Issue a full-live permit from current runtime evidence only.

        No pre-release artifact or independent attestation is consulted. All
        runtime checks, live operator controls, caps, occupancy bounds and the
        exact frozen CROSS leverage plan remain mandatory.
        """
        self.last_owner_authorized_full_live = True
        self.last_owner_risk_accepted_unverified_fields = frozenset()
        try:
            controls = portfolio_execution_controls(
                self.env, strategy_sizing_only=application_strategy_sizing_only(self.env),
            )
        except (TypeError, ValueError):
            self._fail("V40_OWNER_AUTHORIZED_CONTROLS_INVALID")
            return None
        try:
            guardian_ok, key_ok = await self._current_evidence()
        except Exception:
            self._fail("V40_PRODUCTION_PERMIT_CURRENT_EVIDENCE_UNAVAILABLE")
            return None
        try:
            if management:
                open_count = await self._open_logical(signal_id, symbol)
                evidence = V40OwnerAuthorizedManagementEvidence(
                    full_account_signed_get_ownership_verified=(
                        account_ownership_verified is True
                    ),
                    fresh_guardian_unlatched_and_outbox_clear=guardian_ok,
                    current_exchange_api_key_trade_scope_verified=key_ok,
                    recovered_four_slot_immutable_journal_and_fence_verified=(
                        legacy_recovery_verified is True
                    ),
                    logical_position_and_signal_verified=open_count > 0,
                    risk_reducing_management_only_verified=True,
                    observed_open_position_count=open_count,
                    owner_authorized_full_live=True,
                )
                self.last_failures = evidence.failures()
                permit = issue_v40_owner_authorized_management_permit(
                    controls, evidence, signal_id=signal_id, symbol=symbol,
                )
            else:
                evidence = V40OwnerAuthorizedEntryEvidence(
                    full_account_signed_get_ownership_verified=(
                        account_ownership_verified is True
                    ),
                    fresh_guardian_unlatched_and_outbox_clear=guardian_ok,
                    current_exchange_api_key_trade_scope_verified=key_ok,
                    recovered_four_slot_immutable_journal_and_fence_verified=(
                        legacy_recovery_verified is True
                    ),
                    current_contract_lots_ticks_and_liquidity_verified=(
                        current_contract_lots_ticks_and_liquidity_verified is True
                    ),
                    owner_authorized_full_live=True,
                    projected_open_position_count_after_entry=(
                        projected_open_position_count_after_entry
                    ),
                    exchange_leverage_plan=exchange_leverage_plan,
                    strategy_entry_contracts=strategy_entry_contracts,
                )
                self.last_failures = evidence.failures()
                permit = issue_v40_owner_authorized_portfolio_permit(
                    controls, evidence, signal_id=signal_id, symbol=symbol,
                )
        except LiveAuthorizationHalted as error:
            self.last_status = "V40_OWNER_AUTHORIZED_FULL_LIVE_NOT_AUTHORIZED"
            self.last_owner_authorized_full_live = False
            code = str(error)
            if re.fullmatch(r"[A-Za-z0-9_:,\-]{1,900}", code):
                self.last_failures = tuple(
                    dict.fromkeys((*self.last_failures, code))
                )
            return None
        except (AttributeError, TypeError, ValueError):
            self.last_owner_authorized_full_live = False
            self._fail("V40_OWNER_AUTHORIZED_CONTEXT_OR_SQL_INVALID")
            return None
        self.last_status = (
            "V40_OWNER_AUTHORIZED_FULL_LIVE_MANAGEMENT_PERMIT_ISSUED"
            if management else
            "V40_OWNER_AUTHORIZED_FULL_LIVE_ENTRY_PERMIT_ISSUED"
        )
        self.last_failures = ()
        return permit

    async def __call__(
        self, signal_id: int, symbol: str, *, management: bool = False,
        exchange_leverage_plan: Any = None,
        projected_open_position_count_after_entry: int | None = None,
        account_ownership_verified: bool = False,
        legacy_recovery_verified: bool = False,
        current_contract_lots_ticks_and_liquidity_verified: bool = False,
        strategy_entry_contracts: D | None = None,
    ) -> Any:
        self.last_status = "V40_PRODUCTION_PERMIT_NOT_AUTHORIZED"
        self.last_failures = ()
        self.last_owner_risk_accepted_unverified_fields = frozenset()
        self.last_owner_authorized_full_live = False
        if type(management) is not bool:
            self._fail("V40_PRODUCTION_PERMIT_CONTEXT_OR_SQL_INVALID")
            return None
        if owner_authorized_full_live(self.env):
            return await self._owner_authorized_call(
                signal_id, symbol, management=management,
                exchange_leverage_plan=exchange_leverage_plan,
                projected_open_position_count_after_entry=(
                    projected_open_position_count_after_entry
                ),
                account_ownership_verified=account_ownership_verified,
                legacy_recovery_verified=legacy_recovery_verified,
                current_contract_lots_ticks_and_liquidity_verified=(
                    current_contract_lots_ticks_and_liquidity_verified
                ),
                strategy_entry_contracts=strategy_entry_contracts,
            )
        try:
            controls = portfolio_execution_controls(self.env)
            artifact = load_release_artifact(
                self.env, clock_s=self.clock_s,
                allow_expired_for_management=management,
            )
        except (TypeError, ValueError) as error:
            self._fail(
                "V40_PRODUCTION_PERMIT_CONFIGURATION_OR_ARTIFACT_INVALID",
                str(error) if str(error).isascii() else "artifact_or_controls_invalid",
            )
            return None
        try:
            guardian_ok, key_ok = await self._current_evidence()
        except Exception:
            self._fail("V40_PRODUCTION_PERMIT_CURRENT_EVIDENCE_UNAVAILABLE")
            return None
        static = artifact["evidence"]
        validation=artifact["schema"]==VALIDATION_SCHEMA
        accepted = frozenset()
        if validation:
            review=review_release_artifact(
                self.env,clock_s=self.clock_s,
                allow_expired_for_management=management,
            )
            if review.verified is not True:
                self._fail(
                    "V40_SUPERVISED_VALIDATION_REVIEW_INCOMPLETE",
                    *review.failures,
                )
                return None
            accepted = review.owner_risk_accepted_unverified_fields
            self.last_owner_risk_accepted_unverified_fields = accepted
            if signal_id not in static["approved_signal_ids"]:
                self._fail(
                    "V40_SUPERVISED_VALIDATION_SIGNAL_NOT_APPROVED",
                    "approved_signal_ids",
                )
                return None
            if not management and (
                type(projected_open_position_count_after_entry) is not int
                or not 1<=projected_open_position_count_after_entry
                    <=static["max_open_positions"]
                or exchange_leverage_plan is None
                or exchange_leverage_plan.portfolio_gross_after_entry_usdt
                    >static["max_portfolio_gross_after_entry_usdt"]
            ):
                self._fail("V40_SUPERVISED_VALIDATION_SCOPE_EXCEEDED")
                return None
        common = dict(
            full_account_signed_get_ownership_verified=account_ownership_verified is True,
            fresh_guardian_unlatched_and_outbox_clear=guardian_ok,
            exact_native_market_stop_lifecycle_verified=(
                static["exact_native_market_stop_lifecycle_verified"]
            ),
            recovered_four_slot_immutable_journal_and_fence_verified=(
                legacy_recovery_verified is True
            ),
            current_exchange_api_key_trade_scope_verified=key_ok,
            per_position_trailing_and_delayed_exit_verified=(
                static["per_position_trailing_and_delayed_exit_verified"]
            ),
            stop_amendment_terminal_reconciliation_verified=(
                static["stop_amendment_terminal_reconciliation_verified"]
            ),
            four_slot_positive_close_and_funding_reconciliation_verified=(
                static["four_slot_positive_close_and_funding_reconciliation_verified"]
            ),
            emergency_exit_and_orphan_position_recovery_verified=(
                static["emergency_exit_and_orphan_position_recovery_verified"]
            ),
            independent_live_release_review_verified=(
                static["independent_live_release_review_verified"]
            ),
            operator_authorized_exact_full_portfolio_trial=(
                static["operator_authorized_exact_full_portfolio_trial"]
            ),
            owner_risk_accepted_unverified_fields=accepted,
        )
        try:
            if management:
                open_count = await self._open_logical(signal_id, symbol)
                if validation and not 1<=open_count<=static["max_open_positions"]:
                    self._fail("V40_SUPERVISED_VALIDATION_SCOPE_EXCEEDED")
                    return None
                evidence = V40FourSlotManagementEvidence(
                    **common,
                    logical_position_and_signal_verified=open_count > 0,
                    risk_reducing_management_only_verified=True,
                    observed_open_position_count=open_count,
                    supervised_first_full_portfolio_validation=validation,
                    native_attached_market_stop_request_contract_reviewed=(
                        static.get(
                            "native_attached_market_stop_request_contract_reviewed",
                            True,
                        )
                    ),
                )
                self.last_failures = evidence.failures()
                permit = issue_v40_four_slot_management_permit(
                    controls, evidence, signal_id=signal_id, symbol=symbol,
                )
            else:
                evidence = V40FourSlotReleaseEvidence(
                    **common,
                    full_strategy_108_trade_parity_verified=(
                        static["full_strategy_108_trade_parity_verified"]
                    ),
                    genuine_stage2_ordering_and_candidate_selection_verified=(
                        static["genuine_stage2_ordering_and_candidate_selection_verified"]
                    ),
                    current_contract_lots_ticks_and_liquidity_verified=(
                        current_contract_lots_ticks_and_liquidity_verified is True
                    ),
                    independent_current_cross_margin_tiers_verified=(
                        static["independent_current_cross_margin_tiers_verified"]
                    ),
                    live_liquidation_survival_through_sl75_verified=(
                        static["live_liquidation_survival_through_sl75_verified"]
                    ),
                    observed_equity_usdt=exchange_leverage_plan.observed_equity_usdt,
                    projected_gross_notional_after_entry_usdt=(
                        exchange_leverage_plan.portfolio_gross_after_entry_usdt
                    ),
                    projected_open_position_count_after_entry=(
                        projected_open_position_count_after_entry
                    ),
                    modeled_sl75_stress_collateral_surplus_usdt=(
                        static["modeled_sl75_stress_collateral_surplus_usdt"]
                    ),
                    exchange_leverage_plan=exchange_leverage_plan,
                    supervised_first_full_portfolio_validation=validation,
                    native_attached_market_stop_request_contract_reviewed=(
                        static.get(
                            "native_attached_market_stop_request_contract_reviewed",
                            True,
                        )
                    ),
                )
                self.last_failures = evidence.failures()
                permit = issue_v40_four_slot_portfolio_permit(
                    controls, evidence, signal_id=signal_id, symbol=symbol,
                )
        except LiveAuthorizationHalted as error:
            self.last_status = "V40_PRODUCTION_PERMIT_NOT_AUTHORIZED"
            # Authorization exceptions contain only fixed policy/failure codes.
            # Preserve those actionable codes, never arbitrary exception text.
            code = str(error)
            if re.fullmatch(r"[A-Za-z0-9_:,\-]{1,900}", code):
                self.last_failures = tuple(dict.fromkeys((*self.last_failures, code)))
            return None
        except (AttributeError, TypeError, ValueError):
            self._fail("V40_PRODUCTION_PERMIT_CONTEXT_OR_SQL_INVALID")
            return None
        if validation and management:
            self.last_status = (
                "V40_SUPERVISED_VALIDATION_MANAGEMENT_PERMIT_ISSUED_OWNER_RISK_ACCEPTED"
                if accepted else
                "V40_SUPERVISED_VALIDATION_MANAGEMENT_PERMIT_ISSUED"
            )
        elif validation:
            self.last_status = (
                "V40_SUPERVISED_VALIDATION_ENTRY_PERMIT_ISSUED_OWNER_RISK_ACCEPTED"
                if accepted else
                "V40_SUPERVISED_VALIDATION_ENTRY_PERMIT_ISSUED"
            )
        else:
            self.last_status = (
                "V40_PRODUCTION_MANAGEMENT_PERMIT_ISSUED" if management
                else "V40_PRODUCTION_ENTRY_PERMIT_ISSUED"
            )
        self.last_failures = ()
        return permit

    async def _owner_authorized_emergency_recovery_permit(
        self, signal_id: int, symbol: str, *,
        account_ownership_verified: bool,
        legacy_recovery_verified: bool,
        emergency_recovery_target_and_approval_verified: bool,
    ) -> Any:
        self.last_owner_authorized_full_live = True
        try:
            controls = portfolio_execution_controls(
                self.env, strategy_sizing_only=application_strategy_sizing_only(self.env),
            )
        except (TypeError, ValueError):
            self._fail("V40_OWNER_AUTHORIZED_CONTROLS_INVALID")
            return None
        try:
            guardian_ok, key_ok = await self._current_evidence()
        except Exception:
            self._fail("V40_EMERGENCY_RECOVERY_CURRENT_EVIDENCE_UNAVAILABLE")
            return None
        evidence = V40FourSlotEmergencyRecoveryEvidence(
            full_account_signed_get_ownership_verified=(
                account_ownership_verified is True
            ),
            fresh_guardian_unlatched_and_outbox_clear=guardian_ok,
            recovered_four_slot_immutable_journal_and_fence_verified=(
                legacy_recovery_verified is True
            ),
            current_exchange_api_key_trade_scope_verified=key_ok,
            operator_authorized_exact_full_portfolio_trial=True,
            emergency_recovery_target_and_approval_verified=(
                emergency_recovery_target_and_approval_verified is True
            ),
            risk_reducing_management_only_verified=True,
            supervised_first_full_portfolio_validation=True,
        )
        try:
            permit = issue_v40_four_slot_emergency_recovery_permit(
                controls, evidence, signal_id=signal_id, symbol=symbol,
                owner_authorized_full_live=True,
            )
        except LiveAuthorizationHalted as error:
            self.last_status = (
                "V40_OWNER_AUTHORIZED_FULL_LIVE_EMERGENCY_RECOVERY_NOT_AUTHORIZED"
            )
            self.last_owner_authorized_full_live = False
            code = str(error)
            if re.fullmatch(r"[A-Za-z0-9_:,\-]{1,900}", code):
                self.last_failures = tuple(dict.fromkeys((*self.last_failures, code)))
            return None
        except (AttributeError, TypeError, ValueError):
            self.last_owner_authorized_full_live = False
            self._fail("V40_EMERGENCY_RECOVERY_CONTEXT_OR_SQL_INVALID")
            return None
        self.last_status = (
            "V40_OWNER_AUTHORIZED_FULL_LIVE_EMERGENCY_RECOVERY_PERMIT_ISSUED"
        )
        self.last_failures = ()
        return permit

    async def emergency_recovery_permit(
        self, signal_id: int, symbol: str, *,
        account_ownership_verified: bool,
        legacy_recovery_verified: bool,
        emergency_recovery_target_and_approval_verified: bool,
    ) -> Any:
        """Issue a risk-reducing REVIEW close permit, not recovery proof.

        Ordinary management excludes REVIEW and requires the very recovery
        attestation the close is meant to establish. This separate path keeps
        current account/guardian/key/journal safeguards and the supervised
        artifact, but never treats an unobserved recovery as certified. Signal
        approval for a NEW entry is irrelevant to this management-only action.
        """
        self.last_status = "V40_EMERGENCY_RECOVERY_PERMIT_NOT_AUTHORIZED"
        self.last_failures = ()
        self.last_owner_risk_accepted_unverified_fields = frozenset()
        self.last_owner_authorized_full_live = False
        if owner_authorized_full_live(self.env):
            return await self._owner_authorized_emergency_recovery_permit(
                signal_id, symbol,
                account_ownership_verified=account_ownership_verified,
                legacy_recovery_verified=legacy_recovery_verified,
                emergency_recovery_target_and_approval_verified=(
                    emergency_recovery_target_and_approval_verified
                ),
            )
        try:
            controls = portfolio_execution_controls(self.env)
            artifact = load_release_artifact(
                self.env, clock_s=self.clock_s, allow_expired_for_management=True,
            )
        except (TypeError, ValueError) as error:
            self._fail(
                "V40_EMERGENCY_RECOVERY_CONFIGURATION_OR_ARTIFACT_INVALID",
                str(error) if str(error).isascii() else "artifact_or_controls_invalid",
            )
            return None
        if artifact["schema"] != VALIDATION_SCHEMA:
            self._fail("V40_EMERGENCY_RECOVERY_SUPERVISED_ARTIFACT_REQUIRED")
            return None
        try:
            guardian_ok, key_ok = await self._current_evidence()
            review = review_release_artifact(
                self.env, clock_s=self.clock_s, allow_expired_for_management=True,
                for_emergency_recovery=True,
            )
        except Exception:
            self._fail("V40_EMERGENCY_RECOVERY_CURRENT_EVIDENCE_UNAVAILABLE")
            return None
        if review.verified is not True:
            self._fail(
                "V40_SUPERVISED_VALIDATION_REVIEW_INCOMPLETE", *review.failures,
            )
            return None
        self.last_owner_risk_accepted_unverified_fields = (
            review.owner_risk_accepted_unverified_fields
        )
        static = artifact["evidence"]
        evidence = V40FourSlotEmergencyRecoveryEvidence(
            full_account_signed_get_ownership_verified=account_ownership_verified is True,
            fresh_guardian_unlatched_and_outbox_clear=guardian_ok,
            recovered_four_slot_immutable_journal_and_fence_verified=(
                legacy_recovery_verified is True
            ),
            current_exchange_api_key_trade_scope_verified=key_ok,
            operator_authorized_exact_full_portfolio_trial=(
                static["operator_authorized_exact_full_portfolio_trial"]
            ),
            emergency_recovery_target_and_approval_verified=(
                emergency_recovery_target_and_approval_verified is True
            ),
            supervised_first_full_portfolio_validation=(
                static["supervised_first_full_portfolio_validation"]
            ),
        )
        try:
            permit = issue_v40_four_slot_emergency_recovery_permit(
                controls, evidence, signal_id=signal_id, symbol=symbol,
            )
        except LiveAuthorizationHalted as error:
            self.last_status = "V40_EMERGENCY_RECOVERY_PERMIT_NOT_AUTHORIZED"
            code = str(error)
            if re.fullmatch(r"[A-Za-z0-9_:,\-]{1,900}", code):
                self.last_failures = tuple(dict.fromkeys((*self.last_failures, code)))
            return None
        except (AttributeError, TypeError, ValueError):
            self._fail("V40_EMERGENCY_RECOVERY_CONTEXT_OR_SQL_INVALID")
            return None
        self.last_status = "V40_SUPERVISED_EMERGENCY_RECOVERY_PERMIT_ISSUED"
        self.last_failures = ()
        return permit
