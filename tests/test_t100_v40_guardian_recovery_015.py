"""Reviewed scope-014 DB-transient incident: exact row + two verified flats."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from app import t100_v40_guardian_recovery_015 as m
from app.t100_v40_guardian_recovery_010 import RECOVERY_SCOPE_010
from app.t100_v40_guardian_recovery_011 import RECOVERY_SCOPE_011
from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
from app.t100_v40_guardian_recovery_013 import RECOVERY_SCOPE_013
from app.t100_v40_guardian_recovery_014 import RECOVERY_SCOPE_014
from app.t100_v40_scope012_review_policy import (
    EXPECTED_CODE, EXPECTED_CRITICALS, EXPECTED_DATES,
)
from tests.test_t100_v40_guardian_recovery_011 import retired_flat
from tests.test_t100_v40_guardian_recovery_012 import env as base_env


def verified_flat():
    return replace(retired_flat(), account_uid_bound=True)


def reviewed_rows_012():
    return [
        dict(
            seq=seq, code=EXPECTED_CODE, severity="critical",
            created_at=stamp,
            delivered_at=("2026-12-16T02:04:00+00:00" if seq == 46
                          else "2026-12-16T08:11:00+00:00"),
        )
        for seq, stamp in zip(EXPECTED_CRITICALS, EXPECTED_DATES)
    ]


def reviewed_rows_013():
    return [dict(
        seq=51, code=m.HISTORIC_CRITICAL, severity="critical",
        created_at="2026-12-18T09:42:28.133034+00:00",
        delivered_at="2026-12-18T09:42:28.406602+00:00",
    )]


def reviewed_rows_014():
    return [dict(
        seq=m.SCOPE014_REVIEWED_SEQ,
        code=m.SCOPE014_REVIEWED_CODE,
        severity="critical",
        created_at="2026-12-19T00:49:18.837018+00:00",
        delivered_at="2026-12-19T00:49:19.119421+00:00",
    )]


class DB:
    def __init__(self):
        self.states = {
            scope: dict(
                last_status=m.GOOD_STATUS, last_alert=False,
                critical_latched=True, revision=200,
            )
            for scope, _ in m._OLD_SCOPES
        }
        self.states[RECOVERY_SCOPE_010] = dict(
            last_status=m.HISTORIC_CRITICAL, last_alert=True,
            critical_latched=True, revision=132154,
        )
        self.states[RECOVERY_SCOPE_011] = dict(
            last_status=m.HISTORIC_CRITICAL, last_alert=True,
            critical_latched=True, revision=5,
        )
        self.states[RECOVERY_SCOPE_012] = dict(
            last_status=m.GOOD_STATUS, last_alert=False,
            critical_latched=True, revision=8,
        )
        self.states[RECOVERY_SCOPE_013] = dict(
            last_status=m.GOOD_STATUS, last_alert=False,
            critical_latched=True, revision=4791,
        )
        self.states[RECOVERY_SCOPE_014] = dict(
            last_status=m.GOOD_STATUS, last_alert=False,
            critical_latched=True, revision=12436,
        )
        self.states[m.RECOVERY_SCOPE_015] = None
        self.outboxes = {
            scope: dict(
                total=expected or 2, observer_critical=expected or 2,
                other_critical=0, pending=0,
            )
            for scope, expected in m._OLD_SCOPES
        }
        self.critical_rows_012 = reviewed_rows_012()
        self.critical_rows_013 = reviewed_rows_013()
        self.critical_rows_014 = reviewed_rows_014()
        self.subsequent_criticals = 0
        self.insert_result = dict(revision=1, critical_latched=False)
        self.inserted = []

    async def fetchrow(self, sql, *args):
        if "INSERT INTO public.t100_guardian_incident_state" in sql:
            assert args == (m.RECOVERY_SCOPE_015, m.AUDIT_STATUS, False)
            self.inserted.append(args)
            return dict(self.insert_result)
        if "FROM public.t100_guardian_incident_state" in sql:
            return self.states.get(args[0])
        if "FROM public.t100_guardian_incident_outbox" in sql:
            assert args == (args[0], m.HISTORIC_CRITICAL)
            return self.outboxes[args[0]]
        raise AssertionError("unexpected SQL")

    async def fetch(self, sql, *args):
        if (
            "FROM public.t100_guardian_incident_outbox" in sql
            and "SELECT seq,code,severity,created_at,delivered_at" in sql
        ):
            if args == (RECOVERY_SCOPE_012,):
                return deepcopy(self.critical_rows_012)
            if args == (RECOVERY_SCOPE_013,):
                return deepcopy(self.critical_rows_013)
            if args == (RECOVERY_SCOPE_014,):
                return deepcopy(self.critical_rows_014)
        raise AssertionError("unexpected SQL")

    async def fetchval(self, sql, *args):
        if (
            "FROM public.t100_guardian_incident_outbox" in sql
            and "severity='critical' AND seq>$1" in sql
        ):
            assert args == (m.SCOPE014_REVIEWED_SEQ,)
            return self.subsequent_criticals
        return 0


def env():
    value = base_env()
    value["T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED"] = "true"
    value["T100_V40_GUARDIAN_RECOVERY_014_OPERATOR_APPROVED"] = "true"
    value["T100_V40_GUARDIAN_RECOVERY_015_OPERATOR_APPROVED"] = "true"
    return value


async def recover(connection, *, readings=None, overrides=None):
    seen = []
    readings = iter(
        readings if readings is not None else [verified_flat(), verified_flat()]
    )

    async def observer(_):
        seen.append("fresh_signed_get")
        value = next(readings)
        if isinstance(value, Exception):
            raise value
        return value

    async def pause(seconds):
        assert seconds == 3.0
        seen.append("pause")

    result = await m.select_fifteenth_reviewed_scope(
        connection, env=overrides or env(), observe=observer, pause=pause,
    )
    return result, seen


@pytest.mark.asyncio
async def test_reviewed_scope014_incident_and_two_identity_flat_reads_create_clean_015():
    connection = DB()
    before_states = deepcopy(connection.states)
    before_outboxes = deepcopy(connection.outboxes)
    before_rows_012 = deepcopy(connection.critical_rows_012)
    before_rows_013 = deepcopy(connection.critical_rows_013)
    before_rows_014 = deepcopy(connection.critical_rows_014)
    result, events = await recover(connection)
    assert result[0] == m.RECOVERY_SCOPE_015 == m.ACTIVE_REVIEWED_SCOPE
    assert result[1] == (
        "NEW_RECOVERY_015_AFTER_REVIEWED_SCOPE014_CRITICAL_AND_TWO_VERIFIED_FLAT"
    )
    assert events == ["fresh_signed_get", "pause", "fresh_signed_get"]
    assert len(connection.inserted) == 1
    assert connection.states == before_states
    assert connection.outboxes == before_outboxes
    assert connection.critical_rows_012 == before_rows_012
    assert connection.critical_rows_013 == before_rows_013
    assert connection.critical_rows_014 == before_rows_014


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [
    "rollover", "005", "006", "007", "008", "009", "010", "011", "012",
    "013", "014", "015",
])
async def test_every_explicit_approval_is_required(missing):
    connection = DB()
    options = env()
    if missing == "rollover":
        del options["T100_V40_GUARDIAN_AUDITED_ROLLOVER"]
    else:
        del options[f"T100_V40_GUARDIAN_RECOVERY_{missing}_OPERATOR_APPROVED"]
    with pytest.raises(
        m.V40GuardianRecovery015Halted,
        match="EXPLICIT_OPERATOR_APPROVAL_MISSING",
    ):
        await recover(connection, overrides=options)
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "pending", "unlatched", "wrong_status", "wrong_alert", "revision",
    "extra_critical", "other_critical", "wrong_class", "missing_scope",
])
async def test_changed_scope014_state_or_delivery_fails_without_writes(fault):
    connection = DB()
    if fault == "pending":
        connection.outboxes[RECOVERY_SCOPE_014]["pending"] = 1
    if fault == "unlatched":
        connection.states[RECOVERY_SCOPE_014]["critical_latched"] = False
    if fault == "wrong_status":
        connection.states[RECOVERY_SCOPE_014]["last_status"] = "OBSERVER_UNKNOWN"
    if fault == "wrong_alert":
        connection.states[RECOVERY_SCOPE_014]["last_alert"] = True
    if fault == "revision":
        connection.states[RECOVERY_SCOPE_014]["revision"] = 1
    if fault == "extra_critical":
        connection.outboxes[RECOVERY_SCOPE_014].update(total=2, observer_critical=2)
    if fault == "other_critical":
        connection.outboxes[RECOVERY_SCOPE_014]["other_critical"] = 1
    if fault == "wrong_class":
        connection.outboxes[RECOVERY_SCOPE_014]["observer_critical"] = 0
    if fault == "missing_scope":
        connection.states[RECOVERY_SCOPE_014] = None
    with pytest.raises(m.V40GuardianRecovery015Halted):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("index,field,value", [
    (0, "seq", 53),
    (0, "seq", 55),
    (0, "code", "OBSERVER_UNREVIEWED"),
    (0, "severity", "warning"),
    (0, "created_at", "2026-12-19T00:49:18.837019+00:00"),
    (0, "created_at", "2026-12-19T00:49:18.837018"),
    (0, "created_at", "not-a-timestamp"),
    (0, "delivered_at", None),
])
async def test_exact_reviewed_scope014_event_identity_time_and_delivery_are_required(
    index, field, value,
):
    connection = DB()
    connection.critical_rows_014[index][field] = value
    with pytest.raises(
        m.V40GuardianRecovery015Halted,
        match="REVIEWED_INCIDENT_ROWS_MISMATCH",
    ):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], "one", "two", None])
async def test_missing_or_additional_scope014_critical_rows_fail_closed(rows):
    connection = DB()
    if rows == "one":
        connection.critical_rows_014 = []
    elif rows == "two":
        connection.critical_rows_014.append(dict(
            seq=55, code=m.SCOPE014_REVIEWED_CODE, severity="critical",
            created_at="2026-12-19T01:00:00+00:00",
            delivered_at="2026-12-19T01:01:00+00:00",
        ))
    elif rows is None:
        connection.critical_rows_014 = None
    else:
        connection.critical_rows_014 = []
    with pytest.raises(
        m.V40GuardianRecovery015Halted,
        match="REVIEWED_INCIDENT_ROWS_MISMATCH",
    ):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_later_critical_in_any_scope_blocks_replay():
    connection = DB()
    connection.subsequent_criticals = 1
    with pytest.raises(
        m.V40GuardianRecovery015Halted,
        match="SUBSEQUENT_CRITICAL_INCIDENT",
    ):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_scope010_historic_critical_state_is_accepted_but_mutations_block():
    connection = DB()
    connection.states[RECOVERY_SCOPE_010]["last_alert"] = False
    with pytest.raises(
        m.V40GuardianRecovery015Halted,
        match="OLD_STATE_OR_STICKY_LATCH_CHANGED",
    ):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_old_scope_counts_and_scope012_013_014_rows_cannot_drift():
    for scope in (RECOVERY_SCOPE_013, RECOVERY_SCOPE_014):
        connection = DB()
        connection.outboxes[scope].update(total=0, observer_critical=0)
        with pytest.raises(m.V40GuardianRecovery015Halted):
            await recover(connection)
        assert connection.inserted == []

    connection = DB()
    connection.critical_rows_012[0]["seq"] = 47
    with pytest.raises(
        m.V40GuardianRecovery015Halted,
        match="REVIEWED_INCIDENT_ROWS_MISMATCH",
    ):
        await recover(connection)
    assert connection.inserted == []

    connection = DB()
    connection.critical_rows_013[0]["seq"] = 52
    with pytest.raises(
        m.V40GuardianRecovery015Halted,
        match="REVIEWED_INCIDENT_ROWS_MISMATCH",
    ):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_existing_015_is_sticky_even_after_a_later_critical():
    connection = DB()
    connection.states[m.RECOVERY_SCOPE_015] = dict(
        last_status=m.HISTORIC_CRITICAL, last_alert=True,
        critical_latched=True,
    )
    result, events = await recover(connection, readings=[])
    assert result == (m.RECOVERY_SCOPE_015, "EXISTING_RECOVERY_015_SCOPE_STICKY")
    assert events == [] and connection.inserted == []


@pytest.mark.asyncio
async def test_unknown_existing_015_state_is_never_reinitialized():
    connection = DB()
    connection.states[m.RECOVERY_SCOPE_015] = dict(
        last_status="OBSERVER_UNKNOWN", last_alert=False,
        critical_latched=True,
    )
    with pytest.raises(
        m.V40GuardianRecovery015Halted, match="EXISTING_SCOPE_UNKNOWN",
    ):
        await recover(connection, readings=[])
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    replace(verified_flat(), monitored_account_flat=False),
    replace(verified_flat(), inventory_two_signed_get_bookends=False),
    replace(verified_flat(), hedge_mode_verified=False),
    replace(verified_flat(), ledger_provenance_verified=False),
    replace(verified_flat(), legacy_retirement_archive_verified=False),
    replace(verified_flat(), legacy_retirement_failure_predicate="UNRESOLVED"),
    replace(verified_flat(), incident_alert=True),
    replace(verified_flat(), entry_allowed=True),
    replace(verified_flat(), live_authorization=True),
    replace(verified_flat(), mexc_posts=1),
    replace(verified_flat(), database_writes=1),
    RuntimeError("PRIVATE_DSN_OR_API_SECRET"),
])
async def test_failed_or_unsafe_second_observation_never_creates_scope(bad):
    connection = DB()
    with pytest.raises(m.V40GuardianRecovery015Halted):
        await recover(connection, readings=[verified_flat(), bad])
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [
    dict(revision=2, critical_latched=False),
    dict(revision=1, critical_latched=True),
])
async def test_new_scope_must_be_revision_one_and_unlatched(result):
    connection = DB()
    connection.insert_result = result
    with pytest.raises(
        m.V40GuardianRecovery015Halted, match="NEW_SCOPE_NOT_CLEAN",
    ):
        await recover(connection)


@pytest.mark.asyncio
async def test_each_fresh_observation_must_bind_the_pinned_account():
    for readings in (
        [replace(verified_flat(), account_uid_bound=False), verified_flat()],
        [verified_flat(), replace(verified_flat(), account_uid_bound=False)],
    ):
        connection = DB()
        with pytest.raises(
            m.V40GuardianRecovery015Halted,
            match="ACCOUNT_IDENTITY_NOT_VERIFIED",
        ):
            await recover(connection, readings=readings)
        assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"unexpected_positions": 1},
    {"unexpected_stops": 1},
    {"unexpected_orders": 1},
    {"owned_cross_positions_count": 1},
    {"single_owned_cross_native_sl_verified": True},
    {"all_owned_cross_native_market_sl_verified": True},
    {"fenced_staged_guardian_verified": True},
])
async def test_unexpected_exchange_or_position_claim_blocks_recovery(change):
    connection = DB()
    bad = replace(verified_flat(), **change)
    with pytest.raises(
        m.V40GuardianRecovery015Halted,
        match="UNEXPECTED_CURRENT_ACTIVITY",
    ):
        await recover(connection, readings=[verified_flat(), bad])
    assert connection.inserted == []


def test_timestamp_parser_accepts_aware_values_and_rejects_naive():
    assert m._utc_timestamp("2026-12-19T00:49:18.837018") is None
    aware = datetime.fromisoformat("2026-12-19T00:49:18.837018+00:00")
    assert m._utc_timestamp(aware) == aware
    assert m._scope014_critical_events(reviewed_rows_014()) is not None
    db_shaped = reviewed_rows_014()
    for row in db_shaped:
        row["created_at"] = datetime.fromisoformat(row["created_at"])
        row["delivered_at"] = datetime.fromisoformat(row["delivered_at"])
    assert m._scope014_critical_events(db_shaped) is not None


def test_active_scope_is_015_and_blueprint_includes_015_approval():
    from app.t100_v40_emergency_nonflat_gate import ACTIVE_REVIEWED_SCOPE as emergency
    from app.t100_v40_guardian_post_gate import ACTIVE_REVIEWED_SCOPE as flat_gate
    from app.t100_v40_unreleased_nonflat_guardian_evidence import (
        ACTIVE_REVIEWED_SCOPE as nonflat,
    )

    assert m.ACTIVE_REVIEWED_SCOPE == m.RECOVERY_SCOPE_015
    assert flat_gate == nonflat == emergency == m.RECOVERY_SCOPE_015
    root = Path(__file__).resolve().parents[1]
    guardian = (root / "deploy/v40-canary-guardian.render.yaml").read_text()
    assert (
        "T100_V40_GUARDIAN_RECOVERY_015_OPERATOR_APPROVED\n"
        "        value: \"true\""
    ) in guardian
