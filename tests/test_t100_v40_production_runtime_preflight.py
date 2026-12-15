"""Redacted production preflight safety (no external connections in these tests)."""
import pytest

from app.t100_v40_production_runtime_preflight import (
    _GetOnlyClient, run_production_preflight,
)


@pytest.mark.asyncio
async def test_invalid_configuration_fails_before_any_connection_and_is_redacted():
    report = await run_production_preflight({})
    assert report.status == "V40_PRODUCTION_PREFLIGHT_BLOCKED"
    assert report.configuration_validated is False
    assert report.live_authorization is False
    assert report.mexc_posts == report.database_writes == 0
    assert "V40_PORTFOLIO_WORKER_DISABLED" in report.blockers
    assert "artifact_path_or_digest_missing" in report.artifact_failures
    assert "password" not in str(report).lower()


@pytest.mark.asyncio
async def test_preflight_client_has_no_usable_exchange_post():
    class Delegate:
        async def close(self):
            return None

    client = _GetOnlyClient(Delegate())
    with pytest.raises(RuntimeError, match="V40_PREFLIGHT_POST_FORBIDDEN"):
        await client._private_post("/api/v1/private/order/create", {})


@pytest.mark.asyncio
async def test_separated_role_logins_and_effective_writer_privileges_on_real_postgres():
    from app.t100_live_role_preflight import TARGET_ROLE
    from app.t100_live_v40_stage2_source import RESTRICTED_V40_SIGNAL_READER_ROLE
    from app.t100_v40_production_runtime_preflight import _open_logical_count, _role
    from tests.v40_app_postgres import (
        provision_full_schema, reset_public_schema, role_pool,
    )

    await provision_full_schema()
    source = await role_pool(RESTRICTED_V40_SIGNAL_READER_ROLE, readonly=True)
    ledger = await role_pool(TARGET_ROLE, readonly=True)
    writer = await role_pool(TARGET_ROLE, readonly=True)
    try:
        assert await _role(source, RESTRICTED_V40_SIGNAL_READER_ROLE) == (True, True)
        assert await _role(ledger, TARGET_ROLE) == (True, True)
        assert await _role(writer, TARGET_ROLE, writer=True) == (True, True)
        assert await _open_logical_count(writer) == 0
    finally:
        await source.close()
        await ledger.close()
        await writer.close()
        await reset_public_schema()


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,expected", [
    ({}, True),
    ({"verified": False}, False),
    ({"claim_and_guardian_archives_intact": False}, False),
    ({"epoch_current": False}, False),
    ({"mexc_posts": 1}, False),
    ({"database_writes": 1}, False),
    ({"live_authorization": True}, False),
    ({"entry_allowed": True}, False),
])
async def test_retirement_diagnostic_is_separate_nonauthorizing_readback(
    monkeypatch, changes, expected,
):
    import app.t100_v40_legacy_retirement as retirement
    from app.t100_v40_production_runtime_preflight import (
        _retirement_diagnostic, V40ProductionPreflightReport,
    )

    async def readback(pool):
        return dict(
            verified=True, claim_and_guardian_archives_intact=True,
            epoch_current=True, database_writes=0, mexc_posts=0,
            entry_allowed=False, live_authorization=False,
        ) | changes

    monkeypatch.setattr(retirement, "read_eul789_retirement_consistency", readback)
    verified, status = await _retirement_diagnostic(object())
    assert verified is expected
    report = V40ProductionPreflightReport(
        retirement_consistency_verified_by_runtime_reader=verified,
        retirement_consistency_status=status,
    )
    assert report.guardian_ready is False
    assert report.retirement_consistency_is_independent_guardian_evidence is False
    assert report.live_authorization is False
