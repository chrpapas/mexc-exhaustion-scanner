"""Isolated PostgreSQL 16 harness for V40 application tests (TEST ONLY).

Runs only under the same CI-only loopback guard as the existing real-PG suites
(``require_isolated_ci``): 127.0.0.1:5432, database ``mexc_exhaustion``,
throwaway password, paper/kill-switch environment, no MEXC credentials and no
DATABASE_URL. It rebuilds the ``public`` schema from the repository migrations
through the production runner (``app.db.Database.migrate``) and provisions the
separated roles with the real operator modules, in the order production needs:

1. create the login roles (operator step; throwaway password here);
2. ``Database.migrate()`` applies 001..044 and stops at 045, which requires
   the signal-reader baseline grants (``V40_EXIT_READER_BASELINE_GRANTS_UNVERIFIED``);
3. apply ``t100_v40_signal_reader_role_provision.grant_sql()``;
4. ``Database.migrate()`` again applies 045..end;
5. apply the hash-pinned runtime grants template
   (``t100_live_role_setup.pinned_grants()``);
6. apply the 031/032 four-slot journal runtime grants exactly as the
   operator module ``t100_v40_journal_runtime_grants`` defines them.

The schema is reset to empty afterwards so other real-PG suites, which apply
their own migration subsets, are unaffected.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import asyncpg

from tests.test_t100_live_v40_postgres_integration import (
    TEST_PASSWORD,
    require_isolated_ci,
)

ROOT = Path(__file__).resolve().parents[1]
DATABASE = "mexc_exhaustion"
OWNER_DSN = f"postgresql://postgres:{TEST_PASSWORD}@127.0.0.1:5432/{DATABASE}"
LOGIN_ROLES = (
    "t100_live_executor_runtime",
    "t100_v40_signal_reader",
    "t100_v40_guardian_reader",
    "t100_v40_guardian_incident_writer",
    "t100_v40_paper_reader",
)
EXPECTED_FIRST_STOP = "V40_EXIT_READER_BASELINE_GRANTS_UNVERIFIED"


async def _owner() -> asyncpg.Connection:
    require_isolated_ci()
    conn = await asyncpg.connect(OWNER_DSN, timeout=5)
    if await conn.fetchval("SELECT current_database()") != DATABASE:
        await conn.close()
        raise RuntimeError("V40_APP_PG_INCORRECT_DATABASE")
    return conn


async def reset_public_schema() -> None:
    conn = await _owner()
    try:
        await conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        await conn.execute("CREATE SCHEMA public AUTHORIZATION pg_database_owner")
        await conn.execute("GRANT USAGE ON SCHEMA public TO PUBLIC")
        for role in LOGIN_ROLES:
            if await conn.fetchval("SELECT to_regrole($1) IS NOT NULL", role):
                await conn.execute(f"REVOKE ALL ON DATABASE {DATABASE} FROM {role}")
                await conn.execute(f"REVOKE ALL ON SCHEMA public FROM {role}")
    finally:
        await conn.close()


async def provision_full_schema(*, extra_grants: tuple[str, ...] = ()) -> dict[str, Any]:
    """Fresh schema + every repository migration + operator role grants."""
    from app.db import Database
    from app.t100_live_role_setup import pinned_grants
    from app.t100_v40_journal_runtime_grants import GRANTS as JOURNAL_GRANTS
    from app.t100_v40_signal_reader_role_provision import grant_sql

    await reset_public_schema()
    conn = await _owner()
    try:
        for role in LOGIN_ROLES:
            await conn.execute(f"""
                DO $role$ BEGIN
                  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='{role}') THEN
                    CREATE ROLE {role} LOGIN PASSWORD '{TEST_PASSWORD}'
                      NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOINHERIT;
                  END IF;
                END $role$""")
    finally:
        await conn.close()

    database = Database(OWNER_DSN)
    await database.connect()
    first_stop = None
    try:
        try:
            await database.migrate()
        except asyncpg.exceptions.RaiseError as error:
            first_stop = str(error)
        if first_stop != EXPECTED_FIRST_STOP:
            raise RuntimeError("V40_APP_PG_MIGRATION_ORDER_CHANGED")
        conn = await _owner()
        try:
            for statement in grant_sql():
                await conn.execute(statement)
        finally:
            await conn.close()
        await database.migrate()
        applied = [
            r["filename"] for r in await database.pool.fetch(
                "SELECT filename FROM schema_migrations ORDER BY filename",
            )
        ]
    finally:
        await database.close()

    conn = await _owner()
    try:
        await conn.execute(pinned_grants())
        for statement in JOURNAL_GRANTS:
            await conn.execute(statement)
        for statement in extra_grants:
            await conn.execute(statement)
    finally:
        await conn.close()
    return {"first_stop": first_stop, "applied": applied}


async def role_pool(role: str, *, readonly: bool, size: int = 2) -> asyncpg.Pool:
    """Pool logged in as one separated role (throwaway CI password)."""
    require_isolated_ci()
    settings = {"default_transaction_read_only": "on"} if readonly else {}
    return await asyncpg.create_pool(
        host="127.0.0.1", port=5432, user=role, password=TEST_PASSWORD,
        database=DATABASE, min_size=1, max_size=size, timeout=5,
        server_settings=settings,
    )


def migration_files() -> list[str]:
    return sorted(path.name for path in (ROOT / "migrations").glob("*.sql"))
