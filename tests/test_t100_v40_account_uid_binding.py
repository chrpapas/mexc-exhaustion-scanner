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
        "reason": "TRANSIENT_HTTP", "retrying": True, "http_status": status,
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
        "reason": "HTTP_REJECTED", "retrying": False, "http_status": status,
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
