"""Disposable-PostgreSQL proof of the EUL789 retirement transaction.

Uses the real migration chain and separated runtime/signal-reader roles. All
venue observations are mocks; no MEXC network, credentials, order POST,
production data, certification or live activation is involved.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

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


def completed():
    entry = order(5001, deal_vol="10", external_oid=OID)
    close = order(5002, side=2, deal_vol="10")
    return Reader(
        exact=ExactOrderObservation("FOUND", entry),
        orders=[entry, close],
        deals={5001: [deal(5001, 1, "10")], 5002: [deal(5002, 2, "10")]},
        position_rows=[closed_position("10")],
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
    from app.t100_v40_legacy_retirement import _RETIREMENT_GUARDIAN_TABLES

    runtime, _, owner = pools
    await seed(runtime)
    result = await apply_eul789_retirement(
        pool=runtime, reader=completed(), apply_approved=True,
        confirmation=CONFIRM_COMPLETED,
    )
    assert result["status"] == STATUS_APPLIED, result
    # The existing migration does not grant the complete independent proof.
    guardian = await role_pool(V40_GUARDIAN_READER_ROLE, readonly=True)
    try:
        audit = PostgresV40GuardianLedgerReader(guardian)
        assert (await audit.audit_eul789_retirement_consistency())["verified"] is False
        # Only in this disposable database: give the exact read-only proof
        # privileges. Production grants require a separately reviewed migration.
        tables = ", ".join("public." + name for name in _RETIREMENT_GUARDIAN_TABLES)
        await owner.execute(
            "GRANT SELECT ON TABLE " + tables + " TO " + V40_GUARDIAN_READER_ROLE
        )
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
