"""Per-order MEXC leverage and CROSS-margin policy for V40 entries.

MEXC's futures ``POST /api/v1/private/order/create`` accepts ``leverage`` and
requires it when opening a position, together with ``openType=2`` (CROSS) and
``positionMode=1`` (Hedge Mode).  In contrast, the signed
``GET /api/v1/private/position/leverage`` endpoint reports the account's
*currently configured* leverage/margin preference for a symbol.  An unopened
contract can therefore report a default 1x preference even when the opening
order itself is valid at the configured strategy leverage (3x).

This pure policy separates the two facts:

* current configured leverage is observed but never required to equal the
  order leverage;
* contract/risk limits must independently prove that the configured leverage
  and CROSS margin are supported;
* the order itself must carry the explicit configured leverage,
  ``openType=2`` and ``positionMode=1``.

No account setting is changed, no lot is resized, and no order is sent here.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

STATUS_EVIDENCE_INCOMPLETE = "V40_APP_ACCOUNT_LEVERAGE_EVIDENCE_INCOMPLETE"
STATUS_CONTRACT_LEVERAGE_UNSUPPORTED = "V40_APP_CONTRACT_LEVERAGE_UNSUPPORTED"
STATUS_CONTRACT_CROSS_MARGIN_UNSUPPORTED = (
    "V40_APP_CONTRACT_CROSS_MARGIN_UNSUPPORTED"
)

CROSS_OPEN_TYPE = 2
HEDGE_POSITION_MODE = 1
CROSS_POSITION_OPEN_TYPES = (2, 3)


class V40EntryLeveragePolicyHalted(ValueError):
    """Fixed nonsecret policy error; no venue payload or credential text."""


@dataclass(frozen=True)
class V40EntryLeverageAssessment:
    """Result of validating one candidate's per-order leverage/Cross inputs."""

    configured_leverage: int
    status: str | None = None
    contract_max_cross_leverage: int | None = None
    account_max_cross_leverage: int | None = None
    contract_cross_verified: bool = False
    observed_configured_leverage: int | None = None
    observed_configured_open_type: int | None = None
    leverage_tiers_verified: bool = False
    order_leverage: int | None = None
    order_open_type: int = CROSS_OPEN_TYPE
    order_position_mode: int = HEDGE_POSITION_MODE

    @property
    def feasible(self) -> bool:
        return self.status is None


def _is_int(value: object) -> bool:
    return type(value) is int


def assess_v40_entry_leverage(
    *,
    configured_leverage: int,
    contract_row: Any,
    leverage_short_row: Any,
    risk_short_row: Any,
) -> V40EntryLeverageAssessment:
    """Assess explicit order leverage against current MEXC contract limits.

    The current configured leverage reported by ``position/leverage`` is
    recorded for diagnostics only.  The opening order sends
    ``configured_leverage`` explicitly; therefore a default 1x preference on
    an unopened contract is not a rejection condition.  A venue that does not
    support the configured leverage or CROSS margin fails closed before any
    permit request or POST.
    """
    if not _is_int(configured_leverage) or not 1 <= configured_leverage <= 125:
        raise V40EntryLeveragePolicyHalted(
            "V40_ENTRY_LEVERAGE_CONFIGURED_INVALID"
        )
    if type(contract_row) is not dict:
        return V40EntryLeverageAssessment(
            configured_leverage=configured_leverage,
            status=STATUS_EVIDENCE_INCOMPLETE,
        )

    position_open_type = contract_row.get("positionOpenType")
    max_leverage = contract_row.get("maxLeverage")
    country_max = contract_row.get("countryConfigContractMaxLeverage")
    min_leverage = contract_row.get("minLeverage", 1)
    if (
        not _is_int(position_open_type)
        or not _is_int(max_leverage)
        or max_leverage < 1
        or not _is_int(country_max)
        or country_max < 0
        or not _is_int(min_leverage)
        or min_leverage < 1
        or min_leverage > max_leverage
    ):
        return V40EntryLeverageAssessment(
            configured_leverage=configured_leverage,
            status=STATUS_EVIDENCE_INCOMPLETE,
        )

    contract_ceiling = min(
        max_leverage,
        country_max if country_max > 0 else max_leverage,
    )

    if type(leverage_short_row) is not dict or type(risk_short_row) is not dict:
        return V40EntryLeverageAssessment(
            configured_leverage=configured_leverage,
            contract_max_cross_leverage=contract_ceiling,
            status=STATUS_EVIDENCE_INCOMPLETE,
        )
    if (
        leverage_short_row.get("positionType") != 2
        or risk_short_row.get("positionType") != 2
        or not _is_int(leverage_short_row.get("maxLeverageView"))
        or leverage_short_row["maxLeverageView"] < 1
        or not _is_int(leverage_short_row.get("leverage"))
        or not 1 <= leverage_short_row["leverage"] <= 1000
        or not _is_int(leverage_short_row.get("openType"))
        or leverage_short_row["openType"] not in (1, 2)
        or not _is_int(risk_short_row.get("maxLeverage"))
        or risk_short_row["maxLeverage"] < 1
        or not _is_int(risk_short_row.get("level"))
        or risk_short_row["level"] < 1
        or "openType" in risk_short_row and (
            not _is_int(risk_short_row.get("openType"))
            or risk_short_row["openType"] not in (1, 2)
        )
    ):
        return V40EntryLeverageAssessment(
            configured_leverage=configured_leverage,
            contract_max_cross_leverage=contract_ceiling,
            status=STATUS_EVIDENCE_INCOMPLETE,
        )

    account_ceiling = min(
        leverage_short_row["maxLeverageView"],
        risk_short_row["maxLeverage"],
    )
    observed_configured_leverage = leverage_short_row["leverage"]
    observed_configured_open_type = leverage_short_row["openType"]

    # Contract availability is authoritative for margin mode.  The order
    # explicitly sends openType=2/CROSS and positionMode=1/Hedge; an account
    # preference that is still isolated/default does not make Cross
    # unavailable on a contract that supports it.
    if position_open_type not in CROSS_POSITION_OPEN_TYPES:
        return V40EntryLeverageAssessment(
            configured_leverage=configured_leverage,
            contract_max_cross_leverage=contract_ceiling,
            account_max_cross_leverage=account_ceiling,
            contract_cross_verified=False,
            observed_configured_leverage=observed_configured_leverage,
            observed_configured_open_type=observed_configured_open_type,
            status=STATUS_CONTRACT_CROSS_MARGIN_UNSUPPORTED,
        )
    if not min_leverage <= configured_leverage <= contract_ceiling:
        return V40EntryLeverageAssessment(
            configured_leverage=configured_leverage,
            contract_max_cross_leverage=contract_ceiling,
            account_max_cross_leverage=account_ceiling,
            contract_cross_verified=True,
            observed_configured_leverage=observed_configured_leverage,
            observed_configured_open_type=observed_configured_open_type,
            status=STATUS_CONTRACT_LEVERAGE_UNSUPPORTED,
        )
    return V40EntryLeverageAssessment(
        configured_leverage=configured_leverage,
        contract_max_cross_leverage=contract_ceiling,
        account_max_cross_leverage=account_ceiling,
        contract_cross_verified=True,
        observed_configured_leverage=observed_configured_leverage,
        observed_configured_open_type=observed_configured_open_type,
        leverage_tiers_verified=True,
        order_leverage=configured_leverage,
        order_open_type=CROSS_OPEN_TYPE,
        order_position_mode=HEDGE_POSITION_MODE,
    )
