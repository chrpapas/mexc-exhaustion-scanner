"""Real PostgreSQL role connection limits during rolling worker overlap."""
from __future__ import annotations

import asyncio
import asyncpg
import pytest
import pytest_asyncio

from app.t100_v40_guardian_db_resilience import (
    DB_CONNECTION_LIMIT,classify_db_exception,retry_transient_db_call,
)
from tests.test_t100_live_v40_postgres_integration import TEST_PASSWORD
from tests.v40_app_postgres import OWNER_DSN,provision_full_schema,reset_public_schema


async def connect(role: str) -> asyncpg.Connection:
    return await asyncpg.connect(
        host="127.0.0.1",port=5432,user=role,password=TEST_PASSWORD,
        database="mexc_exhaustion",timeout=5,
    )


@pytest_asyncio.fixture
async def owner():
    await provision_full_schema()
    connection=await asyncpg.connect(OWNER_DSN)
    try:
        yield connection
    finally:
        await connection.close()
        await reset_public_schema()


@pytest.mark.asyncio
async def test_runtime_exhaustion_does_not_starve_dedicated_guardian_roles(owner):
    runtime=[]
    readers=[]
    writers=[]
    try:
        runtime=[await connect("t100_live_executor_runtime") for _ in range(4)]
        with pytest.raises(asyncpg.exceptions.TooManyConnectionsError) as exhausted:
            await connect("t100_live_executor_runtime")
        assert classify_db_exception(exhausted.value)==DB_CONNECTION_LIMIT

        # Two guardian instances may overlap during Render handoff without
        # consuming any of the four executor-runtime slots.
        readers=[await connect("t100_v40_guardian_reader") for _ in range(2)]
        writers=[await connect("t100_v40_guardian_incident_writer") for _ in range(2)]
        assert await readers[0].fetchval("SELECT 1")==1
        assert await writers[0].fetchval("SELECT 1")==1
        with pytest.raises(asyncpg.exceptions.TooManyConnectionsError):
            await connect("t100_v40_guardian_reader")
        with pytest.raises(asyncpg.exceptions.TooManyConnectionsError):
            await connect("t100_v40_guardian_incident_writer")

        # Releasing one runtime slot permits exactly one fresh bounded retry.
        await runtime[0].close()
        async def reconnect():
            return await connect("t100_live_executor_runtime")
        recovered=await retry_transient_db_call(reconnect,retries=1,pause=lambda _:asyncio.sleep(0))
        assert await recovered.fetchval("SELECT 1")==1
        await recovered.close()
    finally:
        for connection in (*runtime,*readers,*writers):
            if not connection.is_closed():
                await connection.close()


@pytest.mark.asyncio
async def test_migration_055_pins_all_three_role_limits(owner):
    rows=await owner.fetch(
        "SELECT rolname,rolconnlimit FROM pg_roles WHERE rolname=ANY($1::text[])",
        ["t100_live_executor_runtime","t100_v40_guardian_reader",
         "t100_v40_guardian_incident_writer"],
    )
    assert {r["rolname"]:r["rolconnlimit"] for r in rows}=={
        "t100_live_executor_runtime":4,
        "t100_v40_guardian_reader":2,
        "t100_v40_guardian_incident_writer":2,
    }
