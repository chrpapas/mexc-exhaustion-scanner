"""Read-only legacy-journal recovery gate before any new V40 exposure.

The integrated logical-position ledger must not silently ignore the earlier
four-slot executor's PREPARED/SUBMITTING/UNKNOWN/REVIEW records. This guard
uses a restricted repeatable-read SQL snapshot and exact signed exchange
lookups. It never deletes, resets or blindly advances an intent. Only the
already-reviewed TAG756 non-dispatch abort can be retained as nontrade history,
and only after its exact SQL certificate plus two empty signed venue passes.

Any other unresolved record remains exposure-blocking and requires the
existing operator recovery procedure. A missing origin is still UNKNOWN, not
proof that no POST occurred.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.t100_live_db_inspect import EXPECTED_DATABASE
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_live_role_preflight import TARGET_ROLE
from app.t100_live_v40_state_gate import BLOCKERS as DISPATCH_BLOCKERS
from app.t100_live_v40_state_gate import SCHEMA_SQL as DISPATCH_SCHEMA_SQL
from app.t100_live_v40_state_gate import counts_sql as dispatch_counts_sql


_STATE_SQL = """
SELECT
 (SELECT count(*)::int FROM public.t100_live_order_intents WHERE state='PREPARED')
   AS prepared_order_intents,
 (SELECT count(*)::int FROM public.t100_live_order_intents WHERE state='SUBMITTING')
   AS submitting_order_intents,
 (SELECT count(*)::int FROM public.t100_live_order_intents WHERE state='UNKNOWN')
   AS unknown_order_intents,
 (SELECT count(*)::int FROM public.t100_live_order_intents WHERE state='REVIEW')
   AS review_order_intents,
 (SELECT count(*)::int FROM public.t100_live_order_intents AS i
   WHERE i.state='ACK' AND NOT EXISTS (
     SELECT 1 FROM public.t100_live_position_checkpoints AS c
     WHERE c.external_oid=i.external_oid AND c.exchange_order_id=i.exchange_order_id
       AND c.lifecycle_state<>'CLOSED')) AS unprotected_ack_intents,
 (SELECT count(*)::int FROM public.t100_live_stop_amendments WHERE state<>'VERIFIED')
   AS unresolved_stop_amendments,
 (SELECT count(*)::int FROM public.t100_live_position_checkpoints
   WHERE lifecycle_state='REVIEW') AS review_checkpoints,
 (SELECT count(*)::int FROM public.t100_live_position_checkpoints
   WHERE lifecycle_state='CLOSING') AS closing_checkpoints,
 (SELECT count(*)::int FROM public.t100_live_position_checkpoints
   WHERE lifecycle_state<>'CLOSED') AS active_checkpoints,
 (SELECT count(*)::int FROM public.t100_live_vol30_parents
   WHERE status IN ('ACTIVE','HALTED')) AS legacy_parent_total,
 (SELECT count(*)::int FROM public.t100_live_vol30_children
   WHERE state IN ('PREPARED','SUBMITTING','UNKNOWN','ACK','PARTIAL','HALTED'))
   AS legacy_child_total
"""

_ORIGINS_SQL = """
SELECT symbol,external_oid,state FROM public.t100_live_order_intents
WHERE state IN ('PREPARED','SUBMITTING','UNKNOWN','REVIEW')
ORDER BY id LIMIT 9
"""

_RETIREMENT_COUNT_SQL = """
SELECT count(*)::int FROM public.t100_v40_legacy_retirements
WHERE signal_id=789
"""
_RETIRED_REVIEW_SQL = """
SELECT count(*)::int
FROM public.t100_live_order_intents AS i
JOIN public.t100_v40_legacy_retirements AS r
  ON r.signal_id=i.signal_id AND r.external_oid=i.external_oid
JOIN public.t100_live_v40_slot_reservations AS s
  ON s.signal_id=i.signal_id AND s.external_oid=i.external_oid
WHERE i.state='REVIEW' AND s.state='RELEASED'
  AND r.classification='PROVEN_NONTRADE'
  AND i.failure_reason LIKE 'V40_LEGACY_RETIRED_NONTRADE_%'
"""

_STATE_BLOCKERS = (
    "prepared_order_intents", "submitting_order_intents", "unknown_order_intents",
    "unprotected_ack_intents", "unresolved_stop_amendments", "review_checkpoints",
    "closing_checkpoints", "active_checkpoints", "legacy_parent_total",
    "legacy_child_total",
)


@dataclass(frozen=True)
class V40LegacyRecoveryEvidence:
    status: str
    verified: bool = False
    unresolved_intents: int = 0
    origin_rows_checked: int = 0
    origin_observations_stable: bool = False
    blockers: tuple[str, ...] = ()
    operator_action: str = "none"
    legacy_retirement_failure_predicate: str = ""
    live_authorization: bool = False
    mexc_posts: int = 0
    database_writes: int = 0


class _TagHistoryReader:
    """Fixed TAG history query over the application's existing signed client."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def _private_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return await self.client._private_get(path, params)

    async def all_state_history(self) -> Any:
        return await self.client._private_get(
            "/api/v1/private/order/list/history_orders",
            {"symbol": "TAG_USDT", "states": "1,2,3,4,5",
             "page_num": 1, "page_size": 100},
        )


class V40LegacyRecoveryGuard:
    def __init__(self, *, pool: Any, client: Any) -> None:
        if pool is None or client is None:
            raise ValueError("V40_LEGACY_RECOVERY_DEPENDENCIES_REQUIRED")
        self.pool = pool
        self.client = client
        self.probe = ReadOnlyMexcProbe(client)

    async def inspect(self, *, integrated_open_positions: int = 0) -> V40LegacyRecoveryEvidence:
        if type(integrated_open_positions) is not int or not 0 <= integrated_open_positions <= 4:
            return V40LegacyRecoveryEvidence("V40_LEGACY_INTEGRATED_SLOT_COUNT_INVALID")
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction(isolation="repeatable_read", readonly=True):
                    if (
                        await conn.fetchval("SELECT current_user") != TARGET_ROLE
                        or await conn.fetchval("SELECT current_database()") != EXPECTED_DATABASE
                        or await conn.fetchval("SELECT current_setting('transaction_read_only')") != "on"
                        or await conn.fetchval("SELECT current_setting('transaction_isolation')")
                        != "repeatable read"
                    ):
                        return V40LegacyRecoveryEvidence("V40_LEGACY_RESTRICTED_SQL_CONTEXT_INVALID")
                    schema = await conn.fetchrow(DISPATCH_SCHEMA_SQL)
                    if schema is None:
                        return V40LegacyRecoveryEvidence(
                            "V40_LEGACY_SQL_RECOVERY_SHAPE_INVALID"
                        )
                    retirements_present = (
                        schema["retirements_present"] is True
                    )
                    state = await conn.fetchrow(_STATE_SQL)
                    dispatch = await conn.fetchrow(dispatch_counts_sql(
                        retirements_present=retirements_present,
                    ))
                    origins = await conn.fetch(_ORIGINS_SQL)
                    retirement_count = (
                        await conn.fetchval(_RETIREMENT_COUNT_SQL)
                        if retirements_present else 0
                    )
                    retired_review = (
                        await conn.fetchval(_RETIRED_REVIEW_SQL)
                        if retirements_present else 0
                    )
        except Exception:
            return V40LegacyRecoveryEvidence("V40_LEGACY_SQL_RECOVERY_SNAPSHOT_UNAVAILABLE")
        if (
            state is None or dispatch is None
            or type(origins) not in (list, tuple)
            or type(retirement_count) is not int or retirement_count < 0
            or type(retired_review) is not int or retired_review < 0
        ):
            return V40LegacyRecoveryEvidence("V40_LEGACY_SQL_RECOVERY_SHAPE_INVALID")
        names = _STATE_BLOCKERS + ("review_order_intents",) + DISPATCH_BLOCKERS
        values = {**dict(state), **dict(dispatch)}
        if any(type(values.get(name)) is not int or values[name] < 0 for name in names):
            return V40LegacyRecoveryEvidence("V40_LEGACY_SQL_RECOVERY_COUNTS_INVALID")
        if retired_review > values["review_order_intents"]:
            return V40LegacyRecoveryEvidence(
                "V40_LEGACY_RETIRED_REVIEW_COUNTS_INCONSISTENT"
            )
        if retirement_count:
            from app.t100_v40_legacy_retirement import (
                read_eul789_retirement_consistency,
            )
            consistency = await read_eul789_retirement_consistency(self.pool)
            if consistency.get("verified") is not True:
                from app.t100_v40_legacy_retirement import (
                    RETIREMENT_FAILURE_PREDICATES,
                )
                predicate=consistency.get("failure_predicate")
                return V40LegacyRecoveryEvidence(
                    "V40_LEGACY_RETIREMENT_CONSISTENCY_UNVERIFIED",
                    operator_action="review_applied_legacy_retirement_archives",
                    legacy_retirement_failure_predicate=(
                        predicate if predicate in RETIREMENT_FAILURE_PREDICATES
                        else ""
                    ),
                )
        blockers = tuple(name for name in _STATE_BLOCKERS if values[name])
        blockers += tuple(name for name in DISPATCH_BLOCKERS if values[name])
        review = values["review_order_intents"] - retired_review
        unresolved = sum(values[name] for name in (
            "prepared_order_intents", "submitting_order_intents",
            "unknown_order_intents", "review_order_intents",
        )) - retired_review
        if not blockers and review == 0:
            if retirement_count:
                return V40LegacyRecoveryEvidence(
                    "V40_LEGACY_RETIRED_ORIGINS_RECONCILED_NONAUTHORIZING",
                    verified=True, origin_observations_stable=True,
                    database_writes=0, mexc_posts=0,
                )
            return V40LegacyRecoveryEvidence(
                "V40_LEGACY_RECOVERY_CLEAR_NONAUTHORIZING", verified=True,
                origin_observations_stable=True,
            )
        if not blockers and review == 1:
            return await self._inspect_retained_tag(
                integrated_open_positions=integrated_open_positions,
                unresolved=unresolved,
            )
        stable, checked = await self._origin_bookends(origins)
        return V40LegacyRecoveryEvidence(
            "V40_LEGACY_UNRESOLVED_AUTHENTICATED_REVIEW_REQUIRED",
            unresolved_intents=unresolved, origin_rows_checked=checked,
            origin_observations_stable=stable,
            blockers=blockers + (("review_order_intents",) if review else ()),
            operator_action="reconcile_exact_legacy_origin_before_new_exposure",
        )

    async def _origin_bookends(self, rows: Any) -> tuple[bool, int]:
        # PREPARED has no staged order origin to query. At most eight exact
        # origins are read twice; a ninth row itself fails closed.
        if len(rows) > 8:
            return False, 0
        staged = [dict(r) for r in rows if r["state"] != "PREPARED"]
        try:
            rounds = []
            for _ in (0, 1):
                current = []
                for row in staged:
                    found = await self.probe.raw_order_by_external_oid(
                        row["symbol"], row["external_oid"],
                    )
                    current.append(found)
                rounds.append(current)
            from app.t100_live_four_slot_snapshot_coordinator import _hash_rows
            fingerprints = [
                _hash_rows({"order": [] if row is None else [row]})
                for round_ in rounds for row in round_
            ]
            n = len(staged)
            stable = all(fingerprints[i] == fingerprints[i + n] for i in range(n))
            return stable, len(staged)
        except Exception:
            return False, len(staged)

    async def _inspect_retained_tag(
        self, *, integrated_open_positions: int, unresolved: int,
    ) -> V40LegacyRecoveryEvidence:
        from app.t100_v40_tag756_no_dispatch_abort import (
            read_tag756_retained_nontrade_history,
        )
        from app.t100_v40_tag756_venue_history_readonly import (
            audit_tag_history_with_owned_positions_signed_get,
            audit_tag_venue_signed_get,
        )
        certificate = await read_tag756_retained_nontrade_history(self.pool)
        if certificate.verified is not True:
            return V40LegacyRecoveryEvidence(
                "V40_LEGACY_TAG756_REVIEW_CERTIFICATE_INVALID",
                unresolved_intents=unresolved,
                operator_action="review_tag756_exact_nontrade_certificate",
            )
        reader = _TagHistoryReader(self.client)
        if integrated_open_positions:
            venue = await audit_tag_history_with_owned_positions_signed_get(reader)
            venue_ok = (
                venue.get("status")
                == "V40_TAG756_RETAINED_HISTORY_EMPTY_BESIDE_OWNED_POSITIONS_READONLY"
                and venue.get("tag_position_and_stops_absent") is True
            )
        else:
            venue = await audit_tag_venue_signed_get(reader)
            venue_ok = venue.get("all_account_positions_and_orders_flat") is True
        if not (
            venue_ok and venue.get("signed_two_passes") is True
            and venue.get("all_order_states_observed") is True
            and venue.get("mexc_posts") == venue.get("database_writes") == 0
        ):
            return V40LegacyRecoveryEvidence(
                "V40_LEGACY_TAG756_SIGNED_VENUE_EVIDENCE_INVALID",
                unresolved_intents=unresolved,
                operator_action="repeat_tag756_signed_history_reconciliation",
            )
        return V40LegacyRecoveryEvidence(
            "V40_LEGACY_TAG756_NONTRADE_RETAINED_RECONCILED_NONAUTHORIZING",
            verified=True, unresolved_intents=unresolved,
            origin_observations_stable=True,
        )
