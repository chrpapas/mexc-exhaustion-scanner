"""Idempotent schema/grants reconciliation against isolated PostgreSQL (CI only).

Reproduces the production shape reported for the live database: roles,
signal-reader column grants and executor journal/lease grants already exist,
objects of several numbered migrations exist WITHOUT schema_migrations rows,
and the logical-position/child-order/retirement-epoch objects are absent.
"""
from __future__ import annotations

import json
import os

import pytest

from app.db import Database
from app.t100_v40_schema_reconciliation import (
    CATALOG_PATH,
    OLDER_CREATE_ONLY_ADOPTION,
    apply,
    load_expected,
    ordered_steps,
    verify,
)
from tests.v40_app_postgres import OWNER_DSN, _owner, reset_public_schema
from tests.v40_schema_catalog import apply_steps, create_login_roles, generate

UNRECORDED = [s for s in ordered_steps()
              if s in OLDER_CREATE_ONLY_ADOPTION
              or (s[:3].isdigit() and "031" <= s[:3] <= "047")]
ABSENT = [s for s in ordered_steps()
          if s[:3] in ("048", "049", "050", "051", "052", "053", "054", "055", "056", "057",
                       "058", "059")]


@pytest.mark.asyncio
async def test_expected_catalog_is_current():
    generated = await generate()
    if os.environ.get("T100_V40_WRITE_SCHEMA_CATALOG") == "yes":
        CATALOG_PATH.write_text(json.dumps(generated, indent=1, sort_keys=True) + "\n")
    assert generated == json.loads(CATALOG_PATH.read_text())
    expected = load_expected()
    assert expected["steps"]["050_v40_native_stop_fills.sql"]["items"]
    assert len(expected["steps"]["050_v40_native_stop_fills.sql"]["source_sha256"]) == 64
    assert any(k.endswith("recorded_at") and "now()" in v
               for k, v in expected["steps"]["050_v40_native_stop_fills.sql"]["items"].items())
    assert expected["steps"]["051_v40_guardian_logical_position_grants.sql"]["items"]
    grants = expected["steps"]["053_v40_guardian_retirement_readonly_grants.sql"]["items"]
    assert len(grants) == 8
    assert all(
        key.endswith("|t100_v40_guardian_reader|SELECT")
        and value == "grantable=false"
        for key, value in grants.items()
    )
    accounting = expected["steps"][
        "054_v40_guardian_retirement_monitoring_grants.sql"
    ]["items"]
    assert accounting == {
        "grant:t100_live_final_position_accounting|"
        "t100_v40_guardian_reader|SELECT": "grantable=false",
        "grant:t100_live_executor_leases|"
        "t100_v40_guardian_reader|SELECT": "grantable=false",
        "grant:t100_live_vol30_parents|"
        "t100_v40_guardian_reader|SELECT": "grantable=false",
        "grant:t100_live_vol30_children|"
        "t100_v40_guardian_reader|SELECT": "grantable=false",
    }
    role_limits=expected["steps"][
        "055_v40_guardian_connection_isolation.sql"
    ]["items"]
    assert role_limits=={
        "role:t100_live_executor_runtime|connection_limit":"4",
        "role:t100_v40_guardian_reader|connection_limit":"2",
        "role:t100_v40_guardian_incident_writer|connection_limit":"2",
    }


async def _production_like(conn):
    """Reviewed 027..047 present but unrecorded; later steps absent."""
    await create_login_roles(conn)
    steps = ordered_steps()
    await apply_steps(conn, [s for s in steps if s not in ABSENT])
    await conn.execute("DELETE FROM schema_migrations WHERE filename = ANY($1::text[])",
                       UNRECORDED)


@pytest.mark.asyncio
async def test_unrecorded_present_objects_are_adopted_and_absent_applied_once():
    await reset_public_schema()
    conn = await _owner()
    try:
        await _production_like(conn)
        before = await verify(conn)
        actions = {p["step"]: p["action"] for p in before["plan"]}
        assert {s: actions.get(s) for s in UNRECORDED} == {s: "RECORD" for s in UNRECORDED}
        assert {s: actions.get(s) for s in ABSENT} == {s: "APPLY" for s in ABSENT}
        assert set(actions) == set(UNRECORDED) | set(ABSENT)
        assert before["isolation_violations"] == [] and before["verified"] is False

        done = await apply(conn)
        assert done["verified"] is True and done["first_halt"] is None
        assert [e["step"] for e in done["executed"]] == UNRECORDED + ABSENT
        assert await conn.fetchval(
            "SELECT to_regclass('public.t100_v40_native_stop_fills') IS NOT NULL")
        again = await apply(conn)                          # idempotent
        assert again["executed"] == [] and again["verified"] is True

        # The scanner's own runner now has nothing left to (re-)run.
        database = Database(OWNER_DSN)
        await database.connect()
        try:
            await database.migrate()
        finally:
            await database.close()
        assert (await verify(conn))["verified"] is True
        await conn.execute(
            "ALTER TABLE public.t100_v40_native_stop_fills "
            "ALTER COLUMN recorded_at DROP DEFAULT")
        drift = await verify(conn)
        step = next(s for s in drift["steps"]
                    if s["step"] == "050_v40_native_stop_fills.sql")
        assert (step["status"], step["action"]) == ("RECORDED_DRIFT", "HALT")
    finally:
        await conn.close()
        await reset_public_schema()


@pytest.mark.asyncio
async def test_verified_through053_applies_only054():
    await reset_public_schema()
    conn = await _owner()
    try:
        await create_login_roles(conn)
        await apply_steps(conn,ordered_steps())
        # Production may already have final-accounting SELECT while the staged
        # grants are absent. Only this idempotent GRANT-only step may APPLY
        # from that subset-present state; conflicting privileges still HALT.
        await conn.execute(
            "REVOKE SELECT ON public.t100_live_executor_leases,"
            "public.t100_live_vol30_parents,public.t100_live_vol30_children "
            "FROM t100_v40_guardian_reader"
        )
        await conn.execute(
            "DELETE FROM schema_migrations WHERE filename=$1",
            "054_v40_guardian_retirement_monitoring_grants.sql",
        )
        before=await verify(conn)
        actions={p["step"]:p["action"] for p in before["plan"]}
        assert actions=={
            "054_v40_guardian_retirement_monitoring_grants.sql":"APPLY",
        }
        step=next(s for s in before["steps"]
                  if s["step"]=="054_v40_guardian_retirement_monitoring_grants.sql")
        assert step["status"]=="PARTIAL"
        done=await apply(conn)
        assert [e["step"] for e in done["executed"]]==[
            "054_v40_guardian_retirement_monitoring_grants.sql",
        ]
        assert done["verified"] is True
        assert (await apply(conn))["executed"]==[]
    finally:
        await conn.close()
        await reset_public_schema()


@pytest.mark.asyncio
async def test_verified_through054_applies_only_missing_guardian_limits():
    await reset_public_schema()
    conn=await _owner()
    try:
        await create_login_roles(conn)
        await apply_steps(conn,ordered_steps())
        await conn.execute(
            "ALTER ROLE t100_v40_guardian_reader CONNECTION LIMIT -1"
        )
        await conn.execute(
            "ALTER ROLE t100_v40_guardian_incident_writer CONNECTION LIMIT -1"
        )
        await conn.execute(
            "DELETE FROM schema_migrations WHERE filename=$1",
            "055_v40_guardian_connection_isolation.sql",
        )
        before=await verify(conn)
        actions={p["step"]:p["action"] for p in before["plan"]}
        assert actions=={"055_v40_guardian_connection_isolation.sql":"APPLY"}
        step=next(s for s in before["steps"]
                  if s["step"]=="055_v40_guardian_connection_isolation.sql")
        assert step["status"]=="PARTIAL"  # runtime limit 4 already exists
        done=await apply(conn)
        assert [e["step"] for e in done["executed"]]==[
            "055_v40_guardian_connection_isolation.sql",
        ]
        assert done["verified"] is True
        assert (await apply(conn))["executed"]==[]
    finally:
        await conn.close()
        await reset_public_schema()


@pytest.mark.asyncio
async def test_055_conflicting_runtime_limit_still_halts():
    await reset_public_schema()
    conn=await _owner()
    try:
        await create_login_roles(conn)
        await apply_steps(conn,ordered_steps())
        await conn.execute("ALTER ROLE t100_live_executor_runtime CONNECTION LIMIT 8")
        await conn.execute(
            "DELETE FROM schema_migrations WHERE filename=$1",
            "055_v40_guardian_connection_isolation.sql",
        )
        before=await verify(conn)
        step=next(s for s in before["steps"]
                  if s["step"]=="055_v40_guardian_connection_isolation.sql")
        assert step["status"]=="PARTIAL" and step["action"]=="HALT"
        done=await apply(conn)
        assert done["verified"] is False
        assert not any(e["step"]=="055_v40_guardian_connection_isolation.sql"
                       for e in done["executed"])
    finally:
        await conn.close()
        await reset_public_schema()


@pytest.mark.asyncio
async def test_054_conflicting_grant_option_still_halts():
    await reset_public_schema()
    conn=await _owner()
    try:
        await create_login_roles(conn)
        await apply_steps(conn,ordered_steps())
        await conn.execute(
            "GRANT SELECT ON public.t100_live_final_position_accounting "
            "TO t100_v40_guardian_reader WITH GRANT OPTION"
        )
        await conn.execute(
            "REVOKE SELECT ON public.t100_live_executor_leases "
            "FROM t100_v40_guardian_reader"
        )
        await conn.execute(
            "DELETE FROM schema_migrations WHERE filename=$1",
            "054_v40_guardian_retirement_monitoring_grants.sql",
        )
        before=await verify(conn)
        step=next(s for s in before["steps"]
                  if s["step"]=="054_v40_guardian_retirement_monitoring_grants.sql")
        assert step["status"]=="PARTIAL" and step["action"]=="HALT"
        done=await apply(conn)
        assert done["verified"] is False
        assert not any(e["step"]=="054_v40_guardian_retirement_monitoring_grants.sql"
                       for e in done["executed"])
    finally:
        await conn.close()
        await reset_public_schema()


@pytest.mark.asyncio
async def test_partial_non_rerunnable_step_halts_and_isolation_breach_refused():
    await reset_public_schema()
    conn = await _owner()
    try:
        await _production_like(conn)
        await conn.execute("REVOKE SELECT ON public.t100_v40_incident_recovery_evidence "
                           "FROM t100_live_executor_runtime")
        report = await verify(conn)
        step = next(s for s in report["steps"]
                    if s["step"] == "046_v40_incident_recovery_evidence.sql")
        assert (step["status"], step["action"]) == ("PARTIAL", "HALT")
        assert report["first_halt"] == "046_v40_incident_recovery_evidence.sql"
        done = await apply(conn)
        executed = [e["step"] for e in done["executed"]]
        assert "046_v40_incident_recovery_evidence.sql" not in executed
        assert not any(s in executed for s in ABSENT)      # stops at the halt
        assert done["verified"] is False

        await conn.execute("GRANT SELECT ON public.t100_v40_incident_recovery_evidence "
                           "TO t100_live_executor_runtime")
        await conn.execute("GRANT SELECT ON public.candles TO t100_live_executor_runtime")
        await conn.execute("GRANT INSERT ON public.candles TO PUBLIC")
        breach = await verify(conn)
        assert "RUNTIME_CAN_READ_CANDLES" in breach["isolation_violations"]
        assert "T100_V40_SIGNAL_READER_HAS_INSERT_ON_CANDLES" in breach["isolation_violations"]
        assert "T100_V40_PAPER_READER_HAS_INSERT_ON_CANDLES" in breach["isolation_violations"]
        assert "T100_V40_GUARDIAN_READER_HAS_INSERT_ON_CANDLES" in breach["isolation_violations"]
        with pytest.raises(Exception, match="V40_SCHEMA_ISOLATION_VIOLATION"):
            await apply(conn)
    finally:
        await conn.close()
        await reset_public_schema()


@pytest.mark.asyncio
async def test_empty_database_is_built_in_production_order():
    await reset_public_schema()
    conn = await _owner()
    try:
        await create_login_roles(conn)
        done = await apply(conn)
        assert done["verified"] is True, next(
            (s for s in done["steps"] if s["action"] == "HALT"), done["isolation_violations"])
        assert [e["step"] for e in done["executed"]] == ordered_steps()
        assert (await apply(conn))["executed"] == []
    finally:
        await conn.close()
        await reset_public_schema()


def test_missing_catalog_is_a_redacted_halt(tmp_path):
    from app.t100_v40_schema_reconciliation import V40SchemaReconciliationHalted
    with pytest.raises(V40SchemaReconciliationHalted,
                       match="V40_SCHEMA_EXPECTED_CATALOG_UNAVAILABLE"):
        load_expected(tmp_path / "missing.json")
    data = json.loads(CATALOG_PATH.read_text())
    data["steps"][ABSENT[-1]]["source_sha256"] = "0" * 64
    stale = tmp_path / "stale.json"
    stale.write_text(json.dumps(data))
    with pytest.raises(V40SchemaReconciliationHalted,
                       match="V40_SCHEMA_EXPECTED_CATALOG_STALE"):
        load_expected(stale)


@pytest.mark.asyncio
async def test_unrecorded_dml_without_catalog_identity_cannot_be_adopted():
    await reset_public_schema()
    conn = await _owner()
    try:
        await _production_like(conn)
        await conn.execute("DELETE FROM schema_migrations WHERE filename=$1",
                           "025_promote_t100_a14_g0p5.sql")
        report = await verify(conn)
        step = next(s for s in report["steps"]
                    if s["step"] == "025_promote_t100_a14_g0p5.sql")
        assert step["expected_items"] == 0
        assert (step["status"], step["action"]) == ("PRESENT", "HALT")
        done = await apply(conn)
        assert all(e["step"] != "025_promote_t100_a14_g0p5.sql"
                   for e in done["executed"])
        assert not any(s in done["executed"] for s in ABSENT)
    finally:
        await conn.close()
        await reset_public_schema()
