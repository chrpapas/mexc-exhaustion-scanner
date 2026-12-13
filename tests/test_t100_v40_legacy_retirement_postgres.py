"""Disposable-PostgreSQL proof of the EUL789 retirement transaction.

Uses the real migration chain and separated runtime/signal-reader roles. All
venue observations are mocks; no MEXC network, credentials, order POST,
production data, certification or live activation is involved.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import asyncpg
import pytest
import pytest_asyncio

from app.t100_live_four_slot_reservations import ACCOUNT_LOCK_SQL
from app.t100_live_v40_stage2_source import PostgresV40Stage2Source
from app.t100_live_v40_state_gate import assess_v40_unresolved_dispatch_state
from app.t100_v40_eul789_forensic_readonly import ExactOrderObservation, OID, SIGNAL_ID, SYMBOL
from app.t100_v40_guardian_post_gate import PostgresV40GuardianPostGate
from app.t100_v40_guardian_recovery_010 import ACTIVE_REVIEWED_SCOPE
from app.t100_v40_guardian_reviewed_generation import HISTORIC_CRITICAL
from app.t100_v40_legacy_recovery_guard import V40LegacyRecoveryGuard
from app.t100_v40_eul789_forensic_readonly import _canonical,_digest
from app.t100_v40_legacy_retirement import (
    CONFIRM_COMPLETED,
    CONFIRM_NONTRADE,
    STATUS_ALREADY_APPLIED,
    STATUS_APPLIED,
    STATUS_APPLY_REFUSED,
    ACCOUNT_LOCK, apply_eul789_retirement,
    read_eul789_retirement_consistency,
)
from tests.test_t100_v40_eul789_forensic_readonly import Reader, closed_position, deal, order
from tests.v40_app_postgres import OWNER_DSN, provision_full_schema, reset_public_schema, role_pool


def test_retirement_shares_the_established_account_journal_lock():
    assert ACCOUNT_LOCK.replace(" ", "") == ACCOUNT_LOCK_SQL.replace(
        "pg_advisory_xact_lock", "pg_try_advisory_xact_lock",
    ).replace(" ", "")


@pytest_asyncio.fixture
async def pools():
    await provision_full_schema()
    runtime = await role_pool("t100_live_executor_runtime", readonly=False, size=3)
    reader = await role_pool("t100_v40_signal_reader", readonly=True)
    owner = await asyncpg.connect(OWNER_DSN)
    try:
        yield runtime, reader, owner
    finally:
        await owner.close()
        await reader.close()
        await runtime.close()
        await reset_public_schema()


async def seed(runtime, *, guardian=True, lease_expired=True):
    async with runtime.acquire() as conn:
        async with conn.transaction():
            await conn.execute("""
                INSERT INTO public.t100_live_v40_slot_reservations
                (signal_id,symbol,external_oid,modeled_notional_usdt,
                 ledger_sha256,inventory_sha256,snapshot_observed_at,
                 holder_id,fencing_token,state)
                VALUES($1,$2,$3,100,$4,$5,clock_timestamp()-interval '2 hours',
                       'legacy-holder',7,'SUBMITTING')
            """, SIGNAL_ID, SYMBOL, OID, "a" * 64, "b" * 64)
            await conn.execute("""
                INSERT INTO public.t100_live_order_intents
                (signal_id,symbol,external_oid,reference_price,notional_usdt,
                 volume_contracts,stop_price,state)
                VALUES($1,$2,$3,2,100,50,3,'SUBMITTING')
            """, SIGNAL_ID, SYMBOL, OID)
            await conn.execute("""
                INSERT INTO public.t100_live_v40_dispatch_claims
                (signal_id,external_oid,holder_id,fencing_token)
                VALUES($1,$2,'legacy-holder',7)
            """, SIGNAL_ID, OID)
            await conn.execute("""
                INSERT INTO public.t100_live_executor_leases
                (lease_name,holder_id,fencing_token,lease_expires_at)
                VALUES('t100-live-executor','legacy-holder',7,
                       clock_timestamp()+($1::text)::interval)
            """, "-1 hour" if lease_expired else "1 hour")
            if guardian:
                await conn.execute("""
                    INSERT INTO public.t100_guardian_incident_state
                    (scope_sha256,last_status,last_alert,revision,
                     critical_latched,observed_at)
                    VALUES($1,$2,true,1,true,
                           clock_timestamp()-interval '1 hour')
                """, ACTIVE_REVIEWED_SCOPE, HISTORIC_CRITICAL)


def nontrade():
    return Reader(exact=ExactOrderObservation("NOT_FOUND_EXPLICIT"))


def completed(contracts="10"):
    entry = order(5001, deal_vol=contracts, external_oid=OID)
    close = order(5002, side=2, deal_vol=contracts)
    return Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry, close],
        deals={5001: [deal(5001, 1, contracts)], 5002: [deal(5002, 2, contracts)]},
        position_rows=[closed_position(contracts)],
    )


@pytest.mark.asyncio
async def test_nontrade_archives_and_establishes_nonlive_epoch(pools):
    runtime, signal_reader, owner = pools
    await seed(runtime)
    claim_before = await runtime.fetchrow(
        "SELECT * FROM public.t100_live_v40_dispatch_claims WHERE signal_id=$1",
        SIGNAL_ID,
    )
    result = await apply_eul789_retirement(
        pool=runtime, reader=nontrade(), apply_approved=True,
        confirmation=CONFIRM_NONTRADE,
    )
    assert result["status"] == STATUS_APPLIED, result
    retirement = result["retirement"]
    assert retirement["epoch_activated_at"] <= retirement["archived_at"]
    assert retirement["live_execution_activated_at"] is None
    assert retirement["live_execution_authorized"] is False
    assert result["database_writes"] == 10  # 2 transitions + epoch/retirement + 6 archives
    consistency = await read_eul789_retirement_consistency(runtime)
    assert consistency["verified"] is True, consistency
    assert consistency["live_execution_activated"] is False
    assert await runtime.fetchval(
        "SELECT state FROM public.t100_live_v40_slot_reservations WHERE signal_id=$1",
        SIGNAL_ID,
    ) == "RELEASED"
    assert await runtime.fetchval(
        "SELECT state FROM public.t100_live_order_intents WHERE signal_id=$1",
        SIGNAL_ID,
    ) == "REVIEW"
    claim_after = await runtime.fetchrow(
        "SELECT * FROM public.t100_live_v40_dispatch_claims WHERE signal_id=$1",
        SIGNAL_ID,
    )
    assert dict(claim_after) == dict(claim_before)
    assert await runtime.fetchval(
        "SELECT count(*) FROM public.t100_guardian_incident_outbox WHERE scope_sha256=$1",
        ACTIVE_REVIEWED_SCOPE,
    ) == 1
    # The old incident latch is preserved, not reset by archival.
    assert await runtime.fetchval(
        "SELECT critical_latched FROM public.t100_guardian_incident_state WHERE scope_sha256=$1",
        ACTIVE_REVIEWED_SCOPE,
    ) is True
    # Both recovery and dispatch gates accept only the fully verified archive.
    state = await assess_v40_unresolved_dispatch_state(runtime)
    assert state["v40_unresolved_dispatch_state_absent"] is True, state
    legacy = await V40LegacyRecoveryGuard(pool=runtime, client=object()).inspect()
    assert legacy.verified is True, legacy
    assert legacy.status == "V40_LEGACY_RETIRED_ORIGINS_RECONCILED_NONAUTHORIZING"
    # Legacy reconciliation is NOT guardian release evidence: the archived
    # stale/latched active incident still blocks the trader's last-moment gate.
    guardian_gate = await PostgresV40GuardianPostGate(runtime).verify()
    assert guardian_gate.state_verified is False
    assert guardian_gate.status == "V40_GUARDIAN_POST_GATE_LATCH_OR_FRESHNESS_HALT"
    # The source uses the epoch as a replay boundary, not a trading permit.
    batch = await PostgresV40Stage2Source(
        signal_reader, restricted_source_reader=True,
    ).latest_candidates(observed_at=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert batch.replay_boundary_applied is True
    assert batch.epoch_activated_at is not None
    assert batch.entry_allowed is False and batch.live_authorization is False
    # A repeated invocation is read-only idempotent readback.
    repeated = await apply_eul789_retirement(
        pool=runtime, reader=nontrade(), apply_approved=True,
        confirmation=CONFIRM_NONTRADE,
    )
    assert repeated["status"] == STATUS_ALREADY_APPLIED
    assert repeated["database_writes"] == 0
    # Immutable evidence and claims reject even table-owner UPDATE/DELETE.
    for sql in (
        "UPDATE public.t100_live_v40_dispatch_claims SET holder_id='changed' WHERE signal_id=789",
        "DELETE FROM public.t100_v40_legacy_retirement_archives WHERE archive_id=(SELECT min(archive_id) FROM public.t100_v40_legacy_retirement_archives)",
        "UPDATE public.t100_v40_execution_epochs SET live_execution_activated_at=clock_timestamp() WHERE epoch_id=1",
    ):
        with pytest.raises(asyncpg.exceptions.RaiseError):
            async with owner.transaction():
                await owner.execute(sql)


@pytest.mark.asyncio
async def test_completed_trade_records_venue_evidence_not_accounting(pools):
    runtime, _, _ = pools
    await seed(runtime, guardian=False)
    result = await apply_eul789_retirement(
        pool=runtime, reader=completed(), apply_approved=True,
        confirmation=CONFIRM_COMPLETED,
    )
    assert result["status"] == STATUS_APPLIED, result
    assert result["retirement"]["live_execution_activated_at"] is None
    assert await runtime.fetchval(
        "SELECT state FROM public.t100_live_order_intents WHERE signal_id=$1",
        SIGNAL_ID,
    ) == "CLOSED"
    row = await runtime.fetchrow(
        "SELECT accounting_status,opened_contracts,closed_contracts "
        "FROM public.t100_v40_legacy_completed_trade_reconciliations"
    )
    assert row["accounting_status"] == "VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING"
    assert row["opened_contracts"] == row["closed_contracts"] == 10
    legacy = await V40LegacyRecoveryGuard(pool=runtime, client=object()).inspect()
    assert legacy.verified is True, legacy
    assert legacy.status == "V40_LEGACY_RETIRED_ORIGINS_RECONCILED_NONAUTHORIZING"
    assert await read_eul789_retirement_consistency(runtime) == {
        "status": "V40_EUL789_RETIREMENT_CONSISTENCY_VERIFIED_NONAUTHORIZING",
        "verified": True,
        "retirements": 1,
        "epoch_current": True,
        "claim_and_guardian_archives_intact": True,
        "live_execution_activated": False,
        "classification": "PROVEN_COMPLETED_TRADE",
        "accounting_status": "VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING",
        "failure_predicate": None,
        "entry_allowed": False,
        "live_authorization": False,
        "mexc_posts": 0,
        "database_writes": 0,
    }


@pytest.mark.asyncio
async def test_unexpired_lease_rolls_back_every_write(pools):
    runtime, _, _ = pools
    await seed(runtime, lease_expired=False)
    result = await apply_eul789_retirement(
        pool=runtime, reader=nontrade(), apply_approved=True,
        confirmation=CONFIRM_NONTRADE,
    )
    assert result["status"] == STATUS_APPLY_REFUSED
    assert result["reason"] == "EUL789_RETIREMENT_EXECUTOR_LEASE_UNEXPIRED"
    assert result["database_writes"] == 0
    assert result["archived_rows_total"] == 0
    for table in (
        "t100_v40_execution_epochs", "t100_v40_legacy_retirements",
        "t100_v40_legacy_retirement_archives",
    ):
        assert await runtime.fetchval(f"SELECT count(*) FROM public.{table}") == 0
    assert await runtime.fetchval(
        "SELECT state FROM public.t100_live_v40_slot_reservations WHERE signal_id=$1",
        SIGNAL_ID,
    ) == "SUBMITTING"
    assert (await read_eul789_retirement_consistency(runtime))["verified"] is False


@pytest.mark.asyncio
async def test_independent_guardian_retirement_readback_is_select_only(pools):
    from app.t100_v40_guardian_ledger_reader import (
        PostgresV40GuardianLedgerReader, V40_GUARDIAN_READER_ROLE,
    )
    runtime, _, owner = pools
    await seed(runtime)
    result = await apply_eul789_retirement(
        pool=runtime, reader=completed(), apply_approved=True,
        confirmation=CONFIRM_COMPLETED,
    )
    assert result["status"] == STATUS_APPLIED, result
    # The full migration chain grants precisely the independent proof
    # privileges. No test-only GRANT is needed for successful verification.
    guardian = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        audit = PostgresV40GuardianLedgerReader(guardian)
        proof = await audit.audit_eul789_retirement_consistency()
        assert proof["verified"] is True, proof
        assert proof["claim_and_guardian_archives_intact"] is True
        assert proof["live_execution_activated"] is False
        assert proof["entry_allowed"] is proof["live_authorization"] is False
        assert proof["database_writes"] == proof["mexc_posts"] == 0
        assert (await PostgresV40GuardianPostGate(runtime).verify()).state_verified is False
        # Role substitution and any mutation privilege must be rejected.
        assert (await read_eul789_retirement_consistency(
            runtime, guardian_role=True,
        ))["verified"] is False
        assert (await read_eul789_retirement_consistency(guardian))["verified"] is False
        await owner.execute(
            "GRANT UPDATE ON public.t100_v40_legacy_retirements TO "
            + V40_GUARDIAN_READER_ROLE
        )
        assert (await audit.audit_eul789_retirement_consistency())["verified"] is False
        await owner.execute(
            "REVOKE UPDATE ON public.t100_v40_legacy_retirements FROM "
            + V40_GUARDIAN_READER_ROLE
        )
        await owner.execute(
            "REVOKE SELECT ON public.t100_v40_legacy_retirement_archives FROM "
            + V40_GUARDIAN_READER_ROLE
        )
        assert (await audit.audit_eul789_retirement_consistency())["verified"] is False
    finally:
        await guardian.close()


@pytest.mark.asyncio
async def test_production_shaped_retirement_and_tag756_flat_guardian_history(pools):
    """EUL789 venue evidence + TAG756 nontrade need no synthetic accounting."""
    from app.t100_live_four_slot_snapshot_coordinator import FourSlotSnapshotCoordinator
    from app.t100_v40_guardian_ledger_reader import PostgresV40GuardianLedgerReader
    from app.t100_v40_tag756_no_dispatch_abort import (
        ABORT_REASON,EXACT_OID as TAG_OID,SIGNAL_ID as TAG_SIGNAL,SYMBOL as TAG_SYMBOL,
    )
    from tests.test_t100_live_four_slot_snapshot_coordinator import (
        Completeness,Venue,report,
    )

    runtime, _, _ = pools
    await seed(runtime)
    result = await apply_eul789_retirement(
        pool=runtime, reader=completed("125"), apply_approved=True,
        confirmation=CONFIRM_COMPLETED,
    )
    assert result["status"] == STATUS_APPLIED, result
    assert await runtime.fetchval(
        "SELECT opened_contracts FROM "
        "public.t100_v40_legacy_completed_trade_reconciliations"
    ) == 125
    async with runtime.acquire() as conn:
        async with conn.transaction():
            await conn.execute("""
                INSERT INTO public.t100_live_v40_slot_reservations
                (signal_id,symbol,external_oid,modeled_notional_usdt,
                 ledger_sha256,inventory_sha256,snapshot_observed_at,
                 holder_id,fencing_token,state)
                VALUES($1,$2,$3,100,$4,$5,clock_timestamp()-interval '3 hours',
                       'tag-holder',8,'RELEASED')
            """, TAG_SIGNAL,TAG_SYMBOL,TAG_OID,"c"*64,"d"*64)
            await conn.execute("""
                INSERT INTO public.t100_live_order_intents
                (signal_id,symbol,external_oid,reference_price,notional_usdt,
                 volume_contracts,stop_price,state,failure_reason)
                VALUES($1,$2,$3,2,100,50,3,'REVIEW',$4)
            """, TAG_SIGNAL,TAG_SYMBOL,TAG_OID,ABORT_REASON)

    guardian = await role_pool("t100_v40_guardian_reader", readonly=True)
    try:
        ledger = PostgresV40GuardianLedgerReader(guardian)
        snapshot = await ledger.read_snapshot()
        tag = await ledger.audit_tag756_retained_nontrade_history()
        assert tag.verified is True
        archive_intents = [i for i in snapshot.intents if i["external_oid"] != TAG_OID]
        history = await ledger.audit_archived_close_history(
            expected_intents=archive_intents,retained_nontrade_verified=True,
        )
        assert history.status == (
            "V40_ALL_ARCHIVED_HISTORY_WITH_RETIREMENT_VERIFIED_NONAUTHORIZING"
        ), history
        assert history.verified_closed_positions == 0
        assert history.verified_retired_completed_trades == 1
        assert history.verified_retired_nontrades == 0
        assert history.every_archived_intent_resolved is True
        assert history.every_archived_intent_accounted is False
        assert history.retired_accounting_status == "VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING"

        observed = await FourSlotSnapshotCoordinator(
            ledger=ledger,venue=Venue([],[],[]),completeness=Completeness(report(0)),
        ).inspect()
        assert observed.status == "FLAT_OBSERVED_NONAUTHORIZING", observed
        assert observed.occupied_slots == 0
        assert observed.legacy_retirement_archive_verified is True
        assert observed.entry_allowed is observed.live_authorization is False

        from tests.test_t100_v40_tag756_venue_history_readonly import ReadOnlyVenue
        class TagClient(ReadOnlyVenue):
            async def _private_get(self,path,params=None):
                if path=="/api/v1/private/order/list/history_orders":
                    assert params=={
                        "symbol":"TAG_USDT","states":"1,2,3,4,5",
                        "page_num":1,"page_size":100,
                    }
                    return []
                return await super()._private_get(path,params)
        application_recovery=await V40LegacyRecoveryGuard(
            pool=runtime,client=TagClient(),
        ).inspect()
        assert application_recovery.verified is True,application_recovery
        assert application_recovery.status==(
            "V40_LEGACY_TAG756_NONTRADE_RETAINED_RECONCILED_NONAUTHORIZING"
        )
        assert application_recovery.mexc_posts==0
        assert application_recovery.database_writes==0

        from tests.test_t100_live_durable_recovery import position,stop
        unowned=await FourSlotSnapshotCoordinator(
            ledger=ledger,
            venue=Venue([],[position(symbol="OTHER_USDT")],[stop(symbol="OTHER_USDT")]),
            completeness=Completeness(report(1)),
        ).inspect()
        assert unowned.status=="UNOWNED_OR_MISSING_CHECKPOINTS"
        assert unowned.entry_allowed is unowned.live_authorization is False

        # Exercise the actual scope-011 SQL history checks without changing
        # scope 010. The two fresh observations are separately covered above.
        from app.t100_v40_canary_account_guardian import V40CanaryGuardianHeartbeat
        from app.t100_v40_guardian_recovery_011 import (
            _OLD_SCOPES,RECOVERY_SCOPE_011,select_eleventh_reviewed_scope,
        )
        await runtime.execute(
            "UPDATE public.t100_guardian_incident_state SET revision=revision+1 "
            "WHERE scope_sha256=$1",ACTIVE_REVIEWED_SCOPE,
        )
        await runtime.execute(
            "UPDATE public.t100_guardian_incident_outbox "
            "SET delivered_at=clock_timestamp() WHERE scope_sha256=$1",
            ACTIVE_REVIEWED_SCOPE,
        )
        for scope,expected in _OLD_SCOPES:
            if scope==ACTIVE_REVIEWED_SCOPE:
                continue
            await runtime.execute("""
                INSERT INTO public.t100_guardian_incident_state
                (scope_sha256,last_status,last_alert,revision,critical_latched)
                VALUES($1,$2,false,3,true)
            """,scope,"OBSERVER_V40_CANARY_FLAT_DOUBLE_GET")
            for _ in range(expected):
                await runtime.execute("""
                    INSERT INTO public.t100_guardian_incident_outbox
                    (scope_sha256,code,severity,delivered_at)
                    VALUES($1,$2,'critical',clock_timestamp())
                """,scope,HISTORIC_CRITICAL)
        old_010=await runtime.fetchrow(
            "SELECT critical_latched,revision FROM "
            "public.t100_guardian_incident_state WHERE scope_sha256=$1",
            ACTIVE_REVIEWED_SCOPE,
        )
        old_010_outbox=await runtime.fetchval(
            "SELECT count(*) FROM public.t100_guardian_incident_outbox "
            "WHERE scope_sha256=$1",ACTIVE_REVIEWED_SCOPE,
        )
        async def retired_flat(_):
            return V40CanaryGuardianHeartbeat(
                "V40_GUARDIAN_FLAT_ACCOUNT_DOUBLE_GET_STANDBY_NONAUTHORIZING",
                monitored_account_flat=True,inventory_two_signed_get_bookends=True,
                hedge_mode_verified=True,ledger_provenance_verified=True,
                legacy_retirement_archive_verified=True,incident_alert=False,
            )
        async def no_pause(_):
            pass
        approval_env={"T100_V40_GUARDIAN_AUDITED_ROLLOVER":"true"}
        approval_env.update({
            f"T100_V40_GUARDIAN_RECOVERY_{n}_OPERATOR_APPROVED":"true"
            for n in ("005","006","007","008","009","010","011")
        })
        async with runtime.acquire() as conn:
            recovered,_=await select_eleventh_reviewed_scope(
                conn,env=approval_env,observe=retired_flat,pause=no_pause,
            )
        assert recovered==RECOVERY_SCOPE_011
        assert dict(old_010)==dict(await runtime.fetchrow(
            "SELECT critical_latched,revision FROM "
            "public.t100_guardian_incident_state WHERE scope_sha256=$1",
            ACTIVE_REVIEWED_SCOPE,
        ))
        assert old_010_outbox==await runtime.fetchval(
            "SELECT count(*) FROM public.t100_guardian_incident_outbox "
            "WHERE scope_sha256=$1",ACTIVE_REVIEWED_SCOPE,
        )

        # Retired history must not turn a normal fenced dispatch transition
        # into a false historical-close incident.
        await runtime.execute("""
            INSERT INTO public.t100_live_v40_slot_reservations
            (signal_id,symbol,external_oid,modeled_notional_usdt,
             ledger_sha256,inventory_sha256,snapshot_observed_at,
             holder_id,fencing_token,state)
            VALUES(999,'NEW_USDT','staged-new-999',100,$1,$2,clock_timestamp(),
                   'new-holder',9,'SUBMITTING')
        ""","e"*64,"f"*64)
        await runtime.execute("""
            INSERT INTO public.t100_live_order_intents
            (signal_id,symbol,external_oid,reference_price,notional_usdt,
             volume_contracts,stop_price,state)
            VALUES(999,'NEW_USDT','staged-new-999',2,100,1,3,'SUBMITTING')
        """)
        await runtime.execute("""
            UPDATE public.t100_live_executor_leases
            SET holder_id='new-holder',fencing_token=9,
                lease_expires_at=clock_timestamp()+interval '1 hour'
            WHERE lease_name='t100-live-executor'
        """)
        staged=await FourSlotSnapshotCoordinator(
            ledger=ledger,venue=Venue([],[],[]),completeness=Completeness(report(0)),
        ).inspect()
        assert staged.status==(
            "FLAT_STAGED_PENDING_ACCOUNT_BOOKENDED_NONAUTHORIZING"
        ),staged
        assert staged.legacy_retirement_archive_verified is True
        from app.t100_v40_fenced_pending_guardian import read_fenced_pending_proof
        pre=await read_fenced_pending_proof(ledger.pool)
        assert pre.exact_pre_post_staged is True,pre
        assert pre.exact_post_claimed is False
        await runtime.execute("""
            INSERT INTO public.t100_live_v40_dispatch_claims
            (signal_id,external_oid,holder_id,fencing_token)
            VALUES(999,'staged-new-999','new-holder',9)
        """)
        claimed=await read_fenced_pending_proof(
            ledger.pool,signal_id=999,external_oid="staged-new-999",
            require_claim=True,
        )
        assert claimed.exact_pre_post_staged is True,claimed
        assert claimed.exact_post_claimed is True

        # A reviewed later guardian scope cannot invalidate the scope captured
        # by the immutable retirement archive.
        import app.t100_v40_legacy_retirement as retirement_module
        original_scope = retirement_module.ACTIVE_REVIEWED_SCOPE
        retirement_module.ACTIVE_REVIEWED_SCOPE = "f" * 64
        try:
            assert (await ledger.audit_eul789_retirement_consistency())["verified"] is True
        finally:
            retirement_module.ACTIVE_REVIEWED_SCOPE = original_scope

        # Current journal divergence still fails on the exact predicate; the
        # historical archive is never used to hide an unresolved reservation.
        await runtime.execute(
            "UPDATE public.t100_live_v40_slot_reservations SET state='UNKNOWN' "
            "WHERE signal_id=$1", SIGNAL_ID,
        )
        diverged = await ledger.audit_eul789_retirement_consistency()
        assert diverged["verified"] is False
        assert diverged["failure_predicate"] == (
            "CURRENT_RESERVATION_INTENT_OR_CLAIM_STATE"
        )
    finally:
        await guardian.close()


@pytest.mark.asyncio
async def test_new_apply_refuses_guardian_outbox_drift_after_forensics(pools):
    runtime, _, _ = pools
    await seed(runtime)

    class RacingReader:
        def __init__(self):
            self.delegate=completed()
            self.raced=False

        def __getattr__(self,name):
            return getattr(self.delegate,name)

        async def exact_order(self,symbol,external_oid):
            if not self.raced:
                self.raced=True
                await runtime.execute("""
                    UPDATE public.t100_guardian_incident_state
                    SET last_status='OBSERVER_V40_CANARY_FLAT_DOUBLE_GET',
                        last_alert=false,revision=revision+1
                    WHERE scope_sha256=$1
                """,ACTIVE_REVIEWED_SCOPE)
            return await self.delegate.exact_order(symbol,external_oid)

    result=await apply_eul789_retirement(
        pool=runtime,reader=RacingReader(),apply_approved=True,
        confirmation=CONFIRM_COMPLETED,
    )
    assert result["status"]==STATUS_APPLY_REFUSED
    assert result["reason"]==(
        "EUL789_RETIREMENT_GUARDIAN_OR_LEASE_CHANGED_SINCE_FORENSIC"
    )
    assert result["database_writes"]==0
    assert await runtime.fetchval(
        "SELECT count(*) FROM public.t100_v40_legacy_retirements"
    )==0
    assert await runtime.fetchval(
        "SELECT count(*) FROM public.t100_v40_execution_epochs"
    )==0
    assert await runtime.fetchval(
        "SELECT state FROM public.t100_live_order_intents WHERE signal_id=$1",
        SIGNAL_ID,
    )=="SUBMITTING"


@pytest.mark.asyncio
async def test_existing_archive_count_race_is_verified_by_incident_coverage(pools):
    """Repair verification, never the immutable evidence, for an old race."""
    from app.t100_v40_guardian_ledger_reader import PostgresV40GuardianLedgerReader

    runtime, _, owner = pools
    await seed(runtime)
    applied=await apply_eul789_retirement(
        pool=runtime,reader=completed(),apply_approved=True,
        confirmation=CONFIRM_COMPLETED,
    )
    assert applied["status"]==STATUS_APPLIED,applied
    retirement=await runtime.fetchrow("""
        SELECT retirement_id,applied_at,evidence
        FROM public.t100_v40_legacy_retirements
    """)
    evidence_outbox=await runtime.fetchval(
        "SELECT evidence#>>'{sql,guardian,outbox_rows}' "
        "FROM public.t100_v40_legacy_retirements"
    )

    # Recreate an already-committed archive from the old implementation: the
    # guardian transition was visible to archival but not to the earlier
    # forensic snapshot. No production row or accounting record is fabricated.
    historical=await owner.fetchrow("""
        INSERT INTO public.t100_guardian_incident_outbox
        (scope_sha256,code,severity,created_at)
        VALUES($1,'OBSERVER_V40_CANARY_FLAT_DOUBLE_GET','warning',
               $2::timestamptz-interval '1 microsecond')
        RETURNING *
    """,ACTIVE_REVIEWED_SCOPE,retirement["applied_at"])
    missing=await read_eul789_retirement_consistency(runtime)
    assert missing["verified"] is False
    assert missing["failure_predicate"]=="GUARDIAN_OUTBOX_ARCHIVE_CONTINUITY"
    canonical=_canonical(dict(historical))
    await owner.execute("""
        INSERT INTO public.t100_v40_legacy_retirement_archives
        (retirement_id,source_table,source_pk,row_sha256,row_data,archived_at)
        VALUES($1,'public.t100_guardian_incident_outbox',$2,$3,$4::jsonb,$5)
    """,retirement["retirement_id"],str(historical["seq"]),_digest(canonical),
        json.dumps(canonical,sort_keys=True,separators=(",",":")),
        retirement["applied_at"])
    assert int(evidence_outbox)==1
    assert await runtime.fetchval("""
        SELECT count(*) FROM public.t100_v40_legacy_retirement_archives
        WHERE source_table='public.t100_guardian_incident_outbox'
    """)==2

    # A still-later incident is live history, not part of the old archive.
    await owner.execute("""
        INSERT INTO public.t100_guardian_incident_outbox
        (scope_sha256,code,severity)
        VALUES($1,'OBSERVER_V40_CANARY_FLAT_DOUBLE_GET','warning')
    """,ACTIVE_REVIEWED_SCOPE)
    guardian=await role_pool("t100_v40_guardian_reader",readonly=True)
    try:
        proof=await PostgresV40GuardianLedgerReader(
            guardian
        ).audit_eul789_retirement_consistency()
        assert proof["verified"] is True,proof
        assert proof["failure_predicate"] is None
        assert proof["classification"]=="PROVEN_COMPLETED_TRADE"
        assert proof["accounting_status"]=="VENUE_EVIDENCE_ONLY_NOT_ACCOUNTING"
    finally:
        await guardian.close()


@pytest.mark.asyncio
async def test_apply_requires_the_guardian_incident_singleton(pools):
    runtime, _, owner = pools
    await seed(runtime)
    assert await owner.fetchval(
        "SELECT pg_advisory_lock(110035,100225)"
    ) is None
    try:
        result=await apply_eul789_retirement(
            pool=runtime,reader=nontrade(),apply_approved=True,
            confirmation=CONFIRM_NONTRADE,
        )
        assert result["status"]==STATUS_APPLY_REFUSED
        assert result["reason"]=="EUL789_RETIREMENT_GUARDIAN_LOCK_BUSY"
        assert result["database_writes"]==0
        assert await runtime.fetchval(
            "SELECT count(*) FROM public.t100_v40_legacy_retirements"
        )==0
    finally:
        await owner.fetchval("SELECT pg_advisory_unlock(110035,100225)")


@pytest.mark.asyncio
async def test_missing_current_retirement_rows_cannot_be_hidden(pools):
    from app.t100_v40_guardian_ledger_reader import PostgresV40GuardianLedgerReader

    runtime, _, owner = pools
    await seed(runtime,guardian=False)
    applied=await apply_eul789_retirement(
        pool=runtime,reader=completed(),apply_approved=True,
        confirmation=CONFIRM_COMPLETED,
    )
    assert applied["status"]==STATUS_APPLIED,applied
    await owner.execute(
        "DELETE FROM public.t100_live_order_intents WHERE signal_id=$1",SIGNAL_ID,
    )
    # The reservation itself is FK-protected by the immutable dispatch claim;
    # do not delete that claim to manufacture the other missing-row case.
    guardian=await role_pool("t100_v40_guardian_reader",readonly=True)
    try:
        ledger=PostgresV40GuardianLedgerReader(guardian)
        snapshot=await ledger.read_snapshot()
        history=await ledger.audit_archived_close_history(
            expected_intents=snapshot.intents,
        )
        assert history.every_archived_intent_resolved is False
        assert history.legacy_retirement_archive_verified is False
        proof=await ledger.audit_eul789_retirement_consistency()
        assert proof["verified"] is False
        assert proof["failure_predicate"]==(
            "CURRENT_RESERVATION_INTENT_OR_CLAIM_STATE"
        )
    finally:
        await guardian.close()
