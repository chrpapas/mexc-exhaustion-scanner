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
    assert report.runtime_readiness_status == "RUNTIME_CHECKS_INCOMPLETE"
    assert report.entry_artifact_review_status == "V40_RELEASE_ARTIFACT_INVALID"
    assert report.emergency_recovery_attestation_status == "NOT_ASSESSED"
    assert report.full_production_certified_by_this_tool is False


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


@pytest.mark.parametrize("artifact_status,artifact_failures,expected", [
    ("V40_RELEASE_ARTIFACT_INVALID", ("artifact_path_or_digest_missing",), "NOT_ASSESSED"),
    ("V40_SUPERVISED_VALIDATION_ARTIFACT_INCOMPLETE",
     ("emergency_exit_and_orphan_position_recovery_verified",), "REQUIRED_MISSING"),
    ("V40_SUPERVISED_VALIDATION_ARTIFACT_VALID_NONAUTHORIZING", (),
     "ATTESTATION_PRESENT_NOT_INDEPENDENTLY_VERIFIED"),
    ("V40_RELEASE_ARTIFACT_VALID_NONAUTHORIZING", (),
     "ATTESTATION_PRESENT_NOT_INDEPENDENTLY_VERIFIED"),
])
def test_runtime_readiness_never_certifies_release_or_grants_permission(
    artifact_status, artifact_failures, expected,
):
    from app.t100_v40_production_permit_provider import V40ReleaseArtifactReview
    from app.t100_v40_production_runtime_preflight import (
        _readiness_fields, V40ProductionPreflightReport,
    )
    artifact = V40ReleaseArtifactReview(artifact_status, failures=artifact_failures)
    report = V40ProductionPreflightReport(
        artifact_failures=artifact_failures,
        **_readiness_fields(runtime_failures=(), artifact=artifact, websocket_checked=True),
    )
    assert report.runtime_readiness_status == "RUNTIME_CHECKS_PASSED_NONAUTHORIZING"
    assert report.runtime_readiness_failures == ()
    assert report.entry_artifact_review_status == artifact_status
    assert report.emergency_recovery_attestation_status == expected
    assert report.full_production_certified_by_this_tool is False
    assert report.native_stop_exchange_behavior_verified_by_this_tool is False
    assert report.live_authorization is False
    assert report.mexc_posts == report.database_writes == 0


@pytest.mark.parametrize("failures,ws_checked,expected", [
    (("fresh_guardian_or_outbox",), True, ("fresh_guardian_or_outbox",)),
    ((), False, ("private_websocket_not_checked",)),
    (("dedicated_account_uid_binding",), False,
     ("dedicated_account_uid_binding", "private_websocket_not_checked")),
])
def test_artifact_review_cannot_mask_failed_or_unobserved_runtime_checks(
    failures, ws_checked, expected,
):
    from app.t100_v40_production_permit_provider import V40ReleaseArtifactReview
    from app.t100_v40_production_runtime_preflight import _readiness_fields
    artifact = V40ReleaseArtifactReview(
        "V40_SUPERVISED_VALIDATION_ARTIFACT_VALID_NONAUTHORIZING", verified=True,
    )
    result = _readiness_fields(
        runtime_failures=failures, artifact=artifact, websocket_checked=ws_checked,
    )
    assert result["runtime_readiness_status"] == "RUNTIME_CHECKS_INCOMPLETE"
    assert result["runtime_readiness_failures"] == expected


@pytest.mark.asyncio
async def test_owner_authorized_full_live_preflight_skips_artifact_requirement():
    report = await run_production_preflight({
        "T100_V40_OWNER_AUTHORIZED_FULL_LIVE": "true",
    })
    assert report.owner_authorized_full_live is True
    assert report.configuration_validated is False
    assert report.artifact_failures == ()
    assert report.recovery_artifact_failures == ()
    assert "artifact_path_or_digest_missing" not in report.blockers
    assert report.entry_artifact_review_status == (
        "OWNER_AUTHORIZED_FULL_LIVE_NO_PRERELEASE_ARTIFACT_REQUIRED"
    )
    assert report.emergency_recovery_attestation_status == (
        "OWNER_AUTHORIZED_FULL_LIVE_RUNTIME_CHECKS_ONLY"
    )
    assert report.runtime_readiness_status == "RUNTIME_CHECKS_INCOMPLETE"
    assert report.full_production_certified_by_this_tool is False
    assert report.live_authorization is False


def test_owner_authorized_readiness_still_fails_closed_on_runtime_failures():
    from app.t100_v40_production_permit_provider import V40ReleaseArtifactReview
    from app.t100_v40_production_runtime_preflight import _readiness_fields

    artifact = V40ReleaseArtifactReview(
        "V40_OWNER_AUTHORIZED_FULL_LIVE_NO_PRERELEASE_ARTIFACT_REQUIRED",
        verified=False, failures=(),
    )
    fields = _readiness_fields(
        runtime_failures=("fresh_guardian_or_outbox",), artifact=artifact,
        websocket_checked=True, owner_authorized=True,
    )
    assert fields["runtime_readiness_status"] == "RUNTIME_CHECKS_INCOMPLETE"
    assert fields["runtime_readiness_failures"] == ("fresh_guardian_or_outbox",)
    assert fields["entry_artifact_review_status"] == (
        "OWNER_AUTHORIZED_FULL_LIVE_NO_PRERELEASE_ARTIFACT_REQUIRED"
    )
    assert fields["emergency_recovery_attestation_status"] == (
        "OWNER_AUTHORIZED_FULL_LIVE_RUNTIME_CHECKS_ONLY"
    )


@pytest.mark.parametrize("status,expected", [
    ("V40_PRODUCTION_PREFLIGHT_READY_FOR_INDEPENDENT_RELEASE_REVIEW", 0),
    ("V40_PRODUCTION_PREFLIGHT_READY_OWNER_AUTHORIZED_LIVE", 0),
    ("V40_PRODUCTION_PREFLIGHT_BLOCKED", 2),
])
def test_application_preflight_cli_exit_code_accepts_owner_ready(monkeypatch, status, expected):
    import sys
    from app import t100_v40_portfolio_application as app_module
    from app.t100_v40_production_runtime_preflight import V40ProductionPreflightReport

    async def fake_preflight(env, check_websocket=False):
        return V40ProductionPreflightReport(status=status)

    monkeypatch.setattr(
        "app.t100_v40_production_runtime_preflight.run_production_preflight",
        fake_preflight,
    )
    monkeypatch.setattr(
        sys, "argv", ["t100_v40_portfolio_application", "--preflight", "--once"],
    )
    assert app_module.main() == expected
