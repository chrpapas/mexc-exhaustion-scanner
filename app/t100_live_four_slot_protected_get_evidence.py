"""Nonauthorizing GET-only bridge from four-slot staged attempts to fill/checkpoint preparation.

This module does not transport orders, persist ACKs, mutate native stops, access
credentials, grant execution permission, or certify an atomic MEXC snapshot.
Only an already independently staged SUBMITTING intent can be examined.
An unknown outcome NEVER permits order resubmission.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Protocol, Sequence

from app.t100_live_four_slot_dispatch_claim_reader import (
    DispatchClaimRecovery,
)
from app.t100_live_execution import EntryIntent
from app.t100_live_four_slot_attempt_journal import DurableAttemptStage
from app.t100_live_four_slot_snapshot_coordinator import (
    FourSlotSnapshotResult, _hash_rows, _venue_digest,
)
from app.t100_live_v40_protected_finalization import (
    PreparedProtectedBatch, ProtectedFinalizeHalted, prepare_protected_entries,
)


@dataclass(frozen=True)
class ProtectedGetPreparation:
    status: str
    prepared_batch: PreparedProtectedBatch | None = None
    orders_observed: int = 0
    deal_histories_observed: int = 0
    two_bookends_equal: bool = False
    dispatch_claims_verified: bool = False
    durable_ack_persisted: bool = False
    durable_checkpoint_persisted: bool = False
    exchange_atomicity_verified: bool = False
    entry_allowed: bool = False
    live_authorization: bool = False
    mexc_orders_sent: bool = False
    read_only: bool = True
    drift_components: tuple[str, ...] = ()


class ProtectedGetVenue(Protocol):
    async def open_positions(self) -> list[dict[str, Any]]: ...
    async def open_stop_orders(self) -> list[dict[str, Any]]: ...
    async def order_by_external_oid(
        self, symbol: str, external_oid: str,
    ) -> dict[str, Any] | None: ...
    async def order_deal_details(
        self, order_id: str,
    ) -> list[dict[str, Any]]: ...


class ProtectedGetCompleteness(Protocol):
    async def inspect(self) -> dict[str, Any]: ...


async def observe_and_prepare_staged_protection_get_only(
    *, stages: Sequence[DurableAttemptStage],
    intents: Sequence[EntryIntent],
    pre_attempt_witness: FourSlotSnapshotResult,
    venue: ProtectedGetVenue,
    completeness: ProtectedGetCompleteness,
) -> ProtectedGetPreparation:
    """Read full-account/order/deals twice and create only an offline bundle.

    Does not commit the bundle. Every invocation is nonauthorizing and
    read-only even when both snapshots match. A second complete GET set
    protects against observed drift, not exchange ABA or atomicity.
    """
    def block(code: str) -> ProtectedGetPreparation:
        return ProtectedGetPreparation(status=code)

    if (
        not isinstance(stages, (list, tuple))
        or not isinstance(intents, (list, tuple))
        or not 1 <= len(stages) == len(intents) <= 4
        or any(type(stage) is not DurableAttemptStage for stage in stages)
        or any(type(intent) is not EntryIntent for intent in intents)
        or len({stage.external_oid for stage in stages}) != len(stages)
        or len({intent.external_oid for intent in intents}) != len(intents)
        or any(
            stage.signal_id != intent.signal_id
            or stage.external_oid != intent.external_oid
            or stage.state != "SUBMITTING"
            or stage.post_attempted is not False
            or stage.reconciliation_required is not True
            or stage.entry_allowed is not False
            or stage.live_authorization is not False
            for stage, intent in zip(stages, intents)
        )
        or type(pre_attempt_witness) is not FourSlotSnapshotResult
        or pre_attempt_witness.entry_allowed is not False
        or pre_attempt_witness.live_authorization is not False
    ):
        return block("PROTECTED_GET_STAGED_IDENTITY_UNVERIFIED")

    snapshots: list[tuple[Any, Any, Any, Any, Any]] = []
    fingerprints: list[tuple[str, str, str]] = []
    try:
        for _ in range(2):
            positions = await venue.open_positions()
            stops = await venue.open_stop_orders()
            if type(positions) is not list or type(stops) is not list:
                return block("PROTECTED_GET_ACCOUNT_ROWS_UNVERIFIED")
            orders = []
            deals = {}
            for intent in intents:
                order = await venue.order_by_external_oid(
                    intent.symbol, intent.external_oid,
                )
                if type(order) is not dict:
                    return block("PROTECTED_GET_ORDER_UNKNOWN_NO_RETRY")
                if (
                    order.get("externalOid") != intent.external_oid
                    or order.get("symbol") != intent.symbol
                    or type(order.get("orderId")) not in (str, int)
                    or isinstance(order["orderId"], bool)
                    or not str(order["orderId"]).isdigit()
                    or int(str(order["orderId"])) <= 0
                ):
                    return block("PROTECTED_GET_ORIGIN_ORDER_MISMATCH")
                order_id = str(order["orderId"])
                if order_id in deals:
                    return block("PROTECTED_GET_DUPLICATE_ORDER_ID")
                rows = await venue.order_deal_details(order_id)
                if type(rows) is not list or not rows or any(
                    type(row) is not dict for row in rows
                ):
                    return block("PROTECTED_GET_DEALS_UNKNOWN_NO_RETRY")
                deals[order_id] = rows
                orders.append(order)
            inventory = await completeness.inspect()
            if type(inventory) is not dict:
                return block("PROTECTED_GET_ACCOUNT_COMPLETENESS_UNVERIFIED")
            # Copy snapshots to avoid a mutable client silently changing the
            # first bookend during the second set of reads.
            copies = deepcopy((positions, stops, orders, inventory, deals))
            cp, cs, co, ci, cd = copies
            # Full report contains changing noncritical mark-to-market
            # diagnostics. Independently validate BOTH completeness reports
            # and prepared batches below. Keep exact critical inventory,
            # all order payload fields, and all deal rows in the equality gate.
            fingerprint = (
                _venue_digest(cp, cs),
                _hash_rows({"orders": co}),
                _hash_rows({"deals": [
                    {"orderId": oid, "digest": _hash_rows({"rows":rows})}
                    for oid, rows in sorted(cd.items())
                ]}),
            )
            snapshots.append(copies)
            fingerprints.append(fingerprint)
    except Exception:
        return block("PROTECTED_GET_READ_OR_FINGERPRINT_FAILED_NO_RETRY")

    if fingerprints[0] != fingerprints[1]:
        return ProtectedGetPreparation(
            status="PROTECTED_GET_BOOKEND_OR_DEALS_DRIFT_NO_RETRY",
            drift_components=tuple(name for name,a,b in zip(
                ("CRITICAL_INVENTORY","EXACT_ORDERS","EXACT_DEALS"),
                fingerprints[0],fingerprints[1]) if a!=b),
        )
    batches=[]
    try:
        for positions, stops, orders, inventory, deals in snapshots:
            batches.append(prepare_protected_entries(
                stages=stages,
                intents=intents,
                pre_attempt_witness=pre_attempt_witness,
                orders=orders, positions=positions, stops=stops,
                inventory=inventory, deals_by_order_id=deals,
            ))
    except ProtectedFinalizeHalted:
        return block("PROTECTED_GET_FILL_OR_NATIVE_STOP_UNVERIFIED_NO_RETRY")
    if batches[0]!=batches[1]:
        return ProtectedGetPreparation(
            status="PROTECTED_GET_BOOKEND_OR_DEALS_DRIFT_NO_RETRY",
            drift_components=("PREPARED_RECORDS",),
        )
    batch=batches[-1]
    if (
        batch.status != "PROTECTED_BATCH_PREPARED_OFFLINE_ONLY"
        or batch.durable_ack_persisted is not False
        or batch.durable_checkpoint_persisted is not False
        or batch.live_authorization is not False
        or batch.mexc_orders_sent is not False
    ):
        return block("PROTECTED_GET_BUNDLE_UNEXPECTED")
    return ProtectedGetPreparation(
        status="PROTECTED_GET_BATCH_PREPARED_NONAUTHORIZING",
        prepared_batch=batch,
        orders_observed=len(orders),
        deal_histories_observed=len(deals),
        two_bookends_equal=True,
    )

class ProtectedClaimReader(Protocol):
    async def inspect(
        self, stages: Sequence[DurableAttemptStage],
    ) -> DispatchClaimRecovery: ...


async def observe_claimed_staged_protection_get_only(
    *, stages: Sequence[DurableAttemptStage],
    intents: Sequence[EntryIntent],
    pre_attempt_witness: FourSlotSnapshotResult,
    claim_reader: ProtectedClaimReader,
    venue: ProtectedGetVenue,
    completeness: ProtectedGetCompleteness,
) -> ProtectedGetPreparation:
    """Require a verified durable POST-possibility claim before venue GETs.

    Even a valid claim is NOT order permission or proof an order was sent.
    This procedure only prepares an offline checkpoint from independently
    bookended order/fill/stop observations. No DB writes or exchange POSTs.
    Missing/uncertain claims fail closed without touching the exchange.
    """
    try:
        claim = await claim_reader.inspect(stages)
    except Exception:
        return ProtectedGetPreparation(
            status="PROTECTED_GET_DISPATCH_CLAIM_READ_FAILED_NO_RETRY",
        )
    if (
        type(claim) is not DispatchClaimRecovery
        or claim.status != "DISPATCH_CLAIMS_PRESENT_RECONCILE_ONLY"
        or claim.all_claims_exact_and_durable is not True
        or claim.claimed_attempts != len(stages)
        or type(claim.claim_snapshot_sha256) is not str
        or len(claim.claim_snapshot_sha256) != 64
        or any(ch not in "0123456789abcdef" for ch in claim.claim_snapshot_sha256)
        or claim.reconciliation_required is not True
        or claim.resubmission_allowed is not False
        or claim.entry_allowed is not False
        or claim.live_authorization is not False
        or claim.mexc_orders_sent is not False
    ):
        return ProtectedGetPreparation(
            status="PROTECTED_GET_DISPATCH_CLAIM_NOT_VERIFIED_NO_RETRY",
        )
    prepared = await observe_and_prepare_staged_protection_get_only(
        stages=stages, intents=intents,
        pre_attempt_witness=pre_attempt_witness,
        venue=venue, completeness=completeness,
    )
    if (
        prepared.status != "PROTECTED_GET_BATCH_PREPARED_NONAUTHORIZING"
        or prepared.prepared_batch is None
    ):
        return prepared
    # A fresh restricted SQL SELECT *after* the venue GETs is needed:
    # apparently clean exchange bookends cannot certify a journal that
    # changed from SUBMITTING to UNKNOWN/ACK during observation. The SHA
    # captures fields that the aggregate claim counters would conceal.
    try:
        post_get_claim = await claim_reader.inspect(stages)
    except Exception:
        return ProtectedGetPreparation(
            status="PROTECTED_GET_DISPATCH_CLAIM_POSTGET_READ_FAILED_NO_RETRY",
        )
    if type(post_get_claim) is not DispatchClaimRecovery or post_get_claim != claim:
        return ProtectedGetPreparation(
            status="PROTECTED_GET_DISPATCH_CLAIM_CHANGED_DURING_GET_NO_RETRY",
        )
    return replace(prepared, dispatch_claims_verified=True)
