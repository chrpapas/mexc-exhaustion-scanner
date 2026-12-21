"""Structured Discord operations notifications for T100 live-shadow runtime.

Notification-only. No exchange, database, or order mutations.
"""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Callable

@dataclass(frozen=True)
class OpsNotice:
    key: str
    title: str
    description: str
    severity: str
    fields: tuple[dict[str, Any], ...] = ()


SEVERITY_COLORS = {
    "info": 0x5865F2,
    "success": 0x57F287,
    "warning": 0xFEE75C,
    "critical": 0xED4245,
    # Portfolio notices use the existing error severity for terminal halts.
    "error": 0xED4245,
}


class T100LiveOpsNotifier:
    """Deduplicated important-event notifier.

    Repeated notices with the same key are suppressed for cooldown_seconds
    unless the caller explicitly forces delivery. This prevents recurring
    read failures from spamming Discord while preserving forced first-event
    notifications such as startup, state changes and the initial kill latch.
    """

    def __init__(
        self,
        webhook_url: str | None,
        *,
        cooldown_seconds: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
        sender: Any | None = None,
    ) -> None:
        if (
            isinstance(cooldown_seconds, bool)
            or not isinstance(cooldown_seconds, (int, float))
            or cooldown_seconds < 0
        ):
            raise ValueError("INVALID_NOTIFICATION_COOLDOWN")
        if sender is None:
            # Keep pure offline safety tests free of network dependencies.
            from app.trader_notifier import TraderNotifier
            sender = TraderNotifier(webhook_url)
        self._notifier = sender
        self._cooldown = float(cooldown_seconds)
        self._clock = clock
        self._last_sent: dict[str, float] = {}

    @property
    def configured(self) -> bool:
        return bool(getattr(self._notifier, "webhook_url", None))

    async def close(self) -> None:
        await self._notifier.close()

    async def send(self, notice: OpsNotice, *, force: bool = False) -> bool:
        if notice.severity not in SEVERITY_COLORS:
            raise ValueError("INVALID_NOTIFICATION_SEVERITY")
        if not notice.key or not notice.title or not notice.description:
            raise ValueError("INVALID_NOTIFICATION_CONTENT")

        now = self._clock()
        last = self._last_sent.get(notice.key)
        if (
            not force
            and last is not None
            and now - last < self._cooldown
        ):
            return False

        sent = await self._notifier.send(
            notice.title,
            notice.description,
            list(notice.fields),
            color=SEVERITY_COLORS[notice.severity],
        )
        if sent:
            self._last_sent[notice.key] = now
        return sent
