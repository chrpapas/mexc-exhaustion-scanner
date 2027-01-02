"""Existing V40 guardian compatibility with logical positions (048--050).

This is an observation path for the ALREADY DEPLOYED durable guardian worker,
not another service or trading engine. It reconciles one logical position over
multiple child orders and aggregate native stops, including partial reductions,
native fills and delayed residuals. Every SQL snapshot is SELECT-only and every
venue read is signed GET-only. REVIEW, UNKNOWN, orphan protection, quantity
non-conservation, unowned exposure and incomplete accounting are critical.

The guardian never adopts, resets, opens, closes or amends anything.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal as D
from typing import Any

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_four_slot_mexc_readonly import _components
from app.t100_live_four_slot_snapshot_coordinator import _valid_counts, _venue_digest
from app.t100_live_guardian_readonly_once import GetOnlyMexcTransport
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_canary_account_guardian import V40CanaryGuardianHeartbeat
from app.t100_v40_guardian_ledger_reader import V40_GUARDIAN_READER_ROLE
from app.t100_v40_logical_position import assess_protection

_TABLES = (
    "t100_v40_logical_positions", "t100_v40_child_orders",
    "t100_v40_native_stop_fills", "t100_v40_logical_accounting",
    "t100_v40_funding_settlements",
)
_SELECTS = (
    "SELECT * FROM public.t100_v40_logical_positions ORDER BY logical_id",
    "SELECT *, created_at >= clock_timestamp()-interval '8 seconds' "
    "AS recent_submitting FROM public.t100_v40_child_orders "
    "ORDER BY logical_id,purpose,child_index,external_oid",
    "SELECT * FROM public.t100_v40_native_stop_fills ORDER BY order_id",
    "SELECT * FROM public.t100_v40_logical_accounting ORDER BY logical_id",
    "SELECT * FROM public.t100_v40_funding_settlements "
    "ORDER BY position_id,record_id",
)


class V40LogicalGuardianHalted(RuntimeError):
    pass


@dataclass(frozen=True)
class V40LogicalLedgerSnapshot:
    positions: list[dict[str, Any]]
    children: list[dict[str, Any]]
    native_fills: list[dict[str, Any]]
    accounting: list[dict[str, Any]]
    funding: list[dict[str, Any]]
    readonly_repeatable_read: bool


class V40LogicalGuardianReader:
    def __init__(self, pool: Any, *, expected_role: str) -> None:
        if pool is None or expected_role not in (TARGET_ROLE, V40_GUARDIAN_READER_ROLE):
            raise V40LogicalGuardianHalted("V40_LOGICAL_GUARDIAN_READER_CONFIG_INVALID")
        self.pool = pool
        self.expected_role = expected_role

    async def _identity(self, conn: Any) -> None:
        if not (
            await conn.fetchval("SELECT current_user") == self.expected_role
            and await conn.fetchval("SELECT current_database()") == EXPECTED_DATABASE
            and await conn.fetchval("SELECT current_setting('transaction_read_only')") == "on"
            and await conn.fetchval("SELECT current_setting('transaction_isolation')")
            == "repeatable read"
        ):
            raise V40LogicalGuardianHalted("V40_LOGICAL_GUARDIAN_ROLE_OR_ISOLATION_INVALID")

    async def has_integrated_positions(self) -> bool:
        """False only when 048 is absent or has never been used.

        An empty 048 table retains the legacy guardian's flat/TAG756 path.
        Once a logical row exists, the logical path remains active after close.
        """
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction(isolation="repeatable_read", readonly=True):
                    await self._identity(conn)
                    present = await conn.fetchval(
                        "SELECT to_regclass('public.t100_v40_logical_positions') IS NOT NULL"
                    )
                    if present is not True:
                        return False
                    count = await conn.fetchval(
                        "SELECT count(*)::int FROM public.t100_v40_logical_positions"
                    )
                    if type(count) is not int:
                        raise V40LogicalGuardianHalted("V40_LOGICAL_GUARDIAN_COUNT_INVALID")
                    return count > 0
        except V40LogicalGuardianHalted:
            raise
        except Exception as error:
            from app.t100_v40_guardian_db_resilience import safe_db_halt
            raise V40LogicalGuardianHalted(
                safe_db_halt(error,"V40_LOGICAL_GUARDIAN_PRESENCE_READ_FAILED")
            ) from None

    async def read_snapshot(self) -> V40LogicalLedgerSnapshot:
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction(isolation="repeatable_read", readonly=True):
                    await self._identity(conn)
                    grants = await conn.fetch(
                        "SELECT has_table_privilege(current_user,'public.'||name,'SELECT') "
                        "AS can_select, has_table_privilege(current_user,'public.'||name,"
                        "'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') AS can_mutate "
                        "FROM unnest($1::text[]) AS name", list(_TABLES),
                    )
                    if (
                        type(grants) not in (list, tuple) or len(grants) != len(_TABLES)
                        or any(row["can_select"] is not True for row in grants)
                        or (
                            self.expected_role == V40_GUARDIAN_READER_ROLE
                            and any(row["can_mutate"] is not False for row in grants)
                        )
                    ):
                        raise V40LogicalGuardianHalted("V40_LOGICAL_GUARDIAN_GRANTS_INVALID")
                    tables = []
                    for statement in _SELECTS:
                        rows = await conn.fetch(statement)
                        if type(rows) not in (list, tuple):
                            raise V40LogicalGuardianHalted("V40_LOGICAL_GUARDIAN_ROWS_INVALID")
                        tables.append([dict(row) for row in rows])
                    return V40LogicalLedgerSnapshot(*tables, readonly_repeatable_read=True)
        except V40LogicalGuardianHalted:
            raise
        except Exception:
            raise V40LogicalGuardianHalted("V40_LOGICAL_GUARDIAN_SNAPSHOT_FAILED") from None


def _halt(status: str) -> V40CanaryGuardianHeartbeat:
    return V40CanaryGuardianHeartbeat(status)


def _decimal(value: Any) -> D:
    try:
        result = D(str(value))
    except Exception:
        raise V40LogicalGuardianHalted("quantity") from None
    if not result.is_finite():
        raise V40LogicalGuardianHalted("quantity")
    return result


def _position_identity(value: Any) -> str | None:
    if type(value) not in (int, str):
        return None
    identity = str(value)
    if not identity.isascii() or not identity.isdecimal() or identity.startswith("0"):
        return None
    return identity


def _child_fill(child: dict[str, Any], orders: dict[str, Any]) -> D:
    state = child.get("state")
    if state == "UNKNOWN":
        raise V40LogicalGuardianHalted("unknown_child")
    planned = _decimal(child.get("planned_contracts"))
    if state == "RECONCILED":
        filled = _decimal(child.get("filled_contracts") or 0)
    elif state == "SUBMITTING":
        order = orders.get(child.get("external_oid"))
        if order is None and child.get("recent_submitting") is True:
            # Durable SUBMITTING precedes the one possible POST. Only this
            # bounded fresh pre-visibility window is ordinary; stale/missing
            # origins and every UNKNOWN remain critical.
            return D(0)
        if type(order) is not dict:
            raise V40LogicalGuardianHalted("child_origin")
        # MEXC futures: 3=OPEN_SHORT and 2=CLOSE_SHORT for this frozen
        # short-only strategy. Side 4 is CLOSE_LONG and is never valid here.
        expected_side = 3 if child.get("purpose") == "ENTRY" else 2
        if order.get("side") != expected_side:
            raise V40LogicalGuardianHalted("child_origin")
        filled = _decimal(order.get("dealVol") or 0)
    else:
        raise V40LogicalGuardianHalted("unknown_child")
    if filled < 0 or filled > planned:
        raise V40LogicalGuardianHalted("conservation")
    return filled


def assess_logical_guardian(
    snapshot: V40LogicalLedgerSnapshot, *, positions: list[dict[str, Any]],
    stops: list[dict[str, Any]], orders: dict[str, Any],
) -> V40CanaryGuardianHeartbeat:
    """Pure conservation/protection assessment over one stable witness window."""
    try:
        # Fail closed on incomplete/unbound observations. Never use this
        # assessment to authorize recovery, order submission or adoption.
        if snapshot.readonly_repeatable_read is not True:
            return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
        logical_ids = {r["logical_id"] for r in snapshot.positions}
        if (
            len(logical_ids) != len(snapshot.positions)
            or any(r["logical_id"] not in logical_ids for rows in (
                snapshot.children, snapshot.native_fills,
                snapshot.accounting, snapshot.funding,
            ) for r in rows)
        ):
            return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
        children_by: dict[str, list[dict[str, Any]]] = {}
        native_by: dict[str, list[dict[str, Any]]] = {}
        for child in snapshot.children:
            children_by.setdefault(child["logical_id"], []).append(child)
        for fill in snapshot.native_fills:
            native_by.setdefault(fill["logical_id"], []).append(fill)
        accounting = {row["logical_id"]: row for row in snapshot.accounting}
        if len(accounting) != len(snapshot.accounting):
            return _halt("V40_GUARDIAN_LOGICAL_ACCOUNTING_HALT")
        funding_by: dict[str, list[dict[str, Any]]] = {}
        for row in snapshot.funding:
            funding_by.setdefault(row["logical_id"], []).append(row)
        # One exchange position ID must never be attributed to two logical
        # rows, even if one of the rows is already CLOSED.
        ledger_position_ids: set[str] = set()
        for row in snapshot.positions:
            if row.get("position_id") is not None:
                pid = _position_identity(row["position_id"])
                if pid is None or pid in ledger_position_ids:
                    return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
                ledger_position_ids.add(pid)
        venue_by_symbol: dict[str, dict[str, Any]] = {}
        venue_position_ids: set[str] = set()
        for position in positions:
            symbol = position.get("symbol")
            position_id = str(position.get("positionId", ""))
            if (
                symbol in venue_by_symbol
                or position_id in venue_position_ids
                or not position_id.isascii() or not position_id.isdecimal()
                or int(position_id) <= 0
                or position.get("positionType") != 2
                or position.get("openType") != 2
                or position.get("state") != 1
                or _decimal(position.get("holdVol")) <= 0
            ):
                return _halt("V40_GUARDIAN_LOGICAL_UNOWNED_EXPOSURE_HALT")
            venue_by_symbol[symbol] = position
            venue_position_ids.add(position_id)
        active_rows = [r for r in snapshot.positions if r["state"] != "CLOSED"]
        if len(active_rows) > 4:
            return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
        active_symbols = {r["symbol"] for r in active_rows}
        if len(active_symbols) != len(active_rows):
            return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
        if any(r["state"] == "REVIEW" for r in active_rows):
            return _halt("V40_GUARDIAN_LOGICAL_REVIEW_HALT")
        if set(venue_by_symbol) != active_symbols:
            # ENTERING with zero fill is the only allowed venue-flat logical.
            if any(
                r["state"] != "ENTERING" or r["symbol"] in venue_by_symbol
                for r in active_rows if r["symbol"] not in venue_by_symbol
            ) or any(symbol not in active_symbols for symbol in venue_by_symbol):
                return _halt("V40_GUARDIAN_LOGICAL_UNOWNED_EXPOSURE_HALT")
        live_stops = [s for s in stops if s.get("state") == 1]
        live_symbols = {s.get("symbol") for s in live_stops}
        stop_ids = [str(s.get("id", "")) for s in live_stops]
        if len(set(stop_ids)) != len(stop_ids) or any(
            not sid.isascii() or not sid.isdecimal() or int(sid) <= 0
            for sid in stop_ids
        ):
            return _halt("V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT")
        if any(symbol not in venue_by_symbol for symbol in live_symbols):
            return _halt("V40_GUARDIAN_LOGICAL_ORPHAN_STOP_HALT")
        delayed_without_stops = False
        for row in snapshot.positions:
            logical = row["logical_id"]
            symbol = row["symbol"]
            children = children_by.get(logical, [])
            entry = sum((_child_fill(c, orders) for c in children if c["purpose"] == "ENTRY"), D(0))
            exits = sum((_child_fill(c, orders) for c in children if c["purpose"] == "EXIT"), D(0))
            native = sum((_decimal(f["filled_contracts"]) for f in native_by.get(logical, [])), D(0))
            expected_hold = entry - exits - native
            if expected_hold < 0:
                return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
            if row["state"] == "CLOSED":
                # Historical rows are checked against their own immutable
                # venue ID, not the symbol of a later, separately owned trade.
                # Keep full quantity, order and final-accounting requirements.
                pid = _position_identity(row.get("position_id"))
                native_rows = native_by.get(logical, [])
                funding_rows = funding_by.get(logical, [])
                if (
                    expected_hold != 0
                    or any(
                        c["state"] != "RECONCILED"
                        or c.get("purpose") not in ("ENTRY", "EXIT")
                        or c.get("filled_contracts") is None
                        for c in children
                    )
                    or any(_decimal(f["filled_contracts"]) < 0 for f in native_rows)
                    or (pid is not None and pid in venue_position_ids)
                ):
                    return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
                if pid is not None and any(
                    _position_identity(stop.get("positionId")) == pid
                    for stop in live_stops
                ):
                    return _halt("V40_GUARDIAN_LOGICAL_ORPHAN_STOP_HALT")
                if entry > 0:
                    if pid is None:
                        return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
                    if any(
                        _position_identity(f.get("position_id")) != pid
                        or f.get("symbol") != symbol
                        for f in native_rows
                    ):
                        return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
                    final = accounting.get(logical)
                    if (
                        final is None
                        or _position_identity(final.get("position_id")) != pid
                        or final.get("symbol") != symbol
                        or final["entry_contracts"] != entry
                        or final["closed_contracts"] != entry
                        or final["funding_records"] != len(funding_rows)
                        or any(
                            _position_identity(f.get("position_id")) != pid
                            or f.get("symbol") != symbol
                            for f in funding_rows
                        )
                    ):
                        return _halt("V40_GUARDIAN_LOGICAL_ACCOUNTING_HALT")
                elif pid is not None or native_rows or funding_rows or logical in accounting:
                    return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
                continue
            position = venue_by_symbol.get(symbol)
            venue_hold = _decimal(position["holdVol"]) if position is not None else D(0)
            if venue_hold != expected_hold:
                return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
            own_stops = [s for s in live_stops if s.get("symbol") == symbol]
            if position is None:
                if row["state"] == "ENTERING" and expected_hold == 0 and not own_stops:
                    continue
                return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")
            # An ENTERING row may not yet have a venue ID persisted.
            # Once OPEN/CLOSING, symbol and quantity alone are not ownership.
            stored_id = row.get("position_id")
            if (
                (row["state"] in ("OPEN", "CLOSING") or stored_id is not None)
                and str(stored_id) != str(position.get("positionId"))
            ):
                return _halt("V40_GUARDIAN_LOGICAL_UNOWNED_EXPOSURE_HALT")
            if row["state"] in ("ENTERING", "OPEN"):
                protection = assess_protection(
                    position=position, stops=stops, symbol=symbol,
                    logical_stop_price=_decimal(row["native_stop_price"]),
                )
                if not protection.protected:
                    return _halt("V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT")
            elif row["state"] == "CLOSING":
                if own_stops:
                    protection = assess_protection(
                        position=position, stops=stops, symbol=symbol,
                        logical_stop_price=_decimal(row["native_stop_price"]),
                    )
                    if not protection.protected:
                        return _halt("V40_GUARDIAN_LOGICAL_AGGREGATE_PROTECTION_HALT")
                else:
                    normal_child = any(
                        c["purpose"] == "EXIT" and c.get("exit_kind") == "normal_exit"
                        for c in children
                    )
                    if row.get("normal_exit_bar_ts") is None or not (
                        normal_child or native_by.get(logical)
                    ):
                        return _halt("V40_GUARDIAN_LOGICAL_DELAYED_EXIT_PROVENANCE_HALT")
                    delayed_without_stops = True
            else:
                return _halt("V40_GUARDIAN_LOGICAL_REVIEW_HALT")
        count = sum(1 for row in active_rows if row["symbol"] in venue_by_symbol)
        if not active_rows and count == 0 and not positions and not [
            s for s in stops if s.get("state") == 1
        ]:
            return V40CanaryGuardianHeartbeat(
                "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING",
                monitored_account_flat=True, inventory_two_signed_get_bookends=True,
                hedge_mode_verified=True, ledger_provenance_verified=True,
                incident_alert=False,
            )
        return V40CanaryGuardianHeartbeat(
            "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING",
            monitored_account_flat=False, inventory_two_signed_get_bookends=True,
            hedge_mode_verified=True, ledger_provenance_verified=True,
            incident_alert=False, owned_cross_positions_count=count,
            all_owned_cross_native_market_sl_verified=not delayed_without_stops,
        )
    except V40LogicalGuardianHalted as error:
        code = str(error)
        statuses = {
            "unknown_child": "V40_GUARDIAN_LOGICAL_UNKNOWN_CHILD_HALT",
            "child_origin": "V40_GUARDIAN_LOGICAL_CHILD_ORIGIN_HALT",
            "quantity": "V40_GUARDIAN_LOGICAL_CONSERVATION_HALT",
            "conservation": "V40_GUARDIAN_LOGICAL_CONSERVATION_HALT",
        }
        return _halt(statuses.get(code, "V40_GUARDIAN_LOGICAL_CONSERVATION_HALT"))
    except Exception:
        return _halt("V40_GUARDIAN_LOGICAL_CONSERVATION_HALT")


async def observe_v40_logical_guardian(
    *, reader: V40LogicalGuardianReader, signed_get: GetOnlyMexcTransport,
    retry_transient_mode_get: bool = False,
) -> V40CanaryGuardianHeartbeat:
    if (
        type(reader) is not V40LogicalGuardianReader
        or type(signed_get) is not GetOnlyMexcTransport
        or hasattr(signed_get, "_private_post")
    ):
        return _halt("V40_GUARDIAN_INDEPENDENT_READER_OR_GET_INVALID_HALT")
    from app.t100_v40_guardian_account_and_owned import _hedge_mode_bounded_get
    from app.t100_v40_guardian_get_failure_codes import guardian_mode_halt_from_venue_error
    from app.t100_live_readonly_probe import VenueReadHalted
    try:
        mode = await _hedge_mode_bounded_get(
            signed_get, retry_transient=retry_transient_mode_get,
        )
    except VenueReadHalted as error:
        return _halt(guardian_mode_halt_from_venue_error(error))
    except Exception:
        return _halt("V40_GUARDIAN_HEDGE_MODE_SIGNED_GET_FAILED_HALT")
    if mode != 1:
        return _halt("V40_GUARDIAN_ACCOUNT_HEDGE_MODE_UNVERIFIED_HALT")
    try:
        venue, completeness = _components(signed_get)
        first = await reader.read_snapshot()
        before_positions = await venue.open_positions()
        before_stops = await venue.open_stop_orders()
        before_hash = _venue_digest(before_positions, before_stops)
        inventory = await completeness.inspect()
        orders = {}
        symbols = {row["logical_id"]: row["symbol"] for row in first.positions}
        for child in first.children:
            if child["state"] in ("SUBMITTING", "UNKNOWN"):
                orders[child["external_oid"]] = await venue.order_by_external_oid(
                    symbols[child["logical_id"]], child["external_oid"],
                )
        second = await reader.read_snapshot()
        after_positions = await venue.open_positions()
        after_stops = await venue.open_stop_orders()
        after_hash = _venue_digest(after_positions, after_stops)
    except Exception:
        return _halt("V40_GUARDIAN_LOGICAL_LEDGER_OR_VENUE_UNAVAILABLE_HALT")
    if (
        first != second or before_hash != after_hash
        or not _valid_counts(inventory, len(after_positions), len(after_stops))
    ):
        return _halt("V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT")
    return assess_logical_guardian(
        second, positions=after_positions, stops=after_stops, orders=orders,
    )
