"""TEST ONLY sample trader embeds (notification-only; no orders, no ledger).

Gated by ``T100_V40_SAMPLE_EMBEDS_ONCE=true``: on startup the application
builds and sends seven clearly labelled TEST ONLY embeds through the exact
production routing (portfolio_route + send_routed) so the operator can verify
Discord webhook delivery and channel routing end-to-end.

Nothing here touches the exchange or the database, posts no order, and never
changes a trading record or decision. The sample identities (signal 999999,
position 99999999, SAMPLE_USDT) do not exist in production.
"""
from __future__ import annotations

import re
from typing import Any, Mapping

_SYMBOL = re.compile(r"[A-Z0-9]{1,30}_USDT\Z")

SAMPLE_SYMBOL = "SAMPLE_USDT"
SAMPLE_SIGNAL = 999999
SAMPLE_POSITION = "99999999"


def _plan(status: str, **extra: Any) -> dict[str, Any]:
    """One frozen TEST plan; values are sample-only placeholders."""
    payload: dict[str, Any] = {
        "signal_id": SAMPLE_SIGNAL, "symbol": SAMPLE_SYMBOL,
        "direction": "SHORT", "margin_mode": "CROSS", "leverage": 3,
        "reference_price": "100", "order_contracts": "50", "contract_size": "1",
        "notional": "5000", "estimated_initial_margin": "1666.666666",
        "stop": "175", "child_count": 3, "child_contracts": "17:17:16",
        "slots_in_use": 2, "slots_after_entry": 3,
        "observed_at_s": 1798000000, "status": status,
    }
    payload.update(extra)
    return payload


def _outcome(status: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "logical": "v40l999999", "symbol": SAMPLE_SYMBOL,
        "position_id": SAMPLE_POSITION, "state": "OPEN",
        "stop": "175", "filled_contracts": "16", "hold_contracts": "34",
        "status": status,
        "original_contracts": "50", "intended_close_contracts": "16",
        "closed_contracts": "16", "remaining_contracts": "34",
        "venue_hold_contracts": "34", "children_posted": "1",
        "order_post_may_have_occurred": False,
    }
    payload.update(extra)
    return payload


def sample_notices() -> list[tuple[str, str]]:
    """(kind, title-label) pairs for the seven TEST ONLY embeds."""
    return [
        ("entry_plan_observed", "Entry"),
        ("entry_plan_observed", "Failed entry"),
        ("V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED", "Exit"),
        ("V40_LOGICAL_NORMAL_EXIT_STOPS_NOT_CANCELLED", "Failed exit"),
        ("V40_LOGICAL_TRAILING_STATE_ADVANCED", "Stop amendment"),
        ("manual_reconciled", "Manual reconciliation"),
        ("accounting_finalized", "Final accounting"),
    ]


def _payloads() -> list[tuple[str, dict[str, Any]]]:
    entry_ok = _plan("PROTECTED_ENTRY_VERIFIED", filled_contracts="50",
                     avg_fill_price="99.99")
    entry_failed = _plan("OUTCOME_UNCERTAIN_RECONCILE")
    exit_ok = _outcome("V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED")
    exit_failed = _outcome(
        "V40_LOGICAL_NORMAL_EXIT_STOPS_NOT_CANCELLED", state="REVIEW",
    )
    stop = {
        "logical": "v40l999999", "symbol": SAMPLE_SYMBOL,
        "position_id": SAMPLE_POSITION,
        "status": "V40_LOGICAL_TRAILING_STATE_ADVANCED",
        "previous_stop": "175", "stop": "85.5", "verified_stop": "85.5",
        "protected_contracts": "50", "trail_armed": True, "best_profit_pct": "14.99",
    }
    manual = {
        "signal_id": SAMPLE_SIGNAL, "symbol": SAMPLE_SYMBOL,
        "position_id": SAMPLE_POSITION, "status": "ADOPTED_PROTECTED",
        "contracts": "50", "stop_price": "175",
        "reservation_expires_at_s": 1798002000,
    }
    accounting = {
        "logical": "v40l999999", "symbol": SAMPLE_SYMBOL,
        "status": "V40_ACCOUNTING_FINAL_RECORDED",
        "entry_contracts": "50", "entry_price": "100", "closed_contracts": "50",
        "close_avg_price": "85.11", "realised_usdt": "744.5", "fees_usdt": "1.2",
        "funding_usdt": "-0.1", "closed_at_ms": 1798005600000,
        "leverage": "3", "slots_in_use": "0", "duration_s": "900",
    }
    return [
        ("entry_plan_observed", entry_ok),
        ("entry_plan_observed", entry_failed),
        ("V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED", exit_ok),
        ("V40_LOGICAL_NORMAL_EXIT_STOPS_NOT_CANCELLED", exit_failed),
        ("V40_LOGICAL_TRAILING_STATE_ADVANCED", stop),
        ("manual_reconciled", manual),
        ("accounting_finalized", accounting),
    ]


def label_notice(kind: str, label: str, notice: Any) -> Any:
    """Prefix title/description with an unmissable TEST ONLY marker."""
    from dataclasses import replace
    return replace(
        notice,
        title=f"TEST ONLY - {label} sample | {notice.title}",
        description=(f"TEST ONLY SAMPLE - no exchange order was placed and no "
                     f"trading record was changed. {notice.description}"),
    )


async def send_sample_embeds(env: Mapping[str, str]) -> list[str]:
    """Build and route the seven TEST ONLY embeds; return per-item delivery."""
    from app.t100_v40_notification_routing import portfolio_route, send_routed
    from app.t100_v40_trader_embeds import build_notice

    results: list[str] = []
    for (kind, label), (payload_kind, payload) in zip(sample_notices(), _payloads()):
        try:
            notice = build_notice(payload_kind, payload)
            notice = label_notice(payload_kind, label, notice)
            route = portfolio_route(payload_kind, payload)
            sent = await send_routed(env, route, notice)
            results.append(f"{label}:{route}:{'delivered' if sent else 'not_delivered'}")
        except Exception:  # noqa: BLE001 - notification-only drill
            results.append(f"{label}:unavailable")
    return results
