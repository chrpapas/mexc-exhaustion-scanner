"""Standalone signed-GET-only scope-012 incident evidence diagnostic.

This command uses the existing production account configuration
(``MEXC_API_KEY``, ``MEXC_API_SECRET`` and ``T100_V40_ACCOUNT_UID_SHA256``).
It is deliberately nonauthorizing: it never POSTs, never changes a latch, never
creates a replacement scope and never writes an evidence row. Output is a
redacted JSON summary containing only fixed statuses, counts, completeness
flags and the evidence hash. No order/position/stop identifiers, symbols,
balances, credentials, URLs or raw payloads are printed.

Required environment:

  T100_V40_SCOPE012_INCIDENT_EVIDENCE_READONLY=true
  T100_V40_ACCOUNT_PROFILE=DEDICATED_WEB_PILOT
  MEXC_API_KEY=...
  MEXC_API_SECRET=...
  T100_V40_ACCOUNT_UID_SHA256=<sha256 of the pinned decimal UID>

Examples:

  python -m app.t100_v40_scope012_incident_evidence_cli
  python -m app.t100_v40_scope012_incident_evidence_cli --incident 1
  python -m app.t100_v40_scope012_incident_evidence_cli \
      --window-start 2026-12-16T08:10:16Z \
      --window-end 2026-12-16T08:10:42Z

Exit code 0 means every requested window reached
``RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING``. Any unresolved, incomplete or
unexpected evidence exits 2. That is a diagnostic result, not an authorization
to trade.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

from app.t100_live_guardian_readonly_once import (
    GetOnlyMexcTransport, GuardianOnceHalted,
)
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_v40_account_uid_binding import (
    read_v40_account_uid_binding, valid_uid_pin,
)
from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
from app.t100_v40_scope012_incident_evidence import (
    MAX_WINDOW_MS, V40IncidentEvidenceBundle,
    V40IncidentDispositionReport, assess_incident_disposition,
    collect_incident_evidence,
)

FLAG = "T100_V40_SCOPE012_INCIDENT_EVIDENCE_READONLY"
PROFILE = "DEDICATED_WEB_PILOT"
HISTORY_ORDERS_PATH = "/api/v1/private/order/list/history_orders"
LEVERAGE_PATH = "/api/v1/private/position/leverage"
INCIDENT_WINDOWS = (
    ("2026-12-16T02:03:37Z", "2026-12-16T02:04:44Z"),
    ("2026-12-16T08:10:16Z", "2026-12-16T08:10:42Z"),
)
STATUS_RECONCILED = "V40_SCOPE012_INCIDENT_EVIDENCE_RECONCILED_NONAUTHORIZING"
STATUS_UNRESOLVED = "V40_SCOPE012_INCIDENT_EVIDENCE_UNRESOLVED"
STATUS_CONFIG_INVALID = "V40_SCOPE012_INCIDENT_EVIDENCE_CONFIG_INVALID"
STATUS_ACCOUNT_UID_UNVERIFIED = (
    "V40_SCOPE012_INCIDENT_EVIDENCE_ACCOUNT_UID_UNVERIFIED"
)
STATUS_CONNECTION_FAILED = (
    "V40_SCOPE012_INCIDENT_EVIDENCE_CONNECTION_OR_TIMEOUT"
)


class V40Scope012IncidentGetOnly(GetOnlyMexcTransport):
    """Existing GET-only transport plus scoped history and leverage reads."""

    @classmethod
    def _allowed(cls, path: str) -> bool:
        return path in (HISTORY_ORDERS_PATH, LEVERAGE_PATH) or super()._allowed(path)

    async def _private_get(
        self, path: str, params: dict[str, Any] | None = None,
    ) -> Any:
        if path == HISTORY_ORDERS_PATH:
            if (
                type(params) is not dict
                or set(params) != {"page_num", "page_size"}
                or type(params.get("page_num")) is not int
                or params["page_num"] < 1
                or type(params.get("page_size")) is not int
                or not 1 <= params["page_size"] <= 100
            ):
                raise GuardianOnceHalted(
                    "INCIDENT_HISTORY_QUERY_NOT_ALLOWLISTED",
                )
        if path == LEVERAGE_PATH:
            if (
                type(params) is not dict or set(params) != {"symbol"}
                or type(params.get("symbol")) is not str
                or re.fullmatch(r"[A-Z0-9]+_USDT", params["symbol"]) is None
            ):
                raise GuardianOnceHalted(
                    "INCIDENT_LEVERAGE_QUERY_NOT_ALLOWLISTED",
                )
        return await super()._private_get(path, params)


def _config(env: Mapping[str, str]) -> tuple[bool, str]:
    if env.get(FLAG) != "true":
        return False, "INCIDENT_EVIDENCE_FLAG_NOT_ENABLED"
    if env.get("T100_V40_ACCOUNT_PROFILE") != PROFILE:
        return False, "INCIDENT_EVIDENCE_DEDICATED_PROFILE_REQUIRED"
    key = env.get("MEXC_API_KEY", "")
    secret = env.get("MEXC_API_SECRET", "")
    pin = env.get("T100_V40_ACCOUNT_UID_SHA256", "")
    if (
        type(key) is not str or len(key) < 12 or key != key.strip()
        or type(secret) is not str or len(secret) < 16
        or secret != secret.strip()
        or not valid_uid_pin(pin)
    ):
        return False, "INCIDENT_EVIDENCE_CREDENTIALS_OR_UID_PIN_INVALID"
    return True, "OK"


def _iso_to_ms(value: str) -> int:
    if type(value) is not str or not value.strip():
        raise ValueError("WINDOW_INVALID")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("WINDOW_NOT_UTC")
    parsed = parsed.astimezone(timezone.utc)
    return int(parsed.timestamp() * 1000)


def _parse_windows(
    *, incident: str, window_start: str, window_end: str,
) -> tuple[tuple[int, int], ...]:
    if window_start or window_end:
        if incident != "both" or not window_start or not window_end:
            raise ValueError("WINDOW_ARGUMENTS_INVALID")
        start, end = _iso_to_ms(window_start), _iso_to_ms(window_end)
        if (
            start <= 0 or end < start
            or end - start > MAX_WINDOW_MS
        ):
            raise ValueError("WINDOW_ARGUMENTS_INVALID")
        return ((start, end),)
    if incident == "1":
        selected = INCIDENT_WINDOWS[:1]
    elif incident == "2":
        selected = INCIDENT_WINDOWS[1:]
    elif incident == "both":
        selected = INCIDENT_WINDOWS
    else:
        raise ValueError("WINDOW_ARGUMENTS_INVALID")
    return tuple(
        (_iso_to_ms(start), _iso_to_ms(end)) for start, end in selected
    )


def _safe_report(
    bundle: V40IncidentEvidenceBundle,
    report: V40IncidentDispositionReport,
) -> dict[str, Any]:
    """Strip identifiers and raw rows from the diagnostic output."""
    return {
        "window_start_ms": report.window_start_ms,
        "window_end_ms": report.window_end_ms,
        "status": report.status,
        "verified_recovery": report.verified_recovery,
        "order_post_may_have_occurred": (
            report.order_post_may_have_occurred
        ),
        "order_outcome": report.order_outcome,
        "identity_verified": report.identity_verified,
        "flat_account_observed": report.flat_account_observed,
        "unresolved": list(report.unresolved),
        "unexpected_activity": list(report.unexpected_activity),
        "evidence_sha256": report.evidence_sha256,
        "complete": {
            "orders": bundle.order_history_complete,
            "positions": bundle.position_history_complete,
            "finished_stops": bundle.stop_history_complete,
        },
        "counts": {
            "orders": len(bundle.orders),
            "order_deals": sum(
                len(rows) for rows in bundle.order_deals.values()
            ),
            "open_positions": len(bundle.open_positions),
            "historical_positions": len(bundle.historical_positions),
            "open_stops": len(bundle.open_stops),
            "finished_stops": len(bundle.finished_stops),
        },
        "errors": list(bundle.errors),
        "read_only": True,
        "entry_allowed": False,
        "live_authorization": False,
        "mexc_orders_sent": 0,
    }


async def run_diagnostic(
    env: Mapping[str, str],
    *,
    windows: tuple[tuple[int, int], ...] | None = None,
    probe: ReadOnlyMexcProbe | None = None,
    binding_reader: Callable[..., Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Collect the requested windows and return a redacted, nonauthorizing report."""
    ok, reason = _config(env)
    if not ok:
        return {
            "status": STATUS_CONFIG_INVALID,
            "reason": reason,
            "read_only": True,
            "entry_allowed": False,
            "live_authorization": False,
            "mexc_orders_sent": 0,
        }
    selected = windows if windows is not None else tuple(
        (_iso_to_ms(start), _iso_to_ms(end))
        for start, end in INCIDENT_WINDOWS
    )
    if (
        type(selected) is not tuple or not selected
        or any(
            type(window) is not tuple or len(window) != 2
            or type(window[0]) is not int or type(window[1]) is not int
            or window[0] <= 0 or window[1] < window[0]
            or window[1] - window[0] > MAX_WINDOW_MS
            for window in selected
        )
    ):
        return {
            "status": STATUS_CONFIG_INVALID,
            "reason": "INCIDENT_WINDOW_INVALID",
            "read_only": True,
            "entry_allowed": False,
            "live_authorization": False,
            "mexc_orders_sent": 0,
        }

    reports: list[dict[str, Any]] = []
    try:
        if probe is not None:
            reader = binding_reader or read_v40_account_uid_binding
            for start, end in selected:
                bundle = await collect_incident_evidence(
                    probe, scope=RECOVERY_SCOPE_012,
                    window_start_ms=start, window_end_ms=end,
                    pinned_uid_sha256=env["T100_V40_ACCOUNT_UID_SHA256"],
                    key=env["MEXC_API_KEY"], secret=env["MEXC_API_SECRET"],
                    binding_reader=reader,
                )
                reports.append(
                    _safe_report(bundle, assess_incident_disposition(bundle)),
                )
        else:
            import httpx

            async with httpx.AsyncClient(
                base_url=GetOnlyMexcTransport.BASE_URL,
                trust_env=False, follow_redirects=False,
                timeout=httpx.Timeout(10.0),
            ) as client:
                with contextlib.redirect_stdout(sys.stderr):
                    binding = await read_v40_account_uid_binding(
                        key=env["MEXC_API_KEY"],
                        secret=env["MEXC_API_SECRET"],
                        pinned_uid_sha256=env[
                            "T100_V40_ACCOUNT_UID_SHA256"
                        ],
                        client=client,
                    )
                if binding.account_uid_bound is not True:
                    return {
                        "status": STATUS_ACCOUNT_UID_UNVERIFIED,
                        "read_only": True,
                        "entry_allowed": False,
                        "live_authorization": False,
                        "mexc_orders_sent": 0,
                    }
                transport = V40Scope012IncidentGetOnly(
                    client, api_key=env["MEXC_API_KEY"],
                    api_secret=env["MEXC_API_SECRET"],
                )
                active_probe = ReadOnlyMexcProbe(transport)

                async def bound(**_kwargs):
                    return binding

                for start, end in selected:
                    bundle = await collect_incident_evidence(
                        active_probe, scope=RECOVERY_SCOPE_012,
                        window_start_ms=start, window_end_ms=end,
                        pinned_uid_sha256=env[
                            "T100_V40_ACCOUNT_UID_SHA256"
                        ],
                        key=env["MEXC_API_KEY"],
                        secret=env["MEXC_API_SECRET"],
                        binding_reader=bound,
                    )
                    reports.append(
                        _safe_report(
                            bundle, assess_incident_disposition(bundle),
                        ),
                    )
    except Exception:
        return {
            "status": STATUS_CONNECTION_FAILED,
            "read_only": True,
            "entry_allowed": False,
            "live_authorization": False,
            "mexc_orders_sent": 0,
        }

    reconciled = bool(reports) and all(
        report["status"] == "RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING"
        for report in reports
    )
    return {
        "status": STATUS_RECONCILED if reconciled else STATUS_UNRESOLVED,
        "read_only": True,
        "entry_allowed": False,
        "live_authorization": False,
        "mexc_orders_sent": 0,
        "windows": reports,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--incident", choices=("1", "2", "both"), default="both",
    )
    parser.add_argument("--window-start", default="")
    parser.add_argument("--window-end", default="")
    args = parser.parse_args()
    try:
        windows = _parse_windows(
            incident=args.incident,
            window_start=args.window_start,
            window_end=args.window_end,
        )
    except ValueError:
        print(json.dumps({
            "status": STATUS_CONFIG_INVALID,
            "reason": "INCIDENT_WINDOW_INVALID",
            "read_only": True,
            "entry_allowed": False,
            "live_authorization": False,
            "mexc_orders_sent": 0,
        }, sort_keys=True))
        raise SystemExit(2)
    result = asyncio.run(run_diagnostic(os.environ, windows=windows))
    print(json.dumps(result, sort_keys=True))
    if result.get("status") != STATUS_RECONCILED:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
