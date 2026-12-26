"""Ephemeral loopback PostgreSQL only. No production migration or exchange."""
from dataclasses import replace
from pathlib import Path
import asyncpg
import pytest

from app.t100_v40_manual_fill_reconciliation import ManualEvidenceError, PostgresManualEvidenceStore
from tests.test_t100_live_v40_postgres_integration import require_isolated_ci, TEST_PASSWORD
from tests.test_t100_v40_manual_fill_reconciliation import assess, fills

@pytest.mark.asyncio
async def test_append_only_staging_restart_conflict_and_rollback():
    require_isolated_ci()
    owner=await asyncpg.connect(host="127.0.0.1",port=5432,user="postgres",
                                password=TEST_PASSWORD,database="mexc_exhaustion")
    pool=None
    try:
        await owner.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='t100_live_executor_runtime') THEN CREATE ROLE t100_live_executor_runtime NOLOGIN; END IF; END $$")
        await owner.execute(Path("sql/t100_v40_manual_evidence_draft.sql").read_text())
        async def init(conn):
            await conn.execute("SET ROLE t100_live_executor_runtime")
        # SET ROLE on acquire, since asyncpg resets session settings on release.
        async def setup(conn):
            await conn.execute("SET ROLE t100_live_executor_runtime")
        pool=await asyncpg.create_pool(host="127.0.0.1",port=5432,user="postgres",
                                      password=TEST_PASSWORD,database="mexc_exhaustion",
                                      min_size=1,max_size=2,setup=setup)
        e=assess()
        assert await PostgresManualEvidenceStore(pool).persist(e) == "STAGED_NONAUTHORIZING"
        assert await PostgresManualEvidenceStore(pool).persist(e) == "ALREADY_STAGED"
        with pytest.raises(ManualEvidenceError,match="ATTRIBUTION_CONFLICT"):
            await PostgresManualEvidenceStore(pool).persist(assess(signal_id=42))
        # A new order with an already-attributed deal ID rolls back its insertion.
        bad=assess(fill_sets=(fills("999","1"),))
        with pytest.raises(ManualEvidenceError,match="DEAL_ATTRIBUTION_CONFLICT"):
            await PostgresManualEvidenceStore(pool).persist(bad)
        assert await owner.fetchval("SELECT count(*) FROM public.t100_v40_manual_order_evidence") == 1
        assert await owner.fetchval("SELECT count(*) FROM public.t100_v40_manual_deal_evidence") == 1
        assert await owner.fetchval("SELECT count(*) FROM public.t100_v40_manual_evidence") == 1
        async with pool.acquire() as conn:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("DELETE FROM public.t100_v40_manual_evidence")
    finally:
        if pool is not None:
            await pool.close()
        await owner.execute("DROP TABLE IF EXISTS public.t100_v40_manual_evidence, public.t100_v40_manual_deal_evidence, public.t100_v40_manual_order_evidence")
        await owner.close()
