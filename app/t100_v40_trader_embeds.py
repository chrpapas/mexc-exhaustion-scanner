"""Rich private Discord trader embeds (notification-only observability).

Every value is taken directly from a value the portfolio execution cycle has
already determined: the frozen strategy plan, the exact order payload, the
reconciled exchange evidence, the durable ledger row or the final accounting
record. Nothing here recomputes sizing, margin, fills or PnL; derived display
values (e.g. remaining = intended - filled) are presentation arithmetic over
two reported values only. Missing values are labelled "unavailable" - never
invented. A confirmed failed order is never presented as a zero fill, and an
uncertain submission is never presented as a confirmed failure.

Delivery is isolated from trading: this module only builds an OpsNotice and
never raises into an execution path.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from decimal import Decimal as D, InvalidOperation
from typing import Any, Mapping

from app.t100_live_ops_notifier import OpsNotice

_SYMBOL = re.compile(r"[A-Z0-9]{1,30}_USDT\Z")
# Safe ASCII scalar: no newlines, quotes, backticks, @, # or control chars.
_TOKEN = re.compile(r"[A-Za-z0-9 _.,:/\-+%()]{1,140}\Z")
_DEC = re.compile(r"-?[0-9]+(?:\.[0-9]+)?\Z")
_UNAVAILABLE = "unavailable"
_NOT_CONFIGURED = "not configured"

# Public MEXC futures trading page for the exact symbol.
MEXC_TRADE_BASE = "https://futures.mexc.com/exchange/"

# Colour semantics: green = confirmed success, red = confirmed failure,
# yellow = uncertain or pending, blue = informational. These map onto the
# existing transport severities (info=blue, success=green, warning=yellow,
# critical/error=red).
GREEN = "success"
RED = "error"
YELLOW = "warning"
BLUE = "info"


# ---------------------------------------------------------------------------
# Value sanitising helpers (never raise on notification-only paths)
# ---------------------------------------------------------------------------

def _text(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int, float, D)):
        text = str(value)
        if _TOKEN.fullmatch(text):
            return text
    return None


def _dec(value: Any) -> D | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int, float, D)):
        text = str(value)
        if not _DEC.fullmatch(text):
            return None
        try:
            result = D(text)
        except InvalidOperation:
            return None
        if result.is_finite():
            return result
    return None


def _field(name: str, value: Any, *, inline: bool = True) -> dict[str, Any] | None:
    text = _text(value)
    if text is None:
        return None
    return {"name": name, "value": text, "inline": inline}


def _add(fields: list[dict[str, Any]], name: str, value: Any, *,
         inline: bool = True, unavailable: str = _UNAVAILABLE) -> None:
    item = _field(name, value, inline=inline)
    fields.append(item if item is not None else
                  {"name": name, "value": unavailable, "inline": inline})


def _symbol_link(payload: Mapping[str, Any]) -> str | None:
    symbol = _text(payload.get("symbol"))
    if symbol is not None and _SYMBOL.fullmatch(symbol):
        return MEXC_TRADE_BASE + symbol
    return None


def _signal_timestamp(payload: Mapping[str, Any]) -> str | None:
    seconds = payload.get("observed_at_s")
    if type(seconds) is not int or seconds <= 0:
        seconds = payload.get("filled_at_ts")
        if type(seconds) is not int or seconds <= 0:
            return None
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _subtract(first: Any, second: Any) -> str:
    """Display-only remaining quantity: two already determined values."""
    left, right = _dec(first), _dec(second)
    if left is None or right is None:
        return _UNAVAILABLE
    result = left - right
    if result < 0:
        return _UNAVAILABLE
    return str(result)


def _percent(part: Any, whole: Any) -> str:
    numerator, denominator = _dec(part), _dec(whole)
    if numerator is None or denominator is None or denominator <= 0:
        return _UNAVAILABLE
    return f"{numerator / denominator * 100:.4f}%"


def _multiply(first: Any, second: Any) -> str:
    left, right = _dec(first), _dec(second)
    if left is None or right is None:
        return _UNAVAILABLE
    return str(left * right)


def _sum_net(gross: Any, fees: Any, funding: Any) -> str:
    g, f, fu = _dec(gross), _dec(fees), _dec(funding)
    if g is None or f is None or fu is None:
        return _UNAVAILABLE
    return str(g - f - fu)


def _iso(payload: Mapping[str, Any], key: str) -> str | None:
    raw = payload.get(key)
    if type(raw) is not int or raw <= 0:
        return None
    try:
        return datetime.fromtimestamp(raw, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Status metadata (label + colour) - confirmed vs uncertain stays explicit
# ---------------------------------------------------------------------------

ENTRY_STATUS_META = {
    "PROTECTED_ENTRY_VERIFIED": (GREEN, "Successful - entry filled and native stop protection verified"),
    "NO_FILL_RECONCILED": (BLUE, "Confirmed zero fill - no contracts filled (reconciled)"),
    "OUTCOME_UNCERTAIN_RECONCILE": (YELLOW, "Uncertain - reconcile exchange state before any action"),
    "NO_ENTRY_PERMIT": (BLUE, "Not admitted - no entry permit issued"),
    "NOT_AUTHORIZED_OR_UNVERIFIED": (YELLOW, "Pending - not authorized or unverified"),
}

OUTCOME_META = {
    "V40_LOGICAL_POSITION_OPEN_PROTECTED": (GREEN, "Successful - position opened and protected"),
    "V40_LOGICAL_ENTRY_NOT_FILLED": (BLUE, "Confirmed zero fill - position closed with no fills"),
    "V40_LOGICAL_TRAILING_STATE_ADVANCED": (GREEN, "Stop-loss amendment succeeded"),
    "V40_LOGICAL_POSITION_CLOSED_SLOT_RELEASED": (GREEN, "Position closed - slot released"),
    "V40_LOGICAL_TRAIL_CROSSED_EXIT_CLOSED_SLOT_RELEASED": (GREEN, "Trailing exit filled - position closed"),
    "V40_LOGICAL_TRAIL_CROSSED_EXIT_PARTIAL_DELAYED": (YELLOW, "Trailing exit partially filled - residual pending"),
    "V40_LOGICAL_RESIDUAL_COVERED_SLOT_RELEASED": (GREEN, "Residual covered - position closed"),
    "V40_LOGICAL_RESIDUAL_PARTIALLY_COVERED_DELAYED": (YELLOW, "Residual partially covered - pending"),
    "V40_LOGICAL_RISK_TRIM_CLOSED_SLOT_RELEASED": (GREEN, "Risk trim closed the position"),
    "V40_LOGICAL_RISK_TRIM_EXECUTED": (GREEN, "Risk trim executed"),
    "V40_LOGICAL_RISK_TRIM_PARTIAL_DELAYED": (YELLOW, "Risk trim partially filled - pending"),
    "V40_LOGICAL_DELAYED_EXIT_PENDING_NO_QUOTA": (YELLOW, "Exit pending - no quota"),
    "V40_LOGICAL_TRIM_DEFERRED_NO_QUOTA": (YELLOW, "Risk trim deferred - no quota"),
    "V40_LOGICAL_CHILD_POST_REJECTED_NO_RETRY": (RED, "Confirmed rejected - child order post was rejected, no retry"),
    "V40_LOGICAL_CHILD_OUTCOME_UNKNOWN_NO_RETRY": (YELLOW, "Uncertain - child outcome unknown, no automatic retry"),
    "V40_LOGICAL_POSITION_IDENTITY_CHANGED": (RED, "Confirmed failure - venue position identity changed"),
    "V40_LOGICAL_ORPHAN_STOPS_AFTER_CLOSE": (RED, "Confirmed failure - orphan stops after close"),
    "V40_LOGICAL_NORMAL_EXIT_STOPS_NOT_CANCELLED": (RED, "Confirmed failure - stops not cancelled after normal exit"),
    "V40_LOGICAL_TRAIL_EXIT_STOPS_NOT_CANCELLED": (RED, "Confirmed failure - stops not cancelled after trailing exit"),
    "V40_LOGICAL_RESIDUAL_UNSPLITTABLE": (RED, "Confirmed failure - residual cannot be split"),
    "V40_LOGICAL_TRIM_STOP_COVERAGE_NOT_RESTORABLE": (RED, "Confirmed failure - stop coverage not restorable"),
    "V40_LOGICAL_TRIM_PARTIAL_FILL_COVERAGE_NOT_RESTORABLE": (RED, "Confirmed failure - partial trim left coverage unrestorable"),
    "V40_LOGICAL_POSITION_PROTECTED": (BLUE, "Position protection verified - no action"),
    "V40_LOGICAL_NO_ACTION": (BLUE, "No action"),
}

MANUAL_META = {
    "RESERVED_ZERO_FILL": (BLUE, "Manual replacement reservation created"),
    "ADOPTED_PROTECTED": (GREEN, "Manual entry adopted into the protected ledger"),
    "EXTERNAL_PARTIAL_CLOSE_JOURNALED": (GREEN, "Manual partial exit reconciled and journaled"),
    "EXTERNAL_FULL_CLOSE_JOURNALED": (GREEN, "Manual full exit reconciled and journaled"),
    "ALREADY_ADOPTED": (BLUE, "Manual entry already adopted - no duplicate journal"),
    "ALREADY_RECONCILED": (BLUE, "Manual exit already reconciled - no duplicate journal"),
}


def _manual_line(status: Any) -> tuple[str, str, str]:
    """Return (severity, label, exact-reason description) for manual notices."""
    text = _text(status)
    if text is None:
        return YELLOW, "Manual intervention outcome", "Status unavailable"
    meta = MANUAL_META.get(text)
    if meta is not None:
        severity, label = meta
        return severity, label, label
    if text.startswith("UNVERIFIED_") or text.startswith("exit_unverified:"):
        reason = text.split(":", 1)[1] if ":" in text else text[len("UNVERIFIED_"):]
        return RED, "Manual intervention not reconciled", (
            f"Not reconciled - exact reason: {reason or _UNAVAILABLE}. "
            "The existing journal and protection were left unchanged."
        )
    if "FAILED" in text or "HALT" in text or "MISMATCH" in text:
        return RED, "Manual intervention failed", f"Exact reason: {text}"
    return YELLOW, "Manual intervention outcome", text


# ---------------------------------------------------------------------------
# Per-category notice builders
# ---------------------------------------------------------------------------

def _entry_notice(kind: str, payload: Mapping[str, Any]) -> OpsNotice:
    sid = _text(payload.get("signal_id")) or "unknown"
    symbol = _text(payload.get("symbol")) or "unknown"
    status_text = _text(payload.get("status")) or ""
    severity, status_line = ENTRY_STATUS_META.get(
        status_text, (YELLOW, status_text or "Outcome not yet classified"))
    link = _symbol_link(payload) or "unavailable"
    description_lines = [
        f"Trade link: {link}",
        "Recorded strategy plan - not an instruction to place an order. "
        "Do not duplicate or replace an uncertain order. Manual adoption "
        "requires a durably reserved zero-fill attempt and independently "
        "verified venue evidence. Actual margin and execution price may differ.",
    ]
    fields: list[dict[str, Any]] = []
    _add(fields, "Signal ID", sid)
    timestamp = _signal_timestamp(payload)
    _add(fields, "Signal timestamp (UTC)", timestamp)
    _add(fields, "Execution status", status_line)
    _add(fields, "Direction", "Open Short")
    _add(fields, "Order type", "Market")
    _add(fields, "Position mode", "Hedge")
    _add(fields, "Margin mode", payload.get("margin_mode", "CROSS"))
    _add(fields, "Leverage", payload.get("leverage"))
    _add(fields, "Order input method", "By Quantity")
    _add(fields, "Order input unit", "Cont.")
    intended = payload.get("order_contracts")
    filled = payload.get("filled_contracts")
    _add(fields, "Intended contracts", intended)
    _add(fields, "Filled contracts", filled)
    remaining = (_subtract(intended, filled)
                 if _dec(filled) is not None else _UNAVAILABLE)
    _add(fields, "Remaining intended contracts", remaining)
    _add(fields, "Contract size", payload.get("contract_size"))
    token_qty = (_multiply(intended, payload.get("contract_size"))
                 if _dec(intended) is not None else _UNAVAILABLE)
    _add(fields, "Equivalent token quantity", token_qty)
    _add(fields, "Estimated initial margin (USDT)", payload.get("estimated_initial_margin"))
    _add(fields, "Leveraged position value (USDT)", payload.get("notional"))
    _add(fields, "Reference price (USDT)", payload.get("reference_price"))
    _add(fields, "Actual average fill price (USDT)", payload.get("avg_fill_price"))
    _add(fields, "Stop-loss price", payload.get("stop"))
    _add(fields, "Stop trigger type", "lossTrend 1 (as posted)")
    _add(fields, "Take-profit", _NOT_CONFIGURED)
    child_count = payload.get("child_count")
    _add(fields, "Required child orders", child_count)
    _add(fields, "Child order quantities (Cont.)", payload.get("child_contracts"))
    slots = payload.get("slots_in_use")
    after = payload.get("slots_after_entry")
    _add(fields, "Portfolio slots occupied", f"{slots}/4" if _text(slots) is not None else None)
    if _text(after) is not None:
        _add(fields, "Slots after entry", f"{after}/4")
    reservation = _text(payload.get("reservation_status"))
    if reservation is not None:
        expiry = _iso(payload, "reservation_expires_at_s")
        _add(fields, "Manual replacement reservation",
             f"{reservation} - expires {expiry or _UNAVAILABLE}")
    else:
        _add(fields, "Manual replacement reservation", "not reserved")
    return OpsNotice(
        key=f"v40-entry-{sid}-{symbol}-{severity}"[:120],
        title=f"Entry | {symbol}",
        description="\n".join(description_lines),
        severity=severity,
        fields=tuple(fields),
    )


def _exit_notice(kind: str, payload: Mapping[str, Any]) -> OpsNotice:
    symbol = _text(payload.get("symbol")) or "unknown"
    logical = _text(payload.get("logical")) or "unknown"
    status_text = _text(payload.get("status")) or kind
    meta = OUTCOME_META.get(status_text) or OUTCOME_META.get(kind)
    state = _text(payload.get("state"))
    if meta is None and state == "REVIEW":
        severity, status_line = RED, "Confirmed failure - operator review required"
    elif meta is None:
        severity, status_line = YELLOW, status_text or "Exit outcome"
    else:
        severity, status_line = meta
    link = _symbol_link(payload) or "unavailable"
    position_id = _text(payload.get("position_id"))
    original = payload.get("original_contracts")
    closed = payload.get("closed_contracts")
    remaining = payload.get("remaining_contracts")
    venue_hold = payload.get("venue_hold_contracts")
    fields: list[dict[str, Any]] = []
    _add(fields, "Trade link", link)
    _add(fields, "Position ID", position_id)
    _add(fields, "Exit reason", status_line)
    _add(fields, "Action", "Close Short")
    _add(fields, "Order type", "Market")
    _add(fields, "Order input method", "By Quantity")
    _add(fields, "Order input unit", "Cont.")
    _add(fields, "Original position contracts", original)
    _add(fields, "Intended closing contracts", payload.get("intended_close_contracts"))
    _add(fields, "Already closed contracts", closed)
    _add(fields, "Remaining intended closing contracts", remaining)
    _add(fields, "Current verified venue position (Cont.)", venue_hold)
    pct = (_percent(closed, original)
           if _dec(closed) is not None and _dec(original) is not None else _UNAVAILABLE)
    _add(fields, "Percent of current position intended to close", pct)
    full_or_partial = _UNAVAILABLE
    if _text(state) == "CLOSED":
        full_or_partial = "Full exit"
    elif _text(state) in ("CLOSING", "OPEN"):
        full_or_partial = "Partial exit"
    _add(fields, "Full or partial", full_or_partial)
    residual = remaining if _dec(remaining) is not None else _UNAVAILABLE
    _add(fields, "Expected residual position (Cont.)", residual)
    _add(fields, "Existing native stop status",
         f"native stop {payload.get('stop')}" if _text(payload.get("stop")) is not None
         else "no live native stop reported")
    outstanding = "No outstanding automated order"
    if payload.get("order_post_may_have_occurred") is True:
        outstanding = "Outstanding automated order - outcome uncertain"
    elif _text(payload.get("children_posted")) is not None:
        outstanding = f"Automated child orders posted: {payload.get('children_posted')}"
    _add(fields, "Outstanding automated order status", outstanding)
    _add(fields, "Manual reconciliation status", payload.get("manual_status", "not applicable"))
    return OpsNotice(
        key=f"v40-exit-{logical}-{status_text}"[:120].replace("_", "-").lower(),
        title=f"Exit | {symbol}",
        description=f"Trade link: {link}\nExit reason: {status_line}",
        severity=severity,
        fields=tuple(fields),
    )


def _stop_notice(kind: str, payload: Mapping[str, Any]) -> OpsNotice:
    symbol = _text(payload.get("symbol")) or "unknown"
    logical = _text(payload.get("logical")) or "unknown"
    status_text = _text(payload.get("status")) or kind
    severity, status_line = OUTCOME_META.get(
        status_text, (GREEN, "Native stop amendment"))
    fields: list[dict[str, Any]] = []
    _add(fields, "Token", symbol)
    _add(fields, "Position ID", payload.get("position_id"))
    _add(fields, "Previous stop-loss price", payload.get("previous_stop"))
    _add(fields, "Intended new stop-loss price", payload.get("stop"))
    _add(fields, "Actual verified exchange stop-loss price", payload.get("verified_stop"))
    _add(fields, "Trigger price type", "lossTrend 1 (as posted)")
    _add(fields, "Protected contracts", payload.get("protected_contracts"))
    trail_armed = payload.get("trail_armed")
    _add(fields, "Trailing activation status",
         "armed" if trail_armed is True else
         "not armed" if trail_armed is False else _UNAVAILABLE)
    best = payload.get("best_profit_pct")
    if _dec(best) is not None:
        _add(fields, "Best recorded profit", f"{best}%")
    else:
        _add(fields, "Best recorded profit", _UNAVAILABLE)
    _add(fields, "Amendment outcome", status_line)
    return OpsNotice(
        key=f"v40-stop-{logical}-{severity}"[:120],
        title=f"Stop-loss update | {symbol}",
        description=f"Native stop amendment for {symbol} ({logical}). {status_line}",
        severity=severity,
        fields=tuple(fields),
    )


def _native_stop_notice(kind: str, payload: Mapping[str, Any]) -> OpsNotice:
    symbol = _text(payload.get("symbol")) or "unknown"
    logical = _text(payload.get("logical")) or "unknown"
    link = _symbol_link(payload) or "unavailable"
    fields: list[dict[str, Any]] = []
    _add(fields, "Token", symbol)
    _add(fields, "Trade link", link)
    _add(fields, "Position ID", payload.get("position_id", logical))
    _add(fields, "Exit reason", "Native stop-loss triggered - venue fill verified")
    _add(fields, "Closed contracts", payload.get("filled_contracts"))
    _add(fields, "Stop fill price (USDT)", payload.get("fill_price"))
    ms = payload.get("filled_at_ms")
    filled_at = None
    if type(ms) is int and ms > 0:
        try:
            filled_at = datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            filled_at = None
    _add(fields, "Stop fill time (UTC)", filled_at)
    _add(fields, "Exchange order ID", payload.get("order_id"))
    return OpsNotice(
        key=f"v40-native-stop-{logical}"[:120],
        title=f"Native stop triggered | {symbol}",
        description=(f"Trade link: {link}\nThe venue-native stop-loss executed and its "
                     "fill was verified and journaled. Protection worked as configured."),
        severity=GREEN,
        fields=tuple(fields),
    )


def _accounting_notice(kind: str, payload: Mapping[str, Any]) -> OpsNotice:
    symbol = _text(payload.get("symbol")) or "unknown"
    logical = _text(payload.get("logical")) or "unknown"
    manual = "Manual execution" if payload.get("manual") is True else "Automated execution"
    entry_price = payload.get("entry_price")
    exit_price = payload.get("close_avg_price")
    entry_contracts = payload.get("entry_contracts")
    closed_contracts = payload.get("closed_contracts")
    gross = payload.get("realised_usdt")
    fees = payload.get("fees_usdt")
    funding = payload.get("funding_usdt")
    net = _sum_net(gross, fees, funding)
    fields: list[dict[str, Any]] = []
    _add(fields, "Token", symbol)
    _add(fields, "Execution", manual)
    _add(fields, "Entry average price (USDT)", entry_price)
    _add(fields, "Exit average price (USDT)", exit_price)
    _add(fields, "Entry contracts", entry_contracts)
    _add(fields, "Closed contracts", closed_contracts)
    token_qty = (_multiply(closed_contracts, payload.get("contract_size"))
                 if _dec(closed_contracts) is not None else _UNAVAILABLE)
    _add(fields, "Closed token quantity", token_qty)
    _add(fields, "Initial margin (USDT)", payload.get("initial_margin_usdt"))
    _add(fields, "Position value (USDT)", payload.get("position_value_usdt"))
    _add(fields, "Leverage", payload.get("leverage"))
    _add(fields, "Gross realized PnL (USDT)", gross)
    _add(fields, "Trading fees (USDT)", fees)
    _add(fields, "Funding payments (USDT)", funding)
    _add(fields, "Net realized PnL (USDT)", net)
    _add(fields, "Net return on initial margin", payload.get("net_return_on_margin"))
    duration = payload.get("duration_s")
    _add(fields, "Trade duration (s)", duration)
    _add(fields, "Exit reason", payload.get("exit_reason"))
    equity = payload.get("account_equity_usdt")
    _add(fields, "Account equity (USDT)", equity)
    _add(fields, "Occupied portfolio slots", payload.get("slots_in_use"))
    return OpsNotice(
        key=f"v40-accounting-{logical}"[:120],
        title=f"Trade closed and accounted | {symbol}",
        description=(
            "Final accounting recorded from the immutable ledger and the venue "
            "closed-position record. Gross PnL, fees and funding are the exact "
            "recorded values; the net figure is their sum."
        ),
        severity=BLUE,
        fields=tuple(fields),
    )


def _manual_notice(kind: str, payload: Mapping[str, Any]) -> OpsNotice:
    symbol = _text(payload.get("symbol")) or "unknown"
    sid = _text(payload.get("signal_id")) or "unknown"
    severity, label, detail = _manual_line(payload.get("status"))
    fields: list[dict[str, Any]] = []
    _add(fields, "Token", symbol)
    _add(fields, "Signal ID", sid)
    _add(fields, "Position ID", payload.get("position_id"))
    _add(fields, "Reserved contracts", payload.get("contracts"))
    _add(fields, "Reserved stop-loss price", payload.get("stop_price"))
    _add(fields, "Journaled exit contracts", payload.get("journaled_exit_contracts"))
    reservation = _text(payload.get("reservation_status"))
    if reservation is not None:
        _add(fields, "Reservation status",
             f"{reservation} - expires {_iso(payload, 'reservation_expires_at_s') or _UNAVAILABLE}")
    _add(fields, "Status", label)
    return OpsNotice(
        key=f"v40-manual-{sid}-{symbol}"[:120],
        title=f"Manual intervention | {symbol}",
        description=detail,
        severity=severity,
        fields=tuple(fields),
    )


def _reservation_expired_notice(kind: str, payload: Mapping[str, Any]) -> OpsNotice:
    symbol = _text(payload.get("symbol")) or "unknown"
    sid = _text(payload.get("signal_id")) or "unknown"
    fields: list[dict[str, Any]] = []
    _add(fields, "Token", symbol)
    _add(fields, "Signal ID", sid)
    _add(fields, "Reserved contracts", payload.get("contracts"))
    _add(fields, "Reserved stop-loss price", payload.get("stop_price"))
    _add(fields, "Expired at (UTC)", _iso(payload, "reservation_expires_at_s"))
    return OpsNotice(
        key=f"v40-manual-expired-{sid}"[:120],
        title=f"Manual reservation expired | {symbol}",
        description=(
            "The manual replacement reservation expired without being adopted. "
            "The zero-fill attempt is no longer reservable; a new signal is "
            "required for the next admission."
        ),
        severity=BLUE,
        fields=tuple(fields),
    )


def _generic_notice(kind: str, payload: Mapping[str, Any]) -> OpsNotice:
    text_kind = _text(kind) or "event"
    symbol = _text(payload.get("symbol")) or "unavailable"
    if kind == "halt":
        severity, title, detail = RED, "Trading system halted", (
            f"Halt code: {_text(payload.get('code') or payload.get('status')) or _UNAVAILABLE}. "
            "Trading decisions stopped; existing native stops remain untouched.")
    elif kind == "funding_accounting_mismatch":
        severity, title, detail = YELLOW, "Funding reconciliation pending", (
            "Open-position funding totals disagree. Existing position management continues; "
            "new entries remain paused until funding is reconciled. No unverified funding was recorded.")
    elif kind == "funding_accounting_recovered":
        severity, title, detail = BLUE, "Funding reconciliation recovered", (
            "Open-position funding totals now agree. Normal entry checks may resume.")
    elif kind == "review":
        severity, title, detail = RED, "Operator review required", (
            "A REVIEW state needs operator verification. No automatic action.")
    elif kind == "trim_required":
        severity, title, detail = YELLOW, "Risk trim required", (
            f"Frozen risk-trim plan requires closing {_text(payload.get('notional')) or _UNAVAILABLE} USDT notional.")
    elif kind == "signal_skipped":
        severity, title, detail = BLUE, "Eligible signal not admitted", (
            f"Signal {_text(payload.get('signal_id')) or _UNAVAILABLE} ({symbol}) was not "
            f"admitted: {_text(payload.get('status')) or _UNAVAILABLE}.")
    elif kind == "read_degraded":
        severity, title, detail = YELLOW, "MEXC read monitoring degraded", (
            "A read-only monitoring endpoint failed; trading decisions are unaffected.")
    elif kind == "read_recovered":
        severity, title, detail = BLUE, "MEXC read monitoring recovered", (
            "A read-only monitoring endpoint recovered.")
    elif kind == "manual_inventory_observed":
        severity, title, detail = RED, "Unowned venue position | reconciliation required", (
            "A venue position exists without an owned ledger row. Never assume its "
            "origin; manual reconciliation evidence is required.")
    else:
        severity, title, detail = BLUE, "V40 portfolio event", f"Event: {text_kind}"
    fields: list[dict[str, Any]] = []
    _add(fields, "Symbol", symbol)
    if kind in ("signal_skipped", "review"):
        _add(fields, "Signal ID", payload.get("signal_id"))
    if kind == "manual_inventory_observed":
        _add(fields, "Position ID", payload.get("position_id"))
        _add(fields, "Held contracts", payload.get("hold_contracts"))
        _add(fields, "Fill price (USDT)", payload.get("fill_price"))
        _add(fields, "Live stops observed", payload.get("observed_stop_count"))
    if kind in ("halt", "review", "funding_accounting_mismatch"):
        _add(fields, "Code", payload.get("code", payload.get("status")))
    return OpsNotice(
        key=f"v40-app-{text_kind.lower()}"[:120].replace("_", "-"),
        title=title,
        description=detail,
        severity=severity,
        fields=tuple(fields),
    )


# ---------------------------------------------------------------------------
# Dispatcher - never raises
# ---------------------------------------------------------------------------

def build_notice(kind: Any, payload: Mapping[str, Any]) -> OpsNotice:
    """Build a rich private embed for one portfolio event; never raises."""
    kind_text = _text(kind) or "unclassified"
    safe_payload = payload if isinstance(payload, Mapping) else {}
    try:
        if kind_text == "entry_plan_observed":
            return _entry_notice(kind_text, safe_payload)
        if kind_text == "manual_reconciled":
            return _manual_notice(kind_text, safe_payload)
        if kind_text == "manual_reservation_expired":
            return _reservation_expired_notice(kind_text, safe_payload)
        if kind_text == "native_stop_fill":
            return _native_stop_notice(kind_text, safe_payload)
        if kind_text == "accounting_finalized":
            return _accounting_notice(kind_text, safe_payload)
        if kind_text == "V40_LOGICAL_TRAILING_STATE_ADVANCED":
            return _stop_notice(kind_text, safe_payload)
        if kind_text.startswith("V40_LOGICAL_") or (
                kind_text in OUTCOME_META):
            return _exit_notice(kind_text, safe_payload)
        return _generic_notice(kind_text, safe_payload)
    except Exception:  # noqa: BLE001 - notification-only; never break trading
        return OpsNotice(
            key=f"v40-app-{kind_text.lower()}"[:120].replace("_", "-"),
            title="V40 portfolio event",
            description=f"Event: {kind_text} (details unavailable)",
            severity="info",
        )
