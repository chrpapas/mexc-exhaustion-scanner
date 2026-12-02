"""Explicit scanner-owner migration of isolated, nonauthorizing incident archive."""
from importlib.resources import files
from typing import Any, Mapping

FLAG="T100_V40_MIGRATE_INCIDENT_046_ONCE"
TABLE="public.t100_v40_incident_recovery_evidence"
SHAPE_SQL="""
SELECT c.relkind='r' AND pg_get_userbyid(c.relowner)='mexc_scanner' AS owner_ok,
 (SELECT array_agg(a.attname::text ORDER BY a.attnum) FROM pg_attribute a
  WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped)
   = ARRAY['signal_id','symbol','external_oid','evidence_sha256','evidence','created_at'] AS columns_ok,
 EXISTS(SELECT 1 FROM pg_constraint p WHERE p.conrelid=c.oid AND p.contype='p') AS pk_ok,
 EXISTS(SELECT 1 FROM pg_trigger t WHERE t.tgrelid=c.oid
  AND t.tgname='t100_v40_incident_evidence_no_mutation' AND NOT t.tgisinternal
  AND t.tgenabled='O' AND t.tgtype=58) AS trigger_ok,
 has_table_privilege('t100_live_executor_runtime',c.oid,'SELECT') AS select_ok,
 has_table_privilege('t100_live_executor_runtime',c.oid,'INSERT') AS insert_ok,
 NOT has_table_privilege('t100_live_executor_runtime',c.oid,'UPDATE,DELETE,TRUNCATE,TRIGGER') AS no_mutation,
 NOT has_schema_privilege('t100_live_executor_runtime','public','CREATE') AS no_ddl
FROM pg_class c WHERE c.oid=to_regclass('public.t100_v40_incident_recovery_evidence')
"""

def enabled(env:Mapping[str,str])->bool:
    return (env.get(FLAG)=="true"
        and env.get("T100_V40_RENDER_SCANNER_ENABLED")=="true"
        and env.get("T100_EXECUTION_MODE")=="paper"
        and env.get("T100_LIVE_ORDER_API_ENABLED")=="false"
        and env.get("T100_LIVE_KILL_SWITCH")=="true"
        and env.get("EXECUTION_ENABLED")=="false"
        and env.get("TRADING_MODE")=="paper")

async def migrate_scanner_046_once(pool:Any,env:Mapping[str,str])->str:
    if not enabled(env):
        return "V40_046_OPT_IN_REQUIRED"
    stage="ASSET"
    try:
        sql=files("app").joinpath("v40_incident_046.sql").read_text(encoding="utf-8")
        if ("CREATE TABLE "+TABLE not in sql or "COMMIT;" in sql
            or "\\i" in sql or "DROP TABLE" in sql or "ALTER TABLE" in sql):
            raise ValueError("UNREVIEWED_BUNDLE")
        stage="OWNER"
        async with pool.acquire() as conn:
            async with conn.transaction(isolation="serializable"):
                if (await conn.fetchval("SELECT current_user")!="mexc_scanner"
                    or await conn.fetchval("SELECT current_database()")!="mexc_exhaustion"
                    or await conn.fetchval("SELECT current_setting('transaction_read_only')")!="off"
                    or await conn.fetchval("SELECT has_schema_privilege(current_user,'public','CREATE')") is not True
                    or await conn.fetchval("SELECT to_regrole('t100_live_executor_runtime') IS NOT NULL") is not True):
                    return "V40_046_OWNER_OR_ROLE_INVALID"
                await conn.execute("SET LOCAL lock_timeout='5s'")
                await conn.execute("SET LOCAL statement_timeout='15s'")
                await conn.execute("SELECT pg_advisory_xact_lock(10040,46)")
                stage="DDL"
                exists=await conn.fetchval("SELECT to_regclass($1) IS NOT NULL",TABLE)
                if exists is False:
                    await conn.execute(sql)
                elif exists is not True:
                    raise ValueError("INVALID_EXISTENCE")
                stage="VERIFY"
                row=await conn.fetchrow(SHAPE_SQL)
                if row is None or not all(row[k] is True for k in (
                    "owner_ok","columns_ok","pk_ok","trigger_ok","select_ok","insert_ok","no_mutation","no_ddl")):
                    raise ValueError("ARCHIVE_SHAPE_OR_GRANTS_INVALID")
        return "V40_046_ALREADY_PRESENT_VERIFIED" if exists else "V40_046_COMMITTED_VERIFIED"
    except Exception:
        return "V40_046_HALTED_"+stage
