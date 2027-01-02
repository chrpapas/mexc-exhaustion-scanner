"""Notification-only routing. No order decisions, exchange or database writes.

The public signal route accepts only a deliberately redacted notice. Private
routes never fall back to a public webhook. Explicit invalid/missing routes
are logged by the existing sender without dumping secrets.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from app.t100_live_ops_notifier import OpsNotice

SIGNALS = "DISCORD_SIGNALS_WEBHOOK_URL"
TRADER = "DISCORD_TRADER_EVENTS_WEBHOOK_URL"
ERRORS = "DISCORD_ERRORS_WEBHOOK_URL"
_ROUTE_KEYS = {"signals": SIGNALS, "trader": TRADER, "errors": ERRORS}
_SYMBOL = re.compile(r"[A-Z0-9]{1,30}_USDT\Z")
_TOKEN = re.compile(r"[A-Za-z0-9_.:-]{1,140}\Z")


def route_env(env: Mapping[str, str], route: str) -> dict[str, str]:
    """Give existing transport exactly one selected URL, never other routes."""
    key = _ROUTE_KEYS[route]
    # Migration compatibility for the existing private trader only, provided
    # neither new private route is configured. Never reuse a generic/public URL.
    if route in ("trader", "errors") and TRADER not in env and ERRORS not in env:
        value = env.get("T100_V40_DISCORD_WEBHOOK_URL", "")
    else:
        value = env.get(key, "")
    if not isinstance(value, str):
        value = ""
    return {"T100_V40_DISCORD_WEBHOOK_URL": value}


async def send_routed(env: Mapping[str, str], route: str, notice: OpsNotice) -> bool:
    """Best effort, with one isolated destination; no cross-channel fallback."""
    if route == "signals" and not notice.key.startswith("v40-public-signal-"):
        return False
    if route != "signals" and notice.key.startswith("v40-public-signal-"):
        return False
    from app.t100_v40_discord_events import send_v40_notice
    return await send_v40_notice(route_env(env, route), notice)


def public_signal_notice(receipt: Any) -> OpsNotice | None:
    """Only market facts. No thresholds, tier, filters, sizing or trade advice."""
    sid, symbol = getattr(receipt, "signal_id", None), getattr(receipt, "symbol", None)
    at = getattr(receipt, "p2_at", None)
    if (type(sid) is not int or sid <= 0 or type(symbol) is not str
            or not _SYMBOL.fullmatch(symbol) or not isinstance(at, datetime)
            or at.utcoffset() is None):
        return None
    fields = [
        {"name": "Direction", "value": "SHORT", "inline": True},
        {"name": "Signal ID", "value": str(sid), "inline": True},
        {"name": "Signal time (UTC)", "value": at.astimezone(timezone.utc).isoformat(), "inline": False},
    ]
    price = getattr(receipt, "reference_price", None)
    try:
        value = Decimal(str(price))
        if value.is_finite() and value > 0 and len(str(value)) <= 40:
            fields.append({"name": "Signal reference price (USDT)", "value": str(value), "inline": True})
    except (InvalidOperation, ValueError, TypeError):
        pass
    return OpsNotice(
        key=f"v40-public-signal-{sid}", title=f"New eligible Stage 2 signal | {symbol}",
        description=("Source-eligible short-only market observation; private portfolio admission is separate. This is not a confirmed trade "
                     "or an instruction to copy it. Leveraged trading carries substantial risk."),
        severity="info", fields=tuple(fields),
    )


def portfolio_route(kind: str, payload: Mapping[str, Any]) -> str:
    """Reviews, uncertainty and infrastructure incidents go to private errors."""
    if (kind in ("halt", "review", "read_degraded", "read_recovered", "manual_inventory_observed")
            or payload.get("state") == "REVIEW"
            or any(part in kind.upper() for part in
                   ("REVIEW", "HALT", "UNKNOWN", "UNVERIFIED", "FAILED", "MISMATCH"))):
        return "errors"
    # Manual intervention outcomes carry their exact status in the payload:
    # verified reservations/adoptions/journaled closes stay in the trader
    # channel; anything unverified or failed needs operational attention.
    if kind == "manual_reconciled":
        status = str(payload.get("status", ""))
        if status.startswith("UNVERIFIED_") or status.startswith("exit_unverified:"):
            return "errors"
        if any(part in status.upper() for part in ("FAILED", "MISMATCH", "HALT")):
            return "errors"
    return "trader"


_TITLES = {
    "V40_LOGICAL_POSITION_OPEN_PROTECTED": "SHORT entry filled | native stop protection verified",
    "V40_LOGICAL_ENTRY_NOT_FILLED": "Entry not filled",
    "V40_LOGICAL_TRAILING_STATE_ADVANCED": "Native stop amended",
    "V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED": "Position closed | slot released",
    "V40_LOGICAL_TRAIL_CROSSED_EXIT_CLOSED_SLOT_RELEASED": "Exit filled | position closed",
    "V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED": "Partial exit | residual pending",
    "V40_LOGICAL_RESIDUAL_COVERED_SLOT_RELEASED": "Residual exit completed",
    "V40_LOGICAL_RESIDUAL_PARTIALLY_COVERED_DELAYED": "Residual exit partially filled",
    "V40_LOGICAL_RISK_TRIM_CLOSED_SLOT_RELEASED": "Risk trim | position closed",
    "V40_LOGICAL_DELAYED_EXIT_PENDING_NO_QUOTA": "Exit pending",
    "native_stop_fill": "Native stop triggered | venue fill verified",
    "accounting_finalized": "Closed position | net accounting finalized",
    "signal_skipped": "Eligible signal not admitted",
    "trim_required": "Risk trim required",
    "read_degraded": "MEXC read monitoring degraded",
    "read_recovered": "MEXC read monitoring recovered",
    "halt": "Trading system halted",
    "review": "Operator review required",
    "entry_plan_observed": "Portfolio entry plan observed",
    "manual_inventory_observed": "Unowned venue position | reconciliation required",
    "manual_reconciled": "Manual intervention reconciled",
}


def private_title(kind: str) -> str:
    return _TITLES.get(kind, "V40 portfolio event")


def private_fields(payload: Mapping[str, Any]) -> dict[str, str]:
    """Allow only fixed field names, small scalar values and safe characters."""
    allowed = {"logical", "symbol", "signal_id", "status", "code", "reason", "stop",
               "state", "filled_contracts", "hold_contracts", "net_pnl_usdt",
               "native_stop_fills", "position_id", "fill_price", "order_id",
               "filled_at_ms", "notional", "inventory_status", "positions",
               "coverage", "previous_stop", "direction", "margin_mode", "leverage",
               "reference_price", "order_contracts", "contract_size", "estimated_initial_margin",
               "child_count", "child_contracts", "slots_in_use", "slots_after_entry",
               "observed_at_s", "observed_stop_count", "avg_fill_price",
               "entry_contracts", "entry_price", "closed_contracts", "close_avg_price",
               "realised_usdt", "fees_usdt", "funding_usdt", "funding_records",
               "closed_at_ms", "duration_s", "original_contracts",
               "intended_close_contracts", "remaining_contracts", "venue_hold_contracts",
               "journaled_exit_contracts", "protected_contracts", "best_profit_pct",
               "verified_stop", "reservation_status", "reservation_expires_at_s",
               "contracts", "stop_price", "children_posted",
               "order_post_may_have_occurred", "account_equity_usdt",
               "position_value_usdt", "net_return_on_margin", "initial_margin_usdt"}
    output = {}
    for key, raw in payload.items():
        if key not in allowed:
            continue
        if type(raw) in (str, int, float, Decimal):
            value = str(raw)
            if _TOKEN.fullmatch(value):
                output[key] = value
    return output
