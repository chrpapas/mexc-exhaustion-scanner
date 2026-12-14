"""Bounded, sanitized PostgreSQL connection resilience for the V40 guardian.

Retries are limited to connection exhaustion/transport failures. Role, SQL,
permission and configuration errors never retry. Every attempt creates and
closes a fresh pool/connection; no query, credential or SQL error text is logged.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

DB_CONNECTION_LIMIT = "CONNECTION_LIMIT"
DB_TRANSIENT = "TRANSIENT"
DB_AUTH = "AUTH"
DB_PERMISSION = "PERMISSION"
DB_OTHER = "OTHER"
RETRY_ENV = "T100_V40_GUARDIAN_DB_TRANSIENT_RETRIES"


def classify_db_exception(error: BaseException) -> str:
    """Classify by driver type/SQLSTATE, never by message contents."""
    try:
        import asyncpg
    except ImportError:
        return DB_OTHER
    if isinstance(error, asyncpg.exceptions.TooManyConnectionsError):
        return DB_CONNECTION_LIMIT
    if isinstance(error, asyncpg.exceptions.PostgresError):
        state = getattr(error, "sqlstate", None)
        if state in {
            "53300", "57P01", "57P02", "57P03", "08000", "08001", "08003",
            "08004", "08006", "08007", "08P01", "HN000", "H0000",
        }:
            return DB_TRANSIENT
        if state in {"28000", "28P01"}:
            return DB_AUTH
        if state in {"42501", "42000", "42703", "42883", "42P01", "42P02"}:
            return DB_PERMISSION
        return DB_OTHER
    if isinstance(error, (
        asyncpg.exceptions.PostgresConnectionError,
        asyncpg.exceptions.InterfaceError,
        ConnectionError, TimeoutError, OSError,
    )):
        return DB_TRANSIENT
    return DB_OTHER


def safe_db_halt(error: BaseException, fallback: str) -> str:
    code=str(error)
    if code in {
        "V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT",
        "V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT",
        "V40_GUARDIAN_DB_AUTHENTICATION_HALT",
        "V40_GUARDIAN_DB_ROLE_OR_PERMISSION_HALT",
    }:
        return code
    category = classify_db_exception(error)
    return {
        DB_CONNECTION_LIMIT: "V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT",
        DB_TRANSIENT: "V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT",
        DB_AUTH: "V40_GUARDIAN_DB_AUTHENTICATION_HALT",
        DB_PERMISSION: "V40_GUARDIAN_DB_ROLE_OR_PERMISSION_HALT",
    }.get(category, fallback)


def retry_count(env: Any) -> int:
    raw = env.get(RETRY_ENV, "2")
    if type(raw) is not str or not raw.isascii() or not raw.isdecimal():
        raise ValueError("V40_GUARDIAN_DB_RETRY_CONFIG_INVALID")
    value = int(raw)
    if not 0 <= value <= 3:
        raise ValueError("V40_GUARDIAN_DB_RETRY_CONFIG_INVALID")
    return value


async def retry_transient_db_call(
    factory: Callable[[], Awaitable[Any]], *, retries: int,
    pause: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> Any:
    """Run at most retries+1 independent attempts with capped backoff."""
    if type(retries) is not int or not 0 <= retries <= 3 or not callable(pause):
        raise ValueError("V40_GUARDIAN_DB_RETRY_CONFIG_INVALID")
    for attempt in range(retries + 1):
        try:
            result = await factory()
            status = getattr(result, "status", None)
            if (
                status in (
                    "V40_GUARDIAN_DB_CONNECTION_LIMIT_TRANSIENT_HALT",
                    "V40_GUARDIAN_DB_TRANSIENT_CONNECTION_HALT",
                )
                and attempt < retries
            ):
                await pause(min(0.5 * (2 ** attempt), 2.0))
                continue
            return result
        except Exception as error:
            if (
                classify_db_exception(error) not in (DB_CONNECTION_LIMIT, DB_TRANSIENT)
                or attempt >= retries
            ):
                raise
            await pause(min(0.5 * (2 ** attempt), 2.0))
    raise AssertionError("unreachable")
