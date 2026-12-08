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

import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

PATH = "/api/v3/uid"
UID_PIN_KEY = "T100_V40_ACCOUNT_UID_SHA256"
STATUS_BOUND = "V40_ACCOUNT_UID_MATCHES_PIN_NONAUTHORIZING"


@dataclass(frozen=True)
class V40AccountUidBinding:
    status: str
    account_uid_bound: bool = False
    entry_allowed: bool = False
    live_authorization: bool = False
    mexc_posts: int = 0


def uid_fingerprint(uid: str) -> str:
    """The pin format: sha256 hex of the decimal UID string."""
    return hashlib.sha256(uid.encode("utf-8")).hexdigest()


def valid_uid_pin(pin: object) -> bool:
    return type(pin) is str and re.fullmatch(r"[a-f0-9]{64}", pin) is not None


async def read_v40_account_uid_binding(
    *, key: str, secret: str, pinned_uid_sha256: str,
    client: httpx.AsyncClient | None = None, now_ms: int | None = None,
) -> V40AccountUidBinding:
    """One signed GET; True only when the reported UID matches the pin."""
    fail = V40AccountUidBinding
    if (
        type(key) is not str or len(key) < 12 or key != key.strip()
        or type(secret) is not str or len(secret) < 16 or secret != secret.strip()
    ):
        return fail("V40_ACCOUNT_UID_CREDENTIALS_UNAVAILABLE")
    if not valid_uid_pin(pinned_uid_sha256):
        return fail("V40_ACCOUNT_UID_PIN_FORMAT_INVALID")
    timestamp = int(time.time() * 1000) if now_ms is None else now_ms
    if type(timestamp) is not int or timestamp <= 0:
        return fail("V40_ACCOUNT_UID_CLOCK_INVALID")
    # The Spot API signs the EXACT query string without the signature.
    unsigned = urlencode((("timestamp", str(timestamp)),))
    signature = hmac.new(
        secret.encode("utf-8"), unsigned.encode("utf-8"), hashlib.sha256,
    ).hexdigest()
    created = client is None
    if created:
        client = httpx.AsyncClient(
            base_url="https://api.mexc.com", trust_env=False,
            follow_redirects=False, timeout=httpx.Timeout(6.0),
        )
    try:
        if str(client.base_url).rstrip("/") != "https://api.mexc.com":
            return fail("V40_ACCOUNT_UID_HOST_UNPINNED")
        response = await client.get(
            PATH + "?" + unsigned + "&signature=" + signature,
            headers={"X-MEXC-APIKEY": key},
        )
        response.raise_for_status()
        payload = response.json()
    except Exception:
        # Never log the signed URL, response body, key, secret or UID.
        return fail("V40_ACCOUNT_UID_GET_UNAVAILABLE")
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
