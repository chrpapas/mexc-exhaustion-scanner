"""Read-only scope-012 incident evidence and nonauthorizing disposition.

The collector uses signed GETs only. It never submits an order, changes an
incident row or asserts a permit. ``order_post_may_have_occurred`` is tri-state:
true only for actual historical orders, false only with verified complete
history, and None when absence cannot be proven. Recovery is reported only
when identity, history, flat inventory and exact order/deal evidence agree.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.t100_v40_account_uid_binding import read_v40_account_uid_binding
from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
from app.t100_live_readonly_probe import ReadOnlyMexcProbe

PAGE = 100


@dataclass(frozen=True)
class V40IncidentEvidenceBundle:
    scope: str
    window_start_ms: int
    window_end_ms: int
    orders: tuple[dict[str, Any], ...]
    order_deals: dict[str, tuple[dict[str, Any], ...]]
    open_positions: tuple[dict[str, Any], ...]
    historical_positions: tuple[dict[str, Any], ...]
    open_stops: tuple[dict[str, Any], ...]
    finished_stops: tuple[dict[str, Any], ...]
    order_counts: dict[str, int]
    position_mode: int | None
    account_equity_usdt: str | None
    available_balance_usdt: str | None
    account_uid_bound: bool
    cross_margin_rows: tuple[dict[str, Any], ...]
    order_history_complete: bool
    position_history_complete: bool
    stop_history_complete: bool
    errors: tuple[str, ...] = ()
    read_only: bool = True
    mexc_orders_sent: int = 0

    def evidence_sha256(self) -> str:
        payload = {
            "scope": self.scope,
            "window": [self.window_start_ms, self.window_end_ms],
            "orders": self.orders,
            "order_deals": self.order_deals,
            "open_positions": self.open_positions,
            "historical_positions": self.historical_positions,
            "open_stops": self.open_stops,
            "finished_stops": self.finished_stops,
            "order_counts": self.order_counts,
            "position_mode": self.position_mode,
            "account_equity_usdt": self.account_equity_usdt,
            "available_balance_usdt": self.available_balance_usdt,
            "account_uid_bound": self.account_uid_bound,
            "cross_margin_rows": self.cross_margin_rows,
            "complete": [
                self.order_history_complete, self.position_history_complete,
                self.stop_history_complete,
            ],
            "errors": self.errors,
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode(),
        ).hexdigest()


@dataclass(frozen=True)
class V40IncidentDispositionReport:
    scope: str
    window_start_ms: int
    window_end_ms: int
    status: str
    verified_recovery: bool
    order_post_may_have_occurred: bool | None
    order_outcome: str
    unresolved: tuple[str, ...]
    unexpected_activity: tuple[str, ...]
    identity_verified: bool
    flat_account_observed: bool
    evidence_sha256: str
    read_only: bool = True
    entry_allowed: bool = False
    live_authorization: bool = False
    mexc_orders_sent: int = 0


def _timestamp(row: dict[str, Any], key: str) -> int | None:
    value = row.get(key)
    if type(value) is bool or type(value) is not int or value <= 0:
        return None
    return value


def _order_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "orderId": str(row.get("orderId")),
        "symbol": row.get("symbol"),
        "side": row.get("side"),
        "state": row.get("state"),
        "externalOid": row.get("externalOid"),
        "positionId": str(row.get("positionId")),
        "vol": str(row.get("vol")),
        "dealVol": str(row.get("dealVol")),
        "dealAvgPrice": str(row.get("dealAvgPrice")),
        "createTime": row.get("createTime"),
        "updateTime": row.get("updateTime"),
    }


def _position_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "positionId": str(row.get("positionId")),
        "symbol": row.get("symbol"),
        "positionType": row.get("positionType"),
        "openType": row.get("openType"),
        "state": row.get("state"),
        "holdVol": str(row.get("holdVol")),
        "closeVol": str(row.get("closeVol")),
        "holdAvgPrice": str(row.get("holdAvgPrice")),
        "closeAvgPrice": str(row.get("closeAvgPrice")),
        "holdFee": str(row.get("holdFee")),
        "realised": str(row.get("realised")),
        "totalFee": str(row.get("totalFee")),
        "leverage": row.get("leverage"),
        "updateTime": row.get("updateTime"),
    }


def _stop_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id")),
        "positionId": str(row.get("positionId")),
        "symbol": row.get("symbol"),
        "state": row.get("state"),
        "isFinished": row.get("isFinished"),
        "positionType": row.get("positionType"),
        "orderId": str(row.get("orderId")),
        "placeOrderId": str(row.get("placeOrderId")),
        "triggerSide": row.get("triggerSide"),
        "errorCode": row.get("errorCode"),
        "stopLossType": row.get("stopLossType"),
        "stopLossReverse": row.get("stopLossReverse"),
        "lossTrend": row.get("lossTrend"),
        "stopLossPrice": str(row.get("stopLossPrice")),
        "vol": str(row.get("vol")),
        "volType": row.get("volType"),
        "profitLossVolType": row.get("profitLossVolType"),
    }


def _complete_page(raw: Any, page: int, size: int) -> tuple[list[dict[str, Any]], bool, int | None, int | None]:
    """Return rows, metadata completeness, totalPage and totalCount."""
    if type(raw) is dict:
        rows = raw.get("resultList")
        meta = tuple(raw.get(k) for k in ("pageSize", "currentPage", "totalPage", "totalCount"))
        if (
            type(rows) is not list or any(type(v) is not int for v in meta)
            or raw["pageSize"] != size or raw["currentPage"] != page
            or raw["totalCount"] < 0 or raw["totalPage"] < 0
            or raw["totalPage"] != (raw["totalCount"] + size - 1) // size
            or len(rows) > size
        ):
            raise ValueError("HISTORY_PAGINATION_METADATA_INVALID")
        return rows, True, raw["totalPage"], raw["totalCount"]
    if type(raw) is list:
        if any(type(row) is not dict for row in raw):
            raise ValueError("HISTORY_ROWS_INVALID")
        # A bare array is positive row evidence only, never a complete census.
        return raw, False, None, None
    raise ValueError("HISTORY_RESPONSE_INVALID")


async def _orders(probe: ReadOnlyMexcProbe, start: int, end: int) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    complete = True
    page = 1
    total_page = None
    while True:
        raw = await probe.raw_history_orders_page(page=page, size=PAGE)
        page_rows, metadata, total_page, _ = _complete_page(raw, page, PAGE)
        rows.extend(page_rows)
        if not metadata or page >= (total_page or page):
            break
        page += 1
        if page > 1000:
            raise ValueError("HISTORY_PAGINATION_UNBOUNDED")
    complete = complete and metadata
    if len({str(row.get("orderId")) for row in rows}) != len(rows):
        raise ValueError("HISTORY_DUPLICATE_ORDER_ID")
    return [
        _order_summary(row) for row in rows
        if any(
            ts is not None and start <= ts <= end
            for ts in (_timestamp(row, "createTime"), _timestamp(row, "updateTime"))
        )
    ], complete


async def _history_positions(probe: ReadOnlyMexcProbe, symbols: set[str]) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    complete = True
    for symbol in sorted(symbols):
        page = 1
        while True:
            raw = await probe.raw_history_positions_page(symbol, page=page, size=PAGE)
            page_rows, metadata, total_page, _ = _complete_page(raw, page, PAGE)
            rows.extend(page_rows)
            if not metadata or page >= (total_page or page):
                break
            page += 1
            if page > 1000:
                raise ValueError("HISTORY_PAGINATION_UNBOUNDED")
        complete = complete and metadata
    return [_position_summary(row) for row in rows], complete


async def _finished_stops(probe: ReadOnlyMexcProbe) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    complete = True
    page = 1
    while True:
        raw = await probe.raw_stop_page(page, PAGE, is_finished=1)
        page_rows, metadata, total_page, _ = _complete_page(raw, page, PAGE)
        rows.extend(page_rows)
        if not metadata or page >= (total_page or page):
            break
        page += 1
        if page > 1000:
            raise ValueError("HISTORY_PAGINATION_UNBOUNDED")
    return [_stop_summary(row) for row in rows], complete


async def collect_incident_evidence(
    probe: ReadOnlyMexcProbe, *, scope: str,
    window_start_ms: int, window_end_ms: int,
    pinned_uid_sha256: str, key: str, secret: str,
    binding_reader: Callable[..., Awaitable[Any]] = read_v40_account_uid_binding,
) -> V40IncidentEvidenceBundle:
    """Collect one incident window using signed GETs only; never a POST."""
    if (
        scope != RECOVERY_SCOPE_012
        or type(window_start_ms) is not int or type(window_end_ms) is not int
        or window_start_ms <= 0 or window_end_ms < window_start_ms
        or window_end_ms - window_start_ms > 86400000
    ):
        raise ValueError("INCIDENT_WINDOW_OR_SCOPE_INVALID")
    errors: list[str] = []

    async def part(code: str, fn):
        try:
            return await fn()
        except Exception:
            errors.append(code)
            return None

    orders_result = await part("HISTORY_ORDERS_UNAVAILABLE", lambda: _orders(
        probe, window_start_ms, window_end_ms,
    ))
    orders, order_history_complete = orders_result or ([], False)
    open_positions = await part("OPEN_POSITIONS_UNAVAILABLE", probe.raw_open_positions)
    if open_positions is None:
        open_positions = []
    open_stops = await part("OPEN_STOPS_UNAVAILABLE", probe.raw_open_stops)
    if open_stops is None:
        open_stops = []
    symbols = {row["symbol"] for row in orders} | {
        row.get("symbol") for row in open_positions if row.get("symbol")
    }
    historical_result = await part(
        "HISTORY_POSITIONS_UNAVAILABLE", lambda: _history_positions(probe, symbols),
    )
    historical_positions, position_history_complete = historical_result or ([], False)
    finished_result = await part("FINISHED_STOPS_UNAVAILABLE", lambda: _finished_stops(probe))
    finished_stops, stop_history_complete = finished_result or ([], False)
    counts = await part("OPEN_ORDER_COUNTS_UNAVAILABLE", probe.raw_open_order_counts)
    position_mode = await part("POSITION_MODE_UNAVAILABLE", probe.raw_position_mode)
    assets = await part("ACCOUNT_ASSETS_UNAVAILABLE", probe.raw_account_assets)
    binding = await part(
        "ACCOUNT_IDENTITY_UNAVAILABLE", lambda: binding_reader(
            key=key, secret=secret, pinned_uid_sha256=pinned_uid_sha256,
            client=probe._client.client,
        )
    )
    leverage_rows = []
    for symbol in sorted(symbols):
        rows = await part("POSITION_LEVERAGE_UNAVAILABLE", lambda s=symbol: probe.raw_position_leverage(s))
        if rows is not None:
            leverage_rows.extend(rows)
    order_deals: dict[str, tuple[dict[str, Any], ...]] = {}
    for order in orders:
        oid = order["orderId"]
        deals = await part("ORDER_DEALS_UNAVAILABLE", lambda oid=oid: probe.raw_order_deal_details(oid))
        if deals is not None:
            order_deals[oid] = tuple(deals)
    usdt = next((row for row in (assets or []) if row.get("currency") == "USDT"), {})
    return V40IncidentEvidenceBundle(
        scope=scope,
        window_start_ms=window_start_ms,
        window_end_ms=window_end_ms,
        orders=tuple(orders),
        order_deals=order_deals,
        open_positions=tuple(_position_summary(row) for row in open_positions),
        historical_positions=tuple(historical_positions),
        open_stops=tuple(_stop_summary(row) for row in open_stops),
        finished_stops=tuple(finished_stops),
        order_counts=counts or {},
        position_mode=position_mode,
        account_equity_usdt=str(usdt.get("equity")) if usdt.get("equity") is not None else None,
        available_balance_usdt=(
            str(usdt.get("availableBalance"))
            if usdt.get("availableBalance") is not None else None
        ),
        account_uid_bound=bool(binding and binding.account_uid_bound is True),
        cross_margin_rows=tuple(leverage_rows),
        order_history_complete=order_history_complete,
        position_history_complete=position_history_complete,
        stop_history_complete=stop_history_complete,
        errors=tuple(errors),
    )


def assess_incident_disposition(bundle: V40IncidentEvidenceBundle) -> V40IncidentDispositionReport:
    """Distinguish verified recovery from unresolved or unexpected evidence."""
    unresolved: list[str] = list(bundle.errors)
    unexpected: list[str] = []
    identity_ok = (
        bundle.account_uid_bound is True
        and bundle.position_mode == 1
        and all(row.get("openType") == 2 for row in bundle.cross_margin_rows)
    )
    if not identity_ok:
        unresolved.append("IDENTITY_MISMATCH")
    if any(value != 0 for value in bundle.order_counts.values()):
        unexpected.append("OPEN_ORDER_COUNTS_NONZERO")
    if bundle.open_positions:
        unexpected.append("OPEN_POSITIONS_PRESENT")
    if bundle.open_stops:
        unexpected.append("OPEN_STOPS_PRESENT")
    if not bundle.order_history_complete:
        unresolved.append("ORDER_HISTORY_INCOMPLETE")
        order_outcome = "ORDER_OUTCOME_UNKNOWN"
        unresolved.append("ORDER_OUTCOME_UNKNOWN")
    if not bundle.position_history_complete:
        unresolved.append("POSITION_HISTORY_INCOMPLETE")
    if not bundle.stop_history_complete:
        unresolved.append("STOP_HISTORY_INCOMPLETE")

    order_outcome = "NO_ORDER_OBSERVED"
    order_post: bool | None = False if bundle.order_history_complete else None
    if bundle.orders:
        order_post = True
        order_outcome = "ORDER_OBSERVED_RECONCILED"
        for order in bundle.orders:
            oid = order["orderId"]
            deals = bundle.order_deals.get(oid)
            volume = float(order["dealVol"] or 0)
            if order["state"] not in (3, 4, 5):
                order_outcome = "ORDER_OUTCOME_UNKNOWN"
                unresolved.append("ORDER_STATE_UNRESOLVED")
            if volume > 0 and not order["dealAvgPrice"]:
                order_outcome = "ORDER_OUTCOME_UNKNOWN"
                unresolved.append("ORDER_PRICE_UNVERIFIED")
            if deals is None:
                order_outcome = "ORDER_OUTCOME_UNKNOWN"
                unresolved.append("ORDER_DEALS_UNAVAILABLE")
                continue
            trade_ids = [str(row.get("id")) for row in deals]
            if len(set(trade_ids)) != len(trade_ids):
                order_outcome = "ORDER_OUTCOME_UNKNOWN"
                unresolved.append("ORDER_DEAL_IDENTITY_DUPLICATE")
            if volume > 0 and not deals:
                order_outcome = "ORDER_OUTCOME_UNKNOWN"
                unresolved.append("ORDER_DEALS_EMPTY")
            try:
                if volume > 0 and abs(sum(float(row["vol"]) for row in deals) - volume) > 1e-8:
                    order_outcome = "ORDER_OUTCOME_UNKNOWN"
                    unresolved.append("ORDER_DEAL_VOLUME_MISMATCH")
            except (TypeError, ValueError):
                order_outcome = "ORDER_OUTCOME_UNKNOWN"
                unresolved.append("ORDER_DEAL_VOLUME_INVALID")
    elif not bundle.order_history_complete:
        order_outcome = "ORDER_OUTCOME_UNKNOWN"
        unresolved.append("ORDER_OUTCOME_UNKNOWN")

    flat = not unexpected
    if not flat:
        status = "UNEXPECTED_EXCHANGE_ACTIVITY"
    elif not identity_ok:
        status = "IDENTITY_MISMATCH"
    elif unresolved:
        status = "RECOVERY_EVIDENCE_INCOMPLETE"
    else:
        status = "RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING"
    return V40IncidentDispositionReport(
        scope=bundle.scope,
        window_start_ms=bundle.window_start_ms,
        window_end_ms=bundle.window_end_ms,
        status=status,
        verified_recovery=status == "RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING",
        order_post_may_have_occurred=order_post,
        order_outcome=order_outcome,
        unresolved=tuple(dict.fromkeys(unresolved)),
        unexpected_activity=tuple(unexpected),
        identity_verified=identity_ok,
        flat_account_observed=flat,
        evidence_sha256=bundle.evidence_sha256(),
    )
