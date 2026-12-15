"""Audited closed V40 history for genuinely flat account restart (SELECT only).

A flat exchange does NOT authorize resetting old order histories. To
recognize a previously traded but now truly flat account, every historical
CLOSED intent must match: immutable CLOSED position/checkpoint revisions,
complete final fill+funding accounting and an explicitly RELEASED V40 slot.
Any other journal row, unresolved native stop or missing closed provenance
halts. One repeatable-read SELECT-only transaction; no mutation, order
submission, live permit, or manual position adoption.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal as D
from typing import Any, Sequence

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE


class V40ArchivedHistoryHalted(RuntimeError):
    pass


ARCHIVE_COUNTS_SQL = """
SELECT
 (SELECT COUNT(*)::int FROM public.t100_live_order_intents) AS intents_total,
 (SELECT COUNT(*)::int FROM public.t100_live_order_intents
   WHERE state='CLOSED') AS intents_closed,
 (SELECT COUNT(*)::int FROM public.t100_live_position_checkpoints) AS checkpoints_total,
 (SELECT COUNT(*)::int FROM public.t100_live_position_checkpoints
   WHERE lifecycle_state='CLOSED') AS checkpoints_closed,
 (SELECT COUNT(*)::int FROM public.t100_live_v40_slot_reservations) AS reservations_total,
 (SELECT COUNT(*)::int FROM public.t100_live_v40_slot_reservations
   WHERE state='RELEASED') AS reservations_released,
 (SELECT COUNT(*)::int FROM public.t100_live_final_position_accounting) AS final_total,
 (SELECT COUNT(*)::int FROM public.t100_live_stop_amendments
   WHERE state<>'VERIFIED') AS unresolved_stops
"""

ARCHIVE_ROWS_SQL = """
SELECT
 i.external_oid AS intent_oid, i.symbol AS intent_symbol,
 i.exchange_order_id AS intent_entry_id, i.state AS intent_state,
 i.failure_reason AS intent_failure_reason,
 c.position_id AS position_id,c.external_oid AS checkpoint_oid,
 c.symbol AS checkpoint_symbol,c.exchange_order_id AS checkpoint_entry_id,
 c.stop_order_id AS checkpoint_stop_id,c.contracts AS checkpoint_contracts,
 c.lifecycle_state AS checkpoint_state,c.last_write_reason AS checkpoint_reason,
 c.checkpoint_version AS checkpoint_version,
 r.external_oid AS reservation_oid,r.symbol AS reservation_symbol,
 r.state AS reservation_state,
 a.position_id AS accounting_position_id,a.entry_order_id AS accounting_entry_id,
 a.close_order_id AS accounting_close_id,a.stop_order_id AS accounting_stop_id,
 a.opened_contracts AS accounting_opened,
 a.closed_contracts AS accounting_closed,
 a.realized_net_usdt AS accounting_net,
 (SELECT COUNT(*)::int FROM public.t100_live_position_checkpoint_revisions v
  WHERE v.position_id=c.position_id) AS revision_total,
 (SELECT v.checkpoint_version FROM public.t100_live_position_checkpoint_revisions v
  WHERE v.position_id=c.position_id
  ORDER BY v.checkpoint_version DESC LIMIT 1) AS last_revision_version,
 (SELECT v.write_reason FROM public.t100_live_position_checkpoint_revisions v
  WHERE v.position_id=c.position_id
  ORDER BY v.checkpoint_version DESC LIMIT 1) AS last_revision_reason,
 (SELECT v.write_reason FROM public.t100_live_position_checkpoint_revisions v
  WHERE v.position_id=c.position_id
  ORDER BY v.checkpoint_version DESC OFFSET 1 LIMIT 1) AS previous_revision_reason
FROM public.t100_live_order_intents i
LEFT JOIN public.t100_live_position_checkpoints c
  ON c.external_oid=i.external_oid
LEFT JOIN public.t100_live_v40_slot_reservations r
  ON r.external_oid=i.external_oid
LEFT JOIN public.t100_live_final_position_accounting a
  ON a.position_id=c.position_id
WHERE i.state='CLOSED'
ORDER BY i.external_oid
"""

RETIREMENT_TABLE_SQL = """
SELECT to_regclass('public.t100_v40_legacy_retirements') IS NOT NULL AS present
"""

# A retirement is a separate historical finality class, not a synthetic
# checkpoint/fill/final-accounting row. The full consistency proof verifies
# its immutable evidence and original archives; these current rows bind that
# proof to the same intent, RELEASED reservation and venue-only classification.
RETIREMENT_HISTORY_ROWS_SQL = """
SELECT
 r.retirement_id,r.signal_id AS retired_signal_id,r.external_oid AS retired_oid,
 r.symbol AS retired_symbol,r.classification AS retired_classification,
 r.evidence_sha256 AS retired_evidence_sha256,
 i.state AS retired_intent_state,
 i.exchange_order_id AS retired_intent_entry_id,
 i.failure_reason AS retired_failure_reason,
 s.state AS retired_reservation_state,
 t.entry_order_id AS retired_venue_entry_id,
 t.position_id AS retired_venue_position_id,
 t.opened_contracts AS retired_opened,
 t.closed_contracts AS retired_closed,
 t.close_order_ids AS retired_close_order_ids,
 t.accounting_status AS retired_accounting_status
FROM public.t100_v40_legacy_retirements r
LEFT JOIN public.t100_live_order_intents i
  ON i.signal_id=r.signal_id AND i.external_oid=r.external_oid
LEFT JOIN public.t100_live_v40_slot_reservations s
  ON s.signal_id=r.signal_id AND s.external_oid=r.external_oid
LEFT JOIN public.t100_v40_legacy_completed_trade_reconciliations t
  ON t.retirement_id=r.retirement_id
ORDER BY r.external_oid
"""


@dataclass(frozen=True)
class V40ArchivedHistoryAudit:
    status: str
    # Normal strategy closes have immutable checkpoints/final accounting.
    verified_closed_positions: int = 0
    # Retired executions have independent immutable evidence, never fabricated
    # strategy accounting. Nontrades have no position/accounting to finalize.
    verified_retired_completed_trades: int = 0
    verified_retired_nontrades: int = 0
    every_archived_intent_resolved: bool = False
    every_retired_execution_verified: bool = False
    legacy_retirement_archive_verified: bool = False
    retired_accounting_status: str | None = None
    # Compatibility for the original normal-close-only caller. It remains
    # true only when every CLOSED intent has ordinary final accounting.
    every_archived_intent_accounted: bool = False
    every_immutable_close_and_release_verified: bool = False
    journal_unresolved_absent: bool = False
    account_flat_signed_get_verified: bool = False
    new_entry_allowed: bool = False
    live_authorization: bool = False
    database_writes: int = 0
    mexc_posts: int = 0


def _decimal_positive(value: Any) -> bool:
    if type(value) is not D or not value.is_finite() or value<=0:
        return False
    return True


def verify_closed_archive_rows(
    *, expected_intents: Sequence[dict[str,Any]],
    counts: dict[str,Any], rows: Sequence[dict[str,Any]],
    retained_nontrade_verified:bool=False,
    retired_rows:Sequence[dict[str,Any]]=(),
    retirement_proof:dict[str,Any]|None=None,
) -> V40ArchivedHistoryAudit:
    halt=lambda x:V40ArchivedHistoryAudit(x)
    keys=("intents_total","intents_closed","checkpoints_total",
          "checkpoints_closed","reservations_total","reservations_released",
          "final_total","unresolved_stops")
    if (
        type(expected_intents) not in (list,tuple)
        or type(counts) is not dict
        or type(rows) not in (list,tuple)
        or type(retired_rows) not in (list,tuple)
        or any(type(x) is not dict for x in expected_intents)
        or any(type(x) is not dict for x in rows)
        or any(type(x) is not dict for x in retired_rows)
        or (retirement_proof is not None and type(retirement_proof) is not dict)
        or set(counts)!=set(keys)
        or any(type(counts[k]) is not int or counts[k]<0 for k in keys)
    ):
        return halt("V40_ARCHIVED_HISTORY_SOURCE_INVALID")
    if type(retained_nontrade_verified) is not bool:
        return halt("V40_ARCHIVED_NONTRADE_PROOF_TYPE_INVALID")

    from app.t100_v40_eul789_forensic_readonly import (
        OID as RETIRED_OID, PROVEN_COMPLETED_TRADE, PROVEN_NONTRADE,
        SIGNAL_ID as RETIRED_SIGNAL_ID,
    )
    from app.t100_v40_legacy_retirement import retirement_proof_verified

    retired={}
    if retired_rows and not retirement_proof_verified(retirement_proof):
        return halt("V40_ARCHIVED_RETIREMENT_PROOF_UNVERIFIED")
    if not retired_rows and retirement_proof is not None:
        return halt("V40_ARCHIVED_RETIREMENT_PROOF_UNEXPECTED")
    # The current proof is deliberately pinned to one exact EUL789 origin.
    # Extra retirement rows are never generalized into a blanket exception.
    if retired_rows and (
        len(retired_rows)!=1 or retirement_proof.get("retirements")!=1
    ):
        return halt("V40_ARCHIVED_RETIREMENT_SET_INVALID")
    venue_fields=(
        "retired_venue_entry_id","retired_venue_position_id",
        "retired_opened","retired_closed","retired_close_order_ids",
        "retired_accounting_status",
    )
    for item in retired_rows:
        oid=item.get("retired_oid")
        classification=item.get("retired_classification")
        evidence_hash=item.get("retired_evidence_sha256")
        if (
            type(oid) is not str or oid!=RETIRED_OID or oid in retired
            or item.get("retired_signal_id")!=RETIRED_SIGNAL_ID
            or type(item.get("retirement_id")) is not str
            or not item["retirement_id"]
            or type(item.get("retired_symbol")) is not str
            or classification not in (PROVEN_COMPLETED_TRADE,PROVEN_NONTRADE)
            or retirement_proof.get("classification")!=classification
            or item.get("retired_reservation_state")!="RELEASED"
            or type(evidence_hash) is not str or len(evidence_hash)!=64
            or any(c not in "0123456789abcdef" for c in evidence_hash)
            or item.get("retired_intent_entry_id") is not None
        ):
            return halt("V40_ARCHIVED_RETIREMENT_IDENTITY_INVALID")
        expected_state=(
            "CLOSED" if classification==PROVEN_COMPLETED_TRADE else "REVIEW"
        )
        label=(
            "COMPLETED_TRADE" if classification==PROVEN_COMPLETED_TRADE
            else "NONTRADE"
        )
        if (
            item.get("retired_intent_state")!=expected_state
            or item.get("retired_failure_reason")
            !=f"V40_LEGACY_RETIRED_{label}_{evidence_hash[:16].upper()}"
        ):
            return halt("V40_ARCHIVED_RETIREMENT_STATE_INVALID")
        if classification==PROVEN_COMPLETED_TRADE:
            close_ids=item.get("retired_close_order_ids")
            if (
                item.get("retired_accounting_status")
                !="VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING"
                or type(item.get("retired_venue_entry_id")) is not str
                or not item["retired_venue_entry_id"].isdigit()
                or int(item["retired_venue_entry_id"])<=0
                or type(item.get("retired_venue_position_id")) is not str
                or not item["retired_venue_position_id"].isdigit()
                or int(item["retired_venue_position_id"])<=0
                or not _decimal_positive(item.get("retired_opened"))
                or item.get("retired_closed")!=item["retired_opened"]
                or type(close_ids) not in (list,tuple) or not close_ids
                or any(type(x) is not str or not x.isdigit() or int(x)<=0
                       for x in close_ids)
                or len(set(close_ids))!=len(close_ids)
            ):
                return halt("V40_ARCHIVED_RETIREMENT_VENUE_FINALITY_INVALID")
        elif any(item.get(field) is not None for field in venue_fields):
            return halt("V40_ARCHIVED_RETIREMENT_NONTRADE_EVIDENCE_INVALID")
        retired[oid]=item

    expected={}
    for item in expected_intents:
        oid=item.get("external_oid")
        if (
            type(oid) is not str or not oid or oid in expected
            or type(item.get("symbol")) is not str
            or not item["symbol"]
        ):
            return halt("V40_ARCHIVED_HISTORY_INTENT_IDENTITY_INVALID")
        retired_row=retired.get(oid)
        if retired_row is not None:
            if (
                item.get("symbol")!=retired_row["retired_symbol"]
                or item.get("state")!=retired_row["retired_intent_state"]
                or item.get("exchange_order_id") is not None
            ):
                return halt("V40_ARCHIVED_RETIREMENT_INTENT_MISMATCH")
        elif (
            item.get("state")!="CLOSED"
            or type(item.get("exchange_order_id")) is not str
            or not item["exchange_order_id"]
        ):
            return halt("V40_ARCHIVED_HISTORY_INTENT_IDENTITY_INVALID")
        expected[oid]=item
    if set(retired)-set(expected) or not expected:
        return halt("V40_ARCHIVED_RETIREMENT_INTENT_SET_MISMATCH")

    retired_completed={
        oid for oid,row in retired.items()
        if row["retired_classification"]==PROVEN_COMPLETED_TRADE
    }
    retired_nontrades=set(retired)-retired_completed
    normal=set(expected)-set(retired)
    closed_n=len(normal)+len(retired_completed)
    extra=(1 if retained_nontrade_verified else 0)+len(retired_nontrades)
    if (
        counts["intents_closed"]!=closed_n
        or len(rows)!=closed_n
        or counts["unresolved_stops"]!=0
        or any(counts[k]!=(closed_n+extra) for k in (
            "intents_total","reservations_total","reservations_released"
        ))
        or any(counts[k]!=len(normal) for k in (
            "checkpoints_total","checkpoints_closed","final_total"
        ))
    ):
        return halt("V40_ARCHIVED_HISTORY_ACCOUNTING_COUNT_MISMATCH")

    actual_ids=set()
    actual_positions=set()
    for row in rows:
        oid=row.get("intent_oid")
        pos=row.get("position_id")
        if type(oid) is not str or oid not in expected or oid in actual_ids:
            return halt("V40_ARCHIVED_HISTORY_INTENT_SET_MISMATCH")
        if oid in retired_completed:
            retired_row=retired[oid]
            if (
                row.get("intent_state")!="CLOSED"
                or row.get("intent_symbol")!=retired_row["retired_symbol"]
                or row.get("intent_entry_id") is not None
                or row.get("intent_failure_reason")
                !=retired_row["retired_failure_reason"]
                or pos is not None
                or row.get("revision_total")!=0
                or row.get("accounting_position_id") is not None
                or row.get("reservation_oid")!=oid
                or row.get("reservation_symbol")!=retired_row["retired_symbol"]
                or row.get("reservation_state")!="RELEASED"
            ):
                return halt("V40_ARCHIVED_RETIREMENT_CURRENT_ROW_INVALID")
            actual_ids.add(oid)
            continue
        if (
            oid in retired_nontrades
            or type(pos) is not str or not pos or pos in actual_positions
            or row.get("intent_state")!="CLOSED"
            or row.get("intent_symbol")!=expected[oid]["symbol"]
            or row.get("intent_entry_id")!=expected[oid]["exchange_order_id"]
            or row.get("checkpoint_oid")!=oid
            or row.get("checkpoint_symbol")!=expected[oid]["symbol"]
            or row.get("checkpoint_entry_id")!=expected[oid]["exchange_order_id"]
            or row.get("checkpoint_state")!="CLOSED"
            or row.get("checkpoint_reason")!="CLOSE_VERIFIED"
            or row.get("reservation_oid")!=oid
            or row.get("reservation_symbol")!=expected[oid]["symbol"]
            or row.get("reservation_state")!="RELEASED"
            or row.get("accounting_position_id")!=pos
            or row.get("accounting_entry_id")!=expected[oid]["exchange_order_id"]
            or row.get("accounting_stop_id")!=row.get("checkpoint_stop_id")
            or type(row.get("accounting_close_id")) is not str
            or not row["accounting_close_id"]
            or not _decimal_positive(row.get("checkpoint_contracts"))
            or row.get("accounting_opened")!=row["checkpoint_contracts"]
            or row.get("accounting_closed")!=row["checkpoint_contracts"]
            or type(row.get("accounting_net")) is not D
            or not row["accounting_net"].is_finite()
            or type(row.get("checkpoint_version")) is not int
            or row["checkpoint_version"]<3
            or row.get("revision_total")!=row["checkpoint_version"]
            or row.get("last_revision_version")!=row["checkpoint_version"]
            or row.get("last_revision_reason")!="CLOSE_VERIFIED"
            or row.get("previous_revision_reason")!="CLOSING_LATCHED"
        ):
            return halt("V40_ARCHIVED_HISTORY_CLOSE_IDENTITY_OR_REVISION_INVALID")
        actual_ids.add(oid)
        actual_positions.add(pos)
    if actual_ids!=normal|retired_completed:
        return halt("V40_ARCHIVED_HISTORY_INTENT_SET_MISMATCH")
    has_retirement=bool(retired)
    return V40ArchivedHistoryAudit(
        status=(
            "V40_ALL_ARCHIVED_HISTORY_WITH_RETIREMENT_VERIFIED_NONAUTHORIZING"
            if has_retirement else
            "V40_ALL_ARCHIVED_NATIVE_CLOSES_ACCOUNTED_NONAUTHORIZING"
        ),
        verified_closed_positions=len(normal),
        verified_retired_completed_trades=len(retired_completed),
        verified_retired_nontrades=len(retired_nontrades),
        every_archived_intent_resolved=True,
        every_retired_execution_verified=True,
        legacy_retirement_archive_verified=has_retirement,
        retired_accounting_status=(
            "VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING" if retired_completed else None
        ),
        every_archived_intent_accounted=not retired_completed,
        every_immutable_close_and_release_verified=True,
        journal_unresolved_absent=True,
    )
