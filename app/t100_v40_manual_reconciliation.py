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


async def _open_reservations(pool: Any) -> list[dict[str, Any]]:
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT signal_id, symbol, contracts, stop_price, leverage, price_tick, "
            "observed_at_s, extract(epoch from expires_at)::bigint AS expiry_s "
            "FROM public.t100_v40_manual_reservations "
            "WHERE consumed_at IS NULL AND expires_at > clock_timestamp() "
            "ORDER BY signal_id",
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
    for reservation in await _open_reservations(app.executor.pool):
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
                                                          evidence=evidence)
        except ManualEvidenceError as error:
            results.append({"signal_id": reservation["signal_id"], "symbol": symbol,
                            "position_id": pid, "result": "UNVERIFIED_" + str(error)})
            continue
        results.append({"signal_id": reservation["signal_id"], "symbol": symbol,
                        "position_id": pid, "result": status})
    return results
