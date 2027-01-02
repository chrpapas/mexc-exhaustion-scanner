"""History-limited 013 recovery: exact 012 rows + two verified fresh flats."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from app import t100_v40_guardian_recovery_013 as m
from app.t100_v40_guardian_recovery_010 import RECOVERY_SCOPE_010
from app.t100_v40_guardian_recovery_011 import RECOVERY_SCOPE_011
from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
from app.t100_v40_scope012_review_policy import (
    Disposition, EXPECTED_CODE, EXPECTED_CRITICALS, EXPECTED_DATES,
)
from tests.test_t100_v40_guardian_recovery_011 import retired_flat
from tests.test_t100_v40_guardian_recovery_012 import env as base_env


def verified_flat():
    return replace(retired_flat(), account_uid_bound=True)


def reviewed_rows():
    return [
        dict(
            seq=seq, code=EXPECTED_CODE, severity="critical",
            created_at=stamp,
            delivered_at=("2026-12-16T02:04:00+00:00" if seq == 46
                          else "2026-12-16T08:11:00+00:00"),
        )
        for seq, stamp in zip(EXPECTED_CRITICALS, EXPECTED_DATES)
    ]


class DB:
    def __init__(self):
        self.states = {
            scope: dict(
                last_status=m.GOOD_STATUS, last_alert=False,
                critical_latched=True, revision=200,
            )
            for scope, _ in m._OLD_SCOPES
        }
        for scope in (RECOVERY_SCOPE_010, RECOVERY_SCOPE_011):
            self.states[scope] = dict(
                last_status=m.HISTORIC_CRITICAL, last_alert=True,
                critical_latched=True, revision=5,
            )
        self.states[RECOVERY_SCOPE_012] = dict(
            last_status=m.GOOD_STATUS, last_alert=False,
            critical_latched=True, revision=8,
        )
        self.states[m.RECOVERY_SCOPE_013] = None
        self.outboxes = {
            scope: dict(
                total=expected or 2, observer_critical=expected or 2,
                other_critical=0, pending=0,
            )
            for scope, expected in m._OLD_SCOPES
        }
        self.critical_rows = reviewed_rows()
        self.subsequent_criticals = 0
        self.insert_result = dict(revision=1, critical_latched=False)
        self.inserted = []

    async def fetchrow(self, sql, *args):
        if "INSERT INTO public.t100_guardian_incident_state" in sql:
            assert args == (m.RECOVERY_SCOPE_013, m.AUDIT_STATUS, False)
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
            assert args == (RECOVERY_SCOPE_012,)
            return deepcopy(self.critical_rows)
        raise AssertionError("unexpected SQL")

    async def fetchval(self, sql, *args):
        if (
            "FROM public.t100_guardian_incident_outbox" in sql
            and "severity='critical' AND seq>$1" in sql
        ):
            assert args == (48,)
            return self.subsequent_criticals
        return 0


def env():
    value = base_env()
    value["T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED"] = "true"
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

    result = await m.select_thirteenth_reviewed_scope(
        connection, env=overrides or env(), observe=observer, pause=pause,
    )
    return result, seen


@pytest.mark.asyncio
async def test_reviewed_history_and_two_identity_flat_reads_create_clean_013(
    monkeypatch,
):
    connection = DB()
    before_states = deepcopy(connection.states)
    before_outboxes = deepcopy(connection.outboxes)
    before_rows = deepcopy(connection.critical_rows)
    captured = {}
    real_assess = m.assess_historical_review

    def assess(review, **facts):
        captured["review"] = review
        captured.update(facts)
        return real_assess(review, **facts)

    monkeypatch.setattr(m, "assess_historical_review", assess)
    result, events = await recover(connection)
    assert result[0] == m.RECOVERY_SCOPE_013 == m.ACTIVE_REVIEWED_SCOPE
    assert result[1].startswith("NEW_RECOVERY_013")
    assert "HISTORY_LIMITED" in result[1]
    assert events == ["fresh_signed_get", "pause", "fresh_signed_get"]
    assert len(connection.inserted) == 1
    assert connection.states[RECOVERY_SCOPE_012] == before_states[RECOVERY_SCOPE_012]
    assert connection.states == before_states
    assert connection.outboxes == before_outboxes
    assert connection.critical_rows == before_rows
    assert captured["review"].api_history_complete is False
    assert captured["review"].owner_review_approved is True
    assert captured["scope"] == RECOVERY_SCOPE_012
    assert tuple(row[0] for row in captured["critical_events"]) == (46, 48)
    assert all(row[3] is True for row in captured["critical_events"])
    assert captured["pending_incidents"] == 0
    assert captured["current_account_verified"] is True
    assert captured["current_inventory_flat"] is True
    assert captured["current_ledger_empty"] is True
    assert captured["current_guardian_healthy"] is True
    assert captured["observation_fresh"] is True
    assert captured["unexpected_activity"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [
    "rollover", "005", "006", "007", "008", "009", "010", "011", "012", "013",
])
async def test_every_explicit_approval_is_required(missing):
    connection = DB()
    options = env()
    if missing == "rollover":
        del options["T100_V40_GUARDIAN_AUDITED_ROLLOVER"]
    else:
        del options[f"T100_V40_GUARDIAN_RECOVERY_{missing}_OPERATOR_APPROVED"]
    with pytest.raises(
        m.V40GuardianRecovery013Halted,
        match="EXPLICIT_OPERATOR_APPROVAL_MISSING",
    ):
        await recover(connection, overrides=options)
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "pending", "unlatched", "wrong_status", "wrong_alert", "revision",
    "extra_critical", "other_critical", "wrong_class", "missing_scope",
])
async def test_changed_012_state_or_delivery_fails_without_writes(fault):
    connection = DB()
    if fault == "pending":
        connection.outboxes[RECOVERY_SCOPE_012]["pending"] = 1
    if fault == "unlatched":
        connection.states[RECOVERY_SCOPE_012]["critical_latched"] = False
    if fault == "wrong_status":
        connection.states[RECOVERY_SCOPE_012]["last_status"] = "OBSERVER_UNKNOWN"
    if fault == "wrong_alert":
        connection.states[RECOVERY_SCOPE_012]["last_alert"] = True
    if fault == "revision":
        connection.states[RECOVERY_SCOPE_012]["revision"] = 1
    if fault == "extra_critical":
        connection.outboxes[RECOVERY_SCOPE_012]["total"] = 3
        connection.outboxes[RECOVERY_SCOPE_012]["observer_critical"] = 3
    if fault == "other_critical":
        connection.outboxes[RECOVERY_SCOPE_012]["other_critical"] = 1
    if fault == "wrong_class":
        connection.outboxes[RECOVERY_SCOPE_012]["observer_critical"] = 1
    if fault == "missing_scope":
        connection.states[RECOVERY_SCOPE_011] = None
    with pytest.raises(m.V40GuardianRecovery013Halted):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,total,observer", [
    (m._OLD_SCOPES[0][0], 0, 0),
    (m._OLD_SCOPES[0][0], 99, 99),
    (RECOVERY_SCOPE_010, 0, 0),
    (RECOVERY_SCOPE_011, 0, 0),
])
async def test_older_reviewed_critical_counts_cannot_drift(
    scope, total, observer,
):
    connection = DB()
    connection.outboxes[scope]["total"] = total
    connection.outboxes[scope]["observer_critical"] = observer
    with pytest.raises(m.V40GuardianRecovery013Halted):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("index,field,value", [
    (0, "seq", 47),
    (1, "seq", 49),
    (0, "code", "OBSERVER_UNREVIEWED"),
    (0, "severity", "warning"),
    (0, "created_at", "2026-12-16T02:03:37.461934+00:00"),
    (0, "created_at", "2026-12-16T02:03:37.461933"),
    (0, "created_at", "not-a-timestamp"),
    (1, "created_at", "2026-12-16T08:10:25.150595+00:00"),
    (0, "delivered_at", None),
])
async def test_exact_reviewed_012_event_identity_time_and_delivery_are_required(
    index, field, value,
):
    connection = DB()
    connection.critical_rows[index][field] = value
    with pytest.raises(
        m.V40GuardianRecovery013Halted,
        match="REVIEWED_INCIDENT_ROWS_MISMATCH",
    ):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], "one", "three", None])
async def test_missing_or_additional_012_critical_rows_fail_closed(rows):
    connection = DB()
    if rows == "one":
        connection.critical_rows = connection.critical_rows[:1]
    elif rows == "three":
        connection.critical_rows.append(dict(
            seq=50, code=EXPECTED_CODE, severity="critical",
            created_at="2026-12-16T09:00:00+00:00",
            delivered_at="2026-12-16T09:01:00+00:00",
        ))
    elif rows is None:
        connection.critical_rows = None
    else:
        connection.critical_rows = []
    with pytest.raises(
        m.V40GuardianRecovery013Halted,
        match="REVIEWED_INCIDENT_ROWS_MISMATCH",
    ):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_subsequent_scope012_incident_invalidates_reviewed_recovery():
    connection = DB()
    connection.outboxes[RECOVERY_SCOPE_012].update(total=3, observer_critical=3)
    connection.critical_rows.append(dict(
        seq=50, code=EXPECTED_CODE, severity="critical",
        created_at="2026-12-17T00:00:00+00:00",
        delivered_at="2026-12-17T00:01:00+00:00",
    ))
    with pytest.raises(m.V40GuardianRecovery013Halted):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_later_critical_in_any_scope_blocks_replay_even_with_legacy_counts():
    connection = DB()
    # Scope 011 deliberately retains the older open-ended count rule. The
    # database-global sequence check must still reject its subsequent event.
    connection.outboxes[RECOVERY_SCOPE_011].update(total=3, observer_critical=3)
    connection.subsequent_criticals = 1
    with pytest.raises(
        m.V40GuardianRecovery013Halted,
        match="SUBSEQUENT_CRITICAL_INCIDENT",
    ):
        await recover(connection)
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_existing_013_is_sticky_even_after_a_later_critical():
    connection = DB()
    connection.states[m.RECOVERY_SCOPE_013] = dict(
        last_status=m.HISTORIC_CRITICAL, last_alert=True,
        critical_latched=True,
    )
    result, events = await recover(connection, readings=[])
    assert result == (m.RECOVERY_SCOPE_013, "EXISTING_RECOVERY_013_SCOPE_STICKY")
    assert events == [] and connection.inserted == []


@pytest.mark.asyncio
async def test_unknown_existing_013_state_is_never_reinitialized():
    connection = DB()
    connection.states[m.RECOVERY_SCOPE_013] = dict(
        last_status="OBSERVER_UNKNOWN", last_alert=False,
        critical_latched=True,
    )
    with pytest.raises(
        m.V40GuardianRecovery013Halted, match="EXISTING_SCOPE_UNKNOWN",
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
    with pytest.raises(m.V40GuardianRecovery013Halted):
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
        m.V40GuardianRecovery013Halted, match="NEW_SCOPE_NOT_CLEAN",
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
            m.V40GuardianRecovery013Halted,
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
        m.V40GuardianRecovery013Halted, match="UNEXPECTED_CURRENT_ACTIVITY",
    ):
        await recover(connection, readings=[verified_flat(), bad])
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_incomplete_or_authorizing_historical_disposition_is_rejected(
    monkeypatch,
):
    for disposition in (
        Disposition("SCOPE012_REVIEW_INCOMPLETE"),
        Disposition(
            "SCOPE012_OWNER_REVIEWED_OPERATIONAL_RECOVERY_HISTORY_LIMITED",
            historical_review_complete=True,
            operationally_recovered=True,
            historical_absence_certified=True,
            critical_latch_cleared=True,
            entry_allowed=True,
            live_authorization=True,
            mexc_posts=1,
        ),
    ):
        connection = DB()
        monkeypatch.setattr(
            m, "assess_historical_review", lambda *_a, **_k: disposition,
        )
        with pytest.raises(
            m.V40GuardianRecovery013Halted,
            match="HISTORICAL_REVIEW_INCOMPLETE",
        ):
            await recover(connection)
        assert connection.inserted == []


def test_timestamp_parser_rejects_naive_and_accepts_aware_db_values():
    assert m._utc_timestamp("2026-12-16T02:03:37.461933") is None
    aware = datetime.fromisoformat(EXPECTED_DATES[0])
    assert m._utc_timestamp(aware) == aware
    assert m._scope012_critical_events(reviewed_rows()) is not None
    db_shaped = reviewed_rows()
    for row in db_shaped:
        row["created_at"] = datetime.fromisoformat(row["created_at"])
        row["delivered_at"] = datetime.fromisoformat(row["delivered_at"])
    assert m._scope012_critical_events(db_shaped) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", [True, False])
async def test_network_observer_binds_each_heartbeat_with_signed_uid_get(
    monkeypatch, bound,
):
    import asyncpg
    import httpx
    from app import t100_v40_guardian_account_and_owned as observer_module
    from app import t100_v40_account_uid_binding as uid_module
    from app.t100_v40_logical_guardian import V40LogicalGuardianReader

    class Pool:
        def __init__(self):
            self.closed = False
        async def close(self):
            self.closed = True

    class Client:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False

    pool = Pool()
    client = Client()
    binding_calls = []

    async def create_pool(**kwargs):
        return pool

    class Context:
        pass

    async def no_integrated_positions(self):
        return False

    async def flat_observation(**kwargs):
        return replace(verified_flat(), account_uid_bound=False)

    async def binding(**kwargs):
        binding_calls.append(kwargs)
        return uid_module.V40AccountUidBinding(
            uid_module.STATUS_BOUND if bound else "V40_ACCOUNT_UID_PIN_MISMATCH",
            account_uid_bound=bound,
        )

    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(
        observer_module.ssl, "create_default_context", lambda **kwargs: Context(),
    )
    monkeypatch.setattr(
        V40LogicalGuardianReader, "has_integrated_positions",
        no_integrated_positions,
    )
    monkeypatch.setattr(
        observer_module, "observe_v40_account_and_owned", flat_observation,
    )
    monkeypatch.setattr(uid_module, "read_v40_account_uid_binding", binding)
    options = {
        "T100_V40_GUARDIAN_LEDGER_READONLY_DSN": "postgresql://reader@db/v40",
        "T100_V40_GUARDIAN_LEDGER_CA_FILE": "/ca.pem",
        "T100_V40_GUARDIAN_READONLY_API_KEY": "a" * 16,
        "T100_V40_GUARDIAN_READONLY_API_SECRET": "b" * 32,
        "T100_V40_ACCOUNT_UID_SHA256": "c" * 64,
    }
    heartbeat = await observer_module._observe_v40_account_and_owned_once(options)
    assert heartbeat.status == (
        "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING"
    )
    assert heartbeat.account_uid_bound is bound
    assert heartbeat.entry_allowed is heartbeat.live_authorization is False
    assert heartbeat.mexc_posts == heartbeat.database_writes == 0
    assert len(binding_calls) == 1
    assert binding_calls[0]["pinned_uid_sha256"] == "c" * 64
    assert binding_calls[0]["client"] is client
    assert pool.closed is True


def test_blueprint_retains_old_controls_and_adds_013_and_uid_pin():
    root = Path(__file__).resolve().parents[1]
    guardian = (root / "deploy/v40-canary-guardian.render.yaml").read_text()
    for number in ("011", "012", "013"):
        assert (
            f"T100_V40_GUARDIAN_RECOVERY_{number}_OPERATOR_APPROVED\n"
            "        value: \"true\""
        ) in guardian
    assert "T100_V40_ACCOUNT_UID_SHA256\n        sync: false" in guardian
    assert "T100_EXECUTION_MODE\n        value: paper" in guardian
    assert "T100_LIVE_ORDER_API_ENABLED\n        value: \"false\"" in guardian
    assert "T100_LIVE_KILL_SWITCH\n        value: \"true\"" in guardian
