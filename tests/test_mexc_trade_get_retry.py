"""Bounded MEXC private GET retries for transient exchange failures only."""
from __future__ import annotations

import httpx
import pytest

from app import mexc_trade as m
from app.mexc_trade import MexcTradeClient, MexcTradeError

_REQ = httpx.Request("GET", "https://api.mexc.com/api/v1/private/account/assets")


class FakeHttp:
    def __init__(self, events):
        self.events = list(events)
        self.calls = []

    async def get(self, path, params=None, headers=None):
        self.calls.append((path, params, headers))
        event = self.events.pop(0)
        if isinstance(event, Exception):
            raise event
        if isinstance(event, tuple):
            status, payload = event
            return httpx.Response(
                status, json=payload,
                request=httpx.Request("GET", "https://api.mexc.com" + path),
            )
        if isinstance(event, dict):
            return httpx.Response(
                200, json=event,
                request=httpx.Request("GET", "https://api.mexc.com" + path),
            )
        return httpx.Response(
            event, json={"success": event == 200, "code": 0, "data": []},
            request=httpx.Request("GET", "https://api.mexc.com" + path),
        )


async def make(events, *, get_retries=2):
    client = MexcTradeClient(
        "https://api.mexc.com", api_key="a" * 16, api_secret="b" * 32,
        get_retries=get_retries,
    )
    original = client.client
    client.client = FakeHttp(events)
    await original.aclose()
    return client


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,delay", [
    (httpx.ReadTimeout("secret", request=_REQ), 1.0),
    (httpx.ConnectError("secret", request=_REQ), 1.0),
    ((429, {"success": False, "code": 0}), 3.0),
    ((503, {"success": False, "code": 0}), 1.0),
    ((400, {"success": False, "code": 510, "msg": "secret"}), 3.0),
    ((400, {"success": False, "code": 501, "msg": "secret"}), 1.0),
    ({"success": False, "code": 510, "msg": "secret"}, 3.0),
    ({"success": False, "code": 501, "msg": "secret"}, 1.0),
])
async def test_transient_get_failures_retry_with_fresh_headers(
    monkeypatch, failure, delay,
):
    client = await make([failure, {"success": True, "code": 0, "data": ["ok"]}])
    sleeps = []
    async def pause(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(m.asyncio, "sleep", pause)
    ticks = iter([1000.0, 1001.0, 1002.0])
    monkeypatch.setattr(m.time, "time", lambda: next(ticks))
    assert await client._private_get("/api/v1/private/account/assets") == ["ok"]
    assert len(client.client.calls) == 2
    assert sleeps == [delay]
    first = client.client.calls[0][2]
    second = client.client.calls[1][2]
    assert first["Request-Time"] == "1000000"
    assert second["Request-Time"] == "1001000"
    assert first["Signature"] != second["Signature"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    (401, {"success": False, "code": 401, "msg": "secret"}),
    (403, {"success": False, "code": 403, "msg": "secret"}),
    (400, {"success": False, "code": 602, "msg": "secret"}),
    (400, {"success": False, "code": 701, "msg": "secret"}),
    (400, {"success": False, "code": 9999, "msg": "secret"}),
    (400, {"success": False, "code": 0, "msg": "secret"}),
    {"success": False, "code": 602, "data": None},
    {"success": False, "code": 9999, "data": None},
])
async def test_auth_permission_and_unknown_failures_never_retry(
    monkeypatch, failure,
):
    client = await make([failure, {"success": True, "code": 0, "data": ["ok"]}])
    async def unexpected(_):
        raise AssertionError("UNSAFE_RETRY")
    monkeypatch.setattr(m.asyncio, "sleep", unexpected)
    with pytest.raises((httpx.HTTPStatusError, MexcTradeError)):
        await client._private_get("/api/v1/private/account/assets")
    assert len(client.client.calls) == 1


@pytest.mark.asyncio
async def test_default_client_keeps_single_attempt(monkeypatch):
    client = await make([httpx.ReadTimeout("secret", request=_REQ)], get_retries=0)
    async def unexpected(_):
        raise AssertionError("UNSAFE_RETRY")
    monkeypatch.setattr(m.asyncio, "sleep", unexpected)
    with pytest.raises(httpx.ReadTimeout):
        await client._private_get("/api/v1/private/account/assets")
    assert len(client.client.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,delays", [
    (httpx.ReadTimeout("secret", request=_REQ), [1.0, 2.0]),
    ((429, {"success": False, "code": 0}), [3.0, 6.0]),
])
async def test_retries_are_bounded_and_fail_closed(monkeypatch, failure, delays):
    client = await make([failure, failure, failure, {"success": True, "code": 0, "data": []}])
    sleeps = []
    async def pause(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(m.asyncio, "sleep", pause)
    with pytest.raises((httpx.ReadTimeout, httpx.HTTPStatusError)):
        await client._private_get("/api/v1/private/account/assets")
    assert len(client.client.calls) == 3
    assert sleeps == delays


def test_get_retry_count_is_bounded_and_typed():
    for bad in (-1, 4, "2", True, None):
        with pytest.raises(ValueError, match="MEXC_PRIVATE_GET_RETRIES_INVALID"):
            MexcTradeClient(
                "https://api.mexc.com", api_key="a" * 16,
                api_secret="b" * 32, get_retries=bad,
            )
