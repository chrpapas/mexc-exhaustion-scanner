"""Continuous read-only MEXC depth WebSocket monitor (reconnect + reconcile).

Reuses the frozen :class:`V40ReadOnlyDepthBook` for version-contiguous order-book
maintenance and adds a supervised run loop with:

  * reconnection with capped exponential backoff,
  * heartbeat / staleness detection (no frame within ``heartbeat_timeout``),
  * subscription restoration on every reconnect (re-subscribe, then re-seed the
    book from a fresh REST snapshot), and
  * REST ``/depth_commits`` catch-up reconciliation after a version gap.

This is a *monitoring* component, never a pricing or execution source. It never
submits an order, never uses a private subscription, never exposes credentials,
raw exchange frames, or arbitrary exception text. Every emitted status is a fixed
redacted code. ``exchange_posts`` and ``live_authorization`` are always ``0``/``False``.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from app.t100_v40_public_depth_pb_decoder import (
    V40PbDepthInvalid,
    decode_mexc_futures_depth_protobuf,
)
from app.t100_v40_public_depth_ws_validator import (
    _COMMITS_PREFIX,
    _DEPTH_PREFIX,
    V40DepthWsUntrusted,
    V40ReadOnlyDepthBook,
)

_WS_HOST = "wss://contract.mexc.com/edge?Trans-Protocol=Protobuf"

# Finite set of PB decoder statuses that may be surfaced. Anything else is
# collapsed to a single fixed code so no exchange frame leaks into logs.
_ALLOWED_DECODE = {
    "WS_PB_BINARY_FRAME_INVALID", "WS_PB_DECODE_FAILED",
    "WS_PB_NOT_DEPTH_CHANNEL", "WS_PB_SYMBOL_MISMATCH",
    "WS_PB_WRAPPER_TS_INVALID", "WS_PB_DEPTH_MERGE_MISSING",
    "WS_PB_DEPTH_VERSION_RANGE_INVALID", "WS_PB_DEPTH_TIMESTAMP_MISSING",
    "WS_PB_DEPTH_TIMESTAMP_FUTURE", "WS_PB_DEPTH_LEVELS_OVER_LIMIT",
    "WS_PB_DEPTH_LEVEL_INVALID",
}


@dataclass(frozen=True)
class DepthWsMonitorConfig:
    """Bounded supervision policy. All numeric fields are strictly validated."""

    symbol: str
    max_reconnects: int = 0          # 0 => unbounded (caller supervises)
    base_backoff: float = 1.0
    max_backoff: float = 30.0
    heartbeat_timeout: float = 30.0
    subscribe_timeout: float = 4.0
    max_seed_age_ms: int = 30000

    def __post_init__(self) -> None:
        if type(self.symbol) is not str or re.fullmatch(
            r"[A-Z0-9]+_USDT", self.symbol
        ) is None:
            raise V40DepthWsUntrusted("WS_MONITOR_SYMBOL_INVALID")
        for name, value in (
            ("max_reconnects", self.max_reconnects),
        ):
            if type(value) is not int or value < 0:
                raise V40DepthWsUntrusted("WS_MONITOR_CONFIG_INVALID")
        for name, value in (
            ("base_backoff", self.base_backoff),
            ("max_backoff", self.max_backoff),
            ("heartbeat_timeout", self.heartbeat_timeout),
            ("subscribe_timeout", self.subscribe_timeout),
        ):
            if type(value) not in (int, float) or value <= 0:
                raise V40DepthWsUntrusted("WS_MONITOR_CONFIG_INVALID")
        if self.base_backoff > self.max_backoff:
            raise V40DepthWsUntrusted("WS_MONITOR_BACKOFF_INVALID")
        if type(self.max_seed_age_ms) is not int or not 0 < self.max_seed_age_ms <= 30000:
            raise V40DepthWsUntrusted("WS_MONITOR_SEED_AGE_INVALID")


@dataclass(frozen=True)
class DepthWsMonitorEvent:
    """Fixed redacted status. Never carries exchange frames or credentials."""

    kind: str
    symbol: str
    detail: str = ""
    version: int = 0
    updates: int = 0
    exchange_posts: int = 0
    entry_allowed: bool = False
    live_authorization: bool = False


def _redacted(reason: str) -> str:
    return reason if (type(reason) is str and re.fullmatch(
        r"[A-Z0-9_]{5,140}", reason
    )) else "WS_MONITOR_UNVERIFIED"


async def _subscribe_and_seed(
    ws: Any,
    http: Any,
    symbol: str,
    *,
    clock_ms: Callable[[], int],
    max_seed_age_ms: int,
) -> V40ReadOnlyDepthBook:
    """Re-subscribe and re-seed on a fresh book. Raises on any drift."""
    await ws.send(json.dumps({
        "method": "sub.depth",
        "param": {"symbol": symbol, "compress": True},
    }, separators=(",", ":")))
    response = await http.get(_DEPTH_PREFIX + symbol, params={"limit": "100"})
    response.raise_for_status()
    raw = response.json()
    if (
        type(raw) is not dict
        or raw.get("success") is not True
        or raw.get("code") != 0
        or type(raw.get("data")) is not dict
    ):
        raise V40DepthWsUntrusted("WS_DEPTH_REST_ENVELOPE_UNVERIFIED")
    book = V40ReadOnlyDepthBook(symbol)
    book.seed_rest(raw["data"], now_ms=clock_ms(), max_seed_age_ms=max_seed_age_ms)
    return book


async def _catch_up_commits(
    http: Any,
    book: V40ReadOnlyDepthBook,
    symbol: str,
    target_version: int,
) -> None:
    """REST /depth_commits catch-up for an exact target version; never guesses."""
    catch = await http.get(_COMMITS_PREFIX + symbol + "/1000")
    catch.raise_for_status()
    raw_catch = catch.json()
    commits = raw_catch.get("data") if type(raw_catch) is dict else None
    if (
        type(raw_catch) is not dict
        or raw_catch.get("success") is not True
        or raw_catch.get("code") != 0
        or type(commits) is not list
        or not 0 < len(commits) <= 1000
    ):
        raise V40DepthWsUntrusted("WS_DEPTH_COMMITS_RESPONSE_INVALID")
    for commit in sorted(commits, key=lambda c: c.get("version", 0) if isinstance(c, dict) else 0):
        if not (type(commit) is dict and type(commit.get("version")) is int):
            raise V40DepthWsUntrusted("WS_DEPTH_COMMITS_RESPONSE_INVALID")
        if commit["version"] > target_version:
            break
        book.apply_rest_commit(commit)
        if book.version == target_version:
            break
    if book.version < target_version:
        raise V40DepthWsUntrusted("WS_DEPTH_COMMIT_CATCHUP_INCOMPLETE")


async def monitor_depth_events(
    symbol: str,
    *,
    http: Any,
    config: DepthWsMonitorConfig | None = None,
    connect: Any = None,
    clock_ms: Callable[[], int] | None = None,
    sleep: Any = None,
) -> AsyncIterator[DepthWsMonitorEvent]:
    """Yield fixed, redacted monitor events across reconnects.

    The coroutine runs until the caller closes it (``max_reconnects=0``) or until
    the bounded reconnect budget is exhausted. ``connect``, ``http``, ``clock_ms``
    and ``sleep`` are injectable for offline testing. Each reconnect re-subscribes
    and re-seeds from REST, so a stale or gapped book is never carried across a
    connection boundary.
    """
    cfg = config or DepthWsMonitorConfig(symbol)
    if cfg.symbol != symbol:
        raise V40DepthWsUntrusted("WS_MONITOR_SYMBOL_MISMATCH")
    clock = clock_ms or (lambda: int(time.time() * 1000))
    sleeper = sleep or asyncio.sleep
    if connect is None:
        import websockets
        connect = websockets.connect

    reconnects = 0
    backoff = cfg.base_backoff
    while True:
        book: V40ReadOnlyDepthBook | None = None
        reason = ""
        outcome = "DISCONNECTED"
        outcome_detail = "WS_MONITOR_TRANSPORT_FAILED"
        try:
            async with connect(
                _WS_HOST, open_timeout=2., ping_interval=15., max_size=262144,
            ) as ws:
                try:
                    book = await asyncio.wait_for(
                        _subscribe_and_seed(
                            ws, http, symbol,
                            clock_ms=clock, max_seed_age_ms=cfg.max_seed_age_ms,
                        ),
                        timeout=cfg.subscribe_timeout,
                    )
                except TimeoutError:
                    raise V40DepthWsUntrusted("WS_MONITOR_SUBSCRIBE_TIMEOUT")
                yield DepthWsMonitorEvent(
                    "SUBSCRIBED", symbol,
                    "CONNECTED" if reconnects == 0 else "RECONNECTED",
                    version=book.version,
                )
                recovered = False
                while True:
                    try:
                        frame = await asyncio.wait_for(
                            ws.recv(), timeout=cfg.heartbeat_timeout,
                        )
                    except TimeoutError:
                        # Stale heartbeat is a transport reconnect, not a book
                        # invalidation: the book is discarded and re-seeded fresh.
                        outcome = "BOOK_STALE"
                        outcome_detail = "WS_MONITOR_HEARTBEAT_TIMEOUT"
                        break
                    if type(frame) is str:
                        if len(frame) > 8192:
                            raise V40DepthWsUntrusted("WS_PB_ACK_OVERSIZED")
                        try:
                            control = json.loads(frame)
                        except (ValueError, TypeError):
                            raise V40DepthWsUntrusted("WS_PB_CONTROL_INVALID") from None
                        if (
                            type(control) is dict
                            and control.get("channel") in ("rs.sub.depth", "pong")
                        ):
                            # Heartbeat / subscription ACK: nothing to do.
                            continue
                        raise V40DepthWsUntrusted("WS_PB_UNEXPECTED_TEXT_FRAME")
                    try:
                        push = decode_mexc_futures_depth_protobuf(frame, symbol=symbol)
                    except V40PbDepthInvalid as error:
                        reason = error.args[0] if len(error.args) == 1 else None
                        raise V40DepthWsUntrusted(
                            reason if reason in _ALLOWED_DECODE
                            else "WS_PB_DEPTH_DECODE_UNVERIFIED"
                        ) from None
                    delta = push.get("data", {})
                    if (
                        type(delta) is dict
                        and type(delta.get("begin")) is int
                        and delta["begin"] > book.version + 1
                    ):
                        if recovered:
                            raise V40DepthWsUntrusted(
                                "WS_DEPTH_COMMIT_RECOVERY_EXHAUSTED"
                            )
                        recovered = True
                        await _catch_up_commits(
                            http, book, symbol, delta["begin"] - 1,
                        )
                    if book.apply_push(push, now_ms=clock()):
                        yield DepthWsMonitorEvent(
                            "BOOK_RECOVERED", symbol, "WS_MONITOR_BOOK_UPDATED",
                            version=book.version, updates=book.continuous_updates,
                        )
        except V40DepthWsUntrusted as error:
            outcome = "INVALIDATED"
            reason = error.args[0] if len(error.args) == 1 else "WS_MONITOR_UNVERIFIED"
            outcome_detail = _redacted(reason)
        except Exception:  # noqa: BLE001 - transport failures are redacted, never surfaced
            outcome = "DISCONNECTED"
            outcome_detail = "WS_MONITOR_TRANSPORT_FAILED"
        yield DepthWsMonitorEvent(outcome, symbol, outcome_detail)
        reconnects += 1
        if cfg.max_reconnects and reconnects >= cfg.max_reconnects:
            yield DepthWsMonitorEvent(
                "EXHAUSTED", symbol, "WS_MONITOR_RECONNECT_BUDGET_EXHAUSTED",
            )
            return
        yield DepthWsMonitorEvent(
            "RECONNECTING", symbol, "WS_MONITOR_BACKOFF",
        )
        await sleeper(backoff)
        backoff = min(cfg.max_backoff, backoff * 2.0)
