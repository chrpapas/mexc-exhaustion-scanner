"""Operator CLI: EUL789 forensic preview, one-time retirement, readback.

Run from the portfolio worker's Render Shell with the SAME existing
production credentials used by the worker. All commands are GET/SELECT-only
until an explicitly typed ``--apply`` command. The apply is one transaction,
archives the original rows instead of deleting them, never touches the
immutable dispatch claim and never posts an order.

Examples (see deploy/README.v40-portfolio-application.md):

  python -m app.t100_v40_legacy_retirement_cli --preview
  python -m app.t100_v40_legacy_retirement_cli --verify
  python -m app.t100_v40_legacy_retirement_cli --verify-guardian
  python -m app.t100_v40_legacy_retirement_cli --apply \
      --confirm "RETIRE EUL789 PROVEN_NONTRADE"

``--apply`` additionally requires
``T100_V40_LEGACY_RETIREMENT_APPLY_APPROVED=yes`` in the environment. The
output never contains order/position identifiers, SQL text, credentials or
raw venue payloads; exact identifiers remain inside the durable archive.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from typing import Any, Mapping

from app.t100_v40_eul789_forensic_readonly import (
    FLAG, SIGNAL_ID, STATUS_PROVEN_COMPLETED, STATUS_PROVEN_NONTRADE,
    V40Eul789ForensicGetOnly,
)
from app.t100_v40_legacy_retirement import (
    APPLY_FLAG, STATUS_ALREADY_APPLIED, STATUS_APPLIED, STATUS_VERIFIED,
    apply_eul789_retirement, preview_eul789_retirement,
    read_eul789_retirement_consistency,
)
from app.t100_v40_account_uid_binding import read_v40_account_uid_binding
from app.t100_live_guardian_readonly_once import GetOnlyMexcTransport


_SAFE_DETAIL_KEYS = (
    "provenance", "order_state", "entry_order_state",
    "opened_contracts", "closed_contracts", "close_order_count",
    "order_history_rows", "position_history_rows", "finished_stop_rows",
)
_SAFE_TOP_KEYS = (
    "status", "classification", "reason", "signal_id", "symbol",
    "external_oid_sha256", "evidence_sha256", "stable", "venue_passes",
    "sql_topology_verified", "passes", "retirement_preview", "retirement",
    "archived_rows", "archived_rows_total", "read_only", "verified",
    "retirements", "epoch_current", "claim_and_guardian_archives_intact",
    "classification", "accounting_status", "failure_predicate",
    "retirement_failure_predicate", "guardian_latch_reset",
    "entry_allowed", "live_authorization",
    "mexc_posts", "database_writes",
)


def _redact(report: Mapping[str, Any]) -> dict[str, Any]:
    """Strip raw rows and account identifiers from stdout-safe JSON."""
    safe = {
        key: report[key] for key in _SAFE_TOP_KEYS if key in report
    }
    safe["details"] = {
        key: report.get("details", {}).get(key)
        for key in _SAFE_DETAIL_KEYS
        if key in (report.get("details") or {})
    }
    preview = safe.get("retirement_preview")
    if isinstance(preview, dict):
        safe["retirement_preview"] = {
            key: preview[key] for key in (
                "status", "classification", "reason", "signal_id", "symbol",
                "evidence_sha256", "eligible_for_apply",
                "required_confirmation", "apply_flag", "action",
                "archives_planned", "guardian_latch_reset", "entry_allowed",
                "live_authorization", "mexc_posts", "database_writes",
            ) if key in preview
        }
    return safe


def _config(env: Mapping[str, str], mode: str) -> tuple[bool, str]:
    if env.get(FLAG) != "true":
        return False, "EUL789_FORENSIC_FLAG_NOT_ENABLED"
    if env.get("T100_V40_ACCOUNT_PROFILE") != "DEDICATED_WEB_PILOT":
        return False, "EUL789_DEDICATED_PROFILE_REQUIRED"
    if mode=="verify-guardian":
        if not env.get("T100_V40_GUARDIAN_LEDGER_READONLY_DSN"):
            return False, "EUL789_GUARDIAN_READONLY_DSN_MISSING"
        return True, "OK"
    if not env.get("T100_V40_EXECUTOR_RUNTIME_DSN"):
        return False, "EUL789_EXECUTOR_RUNTIME_DSN_MISSING"
    key = env.get("MEXC_API_KEY", "")
    secret = env.get("MEXC_API_SECRET", "")
    pin = env.get("T100_V40_ACCOUNT_UID_SHA256", "")
    if len(key) < 12 or len(secret) < 16 or len(pin) != 64:
        return False, "EUL789_CREDENTIALS_OR_UID_PIN_INVALID"
    return True, "OK"


def _apply_approved(env: Mapping[str, str], confirmation: str) -> bool:
    return (
        env.get(APPLY_FLAG) == "yes"
        and type(confirmation) is str and bool(confirmation)
    )


async def _run(
    *, mode: str, confirmation: str, env: Mapping[str, str],
) -> dict[str, Any]:
    ok, reason = _config(env,mode)
    if not ok:
        return {"status": "V40_EUL789_RETIREMENT_CONFIG_INVALID",
                "reason": reason, "signal_id": SIGNAL_ID,
                "read_only": True, "database_writes": 0, "mexc_posts": 0,
                "entry_allowed": False, "live_authorization": False}
    import asyncpg
    import httpx

    pool = None
    readonly = mode != "apply"
    dsn_key = (
        "T100_V40_GUARDIAN_LEDGER_READONLY_DSN" if mode=="verify-guardian"
        else "T100_V40_EXECUTOR_RUNTIME_DSN" if readonly
        else "T100_V40_PORTFOLIO_WRITER_DSN"
    )
    if not env.get(dsn_key):
        return {"status": "V40_EUL789_RETIREMENT_CONFIG_INVALID",
                "reason": "EUL789_WRITER_DSN_MISSING" if not readonly
                else "EUL789_EXECUTOR_RUNTIME_DSN_MISSING",
                "signal_id": SIGNAL_ID, "read_only": readonly,
                "database_writes": 0, "mexc_posts": 0,
                "entry_allowed": False, "live_authorization": False}
    try:
        pool = await asyncpg.create_pool(
            dsn=env[dsn_key], ssl="require",
            min_size=1, max_size=1, timeout=12, command_timeout=60,
            server_settings=(
                {"default_transaction_read_only": "on"} if readonly else {}
            ),
        )
        if mode=="verify-guardian":
            return await read_eul789_retirement_consistency(
                pool,guardian_role=True,
            )
        async with httpx.AsyncClient(
            base_url=GetOnlyMexcTransport.BASE_URL, trust_env=False,
            follow_redirects=False, timeout=httpx.Timeout(10.0),
        ) as client:
            binding = await read_v40_account_uid_binding(
                key=env["MEXC_API_KEY"], secret=env["MEXC_API_SECRET"],
                pinned_uid_sha256=env["T100_V40_ACCOUNT_UID_SHA256"],
                client=client,
            )
            if binding.account_uid_bound is not True:
                return {"status": "V40_EUL789_RETIREMENT_ACCOUNT_UID_UNVERIFIED",
                        "signal_id": SIGNAL_ID, "read_only": True,
                        "database_writes": 0, "mexc_posts": 0,
                        "entry_allowed": False, "live_authorization": False}
            if mode == "verify":
                return await read_eul789_retirement_consistency(pool)
            reader = V40Eul789ForensicGetOnly(
                client, api_key=env["MEXC_API_KEY"],
                api_secret=env["MEXC_API_SECRET"],
            )
            if mode == "preview":
                return await asyncio.wait_for(
                    preview_eul789_retirement(pool=pool, reader=reader),
                    timeout=240.0,
                )
            return await asyncio.wait_for(
                apply_eul789_retirement(
                    pool=pool, reader=reader,
                    apply_approved=_apply_approved(env, confirmation),
                    confirmation=confirmation,
                ),
                timeout=300.0,
            )
    except Exception:
        return {"status": "V40_EUL789_RETIREMENT_CONNECTION_OR_TIMEOUT",
                "signal_id": SIGNAL_ID, "read_only": readonly,
                "database_writes": 0, "mexc_posts": 0,
                "entry_allowed": False, "live_authorization": False}
    finally:
        if pool is not None:
            await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--preview", action="store_true")
    group.add_argument("--apply", action="store_true")
    group.add_argument("--verify", action="store_true")
    group.add_argument("--verify-guardian", action="store_true")
    parser.add_argument("--confirm", default="")
    args = parser.parse_args()
    mode = (
        "preview" if args.preview else "apply" if args.apply
        else "verify-guardian" if args.verify_guardian else "verify"
    )
    result = asyncio.run(_run(
        mode=mode, confirmation=args.confirm, env=os.environ,
    ))
    print(json.dumps(_redact(result), sort_keys=True))
    accepted = {
        "preview": (STATUS_PROVEN_NONTRADE, STATUS_PROVEN_COMPLETED),
        "apply": (STATUS_APPLIED, STATUS_ALREADY_APPLIED),
        "verify": (STATUS_VERIFIED,),
        "verify-guardian": (STATUS_VERIFIED,),
    }[mode]
    if result.get("status") not in accepted:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
