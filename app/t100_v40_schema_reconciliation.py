"""Idempotent V40 schema and grants verification/reconciliation (operator-run).

NEVER imported by a Render worker. GET-free; no exchange access; grants no
trading permission.

Production may contain objects of numbered migrations that the
``schema_migrations`` registry does not record (applied by earlier operator
tools), so ``Database.migrate()`` would try to re-run them, and several are
not re-runnable (plain CREATE TABLE/FUNCTION). This procedure compares the
live catalog with a pinned expected catalog, attributed per migration step,
that is generated from the repository migrations on isolated PostgreSQL
(``deploy/v40_schema_expected_catalog.json``; ``tests`` regenerate and compare
it). For every step, in the production order (signal-reader baseline grants
before 045; runtime and journal grants after the migrations):

  RECORDED          registry row present; its objects are verified too
                    (missing ones are reported as RECORDED_DRIFT)
  PRESENT           unrecorded, every expected object/privilege present and
                    identical -> RECORD (adopt; the SQL is NOT re-run)
  ABSENT            unrecorded, none present -> APPLY (the same SQL and
                    registry insert as Database.migrate)
  PARTIAL/DRIFT     HALT; never rerun a migration against populated data to
                    attempt repair (a catalog probe cannot prove that safe)
  BLOCKED           a role the step grants to does not exist -> HALT

Only the four explicitly SHA-pinned create-only migrations 027..030 and
reviewed V40 DDL/grant migrations 031..047 may be adopted with RECORD.
An unrecorded migration with no catalog identity is unprovable and HALTs,
except during a genuinely empty-database bootstrap where every step is APPLY.

``--verify`` is read-only (READ ONLY, REPEATABLE READ). ``--apply`` executes
the plan in order under the migration advisory lock, replans after every step,
stops at the first HALT or isolation breach, then verifies again; a second run
has nothing to do. Isolation is always checked with effective privileges: the
runtime role cannot read scanner tables and the readers hold no write privilege.

Usage (owner DSN only from the environment, never a flag):
  T100_V40_SCHEMA_OWNER_DSN=... python -m app.t100_v40_schema_reconciliation --verify
  T100_V40_SCHEMA_OWNER_DSN=... python -m app.t100_v40_schema_reconciliation \
      --apply --confirm "RECONCILE V40 SCHEMA AND GRANTS"
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any

from app.t100_live_db_inspect import EXPECTED_DATABASE

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "deploy" / "v40_schema_expected_catalog.json"
APP_ROLES = (
    "t100_live_executor_runtime",
    "t100_v40_signal_reader",
    "t100_v40_guardian_reader",
    "t100_v40_guardian_incident_writer",
    "t100_v40_paper_reader",
)
READER_ROLES = (
    "t100_v40_signal_reader", "t100_v40_paper_reader", "t100_v40_guardian_reader",
)
SCANNER_TABLES = ("candles", "t100_p2_signals")
WRITE_PRIVILEGES = ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
LOCK_SQL = "SELECT pg_advisory_lock(hashtext('mexc_exhaustion_schema_migrations'))"
UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('mexc_exhaustion_schema_migrations'))"
CONFIRM = "RECONCILE V40 SCHEMA AND GRANTS"
OPERATOR_BASELINE = "operator:signal_reader_baseline_grants"
OPERATOR_RUNTIME = "operator:runtime_grants_template"
OPERATOR_JOURNAL = "operator:journal_runtime_grants"

# These four older migrations were independently reviewed as create-only SQL.
# Production has their exact objects but no registry rows. Never extend this
# exception by numeric range alone or adopt a modified migration body.
OLDER_CREATE_ONLY_ADOPTION = {
    "027_t100_live_order_intents.sql":
        "e75b55fb302615346d794def2c69455aec791c1cac6d6f8974c46f7beb9f1b99",
    "028_t100_live_vol30_h4.sql":
        "df9cdb5b4041fae3d10b50f403c8fa62981aa5df1fc280793ad667a01f236e1d",
    "029_t100_live_durable_state.sql":
        "e57dc7e19499ad6ad511152de36db36280cff6ca1be577a4f0599372bc05884c",
    "030_t100_live_executor_lease.sql":
        "d1c8cf6698adea0476d5ad05f3cbe8c8638118b7e0aea5361e79f3dbb57559c3",
}


class V40SchemaReconciliationHalted(RuntimeError):
    """Fixed codes only; never a DSN, password or SQL error text."""


# ----------------------------------------------------------------------
# Catalog snapshot (read-only)
# ----------------------------------------------------------------------
_ROLE_LIST = "ARRAY[" + ",".join(f"'{r}'" for r in APP_ROLES) + "]"
_READER_LIST = "ARRAY[" + ",".join(f"'{r}'" for r in READER_ROLES) + "]"
_WRITE_LIST = "ARRAY[" + ",".join(f"'{p}'" for p in WRITE_PRIVILEGES) + "]"
CATALOG_QUERIES = {
    "table": """
        SELECT c.relname AS k, c.relkind::text AS v FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p','S')""",
    "view": """
        SELECT c.relname AS k, pg_get_viewdef(c.oid, true) AS v FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind='v'""",
    "column": """
        SELECT c.relname||'.'||a.attname AS k,
               format_type(a.atttypid,a.atttypmod)||CASE WHEN a.attnotnull
                 THEN ' NOT NULL' ELSE '' END||' DEFAULT '||
                 COALESCE(pg_get_expr(d.adbin,d.adrelid),'') AS v
        FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_attrdef d ON d.adrelid=a.attrelid AND d.adnum=a.attnum
        WHERE n.nspname='public' AND c.relkind IN ('r','p') AND a.attnum>0
          AND NOT a.attisdropped""",
    "index": """
        SELECT ic.relname AS k, pg_get_indexdef(i.indexrelid)||
               ' valid='||i.indisvalid::text||' ready='||i.indisready::text AS v
        FROM pg_index i JOIN pg_class ic ON ic.oid=i.indexrelid
        JOIN pg_namespace n ON n.oid=ic.relnamespace WHERE n.nspname='public'""",
    "constraint": """
        SELECT c.relname||'.'||k.conname AS k, pg_get_constraintdef(k.oid) AS v
        FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public'""",
    "function": """
        SELECT p.oid::regprocedure::text AS k,
               md5(p.prosrc)||' security_definer='||p.prosecdef::text||
               ' volatility='||p.provolatile::text||' strict='||p.proisstrict::text AS v
        FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='public'""",
    "trigger": """
        SELECT c.relname||'.'||t.tgname AS k,
               pg_get_triggerdef(t.oid)||' enabled='||t.tgenabled::text AS v
        FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND NOT t.tgisinternal""",
    "grant": f"""
        SELECT c.relname||'|'||CASE WHEN a.grantee=0 THEN 'PUBLIC'
                 ELSE a.grantee::regrole::text END||'|'||a.privilege_type AS k,
               'grantable='||a.is_grantable::text AS v
        FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace,
             aclexplode(c.relacl) a
        WHERE n.nspname='public' AND (a.grantee=0 OR a.grantee::regrole::text = ANY({_ROLE_LIST}))""",
    "column_grant": f"""
        SELECT c.relname||'.'||t.attname||'|'||a.grantee::regrole::text||'|'||a.privilege_type AS k,
               'grantable='||a.is_grantable::text AS v
        FROM pg_attribute t JOIN pg_class c ON c.oid=t.attrelid
        JOIN pg_namespace n ON n.oid=c.relnamespace, aclexplode(t.attacl) a
        WHERE n.nspname='public' AND a.grantee::regrole::text = ANY({_ROLE_LIST})""",
    "database_grant": f"""
        SELECT a.grantee::regrole::text||'|'||a.privilege_type AS k,
               'grantable='||a.is_grantable::text AS v
        FROM pg_database d, aclexplode(d.datacl) a
        WHERE d.datname=current_database() AND a.grantee::regrole::text = ANY({_ROLE_LIST})""",
    "schema_grant": f"""
        SELECT a.grantee::regrole::text||'|'||a.privilege_type AS k,
               'grantable='||a.is_grantable::text AS v
        FROM pg_namespace s, aclexplode(s.nspacl) a
        WHERE s.nspname='public' AND a.grantee::regrole::text = ANY({_ROLE_LIST})""",
    "role": f"""
        SELECT rolname||'|connection_limit' AS k, rolconnlimit::text AS v
        FROM pg_roles WHERE rolname = ANY({_ROLE_LIST})""",
}


async def snapshot(conn: Any) -> dict[str, str]:
    """Flat {kind:key -> definition} of the public schema and app-role ACLs."""
    out: dict[str, str] = {}
    for kind, sql in CATALOG_QUERIES.items():
        for row in await conn.fetch(sql):
            out[f"{kind}:{row['k']}"] = str(row["v"])
    return out


# ----------------------------------------------------------------------
# Steps (the production order)
# ----------------------------------------------------------------------
def migration_files() -> list[str]:
    return sorted(p.name for p in (ROOT / "migrations").glob("*.sql"))


def operator_statements(step: str) -> tuple[str, ...]:
    if step == OPERATOR_BASELINE:
        from app.t100_v40_signal_reader_role_provision import grant_sql
        return tuple(grant_sql())
    if step == OPERATOR_RUNTIME:
        from app.t100_live_role_setup import pinned_grants
        return (pinned_grants(),)
    if step == OPERATOR_JOURNAL:
        from app.t100_v40_journal_runtime_grants import GRANTS
        return tuple(GRANTS)
    raise V40SchemaReconciliationHalted("V40_SCHEMA_UNKNOWN_OPERATOR_STEP")


def ordered_steps(files: list[str] | None = None) -> list[str]:
    files = files or migration_files()
    steps: list[str] = []
    for name in files:
        if name.startswith("045_"):
            steps.append(OPERATOR_BASELINE)
        steps.append(name)
    return steps + [OPERATOR_RUNTIME, OPERATOR_JOURNAL]


def source_sha256(step: str) -> str:
    if step.startswith("operator:"):
        payload = "\0".join(operator_statements(step)).encode()
    else:
        payload = (ROOT / "migrations" / step).read_bytes()
    return hashlib.sha256(payload).hexdigest()


def load_expected(path: Path = CATALOG_PATH) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
        stale = data.get("steps_order") != ordered_steps() or any(
            data["steps"][step].get("source_sha256") != source_sha256(step)
            for step in data["steps_order"]
        )
    except (OSError, ValueError, KeyError, TypeError):
        raise V40SchemaReconciliationHalted(
            "V40_SCHEMA_EXPECTED_CATALOG_UNAVAILABLE") from None
    if stale:
        raise V40SchemaReconciliationHalted("V40_SCHEMA_EXPECTED_CATALOG_STALE")
    return data


def _roles_for(items: dict[str, str]) -> set[str]:
    roles = set()
    for key in items:
        kind, _, rest = key.partition(":")
        if kind in ("grant", "column_grant"):
            role = rest.split("|")[1]
        elif kind in ("database_grant", "schema_grant"):
            role = rest.split("|")[0]
        else:
            continue
        if role != "PUBLIC":
            roles.add(role)
    return roles


async def assess(conn: Any, expected: dict[str, Any], *, bootstrap: bool = False) -> dict[str, Any]:
    """Classify every step and the isolation invariants (read-only)."""
    if await conn.fetchval("SELECT current_database()") != EXPECTED_DATABASE:
        raise V40SchemaReconciliationHalted("V40_SCHEMA_WRONG_DATABASE")
    live = await snapshot(conn)
    registry_exists = await conn.fetchval(
        "SELECT to_regclass('public.schema_migrations') IS NOT NULL")
    recorded = set() if not registry_exists else {
        r["filename"] for r in await conn.fetch("SELECT filename FROM public.schema_migrations")}
    roles = {r["rolname"] for r in await conn.fetch(
        "SELECT rolname FROM pg_roles WHERE rolname = ANY($1::text[])", list(APP_ROLES))}
    unsafe_roles = await conn.fetch("""
        SELECT rolname FROM pg_roles WHERE rolname=ANY($1::text[]) AND (
          NOT rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb OR rolcreaterole
          OR rolreplication OR rolbypassrls)""", list(APP_ROLES))
    steps = []
    for name in expected["steps_order"]:
        spec = expected["steps"][name]
        items: dict[str, str] = spec["items"]
        present = [k for k, v in items.items() if live.get(k) == v]
        differing = [
            k for k, v in items.items()
            if k in live and live[k] != v
            and not (k.startswith("role:") and live[k] == "-1")
        ]
        missing_roles = sorted(_roles_for(items) - roles)
        is_operator = name.startswith("operator:")
        if not is_operator and name in recorded:
            status = "RECORDED" if len(present) == len(items) else "RECORDED_DRIFT"
        elif missing_roles:
            status = "BLOCKED"
        elif is_operator and len(present) == len(items):
            status = "PRESENT"
        elif bootstrap:
            status = "ABSENT"
        elif len(present) == len(items):
            status = "PRESENT"
        elif not present and not differing:
            status = "ABSENT"
        else:
            status = "PARTIAL"
        adoptable = (
            name[:3].isdigit() and 31 <= int(name[:3]) <= 47
        ) or (
            name in OLDER_CREATE_ONLY_ADOPTION
            and spec["source_sha256"] == OLDER_CREATE_ONLY_ADOPTION[name]
            and source_sha256(name) == OLDER_CREATE_ONLY_ADOPTION[name]
        )
        if status == "RECORDED" or (is_operator and status == "PRESENT"):
            action = "NONE"
        elif status == "PRESENT" and adoptable and items:
            action = "RECORD"
        elif status == "ABSENT" or (
            name in (
                "054_v40_guardian_retirement_monitoring_grants.sql",
                "055_v40_guardian_connection_isolation.sql",
            )
            and status=="PARTIAL" and not differing
        ):
            # These steps contain only idempotent GRANT/ALTER ROLE limits.
            # A database may already have a manually provisioned subset;
            # reissuing the reviewed values cannot mutate data or weaken an
            # existing privilege. Any differing privilege still HALTS.
            action = "APPLY"
        else:
            action = "HALT"
        steps.append({
            "step": name, "status": status, "action": action,
            "expected_items": len(items), "present_items": len(present),
            "differing": sorted(differing)[:10],
            "missing": sorted(k for k in items if k not in live)[:10],
            "missing_roles": missing_roles,
        })
    isolation = [f"UNSAFE_ROLE_ATTRIBUTES_{r['rolname'].upper()}" for r in unsafe_roles]
    for table in SCANNER_TABLES:
        if await conn.fetchval(
            "SELECT to_regclass($1) IS NOT NULL", "public." + table,
        ) and "t100_live_executor_runtime" in roles and await conn.fetchval(
            "SELECT has_table_privilege('t100_live_executor_runtime', $1, 'SELECT') "
            "OR has_any_column_privilege('t100_live_executor_runtime', $1, 'SELECT')",
            "public." + table,
        ):
            isolation.append(f"RUNTIME_CAN_READ_{table.upper()}")
    reader_writes = await conn.fetch(f"""
        SELECT r.rolname, c.relname, p.privilege
        FROM pg_roles r CROSS JOIN pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        CROSS JOIN UNNEST({_WRITE_LIST}) AS p(privilege)
        WHERE r.rolname=ANY({_READER_LIST}) AND n.nspname='public'
          AND c.relkind IN ('r','p') AND (
            has_table_privilege(r.oid,c.oid,p.privilege)
            OR (p.privilege IN ('INSERT','UPDATE','REFERENCES')
                AND has_any_column_privilege(r.oid,c.oid,p.privilege)))""")
    isolation.extend(
        f"{row['rolname'].upper()}_HAS_{row['privilege']}_ON_{row['relname'].upper()}"
        for row in reader_writes
    )
    for role in READER_ROLES:
        if role in roles and await conn.fetchval(
            "SELECT has_schema_privilege($1,'public','CREATE')", role,
        ):
            isolation.append(f"{role.upper()}_HAS_SCHEMA_CREATE")
        if role in roles and await conn.fetchval(
            "SELECT has_database_privilege($1,current_database(),'CREATE')", role,
        ):
            isolation.append(f"{role.upper()}_HAS_DATABASE_CREATE")
    plan = [s for s in steps if s["action"] != "NONE"]
    halted = next((s["step"] for s in plan if s["action"] == "HALT"), None)
    return {
        "database": EXPECTED_DATABASE,
        "server_version": await conn.fetchval("SHOW server_version"),
        "steps": steps,
        "plan": [{"step": s["step"], "action": s["action"]} for s in plan],
        "first_halt": halted,
        "isolation_violations": sorted(set(isolation)),
        "verified": not plan and not isolation,
    }


async def verify(
    conn: Any, expected: dict[str, Any] | None = None, *, bootstrap: bool = False,
) -> dict[str, Any]:
    expected = expected or load_expected()
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        return await assess(conn, expected, bootstrap=bootstrap)


async def _empty_bootstrap(conn: Any) -> bool:
    objects = await conn.fetchval("""
        SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname='public' AND c.relkind IN ('r','p','v','S')
          AND c.relname<>'schema_migrations'""")
    registry = await conn.fetchval(
        "SELECT to_regclass('public.schema_migrations') IS NOT NULL")
    recorded = registry and await conn.fetchval(
        "SELECT count(*)<>0 FROM public.schema_migrations")
    return objects == 0 and not recorded


async def apply(conn: Any, expected: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute the plan in order under the migration lock; stop at a HALT."""
    expected = expected or load_expected()
    executed: list[dict[str, str]] = []
    await conn.execute(LOCK_SQL)
    try:
        bootstrap = await _empty_bootstrap(conn)
        report = await verify(conn, expected, bootstrap=bootstrap)
        if report["isolation_violations"]:
            raise V40SchemaReconciliationHalted("V40_SCHEMA_ISOLATION_VIOLATION")
        await conn.execute("""CREATE TABLE IF NOT EXISTS schema_migrations (
            filename text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())""")
        while report["plan"]:
            item = report["plan"][0]
            step, action = item["step"], item["action"]
            if action == "HALT":
                break
            if step == OPERATOR_JOURNAL:
                from app.t100_v40_journal_runtime_grants import apply as apply_journal_grants
                await apply_journal_grants(conn)
            elif step.startswith("operator:"):
                for statement in operator_statements(step):
                    await conn.execute(statement)
            elif action == "RECORD":
                await conn.execute(
                    "INSERT INTO schema_migrations(filename) VALUES ($1) "
                    "ON CONFLICT (filename) DO NOTHING", step)
            else:
                # Same semantics as app.db.Database.migrate; only wholly ABSENT.
                sql = (ROOT / "migrations" / step).read_text(encoding="utf-8")
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        "INSERT INTO schema_migrations(filename) VALUES ($1) "
                        "ON CONFLICT (filename) DO NOTHING", step)
            executed.append({"step": step, "action": action})
            report = await verify(conn, expected, bootstrap=bootstrap)
            if report["isolation_violations"]:
                raise V40SchemaReconciliationHalted("V40_SCHEMA_ISOLATION_VIOLATION")
            if any(s["step"] == step and s["action"] != "NONE" for s in report["steps"]):
                raise V40SchemaReconciliationHalted("V40_SCHEMA_STEP_NOT_VERIFIED_AFTER_APPLY")
    finally:
        await conn.execute(UNLOCK_SQL)
    final = await verify(conn, expected)
    final["executed"] = executed
    return final


async def _main(args: argparse.Namespace) -> int:
    import asyncpg

    dsn = os.environ.get("T100_V40_SCHEMA_OWNER_DSN", "")
    if not dsn:
        print(json.dumps({"status": "V40_SCHEMA_OWNER_DSN_REQUIRED"}))
        return 2
    conn = await asyncpg.connect(dsn, timeout=10)
    try:
        if args.apply:
            if args.confirm != CONFIRM:
                print(json.dumps({"status": "V40_SCHEMA_APPLY_CONFIRMATION_REQUIRED"}))
                return 2
            report = await apply(conn)
        else:
            report = await verify(conn)
    except V40SchemaReconciliationHalted as error:
        print(json.dumps({"status": str(error)}))
        return 2
    finally:
        await conn.close()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["verified"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm", default="")
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
