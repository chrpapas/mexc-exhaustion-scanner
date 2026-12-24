"""Typed fail-closed authorization boundary for T100 exchange mutations.

This is an accidental-use safety boundary, not a cryptographic capability.
A permit can be issued only from explicit live controls plus a complete set
of independently supplied release-gate evidence. Paper mode can never issue
a permit.

Issuing a permit does NOT submit an order and does not make any exchange call.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Mapping

if TYPE_CHECKING:
    from app.t100_v40_exchange_leverage_plan import V40CrossLeveragePlan

from app import t100_live_guards
from app.t100_live_guards import T100ExecutionControls


class LiveAuthorizationHalted(RuntimeError):
    pass


@dataclass(frozen=True)
class LivePilotReadinessEvidence:
    code_revision_verified: bool
    strategy_parity_verified: bool
    durable_schema_deployed_verified: bool
    current_inventory_completeness_verified: bool
    account_reconciled: bool
    protected_position_soak_verified: bool
    restart_recovery_verified: bool
    native_stop_mutation_contract_verified: bool
    entry_reconciliation_verified: bool
    fill_and_accounting_verified: bool
    private_ws_pre_pilot_contract_verified: bool
    unresolved_mutations_absent: bool
    independent_review_completed: bool
    operator_tiny_pilot_authorized: bool

    def failures(self) -> tuple[str, ...]:
        mapping = (
            ("code_revision_unverified", self.code_revision_verified),
            ("strategy_parity_unverified", self.strategy_parity_verified),
            ("durable_schema_not_deployed", self.durable_schema_deployed_verified),
            (
                "current_inventory_completeness_unverified",
                self.current_inventory_completeness_verified,
            ),
            ("account_not_reconciled", self.account_reconciled),
            (
                "protected_position_soak_unverified",
                self.protected_position_soak_verified,
            ),
            ("restart_recovery_unverified", self.restart_recovery_verified),
            (
                "native_stop_mutation_contract_unverified",
                self.native_stop_mutation_contract_verified,
            ),
            (
                "entry_reconciliation_unverified",
                self.entry_reconciliation_verified,
            ),
            (
                "fill_and_accounting_unverified",
                self.fill_and_accounting_verified,
            ),
            (
                "private_ws_pre_pilot_contract_unverified",
                self.private_ws_pre_pilot_contract_verified,
            ),
            (
                "unresolved_mutations_present",
                self.unresolved_mutations_absent,
            ),
            (
                "independent_review_incomplete",
                self.independent_review_completed,
            ),
            (
                "operator_tiny_pilot_authorization_missing",
                self.operator_tiny_pilot_authorized,
            ),
        )
        return tuple(name for name, ok in mapping if ok is not True)


V40_CANARY_SCOPE = "T100_V40_SUPERVISED_FIRST_SIGNAL"
V40_PORTFOLIO_SCOPE = "T100_V40_FOUR_SLOT_PRODUCTION_TRIAL"

# Independent from single-canary and legacy transport release switches.
# Do NOT promote this gate on the strength of offline backtest parity.
V40_PORTFOLIO_RELEASE_STATUS = "NOT_CERTIFIED"

# Substantive pre-trade attestations that the account owner may explicitly
# accept as unverified for the bounded supervised trial. The signed artifact
# must list each accepted field; nothing is waived by an environment flag and
# the five exchange-outcome fields remain separately deferred. These fields
# are never silently removed from the review.
OWNER_RISK_ACCEPTANCE_FIELDS = frozenset({
    "full_strategy_108_trade_parity_verified",
    "genuine_stage2_ordering_and_candidate_selection_verified",
    "independent_current_cross_margin_tiers_verified",
    "emergency_exit_and_orphan_position_recovery_verified",
    "independent_live_release_review_verified",
    "native_attached_market_stop_request_contract_reviewed",
})
OWNER_RISK_ACCEPTANCE_STATEMENT = (
    "ACCOUNT_OWNER_ACCEPTS_UNVERIFIED_SUPERVISED_TRIAL_RISK"
)

# Explicit account-owner authorization for full real-money V40 portfolio
# operation without any pre-release artifact. This does not change the three
# repository release constants and does not unlock canary or legacy paths.
OWNER_AUTHORIZED_FULL_LIVE_KEY = "T100_V40_OWNER_AUTHORIZED_FULL_LIVE"


def owner_authorized_full_live(env: Mapping[str, str]) -> bool:
    """True only for the exact explicit owner-authorized full-live switch."""
    return env.get(OWNER_AUTHORIZED_FULL_LIVE_KEY) == "true"



@dataclass(frozen=True)
class V40FirstCanaryReadinessEvidence:
    """First real-signal canary gates, deliberately NOT full autonomous gates.

    Actual filled-position stop execution, trailing, and restart behavior are
    what the first live test seeks to measure, so they are not pretended
    already proven. The independent guardian, native attached-SL API contract,
    durable journal and controlled emergency runbook must be verified FIRST.

    Callers must derive these fields from independent evidence. This class
    does not accept environment flags as proof and cannot certify anything.
    """
    code_revision_verified: bool
    frozen_strategy_parity_verified: bool
    immutable_journal_schema_and_grants_verified: bool
    genuine_fresh_one_signal_verified: bool
    current_exact_lot_and_depth_verified: bool
    dedicated_account_flat_and_hedge_verified: bool
    private_short_cross_one_x_verified: bool
    account_open_orders_and_unknown_claims_absent: bool
    native_attached_market_stop_request_contract_reviewed: bool
    post_fill_get_and_journal_reconciliation_reviewed: bool
    independent_nonflat_guardian_live_verified: bool
    durable_incident_alert_delivery_verified: bool
    supervised_emergency_exit_runbook_verified: bool
    operator_explicitly_authorized_first_canary: bool
    # The FIRST production trade is the intended experiment. The operator
    # explicitly accepts not having PRIOR nonflat/native-exit observations
    # and watches the independent guardian and event logs during the trade.
    # This never skips a native stop REQUEST, actual flat-account precheck,
    # exact signal/lot/price cap, order journal, or current guardian fence.
    production_first_trade_observation_waiver: bool = False

    def failures(self) -> tuple[str, ...]:
        names=(
            "code_revision_verified",
            "frozen_strategy_parity_verified",
            "immutable_journal_schema_and_grants_verified",
            "genuine_fresh_one_signal_verified",
            "current_exact_lot_and_depth_verified",
            "dedicated_account_flat_and_hedge_verified",
            "private_short_cross_one_x_verified",
            "account_open_orders_and_unknown_claims_absent",
            "native_attached_market_stop_request_contract_reviewed",
            "post_fill_get_and_journal_reconciliation_reviewed",
            "independent_nonflat_guardian_live_verified",
            "durable_incident_alert_delivery_verified",
            "supervised_emergency_exit_runbook_verified",
            "operator_explicitly_authorized_first_canary",
        )
        # There is no circular prerequisite to demonstrate a real exit
        # before the very first production trade. With the explicit
        # supervised observation waiver, only these two PREEXISTING
        # outcome/notification proofs are deferred to the live trial.
        waived=(
            frozenset({
                "independent_nonflat_guardian_live_verified",
                "durable_incident_alert_delivery_verified",
            })
            if self.production_first_trade_observation_waiver is True
               and self.operator_explicitly_authorized_first_canary is True
            else frozenset()
        )
        return tuple(
            "canary_"+name+"_missing"
            for name in names
            if name not in waived and getattr(self,name) is not True
        )


_PERMIT_SENTINEL = object()


@dataclass(frozen=True, init=False)
class LiveMutationPermit:
    max_position_notional_usdt: Decimal | None
    max_total_notional_usdt: Decimal | None
    max_daily_loss_usdt: Decimal | None
    leverage: int
    scope: str
    signal_id: int | None
    symbol: str | None
    production_trial_accepted: bool
    # Portfolio-only: permits recovery/exit/trim mutations, never a new entry.
    management_only: bool
    # Separately approved first production validation. This is NOT a normal
    # release marker and is issued only with independently bound evidence.
    supervised_validation: bool = False
    # Explicit account-owner risk acceptance carried on the supervised permit.
    # Empty for every normal/canary/legacy permit.
    owner_risk_accepted_unverified_fields: frozenset[str] = frozenset()
    # Explicit account-owner authorization for full real-money V40 operation
    # without a pre-release artifact. Portfolio-scope, supervised permits only.
    owner_authorized_full_live: bool = False
    # In the integrated strategy path, monetary fields are either exact
    # signal-derived amounts (entry) or absent (management); no daily cap.
    strategy_sizing_only: bool = False
    strategy_entry_contracts: Decimal | None = None

    def __init__(
        self,
        *,
        max_position_notional_usdt: Decimal | None,
        max_total_notional_usdt: Decimal | None,
        max_daily_loss_usdt: Decimal | None,
        leverage: int,
        scope: str,
        _sentinel: object,
        signal_id: int | None = None,
        symbol: str | None = None,
        production_trial_accepted: bool = False,
        management_only: bool = False,
        supervised_validation: bool = False,
        owner_risk_accepted_unverified_fields: frozenset[str] = frozenset(),
        owner_authorized_full_live: bool = False,
        strategy_sizing_only: bool = False,
        strategy_entry_contracts: Decimal | None = None,
    ) -> None:
        if _sentinel is not _PERMIT_SENTINEL:
            raise LiveAuthorizationHalted(
                "LIVE_MUTATION_PERMIT_MUST_BE_ISSUED_BY_POLICY"
            )
        object.__setattr__(
            self,
            "max_position_notional_usdt",
            max_position_notional_usdt,
        )
        object.__setattr__(
            self,
            "max_total_notional_usdt",
            max_total_notional_usdt,
        )
        object.__setattr__(
            self,
            "max_daily_loss_usdt",
            max_daily_loss_usdt,
        )
        object.__setattr__(self, "leverage", leverage)
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "signal_id", signal_id)
        object.__setattr__(self, "symbol", symbol)
        object.__setattr__(
            self,"production_trial_accepted",production_trial_accepted,
        )
        object.__setattr__(self, "management_only", management_only)
        object.__setattr__(self, "supervised_validation", supervised_validation)
        object.__setattr__(
            self,
            "owner_risk_accepted_unverified_fields",
            owner_risk_accepted_unverified_fields,
        )
        object.__setattr__(
            self, "owner_authorized_full_live", owner_authorized_full_live,
        )
        object.__setattr__(self, "strategy_sizing_only", strategy_sizing_only)
        object.__setattr__(self, "strategy_entry_contracts", strategy_entry_contracts)


def _positive_permit_amount(value: object) -> bool:
    return type(value) is Decimal and value.is_finite() and value > 0


def _valid_permit_amounts(permit: LiveMutationPermit) -> bool:
    if type(permit.strategy_sizing_only) is not bool:
        return False
    if permit.strategy_sizing_only:
        if (
            permit.scope != V40_PORTFOLIO_SCOPE
            or permit.owner_authorized_full_live is not True
            or permit.supervised_validation is not True
            or permit.max_daily_loss_usdt is not None
        ):
            return False
        if permit.management_only is True:
            return (
                permit.max_position_notional_usdt is None
                and permit.max_total_notional_usdt is None
                and permit.strategy_entry_contracts is None
            )
        return (
            _positive_permit_amount(permit.max_position_notional_usdt)
            and _positive_permit_amount(permit.max_total_notional_usdt)
            and permit.max_position_notional_usdt <= permit.max_total_notional_usdt
            and _positive_permit_amount(permit.strategy_entry_contracts)
        )
    return (
        permit.strategy_entry_contracts is None
        and all(_positive_permit_amount(value) for value in (
            permit.max_position_notional_usdt,
            permit.max_total_notional_usdt, permit.max_daily_loss_usdt,
        ))
        and permit.max_position_notional_usdt <= permit.max_total_notional_usdt
    )


def issue_v40_supervised_canary_permit(
    controls: T100ExecutionControls,
    evidence: V40FirstCanaryReadinessEvidence,
    *, signal_id: int, symbol: str,
) -> LiveMutationPermit:
    """Mint a *signal-bound* first-live-canary permit; not autonomous mode.

    First live trade must not require retrospective successful stop/exit soak.
    It DOES require a separately running position guardian, durable incident
    alerts and operator-reviewed emergency procedure ahead of the attempt.
    No exchange call is made; the transport certification and one-shot
    journal/claim gates are still checked independently at POST.
    """
    import re
    if type(controls) is not T100ExecutionControls:
        raise LiveAuthorizationHalted("V40_CANARY_CONTROLS_INVALID")
    if type(evidence) is not V40FirstCanaryReadinessEvidence:
        raise LiveAuthorizationHalted("V40_CANARY_EVIDENCE_INVALID")
    failures=list(evidence.failures())
    if controls.mode!="live":
        failures.append("execution_mode_not_live")
    failures.extend(controls.readiness_failures())
    if (
        controls.leverage!=1
        or type(signal_id) is not int or signal_id<=0
        or type(symbol) is not str
        or re.fullmatch(r"[A-Z0-9]+_USDT",symbol) is None
        or symbol in ("BTC_USDT","ETH_USDT")
    ):
        failures.append("V40_CANARY_SIGNAL_OR_CROSS_MODE_INVALID")
    budget=Decimal("12.50")
    for key in (
        "max_position_notional_usdt",
        "max_total_notional_usdt",
        "max_daily_loss_usdt",
    ):
        value=getattr(controls,key)
        if (
            type(value) is not Decimal or not value.is_finite()
            or not Decimal(0)<value<=budget
        ):
            failures.append("V40_CANARY_TINY_CAP_INVALID_"+key)
    if failures:
        raise LiveAuthorizationHalted(
            "V40_CANARY_AUTHORIZATION_BLOCKED:"+",".join(dict.fromkeys(failures))
        )
    return LiveMutationPermit(
        max_position_notional_usdt=controls.max_position_notional_usdt,
        max_total_notional_usdt=controls.max_total_notional_usdt,
        max_daily_loss_usdt=controls.max_daily_loss_usdt,
        leverage=1,scope=V40_CANARY_SCOPE,
        signal_id=signal_id,symbol=symbol,
        production_trial_accepted=(
            evidence.production_first_trade_observation_waiver is True
            and evidence.operator_explicitly_authorized_first_canary is True
        ),
        _sentinel=_PERMIT_SENTINEL,
    )


def issue_live_mutation_permit(
    controls: T100ExecutionControls,
    evidence: LivePilotReadinessEvidence,
) -> LiveMutationPermit:
    if not isinstance(controls, T100ExecutionControls):
        raise LiveAuthorizationHalted("LIVE_CONTROLS_INVALID")
    if not isinstance(evidence, LivePilotReadinessEvidence):
        raise LiveAuthorizationHalted("LIVE_READINESS_EVIDENCE_INVALID")

    failures: list[str] = []
    if controls.mode != "live":
        failures.append("execution_mode_not_live")
    failures.extend(controls.readiness_failures())
    failures.extend(evidence.failures())

    if controls.leverage != 1:
        failures.append("tiny_pilot_requires_1x_leverage")
    if (
        controls.max_position_notional_usdt is None
        or controls.max_total_notional_usdt is None
        or controls.max_daily_loss_usdt is None
    ):
        # readiness_failures already reports these, but keep construction
        # impossible even if that method changes later.
        failures.append("live_risk_limits_incomplete")

    if failures:
        raise LiveAuthorizationHalted(
            "LIVE_MUTATION_AUTHORIZATION_BLOCKED:"
            + ",".join(dict.fromkeys(failures))
        )

    return LiveMutationPermit(
        max_position_notional_usdt=controls.max_position_notional_usdt,
        max_total_notional_usdt=controls.max_total_notional_usdt,
        max_daily_loss_usdt=controls.max_daily_loss_usdt,
        leverage=controls.leverage,
        scope="T100_TINY_PILOT",
        _sentinel=_PERMIT_SENTINEL,
    )


def require_live_mutation_permit(
    permit: LiveMutationPermit,
) -> LiveMutationPermit:
    if not isinstance(permit, LiveMutationPermit):
        raise LiveAuthorizationHalted("LIVE_MUTATION_PERMIT_REQUIRED")
    if (
        permit.scope not in ("T100_TINY_PILOT",V40_CANARY_SCOPE,V40_PORTFOLIO_SCOPE)
        or (
            permit.scope != V40_PORTFOLIO_SCOPE and permit.leverage != 1
        )
        or (
            permit.scope == V40_PORTFOLIO_SCOPE
            and (type(permit.leverage) is not int or not 1 <= permit.leverage <= 5)
        )
        or type(permit.production_trial_accepted) is not bool
        or type(permit.management_only) is not bool
        or type(permit.owner_authorized_full_live) is not bool
        or type(permit.owner_risk_accepted_unverified_fields) is not frozenset
        or not (
            permit.owner_risk_accepted_unverified_fields
            <= OWNER_RISK_ACCEPTANCE_FIELDS
        )
        or not _valid_permit_amounts(permit)
    ):
        raise LiveAuthorizationHalted("LIVE_MUTATION_PERMIT_INVALID")
    if permit.scope==V40_CANARY_SCOPE:
        import re
        if (
            any(value>Decimal("12.50") for value in (
                permit.max_position_notional_usdt,
                permit.max_total_notional_usdt,
                permit.max_daily_loss_usdt,
            ))
            or type(permit.signal_id) is not int or permit.signal_id<=0
            or type(permit.symbol) is not str
            or re.fullmatch(r"[A-Z0-9]+_USDT",permit.symbol) is None
            or permit.symbol in ("BTC_USDT","ETH_USDT")
            or permit.management_only is not False
            or permit.owner_risk_accepted_unverified_fields
            or permit.owner_authorized_full_live is not False
        ):
            raise LiveAuthorizationHalted("V40_CANARY_SIGNAL_BOUND_PERMIT_INVALID")
    elif permit.scope==V40_PORTFOLIO_SCOPE:
        import re
        if (
            type(permit.signal_id) is not int or permit.signal_id<=0
            or type(permit.symbol) is not str
            or re.fullmatch(r"[A-Z0-9]+_USDT",permit.symbol) is None
            or permit.symbol in ("BTC_USDT","ETH_USDT")
            or permit.production_trial_accepted is not False
            or type(permit.supervised_validation) is not bool
            or (
                permit.owner_risk_accepted_unverified_fields
                and permit.supervised_validation is not True
            )
            or (
                permit.owner_authorized_full_live
                and (
                    permit.supervised_validation is not True
                    or permit.owner_risk_accepted_unverified_fields
                )
            )
        ):
            raise LiveAuthorizationHalted("V40_PORTFOLIO_SIGNAL_BOUND_PERMIT_INVALID")
    elif (
        permit.signal_id is not None or permit.symbol is not None
        or permit.production_trial_accepted is not False
        or permit.management_only is not False
        or permit.owner_risk_accepted_unverified_fields
        or permit.owner_authorized_full_live is not False
    ):
        raise LiveAuthorizationHalted("LIVE_LEGACY_PERMIT_CANNOT_PIN_CANARY")
    return permit


def require_certified_transport_permit(
    permit: LiveMutationPermit,
) -> LiveMutationPermit:
    """Guard the final transport boundary, independent of caller evidence.

    An offline test can simulate a certified adapter by patching the module
    constant, but normal production remains blocked while the repository's
    status is NOT_IMPLEMENTED. A separately issued supervised-validation permit
    is the sole exception and is checked again here; it never certifies the
    adapter, normal release, leader fencing or current account readiness. The
    supervised permit may carry an explicit owner risk acceptance for listed
    unverified pre-trade attestations; that acceptance is validated by the
    permit policy and is not a certification.
    """
    checked = require_live_mutation_permit(permit)
    if checked.scope==V40_CANARY_SCOPE:
        # The first production integration order is the experiment.
        # Its already-issued signal-bound typed permit explicitly records
        # operator acceptance of unobserved nonflat/alert outcomes.
        # No global code status is changed, so historical canary and the
        # legacy paper portfolio remain exactly as blocked as before.
        if checked.production_trial_accepted is not True and (
            t100_live_guards.LIVE_ADAPTER_STATUS!="V40_CANARY_RESTRICTED"
        ):
            raise LiveAuthorizationHalted("V40_CANARY_ADAPTER_NOT_RELEASED")
    elif checked.scope==V40_PORTFOLIO_SCOPE:
        if checked.supervised_validation is not True:
            if V40_PORTFOLIO_RELEASE_STATUS!="CERTIFIED_LIVE":
                raise LiveAuthorizationHalted("V40_PORTFOLIO_PRODUCTION_RELEASE_NOT_CERTIFIED")
            if t100_live_guards.LIVE_ADAPTER_STATUS!="CERTIFIED":
                raise LiveAuthorizationHalted("V40_PORTFOLIO_EXCHANGE_ADAPTER_NOT_CERTIFIED")
            if t100_live_guards.LIVE_NATIVE_STOP_AMENDMENT_STATUS!="CERTIFIED":
                raise LiveAuthorizationHalted("V40_PORTFOLIO_NATIVE_STOP_NOT_CERTIFIED")
    elif t100_live_guards.LIVE_ADAPTER_STATUS!="CERTIFIED":
        raise LiveAuthorizationHalted("LIVE_ADAPTER_NOT_CERTIFIED")
    return checked


@dataclass(frozen=True)
class V40FourSlotReleaseEvidence:
    """Independent, current, account-specific proofs; never environment flags.

    These Boolean attestations have to be produced by separately reviewed
    signed GET, restricted SQL, cross-margin and native-exit procedures.
    Merely constructing this dataclass does not authenticate any evidence.
    The separate immutable release constant is currently NOT_CERTIFIED.
    """
    full_strategy_108_trade_parity_verified: bool
    genuine_stage2_ordering_and_candidate_selection_verified: bool
    full_account_signed_get_ownership_verified: bool
    fresh_guardian_unlatched_and_outbox_clear: bool
    exact_native_market_stop_lifecycle_verified: bool
    current_contract_lots_ticks_and_liquidity_verified: bool
    recovered_four_slot_immutable_journal_and_fence_verified: bool
    independent_current_cross_margin_tiers_verified: bool
    live_liquidation_survival_through_sl75_verified: bool
    current_exchange_api_key_trade_scope_verified: bool
    per_position_trailing_and_delayed_exit_verified: bool
    stop_amendment_terminal_reconciliation_verified: bool
    four_slot_positive_close_and_funding_reconciliation_verified: bool
    emergency_exit_and_orphan_position_recovery_verified: bool
    independent_live_release_review_verified: bool
    operator_authorized_exact_full_portfolio_trial: bool
    observed_equity_usdt: Decimal
    projected_gross_notional_after_entry_usdt: Decimal
    projected_open_position_count_after_entry: int
    modeled_sl75_stress_collateral_surplus_usdt: Decimal
    # An independently obtained exact-lot leverage review is REQUIRED for
    # any four-slot permit. This is only nominal initial-margin feasibility,
    # and cannot substitute for the SL75 liquidation stress proof above.
    exchange_leverage_plan: "V40CrossLeveragePlan | None" = None
    # Additional gross-exposure checks need historical strategy sizing
    # parity, not a hidden reduction to tiny pilot notional caps.
    supervised_first_full_portfolio_validation: bool = False
    native_attached_market_stop_request_contract_reviewed: bool = False
    # Explicit owner acceptance of the listed unverified attestations. Only
    # honored together with the supervised-trial and operator-authorization
    # booleans above; never a blanket waiver.
    owner_risk_accepted_unverified_fields: frozenset[str] = frozenset()

    def failures(self) -> tuple[str, ...]:
        names=(
            "full_strategy_108_trade_parity_verified",
            "genuine_stage2_ordering_and_candidate_selection_verified",
            "full_account_signed_get_ownership_verified",
            "fresh_guardian_unlatched_and_outbox_clear",
            "exact_native_market_stop_lifecycle_verified",
            "current_contract_lots_ticks_and_liquidity_verified",
            "recovered_four_slot_immutable_journal_and_fence_verified",
            "independent_current_cross_margin_tiers_verified",
            "live_liquidation_survival_through_sl75_verified",
            "current_exchange_api_key_trade_scope_verified",
            "per_position_trailing_and_delayed_exit_verified",
            "stop_amendment_terminal_reconciliation_verified",
            "four_slot_positive_close_and_funding_reconciliation_verified",
            "emergency_exit_and_orphan_position_recovery_verified",
            "independent_live_release_review_verified",
            "operator_authorized_exact_full_portfolio_trial",
            "native_attached_market_stop_request_contract_reviewed",
        )
        deferred_outcomes=frozenset()
        if (
            self.supervised_first_full_portfolio_validation is True
            and self.operator_authorized_exact_full_portfolio_trial is True
        ):
            accepted = (
                self.owner_risk_accepted_unverified_fields
                if type(self.owner_risk_accepted_unverified_fields) is frozenset
                else frozenset()
            )
            deferred_outcomes=frozenset({
                "exact_native_market_stop_lifecycle_verified",
                "live_liquidation_survival_through_sl75_verified",
                "per_position_trailing_and_delayed_exit_verified",
                "stop_amendment_terminal_reconciliation_verified",
                "four_slot_positive_close_and_funding_reconciliation_verified",
            }) | (accepted & OWNER_RISK_ACCEPTANCE_FIELDS)
        return tuple(
            name for name in names
            if name not in deferred_outcomes and getattr(self,name) is not True
        )


@dataclass(frozen=True)
class V40FourSlotManagementEvidence:
    """Fresh signal-bound proof for risk-reducing management of an open lot.

    Unlike entry issuance this deliberately has no initial-margin plan: a
    close, delayed cover, stop amendment or risk trim must not become
    impossible merely because available initial margin is exhausted. The
    resulting permit is marked ``management_only`` and the executor rejects
    it for entries. Every Boolean still requires independently collected
    evidence; constructing this dataclass is not itself proof.
    """
    full_account_signed_get_ownership_verified: bool
    fresh_guardian_unlatched_and_outbox_clear: bool
    exact_native_market_stop_lifecycle_verified: bool
    recovered_four_slot_immutable_journal_and_fence_verified: bool
    current_exchange_api_key_trade_scope_verified: bool
    per_position_trailing_and_delayed_exit_verified: bool
    stop_amendment_terminal_reconciliation_verified: bool
    four_slot_positive_close_and_funding_reconciliation_verified: bool
    emergency_exit_and_orphan_position_recovery_verified: bool
    independent_live_release_review_verified: bool
    operator_authorized_exact_full_portfolio_trial: bool
    logical_position_and_signal_verified: bool
    risk_reducing_management_only_verified: bool
    observed_open_position_count: int
    supervised_first_full_portfolio_validation: bool = False
    native_attached_market_stop_request_contract_reviewed: bool = False
    # Explicit owner acceptance of the listed unverified attestations. Only
    # honored together with the supervised-trial and operator-authorization
    # booleans above; never a blanket waiver.
    owner_risk_accepted_unverified_fields: frozenset[str] = frozenset()

    def failures(self) -> tuple[str, ...]:
        names = (
            "full_account_signed_get_ownership_verified",
            "fresh_guardian_unlatched_and_outbox_clear",
            "exact_native_market_stop_lifecycle_verified",
            "recovered_four_slot_immutable_journal_and_fence_verified",
            "current_exchange_api_key_trade_scope_verified",
            "per_position_trailing_and_delayed_exit_verified",
            "stop_amendment_terminal_reconciliation_verified",
            "four_slot_positive_close_and_funding_reconciliation_verified",
            "emergency_exit_and_orphan_position_recovery_verified",
            "independent_live_release_review_verified",
            "operator_authorized_exact_full_portfolio_trial",
            "logical_position_and_signal_verified",
            "risk_reducing_management_only_verified",
            "native_attached_market_stop_request_contract_reviewed",
        )
        deferred_outcomes=frozenset()
        if (
            self.supervised_first_full_portfolio_validation is True
            and self.operator_authorized_exact_full_portfolio_trial is True
        ):
            accepted = (
                self.owner_risk_accepted_unverified_fields
                if type(self.owner_risk_accepted_unverified_fields) is frozenset
                else frozenset()
            )
            deferred_outcomes=frozenset({
                "exact_native_market_stop_lifecycle_verified",
                "per_position_trailing_and_delayed_exit_verified",
                "stop_amendment_terminal_reconciliation_verified",
                "four_slot_positive_close_and_funding_reconciliation_verified",
            }) | (accepted & OWNER_RISK_ACCEPTANCE_FIELDS)
        return tuple(
            name for name in names
            if name not in deferred_outcomes and getattr(self, name) is not True
        )


def issue_v40_four_slot_management_permit(
    controls: T100ExecutionControls,
    evidence: V40FourSlotManagementEvidence,
    *, signal_id: int, symbol: str,
) -> LiveMutationPermit:
    """Issue a signal-bound permit that cannot open new portfolio exposure."""
    import re
    if type(controls) is not T100ExecutionControls:
        raise LiveAuthorizationHalted("V40_PORTFOLIO_CONTROLS_INVALID")
    if type(evidence) is not V40FourSlotManagementEvidence:
        raise LiveAuthorizationHalted("V40_PORTFOLIO_MANAGEMENT_EVIDENCE_INVALID")
    problems = list(evidence.failures())
    problems.extend(controls.readiness_failures())
    if controls.mode != "live":
        problems.append("live_execution_mode_required")
    if (
        type(signal_id) is not int or signal_id <= 0
        or type(symbol) is not str
        or re.fullmatch(r"[A-Z0-9]+_USDT", symbol) is None
        or symbol in ("BTC_USDT", "ETH_USDT")
        or type(evidence.observed_open_position_count) is not int
        or not 1 <= evidence.observed_open_position_count <= 4
    ):
        problems.append("exact_open_logical_position_invalid")
    if problems:
        raise LiveAuthorizationHalted(
            "V40_PORTFOLIO_MANAGEMENT_BLOCKED:" + ",".join(dict.fromkeys(problems))
        )
    if not evidence.supervised_first_full_portfolio_validation:
        if V40_PORTFOLIO_RELEASE_STATUS != "CERTIFIED_LIVE":
            raise LiveAuthorizationHalted("V40_PORTFOLIO_SEPARATE_PRODUCTION_RELEASE_REQUIRED")
        if (
            t100_live_guards.LIVE_ADAPTER_STATUS != "CERTIFIED"
            or t100_live_guards.LIVE_NATIVE_STOP_AMENDMENT_STATUS != "CERTIFIED"
        ):
            raise LiveAuthorizationHalted("V40_PORTFOLIO_TRANSPORT_AND_STOP_RELEASE_REQUIRED")
    permit = LiveMutationPermit(
        max_position_notional_usdt=controls.max_position_notional_usdt,
        max_total_notional_usdt=controls.max_total_notional_usdt,
        max_daily_loss_usdt=controls.max_daily_loss_usdt,
        leverage=controls.leverage,
        scope=V40_PORTFOLIO_SCOPE,
        signal_id=signal_id,
        symbol=symbol,
        production_trial_accepted=False,
        management_only=True,
        supervised_validation=evidence.supervised_first_full_portfolio_validation,
        owner_risk_accepted_unverified_fields=(
            evidence.owner_risk_accepted_unverified_fields
        ),
        _sentinel=_PERMIT_SENTINEL,
    )
    return require_certified_transport_permit(permit)


@dataclass(frozen=True)
class V40FourSlotEmergencyRecoveryEvidence:
    """Evidence for a risk-reducing REVIEW close, not recovery certification.

    Ordinary management intentionally excludes REVIEW rows and additionally
    requires the completed-recovery attestation. That would make an actual
    emergency close impossible before recovery has already completed. This
    separate evidence type keeps every current runtime safeguard but does not
    demand the outcome the bounded action is intended to establish.
    """
    full_account_signed_get_ownership_verified: bool
    fresh_guardian_unlatched_and_outbox_clear: bool
    recovered_four_slot_immutable_journal_and_fence_verified: bool
    current_exchange_api_key_trade_scope_verified: bool
    operator_authorized_exact_full_portfolio_trial: bool
    emergency_recovery_target_and_approval_verified: bool
    risk_reducing_management_only_verified: bool = True
    supervised_first_full_portfolio_validation: bool = True

    def failures(self) -> tuple[str, ...]:
        return tuple(
            name for name in (
                "full_account_signed_get_ownership_verified",
                "fresh_guardian_unlatched_and_outbox_clear",
                "recovered_four_slot_immutable_journal_and_fence_verified",
                "current_exchange_api_key_trade_scope_verified",
                "operator_authorized_exact_full_portfolio_trial",
                "emergency_recovery_target_and_approval_verified",
                "risk_reducing_management_only_verified",
                "supervised_first_full_portfolio_validation",
            ) if getattr(self, name) is not True
        )


def issue_v40_four_slot_emergency_recovery_permit(
    controls: T100ExecutionControls,
    evidence: V40FourSlotEmergencyRecoveryEvidence,
    *, signal_id: int, symbol: str,
    owner_authorized_full_live: bool = False,
) -> LiveMutationPermit:
    """Issue a management-only REVIEW recovery permit, never an entry permit."""
    import re
    if type(controls) is not T100ExecutionControls:
        raise LiveAuthorizationHalted("V40_PORTFOLIO_CONTROLS_INVALID")
    if type(evidence) is not V40FourSlotEmergencyRecoveryEvidence:
        raise LiveAuthorizationHalted("V40_EMERGENCY_RECOVERY_EVIDENCE_INVALID")
    problems = list(evidence.failures())
    problems.extend(controls.readiness_failures(allow_strategy_sizing=owner_authorized_full_live is True))
    if controls.mode != "live":
        problems.append("live_execution_mode_required")
    if (
        type(signal_id) is not int or signal_id <= 0
        or type(symbol) is not str
        or re.fullmatch(r"[A-Z0-9]+_USDT", symbol) is None
        or symbol in ("BTC_USDT", "ETH_USDT")
    ):
        problems.append("exact_emergency_recovery_target_invalid")
    if problems:
        raise LiveAuthorizationHalted(
            "V40_EMERGENCY_RECOVERY_BLOCKED:" + ",".join(dict.fromkeys(problems))
        )
    # Supervised validation remains mandatory for this bounded path. This is
    # not a normal release, an emergency-outcome certificate or an adapter
    # certification; the final transport check is still applied.
    permit = LiveMutationPermit(
        max_position_notional_usdt=controls.max_position_notional_usdt,
        max_total_notional_usdt=controls.max_total_notional_usdt,
        max_daily_loss_usdt=controls.max_daily_loss_usdt,
        leverage=controls.leverage,
        scope=V40_PORTFOLIO_SCOPE,
        signal_id=signal_id,
        symbol=symbol,
        production_trial_accepted=False,
        management_only=True,
        supervised_validation=True,
        owner_authorized_full_live=owner_authorized_full_live,
        strategy_sizing_only=controls.strategy_sizing_only,
        _sentinel=_PERMIT_SENTINEL,
    )
    return require_certified_transport_permit(permit)


def issue_v40_four_slot_portfolio_permit(
    controls: T100ExecutionControls,
    evidence: V40FourSlotReleaseEvidence,
    *, signal_id: int, symbol: str,
) -> LiveMutationPermit:
    """Fail-closed signal-bound four-slot permit issuance, not pilot promotion.

    A passed mathematical shock is not sufficient: require explicit positive
    authenticated exchange liquidation/maintenance-tier evidence. Do not
    silently downsize the historical strategy. Issuance additionally requires
    a separately approved production release switch.
    """
    import re
    if type(controls) is not T100ExecutionControls:
        raise LiveAuthorizationHalted("V40_PORTFOLIO_CONTROLS_INVALID")
    if type(evidence) is not V40FourSlotReleaseEvidence:
        raise LiveAuthorizationHalted("V40_PORTFOLIO_EVIDENCE_INVALID")
    problems=list(evidence.failures())
    problems.extend(controls.readiness_failures())
    if controls.mode!="live":
        problems.append("live_execution_mode_required")
    if (
        type(signal_id) is not int or signal_id<=0
        or type(symbol) is not str
        or re.fullmatch(r"[A-Z0-9]+_USDT",symbol) is None
        or symbol in ("BTC_USDT","ETH_USDT")
    ):
        problems.append("exact_live_candidate_invalid")
    if (
        type(evidence.projected_open_position_count_after_entry) is not int
        or not 1<=evidence.projected_open_position_count_after_entry<=4
    ):
        problems.append("four_slot_occupancy_invalid")
    equity=evidence.observed_equity_usdt
    gross=evidence.projected_gross_notional_after_entry_usdt
    surplus=evidence.modeled_sl75_stress_collateral_surplus_usdt
    if any(type(v) is not Decimal or not v.is_finite() for v in (equity,gross,surplus)):
        problems.append("cross_margin_numbers_invalid")
    elif equity<=0 or gross<=0 or surplus<=0:
        problems.append("cross_margin_sl75_not_survivable")
    else:
        # Necessary, never sufficient: actual MEXC exchange borrowing/margin
        # capacity and liquidation tiers need independent authenticated proof.
        if gross>equity*controls.leverage:
            problems.append("cross_margin_gross_exceeds_leverage_capacity")
        if (
            type(controls.max_total_notional_usdt) is Decimal
            and gross>controls.max_total_notional_usdt
        ):
            problems.append("portfolio_cap_below_exact_strategy_gross")
        if (
            type(controls.max_daily_loss_usdt) is Decimal
            and controls.max_daily_loss_usdt>equity
        ):
            problems.append("daily_loss_cap_exceeds_collateral")
    if (
        type(controls.max_position_notional_usdt) is not Decimal
        or type(controls.max_total_notional_usdt) is not Decimal
        or type(controls.max_daily_loss_usdt) is not Decimal
    ):
        problems.append("exact_live_limits_required")
    from app.t100_v40_exchange_leverage_plan import (
        V40CrossLeveragePlan, STATUS_FEASIBLE,
    )
    leverage_plan=evidence.exchange_leverage_plan
    if (
        type(leverage_plan) is not V40CrossLeveragePlan
        or leverage_plan.status!=STATUS_FEASIBLE
        or leverage_plan.signal_id!=signal_id
        or leverage_plan.symbol!=symbol
        or leverage_plan.selected_exchange_cross_leverage!=controls.leverage
        or leverage_plan.portfolio_gross_after_entry_usdt!=gross
        or leverage_plan.observed_equity_usdt!=equity
        or leverage_plan.nominal_initial_margin_fits is not True
        or leverage_plan.frozen_strategy_notional_unchanged is not True
        or leverage_plan.account_observations_verified is not True
        or leverage_plan.liquidation_or_stop_survival_certified is not False
        or leverage_plan.live_change_allowed is not False
        or leverage_plan.live_authorization is not False
        or leverage_plan.mexc_posts!=0
        or leverage_plan.database_writes!=0
    ):
        problems.append("exact_frozen_notional_exchange_leverage_unverified")
    if problems:
        raise LiveAuthorizationHalted(
            "V40_PORTFOLIO_RELEASE_BLOCKED:"+",".join(dict.fromkeys(problems))
        )
    if not evidence.supervised_first_full_portfolio_validation:
        if V40_PORTFOLIO_RELEASE_STATUS!="CERTIFIED_LIVE":
            raise LiveAuthorizationHalted("V40_PORTFOLIO_SEPARATE_PRODUCTION_RELEASE_REQUIRED")
        if (
            t100_live_guards.LIVE_ADAPTER_STATUS!="CERTIFIED"
            or t100_live_guards.LIVE_NATIVE_STOP_AMENDMENT_STATUS!="CERTIFIED"
        ):
            raise LiveAuthorizationHalted("V40_PORTFOLIO_TRANSPORT_AND_STOP_RELEASE_REQUIRED")
    permit=LiveMutationPermit(
        max_position_notional_usdt=controls.max_position_notional_usdt,
        max_total_notional_usdt=controls.max_total_notional_usdt,
        max_daily_loss_usdt=controls.max_daily_loss_usdt,
        leverage=controls.leverage,
        scope=V40_PORTFOLIO_SCOPE,
        signal_id=signal_id,
        symbol=symbol,
        production_trial_accepted=False,
        supervised_validation=evidence.supervised_first_full_portfolio_validation,
        owner_risk_accepted_unverified_fields=(
            evidence.owner_risk_accepted_unverified_fields
        ),
        _sentinel=_PERMIT_SENTINEL,
    )
    return require_certified_transport_permit(permit)


@dataclass(frozen=True)
class V40OwnerAuthorizedEntryEvidence:
    """Runtime evidence for explicit owner-authorized full live entry.

    This path intentionally does not require a pre-release artifact, an
    independent-reviewer attestation, approved signal IDs, a model surplus or a
    release certification. It still requires the current runtime account,
    guardian, key, journal/fence, contract/liquidity and exact-lot leverage-plan
    evidence plus the operator's live controls and caps.
    """
    full_account_signed_get_ownership_verified: bool
    fresh_guardian_unlatched_and_outbox_clear: bool
    current_exchange_api_key_trade_scope_verified: bool
    recovered_four_slot_immutable_journal_and_fence_verified: bool
    current_contract_lots_ticks_and_liquidity_verified: bool
    owner_authorized_full_live: bool
    projected_open_position_count_after_entry: int
    exchange_leverage_plan: "V40CrossLeveragePlan | None" = None
    strategy_entry_contracts: Decimal | None = None

    def failures(self) -> tuple[str, ...]:
        names = (
            "full_account_signed_get_ownership_verified",
            "fresh_guardian_unlatched_and_outbox_clear",
            "current_exchange_api_key_trade_scope_verified",
            "recovered_four_slot_immutable_journal_and_fence_verified",
            "current_contract_lots_ticks_and_liquidity_verified",
            "owner_authorized_full_live",
        )
        return tuple(
            name for name in names if getattr(self, name) is not True
        )


@dataclass(frozen=True)
class V40OwnerAuthorizedManagementEvidence:
    """Runtime evidence for explicit owner-authorized full live management."""
    full_account_signed_get_ownership_verified: bool
    fresh_guardian_unlatched_and_outbox_clear: bool
    current_exchange_api_key_trade_scope_verified: bool
    recovered_four_slot_immutable_journal_and_fence_verified: bool
    logical_position_and_signal_verified: bool
    risk_reducing_management_only_verified: bool
    observed_open_position_count: int
    owner_authorized_full_live: bool

    def failures(self) -> tuple[str, ...]:
        names = (
            "full_account_signed_get_ownership_verified",
            "fresh_guardian_unlatched_and_outbox_clear",
            "current_exchange_api_key_trade_scope_verified",
            "recovered_four_slot_immutable_journal_and_fence_verified",
            "logical_position_and_signal_verified",
            "risk_reducing_management_only_verified",
            "owner_authorized_full_live",
        )
        return tuple(
            name for name in names if getattr(self, name) is not True
        )


def issue_v40_owner_authorized_portfolio_permit(
    controls: T100ExecutionControls,
    evidence: V40OwnerAuthorizedEntryEvidence,
    *, signal_id: int, symbol: str,
) -> LiveMutationPermit:
    """Issue an owner-authorized full-strategy entry permit without an artifact.

    Keeps the live operator controls, four-slot occupancy bound, exact frozen
    CROSS leverage plan, account equity/caps and gross capacity checks. The
    three repository release constants remain untouched; this permit uses the
    existing supervised transport exception and is explicitly marked
    ``owner_authorized_full_live``.
    """
    import re
    if type(controls) is not T100ExecutionControls:
        raise LiveAuthorizationHalted("V40_PORTFOLIO_CONTROLS_INVALID")
    if type(evidence) is not V40OwnerAuthorizedEntryEvidence:
        raise LiveAuthorizationHalted("V40_OWNER_AUTHORIZED_EVIDENCE_INVALID")
    problems = list(evidence.failures())
    problems.extend(controls.readiness_failures(allow_strategy_sizing=True))
    if controls.mode != "live":
        problems.append("live_execution_mode_required")
    if (
        type(signal_id) is not int or signal_id <= 0
        or type(symbol) is not str
        or re.fullmatch(r"[A-Z0-9]+_USDT", symbol) is None
        or symbol in ("BTC_USDT", "ETH_USDT")
    ):
        problems.append("exact_live_candidate_invalid")
    if (
        type(evidence.projected_open_position_count_after_entry) is not int
        or not 1 <= evidence.projected_open_position_count_after_entry <= 4
    ):
        problems.append("four_slot_occupancy_invalid")
    if controls.strategy_sizing_only:
        if not _positive_permit_amount(evidence.strategy_entry_contracts):
            problems.append("exact_strategy_contract_quantity_required")
    elif (
        type(controls.max_position_notional_usdt) is not Decimal
        or type(controls.max_total_notional_usdt) is not Decimal
        or type(controls.max_daily_loss_usdt) is not Decimal
    ):
        problems.append("exact_live_limits_required")
    from app.t100_v40_exchange_leverage_plan import (
        STATUS_FEASIBLE, V40CrossLeveragePlan,
    )
    leverage_plan = evidence.exchange_leverage_plan
    if (
        type(leverage_plan) is not V40CrossLeveragePlan
        or leverage_plan.status != STATUS_FEASIBLE
        or leverage_plan.signal_id != signal_id
        or leverage_plan.symbol != symbol
        or leverage_plan.selected_exchange_cross_leverage != controls.leverage
        or leverage_plan.nominal_initial_margin_fits is not True
        or leverage_plan.frozen_strategy_notional_unchanged is not True
        or leverage_plan.account_observations_verified is not True
        or leverage_plan.liquidation_or_stop_survival_certified is not False
        or leverage_plan.live_change_allowed is not False
        or leverage_plan.live_authorization is not False
        or leverage_plan.mexc_posts != 0
        or leverage_plan.database_writes != 0
    ):
        problems.append("exact_frozen_notional_exchange_leverage_unverified")
    else:
        equity = leverage_plan.observed_equity_usdt
        gross = leverage_plan.portfolio_gross_after_entry_usdt
        if any(
            type(value) is not Decimal or not value.is_finite()
            for value in (equity, gross)
        ):
            problems.append("cross_margin_numbers_invalid")
        elif equity <= 0 or gross <= 0:
            problems.append("cross_margin_equity_or_gross_invalid")
        else:
            if gross > equity * controls.leverage:
                problems.append("cross_margin_gross_exceeds_leverage_capacity")
            if controls.strategy_sizing_only and (
                not _positive_permit_amount(leverage_plan.exact_order_notional_usdt)
                or leverage_plan.exact_order_notional_usdt > gross
            ):
                problems.append("exact_strategy_order_notional_invalid")
            if (
                not controls.strategy_sizing_only
                and type(controls.max_total_notional_usdt) is Decimal
                and gross > controls.max_total_notional_usdt
            ):
                problems.append("portfolio_cap_below_exact_strategy_gross")
            if (
                not controls.strategy_sizing_only
                and type(controls.max_daily_loss_usdt) is Decimal
                and controls.max_daily_loss_usdt > equity
            ):
                problems.append("daily_loss_cap_exceeds_collateral")
    if problems:
        raise LiveAuthorizationHalted(
            "V40_OWNER_AUTHORIZED_LIVE_BLOCKED:"
            + ",".join(dict.fromkeys(problems))
        )
    permit = LiveMutationPermit(
        max_position_notional_usdt=(
            leverage_plan.exact_order_notional_usdt if controls.strategy_sizing_only
            else controls.max_position_notional_usdt
        ),
        max_total_notional_usdt=(
            leverage_plan.portfolio_gross_after_entry_usdt if controls.strategy_sizing_only
            else controls.max_total_notional_usdt
        ),
        max_daily_loss_usdt=controls.max_daily_loss_usdt,
        leverage=controls.leverage,
        scope=V40_PORTFOLIO_SCOPE,
        signal_id=signal_id,
        symbol=symbol,
        production_trial_accepted=False,
        supervised_validation=True,
        owner_authorized_full_live=True,
        strategy_sizing_only=controls.strategy_sizing_only,
        strategy_entry_contracts=evidence.strategy_entry_contracts if controls.strategy_sizing_only else None,
        _sentinel=_PERMIT_SENTINEL,
    )
    return require_certified_transport_permit(permit)


def issue_v40_owner_authorized_management_permit(
    controls: T100ExecutionControls,
    evidence: V40OwnerAuthorizedManagementEvidence,
    *, signal_id: int, symbol: str,
) -> LiveMutationPermit:
    """Issue an owner-authorized full-live management-only permit."""
    import re
    if type(controls) is not T100ExecutionControls:
        raise LiveAuthorizationHalted("V40_PORTFOLIO_CONTROLS_INVALID")
    if type(evidence) is not V40OwnerAuthorizedManagementEvidence:
        raise LiveAuthorizationHalted(
            "V40_OWNER_AUTHORIZED_MANAGEMENT_EVIDENCE_INVALID"
        )
    problems = list(evidence.failures())
    problems.extend(controls.readiness_failures(allow_strategy_sizing=True))
    if controls.mode != "live":
        problems.append("live_execution_mode_required")
    if (
        type(signal_id) is not int or signal_id <= 0
        or type(symbol) is not str
        or re.fullmatch(r"[A-Z0-9]+_USDT", symbol) is None
        or symbol in ("BTC_USDT", "ETH_USDT")
        or type(evidence.observed_open_position_count) is not int
        or not 1 <= evidence.observed_open_position_count <= 4
    ):
        problems.append("exact_open_logical_position_invalid")
    if problems:
        raise LiveAuthorizationHalted(
            "V40_OWNER_AUTHORIZED_MANAGEMENT_BLOCKED:"
            + ",".join(dict.fromkeys(problems))
        )
    permit = LiveMutationPermit(
        max_position_notional_usdt=controls.max_position_notional_usdt,
        max_total_notional_usdt=controls.max_total_notional_usdt,
        max_daily_loss_usdt=controls.max_daily_loss_usdt,
        leverage=controls.leverage,
        scope=V40_PORTFOLIO_SCOPE,
        signal_id=signal_id,
        symbol=symbol,
        production_trial_accepted=False,
        management_only=True,
        supervised_validation=True,
        owner_authorized_full_live=True,
        strategy_sizing_only=controls.strategy_sizing_only,
        _sentinel=_PERMIT_SENTINEL,
    )
    return require_certified_transport_permit(permit)
