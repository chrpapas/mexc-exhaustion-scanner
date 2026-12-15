"""Private WebSocket position events for the logical-position application.

Built on the existing read-only observer ``t100_live_private_ws.observe_private_ws``
(login, personal filter, payload semantics, PrivateWsHalted on any protocol
anomaly). The channel runs bounded observation windows in a loop with capped
backoff after a disconnect; every verified event is de-duplicated and checked
for staleness, and a genuine event marks its symbol and wakes the application
immediately. WebSocket data NEVER changes durable state: it only triggers the
application's signed REST reconciliation, which remains the source of truth.
While disconnected the application keeps its fixed REST cadence; after a
reconnect a full REST resynchronisation is requested.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.t100_live_private_ws import PrivateWsHalted, observe_private_ws


def _event_key(channel: str, data: dict[str, Any]) -> tuple[str, str] | None:
    for name in ("positionId", "id", "orderId"):
        if data.get(name) is not None:
            return channel, f"{name}:{data[name]}"
    return None


def _version(data: dict[str, Any], ts: Any) -> int:
    for name in ("updateTime", "version", "timestamp"):
        value = data.get(name)
        if type(value) is int and not isinstance(value, bool):
            return value
    return ts if type(ts) is int else 0


@dataclass
class V40PositionEventChannel:
    api_key: str
    api_secret: str
    connect: Any = None
    window_seconds: float = 60.0
    max_backoff_seconds: float = 30.0
    observe: Callable[..., Awaitable[Any]] = observe_private_ws
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep
    healthy: bool = False
    resync_required: bool = True
    disconnects: int = 0
    reconnects: int = 0
    duplicates: int = 0
    stale: int = 0
    accepted: int = 0
    dirty: set[str] = field(default_factory=set)
    _seen: dict[tuple[str, str], int] = field(default_factory=dict)
    _rest_reconciled_ms: int = 0
    wake: asyncio.Event = field(default_factory=asyncio.Event)

    async def on_event(self, channel: str, data: dict[str, Any], ts: Any) -> None:
        key = _event_key(channel, data)
        if key is None or type(data.get("symbol")) is not str:
            return
        version = _version(data, ts)
        previous = self._seen.get(key)
        if previous is not None and version <= previous:
            if version == previous:
                self.duplicates += 1
            else:
                self.stale += 1
            return
        if version and version < self._rest_reconciled_ms:
            # Older than the last signed REST reconciliation: already known.
            self._seen[key] = version
            self.stale += 1
            return
        self._seen[key] = version
        self.accepted += 1
        self.healthy = True
        self.dirty.add(data["symbol"])
        self.wake.set()

    def mark_rest_reconciled(self, now_ms: int) -> None:
        self._rest_reconciled_ms = max(self._rest_reconciled_ms, int(now_ms))
        self.resync_required = False

    def drain_report(self) -> list[str]:
        """Consumed by each application cycle; never authoritative."""
        report = [
            f"ws:{'healthy' if self.healthy else 'degraded_rest_only'}",
            f"ws:accepted={self.accepted},duplicates={self.duplicates},"
            f"stale={self.stale},disconnects={self.disconnects}",
        ]
        if self.resync_required:
            report.append("ws:full_rest_resync")
        report.extend(f"ws:dirty={symbol}" for symbol in sorted(self.dirty))
        self.dirty.clear()
        self.wake.clear()
        return report

    async def run(self, *, max_windows: int | None = None) -> None:
        """Observe forever (or ``max_windows``), reconnecting with backoff."""
        windows, backoff = 0, 1.0
        while max_windows is None or windows < max_windows:
            windows += 1
            try:
                await self.observe(
                    api_key=self.api_key, api_secret=self.api_secret,
                    duration_seconds=self.window_seconds, connect=self.connect,
                    on_private_event=self.on_event,
                )
                self.healthy, backoff = True, 1.0
            except (PrivateWsHalted, OSError, asyncio.TimeoutError, Exception):
                self.healthy = False
                self.disconnects += 1
                self.resync_required = True
                self.wake.set()                 # reconcile over REST at once
                await self.sleep(backoff)
                backoff = min(self.max_backoff_seconds, backoff * 2)
                self.reconnects += 1
