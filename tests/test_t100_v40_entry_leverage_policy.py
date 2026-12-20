"""Per-order MEXC leverage policy and opening-order payload regressions.

No network, database or real credential is used.  These tests pin documented
MEXC semantics: order/create takes explicit leverage plus openType=2 (Cross)
and positionMode=1 (Hedge), while GET position/leverage reports the current
account preference that may still be an unopened contract's default 1x.
"""
from decimal import Decimal as D

import pytest

from app.mexc_trade import MexcTradeRejected
from app.t100_v40_entry_leverage_policy import (
    CROSS_OPEN_TYPE,
    HEDGE_POSITION_MODE,
    STATUS_CONTRACT_CROSS_MARGIN_UNSUPPORTED,
    STATUS_CONTRACT_LEVERAGE_UNSUPPORTED,
    STATUS_EVIDENCE_INCOMPLETE,
    V40EntryLeveragePolicyHalted,
    assess_v40_entry_leverage,
)
from app.t100_v40_logical_position_executor import (
    OPEN_LONG_SIDE,
    OPEN_SHORT_SIDE,
    V40LogicalPositionExecutorHalted,
    build_v40_entry_order_payload,
)


def contract(**overrides):
    row = {
        "symbol": "TAKE_USDT",
        "positionOpenType": 3,
        "minLeverage": 1,
        "maxLeverage": 50,
        "countryConfigContractMaxLeverage": 0,
    }
    row.update(overrides)
    return row


def leverage_row(**overrides):
    row = {
        "symbol": "TAKE_USDT", "positionType": 2, "openType": 2,
        "leverage": 3, "maxLeverageView": 50,
    }
    row.update(overrides)
    return row


def risk_row(**overrides):
    row = {
        "symbol": "TAKE_USDT", "positionType": 2, "openType": 2,
        "leverage": 3, "level": 1, "maxLeverage": 50, "maxVol": 10900,
    }
    row.update(overrides)
    return row


def assess(**overrides):
    values = dict(
        configured_leverage=3,
        contract_row=contract(),
        leverage_short_row=leverage_row(),
        risk_short_row=risk_row(),
    )
    values.update(overrides)
    return assess_v40_entry_leverage(**values)


@pytest.mark.parametrize("symbol", ["TAKE_USDT", "NOT_USDT"])
def test_unopened_default_1x_contract_accepts_explicit_3x_order(symbol):
    result = assess(
        contract_row=contract(symbol=symbol),
        leverage_short_row=leverage_row(symbol=symbol, leverage=1),
        risk_short_row=risk_row(symbol=symbol, leverage=1),
    )
    assert result.feasible is True
    assert result.status is None
    assert result.order_leverage == 3
    assert result.order_open_type == CROSS_OPEN_TYPE == 2
    assert result.order_position_mode == HEDGE_POSITION_MODE == 1
    assert result.observed_configured_leverage == 1
    assert result.observed_configured_open_type == 2
    assert result.contract_cross_verified is True
    assert result.leverage_tiers_verified is True
    assert result.contract_max_cross_leverage == 50
    assert result.account_max_cross_leverage == 50


@pytest.mark.parametrize("observed_leverage", [1, 2, 5, 20])
def test_current_configured_leverage_is_observed_not_required_to_match(
    observed_leverage,
):
    result = assess(leverage_short_row=leverage_row(leverage=observed_leverage))
    assert result.feasible is True
    assert result.order_leverage == 3
    assert result.observed_configured_leverage == observed_leverage


def test_current_isolated_preference_does_not_override_contract_cross_support():
    result = assess(
        contract_row=contract(positionOpenType=2),
        leverage_short_row=leverage_row(openType=1, leverage=1),
        risk_short_row=risk_row(openType=1, leverage=1),
    )
    assert result.feasible is True
    assert result.contract_cross_verified is True
    assert result.order_open_type == 2


@pytest.mark.parametrize("field,value", [
    ("maxLeverage", 2),
    ("countryConfigContractMaxLeverage", 2),
    ("minLeverage", 4),
])
def test_contract_without_configured_3x_fails_closed(field, value):
    result = assess(contract_row=contract(**{field: value}))
    assert result.status == STATUS_CONTRACT_LEVERAGE_UNSUPPORTED
    assert result.order_leverage is None
    assert not result.feasible


@pytest.mark.parametrize("open_type", [1, None, 4, "3", True])
def test_contract_without_cross_margin_fails_closed(open_type):
    result = assess(contract_row=contract(positionOpenType=open_type))
    assert result.status in (
        STATUS_CONTRACT_CROSS_MARGIN_UNSUPPORTED,
        STATUS_EVIDENCE_INCOMPLETE,
    )
    assert result.order_leverage is None


def test_position_open_type_three_supports_cross():
    assert assess(contract_row=contract(positionOpenType=3)).feasible is True
    assert assess(contract_row=contract(positionOpenType=2)).feasible is True


@pytest.mark.parametrize("changed", [
    dict(contract_row=None),
    dict(contract_row=contract(maxLeverage="50")),
    dict(contract_row=contract(countryConfigContractMaxLeverage=None)),
    dict(contract_row=contract(minLeverage=0)),
    dict(leverage_short_row=leverage_row(positionType=1)),
    dict(leverage_short_row=leverage_row(maxLeverageView=None)),
    dict(leverage_short_row=leverage_row(leverage=0)),
    dict(leverage_short_row=leverage_row(openType=3)),
    dict(risk_short_row=risk_row(positionType=1)),
    dict(risk_short_row=risk_row(maxLeverage=0)),
    dict(risk_short_row=risk_row(level=0)),
    dict(risk_short_row=risk_row(openType=3)),
])
def test_malformed_or_incomplete_evidence_fails_closed(changed):
    result = assess(**changed)
    assert result.status == STATUS_EVIDENCE_INCOMPLETE
    assert result.order_leverage is None


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "3", 126])
def test_invalid_configured_leverage_is_rejected(bad):
    with pytest.raises(
        V40EntryLeveragePolicyHalted, match="CONFIGURED_INVALID",
    ):
        assess(configured_leverage=bad)


def test_account_tier_ceiling_is_observed_for_margin_plan_not_silently_substituted():
    result = assess(
        leverage_short_row=leverage_row(maxLeverageView=2),
        risk_short_row=risk_row(maxLeverage=2),
    )
    # Contract supports 3x, but the account tier leaves the exact-lot plan to
    # reject/substitute nothing; the order leverage is never lowered silently.
    assert result.feasible is True
    assert result.account_max_cross_leverage == 2
    assert result.order_leverage == 3


def test_payload_uses_explicit_leverage_cross_and_hedge_for_short_and_long():
    for side, expected in ((OPEN_SHORT_SIDE, 3), (OPEN_LONG_SIDE, 1)):
        payload = build_v40_entry_order_payload(
            symbol="TAKE_USDT", reference_price=D("0.05"),
            contracts=D("29"), leverage=3, side=side,
            external_oid="v40e1045c1", stop_price=D("0.0875"),
        )
        assert payload == {
            "symbol": "TAKE_USDT",
            "price": "0.05",
            "vol": "29",
            "leverage": 3,
            "side": expected,
            "type": 5,
            "openType": 2,
            "positionMode": 1,
            "externalOid": "v40e1045c1",
            "stopLossPrice": "0.0875",
            "lossTrend": 1,
        }


@pytest.mark.parametrize("change,match", [
    (dict(side=2), "SIDE_INVALID"),
    (dict(side=4), "SIDE_INVALID"),
    (dict(leverage=0), "LEVERAGE_INVALID"),
    (dict(leverage=126), "LEVERAGE_INVALID"),
    (dict(leverage=True), "LEVERAGE_INVALID"),
    (dict(contracts=D("0")), "ORDER_INVALID"),
    (dict(stop_price=D("NaN")), "ORDER_INVALID"),
])
def test_payload_rejects_invalid_order_parameters(change, match):
    values = dict(
        symbol="TAKE_USDT", reference_price=D("0.05"),
        contracts=D("29"), leverage=3, side=OPEN_SHORT_SIDE,
        external_oid="v40e1045c1", stop_price=D("0.0875"),
    )
    values.update(change)
    with pytest.raises(V40LogicalPositionExecutorHalted, match=match):
        build_v40_entry_order_payload(**values)


def test_explicit_mexc_rejection_is_typed_with_bounded_api_code():
    error = MexcTradeRejected("MEXC private POST rejected: 2018", api_code=2018)
    assert error.api_code == 2018 and isinstance(error, Exception)
