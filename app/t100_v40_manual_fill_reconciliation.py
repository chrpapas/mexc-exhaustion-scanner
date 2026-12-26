"""Read-only manual fill reconciliation and immutable evidence staging.

A complete, stable order census is required before inferring conservation.
Missing history, nonstandard executions and unresolved automated children are
not silently treated as manual fills. This module never opens, closes, adopts
or changes a position and never produces an execution permit.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal as D
import hashlib
import json
import re
from typing import Any, Mapping

from app.t100_live_fill_ledger import VerifiedOrderFillSet, build_verified_order_fill_set
from app.t100_v40_logical_position import assess_protection

_ID = re.compile(r"[1-9][0-9]*\Z")
_SYMBOL = re.compile(r"[A-Z0-9]+_USDT\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_MAX_PAGES = 100
_PAGE_SIZE = 100


class ManualEvidenceError(ValueError):
    """Fixed diagnostic only; no raw exchange payload or secrets."""


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise ManualEvidenceError(code)


def _identity(value: Any) -> str:
    _require(type(value) in (str, int) and bool(_ID.fullmatch(str(value))), "MANUAL_ID_INVALID")
    return str(value)


def _amount(value: Any, *, zero: bool = False) -> D:
    try:
        number = D(str(value))
    except (ValueError, ArithmeticError, TypeError):
        raise ManualEvidenceError("MANUAL_AMOUNT_INVALID") from None
    _require(number.is_finite() and (number >= 0 if zero else number > 0),
             "MANUAL_AMOUNT_INVALID")
    return number


def _digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                     default=str).encode()).hexdigest()


async def _census(probe: Any, *, symbol: str, start_ms: int, end_ms: int) -> dict[str, dict[str, Any]]:
    """Positive order evidence only; a bare array never proves absence.

    The production MEXC historical-orders endpoint returns a metadata-bearing
    object (``resultList``/``totalCount``/``totalPage``/``currentPage``/
    ``pageSize``) for some accounts, but the dedicated T100 subaccount returns
    a bare array with no pagination metadata (verified 2026-12-26 by the
    production order-history shape diagnostic, PR #194). Both shapes are
    accepted as *positive* order evidence, matching the existing historical-
    positions reader in ``t100_v40_logical_accounting._closed_record_once``.

    A bare array whose page is short (fewer than ``_PAGE_SIZE`` rows) is
    exhausted; a full bare page is followed by one more signed GET and an
    empty next page ends the census. Absence of a particular order is never
    proven from this census alone: the caller must additionally require a
    stable second census read and unchanged signed inventory witnesses, then
    run the exact conservation check in ``assess_position_fills``.
    """
    rows: dict[str, dict[str, Any]] = {}
    total = pages = None
    for page in range(1, _MAX_PAGES + 1):
        result = await probe.raw_scoped_history_orders_page(
            symbol=symbol, start_ms=start_ms, end_ms=end_ms, page=page, size=_PAGE_SIZE)
        if type(result) is dict:
            count, number = result.get("totalCount"), result.get("totalPage")
            items = result.get("resultList")
            _require(type(count) is int and count >= 0 and type(number) is int
                     and number == (count + _PAGE_SIZE - 1) // _PAGE_SIZE
                     and number <= _MAX_PAGES and result.get("currentPage") == page
                     and result.get("pageSize") == _PAGE_SIZE and type(items) is list,
                     "MANUAL_HISTORY_PAGE_INVALID")
            if total is None:
                total, pages = count, number
            _require((count, number) == (total, pages), "MANUAL_HISTORY_PAGE_CHANGED")
            _require(len(items) == min(_PAGE_SIZE, max(0, count - (page - 1) * _PAGE_SIZE)),
                     "MANUAL_HISTORY_PAGE_COUNT_MISMATCH")
            exhausted = page >= number
        elif type(result) is list:
            _require(len(result) <= _PAGE_SIZE and all(type(item) is dict for item in result),
                     "MANUAL_HISTORY_ROW_INVALID")
            items = result
            exhausted = len(result) < _PAGE_SIZE
        else:
            raise ManualEvidenceError("MANUAL_HISTORY_PAGE_INVALID")
        for item in items:
            _require(item.get("symbol") == symbol, "MANUAL_HISTORY_SYMBOL_MISMATCH")
            oid = _identity(item.get("orderId"))
            _require(oid not in rows, "MANUAL_HISTORY_DUPLICATE_ORDER")
            rows[oid] = item
        if exhausted:
            if total is not None:
                _require(len(rows) == total, "MANUAL_HISTORY_COUNT_MISMATCH")
            return rows
    raise ManualEvidenceError("MANUAL_HISTORY_BOUND_EXCEEDED")


@dataclass(frozen=True)
class ManualPositionEvidence:
    signal_id: int
    position_id: str
    symbol: str
    kind: str
    entry_contracts: D
    exit_contracts: D
    hold_contracts: D
    entry_average: D
    first_fill_ms: int
    last_fill_ms: int
    stop_price: D
    fill_sets: tuple[VerifiedOrderFillSet, ...]
    unknown_order_ids: tuple[str, ...]
    digest: str
    # Evidence is deliberately separate from any strategy lifecycle change.
    live_authorization: bool = False


def assess_position_fills(*, signal_id: int, symbol: str, position_id: str,
                          position: Mapping[str, Any] | None,
                          stops: list[dict[str, Any]], fill_sets: tuple[VerifiedOrderFillSet, ...],
                          known_order_ids: frozenset[str], planned_contracts: D,
                          expected_stop: D, expected_leverage: int,
                          price_tick: D, earliest_fill_ms: int,
                          latest_fill_ms: int) -> ManualPositionEvidence:
    """Verify exact exchange conservation; do not infer a manual order's author.

    The caller supplies the approved signal/plan and the known bot/native
    order identities. An unknown ID is unjournaled, not proof it was manual.
    """
    _require(type(signal_id) is int and signal_id > 0 and type(symbol) is str
             and bool(_SYMBOL.fullmatch(symbol)), "MANUAL_SIGNAL_INVALID")
    pid = _identity(position_id)
    qty_limit, stop, tick = (_amount(planned_contracts), _amount(expected_stop),
                             _amount(price_tick))
    _require(type(expected_leverage) is int and 1 <= expected_leverage <= 125
             and type(earliest_fill_ms) is int and 0 < earliest_fill_ms <= latest_fill_ms,
             "MANUAL_PLAN_INVALID")
    _require(bool(fill_sets), "MANUAL_FILL_HISTORY_EMPTY")
    order_ids: set[str] = set()
    trade_ids: set[str] = set()
    entries = exits = weighted = D(0)
    times: list[int] = []
    ordered_fills = []
    for fs in fill_sets:
        _require(isinstance(fs, VerifiedOrderFillSet)
                 and fs.final_order_fill_history_complete is True
                 and fs.symbol == symbol and fs.position_id == pid
                 and fs.side in ("OPEN_SHORT", "CLOSE_SHORT")
                 and fs.fee_currency == "USDT"
                 and bool(_DIGEST.fullmatch(fs.fill_digest_sha256)),
                 "MANUAL_FILL_IDENTITY_MISMATCH")
        oid = _identity(fs.order_id)
        _require(oid not in order_ids, "MANUAL_DUPLICATE_ORDER")
        order_ids.add(oid)
        actual = sum((_amount(row.contracts) for row in fs.fills), D(0))
        _require(actual == fs.deal_volume and actual > 0, "MANUAL_FILL_VOLUME_MISMATCH")
        for row in fs.fills:
            _require(bool(row.trade_id) and row.trade_id not in trade_ids
                     and row.order_id == oid and row.position_id == pid and row.side == fs.side
                     and earliest_fill_ms <= row.timestamp_ms <= latest_fill_ms,
                     "MANUAL_DEAL_IDENTITY_OR_TIME_INVALID")
            trade_ids.add(row.trade_id)
            times.append(row.timestamp_ms)
            ordered_fills.append(row)
        if fs.side == "OPEN_SHORT":
            entries += actual
            weighted += sum((row.contracts * row.price for row in fs.fills), D(0))
        else:
            exits += actual
    _require(known_order_ids <= order_ids, "MANUAL_KNOWN_FILL_MISSING")
    _require(D(0) < entries <= qty_limit and D(0) <= exits <= entries,
             "MANUAL_QUANTITY_CONSERVATION_FAILED")
    # Same-time ordering is ambiguous; reject interleaved entry/exit history
    # rather than treating an add-on after a partial close as a fresh entry.
    first_exit = min((row.timestamp_ms for row in ordered_fills if row.side == "CLOSE_SHORT"),
                     default=None)
    if first_exit is not None:
        _require(all(row.timestamp_ms < first_exit for row in ordered_fills
                     if row.side == "OPEN_SHORT"), "MANUAL_INTERLEAVED_POSITION_HISTORY")
    hold = entries - exits
    avg = weighted / entries
    relevant_stops = [s for s in stops if str(s.get("positionId")) == pid
                      or s.get("symbol") == symbol]
    if hold == 0:
        _require(position is None and not any(s.get("state") == 1 for s in relevant_stops),
                 "MANUAL_FLAT_OR_STOP_MISMATCH")
        kind = "FULL_CLOSE_OBSERVED"
    else:
        _require(position is not None and _identity(position.get("positionId")) == pid
                 and position.get("symbol") == symbol
                 and position.get("positionType") == 2 and position.get("openType") == 2
                 and position.get("state") == 1 and position.get("leverage") == expected_leverage
                 and _amount(position.get("holdVol")) == hold
                 and abs(_amount(position.get("holdAvgPrice")) - avg) <= tick,
                 "MANUAL_OPEN_POSITION_MISMATCH")
        protection = assess_protection(position=dict(position), stops=relevant_stops,
                                       symbol=symbol, logical_stop_price=stop)
        _require(protection.protected and len(set(protection.stop_ids)) == len(protection.stop_ids),
                 "MANUAL_NATIVE_PROTECTION_UNVERIFIED")
        kind = "PARTIAL_CLOSE_OBSERVED" if exits else "OPEN_POSITION_OBSERVED"
    unknown = tuple(sorted(order_ids - known_order_ids))
    _require(bool(unknown), "MANUAL_NO_UNJOURNALED_FILL")
    ordered = tuple(sorted(fill_sets, key=lambda x: x.order_id))
    payload = (signal_id, pid, symbol, kind, str(entries), str(exits), str(hold),
               str(avg), str(stop), unknown, [(x.order_id, x.fill_digest_sha256) for x in ordered])
    return ManualPositionEvidence(signal_id, pid, symbol, kind, entries, exits, hold,
                                  avg, min(times), max(times), stop, ordered, unknown,
                                  _digest(payload))


async def observe_position_fills(probe: Any, *, position_id: str, symbol: str,
                                 signal_id: int, known_order_ids: frozenset[str],
                                 planned_contracts: D, expected_stop: D,
                                 expected_leverage: int, price_tick: D,
                                 earliest_fill_ms: int, latest_fill_ms: int) -> ManualPositionEvidence:
    """Stable REST observations; WebSocket events may wake this path, not prove fills."""
    pid = _identity(position_id)
    before = await probe.raw_open_positions()
    before_stops = await probe.raw_open_stops()
    counts = await probe.raw_open_order_counts()
    # Existing native stop orders may remain. Pending limit, plan and tracking
    # orders are not ignored: a further fill could invalidate this observation.
    _require(all(counts.get(k) == 0 for k in ("limitOrderCount", "planOrderCount", "trackOrderCount")),
             "MANUAL_PENDING_ORDER_PRESENT")
    scope = dict(symbol=symbol, start_ms=earliest_fill_ms, end_ms=latest_fill_ms)
    history = await _census(probe, **scope)
    sets = []
    for oid, row in history.items():
        if str(row.get("positionId")) != pid:
            continue
        first = await probe.raw_order_by_id(oid)
        deals = await probe.raw_order_deal_details(oid)
        second = await probe.raw_order_by_id(oid)
        _require(first == second and str(first.get("positionId")) == pid
                 and first.get("symbol") == symbol and first.get("state") in (3, 4, 5)
                 and str(first.get("orderId")) == oid, "MANUAL_ORDER_NOT_STABLE_FINAL")
        volume = _amount(first.get("dealVol"), zero=True)
        if volume == 0:
            _require(not deals, "MANUAL_ZERO_ORDER_WITH_DEALS")
            continue
        sets.append(build_verified_order_fill_set(order_id=oid, order=first, fills=deals,
                                                  require_strategy_fully_filled=False))
    _require(await _census(probe, **scope) == history, "MANUAL_HISTORY_WITNESS_CHANGED")
    after = await probe.raw_open_positions()
    after_stops = await probe.raw_open_stops()
    after_counts = await probe.raw_open_order_counts()
    _require(_digest(before) == _digest(after) and _digest(before_stops) == _digest(after_stops)
             and counts == after_counts, "MANUAL_INVENTORY_WITNESS_CHANGED")
    matches = [r for r in after if str(r.get("positionId")) == pid]
    _require(len(matches) <= 1 and not any(r.get("symbol") == symbol
             and str(r.get("positionId")) != pid for r in after), "MANUAL_POSITION_ID_AMBIGUOUS")
    return assess_position_fills(signal_id=signal_id, symbol=symbol, position_id=pid,
                                 position=matches[0] if matches else None,
                                 stops=after_stops, fill_sets=tuple(sets),
                                 known_order_ids=known_order_ids, planned_contracts=planned_contracts,
                                 expected_stop=expected_stop, expected_leverage=expected_leverage,
                                 price_tick=price_tick, earliest_fill_ms=earliest_fill_ms,
                                 latest_fill_ms=latest_fill_ms)


class PostgresManualEvidenceStore:
    """Append-only staging, not a strategy state transition.

    Requires the explicitly staged draft tables. No runtime application call
    exists until migration/catalog and lifecycle integration have been reviewed.
    """
    def __init__(self, pool: Any):
        self.pool = pool

    async def persist(self, evidence: ManualPositionEvidence) -> str:
        _require(isinstance(evidence, ManualPositionEvidence) and not evidence.live_authorization,
                 "MANUAL_EVIDENCE_INVALID")
        payload = json.dumps({
            "signal_id": evidence.signal_id, "position_id": evidence.position_id,
            "symbol": evidence.symbol, "kind": evidence.kind,
            "entry_contracts": str(evidence.entry_contracts),
            "exit_contracts": str(evidence.exit_contracts),
            "hold_contracts": str(evidence.hold_contracts),
            "entry_average": str(evidence.entry_average),
            "first_fill_ms": evidence.first_fill_ms, "last_fill_ms": evidence.last_fill_ms,
            "stop_price": str(evidence.stop_price),
            "unknown_order_ids": evidence.unknown_order_ids,
            "orders": [(fs.order_id, fs.fill_digest_sha256) for fs in evidence.fill_sets],
        }, sort_keys=True, separators=(",", ":"))
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                _require(await conn.fetchval("SELECT current_database()") == "mexc_exhaustion"
                         and await conn.fetchval("SELECT current_user") == "t100_live_executor_runtime",
                         "MANUAL_EVIDENCE_DB_ROLE_INVALID")
                # Serialize evidence writers. No exchange POST or order ownership
                # is inferred from this advisory lock.
                await conn.execute("SELECT pg_advisory_xact_lock(401226193)")
                prior = await conn.fetchval(
                    "SELECT payload::text FROM public.t100_v40_manual_evidence WHERE digest=$1",
                    evidence.digest)
                if prior is not None:
                    _require(json.loads(prior) == json.loads(payload), "MANUAL_EVIDENCE_DIGEST_CONFLICT")
                    return "ALREADY_STAGED"
                for fs in evidence.fill_sets:
                    vals = (fs.order_id, evidence.signal_id, evidence.position_id,
                            fs.fill_digest_sha256)
                    await conn.execute(
                        "INSERT INTO public.t100_v40_manual_order_evidence "
                        "(order_id,signal_id,position_id,fill_digest) VALUES ($1,$2,$3,$4) "
                        "ON CONFLICT (order_id) DO NOTHING", *vals)
                    row = await conn.fetchrow(
                        "SELECT order_id,signal_id,position_id,fill_digest FROM "
                        "public.t100_v40_manual_order_evidence WHERE order_id=$1", fs.order_id)
                    _require(row is not None and tuple(row.values()) == vals,
                             "MANUAL_ORDER_ATTRIBUTION_CONFLICT")
                    for deal in fs.fills:
                        await conn.execute(
                            "INSERT INTO public.t100_v40_manual_deal_evidence (trade_id,order_id) "
                            "VALUES ($1,$2) ON CONFLICT (trade_id) DO NOTHING", deal.trade_id, fs.order_id)
                        assigned = await conn.fetchval(
                            "SELECT order_id FROM public.t100_v40_manual_deal_evidence WHERE trade_id=$1",
                            deal.trade_id)
                        _require(assigned == fs.order_id, "MANUAL_DEAL_ATTRIBUTION_CONFLICT")
                await conn.execute(
                    "INSERT INTO public.t100_v40_manual_evidence "
                    "(digest,signal_id,position_id,payload) VALUES ($1,$2,$3,$4::jsonb)",
                    evidence.digest, evidence.signal_id, evidence.position_id, payload)
                return "STAGED_NONAUTHORIZING"
