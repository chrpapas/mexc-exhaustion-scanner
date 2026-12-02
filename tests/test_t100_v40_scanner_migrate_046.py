import os
import asyncpg
import pytest
from app.t100_v40_scanner_migrate_046 import enabled,migrate_scanner_046_once,FLAG

ENV={FLAG:"true","T100_V40_RENDER_SCANNER_ENABLED":"true",
     "T100_EXECUTION_MODE":"paper","T100_LIVE_ORDER_API_ENABLED":"false",
     "T100_LIVE_KILL_SWITCH":"true","EXECUTION_ENABLED":"false","TRADING_MODE":"paper"}

def test_explicit_opt_in_and_nontrading_controls():
    assert enabled(ENV)
    for key in ENV:
        assert not enabled({k:v for k,v in ENV.items() if k!=key})

@pytest.mark.asyncio
async def test_migration_on_disposable_postgres():
    if os.getenv("V40_046_DISPOSABLE_CI")!="true":
        pytest.skip("Disposable Postgres CI only")
    admin=await asyncpg.connect("postgresql://postgres:ci-only@127.0.0.1:5432/mexc_exhaustion")
    try:
        await admin.execute("CREATE ROLE mexc_scanner LOGIN PASSWORD 'ci-only-scanner'")
        await admin.execute("CREATE ROLE t100_live_executor_runtime LOGIN PASSWORD 'ci-only-runtime'")
        await admin.execute("GRANT USAGE, CREATE ON SCHEMA public TO mexc_scanner")
        await admin.execute("GRANT USAGE ON SCHEMA public TO t100_live_executor_runtime")
        pool=await asyncpg.create_pool("postgresql://mexc_scanner:ci-only-scanner@127.0.0.1:5432/mexc_exhaustion",min_size=1,max_size=1)
        try:
            assert await migrate_scanner_046_once(pool,ENV)=="V40_046_COMMITTED_VERIFIED"
            assert await migrate_scanner_046_once(pool,ENV)=="V40_046_ALREADY_PRESENT_VERIFIED"
        finally:
            await pool.close()
        runtime=await asyncpg.connect("postgresql://t100_live_executor_runtime:ci-only-runtime@127.0.0.1:5432/mexc_exhaustion")
        try:
            await runtime.execute("""INSERT INTO public.t100_v40_incident_recovery_evidence
                (signal_id,symbol,external_oid,evidence_sha256,evidence)
                VALUES(789,'EUL_USDT','fixture',repeat('a',64),
                '{"provenance":"MARKET_OPERATOR_CONFIRMED_API_OMITTED","live_authorization":false,"managed_checkpoint_persisted":false}'::jsonb)""")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await runtime.execute("DELETE FROM public.t100_v40_incident_recovery_evidence")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await runtime.execute("UPDATE public.t100_v40_incident_recovery_evidence SET symbol='EUL_USDT'")
        finally:
            await runtime.close()
    finally:
        await admin.close()
