"""Audited guardian 013 after the owner-reviewed scope-012 disposition.

Scope 012 and every earlier state/outbox row remain sticky and unchanged.
The owner-reviewed historical disposition is explicitly HISTORY LIMITED: MEXC
pagination metadata is incomplete, so historical exchange absence is NOT
certified.  This module creates a separate operational monitoring generation
only after exact delivered incident evidence, TWO fresh independent signed
observations of the pinned account, flat inventory, consistent immutable
ledger and independent retirement proof.  It never clears a latch, certifies
an exchange outcome, permits an entry, sends a MEXC POST or authorizes live
trading.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Awaitable, Callable, Mapping

from app.t100_live_guardian_incident_outbox import GuardianIncidentOutbox
from app.t100_v40_canary_account_guardian import V40CanaryGuardianHeartbeat
from app.t100_v40_guardian_recovery_010 import RECOVERY_SCOPE_010
from app.t100_v40_guardian_recovery_011 import (
    RECOVERY_SCOPE_011, _healthy_retired_flat,
)
from app.t100_v40_guardian_recovery_012 import (
    RECOVERY_SCOPE_012, _OLD_SCOPES as _THROUGH_011,
)
from app.t100_v40_guardian_reviewed_generation import (
    AUDIT_STATUS, GOOD_STATUS, HISTORIC_CRITICAL,
)
from app.t100_v40_scope012_review_policy import (
    EXPECTED_CODE, EXPECTED_CRITICALS, EXPECTED_DATES,
    HistoricalReview, assess_historical_review,
)

RECOVERY_SCOPE_013 = sha256(
    b"T100_V40_DEDICATED_GUARDIAN_REVIEWED_SCOPE012_HISTORY_LIMITED_2026_12_16_013"
).hexdigest()
ACTIVE_REVIEWED_SCOPE = RECOVERY_SCOPE_013
_OLD_SCOPES = (*_THROUGH_011, (RECOVERY_SCOPE_012, 2))

# Exact owner-reviewed evidence merged with the scope-012 review policy.  The
# originals remain with the owner; these are public SHA-256 fingerprints only.
# api_history_complete=False is a safety input, not a missing field to fill in.
_REVIEWED_SCOPE012_EVIDENCE = HistoricalReview(
    order_export_sha256=(
        "211ff37a2233fda45e349cda52a97fce2f68ed01ae3ea111608d2181eacd75d5"
    ),
    trade_export_sha256=(
        "29c25876f75670a78d72a58d2ed3c9ce017524e8fb60b09d67a0d03ea975c733"
    ),
    position_export_sha256=(
        "0d8e774c7614f4dcf84f91bd4f8e232ac1fb8d1bbdf1b7ba1d1d7e6d129378b0"
    ),
    stop_screen_sha256=(
        "c0bad601a15d538fccbd9938ad4a956561debad88fdc554434ca4b4c32fcc4eb"
    ),
    diagnostic_hashes=(
        "80dd6286175fb0143f3c2790925f228181334b896b6db22cac8b67c1c00837c9",
        "0b33ba1b8ca7cbe08368bbb5dbd2679fbec7197f3c39c7b45fc99d9cbcea3b85",
    ),
    no_order_trade_position_records_reported=True,
    no_in_window_stop_activity_visible=True,
    api_history_complete=False,
    owner_review_approved=True,
)

_EXPECTED_TIMESTAMPS = tuple(
    datetime.fromisoformat(stamp).astimezone(timezone.utc)
    for stamp in EXPECTED_DATES
)


class V40GuardianRecovery013Halted(RuntimeError):
    """Fixed safe code only; never raw SQL, venue or account evidence."""


def _utc_timestamp(value: Any) -> datetime | None:
    """Normalize an aware DB/ISO timestamp without accepting naive values."""
    if type(value) is str:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _scope012_critical_events(
    rows: Any,
) -> tuple[tuple[int, str, str, bool], ...] | None:
    """Accept only the exact two reviewed, delivered critical outbox rows."""
    if type(rows) not in (list, tuple) or len(rows) != len(EXPECTED_CRITICALS):
        return None
    events = []
    for row, expected_seq, expected_stamp in zip(
        rows, EXPECTED_CRITICALS, _EXPECTED_TIMESTAMPS,
    ):
        try:
            seq = row["seq"]
            code = row["code"]
            severity = row["severity"]
            created_at = _utc_timestamp(row["created_at"])
            delivered_at = row["delivered_at"]
        except (KeyError, TypeError, IndexError):
            return None
        if (
            type(seq) is not int
            or seq != expected_seq
            or code != EXPECTED_CODE
            or severity != "critical"
            or created_at != expected_stamp
            or delivered_at is None
        ):
            return None
        events.append((seq, code, created_at.isoformat(), True))
    return tuple(events)


def _current_identity_flat_verified(beat: Any) -> bool:
    """Fresh proof for 013; older recovery heartbeat semantics are unchanged."""
    return (
        _healthy_retired_flat(beat)
        and beat.account_uid_bound is True
        and type(beat.unexpected_positions) is int
        and type(beat.unexpected_stops) is int
        and type(beat.unexpected_orders) is int
        and beat.unexpected_positions == 0
        and beat.unexpected_stops == 0
        and beat.unexpected_orders == 0
        and type(beat.owned_cross_positions_count) is int
        and beat.owned_cross_positions_count == 0
        and beat.single_owned_cross_native_sl_verified is False
        and beat.all_owned_cross_native_market_sl_verified is False
        and beat.fenced_staged_guardian_verified is False
    )


async def _read_scope012_critical_events(
    conn: Any,
) -> tuple[tuple[int, str, str, bool], ...] | None:
    rows = await conn.fetch(
        """SELECT seq,code,severity,created_at,delivered_at
           FROM public.t100_guardian_incident_outbox
           WHERE scope_sha256=$1 AND severity='critical'
           ORDER BY seq""",
        RECOVERY_SCOPE_012,
    )
    return _scope012_critical_events(rows)


async def select_thirteenth_reviewed_scope(
    conn: Any, *, env: Mapping[str, str],
    observe: Callable[[Mapping[str, str]], Awaitable[V40CanaryGuardianHeartbeat]],
    pause: Callable[[float], Awaitable[Any]],
) -> tuple[str, str]:
    """Must run under the durable guardian's exclusive PG singleton."""
    def fail(message: str) -> None:
        raise V40GuardianRecovery013Halted(message)

    try:
        if (
            conn is None
            or not callable(getattr(conn, "fetchrow", None))
            or not callable(getattr(conn, "fetch", None))
            or not callable(getattr(conn, "fetchval", None))
            or not callable(observe)
            or not callable(pause)
            or env.get("T100_V40_GUARDIAN_AUDITED_ROLLOVER") != "true"
            or any(env.get(
                f"T100_V40_GUARDIAN_RECOVERY_{n}_OPERATOR_APPROVED"
            ) != "true" for n in (
                "005", "006", "007", "008", "009", "010", "011", "012", "013",
            ))
        ):
            fail("V40_RECOVERY_013_EXPLICIT_OPERATOR_APPROVAL_MISSING")

        existing = await conn.fetchrow(
            """SELECT last_status,last_alert,critical_latched
               FROM public.t100_guardian_incident_state
               WHERE scope_sha256=$1""",
            RECOVERY_SCOPE_013,
        )
        if existing is not None:
            if (
                existing["last_status"] not in (
                    AUDIT_STATUS, GOOD_STATUS, HISTORIC_CRITICAL,
                    "OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER",
                    "OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL",
                    "OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED",
                    "OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING",
                )
                or type(existing["last_alert"]) is not bool
                or type(existing["critical_latched"]) is not bool
            ):
                fail("V40_RECOVERY_013_EXISTING_SCOPE_UNKNOWN")
            # In particular, a later critical in 013 can never be replayed as
            # a fresh initialization.  Its normal sticky latch rules apply.
            return RECOVERY_SCOPE_013, "EXISTING_RECOVERY_013_SCOPE_STICKY"

        critical_events = None
        for scope, expected in _OLD_SCOPES:
            state = await conn.fetchrow(
                """SELECT last_status,last_alert,critical_latched,revision
                   FROM public.t100_guardian_incident_state
                   WHERE scope_sha256=$1""",
                scope,
            )
            minimum_revision = 2 if scope in (
                RECOVERY_SCOPE_011, RECOVERY_SCOPE_012,
            ) else 3
            if (
                state is None
                or state["critical_latched"] is not True
                or type(state["revision"]) is not int
                or state["revision"] < minimum_revision
            ):
                fail("V40_RECOVERY_013_OLD_STATE_OR_STICKY_LATCH_CHANGED")
            if scope in (
                RECOVERY_SCOPE_010, RECOVERY_SCOPE_011, RECOVERY_SCOPE_012,
            ):
                if (
                    state["last_status"] not in (GOOD_STATUS, HISTORIC_CRITICAL)
                    or state["last_alert"] is not (
                        state["last_status"] == HISTORIC_CRITICAL
                    )
                ):
                    fail("V40_RECOVERY_013_OLD_STATE_OR_STICKY_LATCH_CHANGED")
            elif (
                state["last_status"] != GOOD_STATUS
                or state["last_alert"] is not False
            ):
                fail("V40_RECOVERY_013_OLD_STATE_OR_STICKY_LATCH_CHANGED")

            counts = await conn.fetchrow(
                """SELECT
                     COUNT(*) FILTER (WHERE severity='critical')::int AS total,
                     COUNT(*) FILTER (WHERE severity='critical' AND code=$2)
                       ::int AS observer_critical,
                     COUNT(*) FILTER (WHERE severity='critical' AND code<>$2)
                       ::int AS other_critical,
                     COUNT(*) FILTER (WHERE delivered_at IS NULL)::int AS pending
                   FROM public.t100_guardian_incident_outbox
                   WHERE scope_sha256=$1""",
                scope, HISTORIC_CRITICAL,
            )
            if counts is None or any(type(counts[k]) is not int for k in (
                "total", "observer_critical", "other_critical", "pending",
            )):
                fail("V40_RECOVERY_013_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH")
            if counts["pending"] != 0:
                fail("V40_RECOVERY_013_DISCORD_PENDING_INCIDENT")
            exact_prior = (
                counts["total"] == expected
                and counts["observer_critical"] == expected
            ) if expected is not None else (
                counts["total"] >= 1
                and counts["observer_critical"] == counts["total"]
            )
            if not exact_prior or counts["other_critical"] != 0:
                fail("V40_RECOVERY_013_CRITICAL_HISTORY_OR_DELIVERY_MISMATCH")
            if scope == RECOVERY_SCOPE_012:
                # Exact row identity/timestamps/delivery, not merely a count.
                # A third or later critical invalidates this reviewed recovery.
                critical_events = await _read_scope012_critical_events(conn)
                if critical_events is None:
                    fail("V40_RECOVERY_013_REVIEWED_INCIDENT_ROWS_MISMATCH")

        # The outbox sequence is database-global.  Some older scopes retain
        # the legacy "one or more" count rule, so exact per-scope counts alone
        # cannot detect a later incident there.  Any critical after reviewed
        # event 48, in ANY scope, makes this recovery replay unsafe.
        subsequent_criticals = await conn.fetchval(
            """SELECT COUNT(*)::int
               FROM public.t100_guardian_incident_outbox
               WHERE severity='critical' AND seq>$1""",
            EXPECTED_CRITICALS[-1],
        )
        if type(subsequent_criticals) is not int or subsequent_criticals != 0:
            fail("V40_RECOVERY_013_SUBSEQUENT_CRITICAL_INCIDENT")

        beats = []
        for n in range(2):
            try:
                beat = await observe(env)
            except Exception:
                fail("V40_RECOVERY_013_SIGNED_GET_FAILED")
            if not _healthy_retired_flat(beat):
                fail("V40_RECOVERY_013_CURRENT_FLAT_LEDGER_NOT_VERIFIED")
            if beat.account_uid_bound is not True:
                fail("V40_RECOVERY_013_ACCOUNT_IDENTITY_NOT_VERIFIED")
            if not _current_identity_flat_verified(beat):
                fail("V40_RECOVERY_013_UNEXPECTED_CURRENT_ACTIVITY")
            beats.append(beat)
            if n == 0:
                await pause(3.0)

        # The pure policy receives only already independently verified facts.
        # It is an administrative review, never a source of live permission.
        disposition = assess_historical_review(
            _REVIEWED_SCOPE012_EVIDENCE,
            scope=RECOVERY_SCOPE_012,
            critical_events=critical_events,
            pending_incidents=0,
            current_account_verified=all(
                beat.account_uid_bound is True for beat in beats
            ),
            current_inventory_flat=all(
                beat.monitored_account_flat is True for beat in beats
            ),
            current_ledger_empty=all(
                beat.ledger_provenance_verified is True for beat in beats
            ),
            current_guardian_healthy=all(
                beat.incident_alert is False for beat in beats
            ),
            observation_fresh=True,
            unexpected_activity=False,
        )
        if not (
            disposition.status ==
                "SCOPE012_OWNER_REVIEWED_OPERATIONAL_RECOVERY_HISTORY_LIMITED"
            and disposition.historical_review_complete is True
            and disposition.operationally_recovered is True
            and disposition.historical_absence_certified is False
            and disposition.critical_latch_cleared is False
            and disposition.entry_allowed is False
            and disposition.live_authorization is False
            and disposition.mexc_posts == 0
        ):
            fail("V40_RECOVERY_013_HISTORICAL_REVIEW_INCOMPLETE")

        outbox = GuardianIncidentOutbox(conn, scope_sha256=RECOVERY_SCOPE_013)
        state = await outbox.observe(status=AUDIT_STATUS, alert=False)
        if state.critical_latched is not False or state.revision != 1:
            fail("V40_RECOVERY_013_NEW_SCOPE_NOT_CLEAN")
        return (
            RECOVERY_SCOPE_013,
            "NEW_RECOVERY_013_AFTER_REVIEWED_HISTORY_LIMITED_AND_TWO_VERIFIED_FLAT",
        )
    except V40GuardianRecovery013Halted:
        raise
    except Exception:
        raise V40GuardianRecovery013Halted(
            "V40_RECOVERY_013_DB_OR_LIVE_ACCOUNT_REVIEW_UNAVAILABLE"
        ) from None
