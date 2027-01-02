"""Opt-in one-cycle T100-owned guardian, with SELECT-only DB and signed GET-only MEXC.

Not deployed. Has NO exchange POST method, order gateway, DB write command,
Discord outbound channel, or automatic adoption of manual positions.
Default CLI invocation is an offline wiring self-check (no network).

To run against a real dedicated account, a separately provisioned restricted
DB role and a pinned account/position are REQUIRED. Missing configuration
halts before any connection. No auto-migration or service mutation.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
import re
import ssl
import time
from typing import Any, Mapping
from urllib.parse import urlencode

from app.t100_live_guardian_checkpoint_reader import (
    load_pinned_owned_checkpoint,
)
from app.t100_live_guardian_observer import observe_owned_read_only
from app.t100_live_readonly_probe import ReadOnlyMexcProbe


class GuardianOnceHalted(RuntimeError):
    pass


@dataclass(frozen=True)
class ReadOnlyCycleSummary:
    status: str
    managed_position_observed: bool = False
    native_market_stop_verified: bool = False
    foreign_position_count: int = 0
    alert: bool = True
    entry_allowed: bool = False
    live_authorization: bool = False
    emergency_close_allowed: bool = False
    mexc_orders_sent: int = 0


class GetOnlyMexcTransport:
    """Restricted GET protocol; deliberately does NOT implement _private_post."""

    _FIXED = frozenset({
        # Account-wide GET-only economic margin witness required by V40
        # completeness. This transport has NO POST capability.
        "/api/v1/private/account/assets",
        "/api/v1/private/order/open_order_total_count",
        "/api/v1/private/position/open_positions",
        "/api/v1/private/position/position_mode",
        "/api/v1/private/stoporder/open_orders",
        "/api/v1/private/stoporder/list/orders",
        "/api/v1/private/position/list/history_positions",
    })
    _EXTERNAL = re.compile(
        r"/api/v1/private/order/external/[A-Z0-9]+_USDT/[A-Za-z0-9_-]{1,128}"
    )
    _ORDER = re.compile(r"/api/v1/private/order/get/[1-9][0-9]*")
    _ORDER_DEALS = re.compile(
        r"/api/v1/private/order/deal_details/[1-9][0-9]*"
    )
    # Official MEXC Futures API domain since January 2026. Do not silently
    # fall back to retired contract.mexc.com or follow credentialed redirects.
    BASE_URL = "https://api.mexc.com"

    def __init__(self, client: Any, *, api_key: str, api_secret: str,
                 diagnostic_get_errors: bool = False,
                 retry_transient_positions_get: bool = False,
                 retry_transient_stops_get: bool = False,
                 transient_inventory_get_retries: int = 0):
        if type(diagnostic_get_errors) is not bool:
            raise GuardianOnceHalted("SIGNED_GET_DIAGNOSTIC_POLICY_INVALID")
        if type(retry_transient_positions_get) is not bool:
            raise GuardianOnceHalted("SIGNED_GET_POSITIONS_RETRY_POLICY_INVALID")
        if type(retry_transient_stops_get) is not bool:
            raise GuardianOnceHalted("SIGNED_GET_STOPS_RETRY_POLICY_INVALID")
        if (
            type(transient_inventory_get_retries) is not int
            or not 0 <= transient_inventory_get_retries <= 2
        ):
            raise GuardianOnceHalted("SIGNED_GET_INVENTORY_RETRY_COUNT_INVALID")
        if (type(api_key) is not str or len(api_key) < 12 or
                type(api_secret) is not str or len(api_secret) < 16):
            raise GuardianOnceHalted("SIGNED_GET_CREDENTIALS_NOT_CONFIGURED")
        self._client = client
        self._key = api_key
        self._secret = api_secret
        self._diagnostic_get_errors = diagnostic_get_errors
        self._retry_transient_positions_get = retry_transient_positions_get
        self._retry_transient_stops_get = retry_transient_stops_get
        self._transient_inventory_get_retries = transient_inventory_get_retries

    @classmethod
    def _allowed(cls, path: str) -> bool:
        return (type(path) is str and
                (path in cls._FIXED or
                 cls._EXTERNAL.fullmatch(path) is not None or
                 cls._ORDER.fullmatch(path) is not None or
                 cls._ORDER_DEALS.fullmatch(path) is not None))

    async def _private_get(
        self, path: str, params: dict[str, Any] | None = None,
    ) -> Any:
        payload = await self._signed_get_payload(path, params)
        return payload.get("data")

    async def _signed_get_payload(
        self, path: str, params: dict[str, Any] | None = None, *,
        allow_missing_codes: frozenset[int] = frozenset(),
    ) -> dict[str, Any] | None:
        """Signed GET returning the validated envelope, or ``None`` only for
        the explicitly allowlisted exact-origin "does not exist" rejection.

        ``allow_missing_codes`` exists for the one documented external-order
        lookup code (2040). It can never apply to another endpoint or another
        code, so a generic signed rejection still halts. ``None`` means the
        venue positively reported that the exact origin does not exist; it is
        NOT proof that no POST was attempted and never authorizes a retry.
        """
        if type(allow_missing_codes) is not frozenset or any(
                type(code) is not int or code <= 0
                for code in allow_missing_codes):
            raise GuardianOnceHalted("SIGNED_GET_MISSING_CODE_POLICY_INVALID")
        if allow_missing_codes and (
                allow_missing_codes != frozenset({2040})
                or self._EXTERNAL.fullmatch(path) is None):
            raise GuardianOnceHalted("SIGNED_GET_MISSING_CODE_SCOPE_INVALID")
        if not self._allowed(path):
            raise GuardianOnceHalted("MEXC_GET_ENDPOINT_NOT_ALLOWLISTED")
        if params is not None and (
                type(params) is not dict or
                any(type(k) is not str or type(v) not in (str, int)
                    for k, v in params.items())):
            raise GuardianOnceHalted("MEXC_GET_QUERY_NOT_CANONICAL")
        pairs = sorted((params or {}).items())
        query_string = urlencode(pairs)
        # Only signed, read-only, idempotent guardian inventory GETs.
        # Operational failures are invisible to the incident system until the
        # strictly bounded retry count is exhausted. Authentication, API,
        # content/schema and account-inconsistency failures are never retried.
        # The position-mode endpoint has its own independent existing policy.
        inventory_paths=frozenset((
            "/api/v1/private/account/assets",
            "/api/v1/private/order/open_order_total_count",
            "/api/v1/private/position/open_positions",
            "/api/v1/private/stoporder/open_orders",
        ))
        max_retries=(
            self._transient_inventory_get_retries
            if path in inventory_paths else 0
        )
        if path == "/api/v1/private/position/open_positions":
            max_retries=max(max_retries,int(self._retry_transient_positions_get))
        if path == "/api/v1/private/stoporder/open_orders":
            max_retries=max(max_retries,int(self._retry_transient_stops_get))
        retryable_codes=frozenset({
            "GUARDIAN_GET_TIMEOUT","GUARDIAN_GET_NETWORK",
            "GUARDIAN_GET_HTTP_429","GUARDIAN_GET_HTTP_5XX",
            "GUARDIAN_GET_HTTP_REQUEST_TIMEOUT","GUARDIAN_GET_HTTP_408",
            "GUARDIAN_GET_API_RATE_LIMIT","GUARDIAN_GET_API_SERVER",
        })
        def retry_delay(code:str)->float:
            return 3.0 if ("RATE_LIMIT" in code or "429" in code) else 1.0
        for attempt in range(max_retries+1):
            stamp = str(int(time.time() * 1000))
            signature = hmac.new(
                self._secret.encode(),
                f"{self._key}{stamp}{query_string}".encode(),
                hashlib.sha256,
            ).hexdigest()
            try:
                response = await self._client.get(
                    path, params=pairs,
                    headers={
                        "ApiKey": self._key,
                        "Request-Time": stamp,
                        "Signature": signature,
                        "Recv-Window": "10",
                        "Language": "en-US",
                    },
                )
                status_code = getattr(response, "status_code", 200)
                if type(status_code) is int and status_code >= 400:
                    try:
                        error_payload = response.json()
                    except Exception:
                        error_payload = None
                    if path == "/api/v1/private/position/position_mode":
                        from app.t100_v40_guardian_get_failure_codes import (
                            classify_mode_http_error,
                        )
                        raise GuardianOnceHalted(
                            classify_mode_http_error(
                                status_code, error_payload,
                            )
                        ) from None
                    if not self._diagnostic_get_errors:
                        raise GuardianOnceHalted(
                            "MEXC_SIGNED_GET_TRANSPORT_FAILED"
                        ) from None
                    from app.t100_v40_guardian_get_failure_codes import (
                        classify_inventory_http_error,
                    )
                    code = classify_inventory_http_error(
                        status_code, error_payload,
                    )
                    if attempt < max_retries and code in retryable_codes:
                        # No alert, error log or state mutation while retrying.
                        # Freshly sign each attempt and fail closed on the
                        # final attempt if the exchange still rejects.
                        await asyncio.sleep(
                            retry_delay(code) * (attempt + 1)
                        )
                        continue
                    raise GuardianOnceHalted(code) from None
                response.raise_for_status()
                payload = response.json()
                if (
                    type(payload) is not dict
                    or payload.get("success") is not True
                    or type(payload.get("code")) is not int
                    or payload["code"] != 0
                ):
                    if (
                        type(payload) is dict
                        and payload.get("success") is False
                        and type(payload.get("code")) is int
                        and payload["code"] in allow_missing_codes
                    ):
                        # Documented exact-origin absence only. It is a
                        # positive venue observation, never a POST/permit.
                        return None
                    if path == "/api/v1/private/position/position_mode":
                        from app.t100_v40_guardian_get_failure_codes import (
                            classify_mode_api_rejection,
                        )
                        raise GuardianOnceHalted(
                            classify_mode_api_rejection(payload)
                        ) from None
                    if self._diagnostic_get_errors:
                        from app.t100_v40_guardian_get_failure_codes import (
                            classify_inventory_get_api_rejection,
                        )
                        code = classify_inventory_get_api_rejection(payload)
                        if attempt < max_retries and code in retryable_codes:
                            await asyncio.sleep(
                                retry_delay(code) * (attempt + 1)
                            )
                            continue
                        raise GuardianOnceHalted(code) from None
                    raise GuardianOnceHalted(
                        "MEXC_SIGNED_GET_EXPLICITLY_REJECTED"
                    ) from None
                break
            except GuardianOnceHalted:
                raise
            except Exception as error:
                if path == "/api/v1/private/position/position_mode":
                    from app.t100_v40_guardian_get_failure_codes import (
                        classify_mode_transport_failure,
                    )
                    raise GuardianOnceHalted(
                        classify_mode_transport_failure(error)
                    ) from None
                if self._diagnostic_get_errors:
                    from app.t100_v40_guardian_get_failure_codes import (
                        classify_inventory_get_transport_failure,
                    )
                    code = classify_inventory_get_transport_failure(error)
                    if attempt < max_retries and code in retryable_codes:
                        # No alert, error log or state mutation while retrying.
                        # Freshly sign each attempt and fail closed on the
                        # final attempt if the transport still fails.
                        await asyncio.sleep(
                            retry_delay(code) * (attempt + 1)
                        )
                        continue
                    raise GuardianOnceHalted(code) from None
                raise GuardianOnceHalted("MEXC_SIGNED_GET_TRANSPORT_FAILED") from None
        return payload


def validate_once_config(env: Mapping[str, str]) -> dict[str, str]:
    """Require an isolated observer, not a live execution environment."""
    if (env.get("T100_GUARDIAN_OBSERVER_ENABLED") != "true" or
            env.get("T100_EXECUTION_MODE", "paper") != "paper" or
            env.get("T100_LIVE_ORDER_API_ENABLED", "false") != "false" or
            env.get("T100_LIVE_KILL_SWITCH", "true") != "true"):
        raise GuardianOnceHalted("READ_ONLY_OBSERVER_MODE_NOT_GATED")
    key = env.get("T100_GUARDIAN_MEXC_API_KEY", "")
    secret = env.get("T100_GUARDIAN_MEXC_API_SECRET", "")
    scope = env.get("T100_GUARDIAN_ACCOUNT_KEY_SHA256", "")
    position = env.get("T100_GUARDIAN_POSITION_ID", "")
    dsn = env.get("T100_GUARDIAN_READONLY_DB_DSN", "")
    ca_file = env.get("T100_GUARDIAN_DB_CA_FILE", "")
    if (not key or not secret or
            type(scope) is not str or not re.fullmatch("[a-f0-9]{64}", scope) or
            type(position) is not str or
            not re.fullmatch("[1-9][0-9]*", position) or
            not dsn.startswith(("postgresql://","postgres://")) or
            not ca_file):
        raise GuardianOnceHalted("READ_ONLY_OBSERVER_CONFIG_INCOMPLETE")
    from app.t100_live_guardian_checkpoint_reader import check_api_scope
    check_api_scope(api_key=key, pinned_scope_sha256=scope)
    return {
        "api_key": key,
        "api_secret": secret,
        "scope": scope,
        "position_id": position,
        "dsn": dsn,
        "ca_file": ca_file,
    }


async def inspect_once(
    *, conn: Any, api_key: str, pinned_scope_sha256: str,
    pinned_position_id: str, mexc_probe: ReadOnlyMexcProbe,
) -> ReadOnlyCycleSummary:
    ownership = await load_pinned_owned_checkpoint(
        conn, api_key=api_key,
        pinned_scope_sha256=pinned_scope_sha256,
        pinned_position_id=pinned_position_id,
    )
    if ownership.owned is None:
        return ReadOnlyCycleSummary(
            status="NO_MANAGED_CHECKPOINT_NO_EXCHANGE_ACTION",
            alert=False,
        )
    status = await observe_owned_read_only(
        owned=ownership.owned,
        actual_scope=pinned_scope_sha256,
        probe=mexc_probe,
    )
    return ReadOnlyCycleSummary(
        status=status.status,
        managed_position_observed=status.owned_position_seen,
        native_market_stop_verified=status.native_market_stop_verified,
        foreign_position_count=status.foreign_position_count,
        alert=status.alert,
    )


async def run_with_network(env: Mapping[str, str]) -> ReadOnlyCycleSummary:
    config = validate_once_config(env)
    # Imported only AFTER the read-only configuration is checked.
    import asyncpg
    import httpx

    # TLS must verify hostname and certificate against an explicitly pinned
    # CA file; never allow sslmode=disable or insecure HTTP.
    context = ssl.create_default_context(cafile=config["ca_file"])
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED

    conn = None
    try:
        conn = await asyncpg.connect(
            config["dsn"], timeout=8, command_timeout=15, ssl=context,
        )
        async with conn.transaction(readonly=True):
            async with httpx.AsyncClient(
                base_url=GetOnlyMexcTransport.BASE_URL,
                timeout=httpx.Timeout(20.0),
                follow_redirects=False,
            ) as http:
                get_only = GetOnlyMexcTransport(
                    http, api_key=config["api_key"],
                    api_secret=config["api_secret"],
                )
                return await inspect_once(
                    conn=conn, api_key=config["api_key"],
                    pinned_scope_sha256=config["scope"],
                    pinned_position_id=config["position_id"],
                    mexc_probe=ReadOnlyMexcProbe(get_only),
                )
    finally:
        if conn is not None:
            await conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="T100 read-only guardian once")
    parser.add_argument("--once", action="store_true",
                        help="Opt-in real signed GET + SELECT-only observation")
    args = parser.parse_args()
    if not args.once:
        print(json.dumps({
            "status": "OBSERVER_MODULE_INSTALLED_NOT_CONNECTED",
            "exchange_mutations": 0,
            "db_mutations": 0,
            "live_authorization": False,
        },sort_keys=True))
        return 0
    try:
        report = asyncio.run(run_with_network(os.environ))
    except Exception as exc:
        # Never display exception/URL/HTTP headers: environment may contain
        # credentials, DB DSN and account or position identifiers.
        print(json.dumps({
            "status": "OBSERVER_HALTED_FAIL_CLOSED",
            "error_class": type(exc).__name__,
            "exchange_mutations": 0,
            "db_mutations": 0,
            "live_authorization": False,
        },sort_keys=True))
        return 2
    from dataclasses import asdict
    print(json.dumps(asdict(report),sort_keys=True))
    return 0 if not report.alert else 1


if __name__ == "__main__":
    raise SystemExit(main())
