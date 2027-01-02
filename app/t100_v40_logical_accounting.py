"""Durable funding settlements and final accounting for logical positions.

Funding (migration 049, t100_v40_funding_settlements):
* settlement identity = (venue positionId, venue funding record id);
* completeness: every page of /position/funding_records is read with strict
  metadata (pageSize, currentPage, totalPage, totalCount), rows must be unique
  and belong to the position/symbol, and two complete passes must be equal;
* MEXC's position-scoped funding endpoint may omit positionId in each row.
  Only that documented absence is accepted; explicit conflicting IDs are
  rejected, symbol/short side must match, and open-position holdFee is
  independently reconciled before those rows are persisted;
* exactly once: INSERT ... ON CONFLICT DO NOTHING, then every venue row must
  match its persisted row exactly (a conflicting identity halts);
* restart: a re-run inserts nothing new and verifies the same identities.

Final accounting (t100_v40_logical_accounting), once per CLOSED logical
position: the venue's closed-position record (state 3, closeVol equal to the
logical entry quantity) supplies close price, realised P&L and fees; funding
is the persisted settlement sum and must reconcile with the venue's position
funding (holdFee), including verified four-decimal truncation. GET-only; no
exchange mutation.
"""
from __future__ import annotations

import json
import re
from decimal import Decimal as D, ROUND_DOWN
from typing import Any

PAGE = 100
FUNDING_EXACT_TOLERANCE = D("0.00000001")
VENUE_HOLD_FEE_QUANTUM = D("0.0001")


class V40LogicalAccountingHalted(RuntimeError):
    """Fixed nonsecret status codes only."""


class V40OpenFundingTotalMismatch(V40LogicalAccountingHalted):
    """Exact open position is verified, but two funding totals disagree.

    Do not persist a purported complete snapshot. The application may keep
    protecting the already owned position and retry the read-only accounting.
    This is distinct from a foreign position, incomplete page or ledger conflict.
    """

    def __init__(self, *, records_total: D, venue_total: D,
                 formula_total: D, row_count: int) -> None:
        super().__init__("V40_FUNDING_TOTAL_DIFFERS_FROM_VENUE")
        self.diagnostic = {
            "record_count": row_count,
            "records_total_usdt": str(records_total),
            "venue_hold_fee_usdt": str(venue_total),
            "difference_usdt": str(records_total - venue_total),
            "short_value_times_rate_usdt": str(formula_total),
        }


def _money(value: Any) -> D:
    try:
        out = D(str(value))
    except Exception:
        raise V40LogicalAccountingHalted("V40_ACCOUNTING_NON_DECIMAL") from None
    if not out.is_finite():
        raise V40LogicalAccountingHalted("V40_ACCOUNTING_NON_DECIMAL")
    return out


def funding_total_matches(rows: list[dict[str, Any]], total: D, venue_total: D) -> bool:
    """Compare precise settlement cashflows to the venue holdFee display.

    Observed RED_USDT on 2027-01-01: -0.75086361468 vs -0.7508.
    Accept the existing exact tolerance or the precise four-place truncation
    toward zero, only with independently corroborated short funding formulae.
    Never accept arbitrary proximity or opposite signs; retain full precision.
    """
    if abs(total - venue_total) <= FUNDING_EXACT_TOLERANCE:
        return True
    if not rows or venue_total != total.quantize(VENUE_HOLD_FEE_QUANTUM, rounding=ROUND_DOWN):
        return False
    if total * venue_total < 0:
        return False
    for row in rows:
        value = _money(row.get("positionValue"))
        rate = _money(row.get("rate"))
        amount = _money(row.get("funding"))
        if value < 0 or abs(value * rate - amount) > FUNDING_EXACT_TOLERANCE:
            return False
    return True


def validate_closed_position_record(
    logical: dict[str, Any], record: dict[str, Any],
) -> None:
    """Check exact terminal short-position economics; not close-order proof."""
    if type(logical) is not dict or type(record) is not dict:
        raise V40LogicalAccountingHalted("V40_CLOSED_POSITION_ECONOMICS_UNVERIFIED")
    try:
        entry = _money(logical["filled_contracts"])
        valid = (
            re.fullmatch(r"[1-9][0-9]*", str(logical["position_id"])) is not None
            and str(record.get("positionId")) == str(logical["position_id"])
            and record.get("symbol") == logical["symbol"]
            and type(record.get("positionType")) is int and record["positionType"] == 2
            and type(record.get("state")) is int and record["state"] == 3
            and entry > 0 and _money(record.get("closeVol")) == entry
            and _money(record.get("holdVol")) == 0
            and _money(record.get("closeAvgPrice")) > 0
            and type(record.get("updateTime")) is int and record["updateTime"] > 0
        )
        for key in ("holdFee", "realised", "totalFee"):
            _money(record.get(key))
    except (KeyError, TypeError, ValueError, ArithmeticError, V40LogicalAccountingHalted):
        valid = False
    if not valid:
        raise V40LogicalAccountingHalted("V40_CLOSED_POSITION_ECONOMICS_UNVERIFIED")


class V40LogicalAccounting:
    def __init__(self, *, executor: Any) -> None:
        self.executor = executor
        self.probe = executor.probe

    async def _funding_pass(self, position_id: str, symbol: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page, total_pages, total_count = 1, None, None
        while True:
            raw = await self.probe.raw_funding_page(position_id, page=page, size=PAGE)
            meta = tuple(raw.get(k) for k in ("pageSize", "currentPage", "totalPage", "totalCount"))
            if (
                any(type(v) is not int for v in meta)
                or raw["pageSize"] != PAGE or raw["currentPage"] != page
                or raw["totalCount"] < 0 or raw["totalPage"] < 0
                or (raw["totalPage"] not in (0, 1) if raw["totalCount"] == 0
                    else raw["totalPage"] != (raw["totalCount"] + PAGE - 1) // PAGE)
                or (total_pages is not None and
                    (raw["totalPage"], raw["totalCount"]) != (total_pages, total_count))
                or len(raw["resultList"]) > PAGE
            ):
                raise V40LogicalAccountingHalted("V40_FUNDING_PAGINATION_UNVERIFIED")
            total_pages, total_count = raw["totalPage"], raw["totalCount"]
            rows.extend(raw["resultList"])
            if page >= total_pages:
                break
            page += 1
        ids = [str(r.get("id")) for r in rows]
        if (
            len(rows) != total_count or len(set(ids)) != len(ids)
            or any(not i.isdigit() or int(i) <= 0 for i in ids)
            or any(
                ("positionId" in r and str(r["positionId"]) != position_id)
                or r.get("symbol") != symbol
                or type(r.get("positionType")) is not int or r["positionType"] != 2
                or type(r.get("settleTime")) is not int or r["settleTime"] <= 0
                for r in rows
            )
        ):
            raise V40LogicalAccountingHalted("V40_FUNDING_HISTORY_INCOMPLETE_OR_FOREIGN")
        return rows

    async def collect_funding(self, position_id: str, symbol: str) -> list[dict[str, Any]]:
        first = await self._funding_pass(position_id, symbol)
        second = await self._funding_pass(position_id, symbol)
        encode = lambda rows: sorted(json.dumps(r, sort_keys=True, default=str) for r in rows)
        if encode(first) != encode(second):
            raise V40LogicalAccountingHalted("V40_FUNDING_HISTORY_DRIFT_BETWEEN_PASSES")
        return first

    async def _persist_funding(
        self, conn: Any, logical: dict[str, Any], rows: list[dict[str, Any]],
    ) -> tuple[int, D]:
        """Insert and verify all funding rows inside the caller's transaction."""
        position_id, symbol = logical["position_id"], logical["symbol"]
        inserted = 0
        for row in rows:
            status = await conn.execute(
                "INSERT INTO public.t100_v40_funding_settlements (position_id, record_id, "
                "logical_id, symbol, settle_time_ms, rate, position_value_usdt, "
                "amount_usdt) VALUES ($1,$2,$3,$4,$5,$6,$7,$8) "
                "ON CONFLICT (position_id, record_id) DO NOTHING",
                position_id, str(row["id"]), logical["logical_id"], symbol,
                int(row["settleTime"]), _money(row["rate"]),
                _money(row["positionValue"]), _money(row["funding"]),
            )
            inserted += status.endswith(" 1")
        stored = {
            r["record_id"]: r for r in await conn.fetch(
                "SELECT record_id, logical_id, symbol, amount_usdt, settle_time_ms, "
                "rate, position_value_usdt "
                "FROM public.t100_v40_funding_settlements WHERE position_id=$1",
                position_id,
            )
        }
        for row in rows:
            mine = stored.get(str(row["id"]))
            if (
                mine is None or mine["logical_id"] != logical["logical_id"]
                or mine["symbol"] != symbol
                or mine["amount_usdt"] != _money(row["funding"])
                or mine["settle_time_ms"] != int(row["settleTime"])
                or mine["rate"] != _money(row["rate"])
                or mine["position_value_usdt"] != _money(row["positionValue"])
            ):
                raise V40LogicalAccountingHalted("V40_FUNDING_SETTLEMENT_IDENTITY_CONFLICT")
        if len(stored) != len(rows):
            raise V40LogicalAccountingHalted("V40_FUNDING_PERSISTED_NOT_ON_VENUE")
        return inserted, sum((r["amount_usdt"] for r in stored.values()), D(0))

    async def _verify_scoped_open_funding_total(
        self, logical: dict[str, Any], rows: list[dict[str, Any]],
    ) -> None:
        """For ID-less rows, corroborate the scoped result against venue holdFee.

        The signed funding GET is already filtered by the exact position_id.
        Do not invent a row ID, accept a foreign ID, or assume missing fees
        are zero. A concurrent settlement/close must be observed again.
        """
        positions = await self.probe.raw_open_positions(logical["symbol"])
        matches = [
            p for p in positions
            if str(p.get("positionId")) == logical["position_id"]
        ]
        if (
            len(matches) != 1
            or matches[0].get("symbol") != logical["symbol"]
            or type(matches[0].get("positionType")) is not int
            or matches[0]["positionType"] != 2
            or _money(matches[0].get("holdVol")) <= 0
        ):
            raise V40LogicalAccountingHalted("V40_FUNDING_SCOPED_POSITION_UNVERIFIED")
        total = sum((_money(row.get("funding")) for row in rows), D(0))
        venue_total = _money(matches[0].get("holdFee"))
        if not funding_total_matches(rows, total, venue_total):
            # Diagnostic only: the documented short cashflow is value * rate.
            # Do not silently invert signs or substitute an unverified total.
            formula_total = sum((_money(row.get("positionValue")) * _money(row.get("rate"))
                                 for row in rows), D(0))
            raise V40OpenFundingTotalMismatch(
                records_total=total, venue_total=venue_total,
                formula_total=formula_total, row_count=len(rows),
            )

    async def sync_funding(self, logical: dict[str, Any]) -> tuple[int, D]:
        """Persist a complete verified funding snapshot atomically."""
        rows = await self.collect_funding(logical["position_id"], logical["symbol"])
        if any("positionId" not in row for row in rows):
            await self._verify_scoped_open_funding_total(logical, rows)
        async with self.executor.pool.acquire() as conn:
            async with conn.transaction():
                await self.executor._verified(conn)
                return await self._persist_funding(conn, logical, rows)

    async def _closed_record_once(self, logical: dict[str, Any]) -> dict[str, Any]:
        """Find the exact closed position ID in either documented response shape.

        The observed account can return a bare array without page metadata.
        Such a row is positive exact-ID evidence only; absence from that array
        is never treated as proof that the position does not exist.
        """
        for page in range(1, 1001):
            raw = await self.probe.raw_history_positions_page(
                logical["symbol"], page=page, size=PAGE,
            )
            if type(raw) is dict:
                rows = raw["resultList"]
                exhausted = page >= raw["totalPage"]
            elif type(raw) is list:
                rows = raw
                exhausted = len(raw) < PAGE
            else:
                raise V40LogicalAccountingHalted("V40_HISTORY_PAGINATION_UNVERIFIED")
            matches = [
                row for row in rows
                if str(row.get("positionId")) == logical["position_id"]
            ]
            if len(matches) > 1:
                raise V40LogicalAccountingHalted("V40_CLOSED_POSITION_IDENTITY_AMBIGUOUS")
            if len(matches) == 1:
                return matches[0]
            if exhausted:
                break
        raise V40LogicalAccountingHalted("V40_CLOSED_POSITION_RECORD_NOT_FOUND")

    async def _closed_record(self, logical: dict[str, Any]) -> dict[str, Any]:
        first = await self._closed_record_once(logical)
        second = await self._closed_record_once(logical)
        encode = lambda row: json.dumps(row, sort_keys=True, default=str)
        if encode(first) != encode(second):
            raise V40LogicalAccountingHalted("V40_CLOSED_POSITION_RECORD_UNSTABLE")
        return first

    async def observe_recorded_close_fills(
        self, logical: dict[str, Any], record: dict[str, Any], *,
        verified_sets: list | None = None,
    ) -> dict[str, Any]:
        """Read-only exact fill evidence from known journal and native stop IDs.

        Unjournaled/manual closes are not adopted. This does not settle a
        position, release a slot, or authorize any venue mutation.
        """
        from app.t100_live_fill_ledger import build_verified_order_fill_set

        failure = {"status": "RECORDED_CLOSE_FILLS_UNVERIFIED", "verified": False}
        try:
            validate_closed_position_record(logical, record)
            state = await self.executor.load(logical["logical_id"])
            pid, symbol = str(logical["position_id"]), logical["symbol"]
            if (
                str(state.get("position_id")) != pid or state.get("symbol") != symbol
                or state.get("state") != logical.get("state")
                or _money(state.get("filled_contracts")) != _money(record["closeVol"])
            ):
                return failure
            orders: dict[str, tuple[str | None, Any]] = {}
            for child in state["children"]:
                if child.get("purpose") != "EXIT":
                    continue
                if child.get("state") != "RECONCILED":
                    return failure
                volume = _money(child.get("filled_contracts"))
                if volume < 0:
                    return failure
                if volume == 0:
                    continue
                oid = str(child.get("exchange_order_id") or "")
                external = child.get("external_oid")
                if not external or oid in orders:
                    return failure
                # A draft external-fill journal key is local, not a MEXC externalOid.
                if external == "v40m" + oid:
                    external = None
                orders[oid] = (external, volume)
            first_stops = await self.executor._finished_stops()
            second_stops = await self.executor._finished_stops()
            def own_stops(rows):
                return sorted(json.dumps(r, sort_keys=True, default=str)
                              for r in rows if str(r.get("positionId")) == pid)
            if own_stops(first_stops) != own_stops(second_stops):
                return failure
            seen_stop_ids = set()
            for stop in first_stops:
                if str(stop.get("positionId")) != pid or stop.get("state") != 3:
                    continue
                sid = str(stop.get("id") or "")
                oid = str(stop.get("placeOrderId") or "")
                if (stop.get("symbol") != symbol or not sid.isdigit()
                        or int(sid) <= 0 or sid in seen_stop_ids or oid in orders):
                    return failure
                seen_stop_ids.add(sid)
                orders[oid] = (None, None)
            if not orders:
                return failure
            total, weighted = D(0), D(0)
            trade_ids = set()
            collected = []
            for oid, (external, expected) in orders.items():
                if not oid.isdigit() or int(oid) <= 0:
                    return failure
                first = await self.probe.raw_order_by_id(oid)
                deals = await self.probe.raw_order_deal_details(oid)
                second = await self.probe.raw_order_by_id(oid)
                if first != second:
                    return failure
                if (
                    str(first.get("orderId")) != oid
                    or str(first.get("positionId")) != pid
                    or first.get("symbol") != symbol or first.get("side") != 2
                    or first.get("state") not in (3, 4, 5)
                    or (external is not None and first.get("externalOid") != external)
                ):
                    return failure
                quantity = _money(first.get("dealVol"))
                if quantity < 0 or (expected is not None and expected != quantity):
                    return failure
                if quantity == 0:
                    if deals:
                        return failure
                    continue
                verified = build_verified_order_fill_set(
                    order_id=oid, order=first, fills=deals,
                    require_strategy_fully_filled=False,
                )
                ids = {fill.trade_id for fill in verified.fills}
                if trade_ids.intersection(ids):
                    return failure
                trade_ids.update(ids)
                collected.append(verified)
                total += verified.deal_volume
                weighted += sum((fill.contracts * fill.price for fill in verified.fills), D(0))
            if total <= 0 or total != _money(record["closeVol"]):
                return failure
            avg = _money(record["closeAvgPrice"])
            if abs(weighted / total - avg) > max(D("0.00000001"), avg * D("0.00000001")):
                return failure
            if verified_sets is not None:
                verified_sets.extend(collected)
            return {
                "status": "RECORDED_CLOSE_FILLS_OBSERVED_NONAUTHORIZING",
                "verified": True, "order_count": len(orders), "deal_count": len(trade_ids),
            }
        except Exception:
            return failure

    async def finalize(self, logical: dict[str, Any]) -> str:
        """Atomically record funding and final accounting for CLOSED positions."""
        if logical["state"] != "CLOSED" or not logical["position_id"]:
            raise V40LogicalAccountingHalted("V40_ACCOUNTING_POSITION_NOT_CLOSED")
        record = await self._closed_record(logical)
        validate_closed_position_record(logical, record)
        entry = _money(logical["filled_contracts"])
        entry_price = _money(logical["entry_price"])
        if entry_price <= 0:
            raise V40LogicalAccountingHalted("V40_ACCOUNTING_ENTRY_PRICE_INVALID")
        rows = await self.collect_funding(logical["position_id"], logical["symbol"])
        async with self.executor.pool.acquire() as conn:
            async with conn.transaction():
                await self.executor._verified(conn)
                current = await conn.fetchrow(
                    "SELECT state,position_id,symbol,filled_contracts,entry_price "
                    "FROM public.t100_v40_logical_positions WHERE logical_id=$1 FOR UPDATE",
                    logical["logical_id"],
                )
                if current is None or tuple(current.values()) != (
                    "CLOSED", logical["position_id"], logical["symbol"], entry, entry_price,
                ):
                    raise V40LogicalAccountingHalted("V40_ACCOUNTING_LOGICAL_STATE_CHANGED")
                _new, funding = await self._persist_funding(conn, logical, rows)
                if not funding_total_matches(rows, funding, _money(record.get("holdFee"))):
                    raise V40LogicalAccountingHalted("V40_FUNDING_TOTAL_DIFFERS_FROM_VENUE")
                values = (
                    logical["logical_id"], logical["position_id"], logical["symbol"], entry,
                    entry_price, _money(record["closeVol"]),
                    _money(record["closeAvgPrice"]), _money(record["realised"]),
                    _money(record["totalFee"]), funding, len(rows),
                    int(record["updateTime"]),
                )
                inserted = await conn.fetchrow(
                    "INSERT INTO public.t100_v40_logical_accounting (logical_id, position_id, "
                    "symbol, entry_contracts, entry_price, closed_contracts, close_avg_price, "
                    "realised_usdt, fees_usdt, funding_usdt, funding_records, closed_at_ms) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) "
                    "ON CONFLICT (logical_id) DO NOTHING RETURNING logical_id", *values,
                )
                if inserted is None:
                    existing = await conn.fetchrow(
                        "SELECT logical_id,position_id,symbol,entry_contracts,entry_price,"
                        "closed_contracts,close_avg_price,realised_usdt,fees_usdt,"
                        "funding_usdt,funding_records,closed_at_ms "
                        "FROM public.t100_v40_logical_accounting WHERE logical_id=$1",
                        logical["logical_id"],
                    )
                    if existing is None or tuple(existing.values()) != values:
                        raise V40LogicalAccountingHalted("V40_ACCOUNTING_IDENTITY_CONFLICT")
                    return "V40_ACCOUNTING_ALREADY_FINAL"
                return "V40_ACCOUNTING_FINAL_RECORDED"

    async def finalize_emergency_close(self, logical: dict[str, Any]) -> str:
        """Atomically close a REVIEW row and record funding/final accounting.

        Unlike ``_set_state(CLOSED)`` followed by ``finalize``, this performs
        the funding rows, the final accounting row and the REVIEW -> CLOSED
        transition in ONE role-verified transaction. Any failure rolls back
        every write, so the logical position and its slot are not released
        prematurely. Restart replays only GET/SQL verification, never a close.
        """
        if logical["state"] not in ("REVIEW", "CLOSED") or not logical["position_id"]:
            raise V40LogicalAccountingHalted("V40_ACCOUNTING_POSITION_NOT_CLOSED")
        record = await self._closed_record(logical)
        validate_closed_position_record(logical, record)
        entry = _money(logical["filled_contracts"])
        entry_price = _money(logical["entry_price"])
        if entry_price <= 0:
            raise V40LogicalAccountingHalted("V40_ACCOUNTING_ENTRY_PRICE_INVALID")
        rows = await self.collect_funding(logical["position_id"], logical["symbol"])
        async with self.executor.pool.acquire() as conn:
            async with conn.transaction():
                await self.executor._verified(conn)
                current = await conn.fetchrow(
                    "SELECT state,position_id,symbol,filled_contracts,entry_price "
                    "FROM public.t100_v40_logical_positions WHERE logical_id=$1 FOR UPDATE",
                    logical["logical_id"],
                )
                if current is None or tuple(current.values()) != (
                    logical["state"], logical["position_id"], logical["symbol"],
                    entry, entry_price,
                ):
                    raise V40LogicalAccountingHalted("V40_ACCOUNTING_LOGICAL_STATE_CHANGED")
                _new, funding = await self._persist_funding(conn, logical, rows)
                if not funding_total_matches(rows, funding, _money(record.get("holdFee"))):
                    raise V40LogicalAccountingHalted("V40_FUNDING_TOTAL_DIFFERS_FROM_VENUE")
                values = (
                    logical["logical_id"], logical["position_id"], logical["symbol"], entry,
                    entry_price, _money(record["closeVol"]),
                    _money(record["closeAvgPrice"]), _money(record["realised"]),
                    _money(record["totalFee"]), funding, len(rows),
                    int(record["updateTime"]),
                )
                inserted = await conn.fetchrow(
                    "INSERT INTO public.t100_v40_logical_accounting (logical_id, position_id, "
                    "symbol, entry_contracts, entry_price, closed_contracts, close_avg_price, "
                    "realised_usdt, fees_usdt, funding_usdt, funding_records, closed_at_ms) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) "
                    "ON CONFLICT (logical_id) DO NOTHING RETURNING logical_id", *values,
                )
                if inserted is None:
                    existing = await conn.fetchrow(
                        "SELECT logical_id,position_id,symbol,entry_contracts,entry_price,"
                        "closed_contracts,close_avg_price,realised_usdt,fees_usdt,"
                        "funding_usdt,funding_records,closed_at_ms "
                        "FROM public.t100_v40_logical_accounting WHERE logical_id=$1",
                        logical["logical_id"],
                    )
                    if existing is None or tuple(existing.values()) != values:
                        raise V40LogicalAccountingHalted("V40_ACCOUNTING_IDENTITY_CONFLICT")
                if logical["state"] == "REVIEW":
                    await conn.execute(
                        "UPDATE public.t100_v40_logical_positions SET state='CLOSED', "
                        "review_reason=$2, updated_at=now() WHERE logical_id=$1",
                        logical["logical_id"], "V40_EMERGENCY_CLOSE_VERIFIED",
                    )
                return (
                    "V40_ACCOUNTING_FINAL_RECORDED" if inserted is not None
                    else "V40_ACCOUNTING_ALREADY_FINAL"
                )
