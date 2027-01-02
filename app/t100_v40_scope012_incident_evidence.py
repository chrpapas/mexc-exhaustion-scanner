"""Read-only scope-012 incident evidence and nonauthorizing disposition.

The collector uses signed GETs only. It never submits an order, changes an
incident row or asserts a permit. ``order_post_may_have_occurred`` is tri-state:
true only for an order created inside the incident window, false only with
verified complete order history, and None when absence cannot be proven.

History endpoints differ. Orders and historical positions may return a
metadata-bearing page that can support a complete census. The finished-stop
endpoint returns bare arrays only; those are positive evidence and are never
treated as proof that the history is complete. Position and stop records are
reconciled against the incident window and the observed orders/deals. Any
unexplained or incomplete evidence prevents a verified disposition.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_v40_account_uid_binding import read_v40_account_uid_binding
from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012

PAGE = 100
MAX_PAGES = 1000
MAX_WINDOW_MS = 86_400_000
_SYMBOL = re.compile(r"[A-Z0-9]+_USDT")
_ASCII_DIGITS = re.compile(r"[0-9]+")
_ORDER_COUNT_KEYS = frozenset({
    "sumCount", "limitOrderCount", "stopOrderCount", "planOrderCount",
    "trackOrderCount",
})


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


class V40IncidentEvidenceError(ValueError):
    """Fixed evidence reason, never a raw venue/SQL/HTTP message."""


def _timestamp(row: dict[str, Any], key: str) -> int | None:
    value = row.get(key)
    if type(value) is not int or value <= 0:
        return None
    return value


def _require_timestamp(row: dict[str, Any], key: str) -> int:
    value = _timestamp(row, key)
    if value is None:
        raise V40IncidentEvidenceError("TIMESTAMP_INVALID")
    return value


def _require_chronology(create: int, update: int) -> None:
    if update < create:
        raise V40IncidentEvidenceError("TIMESTAMP_INVALID")


def _positive_id(value: Any, code: str) -> str:
    if type(value) is int and value > 0:
        return str(value)
    if type(value) is str and _ASCII_DIGITS.fullmatch(value) and int(value) > 0:
        return str(int(value))
    raise V40IncidentEvidenceError(code)


def _nonnegative_id(value: Any, code: str) -> str:
    if value is None or value == "":
        return "0"
    if type(value) is int and value >= 0:
        return str(value)
    if type(value) is str and _ASCII_DIGITS.fullmatch(value):
        return str(int(value))
    raise V40IncidentEvidenceError(code)


def _decimal(
    value: Any, *, positive: bool = False, nonnegative: bool = False,
) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not parsed.is_finite():
        return None
    if positive and parsed <= 0:
        return None
    if nonnegative and parsed < 0:
        return None
    return parsed


def _symbol(value: Any, code: str) -> str:
    if type(value) is not str or _SYMBOL.fullmatch(value) is None:
        raise V40IncidentEvidenceError(code)
    return value


def _order_summary(row: dict[str, Any]) -> dict[str, Any]:
    create = _require_timestamp(row, "createTime")
    update = _require_timestamp(row, "updateTime")
    _require_chronology(create, update)
    return {
        "orderId": _positive_id(row.get("orderId"), "ORDER_IDENTITY_INVALID"),
        "symbol": _symbol(row.get("symbol"), "ORDER_SYMBOL_INVALID"),
        "side": row.get("side"),
        "state": row.get("state"),
        "externalOid": row.get("externalOid"),
        "positionId": _nonnegative_id(
            row.get("positionId"), "ORDER_POSITION_IDENTITY_INVALID",
        ),
        "vol": str(row.get("vol")),
        "dealVol": str(row.get("dealVol")),
        "dealAvgPrice": str(row.get("dealAvgPrice")),
        "createTime": create,
        "updateTime": update,
    }


def _position_summary(
    row: dict[str, Any], *, expected_symbol: str | None = None,
) -> dict[str, Any]:
    create = _require_timestamp(row, "createTime")
    update = _require_timestamp(row, "updateTime")
    _require_chronology(create, update)
    symbol = _symbol(row.get("symbol"), "POSITION_SYMBOL_INVALID")
    if expected_symbol is not None and symbol != expected_symbol:
        raise V40IncidentEvidenceError("POSITION_SYMBOL_MISMATCH")
    return {
        "positionId": _positive_id(
            row.get("positionId"), "POSITION_IDENTITY_INVALID",
        ),
        "symbol": symbol,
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
        "createTime": create,
        "updateTime": update,
    }


def _stop_summary(
    row: dict[str, Any], *, expected_finished: int | None = None,
) -> dict[str, Any]:
    stop_id = row.get("id")
    if stop_id is None or stop_id == "":
        stop_id = row.get("stopPlanOrderId")
    create = _timestamp(row, "createTime")
    update = _timestamp(row, "updateTime")
    if create is None and update is None:
        raise V40IncidentEvidenceError("TIMESTAMP_INVALID")
    if row.get("createTime") is not None and create is None:
        raise V40IncidentEvidenceError("TIMESTAMP_INVALID")
    if row.get("updateTime") is not None and update is None:
        raise V40IncidentEvidenceError("TIMESTAMP_INVALID")
    if create is not None and update is not None:
        _require_chronology(create, update)
    finished = row.get("isFinished")
    if type(finished) is not int or finished not in (0, 1):
        raise V40IncidentEvidenceError("STOP_STATE_INVALID")
    if expected_finished is not None and finished != expected_finished:
        raise V40IncidentEvidenceError("STOP_STATE_INVALID")
    if type(row.get("state")) is not int:
        raise V40IncidentEvidenceError("STOP_STATE_INVALID")
    return {
        "id": _positive_id(stop_id, "STOP_IDENTITY_INVALID"),
        "positionId": _positive_id(
            row.get("positionId"), "STOP_IDENTITY_INVALID",
        ),
        "symbol": _symbol(row.get("symbol"), "STOP_SYMBOL_INVALID"),
        "state": row.get("state"),
        "isFinished": finished,
        "positionType": row.get("positionType"),
        "orderId": _nonnegative_id(
            row.get("orderId"), "STOP_IDENTITY_INVALID",
        ),
        "placeOrderId": _nonnegative_id(
            row.get("placeOrderId"), "STOP_IDENTITY_INVALID",
        ),
        "triggerSide": row.get("triggerSide"),
        "errorCode": row.get("errorCode"),
        "stopLossType": row.get("stopLossType"),
        "stopLossReverse": row.get("stopLossReverse"),
        "lossTrend": row.get("lossTrend"),
        "stopLossPrice": str(row.get("stopLossPrice")),
        "vol": str(row.get("vol")),
        "realityVol": str(row.get("realityVol")),
        "volType": row.get("volType"),
        "profitLossVolType": row.get("profitLossVolType"),
        "createTime": create,
        "updateTime": update,
    }


def _complete_page(
    raw: Any, page: int, size: int,
) -> tuple[list[dict[str, Any]], bool, int | None, int | None]:
    """Return rows, metadata completeness, totalPage and totalCount.

    A metadata object is the only shape that can prove a complete census. A
    bare array is positive row evidence only; it never proves that later rows
    do not exist. Page metadata must be internally consistent and stable.
    """
    if type(raw) is dict:
        rows = raw.get("resultList")
        meta = tuple(
            raw.get(key)
            for key in ("pageSize", "currentPage", "totalPage", "totalCount")
        )
        if (
            type(rows) is not list
            or any(type(value) is not int for value in meta)
        ):
            raise V40IncidentEvidenceError(
                "HISTORY_PAGINATION_METADATA_INVALID",
            )
        if any(type(row) is not dict for row in rows):
            raise V40IncidentEvidenceError("HISTORY_ROWS_INVALID")
        page_size, current_page, total_page, total_count = meta
        if (
            page_size != size or current_page != page
            or total_page < 0 or total_count < 0
            or len(rows) > size
        ):
            raise V40IncidentEvidenceError(
                "HISTORY_PAGINATION_METADATA_INVALID",
            )
        if total_count == 0:
            if total_page != 0 or page != 1 or rows:
                raise V40IncidentEvidenceError(
                    "HISTORY_PAGINATION_METADATA_INVALID",
                )
            return rows, True, total_page, total_count
        if total_page != (total_count + size - 1) // size:
            raise V40IncidentEvidenceError(
                "HISTORY_PAGINATION_METADATA_INVALID",
            )
        if page > total_page:
            raise V40IncidentEvidenceError(
                "HISTORY_PAGINATION_METADATA_INVALID",
            )
        expected_rows = (
            size if page < total_page else total_count - (page - 1) * size
        )
        if len(rows) != expected_rows:
            raise V40IncidentEvidenceError(
                "HISTORY_ROW_COUNT_MISMATCH",
            )
        return rows, True, total_page, total_count
    if type(raw) is list:
        if any(type(row) is not dict for row in raw):
            raise V40IncidentEvidenceError("HISTORY_ROWS_INVALID")
        if len(raw) > size:
            raise V40IncidentEvidenceError("HISTORY_ROWS_INVALID")
        # A bare array is positive row evidence only, never a complete census.
        return raw, False, None, None
    raise V40IncidentEvidenceError("HISTORY_RESPONSE_INVALID")


def _page_shape(metadata: bool) -> str:
    return "metadata" if metadata else "array"


def _unstable(expected: tuple[int, int] | None, actual: tuple[int, int]) -> bool:
    return expected is not None and actual != expected


async def _orders(probe: ReadOnlyMexcProbe) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    page = 1
    expected: tuple[int, int] | None = None
    shape: str | None = None
    complete = True
    while True:
        raw = await probe.raw_history_orders_page(page=page, size=PAGE)
        page_rows, metadata, total_page, total_count = _complete_page(
            raw, page, PAGE,
        )
        current_shape = _page_shape(metadata)
        if shape is None:
            shape = current_shape
        elif shape != current_shape:
            raise V40IncidentEvidenceError("HISTORY_METADATA_UNSTABLE")
        if metadata:
            if _unstable(expected, (total_page or 0, total_count or 0)):
                raise V40IncidentEvidenceError("HISTORY_METADATA_UNSTABLE")
            expected = (total_page or 0, total_count or 0)
        rows.extend(page_rows)
        if not metadata:
            complete = False
            break
        if total_page == 0 or page >= (total_page or 0):
            break
        page += 1
        if page > MAX_PAGES:
            raise V40IncidentEvidenceError("HISTORY_PAGINATION_UNBOUNDED")
    if expected is not None and len(rows) != expected[1]:
        raise V40IncidentEvidenceError("HISTORY_ROW_COUNT_MISMATCH")
    summaries = [_order_summary(row) for row in rows]
    if len({row["orderId"] for row in summaries}) != len(summaries):
        raise V40IncidentEvidenceError("HISTORY_DUPLICATE_ORDER_ID")
    return summaries, complete


async def _history_positions(
    probe: ReadOnlyMexcProbe, symbols: set[str],
) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    complete = True
    for symbol in sorted(symbols):
        symbol_rows: list[dict[str, Any]] = []
        page = 1
        expected: tuple[int, int] | None = None
        shape: str | None = None
        while True:
            raw = await probe.raw_history_positions_page(
                symbol, page=page, size=PAGE,
            )
            page_rows, metadata, total_page, total_count = _complete_page(
                raw, page, PAGE,
            )
            current_shape = _page_shape(metadata)
            if shape is None:
                shape = current_shape
            elif shape != current_shape:
                raise V40IncidentEvidenceError("HISTORY_METADATA_UNSTABLE")
            if metadata:
                if _unstable(expected, (total_page or 0, total_count or 0)):
                    raise V40IncidentEvidenceError(
                        "HISTORY_METADATA_UNSTABLE",
                    )
                expected = (total_page or 0, total_count or 0)
            symbol_rows.extend(page_rows)
            if not metadata:
                complete = False
                break
            if total_page == 0 or page >= (total_page or 0):
                break
            page += 1
            if page > MAX_PAGES:
                raise V40IncidentEvidenceError(
                    "HISTORY_PAGINATION_UNBOUNDED",
                )
        if expected is not None and len(symbol_rows) != expected[1]:
            raise V40IncidentEvidenceError("HISTORY_ROW_COUNT_MISMATCH")
        summaries = [
            _position_summary(row, expected_symbol=symbol)
            for row in symbol_rows
        ]
        rows.extend(summaries)
    if len({row["positionId"] for row in rows}) != len(rows):
        raise V40IncidentEvidenceError("HISTORY_DUPLICATE_POSITION_ID")
    return rows, complete


async def _finished_stops(
    probe: ReadOnlyMexcProbe,
) -> tuple[list[dict[str, Any]], bool]:
    rows: list[dict[str, Any]] = []
    page = 1
    expected: tuple[int, int] | None = None
    shape: str | None = None
    complete = True
    while True:
        raw = await probe.raw_stop_page(page, PAGE, is_finished=1)
        page_rows, metadata, total_page, total_count = _complete_page(
            raw, page, PAGE,
        )
        current_shape = _page_shape(metadata)
        if shape is None:
            shape = current_shape
        elif shape != current_shape:
            raise V40IncidentEvidenceError("HISTORY_METADATA_UNSTABLE")
        if metadata:
            if _unstable(expected, (total_page or 0, total_count or 0)):
                raise V40IncidentEvidenceError("HISTORY_METADATA_UNSTABLE")
            expected = (total_page or 0, total_count or 0)
        rows.extend(page_rows)
        if not metadata:
            # The real endpoint returns arrays without a total. A short or
            # empty page is positive evidence only, never proof of exhaustion.
            complete = False
            if len(page_rows) < PAGE:
                break
        elif total_page == 0 or page >= (total_page or 0):
            break
        page += 1
        if page > MAX_PAGES:
            raise V40IncidentEvidenceError("HISTORY_PAGINATION_UNBOUNDED")
    if expected is not None and len(rows) != expected[1]:
        raise V40IncidentEvidenceError("HISTORY_ROW_COUNT_MISMATCH")
    summaries = [_stop_summary(row, expected_finished=1) for row in rows]
    if len({row["id"] for row in summaries}) != len(summaries):
        raise V40IncidentEvidenceError("HISTORY_DUPLICATE_STOP_ID")
    return summaries, complete


def _order_touches_window(
    order: dict[str, Any], start: int, end: int,
) -> bool:
    create = order["createTime"]
    update = order["updateTime"]
    return (
        start <= create <= end
        or (create < start and start <= update <= end)
    )


async def _open_positions(
    probe: ReadOnlyMexcProbe,
) -> list[dict[str, Any]]:
    try:
        rows = await probe.raw_open_positions()
        if type(rows) is not list or any(type(row) is not dict for row in rows):
            raise V40IncidentEvidenceError("OPEN_POSITIONS_INVALID")
        summaries = [_position_summary(row) for row in rows]
    except V40IncidentEvidenceError:
        raise V40IncidentEvidenceError("OPEN_POSITIONS_INVALID") from None
    if len({row["positionId"] for row in summaries}) != len(summaries):
        raise V40IncidentEvidenceError("OPEN_POSITIONS_INVALID")
    return summaries


async def _open_stops(probe: ReadOnlyMexcProbe) -> list[dict[str, Any]]:
    try:
        rows = await probe.raw_open_stops()
        if type(rows) is not list or any(type(row) is not dict for row in rows):
            raise V40IncidentEvidenceError("OPEN_STOPS_INVALID")
        summaries = [
            _stop_summary(row, expected_finished=0) for row in rows
        ]
    except V40IncidentEvidenceError:
        raise V40IncidentEvidenceError("OPEN_STOPS_INVALID") from None
    if len({row["id"] for row in summaries}) != len(summaries):
        raise V40IncidentEvidenceError("OPEN_STOPS_INVALID")
    return summaries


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
        or window_end_ms - window_start_ms > MAX_WINDOW_MS
    ):
        raise ValueError("INCIDENT_WINDOW_OR_SCOPE_INVALID")
    errors: list[str] = []

    async def part(code: str, fn):
        try:
            return await fn()
        except V40IncidentEvidenceError as error:
            errors.append(str(error) or code)
            return None
        except Exception:
            errors.append(code)
            return None

    orders_result = await part(
        "HISTORY_ORDERS_UNAVAILABLE", lambda: _orders(probe),
    )
    orders, order_history_complete = orders_result or ([], False)

    open_positions = await part(
        "OPEN_POSITIONS_UNAVAILABLE", lambda: _open_positions(probe),
    )
    open_positions = open_positions or []
    open_stops = await part(
        "OPEN_STOPS_UNAVAILABLE", lambda: _open_stops(probe),
    )
    open_stops = open_stops or []

    finished_result = await part(
        "FINISHED_STOPS_UNAVAILABLE", lambda: _finished_stops(probe),
    )
    finished_stops, stop_history_complete = finished_result or ([], False)

    symbols = {order["symbol"] for order in orders}
    symbols.update(position["symbol"] for position in open_positions)
    symbols.update(stop["symbol"] for stop in open_stops)
    symbols.update(stop["symbol"] for stop in finished_stops)

    historical_result = await part(
        "HISTORY_POSITIONS_UNAVAILABLE",
        lambda: _history_positions(probe, symbols),
    )
    historical_positions, position_history_complete = (
        historical_result or ([], False)
    )

    counts = await part(
        "OPEN_ORDER_COUNTS_UNAVAILABLE", probe.raw_open_order_counts,
    )
    if counts is not None and (
        type(counts) is not dict
        or set(counts) != _ORDER_COUNT_KEYS
        or any(type(value) is not int or value < 0 for value in counts.values())
        or counts["sumCount"] != sum(
            counts[key] for key in _ORDER_COUNT_KEYS if key != "sumCount"
        )
    ):
        errors.append("OPEN_ORDER_COUNTS_INVALID")
        counts = None
    position_mode = await part(
        "POSITION_MODE_UNAVAILABLE", probe.raw_position_mode,
    )
    assets = await part(
        "ACCOUNT_ASSETS_UNAVAILABLE", probe.raw_account_assets,
    )
    if assets is not None and (
        type(assets) is not list
        or any(type(row) is not dict for row in assets)
    ):
        errors.append("ACCOUNT_ASSETS_INVALID")
        assets = None
    binding = await part(
        "ACCOUNT_IDENTITY_UNAVAILABLE",
        lambda: binding_reader(
            key=key, secret=secret, pinned_uid_sha256=pinned_uid_sha256,
        ),
    )

    leverage_rows: list[dict[str, Any]] = []
    for symbol in sorted(symbols):
        rows = await part(
            "POSITION_LEVERAGE_UNAVAILABLE",
            lambda symbol=symbol: probe.raw_position_leverage(symbol),
        )
        if rows is not None:
            if (
                type(rows) is not list or not rows
                or any(type(row) is not dict for row in rows)
            ):
                errors.append("POSITION_LEVERAGE_UNAVAILABLE")
            else:
                leverage_rows.extend(rows)
    if symbols and not leverage_rows:
        errors.append("POSITION_LEVERAGE_UNAVAILABLE")

    order_deals: dict[str, tuple[dict[str, Any], ...]] = {}
    for order in orders:
        if not _order_touches_window(order, window_start_ms, window_end_ms):
            continue
        order_id = order["orderId"]
        deals = await part(
            "ORDER_DEALS_UNAVAILABLE",
            lambda order_id=order_id: probe.raw_order_deal_details(order_id),
        )
        if deals is not None:
            if (
                type(deals) is not list
                or any(type(row) is not dict for row in deals)
            ):
                errors.append("ORDER_DEALS_RESPONSE_INVALID")
            else:
                order_deals[order_id] = tuple(deals)

    usdt = next(
        (
            row for row in (assets or [])
            if type(row) is dict and row.get("currency") == "USDT"
        ),
        {},
    )
    return V40IncidentEvidenceBundle(
        scope=scope,
        window_start_ms=window_start_ms,
        window_end_ms=window_end_ms,
        orders=tuple(orders),
        order_deals=order_deals,
        open_positions=tuple(open_positions),
        historical_positions=tuple(historical_positions),
        open_stops=tuple(open_stops),
        finished_stops=tuple(finished_stops),
        order_counts=counts or {},
        position_mode=position_mode,
        account_equity_usdt=(
            str(usdt.get("equity"))
            if usdt.get("equity") is not None else None
        ),
        available_balance_usdt=(
            str(usdt.get("availableBalance"))
            if usdt.get("availableBalance") is not None else None
        ),
        account_uid_bound=bool(
            binding and getattr(binding, "account_uid_bound", False) is True
        ),
        cross_margin_rows=tuple(leverage_rows),
        order_history_complete=order_history_complete,
        position_history_complete=position_history_complete,
        stop_history_complete=stop_history_complete,
        errors=tuple(dict.fromkeys(errors)),
    )


def _position_closed(row: dict[str, Any]) -> bool | None:
    hold = _decimal(row.get("holdVol"), nonnegative=True)
    close = _decimal(row.get("closeVol"), nonnegative=True)
    if hold is None or close is None:
        return None
    return hold == 0 and close > 0


def _reconcile_order(
    order: dict[str, Any],
    bundle: V40IncidentEvidenceBundle,
    *,
    historical_by_id: dict[str, dict[str, Any]],
    open_position_ids: set[str],
    touched_orders: tuple[dict[str, Any], ...],
    executed_stop_position_ids: set[str],
    unresolved: list[str],
    unexpected: list[str],
) -> bool:
    """Reconcile one order against deals and its exact position history."""
    ok = True
    order_id = order["orderId"]
    state = order.get("state")
    side = order.get("side")
    volume = _decimal(order.get("dealVol"), nonnegative=True)
    if volume is None:
        unresolved.append("ORDER_VOLUME_INVALID")
        return False
    if type(side) is not int or side not in (1, 2, 3, 4):
        unresolved.append("ORDER_SIDE_INVALID")
        ok = False
    if state not in (3, 4, 5):
        unresolved.append("ORDER_STATE_UNRESOLVED")
        ok = False
    if state == 3 and volume <= 0:
        unresolved.append("ORDER_FILL_VOLUME_INCONSISTENT")
        ok = False

    deals = bundle.order_deals.get(order_id)
    if volume == 0 and state in (4, 5):
        if deals is None:
            unresolved.append("ORDER_DEALS_UNAVAILABLE")
            ok = False
        elif deals:
            unresolved.append("ORDER_DEALS_UNEXPECTED")
            ok = False
    if volume > 0:
        if _decimal(order.get("dealAvgPrice"), positive=True) is None:
            unresolved.append("ORDER_PRICE_UNVERIFIED")
            ok = False
        if deals is None:
            unresolved.append("ORDER_DEALS_UNAVAILABLE")
            ok = False
        else:
            trade_ids: list[str] = []
            total = Decimal(0)
            for deal in deals:
                if type(deal) is not dict:
                    unresolved.append("ORDER_DEAL_ROW_INVALID")
                    ok = False
                    continue
                try:
                    trade_id = _positive_id(
                        deal.get("id"), "ORDER_DEAL_IDENTITY_INVALID",
                    )
                except V40IncidentEvidenceError as error:
                    unresolved.append(str(error))
                    ok = False
                    continue
                trade_ids.append(trade_id)
                deal_volume = _decimal(deal.get("vol"), positive=True)
                deal_price = _decimal(deal.get("price"), positive=True)
                deal_time = _timestamp(deal, "timestamp")
                if (
                    deal_volume is None or deal_price is None
                    or deal_time is None
                ):
                    unresolved.append("ORDER_DEAL_ROW_INVALID")
                    ok = False
                    continue
                if deal_time < order["createTime"]:
                    unresolved.append("ORDER_DEAL_TIMESTAMP_INVALID")
                    ok = False
                if (
                    deal.get("orderId") is not None
                    and str(deal["orderId"]) != order_id
                ):
                    unresolved.append("ORDER_DEAL_ORDER_MISMATCH")
                    ok = False
                total += deal_volume
            if len(set(trade_ids)) != len(trade_ids):
                unresolved.append("ORDER_DEAL_IDENTITY_DUPLICATE")
                ok = False
            if not deals:
                unresolved.append("ORDER_DEALS_EMPTY")
                ok = False
            elif total != volume:
                unresolved.append("ORDER_DEAL_VOLUME_MISMATCH")
                ok = False

        position_id = order["positionId"]
        if position_id == "0":
            unresolved.append("ORDER_POSITION_IDENTITY_MISSING")
            ok = False
        else:
            position = historical_by_id.get(position_id)
            if position is not None and position["symbol"] != order["symbol"]:
                unresolved.append("ORDER_POSITION_SYMBOL_MISMATCH")
                ok = False
            if position is None and position_id not in open_position_ids:
                if bundle.position_history_complete:
                    unresolved.append("ORDER_POSITION_MISSING")
                    ok = False
            elif position is not None and side in (2, 4):
                close_volume = _decimal(
                    position.get("closeVol"), nonnegative=True,
                )
                if close_volume is None or close_volume < volume:
                    unresolved.append("POSITION_CLOSE_VOLUME_MISMATCH")
                    ok = False
            elif position is not None and side in (1, 3):
                closed = _position_closed(position)
                hold = _decimal(position.get("holdVol"), nonnegative=True)
                if hold is None or closed is None:
                    unresolved.append("POSITION_VOLUME_INVALID")
                    ok = False
                elif hold == 0 and closed:
                    closing = any(
                        other["positionId"] == position_id
                        and other.get("side") in (2, 4)
                        and _decimal(other.get("dealVol"), positive=True)
                        is not None
                        for other in touched_orders
                        if other["orderId"] != order_id
                    ) or position_id in executed_stop_position_ids
                    if not closing:
                        unexpected.append("POSITION_CLOSE_UNRECONCILED")
                        ok = False
    return ok


def assess_incident_disposition(
    bundle: V40IncidentEvidenceBundle,
) -> V40IncidentDispositionReport:
    """Distinguish verified recovery from unresolved or unexpected evidence."""
    start = bundle.window_start_ms
    end = bundle.window_end_ms
    unresolved: list[str] = list(bundle.errors)
    unexpected: list[str] = []

    identity_errors = any(
        error.startswith(
            (
                "ACCOUNT_IDENTITY_", "POSITION_MODE_",
                "POSITION_LEVERAGE_",
            )
        )
        for error in bundle.errors
    )
    uid_unavailable = any(
        error == "ACCOUNT_IDENTITY_UNAVAILABLE"
        for error in bundle.errors
    )
    identity_mismatch = (
        (bundle.account_uid_bound is False and not uid_unavailable)
        or bundle.position_mode == 2
        or any(
            row.get("openType") != 2 for row in bundle.cross_margin_rows
        )
    )
    identity_ok = (
        not identity_mismatch
        and not identity_errors
        and bundle.account_uid_bound is True
        and bundle.position_mode == 1
        and all(
            row.get("openType") == 2 for row in bundle.cross_margin_rows
        )
    )
    if identity_mismatch:
        unresolved.append("IDENTITY_MISMATCH")
    elif not identity_ok:
        unresolved.append("IDENTITY_UNVERIFIED")

    if any(value != 0 for value in bundle.order_counts.values()):
        unexpected.append("OPEN_ORDER_COUNTS_NONZERO")
    if bundle.open_positions:
        unexpected.append("OPEN_POSITIONS_PRESENT")
    if bundle.open_stops:
        unexpected.append("OPEN_STOPS_PRESENT")

    created = [
        order for order in bundle.orders
        if start <= order["createTime"] <= end
    ]
    updated = [
        order for order in bundle.orders
        if order["createTime"] < start and start <= order["updateTime"] <= end
    ]
    created_ids = {row["orderId"] for row in created}
    touched = tuple(created) + tuple(
        order for order in updated
        if order["orderId"] not in created_ids
    )
    touched_ids = {order["orderId"] for order in touched}
    all_order_ids = {order["orderId"] for order in bundle.orders}
    orders_by_id = {order["orderId"]: order for order in bundle.orders}
    touched_position_ids = {
        order["positionId"] for order in touched
        if order["positionId"] != "0"
    }
    open_positions_by_id = {
        position["positionId"]: position
        for position in bundle.open_positions
    }
    open_position_ids = set(open_positions_by_id)
    historical_by_id = {
        position["positionId"]: position
        for position in bundle.historical_positions
    }
    positions_by_id = {**historical_by_id, **open_positions_by_id}
    all_position_ids = set(positions_by_id)

    if created:
        order_post: bool | None = True
    elif bundle.order_history_complete:
        order_post = False
    else:
        order_post = None

    if not bundle.order_history_complete:
        unresolved.append("ORDER_HISTORY_INCOMPLETE")
    if updated:
        unresolved.append("PREEXISTING_ORDER_UPDATED_IN_WINDOW")

    seen_trade_orders: dict[str, str] = {}
    for order_id, deals in bundle.order_deals.items():
        for row in deals:
            if type(row) is not dict:
                continue
            try:
                trade_id = _positive_id(
                    row.get("id"), "ORDER_DEAL_IDENTITY_INVALID",
                )
            except V40IncidentEvidenceError:
                continue
            previous = seen_trade_orders.setdefault(trade_id, order_id)
            if previous != order_id:
                unresolved.append("ORDER_DEAL_IDENTITY_DUPLICATE")

    relevant_positions: list[dict[str, Any]] = []
    for position in bundle.historical_positions:
        position_id = position["positionId"]
        closed = _position_closed(position)
        if closed is None:
            unresolved.append("POSITION_VOLUME_INVALID")
        if (
            position_id in touched_position_ids
            or start <= position["createTime"] <= end
            or start <= position["updateTime"] <= end
        ):
            relevant_positions.append(position)
    relevant_position_ids = {
        position["positionId"] for position in relevant_positions
    }

    relevant_stops: list[dict[str, Any]] = []
    for stop in bundle.finished_stops:
        timestamps = tuple(
            value for value in (stop["createTime"], stop["updateTime"])
            if value is not None
        )
        if (
            any(start <= value <= end for value in timestamps)
            or stop["positionId"] in touched_position_ids
            or stop["positionId"] in relevant_position_ids
            or stop["orderId"] in touched_ids
            or stop["placeOrderId"] in touched_ids
        ):
            relevant_stops.append(stop)

    executed_stop_position_ids: set[str] = set()
    for stop in relevant_stops:
        stop_position_id = stop["positionId"]
        state = stop.get("state")
        trigger = stop.get("triggerSide")
        if stop["isFinished"] != 1:
            unresolved.append("STOP_STATE_INVALID")
        if state not in (2, 3, 4, 5):
            unresolved.append("STOP_STATE_INVALID")
        if type(trigger) is not int or trigger not in (0, 1, 2):
            unresolved.append("STOP_STATE_INVALID")
        linked_position = positions_by_id.get(stop_position_id)
        if (
            linked_position is not None
            and linked_position.get("symbol") != stop["symbol"]
        ):
            unresolved.append("STOP_POSITION_SYMBOL_MISMATCH")
        if state == 3:
            if trigger not in (1, 2) or stop["placeOrderId"] == "0":
                unresolved.append("EXECUTED_STOP_IDENTITY_INCOMPLETE")
            else:
                executed_stop_position_ids.add(stop_position_id)
                linked_order = orders_by_id.get(stop["placeOrderId"])
                reality_text = stop.get("realityVol")
                reality = None
                if reality_text not in (None, "", "None"):
                    reality = _decimal(reality_text, positive=True)
                    if reality is None:
                        unresolved.append("STOP_REALITY_VOLUME_INVALID")
                if linked_order is not None:
                    if linked_order["symbol"] != stop["symbol"]:
                        unresolved.append("STOP_PLACE_ORDER_SYMBOL_MISMATCH")
                    if linked_order["positionId"] not in (
                        "0", stop_position_id,
                    ):
                        unresolved.append(
                            "STOP_PLACE_ORDER_POSITION_MISMATCH",
                        )
                    if linked_order.get("side") not in (2, 4):
                        unresolved.append("STOP_PLACE_ORDER_SIDE_INVALID")
                    if stop["placeOrderId"] not in touched_ids:
                        unresolved.append(
                            "STOP_EXECUTION_ORDER_NOT_IN_WINDOW",
                        )
                    order_volume = _decimal(
                        linked_order.get("dealVol"), positive=True,
                    )
                    if (
                        reality is not None and order_volume is not None
                        and reality != order_volume
                    ):
                        unresolved.append("STOP_REALITY_VOLUME_MISMATCH")
        if (
            stop_position_id not in all_position_ids
            and stop_position_id not in touched_position_ids
        ):
            unexpected.append("FINISHED_STOP_UNACCOUNTED")
        if stop_position_id in open_position_ids:
            unexpected.append("FINISHED_STOP_POSITION_STILL_OPEN")
        for order_id in (stop["orderId"], stop["placeOrderId"]):
            if order_id == "0" or order_id in all_order_ids:
                continue
            if bundle.order_history_complete:
                unexpected.append("FINISHED_STOP_ORDER_UNRECONCILED")
            else:
                unresolved.append("FINISHED_STOP_ORDER_UNVERIFIED")

    for position in relevant_positions:
        position_id = position["positionId"]
        hold = _decimal(position.get("holdVol"), nonnegative=True)
        closed = _position_closed(position)
        if hold is None or closed is None:
            unresolved.append("POSITION_VOLUME_INVALID")
            continue
        if hold > 0:
            if (
                position_id not in open_position_ids
                and bundle.position_history_complete
            ):
                unresolved.append("HISTORICAL_POSITION_STILL_OPEN")
            continue
        if not closed:
            unresolved.append("POSITION_VOLUME_INCONSISTENT")
            continue
        accounted = (
            position_id in touched_position_ids
            or position_id in executed_stop_position_ids
        )
        if not accounted:
            unexpected.append("HISTORICAL_POSITION_UNACCOUNTED")
        closing = any(
            order["positionId"] == position_id
            and order.get("side") in (2, 4)
            and _decimal(order.get("dealVol"), positive=True) is not None
            for order in touched
        ) or position_id in executed_stop_position_ids
        if not closing:
            unexpected.append("POSITION_CLOSE_UNRECONCILED")
        close_volume = _decimal(position.get("closeVol"), nonnegative=True)
        closing_orders = {
            order["orderId"]: order for order in bundle.orders
            if order["positionId"] == position_id
            and order.get("side") in (2, 4)
            and _decimal(order.get("dealVol"), positive=True) is not None
        }
        closing_volume = sum(
            (
                _decimal(row.get("dealVol"), positive=True)
                for row in closing_orders.values()
            ),
            Decimal(0),
        )
        if close_volume is not None:
            if closing_volume > close_volume:
                unexpected.append("POSITION_CLOSE_VOLUME_EXCEEDS")
            elif (
                closing
                and closing_volume < close_volume
                and position_id not in executed_stop_position_ids
                and bundle.order_history_complete
            ):
                unexpected.append("POSITION_CLOSE_VOLUME_INCOMPLETE")

    order_reconciled = True
    for order in touched:
        if not _reconcile_order(
            order, bundle,
            historical_by_id=historical_by_id,
            open_position_ids=open_position_ids,
            touched_orders=touched,
            executed_stop_position_ids=executed_stop_position_ids,
            unresolved=unresolved,
            unexpected=unexpected,
        ):
            order_reconciled = False

    if created:
        order_outcome = (
            "ORDER_OBSERVED_RECONCILED"
            if order_reconciled else "ORDER_OUTCOME_UNKNOWN"
        )
    elif updated:
        order_outcome = "PREEXISTING_ORDER_UPDATED_IN_WINDOW"
    elif not bundle.order_history_complete:
        order_outcome = "ORDER_OUTCOME_UNKNOWN"
        unresolved.append("ORDER_OUTCOME_UNKNOWN")
    else:
        order_outcome = "NO_ORDER_OBSERVED"

    if not bundle.position_history_complete:
        unresolved.append("POSITION_HISTORY_INCOMPLETE")
    if not bundle.stop_history_complete:
        unresolved.append("STOP_HISTORY_INCOMPLETE")

    inventory_unavailable = any(
        error.startswith(
            ("OPEN_POSITIONS_", "OPEN_STOPS_", "OPEN_ORDER_COUNTS_")
        )
        for error in bundle.errors
    )
    flat = not unexpected and not inventory_unavailable

    if unexpected:
        status = "UNEXPECTED_EXCHANGE_ACTIVITY"
    elif identity_mismatch:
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
        verified_recovery=(
            status == "RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING"
        ),
        order_post_may_have_occurred=order_post,
        order_outcome=order_outcome,
        unresolved=tuple(dict.fromkeys(unresolved)),
        unexpected_activity=tuple(dict.fromkeys(unexpected)),
        identity_verified=identity_ok,
        flat_account_observed=flat,
        evidence_sha256=bundle.evidence_sha256(),
    )
