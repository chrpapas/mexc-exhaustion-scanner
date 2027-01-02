"""Flag-gated manual intervention reconciliation within the portfolio cycle.

Composes the existing read-only fill reconciliation, the immutable evidence
store and the fenced lifecycle bridge into one fail-closed cycle step. It
never posts an order, issues a permit, mutates protection or adopts a position
that was not durably reserved for a confirmed zero-fill automated attempt.

Enabled only by ``T100_V40_MANUAL_RECONCILIATION_ENABLED=true``. Off by
default, so the existing unowned-exposure halt and operator-review paths are
unchanged until an operator explicitly turns this on after the isolated
PostgreSQL and MEXC fixture integration tests have passed.
"""
from __future__ import annotations

from decimal import Decimal as D
from typing import Any

from app.t100_v40_manual_fill_reconciliation import (
    ManualEvidenceError,
    PostgresManualEvidenceStore,
    observe_position_fills,
)
from app.t100_v40_manual_lifecycle import PostgresManualLifecycle

FLAG = "T100_V40_MANUAL_RECONCILIATION_ENABLED"


def enabled(env: Any) -> bool:
    return bool(env) and env.get(FLAG) == "true"


async def _open_reservations(pool: Any, *, now_s: int) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT signal_id, symbol, contracts, stop_price, leverage, price_tick, "
            "observed_at_s, extract(epoch from expires_at)::bigint AS expiry_s "
            "FROM public.t100_v40_manual_reservations "
            "WHERE consumed_at IS NULL AND expires_at > to_timestamp($1::double precision) "
            "ORDER BY signal_id",
            now_s,
        )
    return [dict(r) for r in rows]


def match_unowned_position(
    reservation: dict[str, Any], positions: list[dict[str, Any]],
    *, owned_position_ids: set[str],
) -> dict[str, Any] | None:
    """Return the single unowned venue position matching a reservation, else None.

    Exactly one unowned position may match a symbol; zero or more than one is
    not adopted (ambiguous venue state is never guessed at). This pure helper
    is exercised offline without a database.
    """
    matches = [
        p for p in positions
        if p.get("symbol") == reservation["symbol"]
        and str(p.get("positionId")) not in owned_position_ids
    ]
    if len(matches) != 1:
        return None
    return matches[0]


async def reserve_zero_fill(app: Any, plan: dict[str, Any], price_tick: D) -> str:
    """Durably reserve a confirmed zero-fill attempt within its admission bar.

    ``plan`` is the already-calculated ``entry_plan_snapshot`` (strategy values,
    never recomputed). Any mismatch raises ``ManualEvidenceError`` and leaves the
    logical row's CLOSED / ``V40_LOGICAL_ENTRY_NOT_FILLED`` state unchanged.
    """
    return await PostgresManualLifecycle(app.executor.pool).reserve_zero_fill(
        lease=app.lease, plan=plan, price_tick=price_tick,
        now_s=int(app.clock_s()),
    )


async def _read_finished_stop_ids(probe: Any, *, position_id: str) -> set[str]:
    """One bounded read of a position's finished native-stop close order IDs.

    Mirrors the executor's bounded finished-stop pagination: an empty page ends
    the read. Only triggered (state=3) stops for this position contribute their
    ``placeOrderId`` as a native close-order identity. A bare list cannot prove
    completeness, so this single pass is never used alone for classification.
    """
    native: set[str] = set()
    for page in range(1, 1001):
        batch = await probe.raw_stop_page(page, 100, is_finished=1)
        if not batch:
            return native
        for stop in batch:
            if str(stop.get("positionId")) == position_id and stop.get("state") == 3:
                oid = str(stop.get("placeOrderId") or "")
                if oid.isdigit() and int(oid) > 0:
                    native.add(oid)
    raise ManualEvidenceError("MANUAL_STOP_HISTORY_NOT_COMPLETE")


async def _finished_stop_order_ids(probe: Any, *, position_id: str) -> set[str]:
    """Stable native-stop close order IDs, or fail closed.

    Two complete reads must agree. A missing page, an unstable list or a
    transport error therefore fails closed, so an automated native-stop close
    can never be classified as a manual one on the basis of an incomplete
    stop-history read. The caller still combines this with the exact order
    census and the conservation check before journaling anything.
    """
    first = await _read_finished_stop_ids(probe, position_id=position_id)
    second = await _read_finished_stop_ids(probe, position_id=position_id)
    if first != second:
        raise ManualEvidenceError("MANUAL_STOP_HISTORY_UNSTABLE")
    return first


async def verify_non_native_close_orders(
    probe: Any, *, position_id: str, unknown_order_ids: set[str],
) -> frozenset[str]:
    """Positively identify manual (non-native, non-bot) close order IDs.

    A fill missing from the bot journal is not itself proof of a manual exit:
    an unknown order must not be one of this position's finished native-stop
    close orders. The caller additionally requires every returned ID to be a
    CLOSE_SHORT order before journaling it as an external close.
    """
    native = await _finished_stop_order_ids(probe, position_id=position_id)
    return frozenset(oid for oid in unknown_order_ids if oid not in native)


async def reconcile_external_close(
    app: Any, *, logical: dict[str, Any], known_order_ids: frozenset[str],
    price_tick: D, earliest_fill_ms: int, latest_fill_ms: int,
) -> str:
    """Observe, stage and journal a verified external (manual) close.

    ``known_order_ids`` is every bot-journaled child and native-stop close order
    ID for this logical position. The observation requires stable REST bookends,
    an exact order census and unchanged inventory witnesses; then each unknown
    order is positively identified as non-native before it is journaled as a
    CLOSE_SHORT exit child. Full closes enter the existing accounting path; no
    trailing state is reset.
    """
    from app.t100_v40_manual_fill_reconciliation import (
        PostgresManualEvidenceStore, observe_position_fills,
    )
    from app.t100_v40_manual_lifecycle import PostgresManualLifecycle

    evidence = await observe_position_fills(
        app.probe, position_id=logical["position_id"], symbol=logical["symbol"],
        signal_id=int(logical["signal_id"]), known_order_ids=known_order_ids,
        planned_contracts=D(str(logical["planned_contracts"])),
        expected_stop=D(str(logical["native_stop_price"])),
        expected_leverage=app.caps.leverage,
        price_tick=price_tick, earliest_fill_ms=earliest_fill_ms,
        latest_fill_ms=latest_fill_ms,
    )
    await PostgresManualEvidenceStore(app.executor.pool).persist(evidence)
    verified = await verify_non_native_close_orders(
        app.probe, position_id=evidence.position_id,
        unknown_order_ids=set(evidence.unknown_order_ids),
    )
    return await PostgresManualLifecycle(app.executor.pool).reconcile_external_close(
        lease=app.lease, evidence=evidence, verified_non_native_order_ids=verified,
    )


async def adopt_matching_entries(
    app: Any, *, positions: list[dict[str, Any]], owned_position_ids: set[str],
) -> list[dict[str, Any]]:
    """Observe, stage and adopt unowned positions that match an open reservation.

    Each adoption is a fenced transaction: stable REST bookends, an exact order
    census, immutable evidence staging and a ledger projection that counts the
    position once in the normal four-slot counter. A reservation whose venue
    state is ambiguous or unverified is left alone (reported, never adopted).
    """
    lifecycle = PostgresManualLifecycle(app.executor.pool)
    evidence_store = PostgresManualEvidenceStore(app.executor.pool)
    results: list[dict[str, Any]] = []
    now_s = int(app.clock_s())
    for reservation in await _open_reservations(app.executor.pool, now_s=now_s):
        position = match_unowned_position(reservation, positions,
                                          owned_position_ids=owned_position_ids)
        if position is None:
            continue
        symbol = reservation["symbol"]
        pid = str(position.get("positionId"))
        try:
            evidence = await observe_position_fills(
                app.probe, position_id=pid, symbol=symbol,
                signal_id=int(reservation["signal_id"]), known_order_ids=frozenset(),
                planned_contracts=D(str(reservation["contracts"])),
                expected_stop=D(str(reservation["stop_price"])),
                expected_leverage=int(reservation["leverage"]),
                price_tick=D(str(reservation["price_tick"])),
                earliest_fill_ms=int(reservation["observed_at_s"]) * 1000,
                latest_fill_ms=int(reservation["expiry_s"]) * 1000,
            )
            await evidence_store.persist(evidence)
            status = await lifecycle.adopt_reserved_entry(lease=app.lease,
                                                          evidence=evidence,
                                                          now_s=now_s)
        except ManualEvidenceError as error:
            results.append({"signal_id": reservation["signal_id"], "symbol": symbol,
                            "position_id": pid, "result": "UNVERIFIED_" + str(error),
                            "contracts": str(reservation["contracts"]),
                            "stop_price": str(reservation["stop_price"]),
                            "reservation_expires_at_s": int(reservation["expiry_s"])})
            continue
        results.append({"signal_id": reservation["signal_id"], "symbol": symbol,
                        "position_id": pid, "result": status,
                        "contracts": str(reservation["contracts"]),
                        "stop_price": str(reservation["stop_price"]),
                        "reservation_expires_at_s": int(reservation["expiry_s"])})
    return results
