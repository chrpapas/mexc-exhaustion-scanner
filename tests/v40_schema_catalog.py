"""Generate the pinned expected V40 catalog on isolated PostgreSQL (TEST ONLY).

Applies every repository migration step by step (the production order of
``app.t100_v40_schema_reconciliation.ordered_steps``) to an empty public
schema, snapshots the catalog after each step, attributes every final object
or privilege to the step that last set it. Source hashes pin every migration
and operator grant body. Guarded by the CI-only loopback check of
``tests.v40_app_postgres``. Reconciliation deliberately does not infer that a
migration is safe to rerun on populated data from a catalog-only probe.

Regenerate with the isolated workflow environment and
T100_V40_WRITE_SCHEMA_CATALOG=yes; the test rewrites the deploy/ file.
"""
from __future__ import annotations

from typing import Any

from app.t100_v40_schema_reconciliation import (
    ROOT,
    operator_statements,
    ordered_steps,
    snapshot,
    source_sha256,
)
from tests.test_t100_live_v40_postgres_integration import TEST_PASSWORD, require_isolated_ci
from tests.v40_app_postgres import LOGIN_ROLES, _owner, reset_public_schema


async def create_login_roles(conn: Any) -> None:
    # Earlier CI suites share this throwaway cluster and may have created
    # the executor with PostgreSQL's default INHERIT. Normalize only the
    # isolated fixtures, never relax the production reconciliation check.
    require_isolated_ci()
    # The CI service is port-mapped from localhost into a Docker network;
    # the server-side address is therefore not necessarily loopback. Check
    # the actual asyncpg client endpoint, not the server's container address.
    if getattr(conn, "_addr", None) != ("127.0.0.1", 5432) or not await conn.fetchval(
        "SELECT current_database() = 'mexc_exhaustion' "
        "AND current_user = 'postgres'"
    ):
        raise RuntimeError("V40_SCHEMA_FIXTURE_CONNECTION_NOT_ISOLATED")
    for role in LOGIN_ROLES:
        await conn.execute(f"""
            DO $role$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{role}') THEN
                CREATE ROLE {role} LOGIN PASSWORD '{TEST_PASSWORD}'
                  NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT;
              END IF;
              ALTER ROLE {role} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
                NOREPLICATION NOINHERIT NOBYPASSRLS CONNECTION LIMIT -1;
            END $role$""")


async def run_step(conn: Any, step: str, *, record: bool = True) -> None:
    if step.startswith("operator:"):
        for statement in operator_statements(step):
            await conn.execute(statement)
        return
    sql = (ROOT / "migrations" / step).read_text(encoding="utf-8")
    async with conn.transaction():
        await conn.execute(sql)
        if record:
            await conn.execute(
                "INSERT INTO schema_migrations(filename) VALUES ($1) "
                "ON CONFLICT (filename) DO NOTHING", step)


async def apply_steps(conn: Any, steps: list[str]) -> None:
    await conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
        filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())""")
    for step in steps:
        await run_step(conn, step)


async def generate() -> dict[str, Any]:
    steps = ordered_steps()
    await reset_public_schema()
    conn = await _owner()
    try:
        await create_login_roles(conn)
        await conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())""")
        base = await snapshot(conn)
        history: list[dict[str, str]] = []
        for step in steps:
            await run_step(conn, step)
            history.append(await snapshot(conn))
        final = history[-1]
        owner_of: dict[str, str] = {}
        previous = base
        for step, state in zip(steps, history):
            for key, value in state.items():
                if previous.get(key) != value:
                    owner_of[key] = step
            previous = state
        items = {step: {} for step in steps}
        for key, value in final.items():
            if key in owner_of:                  # pre-existing registry table excluded
                items[owner_of[key]][key] = value
    finally:
        await conn.close()
        await reset_public_schema()
    return {
        "document": "V40_SCHEMA_EXPECTED_CATALOG",
        "generated_on": "isolated PostgreSQL via tests/v40_schema_catalog.py",
        "steps_order": steps,
        "steps": {s: {"items": dict(sorted(items[s].items())),
                      "source_sha256": source_sha256(s)} for s in steps},
    }
