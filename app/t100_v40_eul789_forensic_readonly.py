"""EUL #789 read-only forensic collection and terminal classification.

The unresolved legacy EUL intent has no exchange order id in PostgreSQL, so
SQL alone can never say whether a venue POST happened. This module collects
complete, authenticated GET evidence for the exact deterministic externalOid,
the account-wide all-state order history, deal details, historical positions,
finished/current stops, open exposure and hedge mode. It then classifies the
intent as exactly one of:

  PROVEN_NONTRADE          a positively observed no-position outcome
  PROVEN_COMPLETED_TRADE   an exact filled entry with a closed position
  INSUFFICIENT_EVIDENCE    anything incomplete, unstable or contradictory

It is deliberately read-only: SELECT-only SQL in one REPEATABLE READ
transaction and signed GETs only. It never posts, cancels, amends, releases a
slot, resets a latch, writes an archival row or authorizes trading. The
explicit 2040 mapping is confined to the exact external-order lookup and is
positive venue evidence, not proof that no POST was attempted.

The retirement command (``app.t100_v40_legacy_retirement``) re-runs this
classifier inside its write transaction and refuses to proceed unless the
same terminal classification is proven.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Protocol

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_execution import deterministic_t100_entry_oid
from app.t100_live_guardian_readonly_once import (
    GetOnlyMexcTransport, GuardianOnceHalted,
)
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_executor_assembly import V40FirstPilotGetOnly

FLAG = "T100_V40_EUL789_FORENSIC_READONLY"
PROFILE = "DEDICATED_WEB_PILOT"
SIGNAL_ID = 789
SYMBOL = "EUL_USDT"
OID = deterministic_t100_entry_oid(SIGNAL_ID, SYMBOL)

HISTORY_PATH = "/api/v1/private/order/list/history_orders"
STOP_HISTORY_PATH = "/api/v1/private/stoporder/list/orders"
HISTORY_STATES = "1,2,3,4,5"
HISTORY_PAGE_SIZE = 100
MAX_HISTORY_PAGES = 20
POSITION_PAGE_SIZE = 100
MAX_POSITION_PAGES = 20
STOP_PAGE_SIZE = 100
MAX_STOP_PAGES = 10

ORDER_FINISHED = 3
ORDER_CANCELED = 4
ORDER_INVALID = 5
SIDE_CLOSE_SHORT = 2
SIDE_OPEN_SHORT = 3
POSITION_SHORT = 2
POSITION_CLOSED = 3

PROVEN_NONTRADE = "PROVEN_NONTRADE"
PROVEN_COMPLETED_TRADE = "PROVEN_COMPLETED_TRADE"
INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"

STATUS_PROVEN_NONTRADE = "V40_EUL789_FORENSIC_PROVEN_NONTRADE_READONLY"
STATUS_PROVEN_COMPLETED = "V40_EUL789_FORENSIC_PROVEN_COMPLETED_TRADE_READONLY"
STATUS_INSUFFICIENT = "V40_EUL789_FORENSIC_INSUFFICIENT_EVIDENCE_READONLY"
STATUS_ALREADY_RETIRED = "V40_EUL789_FORENSIC_ALREADY_RETIRED_READONLY"
STATUS_DISABLED = "V40_EUL789_FORENSIC_DISABLED"
STATUS_CONFIG_INVALID = "V40_EUL789_FORENSIC_CONFIG_INVALID"
STATUS_CONNECTION_FAILED = "V40_EUL789_FORENSIC_CONNECTION_OR_TIMEOUT"

OPEN_COUNT_KEYS = (
    "sumCount", "limitOrderCount", "planOrderCount",
    "trackOrderCount", "stopOrderCount",
)
ACCOUNT_SCOPE_KEYS = ("positionId", "symbol", "holdVol", "positionType")

_SLOT_SQL = """
SELECT signal_id,symbol,external_oid,state,holder_id,fencing_token,
       modeled_notional_usdt,snapshot_observed_at
FROM public.t100_live_v40_slot_reservations
WHERE signal_id=$1 AND symbol=$2 AND external_oid=$3
ORDER BY signal_id
"""
_INTENT_SQL = """
SELECT id,signal_id,symbol,external_oid,state,exchange_order_id,
       failure_reason,reference_price,notional_usdt,volume_contracts,
       stop_price
FROM public.t100_live_order_intents
WHERE signal_id=$1 AND symbol=$2 AND external_oid=$3
ORDER BY id
"""
_CLAIM_SQL = """
SELECT signal_id,external_oid,holder_id,fencing_token,state
FROM public.t100_live_v40_dispatch_claims
WHERE signal_id=$1 AND external_oid=$2
ORDER BY signal_id
"""
_COUNTS_SQL = """
SELECT
  (SELECT count(*)::int FROM public.t100_live_position_checkpoints
    WHERE external_oid=$1) AS checkpoints,
  (SELECT count(*)::int FROM public.t100_live_position_checkpoint_revisions r
    JOIN public.t100_live_position_checkpoints c
      ON c.position_id=r.position_id
    WHERE c.external_oid=$1) AS revisions,
  (SELECT count(*)::int FROM public.t100_live_order_fill_sets f
    JOIN public.t100_live_order_intents i
      ON i.exchange_order_id=f.order_id
    WHERE i.signal_id=$3 AND i.external_oid=$1) AS fill_sets,
  (SELECT count(*)::int FROM public.t100_live_order_fills x
    JOIN public.t100_live_order_fill_sets f ON f.order_id=x.order_id
    JOIN public.t100_live_order_intents i
      ON i.exchange_order_id=f.order_id
    WHERE i.signal_id=$3 AND i.external_oid=$1) AS fills,
  (SELECT count(*)::int FROM public.t100_live_stop_amendments a
    WHERE EXISTS (
      SELECT 1 FROM public.t100_live_position_checkpoints c
      WHERE c.external_oid=$1 AND c.position_id=a.position_id
        AND c.symbol=$2)) AS stop_amendments,
  (SELECT count(*)::int FROM public.t100_live_final_position_accounting a
    WHERE EXISTS (
      SELECT 1 FROM public.t100_live_position_checkpoints c
      WHERE c.external_oid=$1 AND c.position_id=a.position_id
        AND c.symbol=$2)) AS final_accounting,
  (SELECT count(*)::int FROM public.t100_live_vol30_parents
    WHERE status IN ('ACTIVE','HALTED')) AS legacy_parent_total,
  (SELECT count(*)::int FROM public.t100_live_vol30_children
    WHERE state IN ('PREPARED','SUBMITTING','UNKNOWN','ACK','PARTIAL','HALTED'))
    AS legacy_child_total
"""
_LEASE_SQL = """
SELECT fencing_token,lease_expires_at<=clock_timestamp() AS expired
FROM public.t100_live_executor_leases
WHERE lease_name='t100-live-executor'
"""
_GUARDIAN_SQL = """
SELECT critical_latched,
       observed_at>=clock_timestamp()-interval '120 seconds' AS recent
FROM public.t100_guardian_incident_state
WHERE scope_sha256=$1
"""
_GUARDIAN_OUTBOX_COUNT_SQL = """
SELECT count(*)::int
FROM public.t100_guardian_incident_outbox
WHERE scope_sha256=$1
"""
_RETIREMENT_TABLE_SQL = """
SELECT to_regclass('public.t100_v40_legacy_retirements') IS NOT NULL AS present
"""
_RETIREMENT_SQL = """
SELECT retirement_id,classification,evidence_sha256,epoch_id,applied_at
FROM public.t100_v40_legacy_retirements
WHERE signal_id=$1 AND external_oid=$2
ORDER BY applied_at
"""


class ForensicHalted(RuntimeError):
    """Fixed redacted code; never carries SQL or venue payload text."""


@dataclass(frozen=True)
class ExactOrderObservation:
    observation: str
    order: dict[str, Any] | None = None


class Eul789ForensicReader(Protocol):
    async def exact_order(self, symbol: str, external_oid: str) -> ExactOrderObservation: ...
    async def order_history_page(self, symbol: str, *, page: int, size: int) -> Any: ...
    async def order_deals(self, order_id: str) -> Any: ...
    async def history_positions_page(self, symbol: str, *, page: int, size: int) -> Any: ...
    async def finished_stops_page(self, *, page: int, size: int) -> Any: ...
    async def open_positions(self) -> Any: ...
    async def open_stops(self) -> Any: ...
    async def open_order_counts(self) -> Any: ...
    async def position_mode(self) -> Any: ...


class V40Eul789ForensicGetOnly(V40FirstPilotGetOnly):
    """Fixed EUL789 GET allowlist plus the documented 2040 exact absence."""

    @classmethod
    def _allowed(cls, path: str) -> bool:
        return path in (HISTORY_PATH, STOP_HISTORY_PATH) or super()._allowed(path)

    async def _private_get(
        self, path: str, params: dict[str, Any] | None = None,
    ) -> Any:
        if path == HISTORY_PATH:
            if (
                type(params) is not dict
                or set(params) != {"symbol", "states", "page_num", "page_size"}
                or params.get("symbol") != SYMBOL
                or params.get("states") != HISTORY_STATES
                or type(params.get("page_num")) is not int
                or type(params.get("page_size")) is not int
            ):
                raise GuardianOnceHalted("EUL789_HISTORY_QUERY_NOT_ALLOWLISTED")
        if path == STOP_HISTORY_PATH:
            if (
                type(params) is not dict
                or set(params) != {
                    "symbol", "page_num", "page_size", "is_finished",
                }
                or params.get("symbol") != SYMBOL
                or params.get("is_finished") != 1
                or type(params.get("page_num")) is not int
                or type(params.get("page_size")) is not int
            ):
                raise GuardianOnceHalted("EUL789_STOP_QUERY_NOT_ALLOWLISTED")
        return await super()._private_get(path, params)

    async def exact_order(
        self, symbol: str, external_oid: str,
    ) -> ExactOrderObservation:
        if symbol != SYMBOL or external_oid != OID:
            raise ForensicHalted("EUL789_EXACT_ORIGIN_NOT_PINNED")
        payload = await self._signed_get_payload(
            f"/api/v1/private/order/external/{SYMBOL}/{OID}",
            None, allow_missing_codes=frozenset({2040}),
        )
        if payload is None:
            return ExactOrderObservation("NOT_FOUND_EXPLICIT")
        data = payload.get("data")
        if data is None:
            return ExactOrderObservation("NOT_FOUND_EXPLICIT")
        if type(data) is not dict:
            raise ForensicHalted("EUL789_EXACT_ORDER_SHAPE_INVALID")
        return ExactOrderObservation("FOUND", data)

    async def order_history_page(
        self, symbol: str, *, page: int, size: int,
    ) -> Any:
        if symbol != SYMBOL or page < 1 or not 1 <= size <= 100:
            raise ForensicHalted("EUL789_HISTORY_ARGUMENTS_INVALID")
        return await self._private_get(HISTORY_PATH, {
            "symbol": SYMBOL, "states": HISTORY_STATES,
            "page_num": page, "page_size": size,
        })

    async def order_deals(self, order_id: str) -> Any:
        return await ReadOnlyMexcProbe(self).raw_order_deal_details(order_id)

    async def history_positions_page(
        self, symbol: str, *, page: int, size: int,
    ) -> Any:
        return await ReadOnlyMexcProbe(self).raw_history_positions_page(
            symbol, page=page, size=size,
        )

    async def finished_stops_page(self, *, page: int, size: int) -> Any:
        if page < 1 or not 1 <= size <= 100:
            raise ForensicHalted("EUL789_STOP_ARGUMENTS_INVALID")
        params = {
            "symbol": SYMBOL, "page_num": page, "page_size": size,
            "is_finished": 1,
        }
        if (
            type(params) is not dict
            or set(params) != {"symbol", "page_num", "page_size", "is_finished"}
        ):
            raise ForensicHalted("EUL789_STOP_QUERY_NOT_ALLOWLISTED")
        return await self._private_get(
            "/api/v1/private/stoporder/list/orders", params,
        )

    async def open_positions(self) -> Any:
        return await ReadOnlyMexcProbe(self).raw_open_positions()

    async def open_stops(self) -> Any:
        return await ReadOnlyMexcProbe(self).raw_open_stops()

    async def open_order_counts(self) -> Any:
        return await ReadOnlyMexcProbe(self).raw_open_order_counts()

    async def position_mode(self) -> Any:
        return await ReadOnlyMexcProbe(self).raw_position_mode()


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical(value: Any) -> Any:
    if type(value) is dict:
        return {
            str(key): _canonical(item)
            for key, item in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if type(value) in (list, tuple):
        return [_canonical(item) for item in value]
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is Decimal:
        if not value.is_finite():
            raise ForensicHalted("EUL789_EVIDENCE_NONFINITE")
        return format(value, "f")
    if type(value) is float:
        return format(Decimal(str(value)), "f")
    if type(value) is datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ForensicHalted("EUL789_EVIDENCE_NAIVE_TIMESTAMP")
        return value.astimezone(timezone.utc).isoformat()
    raise ForensicHalted("EUL789_EVIDENCE_TYPE_UNSUPPORTED")


def _digest(value: Any) -> str:
    payload = json.dumps(
        _canonical(value), sort_keys=True, separators=(",", ":"),
        ensure_ascii=True,
    )
    return _sha256_text(payload)


def _dec(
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


def _integer(value: Any, *, positive: bool = False, nonnegative: bool = False) -> int | None:
    if type(value) is int:
        if positive and value <= 0:
            return None
        if nonnegative and value < 0:
            return None
        return value
    if type(value) is str and value.isascii() and value.isdecimal():
        parsed = int(value)
        if positive and parsed <= 0:
            return None
        return parsed
    return None


def _order_id(order: Mapping[str, Any]) -> str | None:
    value = _integer(order.get("orderId"), positive=True)
    return None if value is None else str(value)


def _position_id(row: Mapping[str, Any]) -> str | None:
    value = _integer(row.get("positionId"), positive=True)
    return None if value is None else str(value)


def _order_rows(rows: Any, *, field: str) -> list[dict[str, Any]]:
    if type(rows) not in (list, tuple):
        raise ForensicHalted(f"EUL789_{field}_SHAPE_INVALID")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if type(row) is not dict:
            raise ForensicHalted(f"EUL789_{field}_ROW_INVALID")
        order_id = _order_id(row)
        if order_id is None or order_id in seen:
            raise ForensicHalted(f"EUL789_{field}_ORDER_ID_INVALID")
        if row.get("symbol") != SYMBOL:
            raise ForensicHalted(f"EUL789_{field}_SYMBOL_MISMATCH")
        seen.add(order_id)
        result.append(dict(row))
    return result


def _exact_matches(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row.get("externalOid") == OID]


async def _order_history(
    reader: Eul789ForensicReader,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Read bounded pages; a short bare array is not an end marker."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    bare = False
    expected: tuple[int, int] | None = None
    for page in range(1, MAX_HISTORY_PAGES + 1):
        raw = await reader.order_history_page(
            SYMBOL, page=page, size=HISTORY_PAGE_SIZE,
        )
        if type(raw) is list:
            if expected is not None:
                raise ForensicHalted("EUL789_HISTORY_SHAPE_CHANGED")
            bare = True
            if len(raw) > HISTORY_PAGE_SIZE:
                raise ForensicHalted("EUL789_HISTORY_PAGE_SIZE_INVALID")
            page_rows = _order_rows(raw, field="HISTORY")
            for row in page_rows:
                identity = _order_id(row)
                if identity is None or identity in seen:
                    raise ForensicHalted("EUL789_HISTORY_ORDER_ID_REPEATED")
                seen.add(identity)
            rows.extend(page_rows)
            # Explicit empty page, not short-page length, terminates an
            # array response. Metadata remains unavailable in the report.
            if not page_rows:
                return rows, True, False
            continue
        if bare:
            raise ForensicHalted("EUL789_HISTORY_SHAPE_CHANGED")
        if type(raw) is not dict:
            raise ForensicHalted("EUL789_HISTORY_RESPONSE_INVALID")
        records = raw.get("resultList")
        keys = ("pageSize", "totalCount", "totalPage", "currentPage")
        if (
            type(records) is not list or len(records) > HISTORY_PAGE_SIZE
            or any(type(raw.get(key)) is not int for key in keys)
            or raw["pageSize"] != HISTORY_PAGE_SIZE
            or raw["currentPage"] != page
            or raw["totalCount"] < 0 or raw["totalPage"] < 0
        ):
            raise ForensicHalted("EUL789_HISTORY_METADATA_INVALID")
        needed = (raw["totalCount"] + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE
        if needed != raw["totalPage"]:
            raise ForensicHalted("EUL789_HISTORY_PAGINATION_CONTRADICTION")
        if needed > MAX_HISTORY_PAGES:
            raise ForensicHalted("EUL789_HISTORY_PAGE_LIMIT")
        if expected is not None and expected != (raw["totalCount"], raw["totalPage"]):
            raise ForensicHalted("EUL789_HISTORY_METADATA_DRIFT")
        expected = (raw["totalCount"], raw["totalPage"])
        page_rows = _order_rows(records, field="HISTORY")
        for row in page_rows:
            identity = _order_id(row)
            if identity is None or identity in seen:
                raise ForensicHalted("EUL789_HISTORY_ORDER_ID_REPEATED")
            seen.add(identity)
        rows.extend(page_rows)
        if page >= max(needed, 1):
            if len(rows) != raw["totalCount"]:
                raise ForensicHalted("EUL789_HISTORY_TOTAL_MISMATCH")
            return rows, True, True
    raise ForensicHalted("EUL789_HISTORY_PAGE_LIMIT")


async def _history_positions(
    reader: Eul789ForensicReader,
) -> tuple[list[dict[str, Any]], bool, bool]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    bare = False
    expected: tuple[int, int] | None = None
    for page in range(1, MAX_POSITION_PAGES + 1):
        raw = await reader.history_positions_page(
            SYMBOL, page=page, size=POSITION_PAGE_SIZE,
        )
        if type(raw) is list:
            if expected is not None:
                raise ForensicHalted("EUL789_POSITION_HISTORY_SHAPE_CHANGED")
            bare = True
            if len(raw) > POSITION_PAGE_SIZE or any(
                type(row) is not dict for row in raw
            ):
                raise ForensicHalted("EUL789_POSITION_HISTORY_ROW_INVALID")
            for row in raw:
                identity = _position_id(row)
                if identity is None or identity in seen:
                    raise ForensicHalted("EUL789_POSITION_HISTORY_ID_REPEATED")
                if row.get("symbol") != SYMBOL:
                    raise ForensicHalted("EUL789_POSITION_HISTORY_SYMBOL_MISMATCH")
                seen.add(identity)
                rows.append(dict(row))
            if not raw:
                return rows, True, False
            continue
        if bare:
            raise ForensicHalted("EUL789_POSITION_HISTORY_SHAPE_CHANGED")
        if type(raw) is not dict:
            raise ForensicHalted("EUL789_POSITION_HISTORY_RESPONSE_INVALID")
        records = raw.get("resultList")
        keys = ("pageSize", "totalCount", "totalPage", "currentPage")
        if (
            type(records) is not list or len(records) > POSITION_PAGE_SIZE
            or any(type(raw.get(key)) is not int for key in keys)
            or raw["pageSize"] != POSITION_PAGE_SIZE
            or raw["currentPage"] != page
            or raw["totalCount"] < 0 or raw["totalPage"] < 0
        ):
            raise ForensicHalted("EUL789_POSITION_HISTORY_METADATA_INVALID")
        needed = (raw["totalCount"] + POSITION_PAGE_SIZE - 1) // POSITION_PAGE_SIZE
        if needed != raw["totalPage"]:
            raise ForensicHalted("EUL789_POSITION_HISTORY_PAGINATION_CONTRADICTION")
        if needed > MAX_POSITION_PAGES:
            raise ForensicHalted("EUL789_POSITION_HISTORY_PAGE_LIMIT")
        if expected is not None and expected != (raw["totalCount"], raw["totalPage"]):
            raise ForensicHalted("EUL789_POSITION_HISTORY_METADATA_DRIFT")
        expected = (raw["totalCount"], raw["totalPage"])
        if any(type(row) is not dict for row in records):
            raise ForensicHalted("EUL789_POSITION_HISTORY_ROW_INVALID")
        for row in records:
            identity = _position_id(row)
            if identity is None or identity in seen:
                raise ForensicHalted("EUL789_POSITION_HISTORY_ID_REPEATED")
            if row.get("symbol") != SYMBOL:
                raise ForensicHalted("EUL789_POSITION_HISTORY_SYMBOL_MISMATCH")
            seen.add(identity)
            rows.append(dict(row))
        if page >= max(needed, 1):
            if len(rows) != raw["totalCount"]:
                raise ForensicHalted("EUL789_POSITION_HISTORY_TOTAL_MISMATCH")
            return rows, True, True
    raise ForensicHalted("EUL789_POSITION_HISTORY_PAGE_LIMIT")


async def _finished_stops(
    reader: Eul789ForensicReader,
) -> tuple[list[dict[str, Any]], bool]:
    """Exhaust the symbol-scoped finished-stop pages.

    The endpoint has no total-count metadata, so a short page alone cannot
    prove exhaustion. The first empty page is the only accepted end marker;
    ten non-empty pages fail closed. An empty first page is therefore both a
    positive no-stop observation and a complete one.
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(1, MAX_STOP_PAGES + 1):
        raw = await reader.finished_stops_page(page=page, size=STOP_PAGE_SIZE)
        if type(raw) not in (list, tuple):
            raise ForensicHalted("EUL789_STOP_HISTORY_RESPONSE_INVALID")
        if len(raw) > STOP_PAGE_SIZE or any(type(row) is not dict for row in raw):
            raise ForensicHalted("EUL789_STOP_HISTORY_ROW_INVALID")
        page_rows = [dict(row) for row in raw]
        for row in page_rows:
            if row.get("symbol") != SYMBOL:
                raise ForensicHalted("EUL789_STOP_HISTORY_SYMBOL_MISMATCH")
            stop_id = _integer(row.get("id"), positive=True)
            if stop_id is None or str(stop_id) in seen:
                raise ForensicHalted("EUL789_STOP_HISTORY_ID_INVALID")
            seen.add(str(stop_id))
        rows.extend(page_rows)
        if not page_rows:
            return rows, True
    return rows, False


def _account_flat(
    positions: Any, stops: Any, counts: Any, mode: Any,
) -> bool:
    return (
        type(positions) in (list, tuple) and len(positions) == 0
        and type(stops) in (list, tuple) and len(stops) == 0
        and type(counts) is dict
        and all(
            type(counts.get(key)) is int and counts[key] == 0
            for key in OPEN_COUNT_KEYS
        )
        and type(mode) is int and mode == 1
    )


def _deals_total(rows: Any, order_id: str) -> Decimal:
    if type(rows) not in (list, tuple):
        raise ForensicHalted("EUL789_DEALS_RESPONSE_INVALID")
    total = Decimal(0)
    seen: set[str] = set()
    for row in rows:
        if type(row) is not dict:
            raise ForensicHalted("EUL789_DEAL_ROW_INVALID")
        if _integer(row.get("orderId"), positive=True) != int(order_id):
            raise ForensicHalted("EUL789_DEAL_ORDER_MISMATCH")
        trade_id = _integer(row.get("id"), positive=True)
        if trade_id is None or str(trade_id) in seen:
            raise ForensicHalted("EUL789_DEAL_ID_INVALID")
        seen.add(str(trade_id))
        volume = _dec(row.get("vol"), positive=True)
        price = _dec(row.get("price"), positive=True)
        if volume is None or price is None:
            raise ForensicHalted("EUL789_DEAL_NUMERIC_INVALID")
        if row.get("symbol") != SYMBOL:
            raise ForensicHalted("EUL789_DEAL_SYMBOL_MISMATCH")
        total += volume
    return total


def _closed_position(
    positions: list[dict[str, Any]], position_id: str, contracts: Decimal,
) -> dict[str, Any] | None:
    matched = [
        row for row in positions
        if _position_id(row) == position_id
    ]
    if len(matched) != 1:
        return None
    row = matched[0]
    if (
        row.get("symbol") != SYMBOL
        or row.get("positionType") != POSITION_SHORT
        or row.get("state") != POSITION_CLOSED
        or _dec(row.get("holdVol"), nonnegative=True) != Decimal(0)
        or _dec(row.get("closeVol"), positive=True) != contracts
    ):
        return None
    return row


async def _collect_pass(
    reader: Eul789ForensicReader,
) -> dict[str, Any]:
    exact = await reader.exact_order(SYMBOL, OID)
    if exact.observation not in ("FOUND", "NOT_FOUND_EXPLICIT"):
        raise ForensicHalted("EUL789_EXACT_OBSERVATION_INVALID")
    history, history_complete, history_metadata = await _order_history(reader)
    deals: list[dict[str, Any]] = []
    deal_total = Decimal(0)
    close_deals: dict[str, dict[str, Any]] = {}
    if exact.observation == "FOUND":
        if type(exact.order) is not dict or _order_id(exact.order) is None:
            raise ForensicHalted("EUL789_EXACT_ORDER_IDENTITY_INVALID")
        if exact.order.get("symbol") != SYMBOL or exact.order.get("externalOid") != OID:
            raise ForensicHalted("EUL789_EXACT_ORDER_IDENTITY_MISMATCH")
        deals = list(await reader.order_deals(_order_id(exact.order)))
        deal_total = _deals_total(deals, _order_id(exact.order))
        entry_position = _position_id(exact.order)
        if entry_position is not None:
            close_candidates = [
                row for row in history
                if _position_id(row) == entry_position
                and _order_id(row) != _order_id(exact.order)
                and row.get("side") == SIDE_CLOSE_SHORT
            ]
            for row in close_candidates:
                identity = _order_id(row)
                if identity is None or identity in close_deals:
                    raise ForensicHalted("EUL789_CLOSE_ORDER_IDENTITY_INVALID")
                rows = list(await reader.order_deals(identity))
                close_deals[identity] = {
                    "rows": rows,
                    "total": _deals_total(rows, identity),
                }
    positions, positions_complete, positions_metadata = await _history_positions(reader)
    stops, stops_complete = await _finished_stops(reader)
    open_positions = await reader.open_positions()
    open_stops = await reader.open_stops()
    counts = await reader.open_order_counts()
    mode = await reader.position_mode()
    if (
        type(open_positions) not in (list, tuple)
        or type(open_stops) not in (list, tuple)
        or type(counts) is not dict
        or type(mode) is not int
    ):
        raise ForensicHalted("EUL789_OPEN_INVENTORY_SHAPE_INVALID")
    record = {
        "exact_observation": exact.observation,
        "exact_order": None if exact.order is None else exact.order,
        "order_history": history,
        "order_history_complete": history_complete,
        "order_history_metadata": history_metadata,
        "deals": deals,
        "deal_total_contracts": deal_total,
        "close_deals": close_deals,
        "positions": positions,
        "positions_complete": positions_complete,
        "positions_metadata": positions_metadata,
        "finished_stops": stops,
        "finished_stops_complete": stops_complete,
        "open_positions": list(open_positions),
        "open_stops": list(open_stops),
        "open_order_counts": dict(counts),
        "position_mode": mode,
        "account_flat": _account_flat(open_positions, open_stops, counts, mode),
    }
    record["digest"] = _digest(record)
    return record


def _sql_row_evidence(row: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for field in fields:
        value = row.get(field)
        if type(value) is Decimal:
            result[field] = format(value, "f")
        elif type(value) is datetime:
            result[field] = (
                value.astimezone(timezone.utc).isoformat()
                if value.tzinfo is not None else None
            )
        elif type(value) in (str, int, bool) or value is None:
            result[field] = value
        else:
            result[field] = None
    return result


async def _read_sql(
    pool: Any, *, active_scope: str,
) -> dict[str, Any]:
    """One READ ONLY, REPEATABLE READ snapshot; fixed fields only."""
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(
                isolation="repeatable_read", readonly=True,
            ):
                if (
                    await conn.fetchval("SELECT current_user") != TARGET_ROLE
                    or await conn.fetchval("SELECT current_database()")
                    != EXPECTED_DATABASE
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_read_only')"
                    ) != "on"
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_isolation')"
                    ) != "repeatable read"
                ):
                    return {"status": "EUL789_SQL_RESTRICTED_CONTEXT_INVALID"}
                slots = await conn.fetch(_SLOT_SQL, SIGNAL_ID, SYMBOL, OID)
                intents = await conn.fetch(_INTENT_SQL, SIGNAL_ID, SYMBOL, OID)
                claims = await conn.fetch(_CLAIM_SQL, SIGNAL_ID, OID)
                counts = await conn.fetchrow(
                    _COUNTS_SQL, OID, SYMBOL, SIGNAL_ID,
                )
                lease = await conn.fetchrow(_LEASE_SQL)
                guardian = await conn.fetchrow(_GUARDIAN_SQL, active_scope)
                guardian_outbox_rows = await conn.fetchval(
                    _GUARDIAN_OUTBOX_COUNT_SQL, active_scope,
                )
                retirement_present = await conn.fetchval(
                    _RETIREMENT_TABLE_SQL
                )
                retirements = (
                    await conn.fetch(_RETIREMENT_SQL, SIGNAL_ID, OID)
                    if retirement_present is True else []
                )
    except Exception:
        return {"status": "EUL789_SQL_SNAPSHOT_UNAVAILABLE"}
    if counts is None:
        return {"status": "EUL789_SQL_COUNTS_MISSING"}
    if (
        type(guardian_outbox_rows) is not int or guardian_outbox_rows < 0
        or guardian_outbox_rows > 512
    ):
        return {"status": "EUL789_SQL_GUARDIAN_OUTBOX_COUNT_INVALID"}
    numeric = (
        "checkpoints", "revisions", "fill_sets", "fills",
        "stop_amendments", "final_accounting",
        "legacy_parent_total", "legacy_child_total",
    )
    if any(type(counts[key]) is not int or counts[key] < 0 for key in numeric):
        return {"status": "EUL789_SQL_COUNTS_INVALID"}
    slots = [dict(row) for row in slots]
    intents = [dict(row) for row in intents]
    claims = [dict(row) for row in claims]
    evidence: dict[str, Any] = {
        "status": "OK",
        "slot_rows": len(slots),
        "intent_rows": len(intents),
        "claim_rows": len(claims),
        "slot": _sql_row_evidence(slots[0], (
            "signal_id", "symbol", "external_oid", "state",
            "fencing_token", "modeled_notional_usdt",
            "snapshot_observed_at",
        )) if len(slots) == 1 else None,
        "intent": _sql_row_evidence(intents[0], (
            "signal_id", "symbol", "external_oid", "state",
            "exchange_order_id", "failure_reason",
            "reference_price", "notional_usdt", "volume_contracts",
            "stop_price",
        )) if len(intents) == 1 else None,
        "claim": _sql_row_evidence(claims[0], (
            "signal_id", "external_oid", "fencing_token", "state",
        )) if len(claims) == 1 else None,
        "slot_holder_sha256": (
            _sha256_text(slots[0]["holder_id"])
            if len(slots) == 1 and type(slots[0].get("holder_id")) is str
            and slots[0]["holder_id"] else None
        ),
        "claim_holder_sha256": (
            _sha256_text(claims[0]["holder_id"])
            if len(claims) == 1 and type(claims[0].get("holder_id")) is str
            and claims[0]["holder_id"] else None
        ),
        "lease": {
            "present": lease is not None,
            "expired": bool(lease["expired"]) if lease is not None else None,
            "fencing_token": int(lease["fencing_token"]) if lease is not None else None,
        },
        "guardian": {
            "present": guardian is not None,
            "critical_latched": (
                bool(guardian["critical_latched"]) if guardian is not None else None
            ),
            "recent": guardian["recent"] if guardian is not None else None,
            "outbox_rows": guardian_outbox_rows,
        },
        "retirement_table_present": retirement_present is True,
        "retirements": [
            _sql_row_evidence(row, (
                "retirement_id", "classification", "evidence_sha256",
                "epoch_id", "applied_at",
            ))
            for row in retirements
        ],
        "counts": {key: int(counts[key]) for key in numeric},
    }
    evidence["topology_verified"], evidence["topology_reason"] = _sql_topology(
        slots, intents, claims, evidence["counts"], evidence["retirements"],
    )
    return evidence


def _sql_topology(
    slots: list[dict[str, Any]], intents: list[dict[str, Any]],
    claims: list[dict[str, Any]], counts: Mapping[str, int],
    retirements: list[dict[str, Any]],
) -> tuple[bool, str]:
    if retirements:
        return False, "ALREADY_RETIRED"
    if len(slots) != 1 or len(intents) != 1 or len(claims) != 1:
        return False, "EXACT_JOURNAL_ROWS_NOT_SINGULAR"
    slot, intent, claim = slots[0], intents[0], claims[0]
    if (
        slot.get("signal_id") != SIGNAL_ID or slot.get("symbol") != SYMBOL
        or slot.get("external_oid") != OID
        or slot.get("state") not in ("SUBMITTING", "UNKNOWN")
        or type(slot.get("holder_id")) is not str or not slot["holder_id"]
        or type(slot.get("fencing_token")) is not int
        or slot["fencing_token"] <= 0
    ):
        return False, "RESERVATION_IDENTITY_OR_STATE_INVALID"
    if (
        intent.get("signal_id") != SIGNAL_ID or intent.get("symbol") != SYMBOL
        or intent.get("external_oid") != OID
        or intent.get("state") not in ("SUBMITTING", "UNKNOWN", "REVIEW")
        or intent.get("exchange_order_id") is not None
        or intent.get("failure_reason") is not None
    ):
        return False, "INTENT_IDENTITY_OR_STATE_INVALID"
    if (
        claim.get("signal_id") != SIGNAL_ID or claim.get("external_oid") != OID
        or claim.get("state") != "POST_POSSIBLE_UNRESOLVED"
        or claim.get("holder_id") != slot.get("holder_id")
        or claim.get("fencing_token") != slot.get("fencing_token")
    ):
        return False, "CLAIM_IDENTITY_OR_FENCE_MISMATCH"
    if any(counts[key] != 0 for key in (
        "checkpoints", "revisions", "fill_sets", "fills",
        "stop_amendments", "final_accounting",
    )):
        return False, "DURABLE_FILL_OR_ACCOUNTING_EVIDENCE_PRESENT"
    if counts["legacy_parent_total"] != 0 or counts["legacy_child_total"] != 0:
        return False, "LEGACY_VOL30_EXPOSURE_PRESENT"
    return True, "EXACT_UNRESOLVED_STAGED_ORIGIN"


def _common_gate(
    sql: Mapping[str, Any], passes: list[Mapping[str, Any]], stable: bool,
) -> tuple[bool, str]:
    if sql.get("status") != "OK":
        return False, "SQL_SNAPSHOT_INCOMPLETE"
    if sql.get("retirements"):
        return False, "ALREADY_RETIRED"
    if sql.get("topology_verified") is not True:
        return False, str(sql.get("topology_reason") or "SQL_TOPOLOGY_INVALID")
    if len(passes) != 2 or stable is not True:
        return False, "TWO_VENUE_PASSES_NOT_EQUAL"
    for item in passes:
        if item.get("digest") != passes[0].get("digest"):
            return False, "TWO_VENUE_PASSES_NOT_EQUAL"
        if item.get("order_history_complete") is not True:
            return False, "ORDER_HISTORY_INCOMPLETE"
        if item.get("positions_complete") is not True:
            return False, "POSITION_HISTORY_INCOMPLETE"
        if item.get("finished_stops_complete") is not True:
            return False, "STOP_HISTORY_INCOMPLETE"
        if item.get("account_flat") is not True:
            return False, "ACCOUNT_NOT_FLAT_OR_HEDGE_MODE_UNVERIFIED"
    return True, "COMMON_GATES_PASSED"


def _validate_order(order: Mapping[str, Any]) -> tuple[bool, str, dict[str, Any]]:
    order_id = _order_id(order)
    if order_id is None:
        return False, "EXACT_ORDER_ID_INVALID", {}
    if order.get("symbol") != SYMBOL or order.get("externalOid") != OID:
        return False, "EXACT_ORDER_IDENTITY_MISMATCH", {}
    state = order.get("state")
    side = order.get("side")
    deal_volume = _dec(order.get("dealVol"), nonnegative=True)
    position_id = _position_id(order)
    if type(state) is not int or state not in (3, 4, 5):
        return False, "EXACT_ORDER_STATE_NOT_TERMINAL", {}
    if type(side) is not int:
        return False, "EXACT_ORDER_SIDE_INVALID", {}
    if deal_volume is None:
        return False, "EXACT_ORDER_DEAL_VOLUME_INVALID", {}
    return True, "EXACT_ORDER_TERMINAL", {
        "order_id": order_id, "state": state, "side": side,
        "deal_volume": deal_volume, "position_id": position_id,
    }


async def _classify(
    sql: Mapping[str, Any], passes: list[Mapping[str, Any]], stable: bool,
) -> tuple[str, str, dict[str, Any]]:
    ok, reason = _common_gate(sql, passes, stable)
    if not ok:
        return INSUFFICIENT_EVIDENCE, reason, {}
    first = passes[0]
    exact = first["exact_observation"]
    history = first["order_history"]
    matches = _exact_matches(history)
    if exact == "NOT_FOUND_EXPLICIT":
        if matches:
            return INSUFFICIENT_EVIDENCE, "EXACT_LOOKUP_AND_HISTORY_DISAGREE", {}
        if first["deals"] or first["deal_total_contracts"] != 0:
            return INSUFFICIENT_EVIDENCE, "DEALS_WITHOUT_EXACT_ORDER", {}
        if first["positions"]:
            return INSUFFICIENT_EVIDENCE, "POSITION_HISTORY_WITHOUT_EXACT_ORDER", {}
        if first["finished_stops"]:
            return INSUFFICIENT_EVIDENCE, "STOP_HISTORY_WITHOUT_EXACT_ORDER", {}
        return PROVEN_NONTRADE, "EXACT_ORIGIN_ABSENT_AND_HISTORY_EMPTY", {
            "provenance": "EXACT_VENUE_NOT_FOUND_ALL_STATE_HISTORY_EMPTY",
            "order_history_rows": len(history),
            "position_history_rows": len(first["positions"]),
            "finished_stop_rows": len(first["finished_stops"]),
        }
    order = first["exact_order"]
    if type(order) is not dict:
        return INSUFFICIENT_EVIDENCE, "EXACT_ORDER_PAYLOAD_MISSING", {}
    valid, reason, identity = _validate_order(order)
    if not valid:
        return INSUFFICIENT_EVIDENCE, reason, {}
    if len(matches) != 1 or _order_id(matches[0]) != identity["order_id"]:
        return INSUFFICIENT_EVIDENCE, "EXACT_ORDER_MISSING_FROM_COMPLETE_HISTORY", {}
    historical = matches[0]
    if (
        historical.get("side") != identity["side"]
        or historical.get("state") != identity["state"]
        or _position_id(historical) != identity["position_id"]
        or _dec(historical.get("dealVol"), nonnegative=True)
        != identity["deal_volume"]
    ):
        return INSUFFICIENT_EVIDENCE, "EXACT_AND_HISTORY_ORDER_CONTRADICT", {}
    same_position = [
        row for row in history
        if _position_id(row) == identity["position_id"]
        and _order_id(row) != identity["order_id"]
    ] if identity["position_id"] is not None else []
    if identity["state"] in (ORDER_CANCELED, ORDER_INVALID):
        # The new array pagination path is for positive completed-trade
        # evidence only. Do not broaden the existing nontrade proof.
        if first.get("order_history_metadata") is not True:
            return INSUFFICIENT_EVIDENCE, "ORDER_HISTORY_METADATA_REQUIRED_FOR_NONTRADE", {}
        if identity["side"] != SIDE_OPEN_SHORT:
            return INSUFFICIENT_EVIDENCE, "CANCELED_ORDER_NOT_AN_ENTRY_SHORT", {}
        if identity["deal_volume"] != 0 or first["deals"]:
            return INSUFFICIENT_EVIDENCE, "CANCELED_ORDER_HAS_DEALS", {}
        if first["positions"] or same_position or first["finished_stops"]:
            return INSUFFICIENT_EVIDENCE, "CANCELED_ORDER_HAS_POSITION_OR_STOP", {}
        return PROVEN_NONTRADE, "EXACT_ORIGIN_CANCELED_UNFILLED", {
            "provenance": "EXACT_VENUE_ORDER_CANCELED_WITH_ZERO_DEALS",
            "order_id": identity["order_id"],
            "order_state": identity["state"],
            "order_history_rows": len(history),
            "position_history_rows": len(first["positions"]),
            "finished_stop_rows": len(first["finished_stops"]),
        }
    if identity["state"] != ORDER_FINISHED:
        return INSUFFICIENT_EVIDENCE, "EXACT_ORDER_STATE_UNRESOLVED", {}
    if identity["side"] != SIDE_OPEN_SHORT:
        return INSUFFICIENT_EVIDENCE, "EXACT_ORDER_NOT_AN_ENTRY_SHORT", {}
    if identity["deal_volume"] <= 0 or not first["deals"]:
        return INSUFFICIENT_EVIDENCE, "EXACT_ORDER_HAS_NO_DEALS", {}
    if first["deal_total_contracts"] != identity["deal_volume"]:
        return INSUFFICIENT_EVIDENCE, "DEAL_VOLUME_MISMATCH", {}
    if identity["position_id"] is None:
        return INSUFFICIENT_EVIDENCE, "EXACT_ORDER_POSITION_ID_MISSING", {}
    closed = _closed_position(
        first["positions"], identity["position_id"], identity["deal_volume"],
    )
    if closed is None:
        return INSUFFICIENT_EVIDENCE, "CLOSED_POSITION_HISTORY_NOT_EXACT", {}
    if any(
        _position_id(row) == identity["position_id"]
        and row.get("symbol") != SYMBOL
        for row in first["positions"]
    ):
        return INSUFFICIENT_EVIDENCE, "POSITION_HISTORY_FILTER_BROKEN", {}
    close_orders = [
        row for row in history
        if _position_id(row) == identity["position_id"]
        and _order_id(row) != identity["order_id"]
        and row.get("side") == SIDE_CLOSE_SHORT
    ]
    other_position_orders = [
        row for row in history
        if _position_id(row) == identity["position_id"]
        and _order_id(row) != identity["order_id"]
        and row.get("side") != SIDE_CLOSE_SHORT
    ]
    if other_position_orders:
        return INSUFFICIENT_EVIDENCE, "POSITION_HAS_NON_CLOSE_CHILD_ORDER", {}
    close_volume = Decimal(0)
    for row in close_orders:
        identity_close = _order_id(row)
        if row.get("state") != ORDER_FINISHED:
            return INSUFFICIENT_EVIDENCE, "CLOSE_ORDER_NOT_TERMINAL", {}
        row_deal = _dec(row.get("dealVol"), positive=True)
        if row_deal is None:
            return INSUFFICIENT_EVIDENCE, "CLOSE_ORDER_DEAL_VOLUME_INVALID", {}
        deal_record = first.get("close_deals", {}).get(identity_close)
        if (
            type(deal_record) is not dict
            or deal_record.get("total") != row_deal
        ):
            return INSUFFICIENT_EVIDENCE, "CLOSE_ORDER_DEALS_NOT_RECONCILED", {}
        close_volume += row_deal
    if not close_orders:
        return INSUFFICIENT_EVIDENCE, "NO_CLOSE_ORDER_EVIDENCE", {}
    if close_volume != identity["deal_volume"]:
        return INSUFFICIENT_EVIDENCE, "CLOSE_ORDER_VOLUME_NOT_RECONCILED", {}
    if any(
        _integer(row.get("positionId"), positive=True)
        != int(identity["position_id"])
        for row in first["finished_stops"]
    ):
        return INSUFFICIENT_EVIDENCE, "STOP_HISTORY_POSITION_MISMATCH", {}
    close_order_ids = sorted({
        _order_id(row) for row in close_orders if _order_id(row) is not None
    })
    if len(close_order_ids) != len(close_orders):
        return INSUFFICIENT_EVIDENCE, "CLOSE_ORDER_IDENTITY_INVALID", {}
    return PROVEN_COMPLETED_TRADE, "EXACT_ENTRY_FILLED_AND_POSITION_CLOSED", {
        "provenance": "EXACT_VENUE_ORDER_COMPLETE_ENTRY_DEALS_CLOSED_POSITION",
        "order_id": identity["order_id"],
        "position_id": identity["position_id"],
        "entry_order_state": identity["state"],
        "opened_contracts": format(identity["deal_volume"], "f"),
        "closed_contracts": format(close_volume, "f"),
        "close_order_ids": close_order_ids,
        "close_order_count": len(close_orders),
        "order_history_rows": len(history),
        "position_history_rows": len(first["positions"]),
        "finished_stop_rows": len(first["finished_stops"]),
    }


def _public_pass(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "digest": item.get("digest"),
        "exact_observation": item.get("exact_observation"),
        "order_history_complete": item.get("order_history_complete"),
        "order_history_metadata": item.get("order_history_metadata"),
        "order_history_rows": len(item.get("order_history") or []),
        "position_history_rows": len(item.get("positions") or []),
        "positions_complete": item.get("positions_complete"),
        "positions_metadata": item.get("positions_metadata"),
        "finished_stop_rows": len(item.get("finished_stops") or []),
        "open_positions": len(item.get("open_positions") or []),
        "open_stops": len(item.get("open_stops") or []),
        "account_flat": item.get("account_flat"),
        "position_mode": item.get("position_mode"),
        "deal_count": len(item.get("deals") or []),
        "deal_total_contracts": (
            format(item["deal_total_contracts"], "f")
            if type(item.get("deal_total_contracts")) is Decimal else "0"
        ),
    }


def build_report(
    *, sql: Mapping[str, Any], passes: list[Mapping[str, Any]],
    stable: bool, classification: str, reason: str, details: Mapping[str, Any],
) -> dict[str, Any]:
    evidence = {
        "schema": "t100_v40_eul789_forensic_v1",
        "signal_id": SIGNAL_ID,
        "symbol": SYMBOL,
        "external_oid_sha256": _sha256_text(OID),
        "sql": dict(sql),
        "passes": [dict(item) for item in passes],
        "stable": bool(stable),
        "classification": classification,
        "reason": reason,
        "details": dict(details),
        "entry_allowed": False,
        "live_authorization": False,
        "mexc_posts": 0,
        "database_writes": 0,
    }
    evidence_sha256 = _digest(evidence)
    status = (
        STATUS_PROVEN_NONTRADE if classification == PROVEN_NONTRADE
        else STATUS_PROVEN_COMPLETED if classification == PROVEN_COMPLETED_TRADE
        else STATUS_INSUFFICIENT
    )
    return {
        "status": status,
        "classification": classification,
        "reason": reason,
        "signal_id": SIGNAL_ID,
        "symbol": SYMBOL,
        "external_oid_sha256": evidence["external_oid_sha256"],
        "evidence_sha256": evidence_sha256,
        "stable": bool(stable),
        "venue_passes": len(passes),
        "sql_topology_verified": sql.get("topology_verified") is True,
        "passes": [_public_pass(item) for item in passes],
        "details": dict(details),
        "evidence": evidence,
        "read_only": True,
        "entry_allowed": False,
        "live_authorization": False,
        "mexc_posts": 0,
        "database_writes": 0,
    }


async def collect_eul789_forensic(
    *, pool: Any, reader: Eul789ForensicReader,
) -> dict[str, Any]:
    """Collect two equal signed-GET passes and classify. No writes/POSTs."""
    from app.t100_v40_guardian_recovery_010 import ACTIVE_REVIEWED_SCOPE
    sql = await _read_sql(pool, active_scope=ACTIVE_REVIEWED_SCOPE)
    if sql.get("status") != "OK":
        return build_report(
            sql=sql, passes=[], stable=False,
            classification=INSUFFICIENT_EVIDENCE,
            reason=str(sql.get("status") or "SQL_SNAPSHOT_UNAVAILABLE"),
            details={},
        )
    if sql.get("retirements"):
        return {
            "status": STATUS_ALREADY_RETIRED,
            "classification": None,
            "reason": "APPLIED_LEGACY_RETIREMENT_PRESENT",
            "signal_id": SIGNAL_ID, "symbol": SYMBOL,
            "external_oid_sha256": _sha256_text(OID),
            "retirements": sql.get("retirements"),
            "read_only": True, "entry_allowed": False,
            "live_authorization": False, "mexc_posts": 0,
            "database_writes": 0,
        }
    passes: list[dict[str, Any]] = []
    try:
        for _ in (0, 1):
            passes.append(await _collect_pass(reader))
    except Exception:
        return build_report(
            sql=sql, passes=passes, stable=False,
            classification=INSUFFICIENT_EVIDENCE,
            reason="SIGNED_VENUE_GET_INCOMPLETE_OR_UNSTABLE",
            details={},
        )
    stable = (
        len(passes) == 2
        and passes[0].get("digest") == passes[1].get("digest")
    )
    classification, reason, details = await _classify(sql, passes, stable)
    return build_report(
        sql=sql, passes=passes, stable=stable,
        classification=classification, reason=reason, details=details,
    )


def _config_valid(env: Mapping[str, str]) -> bool:
    return (
        env.get(FLAG) == "true"
        and env.get("T100_V40_ACCOUNT_PROFILE") == PROFILE
        and type(env.get("T100_V40_EXECUTOR_RUNTIME_DSN")) is str
        and bool(env.get("T100_V40_EXECUTOR_RUNTIME_DSN"))
        and type(env.get("MEXC_API_KEY")) is str
        and len(env.get("MEXC_API_KEY", "")) >= 12
        and type(env.get("MEXC_API_SECRET")) is str
        and len(env.get("MEXC_API_SECRET", "")) >= 16
    )


async def run_eul789_forensic_once(env: Mapping[str, str]) -> dict[str, Any]:
    """Open independent READ ONLY SQL + signed GET clients, then close."""
    if env.get(FLAG) != "true":
        return {
            "status": STATUS_DISABLED, "signal_id": SIGNAL_ID,
            "read_only": True, "entry_allowed": False,
            "live_authorization": False, "mexc_posts": 0,
            "database_writes": 0,
        }
    if not _config_valid(env):
        return {
            "status": STATUS_CONFIG_INVALID, "signal_id": SIGNAL_ID,
            "read_only": True, "entry_allowed": False,
            "live_authorization": False, "mexc_posts": 0,
            "database_writes": 0,
        }
    import asyncpg
    import httpx
    from app.t100_v40_account_uid_binding import read_v40_account_uid_binding

    pool = None
    try:
        pool = await asyncpg.create_pool(
            dsn=env["T100_V40_EXECUTOR_RUNTIME_DSN"], ssl="require",
            min_size=1, max_size=1, timeout=12, command_timeout=30,
            server_settings={"default_transaction_read_only": "on"},
        )
        async with httpx.AsyncClient(
            base_url=GetOnlyMexcTransport.BASE_URL, trust_env=False,
            follow_redirects=False, timeout=httpx.Timeout(8.0),
        ) as client:
            binding = await read_v40_account_uid_binding(
                key=env["MEXC_API_KEY"], secret=env["MEXC_API_SECRET"],
                pinned_uid_sha256=env.get("T100_V40_ACCOUNT_UID_SHA256", ""),
                client=client,
            )
            if binding.account_uid_bound is not True:
                return {
                    "status": STATUS_CONFIG_INVALID,
                    "reason": "ACCOUNT_UID_PIN_NOT_VERIFIED",
                    "signal_id": SIGNAL_ID, "read_only": True,
                    "entry_allowed": False, "live_authorization": False,
                    "mexc_posts": 0, "database_writes": 0,
                }
            reader = V40Eul789ForensicGetOnly(
                client, api_key=env["MEXC_API_KEY"],
                api_secret=env["MEXC_API_SECRET"],
            )
            import asyncio
            return await asyncio.wait_for(
                collect_eul789_forensic(pool=pool, reader=reader),
                timeout=120.0,
            )
    except Exception:
        return {
            "status": STATUS_CONNECTION_FAILED, "signal_id": SIGNAL_ID,
            "read_only": True, "entry_allowed": False,
            "live_authorization": False, "mexc_posts": 0,
            "database_writes": 0,
        }
    finally:
        if pool is not None:
            await pool.close()
