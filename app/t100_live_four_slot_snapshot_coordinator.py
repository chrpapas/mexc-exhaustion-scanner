"""GET/SELECT-only, nonauthorizing 0–4 slot provenance reconciliation.

The ledger reader contract requires *one read-only REPEATABLE READ transaction*
per read_snapshot() call; this module does not implement or certify that DB
adapter. Exchange reads are non-atomic; bookending detects observed drift but
cannot establish atomicity, prevent ABA changes, or grant POST authorization.
No SQL writes, MEXC mutations, or live permits occur here.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from app.t100_live_consistency import (
    CRITICAL_POSITION_FIELDS, CRITICAL_STOP_FIELDS,
)
from app.t100_live_four_slot_stop_count_diagnostic import (
    classify_current_position_stop_mismatch,
)
from app.t100_live_durable_recovery import (
    DurableRecoveryHalted, DurableRecoveryReport,
    checkpoint_from_row, recover_nonflat,
)
from app.t100_live_shared_account_partition import (
    SharedPartitionHalted, partition_shared_account,
)

MAX_SLOTS = 4


@dataclass(frozen=True)
class LedgerSnapshot:
    checkpoints: list[dict[str, Any]]
    revisions: list[dict[str, Any]]
    intents: list[dict[str, Any]]
    stop_amendments: list[dict[str, Any]]
    # This is a reader assertion, NOT independent DB-role certification.
    readonly_repeatable_read: bool


@dataclass(frozen=True)
class FourSlotSnapshotResult:
    status: str
    occupied_slots: int = 0
    recovery: DurableRecoveryReport | None = None
    inventory: dict[str, Any] | None = None
    ledger_hash: str | None = None
    critical_inventory_hash: str | None = None
    mismatch_diagnostic: dict[str, Any] | None = None
    manual_positions_observed: int | None = None
    manual_positions_without_positive_sl_observed: int | None = None
    account_positions_observed: int | None = None
    legacy_retirement_archive_verified: bool = False
    entry_allowed: bool = False
    live_authorization: bool = False


class LedgerSnapshotReader(Protocol):
    async def read_snapshot(self) -> LedgerSnapshot: ...


class VenueReader(Protocol):
    async def open_positions(self) -> list[dict[str, Any]]: ...
    async def open_stop_orders(self) -> list[dict[str, Any]]: ...
    async def order_by_external_oid(
        self, symbol: str, external_oid: str
    ) -> dict[str, Any] | None: ...


class InventoryCompletenessReader(Protocol):
    async def inspect(self) -> dict[str, Any]: ...


def _encode(value: Any) -> Any:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("NONFINITE_DECIMAL")
        return str(value)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("NAIVE_DATETIME")
        return value.isoformat()
    raise TypeError("UNSUPPORTED_SNAPSHOT_FIELD")


def _hash_rows(collections: dict[str, Any]) -> str:
    """Hash ordered *sets* of rows; no user data is printed or logged."""
    data = {}
    for key, rows in collections.items():
        if not isinstance(rows, list) or any(type(r) is not dict for r in rows):
            raise ValueError("INVALID_SNAPSHOT_ROWS")
        rendered = [
            json.dumps(row, default=_encode, sort_keys=True,
                       allow_nan=False, separators=(",", ":"))
            for row in rows
        ]
        data[key] = sorted(rendered)
    raw = json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _ledger_digest(snap: LedgerSnapshot) -> str:
    if not isinstance(snap, LedgerSnapshot) or snap.readonly_repeatable_read is not True:
        raise ValueError("LEDGER_SNAPSHOT_CONTRACT_UNVERIFIED")
    return _hash_rows({
        "checkpoints": snap.checkpoints,
        "revisions": snap.revisions,
        "intents": snap.intents,
        "amendments": snap.stop_amendments,
    })


def _venue_digest(
    positions: list[dict[str, Any]], stops: list[dict[str, Any]],
) -> str:
    return _hash_rows({
        "positions": [
            {key: row[key] for key in CRITICAL_POSITION_FIELDS if key in row}
            for row in positions
        ],
        "stops": [
            {key: row[key] for key in CRITICAL_STOP_FIELDS if key in row}
            for row in stops
        ],
    })


def _valid_counts(report: Any, npositions: int, nstops: int) -> bool:
    if not isinstance(report, dict):
        return False
    if (
        report.get("account_wide_completeness_verified") is not True
        or report.get("critical_inventory_equal_across_witness_window") is not True
        or any(type(report.get(k)) is not int for k in (
            "before_positions", "after_positions",
            "before_current_tpsl", "after_current_tpsl",
        ))
        or report["before_positions"] != npositions
        or report["after_positions"] != npositions
        or report["before_current_tpsl"] != nstops
        or report["after_current_tpsl"] != nstops
    ):
        return False
    counts = report.get("open_order_counts")
    keys = ("sumCount", "limitOrderCount", "stopOrderCount",
            "planOrderCount", "trackOrderCount")
    if (
        not isinstance(counts, dict)
        or any(type(counts.get(k)) is not int or counts[k] < 0 for k in keys)
        or counts["stopOrderCount"] != nstops
        or counts["sumCount"] != sum(counts[k] for k in keys[1:])
        or any(counts[k] for k in ("limitOrderCount", "planOrderCount", "trackOrderCount"))
    ):
        return False
    return True


class FourSlotSnapshotCoordinator:
    def __init__(
        self, *,
        ledger: LedgerSnapshotReader,
        venue: VenueReader,
        completeness: InventoryCompletenessReader,
    ) -> None:
        self.ledger = ledger
        self.venue = venue
        self.completeness = completeness

    async def inspect(
        self, *, shared_manual_observation: bool = False,
    ) -> FourSlotSnapshotResult:
        """Observe without writing. Shared mode is NEVER order authorization."""
        if type(shared_manual_observation) is not bool:
            return FourSlotSnapshotResult("SHARED_MODE_INPUT_INVALID")
        try:
            first = await self.ledger.read_snapshot()
            first_hash = _ledger_digest(first)
        except Exception:
            return FourSlotSnapshotResult("LEDGER_READ_OR_CONTRACT_FAILED")

        # Record only a finite probe stage and an allowlisted reason. Never
        # preserve an exception string, URL, response body or account detail.
        inventory_stage="FIRST_POSITIONS"
        try:
            before_positions = await self.venue.open_positions()
            inventory_stage="FIRST_STOPS"
            before_stops = await self.venue.open_stop_orders()
            inventory_stage="FIRST_DIGEST"
            before_hash = _venue_digest(before_positions, before_stops)
            if len(before_positions) > MAX_SLOTS:
                return FourSlotSnapshotResult("ACCOUNT_EXCEEDS_FOUR_SLOTS")
            inventory_stage="COMPLETENESS"
            report = await self.completeness.inspect()
        except Exception as error:
            from app.t100_v40_guardian_get_failure_codes import (
                safe_inventory_exception_category,
            )
            return FourSlotSnapshotResult(
                "INVENTORY_READ_OR_FORMAT_FAILED",
                mismatch_diagnostic={
                    "stage": inventory_stage,
                    "category": safe_inventory_exception_category(error),
                },
            )

        # Fetch the exact order origins from durable checkpoint identities.
        # A non-flat account without a checkpoint cannot be adopted.
        try:
            checkpoints = [checkpoint_from_row(r) for r in first.checkpoints]
            orders = []
            for cp in checkpoints:
                found = await self.venue.order_by_external_oid(
                    cp.symbol, cp.external_oid,
                )
                if not isinstance(found, dict):
                    return FourSlotSnapshotResult("ORIGIN_ORDER_UNAVAILABLE")
                orders.append(found)
            second = await self.ledger.read_snapshot()
            second_hash = _ledger_digest(second)
            after_positions = await self.venue.open_positions()
            after_stops = await self.venue.open_stop_orders()
            after_hash = _venue_digest(after_positions, after_stops)
        except DurableRecoveryHalted:
            return FourSlotSnapshotResult("CHECKPOINT_IDENTITY_INVALID")
        except Exception:
            return FourSlotSnapshotResult("RECOVERY_BOOKEND_READ_FAILED")

        if first_hash != second_hash:
            return FourSlotSnapshotResult("LEDGER_CHANGED_DURING_OBSERVATION")
        if before_hash != after_hash:
            return FourSlotSnapshotResult("VENUE_CRITICAL_INVENTORY_CHANGED")
        if not _valid_counts(report, len(after_positions), len(after_stops)):
            # Retain bounded GET-only completeness evidence for independent
            # guardian diagnostics. No account identifiers are logged here.
            return FourSlotSnapshotResult(
                "INVENTORY_COMPLETENESS_UNVERIFIED", inventory=report,
            )
        if shared_manual_observation:
            # Full-account counts, critical hashes and read-only ledger
            # equality are already proven above. Partition by durable
            # checkpoint ID, NEVER by caller-supplied "manual" labels.
            # Historical/restart and post-submission gates must separately
            # accept this topology before any live order is even considered.
            try:
                partition = partition_shared_account(
                    checkpoints=checkpoints,
                    positions=after_positions, stops=after_stops,
                )
            except SharedPartitionHalted:
                return FourSlotSnapshotResult(
                    "SHARED_ACCOUNT_POSITION_PARTITION_UNVERIFIED",
                )
            if not checkpoints:
                if first.revisions or first.intents or first.stop_amendments:
                    return FourSlotSnapshotResult(
                        "SHARED_ACCOUNT_T100_LEDGER_HISTORY_UNVERIFIED",
                    )
                return FourSlotSnapshotResult(
                    status="SHARED_ACCOUNT_MANUAL_ONLY_NONAUTHORIZING",
                    manual_positions_observed=partition.manual_positions,
                    manual_positions_without_positive_sl_observed=(
                        partition.manual_positions_without_positive_native_sl
                    ),
                    account_positions_observed=partition.account_positions,
                    inventory=report,
                    ledger_hash=first_hash,
                    critical_inventory_hash=after_hash,
                )
            try:
                recovery = recover_nonflat(
                    checkpoint_rows=first.checkpoints,
                    revision_rows=first.revisions,
                    intent_rows=first.intents,
                    stop_amendment_rows=first.stop_amendments,
                    orders=orders,
                    positions=partition.managed_positions,
                    stops=partition.managed_stops,
                    positions_complete=True, stops_complete=True,
                )
            except (DurableRecoveryHalted, TypeError, ValueError):
                return FourSlotSnapshotResult(
                    "SHARED_ACCOUNT_T100_DURABLE_PROVENANCE_UNVERIFIED",
                )
            return FourSlotSnapshotResult(
                status="SHARED_ACCOUNT_MANAGED_PROVENANCE_MATCHED_NONAUTHORIZING",
                occupied_slots=len(checkpoints),
                manual_positions_observed=partition.manual_positions,
                manual_positions_without_positive_sl_observed=(
                    partition.manual_positions_without_positive_native_sl
                ),
                account_positions_observed=partition.account_positions,
                recovery=recovery,
                inventory=report,
                ledger_hash=first_hash,
                critical_inventory_hash=after_hash,
            )
        if len(after_positions) != len(after_stops):
            # Never reinterpret multiple TP/SL records as adequate protection.
            # Provide only aggregate topology from the SAME already verified
            # stable GET window. Do not print account IDs or trade amounts.
            return FourSlotSnapshotResult(
                "POSITION_STOP_COUNT_MISMATCH",
                mismatch_diagnostic=classify_current_position_stop_mismatch(
                    after_positions, after_stops,
                ),
            )

        n = len(after_positions)
        if n != len(checkpoints):
            return FourSlotSnapshotResult("UNOWNED_OR_MISSING_CHECKPOINTS")
        if n == 0:
            # A reviewed NONTRADE abort is not a CLOSED position. Its one
            # historical REVIEW intent and RELEASED slot are acceptable for
            # a flat wallet ONLY with an independent exact SQL no-claim,
            # no-position, no-other-intent certificate. The two signed
            # account bookends and identical ledger digest were already
            # proven above. No fabricated fill/accounting is created.
            if (
                not first.checkpoints
                and not first.revisions
                and not first.stop_amendments
                and len(first.intents)==1
                and type(first.intents[0]) is dict
                and first.intents[0].get("state")=="REVIEW"
                and first.intents[0].get("symbol")=="TAG_USDT"
                and first.intents[0].get("exchange_order_id") in (None,"")
            ):
                try:
                    auditor=getattr(
                        self.ledger,
                        "audit_verified_tag756_no_dispatch_abort",None,
                    )
                    proof=await auditor() if callable(auditor) else None
                    if (
                        proof is not None
                        and proof.status==
                            "V40_TAG756_SINGLE_REVIEWED_ABORT_NO_DISPATCH_CERTIFIED_READONLY"
                        and proof.verified is True
                        and proof.live_authorization is False
                        and proof.entry_allowed is False
                        and proof.mexc_posts==proof.database_writes==0
                    ):
                        return FourSlotSnapshotResult(
                            "FLAT_OBSERVED_NONAUTHORIZING",
                            inventory=report,ledger_hash=first_hash,
                            critical_inventory_hash=after_hash,
                        )
                except Exception:
                    pass
                return FourSlotSnapshotResult(
                    "FLAT_REVIEWED_ABORT_NOT_CERTIFIED_NO_AUTHORIZATION"
                )
            # The next genuine signal may stage exactly one new entry beside
            # independently verified historical nontrade/retirement rows.
            # External fencing and the exact historical proofs are still
            # mandatory; this observation never authorizes another entry.
            if (
                not first.checkpoints and not first.revisions
                and not first.stop_amendments
                and len(first.intents) in (2,3)
            ):
                from app.t100_v40_tag756_no_dispatch_abort import EXACT_OID
                from app.t100_v40_eul789_forensic_readonly import (
                    OID as RETIRED_OID,SYMBOL as RETIRED_SYMBOL,
                )
                prior=[i for i in first.intents if (
                    type(i) is dict
                    and i.get("symbol")=="TAG_USDT"
                    and i.get("external_oid")==EXACT_OID
                    and i.get("state")=="REVIEW"
                    and i.get("exchange_order_id") in (None,"")
                )]
                retired=[i for i in first.intents if (
                    type(i) is dict
                    and i.get("symbol")==RETIRED_SYMBOL
                    and i.get("external_oid")==RETIRED_OID
                    and i.get("state") in ("CLOSED","REVIEW")
                    and i.get("exchange_order_id") in (None,"")
                )]
                pending=[i for i in first.intents if (
                    type(i) is dict
                    and i.get("state")=="SUBMITTING"
                    and i.get("exchange_order_id") in (None,"")
                    and type(i.get("symbol")) is str
                    and type(i.get("external_oid")) is str
                    and len(i["external_oid"])>=8
                    and i.get("external_oid") not in (EXACT_OID,RETIRED_OID)
                )]
                if (
                    len(pending)==1 and len(prior)<=1 and len(retired)<=1
                    and len(first.intents)==1+len(prior)+len(retired)
                ):
                    if prior:
                        auditor=getattr(
                            self.ledger,"audit_tag756_retained_nontrade_history",
                            None,
                        )
                        try:
                            proof=await auditor() if callable(auditor) else None
                        except Exception:
                            proof=None
                        if not (
                            proof is not None
                            and proof.status==
                                "V40_TAG756_RETAINED_NO_DISPATCH_NONTRADE_CERTIFIED_READONLY"
                            and proof.verified is True
                            and proof.entry_allowed is False
                            and proof.live_authorization is False
                            and proof.mexc_posts==proof.database_writes==0
                        ):
                            return FourSlotSnapshotResult(
                                "FLAT_TAG756_RETAINED_NONTRADE_WITH_STAGED_UNVERIFIED"
                            )
                    if retired:
                        auditor=getattr(
                            self.ledger,"audit_eul789_retirement_consistency",None,
                        )
                        try:
                            proof=await auditor() if callable(auditor) else None
                            from app.t100_v40_legacy_retirement import (
                                retirement_proof_verified,
                            )
                            verified=retirement_proof_verified(proof)
                        except Exception:
                            verified=False
                        if not verified:
                            return FourSlotSnapshotResult(
                                "FLAT_RETIRED_HISTORY_WITH_STAGED_UNVERIFIED"
                            )
                    return FourSlotSnapshotResult(
                        "FLAT_STAGED_PENDING_ACCOUNT_BOOKENDED_NONAUTHORIZING",
                        occupied_slots=0,inventory=report,
                        ledger_hash=first_hash,
                        critical_inventory_hash=after_hash,
                        legacy_retirement_archive_verified=bool(retired),
                    )
            # A single freshly staged intent is NOT a closed trade, and
            # must never be put through the historical CLOSE archive gate.
            # This is strictly a read-only, double-GET FLAT observation:
            # external fencing/lease/claim provenance is checked separately
            # by the independent guardian. No entry permission here.
            if (
                not first.checkpoints
                and not first.revisions
                and not first.stop_amendments
                and len(first.intents)==1
                and type(first.intents[0]) is dict
                and first.intents[0].get("state")=="SUBMITTING"
                and first.intents[0].get("exchange_order_id") in (None,"")
                and type(first.intents[0].get("symbol")) is str
                and type(first.intents[0].get("external_oid")) is str
                and len(first.intents[0]["external_oid"])>=8
            ):
                return FourSlotSnapshotResult(
                    "FLAT_STAGED_PENDING_ACCOUNT_BOOKENDED_NONAUTHORIZING",
                    occupied_slots=0,
                    inventory=report,ledger_hash=first_hash,
                    critical_inventory_hash=after_hash,
                )
            # Closed histories remain immutable forever. A flat wallet
            # with old trade history is allowed only after a second,
            # independently READ-ONLY, full archive/finality audit.
            archived=None
            if first.revisions or first.intents or first.stop_amendments:
                try:
                    from app.t100_v40_unreleased_closed_history_audit import (
                        V40ArchivedHistoryAudit,
                    )
                    audit_method=getattr(
                        self.ledger,"audit_archived_close_history",None,
                    )
                    if not callable(audit_method):
                        return FourSlotSnapshotResult(
                            "FLAT_HISTORY_REQUIRES_CLOSED_LEDGER_AUDIT"
                        )
                    retained_verified=False
                    archive_intents=first.intents
                    from app.t100_v40_tag756_no_dispatch_abort import EXACT_OID
                    prior_reviewed=[i for i in first.intents if (
                        type(i) is dict and i.get("state")=="REVIEW"
                        and i.get("symbol")=="TAG_USDT"
                        and i.get("external_oid")==EXACT_OID
                        and i.get("exchange_order_id") in (None,"")
                    )]
                    if prior_reviewed:
                        retained_auditor=getattr(
                            self.ledger,
                            "audit_tag756_retained_nontrade_history",None,
                        )
                        proof=(await retained_auditor()
                               if callable(retained_auditor) else None)
                        if not (
                            len(prior_reviewed)==1 and proof is not None
                            and proof.status==
                                "V40_TAG756_RETAINED_NO_DISPATCH_NONTRADE_CERTIFIED_READONLY"
                            and proof.verified is True
                            and proof.live_authorization is False
                            and proof.entry_allowed is False
                            and proof.mexc_posts==proof.database_writes==0
                        ):
                            return FourSlotSnapshotResult(
                                "FLAT_RETAINED_NONTRADE_ARCHIVE_UNVERIFIED"
                            )
                        retained_verified=True
                        archive_intents=[
                            i for i in first.intents
                            if i is not prior_reviewed[0]
                        ]
                    if retained_verified:
                        archived=await audit_method(
                            expected_intents=archive_intents,
                            retained_nontrade_verified=True,
                        )
                    else:
                        archived=await audit_method(
                            expected_intents=archive_intents,
                        )
                except Exception:
                    return FourSlotSnapshotResult(
                        "FLAT_HISTORY_ARCHIVED_AUDIT_UNAVAILABLE"
                    )
                retired_total=(
                    archived.verified_retired_completed_trades
                    +archived.verified_retired_nontrades
                    if type(archived) is V40ArchivedHistoryAudit else -1
                )
                if not (
                    type(archived) is V40ArchivedHistoryAudit
                    and archived.status in (
                        "V40_ALL_ARCHIVED_NATIVE_CLOSES_ACCOUNTED_NONAUTHORIZING",
                        "V40_ALL_ARCHIVED_HISTORY_WITH_RETIREMENT_VERIFIED_NONAUTHORIZING",
                    )
                    and archived.every_archived_intent_resolved is True
                    and archived.every_retired_execution_verified is True
                    and archived.every_immutable_close_and_release_verified is True
                    and archived.journal_unresolved_absent is True
                    and archived.verified_closed_positions+retired_total
                        ==len(archive_intents)
                    and archived.legacy_retirement_archive_verified
                        is (retired_total>0)
                    and (
                        archived.retired_accounting_status
                            =="VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING"
                        if archived.verified_retired_completed_trades
                        else archived.retired_accounting_status is None
                    )
                    and archived.account_flat_signed_get_verified is False
                    and archived.new_entry_allowed is False
                    and archived.live_authorization is False
                    and archived.database_writes==archived.mexc_posts==0
                ):
                    return FourSlotSnapshotResult(
                        "FLAT_HISTORY_ARCHIVED_CLOSE_FINALITY_UNVERIFIED"
                    )
            return FourSlotSnapshotResult(
                status="FLAT_OBSERVED_NONAUTHORIZING",
                inventory=report, ledger_hash=first_hash,
                critical_inventory_hash=after_hash,
                legacy_retirement_archive_verified=(
                    archived is not None
                    and type(archived) is V40ArchivedHistoryAudit
                    and archived.legacy_retirement_archive_verified is True
                ),
            )
        # A proved TAG756 reviewed nontrade is neither an OPEN position
        # nor an unresolved live order. All other intents remain subject
        # to the exact durable/venue recovery validator.
        recovery_intents=first.intents
        from app.t100_v40_tag756_no_dispatch_abort import EXACT_OID
        prior_reviewed=[i for i in first.intents if (
            type(i) is dict and i.get("state")=="REVIEW"
            and i.get("symbol")=="TAG_USDT"
            and i.get("external_oid")==EXACT_OID
            and i.get("exchange_order_id") in (None,"")
        )]
        if prior_reviewed:
            auditor=getattr(
                self.ledger,"audit_tag756_retained_nontrade_history",None,
            )
            try:
                proof=await auditor() if callable(auditor) else None
            except Exception:
                proof=None
            if not (
                len(prior_reviewed)==1 and proof is not None
                and proof.status==
                    "V40_TAG756_RETAINED_NO_DISPATCH_NONTRADE_CERTIFIED_READONLY"
                and proof.verified is True and proof.entry_allowed is False
                and proof.live_authorization is False
                and proof.mexc_posts==proof.database_writes==0
            ):
                return FourSlotSnapshotResult(
                    "NONFLAT_RETAINED_NONTRADE_NOT_CERTIFIED"
                )
            recovery_intents=[
                i for i in first.intents if i is not prior_reviewed[0]
            ]
        # A retired completed trade is not current exposure, but its CLOSED
        # intent must still carry the independent immutable proof. A retired
        # nontrade is removed before durable open-position reconstruction.
        from app.t100_v40_eul789_forensic_readonly import (
            OID as RETIRED_OID, PROVEN_COMPLETED_TRADE, PROVEN_NONTRADE,
        )
        retired_origin=[i for i in recovery_intents if (
            type(i) is dict and i.get("external_oid")==RETIRED_OID
        )]
        if retired_origin:
            auditor=getattr(
                self.ledger,"audit_eul789_retirement_consistency",None,
            )
            try:
                proof=await auditor() if callable(auditor) else None
                from app.t100_v40_legacy_retirement import (
                    retirement_proof_verified,
                )
                verified=retirement_proof_verified(proof)
            except Exception:
                verified=False
            if len(retired_origin)!=1 or not verified:
                return FourSlotSnapshotResult(
                    "NONFLAT_LEGACY_RETIREMENT_NOT_CERTIFIED"
                )
            retired_intent=retired_origin[0]
            state=retired_intent.get("state")
            expected=(
                "CLOSED" if proof.get("classification")==PROVEN_COMPLETED_TRADE
                else "REVIEW" if proof.get("classification")==PROVEN_NONTRADE
                else "INVALID"
            )
            # Older proofs do not expose classification; their fixed current
            # intent predicates still bind CLOSED/REVIEW to the evidence.
            if proof.get("classification") is None:
                expected=state if state in ("CLOSED","REVIEW") else "INVALID"
            if state!=expected:
                return FourSlotSnapshotResult(
                    "NONFLAT_LEGACY_RETIREMENT_NOT_CERTIFIED"
                )
            if state=="REVIEW":
                recovery_intents=[
                    i for i in recovery_intents if i is not retired_intent
                ]
        try:
            recovery = recover_nonflat(
                checkpoint_rows=first.checkpoints,
                revision_rows=first.revisions,
                intent_rows=recovery_intents,
                stop_amendment_rows=first.stop_amendments,
                orders=orders,
                positions=after_positions,
                stops=after_stops,
                positions_complete=True,
                stops_complete=True,
            )
        except (DurableRecoveryHalted, TypeError, ValueError):
            return FourSlotSnapshotResult("DURABLE_EXCHANGE_PROVENANCE_MISMATCH")
        return FourSlotSnapshotResult(
            status="NONFLAT_PROVENANCE_MATCHED_NONAUTHORIZING",
            occupied_slots=n,
            recovery=recovery,
            inventory=report,
            ledger_hash=first_hash,
            critical_inventory_hash=after_hash,
        )
