"""Isolated read-only UID diagnostics; no exchange or production access."""
from __future__ import annotations

import json
import httpx
import pytest

from app import t100_v40_account_uid_binding as binding

KEY = "test-key-0123456789"
SECRET = "test-secret-0123456789"
UID = "987654321"
PIN = binding.uid_fingerprint(UID)


async def observe(monkeypatch, statuses, *, retry=True, returned_uid=UID):
    calls = []
    sleeps = []
    remaining = iter(statuses)

    def handler(request):
        assert request.method == "GET"
        assert request.url.path == binding.PATH
        assert request.headers["X-MEXC-APIKEY"] == KEY
        assert "signature" in request.url.params
        calls.append(request)
        status = next(remaining)
        if status == 200:
            return httpx.Response(status, json={"data": {"uid": returned_uid}})
        return httpx.Response(status, text="private-response-marker")

    async def pause(delay):
        sleeps.append(delay)

    monkeypatch.setattr(binding.asyncio, "sleep", pause)
    async with httpx.AsyncClient(
        base_url="https://api.mexc.com", transport=httpx.MockTransport(handler)
    ) as client:
        result = await binding.read_v40_account_uid_binding(
            key=KEY, secret=SECRET, pinned_uid_sha256=PIN, client=client,
            retry_transient=retry,
        )
    return result, calls, sleeps


def failures(capsys):
    captured = capsys.readouterr().out
    for sensitive in (KEY, SECRET, UID, PIN, "private-response-marker", "signature="):
        assert sensitive not in captured
    return [event for line in captured.splitlines()
            if (event := json.loads(line))["status"] == "V40_ACCOUNT_UID_READ_FAILURE"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
async def test_transient_read_recovers_only_with_fresh_match(monkeypatch, capsys, status):
    result, calls, sleeps = await observe(monkeypatch, [status, 200])
    assert result.account_uid_bound is True
    assert result.entry_allowed is False and result.live_authorization is False
    assert result.mexc_posts == 0
    assert len(calls) == 2 and sleeps == [0.5]
    assert failures(capsys) == [{
        "status": "V40_ACCOUNT_UID_READ_FAILURE", "attempt": 1,
        "reason": "TRANSIENT_HTTP", "retrying": True, "http_status": status, "mexc_error_code": None,
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 418, 422])
async def test_nontransient_rejection_still_fails_closed(monkeypatch, capsys, status):
    result, calls, sleeps = await observe(monkeypatch, [status, 200])
    assert not result.account_uid_bound
    assert not result.entry_allowed and not result.live_authorization
    assert result.mexc_posts == 0
    assert len(calls) == 1 and sleeps == []
    assert failures(capsys) == [{
        "status": "V40_ACCOUNT_UID_READ_FAILURE", "attempt": 1,
        "reason": "HTTP_REJECTED", "retrying": False, "http_status": status, "mexc_error_code": None,
    }]


@pytest.mark.asyncio
async def test_retries_remain_bounded(monkeypatch, capsys):
    result, calls, sleeps = await observe(monkeypatch, [408, 408, 408])
    assert not result.account_uid_bound
    assert len(calls) == 3 and sleeps == [0.5, 1.0]
    assert [event["retrying"] for event in failures(capsys)] == [True, True, False]


@pytest.mark.asyncio
async def test_retry_opt_in_preserved(monkeypatch, capsys):
    result, calls, sleeps = await observe(monkeypatch, [408, 200], retry=False)
    assert not result.account_uid_bound
    assert len(calls) == 1 and sleeps == []
    assert failures(capsys)[0]["retrying"] is False


@pytest.mark.asyncio
async def test_recovered_http_does_not_waive_identity_mismatch(monkeypatch, capsys):
    result, calls, sleeps = await observe(monkeypatch, [408, 200], returned_uid="99999")
    assert not result.account_uid_bound
    assert result.status == "V40_ACCOUNT_UID_PIN_MISMATCH"
    assert len(calls) == 2 and sleeps == [0.5]
    assert failures(capsys)[0]["http_status"] == 408


async def observe_timestamp(monkeypatch, responses, *, retry=True, server_offset=3000,
                            server_status=200, returned_uid=UID, fixed_now=None):
    calls = []
    remaining = iter(responses)
    async def pause(delay):
        pass
    monkeypatch.setattr(binding.asyncio, "sleep", pause)

    def handler(request):
        calls.append(request)
        assert request.method == "GET"
        if request.url.path == "/api/v3/time":
            assert "X-MEXC-APIKEY" not in request.headers
            assert not request.url.query
            return httpx.Response(server_status, json={
                "serverTime": int(binding.time.time() * 1000) + server_offset,
            })
        assert request.url.path == binding.PATH
        assert request.headers["X-MEXC-APIKEY"] == KEY
        assert "signature" in request.url.params
        code = next(remaining)
        if code is None:
            return httpx.Response(200, json={"data": {"uid": returned_uid}})
        return httpx.Response(400, json={"code": code, "msg": "private-response-marker"})

    async with httpx.AsyncClient(
        base_url="https://api.mexc.com", transport=httpx.MockTransport(handler)
    ) as client:
        result = await binding.read_v40_account_uid_binding(
            key=KEY, secret=SECRET, pinned_uid_sha256=PIN, client=client,
            retry_transient=retry, now_ms=fixed_now,
        )
    return result, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [700003, "700003"])
async def test_timestamp_rejection_fetches_time_and_resigns(monkeypatch, capsys, code):
    import hashlib
    import hmac
    result, calls = await observe_timestamp(monkeypatch, [code, None])
    assert result.account_uid_bound and not result.entry_allowed
    assert [r.url.path for r in calls] == [binding.PATH, "/api/v3/time", binding.PATH]
    t0, t1 = (int(r.url.params["timestamp"]) for r in (calls[0], calls[2]))
    assert 2500 <= t1 - t0 <= 4000
    for request in (calls[0], calls[2]):
        expected = hmac.new(SECRET.encode(), ("timestamp=" + request.url.params["timestamp"]).encode(),
                            hashlib.sha256).hexdigest()
        assert request.url.params["signature"] == expected
    assert failures(capsys) == [{
        "status": "V40_ACCOUNT_UID_READ_FAILURE", "attempt": 1,
        "reason": "TIMESTAMP_REJECTED", "retrying": True, "http_status": 400,
        "mexc_error_code": 700003,
    }]


@pytest.mark.asyncio
@pytest.mark.parametrize("code,logged", [
    (700001, 700001), (700002, 700002), (700006, 700006), (700007, 700007),
    (999999, 999999), (True, None), ("secret-0123456789", None),
])
async def test_other_400s_never_sync_or_retry(monkeypatch, capsys, code, logged):
    result, calls = await observe_timestamp(monkeypatch, [code, None])
    assert not result.account_uid_bound and len(calls) == 1
    assert failures(capsys)[0]["mexc_error_code"] == logged


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"server_offset": 61000}, {"server_status": 503},
])
async def test_invalid_time_response_fails_closed(monkeypatch, capsys, kwargs):
    result, calls = await observe_timestamp(monkeypatch, [700003, None], **kwargs)
    assert not result.account_uid_bound and len(calls) == 2
    assert failures(capsys)[0]["reason"] == "TIMESTAMP_SYNC_UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"retry": False}, {"fixed_now": 123456789}])
async def test_no_time_sync_without_retry_opt_in_and_live_clock(monkeypatch, capsys, kwargs):
    result, calls = await observe_timestamp(monkeypatch, [700003, None], **kwargs)
    assert not result.account_uid_bound and len(calls) == 1
    assert failures(capsys)[0]["retrying"] is False


@pytest.mark.asyncio
async def test_timestamp_retries_bounded(monkeypatch, capsys):
    result, calls = await observe_timestamp(monkeypatch, [700003, 700003, 700003])
    assert not result.account_uid_bound
    assert [r.url.path for r in calls] == [
        binding.PATH, "/api/v3/time", binding.PATH, "/api/v3/time", binding.PATH,
    ]
    assert [event["retrying"] for event in failures(capsys)] == [True, True, False]


@pytest.mark.asyncio
async def test_time_sync_never_waives_uid_mismatch(monkeypatch, capsys):
    result, calls = await observe_timestamp(monkeypatch, [700003, None], returned_uid="12345")
    assert result.status == "V40_ACCOUNT_UID_PIN_MISMATCH"
    assert not result.account_uid_bound and len(calls) == 3
    assert failures(capsys)[0]["retrying"] is True



@pytest.mark.asyncio
async def test_uid_700022_retries_with_fresh_matching_identity(monkeypatch, capsys):
    result, calls = await observe_timestamp(monkeypatch, [700022, None])
    assert result.account_uid_bound and not result.transient_read_unavailable
    assert len(calls) == 2 and all(r.url.path == binding.PATH for r in calls)
    assert failures(capsys)[0]["reason"] == "UID_TEMPORARY_REJECTION"


@pytest.mark.asyncio
async def test_uid_700022_exhaustion_is_unavailable_not_authorized(monkeypatch, capsys):
    result, calls = await observe_timestamp(monkeypatch, [700022, 700022, 700022])
    assert len(calls) == 3 and not result.account_uid_bound
    assert result.transient_read_unavailable and not result.live_authorization
    assert [r["retrying"] for r in failures(capsys)] == [True, True, False]


@pytest.mark.asyncio
async def test_uid_700022_retry_cannot_waive_pin_mismatch(monkeypatch, capsys):
    result, calls = await observe_timestamp(monkeypatch, [700022, None], returned_uid="12345")
    assert len(calls) == 2 and result.status == "V40_ACCOUNT_UID_PIN_MISMATCH"
    assert not result.transient_read_unavailable and not result.account_uid_bound
