"""Continuous read-only V40 depth monitor worker (paper/kill-latched only).

This is the *integrated runtime* for the continuous depth monitor: it drives
:func:`app.t100_v40_depth_ws_monitor.monitor_depth_events` from a supervised loop
and delivers Discord notices for connection failure and recovery through
:func:`app.t100_v40_discord_events.send_v40_notice`. It never submits an order
and never carries credentials.

Explicit opt-in plus a paper/kill-latched environment is required before any
network I/O. Without it the worker returns a fixed non-authorizing halt status.
A bounded ``max_events`` mode exists purely for offline integration tests.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from app.t100_v40_depth_ws_monitor import (
    DepthWsMonitorConfig,
    monitor_depth_events,
)
from app.t100_v40_discord_events import (
    connection_failure_notice,
    connection_recovery_notice,
    send_v40_notice,
)

# Fixed, redacted monitoring scope. Never carries symbols, secrets, or payloads.
SCOPE = "WS_DEPTH_MONITOR"

# Events that mark a connection failure episode (deduplicated into one notice).
_FAILURE_KINDS = frozenset({"DISCONNECTED", "INVALIDATED", "BOOK_STALE", "EXHAUSTED"})


def require_depth_monitor_scope(env: Mapping[str, str]) -> None:
    """Negative permission boundary, never live authorization."""
    if not (
        env.get("T100_V40_DEPTH_MONITOR_ENABLED") == "true"
        and env.get("T100_EXECUTION_MODE") == "paper"
        and env.get("T100_LIVE_ORDER_API_ENABLED") == "false"
        and env.get("T100_LIVE_KILL_SWITCH") == "true"
        and env.get("EXECUTION_ENABLED") == "false"
        and env.get("TRADING_MODE") == "paper"
        and not env.get("DATABASE_URL")
    ):
        raise ValueError("V40_DEPTH_MONITOR_PAPER_KILL_SCOPE_REQUIRED")


@dataclass(frozen=True)
class DepthMonitorWorkerReport:
    status: str
    events_seen: int = 0
    connection_failures: int = 0
    connection_recoveries: int = 0
    notices_sent: int = 0
    last_version: int = 0
    read_only: bool = True
    entry_allowed: bool = False
    live_authorization: bool = False
    exchange_posts: int = 0
    database_writes: int = 0


async def run_depth_monitor_worker(
    env: Mapping[str, str],
    *,
    symbol: str,
    connect: Any = None,
    http: Any = None,
    clock_ms: Callable[[], int] | None = None,
    sleep: Any = None,
    notice_sender: Callable[[Mapping[str, str], Any], Awaitable[bool]] = send_v40_notice,
    max_events: int | None = None,
) -> DepthMonitorWorkerReport:
    """Run the continuous monitor, emitting Discord notices on transitions.

    ``max_events`` bounds the run for offline integration tests (``None`` means
    run until cancelled). All I/O is injectable so the integrated runtime can be
    exercised without touching the network or a real webhook.
    """
    try:
        require_depth_monitor_scope(env)
    except Exception:  # noqa: BLE001 - scope failures return a fixed halt, never surfaced text
        return DepthMonitorWorkerReport("V40_DEPTH_MONITOR_PAPER_KILL_OR_SCOPE_HALT")

    events_seen = 0
    failures = 0
    recoveries = 0
    notices = 0
    last_version = 0
    failed = False
    owns_http = False
    if http is None:
        # The read-only REST seed client is created here when the caller (the
        # worker CLI) does not inject one. It is closed exactly once on exit.
        import httpx
        http = httpx.AsyncClient(
            base_url=env.get("MEXC_BASE_URL", "https://contract.mexc.com"),
            timeout=10.0,
        )
        owns_http = True
    try:
        async for event in monitor_depth_events(
            symbol,
            http=http,
            config=DepthWsMonitorConfig(symbol),
            connect=connect,
            clock_ms=clock_ms,
            sleep=sleep,
        ):
            events_seen += 1
            if event.version:
                last_version = event.version
            if event.kind in _FAILURE_KINDS and not failed:
                failed = True
                if await notice_sender(env, connection_failure_notice(SCOPE)):
                    notices += 1
                    failures += 1
            elif event.kind == "SUBSCRIBED" and failed:
                failed = False
                if await notice_sender(env, connection_recovery_notice(SCOPE)):
                    notices += 1
                    recoveries += 1
            if max_events is not None and events_seen >= max_events:
                break
    finally:
        if owns_http:
            await http.aclose()
    return DepthMonitorWorkerReport(
        status="V40_DEPTH_MONITOR_COMPLETED_READONLY",
        events_seen=events_seen,
        connection_failures=failures,
        connection_recoveries=recoveries,
        notices_sent=notices,
        last_version=last_version,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", required=True, help="MEXC linear USDT symbol")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--max-events", type=int, default=None)
    args = parser.parse_args()
    if not args.once:
        print(json.dumps(asdict(DepthMonitorWorkerReport(
            "V40_DEPTH_MONITOR_NOT_STARTED_REQUIRES_EXPLICIT_ONCE",
        )), sort_keys=True))
        return 2
    if args.max_events is not None and args.max_events <= 0:
        print(json.dumps(asdict(DepthMonitorWorkerReport(
            "V40_DEPTH_MONITOR_MAX_EVENTS_INVALID",
        )), sort_keys=True))
        return 2
    report = asyncio.run(run_depth_monitor_worker(
        dict(os.environ), symbol=args.symbol, max_events=args.max_events,
    ))
    print(json.dumps(asdict(report), sort_keys=True), flush=True)
    return 0 if report.status == "V40_DEPTH_MONITOR_COMPLETED_READONLY" else 2


if __name__ == "__main__":
    raise SystemExit(main())
