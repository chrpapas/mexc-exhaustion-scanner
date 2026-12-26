"""Offline regression: no exchange or database mutations."""
from decimal import Decimal as D
from types import SimpleNamespace
import pytest

from app.t100_live_execution import EntryIntent
from app.t100_v40_manual_intervention import (
    entry_plan_snapshot, entry_observation_status, unowned_inventory_observations,
)
from app.t100_v40_notification_routing import portfolio_route, private_fields
from app.t100_v40_portfolio_application import portfolio_notice


def inputs():
    intent = EntryIntent.build(signal_id=41, symbol="ALPHA_USDT", reference_price="100",
                              notional_usdt="5000", contract_size="1", volume_step="1",
                              min_volume="1", max_volume="100", price_tick="0.01")
    plan = SimpleNamespace(required_initial_margin_usdt=D("5000") / 3,
                           exact_order_notional_usdt=D("5000"),
                           selected_exchange_cross_leverage=3, signal_id=41,
                           symbol="ALPHA_USDT")
    return intent, plan


def test_exact_plan_uses_original_intent_without_resizing():
    intent, plan = inputs()
    observed = entry_plan_snapshot(intent, plan, children=[D(20), D(20), D(10)],
                                  contract_size=D(1), leverage=3, slots_in_use=2,
                                  observed_at_s=1798000000)
    assert observed["order_contracts"] == "50"
    assert D(observed["stop"]) == D(175)
    assert D(observed["notional"]) == D(5000)
    assert observed["slots_after_entry"] == 3
    assert D(observed["estimated_initial_margin"]) == plan.required_initial_margin_usdt
    assert observed["child_contracts"] == ["20", "20", "10"]
    msg = portfolio_notice("entry_plan_observed", {**observed, "status": "NO_ENTRY_PERMIT"})
    assert "not an instruction" in msg.description
    assert "Manual adoption is not implemented" in msg.description
    assert portfolio_route("entry_plan_observed", observed) == "trader"


@pytest.mark.parametrize("children,slots", [([D(49)], 0), ([D(50)], 4), ([D(51)], 1)])
def test_inconsistent_plan_rejected(children, slots):
    intent, plan = inputs()
    with pytest.raises(ValueError):
        entry_plan_snapshot(intent, plan, children=children, contract_size=D(1),
                            leverage=3, slots_in_use=slots, observed_at_s=1798000000)


@pytest.mark.parametrize("status,posted,expected", [
    ("V40_APP_ENTRY_OPENED", True, "PROTECTED_ENTRY_VERIFIED"),
    ("V40_APP_ENTRY_NOT_FILLED", True, "NO_FILL_RECONCILED"),
    ("V40_APP_ENTRY_HALT", False, "OUTCOME_UNCERTAIN_RECONCILE"),
    ("V40_APP_OPERATOR_REVIEW_REQUIRED", True, "OUTCOME_UNCERTAIN_RECONCILE"),
    ("V40_APP_ENTRY_PERMIT_UNAVAILABLE", False, "NO_ENTRY_PERMIT"),
    ("V40_APP_VOL30_SKIP", False, "NOT_AUTHORIZED_OR_UNVERIFIED"),
])
def test_outcome_never_confuses_unknown_with_no_fill(status, posted, expected):
    assert entry_observation_status(status, posted) == expected


def test_unowned_observation_never_labels_position_as_adopted():
    rows = [{"symbol": "ALPHA_USDT"}]
    positions = [{"symbol": "ALPHA_USDT", "positionId": 10},
                 {"symbol": "BETA_USDT", "positionId": 11, "holdVol": "2",
                  "holdAvgPrice": "99", "leverage": 3, "positionType": 2, "openType": 2}]
    stops = [{"symbol": "BETA_USDT", "positionId": 11, "state": 1}]
    observed = unowned_inventory_observations(rows, positions, stops)
    assert len(observed) == 1
    assert observed[0]["symbol"] == "BETA_USDT"
    assert observed[0]["observed_stop_count"] == 1
    assert observed[0]["status"] == "UNOWNED_POSITION_RECONCILIATION_REQUIRED"
    assert portfolio_route("manual_inventory_observed", observed[0]) == "errors"
    assert private_fields({"api_key": "secret", "order_contracts": "12"}) == {"order_contracts": "12"}
