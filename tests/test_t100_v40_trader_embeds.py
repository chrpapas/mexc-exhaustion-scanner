"""Offline tests for the private trader notification embeds and routing.

Notification-only: no exchange, database or Discord transport is touched.
"""
from __future__ import annotations

from decimal import Decimal as D

import pytest

from app.t100_v40_notification_routing import portfolio_route
from app.t100_v40_portfolio_application import portfolio_notice
from app.t100_v40_trader_embeds import build_notice

SEVERITY_COLORS = {"info", "success", "warning", "critical", "error"}


def fields(msg):
    return {f["name"]: f["value"] for f in msg.fields}


def entry_payload(**overrides):
    base = {
        "signal_id": 41, "symbol": "ALPHA_USDT", "direction": "SHORT",
        "margin_mode": "CROSS", "leverage": 3, "reference_price": "100",
        "order_contracts": "50", "contract_size": "1",
        "notional": "5000", "estimated_initial_margin": "1666.666666",
        "stop": "175", "child_count": 3, "child_contracts": "17:17:16",
        "slots_in_use": 2, "slots_after_entry": 3, "observed_at_s": 1798000000,
        "status": "PROTECTED_ENTRY_VERIFIED",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. Entry notifications
# ---------------------------------------------------------------------------

def test_entry_embed_carries_plan_and_order_facts():
    msg = portfolio_notice("entry_plan_observed", entry_payload(
        filled_contracts="50", avg_fill_price="99.99"))
    assert msg.title == "Entry | ALPHA_USDT"
    assert msg.severity == "success"
    assert "https://futures.mexc.com/exchange/ALPHA_USDT" in msg.description
    assert "not an instruction" in msg.description
    assert "reserved zero-fill attempt" in msg.description
    f = fields(msg)
    assert f["Signal ID"] == "41"
    assert f["Execution status"] == "Successful - entry filled and native stop protection verified"
    assert f["Direction"] == "Open Short"
    assert f["Order type"] == "Market"
    assert f["Position mode"] == "Hedge"
    assert f["Margin mode"] == "CROSS"
    assert f["Leverage"] == "3"
    assert f["Order input method"] == "By Quantity"
    assert f["Order input unit"] == "Cont."
    assert f["Intended contracts"] == "50"
    assert f["Filled contracts"] == "50"
    assert f["Remaining intended contracts"] == "0"
    assert f["Contract size"] == "1"
    assert f["Equivalent token quantity"] == "50"
    assert f["Estimated initial margin (USDT)"] == "1666.666666"
    assert f["Leveraged position value (USDT)"] == "5000"
    assert f["Reference price (USDT)"] == "100"
    assert f["Actual average fill price (USDT)"] == "99.99"
    assert f["Stop-loss price"] == "175"
    assert f["Take-profit"] == "not configured"
    assert f["Required child orders"] == "3"
    assert f["Child order quantities (Cont.)"] == "17:17:16"
    assert f["Portfolio slots occupied"] == "2/4"
    assert f["Slots after entry"] == "3/4"
    assert f["Manual replacement reservation"] == "not reserved"


def test_entry_embed_marks_missing_fill_values_unavailable():
    msg = portfolio_notice("entry_plan_observed", entry_payload())
    f = fields(msg)
    assert f["Filled contracts"] == "unavailable"
    assert f["Remaining intended contracts"] == "unavailable"
    assert f["Actual average fill price (USDT)"] == "unavailable"


def test_entry_embed_shows_reservation_and_expiry():
    msg = portfolio_notice("entry_plan_observed", entry_payload(
        status="NO_FILL_RECONCILED", reservation_status="RESERVED_ZERO_FILL",
        reservation_expires_at_s=1798002000))
    f = fields(msg)
    assert msg.severity == "info"
    assert "Confirmed zero fill" in f["Execution status"]
    assert "RESERVED_ZERO_FILL - expires " in f["Manual replacement reservation"]
    assert "2026" in f["Manual replacement reservation"]


@pytest.mark.parametrize("status,severity,phrase", [
    ("PROTECTED_ENTRY_VERIFIED", "success", "Successful"),
    ("NO_FILL_RECONCILED", "info", "Confirmed zero fill"),
    ("OUTCOME_UNCERTAIN_RECONCILE", "warning", "Uncertain"),
    ("NO_ENTRY_PERMIT", "info", "Not admitted"),
    ("NOT_AUTHORIZED_OR_UNVERIFIED", "warning", "Pending"),
])
def test_entry_status_never_confuses_uncertain_with_zero_fill(status, severity, phrase):
    msg = portfolio_notice("entry_plan_observed", entry_payload(status=status))
    assert msg.severity == severity
    assert phrase in fields(msg)["Execution status"]


# ---------------------------------------------------------------------------
# 2. Exit notifications
# ---------------------------------------------------------------------------

def exit_payload(status="V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED", **overrides):
    base = {
        "logical": "v40l41", "symbol": "ALPHA_USDT", "position_id": "1000",
        "state": "CLOSING", "stop": "85.5", "filled_contracts": "16",
        "hold_contracts": "34", "status": status,
        "original_contracts": "50", "intended_close_contracts": "16",
        "closed_contracts": "16", "remaining_contracts": "34",
        "venue_hold_contracts": "34", "children_posted": "1",
        "order_post_may_have_occurred": False,
    }
    base.update(overrides)
    return base


def test_partial_exit_embed():
    msg = portfolio_notice("V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED",
                           exit_payload())
    assert msg.title == "Exit | ALPHA_USDT"
    assert msg.severity == "warning"
    f = fields(msg)
    assert "https://futures.mexc.com/exchange/ALPHA_USDT" in msg.description
    assert f["Position ID"] == "1000"
    assert f["Action"] == "Close Short"
    assert f["Order type"] == "Market"
    assert f["Original position contracts"] == "50"
    assert f["Intended closing contracts"] == "16"
    assert f["Already closed contracts"] == "16"
    assert f["Remaining intended closing contracts"] == "34"
    assert f["Current verified venue position (Cont.)"] == "34"
    assert f["Percent of current position intended to close"] == "32.0000%"
    assert f["Full or partial"] == "Partial exit"
    assert f["Expected residual position (Cont.)"] == "34"
    assert f["Existing native stop status"] == "native stop 85.5"
    assert "Automated child orders posted: 1" in f["Outstanding automated order status"]


def test_full_exit_embed():
    msg = portfolio_notice("V40_LOGICAL_TRAIL_CROSSED_EXIT_CLOSED_SLOT_RELEASED",
                           exit_payload(status="V40_LOGICAL_TRAIL_CROSSED_EXIT_CLOSED_SLOT_RELEASED",
                                        state="CLOSED", hold_contracts="0",
                                        remaining_contracts="0", venue_hold_contracts="0"))
    assert msg.severity == "success"
    f = fields(msg)
    assert f["Full or partial"] == "Full exit"
    assert f["Expected residual position (Cont.)"] == "0"


def test_outstanding_uncertain_order_is_never_a_zero_fill():
    msg = portfolio_notice("V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY", exit_payload(
        status="V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY", state="REVIEW",
        order_post_may_have_occurred=True))
    assert msg.severity == "warning"
    assert "Uncertain" in msg.description
    assert "Outstanding automated order - outcome uncertain" in fields(msg)[
        "Outstanding automated order status"]


def test_confirmed_rejected_order_is_red_and_explicit():
    msg = portfolio_notice("V40_LOGICAL_CHILD_POST_REJECTED_NO_RETRY", exit_payload(
        status="V40_LOGICAL_CHILD_POST_REJECTED_NO_RETRY", state="REVIEW"))
    assert msg.severity == "error"
    assert "Confirmed rejected" in msg.description


# ---------------------------------------------------------------------------
# 3. Stop-loss and trailing notifications
# ---------------------------------------------------------------------------

def test_stop_amendment_embed():
    msg = portfolio_notice("V40_LOGICAL_TRAILING_STATE_ADVANCED", {
        "logical": "v40l41", "symbol": "ALPHA_USDT", "position_id": "1000",
        "status": "V40_LOGICAL_TRAILING_STATE_ADVANCED",
        "previous_stop": "175", "stop": "85.5", "verified_stop": "85.5",
        "protected_contracts": "50", "trail_armed": True, "best_profit_pct": "14.99",
    })
    assert msg.title == "Stop-loss update | ALPHA_USDT"
    assert msg.severity == "success"
    f = fields(msg)
    assert f["Previous stop-loss price"] == "175"
    assert f["Intended new stop-loss price"] == "85.5"
    assert f["Actual verified exchange stop-loss price"] == "85.5"
    assert f["Trigger price type"] == "lossTrend 1 (as posted)"
    assert f["Protected contracts"] == "50"
    assert f["Trailing activation status"] == "armed"
    assert f["Best recorded profit"] == "14.99%"
    assert "succeeded" in f["Amendment outcome"]


def test_native_stop_fill_embed():
    msg = portfolio_notice("native_stop_fill", {
        "logical": "v40l41", "symbol": "ALPHA_USDT", "position_id": "1000",
        "order_id": "1010", "filled_contracts": "16", "fill_price": "85.11",
        "filled_at_ms": 1798000000000,
    })
    assert msg.severity == "success"
    assert "Native stop triggered" in msg.title
    f = fields(msg)
    assert f["Position ID"] == "1000"
    assert f["Closed contracts"] == "16"
    assert f["Stop fill price (USDT)"] == "85.11"
    assert f["Exchange order ID"] == "1010"


# ---------------------------------------------------------------------------
# 4. Accounting notifications
# ---------------------------------------------------------------------------

def accounting_payload(**overrides):
    base = {
        "logical": "v40l41", "symbol": "ALPHA_USDT", "status": "V40_ACCOUNTING_FINAL_RECORDED",
        "entry_contracts": "50", "entry_price": "100", "closed_contracts": "50",
        "close_avg_price": "85.11", "realised_usdt": "744.5", "fees_usdt": "1.2",
        "funding_usdt": "-0.1", "closed_at_ms": 1798005600000,
        "leverage": "3", "slots_in_use": "0", "duration_s": "900",
    }
    base.update(overrides)
    return base


def test_accounting_embed_reports_recorded_values_only():
    msg = portfolio_notice("accounting_finalized", accounting_payload())
    assert msg.severity == "info"
    f = fields(msg)
    assert f["Execution"] == "Automated execution"
    assert f["Entry average price (USDT)"] == "100"
    assert f["Exit average price (USDT)"] == "85.11"
    assert f["Entry contracts"] == "50"
    assert f["Closed contracts"] == "50"
    assert f["Gross realized PnL (USDT)"] == "744.5"
    assert f["Trading fees (USDT)"] == "1.2"
    assert f["Funding payments (USDT)"] == "-0.1"
    assert f["Net realized PnL (USDT)"] == "743.4"
    assert f["Leverage"] == "3"
    assert f["Trade duration (s)"] == "900"
    assert f["Occupied portfolio slots"] == "0"
    assert f["Initial margin (USDT)"] == "unavailable"
    assert f["Net return on initial margin"] == "unavailable"
    assert f["Exit reason"] == "unavailable"
    assert f["Account equity (USDT)"] == "unavailable"


def test_accounting_manual_execution_label():
    msg = portfolio_notice("accounting_finalized", accounting_payload(manual=True))
    assert fields(msg)["Execution"] == "Manual execution"


# ---------------------------------------------------------------------------
# 5. Manual intervention notifications
# ---------------------------------------------------------------------------

def manual_payload(status, **overrides):
    base = {"signal_id": 41, "symbol": "ALPHA_USDT", "status": status}
    base.update(overrides)
    return base


@pytest.mark.parametrize("status,severity,label", [
    ("RESERVED_ZERO_FILL", "info", "Manual replacement reservation created"),
    ("ADOPTED_PROTECTED", "success", "Manual entry adopted into the protected ledger"),
    ("EXTERNAL_PARTIAL_CLOSE_JOURNALED", "success", "Manual partial exit reconciled and journaled"),
    ("EXTERNAL_FULL_CLOSE_JOURNALED", "success", "Manual full exit reconciled and journaled"),
    ("ALREADY_ADOPTED", "info", "Manual entry already adopted - no duplicate journal"),
])
def test_manual_success_notices(status, severity, label):
    msg = portfolio_notice("manual_reconciled", manual_payload(
        status, position_id="1000", contracts="50", stop_price="175",
        reservation_expires_at_s=1798002000))
    assert msg.severity == severity
    assert label in msg.description
    assert fields(msg)["Token"] == "ALPHA_USDT"


def test_manual_not_reconciled_carries_exact_reason_and_routes_to_errors():
    msg = portfolio_notice("manual_reconciled", manual_payload(
        "exit_unverified:MANUAL_STOP_HISTORY_UNSTABLE", position_id="1000"))
    assert msg.severity == "error"
    assert "Not reconciled" in msg.description
    assert "MANUAL_STOP_HISTORY_UNSTABLE" in msg.description
    assert portfolio_route("manual_reconciled",
                           {"status": "exit_unverified:MANUAL_STOP_HISTORY_UNSTABLE"}) == "errors"


def test_manual_unverified_adoption_reason_and_route():
    msg = portfolio_notice("manual_reconciled", manual_payload(
        "UNVERIFIED_MANUAL_DEAL_IDENTITY_OR_TIME_INVALID"))
    assert msg.severity == "error"
    assert "MANUAL_DEAL_IDENTITY_OR_TIME_INVALID" in msg.description
    assert portfolio_route("manual_reconciled",
                           {"status": "UNVERIFIED_X"}) == "errors"


def test_reserve_failure_is_confirmed_failure_not_zero_fill():
    msg = portfolio_notice("manual_reconciled", manual_payload("RESERVE_FAILED:MANUAL_RESERVATION_EXPIRED"))
    assert msg.severity == "error"
    assert "MANUAL_RESERVATION_EXPIRED" in msg.description
    assert "zero fill" not in msg.description.lower()


def test_manual_success_stays_in_trader_channel():
    assert portfolio_route("manual_reconciled", {"status": "ADOPTED_PROTECTED"}) == "trader"
    assert portfolio_route("manual_reconciled",
                           {"status": "EXTERNAL_FULL_CLOSE_JOURNALED"}) == "trader"


def test_reservation_expired_notice():
    msg = portfolio_notice("manual_reservation_expired", {
        "signal_id": 41, "symbol": "ALPHA_USDT", "contracts": "50",
        "stop_price": "175", "reservation_expires_at_s": 1798002000,
    })
    assert msg.severity == "info"
    assert "expired without being adopted" in msg.description
    f = fields(msg)
    assert f["Reserved contracts"] == "50"
    assert "2026" in f["Expired at (UTC)"]


# ---------------------------------------------------------------------------
# Presentation, safety and isolation
# ---------------------------------------------------------------------------

def test_builder_never_raises_on_garbage():
    for kind, payload in [
        (None, {}), ("entry_plan_observed", {"status": object()}), ("", []),
        ("manual_reconciled", {"status": "x" * 400}), ("accounting_finalized", {"symbol": 7}),
        ("V40_LOGICAL_WEIRD_NEW_KIND", {"field": "https://secret.example/@everyone"}),
    ]:
        msg = build_notice(kind, payload)
        assert msg.title
        assert msg.description
        assert msg.severity in SEVERITY_COLORS


def test_private_notices_are_never_public_signal_notices():
    payload = entry_payload()
    msg = portfolio_notice("entry_plan_observed", payload)
    assert not msg.key.startswith("v40-public-signal-")
    assert "PRIVATE_TIER" not in msg.description  # nothing beyond plan facts


def test_status_lines_are_embeds_not_comma_codes():
    msg = portfolio_notice("V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED", exit_payload())
    assert "=" not in msg.description
    assert ", " not in msg.title


def test_halt_and_skip_embeds_are_labelled():
    halt = portfolio_notice("halt", {"code": "V40_APP_MANAGEMENT_HALT"})
    assert halt.severity == "error"
    assert "V40_APP_MANAGEMENT_HALT" in halt.description
    skip = portfolio_notice("signal_skipped", {
        "signal_id": 42, "symbol": "ALPHA_USDT", "status": "V40_APP_FOUR_SLOTS_OCCUPIED"})
    assert skip.severity == "info"
    assert "V40_APP_FOUR_SLOTS_OCCUPIED" in skip.description


# ---------------------------------------------------------------------------
# TEST ONLY sample embed drill
# ---------------------------------------------------------------------------

def test_sample_notice_list_and_payloads_match():
    from app.t100_v40_sample_embeds import _payloads, sample_notices
    notices = sample_notices()
    assert len(notices) == 7
    assert [label for _, label in notices] == [
        "Entry", "Failed entry", "Exit", "Failed exit", "Stop amendment",
        "Manual reconciliation", "Final accounting",
    ]
    assert len(_payloads()) == 7


def test_sample_embeds_are_marked_test_only_and_use_sample_identity():
    from app.t100_v40_sample_embeds import _payloads, label_notice
    from app.t100_v40_trader_embeds import build_notice
    for kind, payload in _payloads():
        notice = label_notice(kind, "Entry", build_notice(kind, payload))
        assert notice.title.startswith("TEST ONLY - ")
        assert "no exchange order was placed" in notice.description
        rendered = str(notice)
        assert "999999" in rendered          # sample signal identity
        assert "SAMPLE_USDT" in rendered
        if payload.get("position_id"):
            assert "99999999" in rendered    # sample position identity


@pytest.mark.asyncio
async def test_sample_embed_drill_routes_without_exchange_or_database(monkeypatch):
    from app.t100_v40_sample_embeds import send_sample_embeds
    sent = []

    async def fake_send(env, route, notice):
        sent.append((route, notice))
        return True

    monkeypatch.setattr("app.t100_v40_notification_routing.send_routed", fake_send)
    results = await send_sample_embeds({})
    assert len(results) == 7
    assert all("delivered" in r for r in results)
    assert all(notice.title.startswith("TEST ONLY - ") for _, notice in sent)
    routes = [route for route, _ in sent]
    assert "trader" in routes
    assert "errors" in routes  # failed exit and uncertain entry go to errors


@pytest.mark.asyncio
async def test_sample_embed_drill_never_raises_without_webhooks():
    from app.t100_v40_sample_embeds import send_sample_embeds
    results = await send_sample_embeds({})
    assert len(results) == 7
    assert all("not_delivered" in r for r in results)

