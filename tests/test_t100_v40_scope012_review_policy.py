from dataclasses import replace

import pytest

from app.t100_v40_scope012_review_policy import (
    HistoricalReview, assess_historical_review, EXPECTED_SCOPE,
    EXPECTED_CODE, EXPECTED_CRITICALS, EXPECTED_DATES,
)


def evidence():
    return HistoricalReview(
        "1"*64, "2"*64, "3"*64, "4"*64, ("5"*64, "6"*64),
        True, True, False, True,
    )


def facts():
    return dict(
        scope=EXPECTED_SCOPE,
        critical_events=tuple((seq, EXPECTED_CODE, stamp, True)
                              for seq, stamp in zip(EXPECTED_CRITICALS, EXPECTED_DATES)),
        pending_incidents=0, current_account_verified=True,
        current_inventory_flat=True, current_ledger_empty=True,
        current_guardian_healthy=True, observation_fresh=True,
        unexpected_activity=False,
    )


def test_reviewed_limited_history_can_close_historical_review_not_trading_gate():
    report = assess_historical_review(evidence(), **facts())
    assert report.historical_review_complete
    assert report.operationally_recovered
    assert not report.historical_absence_certified
    assert not report.critical_latch_cleared
    assert not report.entry_allowed
    assert not report.live_authorization
    assert report.mexc_posts == 0


@pytest.mark.parametrize("key,value", [
    ("scope", "bad"), ("pending_incidents", 1),
    ("current_account_verified", False), ("current_inventory_flat", False),
    ("current_ledger_empty", False), ("current_guardian_healthy", False),
    ("observation_fresh", False), ("unexpected_activity", True),
])
def test_current_uncertainty_or_activity_prevents_review(key, value):
    data = facts()
    data[key] = value
    assert not assess_historical_review(evidence(), **data).historical_review_complete


def test_new_critical_event_or_missing_delivery_prevents_review():
    data = facts()
    events = data["critical_events"]
    data["critical_events"] = events + ((50, EXPECTED_CODE, EXPECTED_DATES[1], True),)
    assert not assess_historical_review(evidence(), **data).historical_review_complete
    data["critical_events"] = (events[0], (*events[1][:3], False))
    assert not assess_historical_review(evidence(), **data).historical_review_complete


@pytest.mark.parametrize("change", [
    {"owner_review_approved": False},
    {"no_order_trade_position_records_reported": False},
    {"no_in_window_stop_activity_visible": False},
    {"order_export_sha256": "0"*64},
    {"diagnostic_hashes": ("1"*64, "6"*64)},
])
def test_missing_evidence_or_approval_prevents_review(change):
    assert not assess_historical_review(replace(evidence(), **change), **facts()).historical_review_complete
