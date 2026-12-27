"""Draft transactional bridge from staged external fills to the logical ledger.

Not wired into the production application. No exchange POST, permit issuance
or protection mutation. A matching reservation and verified evidence are
required; the caller must establish current signed account/venue provenance.
"""
from __future__ import annotations

from decimal import Decimal as D
from typing import Any

from app.t100_v40_manual_fill_reconciliation import (
    ManualPositionEvidence, ManualEvidenceError, _require,
)
from app.t100_live_leader_fencing import LeaderLease

BAR_MS = 1800000


def _bar(ms: int) -> int:
    return ms // BAR_MS * 1800


def _check_fill(fs: Any) -> tuple[int, D]:
    # The existing quota journal allocates one bar per child. Do not silently
    # assign a multi-bar manual fill to one bar or discard signed fee evidence.
    bars = {_bar(x.timestamp_ms) for x in fs.fills}
    fee = sum((x.fee_usdt for x in fs.fills), D(0))
    _require(len(bars) == 1 and fee.is_finite() and fee >= 0,
             "MANUAL_CHILD_BAR_OR_FEE_UNSUPPORTED")
    return bars.pop(), fee


class PostgresManualLifecycle:
    """Isolated draft schema only; all ownership changes are fenced SQL writes."""
    def __init__(self, pool: Any):
        self.pool = pool

    async def _lock(self, conn: Any, lease: LeaderLease) -> None:
        _require(isinstance(lease, LeaderLease) and lease.lease_name == "t100-live-executor",
                 "MANUAL_LEASE_INVALID")
        _require(await conn.fetchval("SELECT current_database()") == "mexc_exhaustion"
                 and await conn.fetchval("SELECT current_user") == "t100_live_executor_runtime",
                 "MANUAL_LIFECYCLE_DB_ROLE_INVALID")
        # Lock the current executor lease before any strategy ledger write.
        # Another executor cannot take over this lease until transaction end.
        current = await conn.fetchval(
            "SELECT 1 FROM public.t100_live_executor_leases WHERE lease_name=$1 "
            "AND holder_id=$2 AND fencing_token=$3 AND lease_expires_at>clock_timestamp() "
            "FOR UPDATE", lease.lease_name, lease.holder_id, lease.fencing_token)
        _require(current == 1, "MANUAL_LEASE_STALE")
        await conn.execute("SELECT pg_advisory_xact_lock(401226193)")

    async def _row(self, conn: Any, signal_id: int) -> dict:
        row = await conn.fetchrow(
            "SELECT * FROM public.t100_v40_logical_positions WHERE signal_id=$1 FOR UPDATE",
            signal_id)
        _require(row is not None, "MANUAL_LOGICAL_NOT_FOUND")
        return dict(row)

    async def _children(self, conn: Any, logical: str) -> list:
        return [dict(r) for r in await conn.fetch(
            "SELECT * FROM public.t100_v40_child_orders WHERE logical_id=$1 "
            "ORDER BY purpose,child_index", logical)]

    async def _staged(self, conn: Any, evidence: ManualPositionEvidence) -> None:
        _require(isinstance(evidence, ManualPositionEvidence)
                 and evidence.live_authorization is False, "MANUAL_EVIDENCE_INVALID")
        row = await conn.fetchrow(
            "SELECT signal_id,position_id,payload->>'kind' AS kind,"
            "payload->>'entry_contracts' AS entry_contracts,"
            "payload->>'exit_contracts' AS exit_contracts,"
            "payload->>'hold_contracts' AS hold_contracts,"
            "payload->>'entry_average' AS entry_average,"
            "payload->>'stop_price' AS stop_price "
            "FROM public.t100_v40_manual_evidence WHERE digest=$1", evidence.digest)
        _require(row is not None and tuple(row.values()) == (
            evidence.signal_id,evidence.position_id,evidence.kind,
            str(evidence.entry_contracts),str(evidence.exit_contracts),
            str(evidence.hold_contracts),str(evidence.entry_average),str(evidence.stop_price),
        ), "MANUAL_EVIDENCE_NOT_STAGED")
        for fs in evidence.fill_sets:
            match = await conn.fetchval(
                "SELECT 1 FROM public.t100_v40_manual_order_evidence "
                "WHERE order_id=$1 AND signal_id=$2 AND position_id=$3 AND fill_digest=$4",
                fs.order_id,evidence.signal_id,evidence.position_id,fs.fill_digest_sha256)
            _require(match == 1, "MANUAL_ORDER_EVIDENCE_NOT_STAGED")

    async def _capacity(self, conn: Any, *, signal_id: int, now_s: int) -> None:
        count = await conn.fetchval(
            "SELECT count(*) FROM public.t100_v40_logical_positions WHERE state<>'CLOSED'")
        reserved = await conn.fetchval(
            "SELECT count(*) FROM public.t100_v40_manual_reservations "
            "WHERE consumed_at IS NULL AND expires_at>to_timestamp($2::double precision) "
            "AND signal_id<>$1",
            signal_id, now_s)
        _require(count + reserved < 4, "MANUAL_NO_PORTFOLIO_SLOT")

    async def reserve_zero_fill(self, *, lease: LeaderLease, plan: dict,
                                price_tick: D, now_s: int) -> str:
        """Reserve only a durably reconciled zero-fill attempt, never UNKNOWN.

        Expiry is the end of the original admission bar. A later manual fill
        cannot be represented as the same frozen admission. ``now_s`` is the
        application clock: the reservation's bar is an application-clock
        concept, so its liveness is never judged against the database clock
        (app/DB skew must not resurrect or expire a reservation mid-cycle).
        """
        sid = plan["signal_id"]
        observed = plan["observed_at_s"]
        _require(type(sid) is int and sid > 0 and type(observed) is int
                 and observed > 0 and type(now_s) is int and now_s > 0
                 and plan.get("direction") == "SHORT"
                 and plan.get("margin_mode") == "CROSS"
                 and type(plan.get("leverage")) is int and 1 <= plan["leverage"] <= 125
                 and price_tick.is_finite() and price_tick > 0,
                 "MANUAL_RESERVATION_PLAN_INVALID")
        expires = (observed // 1800 + 1) * 1800
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await self._lock(conn, lease)
                row = await self._row(conn,sid)
                children = await self._children(conn,row["logical_id"])
                _require(row["state"] == "CLOSED" and row["position_id"] is None
                         and row["review_reason"] == "V40_LOGICAL_ENTRY_NOT_FILLED"
                         and row["filled_contracts"] == 0
                         and row["symbol"] == plan["symbol"]
                         and row["planned_contracts"] == D(plan["order_contracts"])
                         and row["native_stop_price"] == D(plan["stop"])
                         and bool(children)
                         and all(c["purpose"]=="ENTRY" and c["state"]=="RECONCILED"
                                 and c["filled_contracts"]==0 and c["exchange_order_id"]
                                 for c in children),
                         "MANUAL_AUTOMATED_ZERO_FILL_UNPROVEN")
                _require(await conn.fetchval(
                             "SELECT to_timestamp($1::double precision)"
                             ">to_timestamp($2::double precision)",expires,now_s),
                         "MANUAL_RESERVATION_EXPIRED")
                await self._capacity(conn,signal_id=sid,now_s=now_s)
                vals=(sid,row["symbol"],row["planned_contracts"],row["native_stop_price"],
                      plan["leverage"],price_tick,observed,expires)
                await conn.execute(
                    "INSERT INTO public.t100_v40_manual_reservations "
                    "(signal_id,symbol,contracts,stop_price,leverage,price_tick,observed_at_s,expires_at) "
                    "VALUES($1,$2,$3,$4,$5,$6,$7,to_timestamp($8::double precision)) "
                    "ON CONFLICT(signal_id) DO NOTHING",*vals)
                current=await conn.fetchrow(
                    "SELECT signal_id,symbol,contracts,stop_price,leverage,price_tick,observed_at_s,"
                    "extract(epoch from expires_at)::bigint FROM public.t100_v40_manual_reservations "
                    "WHERE signal_id=$1",sid)
                _require(current is not None and tuple(current.values())==vals,
                         "MANUAL_RESERVATION_CONFLICT")
                await self._lock(conn,lease)
                return "RESERVED_ZERO_FILL"

    async def _insert_external_child(self, conn: Any, row: dict, fs: Any,
                                     index: int, purpose: str) -> None:
        bar,fee=_check_fill(fs)
        _require(await conn.fetchval(
            "SELECT 1 FROM public.t100_v40_native_stop_fills WHERE order_id=$1",fs.order_id) is None,
            "MANUAL_NATIVE_FILL_ALREADY_JOURNALED")
        _require(await conn.fetchval(
            "SELECT 1 FROM public.t100_v40_child_orders WHERE exchange_order_id=$1",fs.order_id) is None,
            "MANUAL_ORDER_ALREADY_JOURNALED")
        # v40m<venue order ID> is an INTERNAL ledger key, not an externalOid
        # sent to MEXC. The exact exchange order ID and staged fill digest
        # establish provenance. No synthetic order submission is performed.
        await conn.execute(
            "INSERT INTO public.t100_v40_child_orders "
            "(external_oid,logical_id,purpose,child_index,planned_contracts,state,"
            "exchange_order_id,filled_contracts,avg_price,fee_usdt,bar_open_ts) "
            "VALUES($1,$2,$3,$4,$5,'RECONCILED',$6,$5,$7,$8,$9)",
            "v40m"+fs.order_id,row["logical_id"],purpose,index,fs.deal_volume,
            fs.order_id,fs.average_price,fee,bar)

    async def adopt_reserved_entry(self, *, lease: LeaderLease,
                                   evidence: ManualPositionEvidence,
                                   now_s: int) -> str:
        """Project an already-filled, protected replacement into the normal ledger.

        ``now_s`` is the application clock (single source for reservation
        liveness; see ``reserve_zero_fill``).
        """
        _require(type(now_s) is int and now_s > 0, "MANUAL_RESERVATION_PLAN_INVALID")
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await self._lock(conn,lease)
                await self._staged(conn,evidence)
                row=await self._row(conn,evidence.signal_id)
                reservation=await conn.fetchrow(
                    "SELECT *,extract(epoch from expires_at)::bigint AS expiry_s "
                    "FROM public.t100_v40_manual_reservations WHERE signal_id=$1 FOR UPDATE",
                    evidence.signal_id)
                _require(reservation is not None,"MANUAL_RESERVATION_NOT_FOUND")
                if reservation["consumed_at"] is not None:
                    _require(reservation["consumed_digest"]==evidence.digest,
                             "MANUAL_RESERVATION_ALREADY_CONSUMED")
                    return "ALREADY_ADOPTED"
                _require(row["state"]=="CLOSED" and row["position_id"] is None
                         and row["review_reason"]=="V40_LOGICAL_ENTRY_NOT_FILLED"
                         and evidence.kind=="OPEN_POSITION_OBSERVED"
                         and evidence.symbol==row["symbol"]==reservation["symbol"]
                         and evidence.stop_price==row["native_stop_price"]==reservation["stop_price"]
                         and D(0)<evidence.entry_contracts<=reservation["contracts"]
                         and evidence.entry_contracts==evidence.hold_contracts
                         and evidence.exit_contracts==0
                         and reservation["observed_at_s"]*1000<=evidence.first_fill_ms
                         and evidence.last_fill_ms<reservation["expiry_s"]*1000,
                         "MANUAL_ADOPTION_PLAN_MISMATCH")
                _require(await conn.fetchval(
                    "SELECT expires_at>to_timestamp($2::double precision) "
                    "FROM public.t100_v40_manual_reservations "
                    "WHERE signal_id=$1",evidence.signal_id,now_s),
                    "MANUAL_RESERVATION_EXPIRED")
                await self._capacity(conn,signal_id=evidence.signal_id,now_s=now_s)
                _require(await conn.fetchval(
                    "SELECT 1 FROM public.t100_v40_logical_positions WHERE position_id=$1",
                    evidence.position_id) is None,"MANUAL_POSITION_ID_ALREADY_OWNED")
                children=await self._children(conn,row["logical_id"])
                _require(bool(children) and all(c["purpose"]=="ENTRY" and c["state"]=="RECONCILED"
                         and c["filled_contracts"]==0 and c["exchange_order_id"] for c in children),
                         "MANUAL_AUTOMATED_ZERO_FILL_UNPROVEN")
                _require(len(children)+len(evidence.fill_sets)<=64,"MANUAL_CHILD_LIMIT")
                for i,fs in enumerate(evidence.fill_sets,start=len(children)+1):
                    _require(fs.side=="OPEN_SHORT","MANUAL_ENTRY_SIDE_MISMATCH")
                    await self._insert_external_child(conn,row,fs,i,"ENTRY")
                # Use final fill time, rounded up to seconds, so completed-bar
                # processing cannot include a candle that began before the fill.
                await conn.execute(
                    "UPDATE public.t100_v40_logical_positions SET state='OPEN',review_reason=NULL,"
                    "position_id=$2,entry_price=$3,filled_contracts=$4,filled_at_ts=$5,"
                    "best_profit_pct=0,trail_armed=false,last_completed_open_ts=NULL,updated_at=now() "
                    "WHERE signal_id=$1",evidence.signal_id,evidence.position_id,
                    evidence.entry_average,evidence.entry_contracts,(evidence.last_fill_ms+999)//1000)
                await conn.execute(
                    "UPDATE public.t100_v40_manual_reservations SET consumed_at=now(),"
                    "consumed_digest=$2 WHERE signal_id=$1",evidence.signal_id,evidence.digest)
                await self._lock(conn,lease)
                return "ADOPTED_PROTECTED"

    async def reconcile_external_close(self, *, lease: LeaderLease,
                                       evidence: ManualPositionEvidence,
                                       verified_non_native_order_ids: frozenset[str]) -> str:
        """Journal externally verified closes without resetting trailing state.

        The caller must positively identify non-native orders using completed
        stop history and order provenance. A fill missing from the bot journal
        is not itself proof of a manual exit. Full close leaves final accounting
        to the existing accounting path; no slot is released by this method
        until the logical ledger has conserved all quantities.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await self._lock(conn,lease)
                await self._staged(conn,evidence)
                row=await self._row(conn,evidence.signal_id)
                _require(row["position_id"]==evidence.position_id and row["symbol"]==evidence.symbol
                         and row["filled_contracts"]==evidence.entry_contracts
                         and row["entry_price"]==evidence.entry_average
                         and row["native_stop_price"]==evidence.stop_price
                         and evidence.kind in ("PARTIAL_CLOSE_OBSERVED","FULL_CLOSE_OBSERVED"),
                         "MANUAL_CLOSE_POSITION_MISMATCH")
                children=await self._children(conn,row["logical_id"])
                _require(all(c["state"]=="RECONCILED" and c["filled_contracts"] is not None
                             for c in children),"MANUAL_PENDING_CHILD_UNRESOLVED")
                native=await conn.fetch(
                    "SELECT order_id,filled_contracts FROM public.t100_v40_native_stop_fills "
                    "WHERE logical_id=$1",row["logical_id"])
                known={c["exchange_order_id"]:(c["filled_contracts"],
                       "OPEN_SHORT" if c["purpose"]=="ENTRY" else "CLOSE_SHORT")
                       for c in children if c["filled_contracts"]>0}
                for n in native:
                    if n["filled_contracts"]>0:
                        _require(n["order_id"] not in known,"MANUAL_DUPLICATE_NATIVE_ORIGIN")
                        known[n["order_id"]]=(n["filled_contracts"],"CLOSE_SHORT")
                sets={fs.order_id:fs for fs in evidence.fill_sets}
                _require(all(oid in sets and (sets[oid].deal_volume,sets[oid].side)==data
                             for oid,data in known.items()),"MANUAL_KNOWN_FILL_MISMATCH")
                new=set(sets)-set(known)
                if not new:
                    return "ALREADY_RECONCILED"
                _require(row["state"]=="OPEN","MANUAL_CLOSE_STATE_UNSUPPORTED")
                _require(new==set(verified_non_native_order_ids)
                         and all(sets[oid].side=="CLOSE_SHORT" for oid in new),
                         "MANUAL_CLOSE_ORIGIN_UNPROVEN")
                index=1+sum(c["purpose"]=="EXIT" for c in children)
                for oid in sorted(new):
                    await self._insert_external_child(conn,row,sets[oid],index,"EXIT")
                    index+=1
                if evidence.hold_contracts==0:
                    await conn.execute(
                        "UPDATE public.t100_v40_logical_positions SET state='CLOSED',"
                        "review_reason=NULL,updated_at=now() WHERE signal_id=$1",evidence.signal_id)
                await self._lock(conn,lease)
                return "EXTERNAL_FULL_CLOSE_JOURNALED" if evidence.hold_contracts==0 else "EXTERNAL_PARTIAL_CLOSE_JOURNALED"
