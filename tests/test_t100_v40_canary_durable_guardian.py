"""Isolated real-money canary guardian's offline durable alert tests."""
import asyncio
import json

import pytest

import app.t100_v40_canary_durable_guardian as m
from app.t100_v40_canary_account_guardian import V40CanaryGuardianHeartbeat
from tests.test_t100_v40_canary_account_guardian import ENV
from tests.test_t100_guardian_durable_incidents import (
    FakeConnection,FakeNotifier,HOOK,
)


def env(**changes):
    data={
        **ENV,
        "T100_V40_GUARDIAN_DURABLE_ALERTS_ENABLED":"true",
        "T100_V40_GUARDIAN_INCIDENT_DB_DSN":"postgresql://incidents@db.invalid/v40",
        "T100_V40_GUARDIAN_INCIDENT_DB_CA_FILE":"/ca/cert.pem",
        "T100_V40_GUARDIAN_DISCORD_WEBHOOK_URL":HOOK,
    }
    data.update(changes)
    return data


def flat():
    return V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING",
        monitored_account_flat=True,
        inventory_two_signed_get_bookends=True,
        hedge_mode_verified=True,
        incident_alert=False,
    )


def exposed():
    return V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_NONFLAT_OR_PENDING_ORDER_UNKNOWN_OWNER_HALT",
        unexpected_positions=1,
    )


async def run_one(samples,*,db=None,notifier=None,max_cycles=None):
    db=db or FakeConnection()
    notifier=notifier or FakeNotifier(HOOK)
    samples=list(samples)
    logs=[]
    async def connect(_,__):
        return db
    async def observe(_):
        value=samples.pop(0)
        if isinstance(value,Exception):
            raise value
        return value
    async def pause(_):
        pass
    out=await m.run(
        env(),connect=connect,observe=observe,
        notifier_factory=lambda *_args,**_kwargs:notifier,
        pause=pause,emit=logs.append,
        max_cycles=max_cycles or len(samples),
    )
    return out,db,notifier,logs


def test_ready_only_means_flat_standby_no_live_or_stop_certification():
    result,db,notifier,logs=asyncio.run(run_one([flat(),flat()]))
    assert result.status=="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    assert result.critical_latched is False
    assert result.guardian_outbox_committed is True
    assert result.account_flat_two_get is True
    assert result.independently_verified_by_trader is False
    assert result.native_stop_lifecycle_verified is False
    assert result.live_authorization is False and result.entry_allowed is False
    assert result.mexc_posts==0 and result.trading_database_writes==0
    assert db.revision==2 and db.closed is True
    assert notifier.closed is True
    assert notifier.sent==[]
    assert len(logs)==2


def test_first_unprotected_or_unenrolled_position_latched_alert_before_discord():
    result,db,notifier,logs=asyncio.run(run_one([exposed()]))
    assert result.status=="OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER"
    assert result.critical_latched is True
    assert result.guardian_outbox_committed is True
    assert db.revision==1
    assert len(db.events)==1
    assert db.events[0]["delivered_at"]=="ACK"
    assert result.discord_delivered==1
    assert len(notifier.sent)==1
    assert "V40 DEDICATED ACCOUNT GUARDIAN"==notifier.sent[0][1]
    assert result.entry_allowed is False


def test_failed_discord_keeps_persistent_undelivered_critical_incident():
    db=FakeConnection()
    notifier=FakeNotifier(HOOK,succeed=False)
    result,db,notifier,logs=asyncio.run(run_one(
        [exposed()],db=db,notifier=notifier,
    ))
    assert result.critical_latched
    assert result.incident_pending==1
    assert db.events[0]["delivered_at"] is None
    assert db.events[0]["attempts"]==1
    assert result.discord_delivered==0


def test_network_failure_does_not_suppress_durable_critical_outbox():
    result,db,notifier,logs=asyncio.run(run_one([
        RuntimeError("SECRET_MEXC_API"),
    ]))
    assert result.status=="OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    assert result.critical_latched
    assert len(db.events)==1
    assert "SECRET" not in logs[0]


def test_preexisting_latch_stays_blocked_on_healthy_restoration():
    db=FakeConnection()
    db.latch=True
    result,db,notifier,logs=asyncio.run(run_one([flat()],db=db))
    assert result.account_flat_two_get
    assert result.critical_latched is True
    assert result.entry_allowed is False


@pytest.mark.parametrize("detail",[
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_429_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_5XX_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_TIMEOUT_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_NETWORK_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_API_RATE_LIMIT_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_API_SERVER_HALT",
    "V40_GUARDIAN_HEDGE_POSITION_MODE_HTTP_429_HALT",
    "V40_GUARDIAN_HEDGE_POSITION_MODE_API_RATE_LIMIT_HALT",
])
def test_transient_exchange_failure_blocks_without_latch_and_recovers(detail):
    transient=V40CanaryGuardianHeartbeat(detail)
    result,db,notifier,logs=asyncio.run(run_one([transient],max_cycles=1))
    assert result.status=="OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    assert result.observer_detail==detail
    assert result.operational_recovery_status=="DEGRADED_EXCHANGE_CONNECTIVITY"
    assert result.critical_latched is False
    assert result.entry_allowed is False
    assert db.events==[]

    db2=FakeConnection()
    recovered,db2,_,_=asyncio.run(run_one([transient,flat()],db=db2))
    assert recovered.status=="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    assert recovered.operational_recovery_status=="HEALTHY_NO_LATCH"
    assert recovered.critical_latched is False
    assert all(event["severity"]=="warning" for event in db2.events)


@pytest.mark.parametrize("detail",[
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_HTTP_400_HALT",
    "V40_GUARDIAN_INVENTORY_FIRST_STOPS_SCHEMA_HALT",
    "V40_GUARDIAN_HEDGE_POSITION_MODE_HTTP_403_HALT",
    "V40_GUARDIAN_INDEPENDENT_DB_OR_VENUE_GET_FAILED_HALT",
])
def test_non_transient_observer_class_still_latches_critical(detail):
    result,db,notifier,logs=asyncio.run(run_one([
        V40CanaryGuardianHeartbeat(detail),
    ]))
    assert result.critical_latched is True
    assert db.events and db.events[0]["severity"]=="critical"


@pytest.mark.parametrize("changes",[
    {"T100_EXECUTION_MODE":"live"},
    {"T100_V40_GUARDIAN_DURABLE_ALERTS_ENABLED":"false"},
    {"T100_V40_GUARDIAN_INCIDENT_DB_DSN":""},
    {"T100_V40_GUARDIAN_INCIDENT_DB_CA_FILE":""},
    {"T100_V40_GUARDIAN_DISCORD_WEBHOOK_URL":"http://discord.com"},
    {"T100_V40_GUARDIAN_DISCORD_WEBHOOK_URL":"https://evil.net/api/webhooks/12345/token"},
    {"T100_V40_CANARY_GUARDIAN_INTERVAL_SECONDS":"1"},
    {"T100_V40_GUARDIAN_INCIDENT_DB_DSN":"postgresql://same"},
])
def test_durable_security_configuration_is_explicit_and_fail_closed(changes):
    if changes.get("T100_V40_GUARDIAN_INCIDENT_DB_DSN")=="postgresql://same":
        changes={**changes,"T100_V40_EXECUTOR_RUNTIME_DSN":"postgresql://same"}
    with pytest.raises(Exception):
        m.config(env(**changes))


def test_fixed_namespace_does_not_depend_on_secret_api_key_hash():
    assert len(m.SCOPE)==64
    assert m.SCOPE!=ENV["T100_V40_GUARDIAN_READONLY_API_KEY"]
    assert m.config(env())[3]==5



def owned_cross():
    return V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_ONE_OWNED_CROSS_SHORT_NATIVE_SL_OBSERVED_NONAUTHORIZING",
        monitored_account_flat=False,
        inventory_two_signed_get_bookends=True,
        hedge_mode_verified=True,
        incident_alert=False,
        ledger_provenance_verified=True,
        single_owned_cross_native_sl_verified=True,
    )


def test_durable_guardian_accepts_only_independently_recovered_owned_cross():
    result,db,notifier,logs=asyncio.run(run_one([
        flat(),owned_cross(),owned_cross(),
    ]))
    assert result.status=="OBSERVER_V40_CANARY_OWNED_CROSS_NATIVE_MARKET_SL"
    assert result.account_flat_two_get is False
    assert result.owned_cross_native_sl_observed is True
    assert result.critical_latched is False
    assert result.incident_pending==0
    assert db.revision==3
    # The existing durable outbox also emits a WARNING on a status
    # transition (flat -> protected), even without a critical alert.
    assert all(item[3]=="warning" for item in notifier.sent)
    assert not any(item[3]=="critical" for item in notifier.sent)
    assert result.live_authorization is False and result.mexc_posts==0


def test_durable_guardian_maps_logical_lifecycle_to_noncritical_outbox():
    logical=V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_LOGICAL_LIFECYCLE_RECONCILED_NONAUTHORIZING",
        monitored_account_flat=False,inventory_two_signed_get_bookends=True,
        hedge_mode_verified=True,ledger_provenance_verified=True,
        incident_alert=False,owned_cross_positions_count=2,
        all_owned_cross_native_market_sl_verified=True,
    )
    result,db,notifier,logs=asyncio.run(run_one([logical]))
    assert result.status=="OBSERVER_V40_LOGICAL_LIFECYCLE_RECONCILED"
    assert result.logical_lifecycle_observed is True
    assert result.owned_cross_positions_count==2
    assert result.critical_latched is False
    assert result.live_authorization is False and result.mexc_posts==0


def test_fake_protected_claim_without_ledger_or_native_stop_becomes_critical():
    for override in (
        dict(ledger_provenance_verified=False),
        dict(single_owned_cross_native_sl_verified=False),
        dict(hedge_mode_verified=False),
        dict(incident_alert=True),
        dict(mexc_posts=1),
    ):
        from dataclasses import replace
        forged=replace(owned_cross(),**override)
        result,db,notifier,logs=asyncio.run(run_one([forged]))
        assert result.status=="OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
        assert result.critical_latched
        assert result.incident_pending==0
        assert result.owned_cross_native_sl_observed is False
        assert len(db.events)==1


def test_live_canary_guardian_requires_distinct_checkpoint_select_role():
    options=env(
        T100_V40_GUARDIAN_CROSS_PROTECTION_REQUIRED="true",
    )
    with pytest.raises(m.V40DurableGuardianHalted):
        m.config(options)
    options["T100_V40_GUARDIAN_LEDGER_READONLY_DSN"]=(
        "postgresql://guardian-readonly@fake/v40"
    )
    options["T100_V40_GUARDIAN_LEDGER_CA_FILE"]="/etc/ssl/certs/ca.pem"
    assert m.config(options)[3]==5
    for same in (
        options["T100_V40_GUARDIAN_INCIDENT_DB_DSN"],
        "postgresql://source@fake/v40",
    ):
        bad={
            **options,
            "T100_V40_GUARDIAN_LEDGER_READONLY_DSN":same,
            "T100_V40_SIGNAL_READER_DSN":"postgresql://source@fake/v40",
        }
        with pytest.raises(m.V40DurableGuardianHalted):
            m.config(bad)


def test_redacted_startup_reason_is_specific_without_leaking_secrets():
    from app.t100_v40_canary_account_guardian import V40CanaryGuardianHalted
    for error in (
        V40CanaryGuardianHalted(
            "V40_GUARDIAN_READONLY_CREDENTIALS_MISSING"
        ),
        m.V40DurableGuardianHalted(
            "V40_CROSS_OWNED_GUARDIAN_DISTINCT_READONLY_LEDGER_REQUIRED"
        ),
        m.V40DurableGuardianHalted(
            "V40_DURABLE_DATABASE_CONNECT_FAILED_SAFE_HALT"
        ),
    ):
        assert m._redacted_startup_status(error)==str(error)
    for error in (
        RuntimeError("postgresql://user:SECRET@host/db"),
        ValueError("SECRET_DISCORD_WEBHOOK_TOKEN"),
        m.V40DurableGuardianHalted(
            "V40_DURABLE_DATABASE_CONNECT_FAILED_SAFE_HALT:SECRET"
        ),
    ):
        assert m._redacted_startup_status(error)==(
            "V40_DURABLE_GUARDIAN_FAILED_SAFE_HALT"
        )


def test_connection_exception_reports_safe_database_connect_stage():
    async def connection_failure(_dsn,_ca):
        raise RuntimeError("postgresql://name:SUPER_SECRET@host/db")
    with pytest.raises(m.V40DurableGuardianHalted) as e:
        asyncio.run(m.run(
            env(),
            connect=connection_failure,
            observe=lambda _:flat(),
            max_cycles=1,
        ))
    assert str(e.value)=="V40_DURABLE_DATABASE_CONNECT_FAILED_SAFE_HALT"
    assert "SUPER_SECRET" not in str(e.value)


def test_incident_writer_reconnects_once_after_connection_limit():
    import asyncpg
    attempts=[]
    async def limited(_dsn,_ca):
        attempts.append(1)
        if len(attempts)==1:
            raise asyncpg.exceptions.TooManyConnectionsError("role-secret")
        return FakeConnection()
    async def observer(_):
        return flat()
    result=asyncio.run(m.run(env(),connect=limited,observe=observer,max_cycles=1))
    assert result.status=="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    assert attempts==[1,1]


def test_role_failure_reports_secret_free_privilege_stage():
    class WrongRole:
        async def fetchrow(self,_sql):
            raise RuntimeError("PRIVATE_PG_PASSWORD")
        async def close(self):
            pass
    async def connect(_dsn,_ca):
        return WrongRole()
    with pytest.raises(m.V40DurableGuardianHalted) as e:
        asyncio.run(m.run(env(),connect=connect,max_cycles=1))
    assert str(e.value)=="V40_DURABLE_INCIDENT_WRITER_ROLE_FAILED_SAFE_HALT"
    assert "PRIVATE" not in str(e.value)


def test_shared_runtime_is_forbidden_before_any_connection(monkeypatch):
    cfg=env(
        T100_V40_GUARDIAN_REUSE_V40_RUNTIME_DB="true",
        T100_V40_GUARDIAN_SHARED_DB_DSN=(
            "postgresql://restricted:SECRET_PASSWORD@private.invalid/mexc_exhaustion"
        ),
        T100_V40_GUARDIAN_CROSS_PROTECTION_REQUIRED="true",
    )
    async def get_connection(_dsn,_ca):
        raise AssertionError("shared runtime must not be contacted")
    with pytest.raises(m.V40DurableGuardianHalted) as e:
        asyncio.run(m.run(cfg,connect=get_connection,max_cycles=1))
    assert str(e.value)=="V40_DURABLE_SHARED_RUNTIME_DB_FORBIDDEN"
    assert "SECRET_PASSWORD" not in str(e.value)
    assert m._redacted_startup_status(e.value)==str(e.value)


def test_guardian_status_reports_only_fixed_safe_observer_details():
    bad=V40CanaryGuardianHeartbeat(
        "https://discord.com/api/webhooks/123456789012345678/SECRET_PATH"
    )
    assert m._safe_observer_detail(bad)==(
        "V40_GUARDIAN_UNCLASSIFIED_OBSERVER_HALT"
    )
    assert m._safe_observer_detail(object())==(
        "V40_GUARDIAN_UNCLASSIFIED_OBSERVER_HALT"
    )
    assert m._safe_observer_detail(flat())==flat().status


def test_latched_status_explains_observer_stage_without_secret():
    inner=V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_INDEPENDENT_DB_OR_VENUE_GET_FAILED_HALT"
    )
    result,db,notifier,logs=asyncio.run(run_one([inner]))
    assert result.status=="OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    assert result.observer_detail==inner.status
    assert result.critical_latched is True
    assert result.guardian_outbox_committed is True
    assert result.entry_allowed is False and result.live_authorization is False
    assert json.loads(logs[0])["observer_detail"]==inner.status


def test_diagnostic_snapshot_codes_are_bounded_not_secret_bearing():
    good=V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_SNAPSHOT_FLAT_HISTORY_REQUIRES_CLOSED_LEDGER_AUDIT_HALT"
    )
    assert m._safe_observer_detail(good)==good.status
    bad=V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_SNAPSHOT_PRIVATE_KEY_SECRET_HALT"
    )
    assert m._safe_observer_detail(bad)==(
        "V40_GUARDIAN_UNCLASSIFIED_OBSERVER_HALT"
    )


def test_diagnostic_inventory_certificate_reason_is_bounded():
    good=V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_INVENTORY_POSITION_MARGIN_WITNESS_MISSING_HALT"
    )
    assert m._safe_observer_detail(good)==good.status
    bad=V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_INVENTORY_SECRET_API_PASSWORD_HALT"
    )
    assert m._safe_observer_detail(bad)==(
        "V40_GUARDIAN_UNCLASSIFIED_OBSERVER_HALT"
    )


def test_diagnostic_transport_stage_is_fixed_whitelist():
    good=V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_INVENTORY_STAGE_OPEN_ORDER_COUNTS_HALT"
    )
    assert m._safe_observer_detail(good)==good.status
    bad=V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_INVENTORY_STAGE_PASSWORD_SECRET_HALT"
    )
    assert m._safe_observer_detail(bad)==(
        "V40_GUARDIAN_UNCLASSIFIED_OBSERVER_HALT"
    )


def test_sticky_latch_keeps_get_monitoring_when_current_account_is_safe():
    db=FakeConnection()
    db.latch=True
    result,db,notifier,logs=asyncio.run(run_one(
        [flat(),flat(),flat()],db=db,
    ))
    assert db.revision==3
    assert len(logs)==3
    assert result.account_flat_two_get is True
    assert result.critical_latched is True
    assert result.guardian_outbox_committed is True
    assert result.entry_allowed is False and result.live_authorization is False


def test_sticky_latch_keeps_monitoring_after_new_unsafe_observation():
    db=FakeConnection()
    db.latch=True
    result,db,notifier,logs=asyncio.run(run_one(
        [flat(),exposed(),flat()],db=db,
    ))
    # Durable critical state is preserved, but no intentional worker exit
    # or restart storm discards subsequent signed-GET observations.
    assert db.revision==3
    assert len(logs)==3
    assert any("OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER" in x for x in logs)
    assert result.critical_latched is True
    assert result.status=="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    assert result.entry_allowed is False
    assert result.live_authorization is False


def test_repeated_current_invalid_tag_state_stays_latched_and_is_monitored():
    db=FakeConnection()
    result,db,notifier,logs=asyncio.run(run_one(
        [exposed(),exposed(),flat()],db=db,
    ))
    assert db.revision==3
    assert len(logs)==3
    assert sum("OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER" in x
               for x in logs)==2
    assert result.status=="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    assert result.critical_latched is True
    assert result.account_flat_two_get is True
    assert not result.entry_allowed and not result.live_authorization
    assert result.mexc_posts==0 and result.trading_database_writes==0
    assert notifier.sent  # durable incident not suppressed


def test_waits_for_exclusive_guardian_lock_handoff_before_any_get():
    class Handoff(FakeConnection):
        def __init__(self):
            super().__init__()
            self.handoff_attempts=0
        async def fetchval(self,sql,*args):
            if "pg_try_advisory_lock" in sql:
                self.handoff_attempts+=1
                return self.handoff_attempts>=3
            return await super().fetchval(sql,*args)
    db=Handoff()
    result,db,notifier,logs=asyncio.run(run_one([flat()],db=db))
    assert db.handoff_attempts==3
    assert db.revision==1
    assert len(logs)==1
    assert result.status=="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    assert result.entry_allowed is False and result.mexc_posts==0


def test_foreign_singleton_remains_fail_closed_never_observes_or_writes():
    class Locked(FakeConnection):
        def __init__(self):
            super().__init__()
            self.handoff_attempts=0
        async def fetchval(self,sql,*args):
            if "pg_try_advisory_lock" in sql:
                self.handoff_attempts+=1
                return False
            return await super().fetchval(sql,*args)
    db=Locked()
    async def conn(_dsn,_ca):return db
    async def obs(_env):raise AssertionError("MEXC SHOULD NEVER BE CALLED")
    async def sleep(_seconds):pass
    with pytest.raises(m.V40DurableGuardianHalted) as e:
        asyncio.run(m.run(
            env(),connect=conn,observe=obs,pause=sleep,max_cycles=1,
        ))
    assert str(e.value)=="V40_DURABLE_INCIDENT_SINGLETON_FAILED_SAFE_HALT"
    assert db.handoff_attempts==60
    assert db.revision==0
    assert db.closed



def test_explicit_reviewed_generation_starts_flat_without_touching_legacy(monkeypatch):
    import app.t100_v40_guardian_recovery_004 as reviewed
    logs=[]
    db=FakeConnection()
    called=[]
    async def select(_connection,*,env,observe,pause):
        called.append("AUDITED_LEGACY_AND_DOUBLE_GET_PREFLIGHT")
        return reviewed.RECOVERY_SCOPE_004,"NEW_RECOVERY_004_AFTER_FOUR_GENERATIONS_AND_DOUBLE_SIGNED_GET"
    async def connect(_dsn,_ca):
        return db
    async def observe(_env):
        return flat()
    monkeypatch.setattr(reviewed,"select_fourth_reviewed_scope",select)
    result=asyncio.run(m.run(
        env(T100_V40_GUARDIAN_AUDITED_ROLLOVER="true"),
        connect=connect,observe=observe,max_cycles=1,emit=logs.append,
        notifier_factory=lambda *_args,**_kwargs:FakeNotifier(HOOK),
    ))
    assert called==["AUDITED_LEGACY_AND_DOUBLE_GET_PREFLIGHT"]
    assert result.status=="OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    assert result.critical_latched is False
    assert result.entry_allowed is False
    assert result.live_authorization is False
    assert result.mexc_posts==0
    first=json.loads(logs[0])
    assert first["status"]=="V40_AUDITED_GUARDIAN_REVIEWED_SCOPE_ACTIVE"
    assert first["old_latch_untouched"] is True
    assert first["live_authorization"] is False



def _fenced_pending_heartbeat(*,certified=True):
    return V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_FENCED_STAGED_FLAT_NONAUTHORIZING",
        monitored_account_flat=True,
        inventory_two_signed_get_bookends=True,
        hedge_mode_verified=True,
        ledger_provenance_verified=True,
        fenced_staged_guardian_verified=certified,
        incident_alert=False,
    )


def test_verified_fenced_pending_heartbeat_not_false_critical_and_never_authorizes():
    report,db,_,_=asyncio.run(run_one([
        _fenced_pending_heartbeat(),
    ]))
    assert report.status=="OBSERVER_V40_CANARY_FENCED_STAGED_FLAT_NONAUTHORIZING"
    assert report.critical_latched is False
    assert report.account_flat_two_get is False
    assert report.entry_allowed is False and report.live_authorization is False


def test_unverified_fenced_claim_still_generates_durable_critical():
    report,db,_,_=asyncio.run(run_one([
        _fenced_pending_heartbeat(certified=False),
    ]))
    assert report.status=="OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    assert report.critical_latched is True
    assert report.entry_allowed is False


@pytest.mark.parametrize("snapshot_status", [
    "FLAT_HISTORY_ARCHIVED_AUDIT_UNAVAILABLE",
    "FLAT_HISTORY_ARCHIVED_CLOSE_FINALITY_UNVERIFIED",
    "FLAT_RETAINED_NONTRADE_ARCHIVE_UNVERIFIED",
    "FLAT_REVIEWED_ABORT_NOT_CERTIFIED_NO_AUTHORIZATION",
    "FLAT_TAG756_RETAINED_NONTRADE_WITH_STAGED_UNVERIFIED",
])
def test_archival_diagnostic_details_do_not_clear_guardian_halt(snapshot_status):
    inner = V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_SNAPSHOT_" + snapshot_status + "_HALT"
    )
    assert m._safe_observer_detail(inner) == inner.status
    result, _, _, logs = asyncio.run(run_one([inner]))
    assert result.status == "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    assert result.observer_detail == inner.status
    assert result.critical_latched is True
    assert result.entry_allowed is False and result.live_authorization is False
    assert json.loads(logs[0])["observer_detail"] == inner.status


@pytest.mark.parametrize("changes,expected", [
    ({}, True),
    ({"verified": False}, False),
    ({"claim_and_guardian_archives_intact": False}, False),
    ({"epoch_current": False}, False),
    ({"live_execution_activated": True}, False),
    ({"live_authorization": True}, False),
    ({"entry_allowed": True}, False),
    ({"mexc_posts": 1}, False),
    ({"database_writes": 1}, False),
])
def test_independent_retirement_diagnostic_preserves_historical_halt(
    monkeypatch, changes, expected,
):
    from app.t100_v40_guardian_account_and_owned import _historical_finality_halt
    from app.t100_v40_guardian_ledger_reader import PostgresV40GuardianLedgerReader

    async def proof(self):
        return dict(
            status="V40_EUL789_RETIREMENT_CONSISTENCY_VERIFIED_NONAUTHORIZING",
            verified=True, claim_and_guardian_archives_intact=True,
            epoch_current=True, live_execution_activated=False,
            entry_allowed=False, live_authorization=False,
            mexc_posts=0, database_writes=0,
        ) | changes

    monkeypatch.setattr(
        PostgresV40GuardianLedgerReader, "audit_eul789_retirement_consistency", proof,
    )
    heartbeat = asyncio.run(
        _historical_finality_halt(PostgresV40GuardianLedgerReader(object()))
    )
    assert heartbeat.legacy_retirement_archive_verified is expected
    assert heartbeat.incident_alert is True
    assert heartbeat.ledger_provenance_verified is False
    assert heartbeat.monitored_account_flat is False
    assert heartbeat.entry_allowed is heartbeat.live_authorization is False
    result, _, _, logs = asyncio.run(run_one([heartbeat]))
    assert result.status == "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    assert result.critical_latched is True
    assert result.account_flat_two_get is False
    assert result.legacy_retirement_archive_verified is expected
    assert json.loads(logs[0])["legacy_retirement_archive_verified"] is expected


def test_transient_heartbeat_retries_with_fresh_attempts_and_capped_backoff():
    import asyncpg
    from app.t100_v40_guardian_db_resilience import retry_transient_db_call
    attempts=[]
    delays=[]
    async def factory():
        attempts.append(len(attempts)+1)
        if len(attempts)<3:
            return V40CanaryGuardianHeartbeat(
                "V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT"
            )
        return flat()
    async def pause(seconds):
        delays.append(seconds)
    result=asyncio.run(retry_transient_db_call(factory,retries=3,pause=pause))
    assert result.status==flat().status
    assert attempts==[1,2,3] and delays==[0.5,1.0]


def test_connection_exception_retries_once_but_permission_never_retries():
    import asyncpg
    from app.t100_v40_guardian_db_resilience import retry_transient_db_call
    attempts=[]
    async def transient():
        attempts.append("transient")
        if len(attempts)==1:
            raise asyncpg.exceptions.TooManyConnectionsError("secret-role-name")
        return object()
    result=asyncio.run(retry_transient_db_call(transient,retries=2,pause=lambda _:asyncio.sleep(0)))
    assert type(result) is object and attempts==["transient","transient"]

    denied=[]
    async def permission():
        denied.append(1)
        raise asyncpg.exceptions.InsufficientPrivilegeError("secret-grant")
    with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
        asyncio.run(retry_transient_db_call(permission,retries=3,pause=lambda _:asyncio.sleep(0)))
    assert denied==[1]


def test_invalid_retry_count_and_shared_observer_mode_fail_before_io():
    from app.t100_v40_guardian_db_resilience import retry_count
    with pytest.raises(ValueError,match="RETRY_CONFIG_INVALID"):
        retry_count({"T100_V40_GUARDIAN_DB_TRANSIENT_RETRIES":"99"})
    from app.t100_v40_guardian_account_and_owned import observe_v40_account_and_owned_network
    result=asyncio.run(observe_v40_account_and_owned_network({
        **ENV,"T100_V40_GUARDIAN_REUSE_V40_RUNTIME_DB":"true",
    }))
    assert result.status=="V40_GUARDIAN_SHARED_RUNTIME_DB_FORBIDDEN"


def test_retirement_diagnostic_reader_substitution_is_rejected():
    from app.t100_v40_guardian_account_and_owned import _historical_finality_halt
    heartbeat = asyncio.run(_historical_finality_halt(object()))
    assert heartbeat.legacy_retirement_archive_verified is False
    assert heartbeat.incident_alert is True


@pytest.mark.parametrize("uid_bound", [True, False])
def test_scope013_selection_precedes_012_and_preserves_normal_gate(monkeypatch, uid_bound):
    from dataclasses import replace
    from app import t100_v40_guardian_recovery_012 as r12
    from app import t100_v40_guardian_recovery_013 as r13

    calls=[]
    db=FakeConnection()
    logs=[]
    async def select13(_connection,*,env,observe,pause):
        calls.append("013")
        return r13.RECOVERY_SCOPE_013,"EXISTING_RECOVERY_013_SCOPE_STICKY"
    async def select12(_connection,*,env,observe,pause):
        calls.append("012")
        raise AssertionError("013 approval must select the newest scope first")
    async def connect(_dsn,_ca):
        return db
    async def observe(_env):
        return replace(flat(), account_uid_bound=uid_bound)
    monkeypatch.setattr(r13,"select_thirteenth_reviewed_scope",select13)
    monkeypatch.setattr(r12,"select_twelfth_reviewed_scope",select12)
    result=asyncio.run(m.run(
        env(
            T100_V40_GUARDIAN_AUDITED_ROLLOVER="true",
            T100_V40_GUARDIAN_RECOVERY_012_OPERATOR_APPROVED="true",
            T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED="true",
        ),
        connect=connect,observe=observe,max_cycles=1,emit=logs.append,
        notifier_factory=lambda *_args,**_kwargs:FakeNotifier(HOOK),
    ))
    assert calls==["013"]
    assert result.status==(
        "OBSERVER_V40_CANARY_FLAT_DOUBLE_GET" if uid_bound else
        "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    )
    assert result.critical_latched is (not uid_bound)
    if not uid_bound:
        assert result.observer_detail=="V40_GUARDIAN_CURRENT_ACCOUNT_UID_UNVERIFIED_HALT"
        assert db.events[0]["severity"]=="critical"
    assert result.entry_allowed is result.live_authorization is False
    assert result.mexc_posts==result.trading_database_writes==0
    first=json.loads(logs[0])
    assert first["status"]=="V40_AUDITED_GUARDIAN_REVIEWED_SCOPE_ACTIVE"
    assert first["reviewed_reason"]=="EXISTING_RECOVERY_013_SCOPE_STICKY"
    assert first["old_latch_untouched"] is True


@pytest.mark.parametrize("uid_bound", [True, False])
def test_scope014_selection_precedes_013_and_preserves_uid_gate(monkeypatch, uid_bound):
    from dataclasses import replace
    from app import t100_v40_guardian_recovery_013 as r13
    from app import t100_v40_guardian_recovery_014 as r14

    calls = []
    db = FakeConnection()
    logs = []

    async def select14(_connection, *, env, observe, pause):
        calls.append("014")
        return (
            r14.RECOVERY_SCOPE_014,
            "EXISTING_RECOVERY_014_SCOPE_STICKY",
        )

    async def select13(_connection, *, env, observe, pause):
        calls.append("013")
        raise AssertionError("014 approval must select the newest scope first")

    async def connect(_dsn, _ca):
        return db

    async def observe(_env):
        return replace(flat(), account_uid_bound=uid_bound)

    monkeypatch.setattr(r14, "select_fourteenth_reviewed_scope", select14)
    monkeypatch.setattr(r13, "select_thirteenth_reviewed_scope", select13)
    result = asyncio.run(m.run(
        env(
            T100_V40_GUARDIAN_AUDITED_ROLLOVER="true",
            T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED="true",
            T100_V40_GUARDIAN_RECOVERY_014_OPERATOR_APPROVED="true",
        ),
        connect=connect, observe=observe, max_cycles=1, emit=logs.append,
        notifier_factory=lambda *_args, **_kwargs: FakeNotifier(HOOK),
    ))
    assert calls == ["014"]
    assert result.status == (
        "OBSERVER_V40_CANARY_FLAT_DOUBLE_GET" if uid_bound else
        "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    )
    assert result.critical_latched is (not uid_bound)
    if not uid_bound:
        assert result.observer_detail == (
            "V40_GUARDIAN_CURRENT_ACCOUNT_UID_UNVERIFIED_HALT"
        )
        assert db.events[0]["severity"] == "critical"
    assert result.entry_allowed is result.live_authorization is False
    assert result.mexc_posts == result.trading_database_writes == 0
    first = json.loads(logs[0])
    assert first["status"] == "V40_AUDITED_GUARDIAN_REVIEWED_SCOPE_ACTIVE"
    assert first["reviewed_reason"] == "EXISTING_RECOVERY_014_SCOPE_STICKY"
    assert first["old_latch_untouched"] is True


@pytest.mark.parametrize("uid_bound", [True, False])
def test_scope015_selection_precedes_014_and_preserves_uid_gate(monkeypatch, uid_bound):
    from dataclasses import replace
    from app import t100_v40_guardian_recovery_014 as r14
    from app import t100_v40_guardian_recovery_015 as r15

    calls = []
    db = FakeConnection()
    logs = []

    async def select15(_connection, *, env, observe, pause):
        calls.append("015")
        return (
            r15.RECOVERY_SCOPE_015,
            "EXISTING_RECOVERY_015_SCOPE_STICKY",
        )

    async def select14(_connection, *, env, observe, pause):
        calls.append("014")
        raise AssertionError("015 approval must select the newest scope first")

    async def connect(_dsn, _ca):
        return db

    async def observe(_env):
        return replace(flat(), account_uid_bound=uid_bound, ledger_provenance_verified=True)

    monkeypatch.setattr(r15, "select_fifteenth_reviewed_scope", select15)
    monkeypatch.setattr(r14, "select_fourteenth_reviewed_scope", select14)
    result = asyncio.run(m.run(
        env(
            T100_V40_GUARDIAN_AUDITED_ROLLOVER="true",
            T100_V40_GUARDIAN_RECOVERY_014_OPERATOR_APPROVED="true",
            T100_V40_GUARDIAN_RECOVERY_015_OPERATOR_APPROVED="true",
        ),
        connect=connect, observe=observe, max_cycles=1, emit=logs.append,
        notifier_factory=lambda *_args, **_kwargs: FakeNotifier(HOOK),
    ))
    assert calls == ["015"]
    assert result.status == (
        "OBSERVER_V40_CURRENT_HEALTH_RECHECK_REQUIRED" if uid_bound else
        "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    )
    assert result.critical_latched is (not uid_bound)
    assert result.persistent_latch_enforced is False
    assert result.current_health_verified is False
    if not uid_bound:
        assert result.observer_detail == (
            "V40_GUARDIAN_CURRENT_ACCOUNT_UID_UNVERIFIED_HALT"
        )
        assert db.events[0]["severity"] == "critical"
    assert result.entry_allowed is result.live_authorization is False
    assert result.mexc_posts == result.trading_database_writes == 0
    first = json.loads(logs[0])
    assert first["status"] == "V40_AUDITED_GUARDIAN_REVIEWED_SCOPE_ACTIVE"
    assert first["reviewed_reason"] == "EXISTING_RECOVERY_015_SCOPE_STICKY"
    assert first["old_latch_untouched"] is True


def test_scope013_safe_halt_code_is_preserved_without_secrets(monkeypatch):
    from app import t100_v40_guardian_recovery_013 as r13

    db=FakeConnection()
    async def select13(_connection,*,env,observe,pause):
        raise r13.V40GuardianRecovery013Halted(
            "V40_RECOVERY_013_HISTORICAL_REVIEW_INCOMPLETE"
        )
    async def connect(_dsn,_ca):
        return db
    monkeypatch.setattr(r13,"select_thirteenth_reviewed_scope",select13)
    with pytest.raises(m.V40DurableGuardianHalted) as error:
        asyncio.run(m.run(
            env(
                T100_V40_GUARDIAN_AUDITED_ROLLOVER="true",
                T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED="true",
            ),
            connect=connect,observe=lambda _:flat(),max_cycles=1,
            notifier_factory=lambda *_args,**_kwargs:FakeNotifier(HOOK),
        ))
    assert str(error.value)=="V40_RECOVERY_013_HISTORICAL_REVIEW_INCOMPLETE"
    assert m._redacted_startup_status(error.value)==str(error.value)
    assert db.revision==0 and db.closed is True


@pytest.mark.parametrize("protected", [False, True])
def test_scope013_uid_loss_after_healthy_observation_latches_even_after_restoration(
    monkeypatch, protected,
):
    from dataclasses import replace
    from app import t100_v40_guardian_recovery_013 as r13

    db = FakeConnection()
    logs = []
    good = replace(owned_cross() if protected else flat(), account_uid_bound=True)
    readings = iter([good, replace(good, account_uid_bound=False), good])

    async def select13(_connection, *, env, observe, pause):
        return r13.RECOVERY_SCOPE_013, "EXISTING_RECOVERY_013_SCOPE_STICKY"

    async def connect(_dsn, _ca):
        return db

    async def observe(_env):
        return next(readings)

    async def pause(_seconds):
        pass

    monkeypatch.setattr(r13, "select_thirteenth_reviewed_scope", select13)
    result = asyncio.run(m.run(
        env(
            T100_V40_GUARDIAN_AUDITED_ROLLOVER="true",
            T100_V40_GUARDIAN_RECOVERY_013_OPERATOR_APPROVED="true",
        ),
        connect=connect, observe=observe, pause=pause, max_cycles=3,
        emit=logs.append,
        notifier_factory=lambda *_args, **_kwargs: FakeNotifier(HOOK),
    ))
    reports = [json.loads(line) for line in logs[1:]]
    assert [r["critical_latched"] for r in reports] == [False, True, True]
    assert reports[1]["observer_detail"] == "V40_GUARDIAN_CURRENT_ACCOUNT_UID_UNVERIFIED_HALT"
    assert reports[1]["status"] == "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    assert result.critical_latched is True
    assert result.entry_allowed is result.live_authorization is False
    assert result.mexc_posts == 0



@pytest.mark.parametrize("protected", [False, True])
@pytest.mark.parametrize("prior_latch", [False, True])
def test_reviewed_uid_read_outage_recovers_without_erasing_critical_history(
    monkeypatch, protected, prior_latch,
):
    from dataclasses import replace
    from app import t100_v40_guardian_recovery_015 as r15

    db = FakeConnection()
    db.latch = prior_latch
    logs = []
    good = replace(owned_cross() if protected else flat(), account_uid_bound=True,
                   ledger_provenance_verified=True)
    degraded = replace(good, account_uid_bound=False, account_uid_read_transient=True)
    readings = iter([good, good, degraded, good, good])

    async def select15(_connection, *, env, observe, pause):
        return r15.RECOVERY_SCOPE_015, "EXISTING_RECOVERY_015_SCOPE_STICKY"

    async def connect(_dsn, _ca):
        return db

    async def observe(_env):
        return next(readings)

    async def pause(_seconds):
        pass

    monkeypatch.setattr(r15, "select_fifteenth_reviewed_scope", select15)
    result = asyncio.run(m.run(
        env(T100_V40_GUARDIAN_AUDITED_ROLLOVER="true",
            T100_V40_GUARDIAN_RECOVERY_015_OPERATOR_APPROVED="true"),
        connect=connect, observe=observe, pause=pause, max_cycles=5,
        emit=logs.append,
        notifier_factory=lambda *_args, **_kwargs: FakeNotifier(HOOK),
    ))
    reports = [json.loads(line) for line in logs[1:]]
    assert [r["critical_latched"] for r in reports] == [prior_latch]*5
    assert [r["current_health_verified"] for r in reports] == [False, True, False, False, True]
    assert all(not r["persistent_latch_enforced"] for r in reports)
    assert reports[2]["observer_detail"] == "V40_GUARDIAN_CURRENT_ACCOUNT_UID_TRANSIENT_READ_HALT"
    assert reports[2]["status"] == "OBSERVER_V40_CANARY_SIGNED_GET_OR_ACCOUNT_INVALID"
    assert reports[2]["operational_recovery_status"] == "DEGRADED_EXCHANGE_CONNECTIVITY"
    assert not reports[2]["account_flat_two_get"]
    assert not reports[2]["owned_cross_native_sl_observed"]
    assert all(not r["live_authorization"] and not r["entry_allowed"] for r in reports)
    assert result.critical_latched is prior_latch
    assert result.mexc_posts == 0
    assert all(event["severity"] == "warning" for event in db.events)


def test_transient_uid_cannot_mask_independent_unowned_exposure():
    from dataclasses import replace
    result, db, _, _ = asyncio.run(run_one([
        replace(exposed(), account_uid_read_transient=True),
    ]))
    assert result.critical_latched
    assert result.status == "OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER"



def test_current_health_confirmation_resets_on_any_unhealthy_observation_and_time_gap():
    from app.t100_v40_guardian_current_health import (
        CurrentHealthConfirmation, CURRENT_FLAT, RECHECK,
    )
    raw = "OBSERVER_V40_CANARY_FLAT_DOUBLE_GET"
    c = CurrentHealthConfirmation()
    assert c.observe(raw, healthy=True, now=1) == RECHECK
    assert c.observe(raw, healthy=True, now=11) == CURRENT_FLAT
    assert c.observe("OBSERVER_BAD", healthy=False, now=12) == "OBSERVER_BAD"
    assert c.observe(raw, healthy=True, now=13) == RECHECK
    assert c.observe(raw, healthy=True, now=44) == RECHECK
    assert c.observe(raw, healthy=True, now=53) == CURRENT_FLAT
    c.reset()
    assert c.observe(raw, healthy=True, now=54) == RECHECK


@pytest.mark.parametrize("failures", [1, 2, 3])
def test_current_scope_inventory_instability_warns_then_escalates_and_recovers(monkeypatch, failures):
    from dataclasses import replace
    from app import t100_v40_guardian_recovery_015 as r15
    from app.t100_v40_guardian_current_health import CURRENT_FLAT, RECHECK

    db = FakeConnection()
    logs = []
    notifier = FakeNotifier(HOOK)
    good = replace(flat(), account_uid_bound=True, ledger_provenance_verified=True)
    unstable = m.V40CanaryGuardianHeartbeat(
        "V40_GUARDIAN_LOGICAL_INVENTORY_UNSTABLE_HALT")
    readings = iter([good, good] + [unstable] * failures + [good, good])

    async def select15(_connection, *, env, observe, pause):
        return r15.RECOVERY_SCOPE_015, "EXISTING_RECOVERY_015_SCOPE_STICKY"

    async def connect(_dsn, _ca):
        return db

    async def observe(_env):
        return next(readings)

    async def pause(_seconds):
        pass

    monkeypatch.setattr(r15, "select_fifteenth_reviewed_scope", select15)
    result = asyncio.run(m.run(
        env(T100_V40_GUARDIAN_AUDITED_ROLLOVER="true",
            T100_V40_GUARDIAN_RECOVERY_015_OPERATOR_APPROVED="true"),
        connect=connect, observe=observe, pause=pause, max_cycles=failures+4,
        emit=logs.append, notifier_factory=lambda *_a, **_kw: notifier,
    ))
    reports = [json.loads(line) for line in logs[1:]]
    assert [r["current_health_verified"] for r in reports] == (
        [False, True] + [False] * failures + [False, True])
    assert [r["status"] for r in reports[-2:]] == [RECHECK, CURRENT_FLAT]
    assert all(not r["live_authorization"] and not r["entry_allowed"] for r in reports)
    assert result.critical_latched is (failures >= 3)
    assert result.mexc_posts == result.trading_database_writes == 0
    assert sum(item[3] == "critical" for item in notifier.sent) == int(failures >= 3)
    assert notifier.sent[-1][3] == "success"
    assert "verification succeeded" in notifier.sent[-1][2]


def test_current_scope_notification_truthful_and_legacy_unchanged():
    from app.t100_live_guardian_incident_outbox import PendingGuardianIncident
    from app.t100_v40_guardian_current_health import CURRENT_STATES, RECHECK

    for code in CURRENT_STATES:
        pending = PendingGuardianIncident(1, code, "warning", 0)
        notice = m._incident_notice(pending, current_policy=True)
        assert notice.severity == ("info" if code == RECHECK else "success")
        assert "Entries remain blocked" not in notice.description
        legacy = m._incident_notice(pending, current_policy=False)
        assert legacy.severity == "warning"
        assert "Entries remain blocked" in legacy.description
    critical = PendingGuardianIncident(2, "OBSERVER_V40_CANARY_NONFLAT_UNKNOWN_OWNER", "critical", 0)
    assert m._incident_notice(critical, current_policy=True).severity == "critical"
