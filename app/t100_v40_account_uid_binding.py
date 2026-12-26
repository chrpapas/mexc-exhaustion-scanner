"""Read-only account binding: signed Spot V3 ``GET /api/v3/uid`` (no POST).

MEXC documents ``GET /api/v3/uid`` (permission SPOT_ACCOUNT_READ, weight 1)
returning the UID of the account that owns the signing API key. Comparing that
UID with an operator-pinned fingerprint (``T100_V40_ACCOUNT_UID_SHA256`` =
sha256 of the decimal UID string) binds the configured credentials to one
specific MEXC account or sub-account. The UID itself is never logged or
returned; only a boolean match and fixed statuses leave this module.

What this proves: the exchange reports that the signing key belongs to the
pinned UID. What it does not prove: that the pinned UID is the intended
dedicated V40 sub-account. That enrolment is an operator action, recorded
outside the repository. Nothing here authorizes an order.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import hmac
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

PATH = "/api/v3/uid"
UID_PIN_KEY = "T100_V40_ACCOUNT_UID_SHA256"
STATUS_BOUND = "V40_ACCOUNT_UID_MATCHES_PIN_NONAUTHORIZING"
_UID_RETRY_DELAYS = (0.5, 1.0)
_UID_RETRY_HTTP = frozenset((408, 429, 500, 502, 503, 504))
_TIMESTAMP_ERROR = 700003
# Observed intermittent HTTP 400 on signed UID reads in both independent
# production clients. Only this endpoint/code pair is treated as unavailable,
# never as evidence of a matching identity or a retryable order POST.
_UID_TEMPORARY_REJECTION = 700022
_MAX_CLOCK_OFFSET_MS = 60_000
_MAX_TIME_RTT_MS = 2_000


def _error_code(response: httpx.Response) -> int | None:
    """Extract only a bounded numeric code; never log the remote body."""
    try:
        body = response.json()
    except Exception:
        return None
    code = body.get("code") if type(body) is dict else None
    if type(code) is int and -9999999 <= code <= 9999999:
        return code
    if type(code) is str and re.fullmatch(r"-?[0-9]{1,7}", code):
        return int(code)
    return None


async def _server_clock_offset(client: httpx.AsyncClient) -> int | None:
    """One unsigned, same-host time GET; bounded offset and round-trip."""
    start = int(time.time() * 1000)
    started = time.monotonic()
    try:
        response = await client.get("/api/v3/time", timeout=2.0)
        response.raise_for_status()
        body = response.json()
    except Exception:
        return None
    elapsed = (time.monotonic() - started) * 1000
    end = int(time.time() * 1000)
    server = body.get("serverTime") if type(body) is dict else None
    if (type(server) is not int or server <= 0 or elapsed < 0
            or elapsed > _MAX_TIME_RTT_MS or abs((end - start) - elapsed) > 250):
        return None
    offset = server - ((start + end) // 2)
    return offset if abs(offset) <= _MAX_CLOCK_OFFSET_MS else None


@dataclass(frozen=True)
class V40AccountUidBinding:
    status: str
    account_uid_bound: bool = False
    entry_allowed: bool = False
    live_authorization: bool = False
    mexc_posts: int = 0
    transient_read_unavailable: bool = False


def uid_fingerprint(uid: str) -> str:
    """The pin format: sha256 hex of the decimal UID string."""
    return hashlib.sha256(uid.encode("utf-8")).hexdigest()


def valid_uid_pin(pin: object) -> bool:
    return type(pin) is str and re.fullmatch(r"[a-f0-9]{64}", pin) is not None


async def read_v40_account_uid_binding(
    *, key: str, secret: str, pinned_uid_sha256: str,
    client: httpx.AsyncClient | None = None, now_ms: int | None = None,
    retry_transient: bool = False,
) -> V40AccountUidBinding:
    """Signed GET; optional bounded transport retries before a cycle starts.

    A matching fresh response is required. Never retry a UID mismatch, invalid
    response, credential/configuration error, or unclassified HTTP rejection.
    Only documented HTTP 400 timestamp rejection can trigger a time sync.
    The observed UID-only 700022 rejection permits bounded fresh GET retries.
    Existing callers retain one attempt unless explicitly opting in.
    """
    def fail(status: str, *, transient: bool = False) -> V40AccountUidBinding:
        # Fixed status from this function only; never serialize UID, pin,
        # credentials, request metadata or remote response content.
        print(json.dumps({
            "status": "V40_ACCOUNT_UID_BINDING_FAILURE",
            "reason": status,
        }, sort_keys=True), flush=True)
        return V40AccountUidBinding(status, transient_read_unavailable=transient)
    if (
        type(key) is not str or len(key) < 12 or key != key.strip()
        or type(secret) is not str or len(secret) < 16 or secret != secret.strip()
    ):
        return fail("V40_ACCOUNT_UID_CREDENTIALS_UNAVAILABLE")
    if not valid_uid_pin(pinned_uid_sha256):
        return fail("V40_ACCOUNT_UID_PIN_FORMAT_INVALID")
    created = client is None
    if created:
        client = httpx.AsyncClient(
            base_url="https://api.mexc.com", trust_env=False,
            follow_redirects=False, timeout=httpx.Timeout(6.0),
        )
    delays = _UID_RETRY_DELAYS if retry_transient is True else ()
    clock_offset_ms = 0
    try:
        if str(client.base_url).rstrip("/") != "https://api.mexc.com":
            return fail("V40_ACCOUNT_UID_HOST_UNPINNED")
        for attempt in range(len(delays) + 1):
            timestamp = int(time.time() * 1000) + clock_offset_ms if now_ms is None else now_ms
            if type(timestamp) is not int or timestamp <= 0:
                return fail("V40_ACCOUNT_UID_CLOCK_INVALID")
            # Re-sign each attempt; never reuse a stale real timestamp.
            unsigned = urlencode((("timestamp", str(timestamp)),))
            signature = hmac.new(
                secret.encode("utf-8"), unsigned.encode("utf-8"), hashlib.sha256,
            ).hexdigest()
            retryable = False
            http_status: int | None = None
            mexc_error_code: int | None = None
            clock_sync = False
            try:
                response = await client.get(
                    PATH + "?" + unsigned + "&signature=" + signature,
                    headers={"X-MEXC-APIKEY": key},
                )
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPStatusError as exc:
                http_status = exc.response.status_code
                mexc_error_code = _error_code(exc.response)
                retryable = http_status in _UID_RETRY_HTTP
                detail = "TRANSIENT_HTTP" if retryable else "HTTP_REJECTED"
                if http_status == 400 and mexc_error_code == _UID_TEMPORARY_REJECTION:
                    retryable = True
                    detail = "UID_TEMPORARY_REJECTION"
                if http_status == 400 and mexc_error_code == _TIMESTAMP_ERROR:
                    detail = "TIMESTAMP_REJECTED"
                    retryable = now_ms is None
                    clock_sync = retryable
            except (httpx.TimeoutException, httpx.NetworkError,
                    httpx.RemoteProtocolError):
                retryable = True
                detail = "TRANSIENT_TRANSPORT"
            except Exception:
                detail = "RESPONSE_OR_REQUEST_INVALID"
            else:
                break
            # Fixed codes and numeric HTTP status only; no URLs, headers, bodies or UID.
            will_retry = retryable and attempt < len(delays)
            if will_retry and clock_sync:
                offset = await _server_clock_offset(client)
                if offset is None:
                    will_retry = False
                    detail = "TIMESTAMP_SYNC_UNAVAILABLE"
                else:
                    clock_offset_ms = offset
            print(json.dumps({
                "status": "V40_ACCOUNT_UID_READ_FAILURE",
                "attempt": attempt + 1, "reason": detail,
                "retrying": will_retry,
                "http_status": http_status,
                "mexc_error_code": mexc_error_code,
            }, sort_keys=True), flush=True)
            if not will_retry:
                return fail("V40_ACCOUNT_UID_GET_UNAVAILABLE", transient=(
                    detail in ("UID_TEMPORARY_REJECTION", "TRANSIENT_HTTP", "TRANSIENT_TRANSPORT")
                ))
            await asyncio.sleep(delays[attempt])
    finally:
        if created:
            await client.aclose()
    body = payload.get("data", payload) if type(payload) is dict else None
    uid = body.get("uid") if type(body) is dict else None
    if type(uid) is int and not isinstance(uid, bool):
        uid = str(uid)
    if type(uid) is not str or re.fullmatch(r"[1-9][0-9]{0,19}", uid) is None:
        return fail("V40_ACCOUNT_UID_RESPONSE_INVALID")
    if not hmac.compare_digest(uid_fingerprint(uid), pinned_uid_sha256):
        return fail("V40_ACCOUNT_UID_PIN_MISMATCH")
    return V40AccountUidBinding(STATUS_BOUND, account_uid_bound=True)
