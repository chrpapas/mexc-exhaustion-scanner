"""One-time operator-approved EUL789 retirement and clean execution epoch.

``preview`` is strictly read-only: SELECT-only SQL plus the signed GET
forensics in ``t100_v40_eul789_forensic_readonly``. ``apply`` repeats the
forensic classification, then opens ONE write transaction that:

  * takes the account-wide legacy-retirement advisory lock;
  * re-reads and locks the exact reservation/intent, and re-reads the
    immutable dispatch claim;
  * refuses if the journal changed since the forensic snapshot, if an
    executor lease is still unexpired, or if an epoch/retirement already
    exists for another outcome;
  * archives the original reservation, intent, immutable claim, lease and
    active-scope terminal guardian incident rows (never deletes them);
  * moves the reservation to RELEASED and the intent to REVIEW (nontrade)
    or CLOSED (completed trade) with a fixed retirement failure reason;
  * records the completed-trade venue reconciliation when applicable; and
  * inserts exactly one CURRENT execution epoch whose activated_at is the
    explicit Stage2 replay boundary. The retirement's applied_at is the
    archival time; live_execution_activated_at remains NULL because neither
    timestamp is live-trading authorization or evidence of live activation.

The dispatch-claim trigger is never bypassed. No MEXC POST, order mutation,
latch reset, certification, strategy change or live-trading activation occurs
here. Original rows remain in their tables; the archive is additive evidence.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_v40_eul789_forensic_readonly import (
    OID,
    PROVEN_COMPLETED_TRADE,
    PROVEN_NONTRADE,
    SIGNAL_ID,
    STATUS_ALREADY_RETIRED,
    STATUS_PROVEN_COMPLETED,
    STATUS_PROVEN_NONTRADE,
    SYMBOL,
    _canonical,
    _digest,
    collect_eul789_forensic,
)
from app.t100_v40_guardian_recovery_010 import ACTIVE_REVIEWED_SCOPE

APPLY_FLAG = "T100_V40_LEGACY_RETIREMENT_APPLY_APPROVED"
CONFIRM_NONTRADE = "RETIRE EUL789 PROVEN_NONTRADE"
CONFIRM_COMPLETED = "RETIRE EUL789 PROVEN_COMPLETED_TRADE"
EPOCH_REASON = "V40_LEGACY_EUL789_RETIREMENT_EPOCH"
RETIREMENT_PREFIX = "LEGACY_RETIREMENT_EUL789_"
FAILURE_PREFIX = "V40_LEGACY_RETIRED_"
# Same account-wide journal lock as reservations, dispatch claims and TAG756
# recovery; a distinct retirement-only key would not exclude those writers.
ACCOUNT_LOCK = "SELECT pg_try_advisory_xact_lock(10040,31)"
# Same key as GuardianIncidentOutbox.acquire_singleton(). Acquire the session
# lock BEFORE BEGIN so the archival REPEATABLE READ snapshot is established
# only after the incident writer is excluded.
GUARDIAN_SINGLETON_LOCK = "SELECT pg_try_advisory_lock(110035,100225)"
GUARDIAN_SINGLETON_UNLOCK = "SELECT pg_advisory_unlock(110035,100225)"
MAX_ARCHIVE_ROWS = 512

STATUS_PREVIEW_ELIGIBLE = "V40_EUL789_RETIREMENT_PREVIEW_ELIGIBLE_READONLY"
STATUS_PREVIEW_INELIGIBLE = "V40_EUL789_RETIREMENT_PREVIEW_INELIGIBLE_READONLY"
STATUS_APPLY_NOT_APPROVED = "V40_EUL789_RETIREMENT_APPLY_NOT_APPROVED"
STATUS_APPLIED = "V40_EUL789_RETIREMENT_APPLIED_EPOCH_BOUNDARY_NONAUTHORIZING"
STATUS_ALREADY_APPLIED = "V40_EUL789_RETIREMENT_ALREADY_APPLIED_READBACK"
STATUS_APPLY_REFUSED = "V40_EUL789_RETIREMENT_APPLY_REFUSED"
STATUS_VERIFIED = "V40_EUL789_RETIREMENT_CONSISTENCY_VERIFIED_NONAUTHORIZING"
STATUS_VERIFY_FAILED = "V40_EUL789_RETIREMENT_CONSISTENCY_UNVERIFIED"

_ARCHIVE_TABLES = (
    "public.t100_live_v40_slot_reservations",
    "public.t100_live_order_intents",
    "public.t100_live_v40_dispatch_claims",
    "public.t100_live_position_checkpoints",
    "public.t100_live_position_checkpoint_revisions",
    "public.t100_live_order_fill_sets",
    "public.t100_live_order_fills",
    "public.t100_live_stop_amendments",
    "public.t100_live_final_position_accounting",
    "public.t100_live_executor_leases",
    "public.t100_guardian_incident_state",
    "public.t100_guardian_incident_outbox",
)

_LOCKED_SLOT_SQL = """
SELECT signal_id,symbol,external_oid,state,holder_id,fencing_token,
       modeled_notional_usdt,snapshot_observed_at
FROM public.t100_live_v40_slot_reservations
WHERE signal_id=$1 AND symbol=$2 AND external_oid=$3
FOR UPDATE
"""
_LOCKED_INTENT_SQL = """
SELECT id,signal_id,symbol,external_oid,state,exchange_order_id,
       failure_reason
FROM public.t100_live_order_intents
WHERE signal_id=$1 AND symbol=$2 AND external_oid=$3
FOR UPDATE
"""
_LOCKED_CLAIM_SQL = """
SELECT signal_id,external_oid,holder_id,fencing_token,state
FROM public.t100_live_v40_dispatch_claims
WHERE signal_id=$1 AND external_oid=$2
"""
_LOCKED_COUNTS_SQL = """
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
    WHERE i.signal_id=$2 AND i.external_oid=$1) AS fill_sets,
  (SELECT count(*)::int FROM public.t100_live_order_fills x
    JOIN public.t100_live_order_fill_sets f ON f.order_id=x.order_id
    JOIN public.t100_live_order_intents i
      ON i.exchange_order_id=f.order_id
    WHERE i.signal_id=$2 AND i.external_oid=$1) AS fills,
  (SELECT count(*)::int FROM public.t100_live_stop_amendments a
    WHERE EXISTS (
      SELECT 1 FROM public.t100_live_position_checkpoints c
      WHERE c.external_oid=$1 AND c.position_id=a.position_id
        AND c.symbol=$3)) AS stop_amendments,
  (SELECT count(*)::int FROM public.t100_live_final_position_accounting a
    WHERE EXISTS (
      SELECT 1 FROM public.t100_live_position_checkpoints c
      WHERE c.external_oid=$1 AND c.position_id=a.position_id
        AND c.symbol=$3)) AS final_accounting
"""
_LOCKED_LEASE_SQL = """
SELECT fencing_token,lease_expires_at<=clock_timestamp() AS expired
FROM public.t100_live_executor_leases
WHERE lease_name='t100-live-executor'
FOR UPDATE
"""
_CURRENT_EPOCH_SQL = """
SELECT epoch_id,status,activated_at FROM public.t100_v40_execution_epochs
WHERE status='CURRENT'
"""
_EXISTING_RETIREMENT_SQL = """
SELECT r.retirement_id,r.signal_id,r.external_oid,r.classification,
       r.evidence_sha256,r.applied_at,r.epoch_id,
       e.status AS epoch_status,e.activated_at,
       e.live_execution_activated_at
FROM public.t100_v40_legacy_retirements r
JOIN public.t100_v40_execution_epochs e ON e.epoch_id=r.epoch_id
WHERE r.signal_id=$1 AND r.external_oid=$2
"""
_ARCHIVE_INSERT_SQL = """
INSERT INTO public.t100_v40_legacy_retirement_archives
(retirement_id,source_table,source_pk,row_sha256,row_data)
VALUES($1,$2,$3,$4,$5::jsonb)
"""
_UPDATE_SLOT_SQL = """
UPDATE public.t100_live_v40_slot_reservations
SET state='RELEASED',updated_at=clock_timestamp()
WHERE signal_id=$1 AND symbol=$2 AND external_oid=$3
  AND state IN ('SUBMITTING','UNKNOWN')
RETURNING signal_id
"""
_UPDATE_INTENT_SQL = """
UPDATE public.t100_live_order_intents
SET state=$4,failure_reason=$5,updated_at=clock_timestamp()
WHERE id=$1 AND signal_id=$2 AND external_oid=$3
  AND state IN ('SUBMITTING','UNKNOWN','REVIEW')
  AND exchange_order_id IS NULL
RETURNING id
"""
_INSERT_EPOCH_SQL = """
INSERT INTO public.t100_v40_execution_epochs
(activated_at,live_execution_activated_at,status,reason)
VALUES(clock_timestamp(),NULL,'CURRENT',$1)
RETURNING epoch_id,activated_at,live_execution_activated_at
"""
_INSERT_RETIREMENT_SQL = """
INSERT INTO public.t100_v40_legacy_retirements
(retirement_id,signal_id,symbol,external_oid,classification,
 evidence_sha256,evidence,epoch_id)
VALUES($1,$2,$3,$4,$5,$6,$7::jsonb,$8)
RETURNING retirement_id,applied_at
"""
_INSERT_TRADE_SQL = """
INSERT INTO public.t100_v40_legacy_completed_trade_reconciliations
(retirement_id,signal_id,symbol,entry_order_id,position_id,
 opened_contracts,closed_contracts,close_order_ids,
 evidence_sha256,venue_evidence)
VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb)
RETURNING retirement_id
"""
_CONSISTENCY_SQL = """
SELECT r.retirement_id,r.signal_id,r.external_oid,r.classification,
       r.evidence_sha256,r.evidence,r.epoch_id,r.applied_at,
       e.status AS epoch_status,e.activated_at,e.reason AS epoch_reason,
       e.live_execution_activated_at,
       (e.activated_at<=clock_timestamp()) AS not_future,
       (e.activated_at<=r.applied_at) AS boundary_not_after_archive,
       s.state AS slot_state,i.state AS intent_state,
       i.failure_reason,c.state AS claim_state,
       c.external_oid AS claim_oid,
       (SELECT count(*)::int FROM public.t100_v40_legacy_retirement_archives a
         WHERE a.retirement_id=r.retirement_id) AS archive_count
FROM public.t100_v40_legacy_retirements r
JOIN public.t100_v40_execution_epochs e ON e.epoch_id=r.epoch_id
LEFT JOIN public.t100_live_v40_slot_reservations s
  ON s.signal_id=r.signal_id AND s.external_oid=r.external_oid
LEFT JOIN public.t100_live_order_intents i
  ON i.signal_id=r.signal_id AND i.external_oid=r.external_oid
LEFT JOIN public.t100_live_v40_dispatch_claims c
  ON c.signal_id=r.signal_id AND c.external_oid=r.external_oid
ORDER BY r.applied_at
"""
_ARCHIVE_HASH_SQL = """
SELECT source_table,source_pk,row_sha256,row_data
FROM public.t100_v40_legacy_retirement_archives
WHERE retirement_id=$1
ORDER BY source_table,source_pk
"""
_COMPLETED_RECONCILIATION_SQL = """
SELECT retirement_id,signal_id,symbol,entry_order_id,position_id,
       opened_contracts,closed_contracts,close_order_ids,
       evidence_sha256,venue_evidence,accounting_status
FROM public.t100_v40_legacy_completed_trade_reconciliations
WHERE retirement_id=$1
"""
_LIVE_CLAIM_SQL = """
SELECT * FROM public.t100_live_v40_dispatch_claims
WHERE signal_id=$1 AND external_oid=$2
"""
_LIVE_GUARDIAN_SQL = """
SELECT critical_latched,revision
FROM public.t100_guardian_incident_state
WHERE scope_sha256=$1
"""
_LIVE_GUARDIAN_OUTBOX_SQL = """
SELECT seq,scope_sha256,code,severity,created_at
FROM public.t100_guardian_incident_outbox
WHERE scope_sha256=$1
"""
_LIVE_GUARDIAN_OUTBOX_COUNT_SQL = """
SELECT count(*)::int FROM public.t100_guardian_incident_outbox
WHERE scope_sha256=$1
"""


class LegacyRetirementHalted(RuntimeError):
    """Fixed safe code; never contain SQL, credentials or venue payloads."""


def _confirmation(classification: str) -> str:
    if classification == PROVEN_NONTRADE:
        return CONFIRM_NONTRADE
    if classification == PROVEN_COMPLETED_TRADE:
        return CONFIRM_COMPLETED
    return ""


def _retirement_id(evidence_sha256: str) -> str:
    if (
        type(evidence_sha256) is not str
        or len(evidence_sha256) != 64
        or any(char not in "0123456789abcdef" for char in evidence_sha256)
    ):
        raise LegacyRetirementHalted("EUL789_RETIREMENT_EVIDENCE_HASH_INVALID")
    return RETIREMENT_PREFIX + evidence_sha256[:32].upper()


def _failure_reason(classification: str, evidence_sha256: str) -> str:
    label = (
        "NONTRADE" if classification == PROVEN_NONTRADE
        else "COMPLETED_TRADE" if classification == PROVEN_COMPLETED_TRADE
        else "INVALID"
    )
    return f"{FAILURE_PREFIX}{label}_{evidence_sha256[:16].upper()}"


def _preview_payload(forensic: Mapping[str, Any]) -> dict[str, Any]:
    classification = forensic.get("classification")
    sql = forensic.get("evidence", {}).get("sql", {})
    lease = sql.get("lease") or {}
    migration_ready = sql.get("retirement_table_present") is True
    lease_clear = lease.get("present") is not True or lease.get("expired") is True
    proven = (
        forensic.get("status") in (STATUS_PROVEN_NONTRADE, STATUS_PROVEN_COMPLETED)
        and classification in (PROVEN_NONTRADE, PROVEN_COMPLETED_TRADE)
        and forensic.get("read_only") is True
        and forensic.get("mexc_posts") == 0
        and forensic.get("database_writes") == 0
    )
    eligible = proven and migration_ready and lease_clear
    reason = forensic.get("reason")
    if proven and not migration_ready:
        reason = "EUL789_RETIREMENT_MIGRATION_052_REQUIRED"
    elif proven and not lease_clear:
        reason = "EUL789_RETIREMENT_EXECUTOR_LEASE_UNEXPIRED"
    return {
        "status": STATUS_PREVIEW_ELIGIBLE if eligible else STATUS_PREVIEW_INELIGIBLE,
        "classification": classification,
        "reason": reason,
        "signal_id": SIGNAL_ID,
        "symbol": SYMBOL,
        "evidence_sha256": forensic.get("evidence_sha256"),
        "eligible_for_apply": eligible,
        "required_confirmation": _confirmation(classification or ""),
        "apply_flag": APPLY_FLAG,
        "action": (
            "ARCHIVE_EXACT_LEGACY_ORIGIN_RELEASE_RESERVATION_ACTIVATE_EPOCH"
            if eligible else "DO_NOT_APPLY"
        ),
        "archives_planned": list(_ARCHIVE_TABLES),
        "guardian_latch_reset": False,
        "entry_allowed": False,
        "live_authorization": False,
        "mexc_posts": 0,
        "database_writes": 0,
    }


async def preview_eul789_retirement(*, pool: Any, reader: Any) -> dict[str, Any]:
    """Read-only preview: forensic evidence plus the exact apply contract."""
    forensic = await collect_eul789_forensic(pool=pool, reader=reader)
    result = dict(forensic)
    result["retirement_preview"] = _preview_payload(forensic)
    result["database_writes"] = 0
    result["mexc_posts"] = 0
    return result


def _locked_state_matches(
    forensic: Mapping[str, Any], slot: Mapping[str, Any],
    intent: Mapping[str, Any], claim: Mapping[str, Any],
    counts: Mapping[str, Any],
) -> bool:
    sql = forensic.get("evidence", {}).get("sql", {})
    if sql.get("status") != "OK":
        return False
    slot_evidence = sql.get("slot") or {}
    intent_evidence = sql.get("intent") or {}
    claim_evidence = sql.get("claim") or {}
    expected_counts = sql.get("counts") or {}
    slot_holder = slot.get("holder_id")
    claim_holder = claim.get("holder_id")
    return (
        slot_evidence.get("state") == slot.get("state")
        and slot_evidence.get("fencing_token") == slot.get("fencing_token")
        and slot_evidence.get("external_oid") == slot.get("external_oid")
        and (
            type(slot_holder) is str and slot_holder
            and sql.get("slot_holder_sha256")
            == hashlib.sha256(slot_holder.encode()).hexdigest()
        )
        and intent_evidence.get("state") == intent.get("state")
        and intent_evidence.get("exchange_order_id")
        == intent.get("exchange_order_id")
        and intent_evidence.get("failure_reason") == intent.get("failure_reason")
        and claim_evidence.get("state") == claim.get("state")
        and claim_evidence.get("external_oid") == claim.get("external_oid")
        and claim_evidence.get("fencing_token") == claim.get("fencing_token")
        and (
            type(claim_holder) is str and claim_holder
            and sql.get("claim_holder_sha256")
            == hashlib.sha256(claim_holder.encode()).hexdigest()
        )
        and all(
            expected_counts.get(key) == counts.get(key)
            for key in (
                "checkpoints", "revisions", "fill_sets", "fills",
                "stop_amendments", "final_accounting",
            )
        )
    )


def _source_pk(table: str, row: Mapping[str, Any]) -> str:
    field = {
        "public.t100_live_v40_slot_reservations": "signal_id",
        "public.t100_live_order_intents": "id",
        "public.t100_live_v40_dispatch_claims": "signal_id",
        "public.t100_live_position_checkpoints": "position_id",
        "public.t100_live_position_checkpoint_revisions": "revision_id",
        "public.t100_live_order_fill_sets": "order_id",
        "public.t100_live_order_fills": "trade_id",
        "public.t100_live_stop_amendments": "id",
        "public.t100_live_final_position_accounting": "position_id",
        "public.t100_live_executor_leases": "lease_name",
        "public.t100_guardian_incident_state": "scope_sha256",
        "public.t100_guardian_incident_outbox": "seq",
    }[table]
    value = row.get(field)
    if value is None or str(value) == "":
        raise LegacyRetirementHalted("EUL789_ARCHIVE_SOURCE_KEY_MISSING")
    return str(value)


async def _archive_rows(
    conn: Any, *, retirement_id: str, table: str,
    where_sql: str, args: tuple[Any, ...],
) -> int:
    rows = await conn.fetch(f"SELECT * FROM {table} WHERE {where_sql}", *args)
    if len(rows) > MAX_ARCHIVE_ROWS:
        raise LegacyRetirementHalted("EUL789_ARCHIVE_ROW_LIMIT")
    values = []
    for row in rows:
        record = dict(row)
        canonical = _canonical(record)
        values.append((
            retirement_id, table, _source_pk(table, record),
            _digest(canonical),
            json.dumps(canonical, sort_keys=True, separators=(",", ":")),
        ))
    if values:
        await conn.executemany(_ARCHIVE_INSERT_SQL, values)
    return len(values)


async def _readback(conn: Any) -> dict[str, Any] | None:
    row = await conn.fetchrow(_EXISTING_RETIREMENT_SQL, SIGNAL_ID, OID)
    if row is None:
        return None
    return {
        "retirement_id": row["retirement_id"],
        "classification": row["classification"],
        "evidence_sha256": row["evidence_sha256"],
        "epoch_id": row["epoch_id"],
        "epoch_status": row["epoch_status"],
        "epoch_activated_at": row["activated_at"].isoformat(),
        "archived_at": row["applied_at"].isoformat(),
        "live_execution_activated_at": (
            row["live_execution_activated_at"].isoformat()
            if row["live_execution_activated_at"] is not None else None
        ),
        "live_execution_authorized": False,
    }


def _apply_report(
    *, status: str, reason: str, forensic: Mapping[str, Any],
    readback: Mapping[str, Any] | None = None,
    archived: Mapping[str, int] | None = None,
    database_writes: int = 0,
    retirement_failure_predicate: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "reason": reason,
        "signal_id": SIGNAL_ID,
        "symbol": SYMBOL,
        "classification": forensic.get("classification"),
        "evidence_sha256": forensic.get("evidence_sha256"),
        "retirement": dict(readback) if readback is not None else None,
        "archived_rows": dict(archived or {}),
        "archived_rows_total": sum((archived or {}).values()),
        "guardian_latch_reset": False,
        "retirement_failure_predicate": retirement_failure_predicate,
        "entry_allowed": False,
        "live_authorization": False,
        "mexc_posts": 0,
        "database_writes": database_writes,
    }


@asynccontextmanager
async def _archival_write_transaction(conn: Any):
    """Exclude the incident writer before taking the archival snapshot."""
    if await conn.fetchval(GUARDIAN_SINGLETON_LOCK) is not True:
        raise LegacyRetirementHalted(
            "EUL789_RETIREMENT_GUARDIAN_LOCK_BUSY"
        )
    try:
        async with conn.transaction(isolation="repeatable_read"):
            yield
    finally:
        await conn.fetchval(GUARDIAN_SINGLETON_UNLOCK)


async def apply_eul789_retirement(
    *, pool: Any, reader: Any, apply_approved: bool, confirmation: str,
) -> dict[str, Any]:
    """Repeat forensics and apply exactly one archival/epoch transaction."""
    forensic = await collect_eul789_forensic(pool=pool, reader=reader)
    if forensic.get("status") == STATUS_ALREADY_RETIRED:
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                readback = await _readback(conn)
        consistency = await read_eul789_retirement_consistency(pool)
        if readback is not None and consistency.get("verified") is True:
            return _apply_report(
                status=STATUS_ALREADY_APPLIED,
                reason="APPLIED_RETIREMENT_READBACK",
                forensic=forensic, readback=readback, database_writes=0,
            )
        return _apply_report(
            status=STATUS_APPLY_REFUSED,
            reason="EXISTING_RETIREMENT_READBACK_OR_CONSISTENCY_INVALID",
            forensic=forensic, readback=readback, database_writes=0,
        )
    if apply_approved is not True or confirmation != _confirmation(
        forensic.get("classification") or ""
    ):
        return _apply_report(
            status=STATUS_APPLY_NOT_APPROVED,
            reason="TYPED_APPROVAL_OR_EXPLICIT_FLAG_REQUIRED",
            forensic=forensic, database_writes=0,
        )
    if (
        forensic.get("classification") not in (
            PROVEN_NONTRADE, PROVEN_COMPLETED_TRADE,
        )
        or forensic.get("status") not in (
            STATUS_PROVEN_NONTRADE, STATUS_PROVEN_COMPLETED,
        )
        or forensic.get("read_only") is not True
    ):
        return _apply_report(
            status=STATUS_APPLY_REFUSED,
            reason="TERMINAL_CLASSIFICATION_NOT_PROVEN",
            forensic=forensic, database_writes=0,
        )
    classification = forensic["classification"]
    evidence = forensic.get("evidence")
    evidence_sha256 = forensic.get("evidence_sha256")
    if (
        type(evidence) is not dict
        or _digest(evidence) != evidence_sha256
        or evidence.get("classification") != classification
    ):
        return _apply_report(
            status=STATUS_APPLY_REFUSED,
            reason="FORENSIC_EVIDENCE_HASH_INVALID",
            forensic=forensic, database_writes=0,
        )
    retirement_id = _retirement_id(evidence_sha256)
    failure_reason = _failure_reason(classification, evidence_sha256)
    intent_state = "REVIEW" if classification == PROVEN_NONTRADE else "CLOSED"
    archived: dict[str, int] = {}
    stage = "SQL_WRITE_TRANSACTION"
    try:
        async with pool.acquire() as conn:
            async with _archival_write_transaction(conn):
                await conn.execute("SET LOCAL lock_timeout='5s'")
                await conn.execute("SET LOCAL statement_timeout='30s'")
                if (
                    await conn.fetchval("SELECT current_user") != TARGET_ROLE
                    or await conn.fetchval("SELECT current_database()")
                    != EXPECTED_DATABASE
                ):
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_RESTRICTED_CONTEXT_INVALID"
                    )
                if await conn.fetchval(ACCOUNT_LOCK) is not True:
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_ACCOUNT_LOCK_BUSY"
                    )
                if await conn.fetchval(
                    "SELECT to_regclass('public.t100_v40_legacy_retirements')"
                    " IS NOT NULL"
                ) is not True:
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_MIGRATION_052_REQUIRED"
                    )
                existing = await _readback(conn)
                if existing is not None:
                    # A concurrent apply may have committed after our forensic
                    # snapshot. Do not claim idempotent success without a new
                    # independent full-consistency readback (the normal repeat
                    # path above already performs that verification).
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_EXISTING_ORIGIN_REVIEW_REQUIRED"
                    )
                current_epoch = await conn.fetchrow(_CURRENT_EPOCH_SQL)
                if current_epoch is not None:
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_CURRENT_EPOCH_ALREADY_EXISTS"
                    )
                slot = await conn.fetchrow(_LOCKED_SLOT_SQL, SIGNAL_ID, SYMBOL, OID)
                intent = await conn.fetchrow(
                    _LOCKED_INTENT_SQL, SIGNAL_ID, SYMBOL, OID,
                )
                claim = await conn.fetchrow(
                    _LOCKED_CLAIM_SQL, SIGNAL_ID, OID,
                )
                counts = await conn.fetchrow(
                    _LOCKED_COUNTS_SQL, OID, SIGNAL_ID, SYMBOL,
                )
                lease = await conn.fetchrow(_LOCKED_LEASE_SQL)
                if slot is None or intent is None or claim is None or counts is None:
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_EXACT_JOURNAL_MISSING"
                    )
                if not _locked_state_matches(
                    forensic, slot, intent, claim, counts,
                ):
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_JOURNAL_CHANGED_SINCE_FORENSIC"
                    )
                if lease is not None and lease["expired"] is not True:
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_EXECUTOR_LEASE_UNEXPIRED"
                    )
                # The forensic SQL transaction and the two signed venue passes
                # are intentionally separate from this write snapshot. Refuse
                # any guardian/lease cardinality drift instead of committing an
                # archive whose cardinality contradicts its own evidence.
                forensic_sql=forensic["evidence"]["sql"]
                forensic_guardian=forensic_sql["guardian"]
                forensic_lease=forensic_sql["lease"]
                guardian_now=await conn.fetchrow(
                    _LIVE_GUARDIAN_SQL,ACTIVE_REVIEWED_SCOPE,
                )
                outbox_now=await conn.fetchval(
                    _LIVE_GUARDIAN_OUTBOX_COUNT_SQL,ACTIVE_REVIEWED_SCOPE,
                )
                if (
                    (guardian_now is not None)
                        is not forensic_guardian["present"]
                    or outbox_now!=forensic_guardian["outbox_rows"]
                    or (lease is not None) is not forensic_lease["present"]
                ):
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_GUARDIAN_OR_LEASE_CHANGED_SINCE_FORENSIC"
                    )
                stage = "EPOCH_AND_RETIREMENT"
                # The parent retirement must exist before archive rows can
                # satisfy their foreign key. Everything remains in this one
                # transaction, so any later failure rolls all writes back.
                epoch = await conn.fetchrow(_INSERT_EPOCH_SQL, EPOCH_REASON)
                if (
                    epoch is None
                    or epoch["live_execution_activated_at"] is not None
                ):
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_EPOCH_INSERT_UNVERIFIED"
                    )
                retirement = await conn.fetchrow(
                    _INSERT_RETIREMENT_SQL, retirement_id, SIGNAL_ID, SYMBOL,
                    OID, classification, evidence_sha256,
                    json.dumps(_canonical(evidence), sort_keys=True,
                               separators=(",", ":")),
                    epoch["epoch_id"],
                )
                if retirement is None:
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_INSERT_UNVERIFIED"
                    )
                stage = "ARCHIVE"
                archived["public.t100_live_v40_slot_reservations"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_v40_slot_reservations",
                    where_sql="signal_id=$1 AND symbol=$2 AND external_oid=$3",
                    args=(SIGNAL_ID, SYMBOL, OID),
                )
                archived["public.t100_live_order_intents"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_order_intents",
                    where_sql="signal_id=$1 AND symbol=$2 AND external_oid=$3",
                    args=(SIGNAL_ID, SYMBOL, OID),
                )
                archived["public.t100_live_v40_dispatch_claims"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_v40_dispatch_claims",
                    where_sql="signal_id=$1 AND external_oid=$2",
                    args=(SIGNAL_ID, OID),
                )
                archived["public.t100_live_position_checkpoints"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_position_checkpoints",
                    where_sql="external_oid=$1", args=(OID,),
                )
                archived["public.t100_live_position_checkpoint_revisions"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_position_checkpoint_revisions",
                    where_sql=(
                        "position_id IN (SELECT position_id FROM "
                        "public.t100_live_position_checkpoints WHERE external_oid=$1)"
                    ), args=(OID,),
                )
                archived["public.t100_live_order_fill_sets"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_order_fill_sets",
                    where_sql=(
                        "order_id IN (SELECT exchange_order_id FROM "
                        "public.t100_live_order_intents WHERE signal_id=$1 "
                        "AND external_oid=$2 AND exchange_order_id IS NOT NULL)"
                    ), args=(SIGNAL_ID, OID),
                )
                archived["public.t100_live_order_fills"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_order_fills",
                    where_sql=(
                        "order_id IN (SELECT exchange_order_id FROM "
                        "public.t100_live_order_intents WHERE signal_id=$1 "
                        "AND external_oid=$2 AND exchange_order_id IS NOT NULL)"
                    ), args=(SIGNAL_ID, OID),
                )
                archived["public.t100_live_stop_amendments"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_stop_amendments",
                    where_sql=(
                        "position_id IN (SELECT position_id FROM "
                        "public.t100_live_position_checkpoints WHERE external_oid=$1)"
                    ), args=(OID,),
                )
                archived["public.t100_live_final_position_accounting"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_final_position_accounting",
                    where_sql=(
                        "position_id IN (SELECT position_id FROM "
                        "public.t100_live_position_checkpoints WHERE external_oid=$1)"
                    ), args=(OID,),
                )
                archived["public.t100_live_executor_leases"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_live_executor_leases",
                    where_sql="lease_name='t100-live-executor'", args=(),
                )
                archived["public.t100_guardian_incident_state"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_guardian_incident_state",
                    where_sql="scope_sha256=$1", args=(ACTIVE_REVIEWED_SCOPE,),
                )
                archived["public.t100_guardian_incident_outbox"] = await _archive_rows(
                    conn, retirement_id=retirement_id,
                    table="public.t100_guardian_incident_outbox",
                    where_sql="scope_sha256=$1", args=(ACTIVE_REVIEWED_SCOPE,),
                )
                stage = "STATE_TRANSITION"
                released = await conn.fetchval(
                    _UPDATE_SLOT_SQL, SIGNAL_ID, SYMBOL, OID,
                )
                if released != SIGNAL_ID:
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_RESERVATION_RELEASE_UNVERIFIED"
                    )
                updated = await conn.fetchval(
                    _UPDATE_INTENT_SQL, intent["id"], SIGNAL_ID, OID,
                    intent_state, failure_reason,
                )
                if updated != intent["id"]:
                    raise LegacyRetirementHalted(
                        "EUL789_RETIREMENT_INTENT_TRANSITION_UNVERIFIED"
                    )
                if classification == PROVEN_COMPLETED_TRADE:
                    details = forensic.get("evidence", {}).get("details", {})
                    entry_order_id = str(details.get("order_id") or "")
                    position_id = str(details.get("position_id") or "")
                    close_ids = details.get("close_order_ids")
                    if (
                        not entry_order_id.isdigit()
                        or not position_id.isdigit()
                        or type(close_ids) is not list or not close_ids
                    ):
                        raise LegacyRetirementHalted(
                            "EUL789_COMPLETED_TRADE_EVIDENCE_INCOMPLETE"
                        )
                    first_pass = forensic["evidence"]["passes"][0]
                    venue_evidence = {
                        "schema": "t100_v40_eul789_completed_trade_v1",
                        "order": first_pass.get("exact_order"),
                        "entry_deals": first_pass.get("deals"),
                        "close_orders": [
                            row for row in first_pass.get("order_history", [])
                            if str(row.get("orderId")) in {
                                str(item) for item in close_ids
                            }
                        ],
                        "close_deals": first_pass.get("close_deals"),
                        "closed_position": next(
                            (
                                row for row in first_pass.get("positions", [])
                                if str(row.get("positionId")) == position_id
                            ), None,
                        ),
                        "finished_stops": first_pass.get("finished_stops"),
                        "account_flat": first_pass.get("account_flat"),
                        "entry_allowed": False,
                        "live_authorization": False,
                    }
                    trade = await conn.fetchrow(
                        _INSERT_TRADE_SQL, retirement_id, SIGNAL_ID, SYMBOL,
                        entry_order_id, position_id,
                        details.get("opened_contracts"),
                        details.get("closed_contracts"), close_ids,
                        evidence_sha256,
                        json.dumps(_canonical(venue_evidence),
                                   sort_keys=True, separators=(",", ":")),
                    )
                    if trade is None:
                        raise LegacyRetirementHalted(
                            "EUL789_COMPLETED_TRADE_RECONCILIATION_UNVERIFIED"
                        )
                stage = "COMMIT"
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                readback = await _readback(conn)
        if readback is None:
            raise LegacyRetirementHalted(
                "EUL789_RETIREMENT_POST_COMMIT_READBACK_MISSING"
            )
        consistency=await read_eul789_retirement_consistency(pool)
        if consistency.get("verified") is not True:
            return _apply_report(
                status=STATUS_APPLY_REFUSED,
                reason="EUL789_RETIREMENT_POST_COMMIT_CONSISTENCY_UNVERIFIED",
                forensic=forensic,readback=readback,archived=archived,
                database_writes=None,
                retirement_failure_predicate=consistency.get("failure_predicate"),
            )
        return _apply_report(
            status=STATUS_APPLIED,
            reason="ARCHIVED_RELEASED_AND_EPOCH_BOUNDARY_ESTABLISHED",
            forensic=forensic, readback=readback, archived=archived,
            database_writes=(
                2 + 1 + 1 + sum(archived.values())
                + (1 if classification == PROVEN_COMPLETED_TRADE else 0)
            ),
        )
    except LegacyRetirementHalted as error:
        return _apply_report(
            status=STATUS_APPLY_REFUSED, reason=str(error),
            forensic=forensic,
            archived=archived if stage == "COMMIT" else {},
            database_writes=None if stage == "COMMIT" else 0,
        )
    except Exception:
        return _apply_report(
            status=STATUS_APPLY_REFUSED,
            reason="RETIREMENT_TRANSACTION_UNCERTAIN_" + stage,
            forensic=forensic,
            archived=archived if stage == "COMMIT" else {},
            database_writes=None if stage == "COMMIT" else 0,
        )


def _json_object(value: Any) -> dict[str, Any] | None:
    # asyncpg returns JSON/JSONB as text unless a pool installs a decoder.
    if type(value) is str:
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    return value if type(value) is dict else None


# Independent verification requires SELECT only across every table read by
# the consistency proof, including the original claim and incident archive.
_RETIREMENT_GUARDIAN_TABLES = (
    "t100_v40_execution_epochs",
    "t100_v40_legacy_retirements",
    "t100_v40_legacy_retirement_archives",
    "t100_v40_legacy_completed_trade_reconciliations",
    "t100_live_v40_slot_reservations",
    "t100_live_order_intents",
    "t100_live_v40_dispatch_claims",
    "t100_guardian_incident_state",
    "t100_guardian_incident_outbox",
)
_RETIREMENT_GUARDIAN_PRIV_SQL = """
SELECT has_table_privilege(current_user, 'public.' || name, 'SELECT')
           AS can_select,
       has_table_privilege(current_user, 'public.' || name,
           'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
           AS can_mutate
FROM unnest($1::text[]) AS name
"""


RETIREMENT_FAILURE_PREDICATES = frozenset({
    "GUARDIAN_ROLE_FLAG_TYPE",
    "RESTRICTED_ROLE_OR_DATABASE",
    "READ_ONLY_OR_ISOLATION",
    "RETIREMENT_TABLE_MISSING",
    "GUARDIAN_SELECT_ONLY_GRANTS",
    "RETIREMENT_CARDINALITY",
    "RETIREMENT_IDENTITY_OR_EPOCH",
    "CURRENT_RESERVATION_INTENT_OR_CLAIM_STATE",
    "EVIDENCE_HASH_OR_ORIGIN",
    "SQL_EVIDENCE_SHAPE",
    "SQL_EVIDENCE_COUNTERS",
    "GUARDIAN_OR_LEASE_EVIDENCE_SHAPE",
    "COMPLETED_TRADE_RECONCILIATION",
    "NONTRADE_RECONCILIATION_ABSENT",
    "ARCHIVE_COUNT_MATCHES_ORIGINAL_EVIDENCE",
    "ARCHIVE_ROW_HASH_OR_SOURCE_KEY",
    "REQUIRED_ORIGINAL_ROWS_ARCHIVED",
    "IMMUTABLE_DISPATCH_CLAIM_MATCHES_ARCHIVE",
    "GUARDIAN_STATE_ARCHIVE_CONTINUITY",
    "GUARDIAN_STATE_ARCHIVE_ABSENCE",
    "GUARDIAN_OUTBOX_ARCHIVE_CONTINUITY",
    "READ_EXCEPTION_ACQUIRE",
    "READ_EXCEPTION_IDENTITY",
    "READ_EXCEPTION_SCHEMA_OR_GRANTS",
    "READ_EXCEPTION_RETIREMENT",
    "READ_EXCEPTION_RECONCILIATION",
    "READ_EXCEPTION_ARCHIVES",
    "READ_EXCEPTION_CLAIM",
    "READ_EXCEPTION_GUARDIAN",
    "READ_EXCEPTION_OUTBOX",
})


def _consistency_failure(
    result: dict[str, Any], predicate: str,
) -> dict[str, Any]:
    """Return one bounded predicate code, never a SQL/venue exception."""
    if predicate not in RETIREMENT_FAILURE_PREDICATES:
        raise ValueError("V40_RETIREMENT_FAILURE_PREDICATE_NOT_ALLOWLISTED")
    result["failure_predicate"] = predicate
    return result


def retirement_proof_verified(proof: Any) -> bool:
    """Shared strict check for callers consuming the independent proof."""
    return (
        type(proof) is dict
        and proof.get("status") == STATUS_VERIFIED
        and proof.get("verified") is True
        and proof.get("failure_predicate") is None
        and proof.get("claim_and_guardian_archives_intact") is True
        and proof.get("epoch_current") is True
        and proof.get("live_execution_activated") is False
        and proof.get("entry_allowed") is False
        and proof.get("live_authorization") is False
        and proof.get("mexc_posts") == 0
        and proof.get("database_writes") == 0
    )


async def read_eul789_retirement_consistency(
    pool: Any, *, guardian_role: bool = False,
) -> dict[str, Any]:
    """Verify evidence hashes, source preservation and epoch separation.

    The optional independent guardian reader must have its exact dedicated
    role and SELECT-only privileges on all proof tables. This archive check
    does not certify final accounting, current inventory, guardian readiness
    or a live permit. Existing runtime callers retain their original role check.
    """
    result: dict[str, Any] = {
        "status": STATUS_VERIFY_FAILED,
        "verified": False,
        "retirements": 0,
        "epoch_current": False,
        "claim_and_guardian_archives_intact": False,
        "live_execution_activated": None,
        "classification": None,
        "accounting_status": None,
        "failure_predicate": "READ_EXCEPTION_ACQUIRE",
        "entry_allowed": False,
        "live_authorization": False,
        "mexc_posts": 0,
        "database_writes": 0,
    }
    if type(guardian_role) is not bool:
        return _consistency_failure(result, "GUARDIAN_ROLE_FLAG_TYPE")
    from app.t100_v40_guardian_ledger_reader import V40_GUARDIAN_READER_ROLE
    expected_role = V40_GUARDIAN_READER_ROLE if guardian_role else TARGET_ROLE
    stage = "ACQUIRE"
    try:
        async with pool.acquire() as conn:
            async with conn.transaction(
                isolation="repeatable_read", readonly=True,
            ):
                stage = "IDENTITY"
                if (
                    await conn.fetchval("SELECT current_user") != expected_role
                    or await conn.fetchval("SELECT current_database()")
                    != EXPECTED_DATABASE
                ):
                    return _consistency_failure(
                        result, "RESTRICTED_ROLE_OR_DATABASE",
                    )
                if (
                    await conn.fetchval(
                        "SELECT current_setting('transaction_read_only')"
                    ) != "on"
                    or await conn.fetchval(
                        "SELECT current_setting('transaction_isolation')"
                    ) != "repeatable read"
                ):
                    return _consistency_failure(
                        result, "READ_ONLY_OR_ISOLATION",
                    )
                stage = "SCHEMA_OR_GRANTS"
                if await conn.fetchval(
                    "SELECT to_regclass('public.t100_v40_legacy_retirements')"
                    " IS NOT NULL"
                ) is not True:
                    return _consistency_failure(
                        result, "RETIREMENT_TABLE_MISSING",
                    )
                if guardian_role:
                    grants = await conn.fetch(
                        _RETIREMENT_GUARDIAN_PRIV_SQL,
                        list(_RETIREMENT_GUARDIAN_TABLES),
                    )
                    if (
                        len(grants) != len(_RETIREMENT_GUARDIAN_TABLES)
                        or any(
                            row["can_select"] is not True
                            or row["can_mutate"] is not False
                            for row in grants
                        )
                    ):
                        return _consistency_failure(
                            result, "GUARDIAN_SELECT_ONLY_GRANTS",
                        )
                stage = "RETIREMENT"
                rows = await conn.fetch(_CONSISTENCY_SQL)
                result["retirements"] = len(rows)
                if len(rows) != 1:
                    return _consistency_failure(
                        result, "RETIREMENT_CARDINALITY",
                    )
                row = rows[0]
                result["epoch_current"] = row["epoch_status"] == "CURRENT"
                result["live_execution_activated"] = (
                    row["live_execution_activated_at"] is not None
                )
                classification = row["classification"]
                result["classification"] = classification
                expected_intent = (
                    "REVIEW" if classification == PROVEN_NONTRADE
                    else "CLOSED" if classification == PROVEN_COMPLETED_TRADE
                    else "INVALID"
                )
                if (
                    row["signal_id"] != SIGNAL_ID
                    or row["external_oid"] != OID
                    or row["retirement_id"]
                    != _retirement_id(row["evidence_sha256"])
                    or row["epoch_status"] != "CURRENT"
                    or row["epoch_reason"] != EPOCH_REASON
                    or row["not_future"] is not True
                    or row["boundary_not_after_archive"] is not True
                ):
                    return _consistency_failure(
                        result, "RETIREMENT_IDENTITY_OR_EPOCH",
                    )
                if (
                    row["slot_state"] != "RELEASED"
                    or row["intent_state"] != expected_intent
                    or row["failure_reason"]
                    != _failure_reason(classification, row["evidence_sha256"])
                    or row["claim_state"] != "POST_POSSIBLE_UNRESOLVED"
                    or row["claim_oid"] != OID
                ):
                    return _consistency_failure(
                        result, "CURRENT_RESERVATION_INTENT_OR_CLAIM_STATE",
                    )
                evidence = _json_object(row["evidence"])
                if (
                    evidence is None
                    or _digest(evidence) != row["evidence_sha256"]
                    or evidence.get("classification") != classification
                    or evidence.get("signal_id") != SIGNAL_ID
                    or evidence.get("external_oid_sha256")
                    != hashlib.sha256(OID.encode()).hexdigest()
                ):
                    return _consistency_failure(
                        result, "EVIDENCE_HASH_OR_ORIGIN",
                    )
                sql = evidence.get("sql")
                if type(sql) is not dict or sql.get("status") != "OK":
                    return _consistency_failure(result, "SQL_EVIDENCE_SHAPE")
                counts = sql.get("counts")
                guardian = sql.get("guardian")
                lease = sql.get("lease")
                if (
                    type(counts) is not dict
                    or type(guardian) is not dict
                    or type(lease) is not dict
                ):
                    return _consistency_failure(result, "SQL_EVIDENCE_SHAPE")
                count_keys = (
                    "checkpoints", "revisions", "fill_sets", "fills",
                    "stop_amendments", "final_accounting",
                )
                if any(
                    type(counts.get(key)) is not int or counts[key] < 0
                    for key in count_keys
                ):
                    return _consistency_failure(
                        result, "SQL_EVIDENCE_COUNTERS",
                    )
                guardian_present = guardian.get("present")
                outbox_rows = guardian.get("outbox_rows")
                if (
                    type(guardian_present) is not bool
                    or type(outbox_rows) is not int or outbox_rows < 0
                    or type(lease.get("present")) is not bool
                ):
                    return _consistency_failure(
                        result, "GUARDIAN_OR_LEASE_EVIDENCE_SHAPE",
                    )
                stage = "RECONCILIATION"
                reconciliation = await conn.fetchrow(
                    _COMPLETED_RECONCILIATION_SQL, row["retirement_id"],
                )
                result["accounting_status"] = (
                    reconciliation["accounting_status"]
                    if reconciliation is not None else None
                )
                if classification == PROVEN_COMPLETED_TRADE:
                    details = evidence.get("details")
                    venue = (
                        _json_object(reconciliation["venue_evidence"])
                        if reconciliation is not None else None
                    )
                    try:
                        quantities_equal = (
                            reconciliation is not None
                            and Decimal(str(reconciliation["opened_contracts"]))
                            == Decimal(str(details["opened_contracts"]))
                            and Decimal(str(reconciliation["closed_contracts"]))
                            == Decimal(str(details["closed_contracts"]))
                        )
                    except (InvalidOperation, KeyError, TypeError):
                        quantities_equal = False
                    if (
                        type(details) is not dict
                        or reconciliation is None
                        or reconciliation["signal_id"] != SIGNAL_ID
                        or reconciliation["symbol"] != SYMBOL
                        or reconciliation["entry_order_id"]
                        != details.get("order_id")
                        or reconciliation["position_id"]
                        != details.get("position_id")
                        or reconciliation["close_order_ids"]
                        != details.get("close_order_ids")
                        or reconciliation["evidence_sha256"]
                        != row["evidence_sha256"]
                        or reconciliation["accounting_status"]
                        != "VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING"
                        or not quantities_equal
                        or venue is None
                        or venue.get("account_flat") is not True
                        or venue.get("live_authorization") is not False
                        or venue.get("entry_allowed") is not False
                        or str((venue.get("order") or {}).get("orderId"))
                        != details.get("order_id")
                        or str((venue.get("closed_position") or {}).get("positionId"))
                        != details.get("position_id")
                    ):
                        return _consistency_failure(
                            result, "COMPLETED_TRADE_RECONCILIATION",
                        )
                elif reconciliation is not None:
                    return _consistency_failure(
                        result, "NONTRADE_RECONCILIATION_ABSENT",
                    )
                stage = "ARCHIVES"
                archives = await conn.fetch(
                    _ARCHIVE_HASH_SQL, row["retirement_id"],
                )
                if row["archive_count"] != len(archives):
                    return _consistency_failure(
                        result, "ARCHIVE_COUNT_MATCHES_ORIGINAL_EVIDENCE",
                    )
                archived: dict[tuple[str, str], dict[str, Any]] = {}
                for item in archives:
                    data = _json_object(item["row_data"])
                    table = item["source_table"]
                    if (
                        data is None or table not in _ARCHIVE_TABLES
                        or _digest(data) != item["row_sha256"]
                        or _source_pk(table, data) != item["source_pk"]
                    ):
                        return _consistency_failure(
                            result, "ARCHIVE_ROW_HASH_OR_SOURCE_KEY",
                        )
                    archived[(table, item["source_pk"])] = data
                table_counts={table:0 for table in _ARCHIVE_TABLES}
                for table,_ in archived:
                    table_counts[table]+=1
                expected_table_counts={
                    "public.t100_live_v40_slot_reservations":1,
                    "public.t100_live_order_intents":1,
                    "public.t100_live_v40_dispatch_claims":1,
                    "public.t100_live_position_checkpoints":counts["checkpoints"],
                    "public.t100_live_position_checkpoint_revisions":counts["revisions"],
                    "public.t100_live_order_fill_sets":counts["fill_sets"],
                    "public.t100_live_order_fills":counts["fills"],
                    "public.t100_live_stop_amendments":counts["stop_amendments"],
                    "public.t100_live_final_position_accounting":counts["final_accounting"],
                    "public.t100_live_executor_leases":int(lease["present"]),
                    "public.t100_guardian_incident_state":int(guardian_present),
                }
                archived_outbox_count=table_counts[
                    "public.t100_guardian_incident_outbox"
                ]
                if (
                    any(table_counts[table]!=expected
                        for table,expected in expected_table_counts.items())
                    or archived_outbox_count<outbox_rows
                    or len(archives)!=(
                        sum(expected_table_counts.values())+archived_outbox_count
                    )
                ):
                    return _consistency_failure(
                        result, "ARCHIVE_COUNT_MATCHES_ORIGINAL_EVIDENCE",
                    )
                required = (
                    ("public.t100_live_v40_slot_reservations", str(SIGNAL_ID)),
                    ("public.t100_live_order_intents", None),
                    ("public.t100_live_v40_dispatch_claims", str(SIGNAL_ID)),
                )
                for table, key in required:
                    if key is not None and (table, key) not in archived:
                        return _consistency_failure(
                            result, "REQUIRED_ORIGINAL_ROWS_ARCHIVED",
                        )
                if not any(
                    table == "public.t100_live_order_intents"
                    for table, _ in archived
                ):
                    return _consistency_failure(
                        result, "REQUIRED_ORIGINAL_ROWS_ARCHIVED",
                    )
                stage = "CLAIM"
                claim_key = (
                    "public.t100_live_v40_dispatch_claims", str(SIGNAL_ID),
                )
                live_claim = await conn.fetchrow(_LIVE_CLAIM_SQL, SIGNAL_ID, OID)
                if (
                    live_claim is None
                    or _digest(dict(live_claim))
                    != _digest(archived[claim_key])
                ):
                    return _consistency_failure(
                        result, "IMMUTABLE_DISPATCH_CLAIM_MATCHES_ARCHIVE",
                    )
                # Bind continuity to the scope captured in the immutable
                # archive, never to whichever guardian generation is active
                # after a reviewed operational recovery.
                stage = "GUARDIAN"
                state_archives = [
                    (key, data) for (table, key), data in archived.items()
                    if table == "public.t100_guardian_incident_state"
                ]
                if guardian_present:
                    if len(state_archives) != 1:
                        return _consistency_failure(
                            result, "GUARDIAN_STATE_ARCHIVE_CONTINUITY",
                        )
                    guardian_key, original = state_archives[0]
                    if original.get("scope_sha256") != guardian_key:
                        return _consistency_failure(
                            result, "GUARDIAN_STATE_ARCHIVE_CONTINUITY",
                        )
                    live = await conn.fetchrow(
                        _LIVE_GUARDIAN_SQL, guardian_key,
                    )
                    if (
                        live is None
                        or type(original.get("revision")) is not int
                        or type(live["revision"]) is not int
                        or live["revision"] < original["revision"]
                        or (
                            original.get("critical_latched") is True
                            and live["critical_latched"] is not True
                        )
                    ):
                        return _consistency_failure(
                            result, "GUARDIAN_STATE_ARCHIVE_CONTINUITY",
                        )
                elif state_archives:
                    return _consistency_failure(
                        result, "GUARDIAN_STATE_ARCHIVE_ABSENCE",
                    )
                stage = "OUTBOX"
                archived_outbox = [
                    (key, original)
                    for (table, key), original in archived.items()
                    if table == "public.t100_guardian_incident_outbox"
                ]
                if any(type(original.get("seq")) is not int
                       for _, original in archived_outbox):
                    return _consistency_failure(
                        result, "GUARDIAN_OUTBOX_ARCHIVE_CONTINUITY",
                    )
                guardian_scope=(
                    guardian_key if guardian_present else None
                )
                archived_scopes={
                    original.get("scope_sha256")
                    for _,original in archived_outbox
                }
                if (
                    any(type(scope) is not str or not scope
                        for scope in archived_scopes)
                    or len(archived_scopes)>1
                    or (
                        guardian_scope is not None
                        and archived_scopes-{guardian_scope}
                    )
                ):
                    return _consistency_failure(
                        result, "GUARDIAN_OUTBOX_ARCHIVE_CONTINUITY",
                    )
                if guardian_scope is None and archived_scopes:
                    guardian_scope=next(iter(archived_scopes))
                live_outbox = await conn.fetch(
                    _LIVE_GUARDIAN_OUTBOX_SQL,guardian_scope,
                ) if guardian_scope is not None else []
                live_by_seq = {str(item["seq"]): item for item in live_outbox}
                archived_keys={key for key,_ in archived_outbox}
                for key, original in archived_outbox:
                    live = live_by_seq.get(key)
                    if live is None:
                        return _consistency_failure(
                            result, "GUARDIAN_OUTBOX_ARCHIVE_CONTINUITY",
                        )
                    for field in (
                        "seq", "scope_sha256", "code", "severity", "created_at",
                    ):
                        if _canonical(live[field]) != _canonical(
                            original.get(field)
                        ):
                            return _consistency_failure(
                                result, "GUARDIAN_OUTBOX_ARCHIVE_CONTINUITY",
                            )
                # Rows created by later guardian cycles are allowed. Every
                # incident already present at the archival timestamp must be
                # archived exactly once, including a transition that raced the
                # earlier forensic snapshot.
                required_incident_keys={
                    str(item["seq"]) for item in live_outbox
                    if item["created_at"]<=row["applied_at"]
                }
                if required_incident_keys!=archived_keys:
                    return _consistency_failure(
                        result, "GUARDIAN_OUTBOX_ARCHIVE_CONTINUITY",
                    )
                result["claim_and_guardian_archives_intact"] = True
                result["verified"] = True
                result["status"] = STATUS_VERIFIED
                result["failure_predicate"] = None
                return result
    except Exception:
        return _consistency_failure(
            result, "READ_EXCEPTION_" + stage,
        )
