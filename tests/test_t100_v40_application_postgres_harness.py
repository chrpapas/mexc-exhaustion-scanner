"""Real PostgreSQL 16: the full repository schema and separated V40 roles.

CI-only (same loopback guard as the other real-PG suites). Rebuilds the schema
through the production migration runner and the real operator grant modules,
then checks the role isolation the application relies on.
"""
from __future__ import annotations

import asyncpg
import pytest

from tests.v40_app_postgres import (
    EXPECTED_FIRST_STOP,
    migration_files,
    provision_full_schema,
    reset_public_schema,
    role_pool,
)


async def _denied(pool, sql, *args):
    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                await conn.execute(sql, *args)
        except asyncpg.exceptions.InsufficientPrivilegeError:
            return True
    return False


@pytest.mark.asyncio
async def test_full_migration_chain_and_role_isolation_on_fresh_schema():
    try:
        summary = await provision_full_schema()
        # Production ordering requirement: signal-reader grants between 044/045.
        assert summary["first_stop"] == EXPECTED_FIRST_STOP
        assert summary["applied"] == migration_files()

        reader = await role_pool("t100_v40_signal_reader", readonly=True)
        runtime = await role_pool("t100_live_executor_runtime", readonly=False)
        try:
            async with reader.acquire() as conn:
                assert await conn.fetchval(
                    "SELECT count(id) FROM public.t100_p2_signals",
                ) == 0
                assert await conn.fetchval(
                    "SELECT count(*) FROM (SELECT open, high, low, close "
                    "FROM public.candles) c",
                ) == 0
            # Privilege (not just the read-only session) forbids writes.
            reader_rw = await role_pool("t100_v40_signal_reader", readonly=False)
            try:
                assert await _denied(
                    reader_rw, "DELETE FROM public.t100_p2_signals",
                )
            finally:
                await reader_rw.close()
            assert await _denied(
                runtime, "SELECT count(*) FROM public.candles",
            )
            async with runtime.acquire() as conn:
                await conn.execute("""
                    INSERT INTO public.t100_live_executor_leases
                    (lease_name,holder_id,fencing_token,lease_expires_at)
                    VALUES ('t100-live-executor','harness',1,
                            clock_timestamp()+interval '1 minute')""")
            # The operator journal grants: SELECT/INSERT on the 031/032
            # journal, UPDATE(state, updated_at) only, never DELETE.
            async with runtime.acquire() as conn:
                assert await conn.fetchval(
                    "SELECT count(*) FROM public.t100_live_v40_slot_reservations",
                ) == 0
                assert await conn.fetchval(
                    "SELECT count(*) FROM public.t100_live_v40_dispatch_claims",
                ) == 0
            assert await _denied(
                runtime, "DELETE FROM public.t100_live_v40_slot_reservations",
            )
            assert await _denied(
                runtime,
                "UPDATE public.t100_live_v40_slot_reservations SET symbol='X_USDT'",
            )
        finally:
            await reader.close()
            await runtime.close()
    finally:
        await reset_public_schema()
