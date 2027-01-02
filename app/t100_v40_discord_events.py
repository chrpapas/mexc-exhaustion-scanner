"""V40 signal/execution Discord notices, separate from trading authorization.

Only facts already proven by a V40 scanner receipt, execution result, or
verified emergency close may be reported. Never send account credentials,
exchange HTTP bodies, or arbitrary exception text. A missing/unreachable
webhook does not change order decisions or protection.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from app.t100_live_ops_notifier import OpsNotice, T100LiveOpsNotifier

LOG = logging.getLogger(__name__)

# V40's dedicated webhook takes precedence. Legacy Discord names are
# backwards-compatible *only* if the value is a valid Discord webhook URL.
HOOK_KEYS = (
    "T100_V40_DISCORD_WEBHOOK_URL",
    "DISCORD_TRADER_WEBHOOK_URL",
    "DISCORD_WEBHOOK_URL",
    "T100_GUARDIAN_DISCORD_WEBHOOK_URL",
)
_SYMBOL = re.compile(r"[A-Z0-9]{1,30}_USDT\Z")
_CODE = re.compile(r"[A-Z0-9_]{5,140}\Z")
_REASON = re.compile(r"[A-Za-z0-9_]{1,64}\Z")


def webhook_from_env(env: Mapping[str, str]) -> str | None:
    """Never log/return a secret URL to diagnostics; only use for transport."""
    for key in HOOK_KEYS:
        raw = env.get(key, "")
        if not isinstance(raw, str) or not raw:
            continue
        try:
            parsed = urlsplit(raw)
            if (
                parsed.scheme == "https"
                and parsed.hostname in ("discord.com", "discordapp.com")
                and not parsed.username and not parsed.password
                and not parsed.query and not parsed.fragment
                and re.fullmatch(
                    r"/api/webhooks/[0-9]{10,24}/[A-Za-z0-9_-]{20,256}",
                    parsed.path,
                )
            ):
                return raw
        except ValueError:
            pass
    return None


def _identity(signal_id: Any, symbol: Any) -> tuple[int, str] | None:
    if (
        type(signal_id) is int and signal_id > 0
        and type(symbol) is str and _SYMBOL.fullmatch(symbol)
    ):
        return signal_id, symbol
    return None


def stage2_notice(receipt: Any) -> OpsNotice | None:
    """Yellow only for validated Stage2 + below-VOL30 scanner receipts."""
    identity = _identity(
        getattr(receipt, "signal_id", None),
        getattr(receipt, "symbol", None),
    )
    vol = getattr(receipt, "pre24_vol_pct", None)
    tier = getattr(receipt, "tier", None)
    p2_at = getattr(receipt, "p2_at", None)
    if (
        identity is None or type(vol) is not float
        or not 0 <= vol < 30
        or tier not in ("LOW_100", "HIGH_225")
        or p2_at is None or getattr(p2_at, "tzinfo", None) is None
    ):
        return None
    sid, symbol = identity
    return OpsNotice(
        key=f"v40-stage2-{sid}",
        title=f"🟡 V40 Phase 2 qualified • {symbol}",
        description=(
            "A genuine Stage2 exhaustion signal passed the V40 VOL30 gate. "
            "**SIGNAL ONLY — no exchange order has been placed.**"
        ),
        severity="warning",
        fields=(
            {"name": "Signal ID", "value": str(sid), "inline": True},
            {"name": "Tier", "value": tier, "inline": True},
            {"name": "VOL30", "value": f"{vol:.4f}%", "inline": True},
            {"name": "Signal time (UTC)", "value": p2_at.isoformat(), "inline": False},
        ),
    )


def trader_notice(report: Any) -> OpsNotice | None:
    status = getattr(report, "status", None)
    if type(status) is not str or not _CODE.fullmatch(status):
        return None
    if status in (
        "V40_FIRST_CANARY_WAIT_FOR_GENUINE_STAGE2",
        "V40_FIRST_CANARY_REJECTED_SIGNAL_NO_RETRY",
    ):
        return None
    sid = getattr(report, "signal_id", None)
    if type(sid) is not int or sid <= 0:
        sid = None
    reason = getattr(report, "precheck_failure_code", None)
    if type(reason) is not str or not _CODE.fullmatch(reason):
        reason = "not_available"
    posted = getattr(report, "order_post_may_have_occurred", False) is True
    ident = f"Signal #{sid}" if sid is not None else "No signal ID"
    key = f"v40-executor-{sid if sid is not None else 'runtime'}-{status}"
    if status == "V40_ONE_PROTECTED_ENTRY_RECOVERED_NOT_AUTONOMOUS":
        if getattr(report, "verified_entry", False) is not True:
            return None
        return OpsNotice(
            key=key,
            title="🟢 V40 SHORT entry independently verified",
            description=(
                f"{ident}: the first-canary protected entry and its "
                "native stop were independently recovered from the exchange. "
                "**This is a confirmed entry, not merely an order request.**"
            ),
            severity="success",
        )
    if status == "V40_FIRST_CANARY_GENUINE_VOL30_SKIP":
        return OpsNotice(
            key=key,title="🟡 V40 candidate skipped by VOL30",
            description=f"{ident}: volatility gate rejected the signal. **NO ORDER.**",
            severity="warning",
        )
    if status == "V40_FIRST_CANARY_CURRENT_RISK_DEPTH_OR_ACCOUNT_HALT":
        return OpsNotice(
            key=key,
            title="🔴 V40 entry rejected • preflight error",
            description=(
                f"{ident}: current signed account, risk, contract, or order-book "
                f"verification failed. Code: `{reason}`. **NO ORDER POST.**"
            ),
            severity="critical",
        )
    if posted:
        return OpsNotice(
            key=key,
            title="🔴 V40 execution outcome uncertain — reconcile account",
            description=(
                f"{ident}: status `{status}`. An exchange order **may** have "
                "been submitted. Check signed exchange state before any further trade."
            ),
            severity="critical",
        )
    return OpsNotice(
        key=key,
        title="🟡 V40 signal not traded",
        description=f"{ident}: status `{status}`. No verified order submission.",
        severity="warning",
    )


def verified_emergency_close_notice(report: Any) -> OpsNotice | None:
    """Emergency CLOSE, never mislabelled as a native SL75 trigger."""
    if (
        getattr(report, "durable_checkpoint_and_slot_closed", False) is not True
        or getattr(report, "signed_close_and_flat_verified", False) is not True
    ):
        return None
    return OpsNotice(
        key="v40-emergency-close-" + str(getattr(report, "status", "complete")),
        title="🔴 V40 emergency close verified",
        description=(
            "The dedicated canary emergency close was reconciled against a "
            "signed flat account and committed checkpoint. **Not a reported SL75 hit.**"
        ),
        severity="critical",
    )


def simulated_trade_notice(report: Any) -> OpsNotice | None:
    """Paper/simulated entry or exit. Explicitly never a real exchange order."""
    kind = getattr(report, "kind", None)
    symbol = getattr(report, "symbol", None)
    if kind not in ("entry", "exit") or type(symbol) is not str or not _SYMBOL.fullmatch(symbol):
        return None
    sid = getattr(report, "signal_id", None)
    if type(sid) is not int or sid <= 0:
        sid = None
    notional = getattr(report, "notional_usdt", None)
    reason = getattr(report, "exit_reason", None)
    if type(reason) is not str or not _REASON.fullmatch(reason):
        reason = None
    ident = f"Signal #{sid}" if sid is not None else "No signal ID"
    fields: list[dict[str, Any]] = [
        {"name": "Symbol", "value": symbol, "inline": True},
        {"name": "Kind", "value": kind, "inline": True},
    ]
    if type(notional) in (int, float) and notional >= 0:
        fields.append({"name": "Notional (USDT)", "value": f"{notional:.6f}", "inline": True})
    if kind == "entry":
        key = f"v40-paper-entry-{symbol}-{sid if sid is not None else 'runtime'}"
        return OpsNotice(
            key=key,
            title=f"📝 V40 PAPER entry • {symbol}",
            description=(
                f"{ident}: simulated short entry. **SIMULATED ONLY — no exchange order "
                "was placed and no venue fill is claimed.**"
            ),
            severity="info",
            fields=tuple(fields),
        )
    if reason is not None:
        fields.append({"name": "Exit reason", "value": reason, "inline": False})
    pnl = getattr(report, "exit_pnl_usdt", None)
    if type(pnl) in (int, float):
        fields.append({"name": "Net PnL (USDT)", "value": f"{pnl:+.6f}", "inline": True})
    key = f"v40-paper-exit-{symbol}-{sid if sid is not None else 'runtime'}"
    return OpsNotice(
        key=key,
        title=f"📝 V40 PAPER exit • {symbol}",
        description=(
            f"{ident}: simulated short exit. **SIMULATED ONLY — no exchange order "
            "was placed and no venue fill is claimed.**"
        ),
        severity="info",
        fields=tuple(fields),
    )


def connection_failure_notice(scope: Any) -> OpsNotice | None:
    """Read-only monitoring connection failure. Never implies a trading impact."""
    if type(scope) is not str or not _CODE.fullmatch(scope):
        return None
    return OpsNotice(
        key=f"v40-conn-failure-{scope}",
        title=f"🔴 V40 monitoring connection failure • {scope}",
        description=(
            "A read-only monitoring connection failed and will retry with backoff. "
            "**Monitoring only — no trading decision or order is affected.**"
        ),
        severity="warning",
    )


def connection_recovery_notice(scope: Any) -> OpsNotice | None:
    """Read-only monitoring connection recovered."""
    if type(scope) is not str or not _CODE.fullmatch(scope):
        return None
    return OpsNotice(
        key=f"v40-conn-recovery-{scope}",
        title=f"🟢 V40 monitoring connection recovered • {scope}",
        description=(
            "A read-only monitoring connection was re-established after a failure. "
            "**Monitoring only — no trading decision or order was changed.**"
        ),
        severity="info",
    )


async def send_v40_notice(
    env: Mapping[str, str],
    notice: OpsNotice,
    *,
    timeout_seconds: float = 3.0,
) -> bool:
    """Best-effort transport; cannot change any live trading outcome."""
    # Explicit JSON stdout makes delivery auditable on the trader, whose
    # minimal runtime does not configure Python INFO logging. Never output
    # webhook URL, HTTP response content, or arbitrary error text.
    safe_event=(notice.key if type(notice.key) is str
                and re.fullmatch(r"[A-Za-z0-9_-]{1,128}",notice.key)
                else "unclassified")
    webhook = webhook_from_env(env)
    if not webhook:
        LOG.warning("V40_DISCORD_NOT_CONFIGURED event=%s",safe_event)
        print(json.dumps({
            "status":"V40_DISCORD_DELIVERY",
            "event":safe_event,"success":False,"reason":"NOT_CONFIGURED",
        },sort_keys=True),flush=True)
        return False
    # Retry only the terminal application halt notice; never delay a normal
    # execution-cycle notice. Delivery is best effort; a lost acknowledgement
    # may result in duplicate Discord messages, not duplicate exchange orders.
    delays = (0.5, 1.0) if safe_event == "v40-app-halt" else ()
    for attempt in range(len(delays) + 1):
        sender = None
        sent = False
        reason = "SEND_OR_TIMEOUT_FAILED"
        try:
            sender = T100LiveOpsNotifier(webhook, cooldown_seconds=0)
            sent = bool(await asyncio.wait_for(sender.send(notice), timeout_seconds))
            reason = "DELIVERED" if sent else "NOT_ACKNOWLEDGED"
        except asyncio.TimeoutError:
            reason = "DELIVERY_TIMEOUT"
        except (ImportError, ModuleNotFoundError):
            reason = "NOTIFIER_DEPENDENCY_UNAVAILABLE"
        except (TypeError, ValueError):
            reason = "NOTIFIER_INPUT_OR_CONFIGURATION_ERROR"
        except Exception:
            reason = "NOTIFIER_UNEXPECTED_ERROR"
        finally:
            if sender is not None:
                try:
                    await asyncio.wait_for(sender.close(), timeout_seconds)
                except Exception:
                    LOG.warning("V40_DISCORD_CLOSE_FAILED event=%s", safe_event)
        retrying = not sent and attempt < len(delays)
        if sent:
            LOG.info("V40_DISCORD_DELIVERY event=%s success=True", safe_event)
        else:
            LOG.warning("V40_DISCORD_DELIVERY_FAILED event=%s", safe_event)
        print(json.dumps({
            "status": "V40_DISCORD_DELIVERY", "event": safe_event,
            "success": sent, "reason": reason,
            "attempt": attempt + 1, "retrying": retrying,
        }, sort_keys=True), flush=True)
        if not retrying:
            return sent
        await asyncio.sleep(delays[attempt])
    return False
