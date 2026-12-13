"""Independent retirement readback CLI remains SQL-only and redacted."""
import pytest

from app import t100_v40_legacy_retirement_cli as cli
from app.t100_v40_eul789_forensic_readonly import FLAG


@pytest.mark.asyncio
async def test_verify_guardian_uses_dedicated_dsn_and_constructs_no_mexc_client(
    monkeypatch,
):
    import asyncpg
    import httpx

    calls={}
    class Pool:
        async def close(self):
            calls["closed"]=True
    async def create_pool(dsn,**kwargs):
        calls["dsn"]=dsn
        calls["kwargs"]=kwargs
        return Pool()
    async def proof(pool,*,guardian_role):
        assert isinstance(pool,Pool)
        calls["guardian_role"]=guardian_role
        return {
            "status":cli.STATUS_VERIFIED,"verified":True,
            "failure_predicate":None,"mexc_posts":0,"database_writes":0,
        }
    def no_http(*args,**kwargs):
        raise AssertionError("MEXC client must not be constructed")
    monkeypatch.setattr(asyncpg,"create_pool",create_pool)
    monkeypatch.setattr(cli,"read_eul789_retirement_consistency",proof)
    monkeypatch.setattr(httpx,"AsyncClient",no_http)
    result=await cli._run(
        mode="verify-guardian",confirmation="",env={
            FLAG:"true",
            "T100_V40_ACCOUNT_PROFILE":"DEDICATED_WEB_PILOT",
            "T100_V40_GUARDIAN_LEDGER_READONLY_DSN":"postgresql://guardian@db/v40",
        },
    )
    assert result["status"]==cli.STATUS_VERIFIED
    assert calls["guardian_role"] is True
    assert calls["closed"] is True
    assert calls["dsn"]=="postgresql://guardian@db/v40"
    assert calls["kwargs"]["server_settings"]=={
        "default_transaction_read_only":"on",
    }
    assert cli._redact(result)["failure_predicate"] is None
