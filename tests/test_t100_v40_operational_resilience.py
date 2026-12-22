"""Offline regression for read resilience; no venue, SQL or live permits."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app import mexc_trade as transport
from app import t100_v40_portfolio_application as portfolio
from app.t100_live_readonly_probe import ReadOnlyMexcProbe, VenueReadHalted
from tests.test_t100_v40_render_four_slot_portfolio_worker import _env as worker_env

KEY = "offline-test-key"
SECRET = "offline-test-secret"
MODE = "/api/v1/private/position/position_mode"
POSITIONS = "/api/v1/private/position/open_positions"
STOPS = "/api/v1/private/stoporder/open_orders"
PUBLIC = "/api/v1/contract/depth/OFFLINE_SECRET_SYMBOL"


async def make_client(handler, *, private_retries=2, public_retries=2):
    client = transport.MexcTradeClient(
        "https://api.mexc.com", api_key=KEY, api_secret=SECRET,
        get_retries=private_retries, public_get_retries=public_retries,
    )
    await client.client.aclose()
    client.client = httpx.AsyncClient(
        base_url="https://api.mexc.com", transport=httpx.MockTransport(handler),
    )
    return client


def events(capsys):
    output = capsys.readouterr().out
    for secret in (KEY, SECRET, "OFFLINE_SECRET_SYMBOL", "private-response-marker",
                   "signature=", "https://api.mexc.com"):
        assert secret not in output
    return [json.loads(line) for line in output.splitlines() if line.startswith("{")]


@pytest.mark.asyncio
@pytest.mark.parametrize("private,path", [(True, POSITIONS), (False, PUBLIC)])
async def test_bounded_transient_read_recovery_and_metrics(monkeypatch, capsys, private, path):
    calls, sleeps = [], []
    async def pause(delay):
        sleeps.append(delay)
    monkeypatch.setattr(transport.asyncio, "sleep", pause)

    def handler(request):
        assert request.method == "GET"
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json={"success": False, "code": 501,
                                             "message": "private-response-marker"})
        return httpx.Response(200, json={"success": True, "data": []})

    client = await make_client(handler)
    try:
        getter = client._private_get if private else client._public_get
        assert await getter(path) == []
        assert len(calls) == 2 and sleeps == [1.0]
        assert all(("ApiKey" in req.headers) is private for req in calls)
        logs = events(capsys)
        endpoint = "OPEN_POSITIONS" if private else "DEPTH"
        assert logs == [{
            "status": "MEXC_GET_FAILURE", "endpoint": endpoint,
            "http_status": 503, "mexc_error_code": 501,
            "failure_class": "TRANSIENT_HTTP", "attempt": 1,
            "retrying": True, "retry_exhausted": False,
        }, {"status": "MEXC_GET_RECOVERED", "endpoint": endpoint, "attempt": 2}]
        metrics = client.take_get_metrics()
        assert list(metrics) == [endpoint]
        assert metrics[endpoint]["attempts"] == 2
        assert metrics[endpoint]["retries"] == 1
        assert metrics[endpoint]["http_non_2xx"] == 1
        assert metrics[endpoint]["latency_ms_total"] >= 0
        assert client.take_get_metrics() == {}
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("status,code", [(400, 9999), (401, 510), (403, 510), (418, 510),
                                         (503, 701)])
async def test_auth_and_unknown_rejections_do_not_retry(monkeypatch, capsys, private, status, code):
    calls = []
    async def forbidden(_):
        raise AssertionError("unexpected retry")
    monkeypatch.setattr(transport.asyncio, "sleep", forbidden)

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"success": False, "code": code,
                                            "message": "private-response-marker"})

    client = await make_client(handler)
    try:
        with pytest.raises(httpx.HTTPStatusError) as caught:
            await (client._private_get(POSITIONS) if private else client._public_get(PUBLIC))
        assert len(calls) == 1
        failure = transport.get_failure_evidence(caught.value)
        assert failure is not None and not failure.retryable
        assert events(capsys)[0]["retrying"] is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_public_retry_is_opt_in_and_exhaustion_is_typed(monkeypatch, capsys):
    calls = []
    async def pause(_):
        pass
    monkeypatch.setattr(transport.asyncio, "sleep", pause)
    def handler(request):
        calls.append(request)
        return httpx.Response(503, text="private-response-marker")
    for retries in (0, 2):
        calls.clear()
        client = await make_client(handler, public_retries=retries)
        try:
            with pytest.raises(httpx.HTTPStatusError) as caught:
                await client._public_get(PUBLIC)
            assert len(calls) == retries + 1
            assert transport.get_failure_evidence(caught.value).retryable
            assert events(capsys)[-1]["retry_exhausted"] is True
        finally:
            await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_invalid_json_never_retries(monkeypatch, capsys, private):
    calls = []
    async def forbidden(_):
        raise AssertionError("unexpected retry")
    monkeypatch.setattr(transport.asyncio, "sleep", forbidden)
    def handler(request):
        calls.append(request)
        return httpx.Response(200, text="private-response-marker")
    client = await make_client(handler)
    try:
        with pytest.raises(ValueError) as caught:
            await (client._private_get(POSITIONS) if private else client._public_get(PUBLIC))
        assert len(calls) == 1
        assert not transport.get_failure_evidence(caught.value).retryable
        assert events(capsys)[0]["failure_class"] == "RESPONSE_INVALID"
    finally:
        await client.close()


def minimal_app(client, logicals):
    app = object.__new__(portfolio.V40PortfolioApplication)
    app.clock_s = lambda: 1_700_000_000.0
    app.leases = SimpleNamespace(acquire=AsyncMock(return_value=object()))
    app.holder_id = "offline"
    app.position_events = None
    app._review_baseline = object()
    app._bound = AsyncMock(return_value=True)
    app._logicals = AsyncMock(return_value=logicals)
    app.probe = ReadOnlyMexcProbe(client)
    app._manage = AsyncMock(side_effect=AssertionError("management called"))
    app._entry = AsyncMock(side_effect=AssertionError("entry called"))
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_path", [MODE, POSITIONS, STOPS])
async def test_only_pre_management_classified_reads_defer_cycle(monkeypatch, capsys, failed_path):
    calls = []
    async def pause(_):
        pass
    monkeypatch.setattr(transport.asyncio, "sleep", pause)
    def handler(request):
        assert request.method == "GET"
        calls.append(request.url.path)
        if request.url.path == failed_path:
            return httpx.Response(503, json={"success": False, "code": 501})
        return httpx.Response(200, json={"success": True,
                                          "data": 1 if request.url.path == MODE else []})
    client = await make_client(handler)
    app = minimal_app(client, [])
    try:
        report = await app.run_cycle()
        assert report.status == portfolio.PRECHECK_READ_DEGRADED
        assert not report.ordinary and not report.order_post_may_have_occurred
        assert report.entry_permit_result == "NOT_REQUESTED"
        assert report.live_authorization is False
        assert calls.count(failed_path) == 3
        assert app._bound.await_count == 1
        assert app._entry.await_count == app._manage.await_count == 0
        assert app._review_baseline is None
        assert events(capsys)[-1]["retry_exhausted"] is True
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_path,status,logicals,positions", [
    (MODE, 400, [], []),
    (MODE, 503, [{"state": "OPEN", "symbol": "TEST_USDT"}], []),
    (POSITIONS, 503, [{"state": "OPEN", "symbol": "TEST_USDT"}], []),
    (STOPS, 503, [], [{"symbol": "TEST_USDT"}]),
])
async def test_nontransient_and_known_exposure_keep_hard_halt(
    monkeypatch, failed_path, status, logicals, positions,
):
    async def pause(_):
        pass
    monkeypatch.setattr(transport.asyncio, "sleep", pause)
    def handler(request):
        if request.url.path == failed_path:
            return httpx.Response(status, json={"success": False, "code": 9999})
        return httpx.Response(200, json={"success": True,
                                          "data": 1 if request.url.path == MODE else positions})
    client = await make_client(handler)
    app = minimal_app(client, logicals)
    try:
        with pytest.raises(VenueReadHalted):
            await app.run_cycle()
        assert app._entry.await_count == app._manage.await_count == 0
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_uid_and_invalid_probe_schema_never_enter_degraded_recovery():
    def handler(request):
        return httpx.Response(200, json={"success": True, "data": "invalid"})
    client = await make_client(handler)
    app = minimal_app(client, [])
    try:
        with pytest.raises(VenueReadHalted, match="POSITION_MODE_RESPONSE_UNVERIFIED"):
            await app.run_cycle()
        app._bound.return_value = False
        report = await app.run_cycle()
        assert report.status == "V40_APP_ACCOUNT_UID_BINDING_NOT_VERIFIED"
        assert not report.ordinary and not report.order_post_may_have_occurred
        assert app._entry.await_count == 0
        assert portfolio.safe_venue_read_reason(VenueReadHalted("private-response-marker")) is None
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [True, False])
async def test_monitor_groups_degraded_incident_and_requires_fresh_cycle(monkeypatch, recover):
    import asyncpg
    from app import t100_v40_discord_events as discord
    from app import t100_v40_position_events as position_events

    degraded = lambda: portfolio.V40AppCycleReport(
        portfolio.PRECHECK_READ_DEGRADED,
        events=["precheck:OPEN_POSITIONS:TRANSIENT_HTTP"], account_identity_verified=True,
    )
    reports = [degraded(), degraded()]
    reports.append(portfolio.V40AppCycleReport(
        "V40_APP_WAIT_GENUINE_STAGE2", account_identity_verified=True,
    ) if recover else degraded())
    seen, reconciled, notices, sleeps = [], [], [], []

    class Pool:
        async def close(self):
            pass

    async def create_pool(**_kwargs):
        return Pool()

    class Events:
        def __init__(self, **_kwargs):
            self.wake = asyncio.Event()
        async def run(self):
            pass
        def mark_rest_reconciled(self, now_ms):
            reconciled.append(now_ms)

    class App:
        def __init__(self, **kwargs):
            # No live exchange, no SQL, no permits in this fixture.
            assert type(kwargs["client"]) is portfolio.V40ReadOnlyMexcClient
        def clock_s(self):
            return 1.0
        async def run_cycle(self):
            seen.append(len(seen))
            return reports.pop(0)

    async def send(_env, notice):
        notices.append(notice.key)

    async def pause(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(position_events, "V40PositionEventChannel", Events)
    monkeypatch.setattr(portfolio, "V40PortfolioApplication", App)
    monkeypatch.setattr(portfolio, "production_permit_provider", lambda *_a, **_k: None)
    monkeypatch.setattr(discord, "send_v40_notice", send)
    result = await portfolio.run_application_monitor(
        worker_env(T100_V40_PORTFOLIO_APPLICATION_ENABLED="true"),
        max_cycles=3, pause=pause,
    )
    assert seen == [0, 1, 2]
    assert len(sleeps) == 2 and 5 <= sleeps[0] <= 6 and 10 <= sleeps[1] <= 11
    assert notices == ([] if recover else ["v40-app-halt"])
    assert reconciled == ([1000] if recover else [])
    assert result == (0 if recover else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("final_bound", [True, False])
async def test_idle_final_uid_bookend_retries_without_weakening_pin(final_bound):
    from unittest.mock import call
    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"success": True,
                                          "data": 1 if request.url.path == MODE else []})
    client = await make_client(handler)
    app = minimal_app(client, [])
    app._bound = AsyncMock(side_effect=[True, final_bound])
    app._risk_trim_plan = AsyncMock(return_value=[])
    app._execute_risk_trims = AsyncMock(return_value=None)
    async def idle(report, **_kwargs):
        report.status = "V40_APP_WAIT_GENUINE_STAGE2"
    app._entry = AsyncMock(side_effect=idle)
    try:
        report = await app.run_cycle()
        assert app._bound.await_args_list == [
            call(retry_transient=True), call(retry_transient=True),
        ]
        assert report.status == ("V40_APP_WAIT_GENUINE_STAGE2" if final_bound
                                 else "V40_APP_ACCOUNT_UID_BINDING_DRIFT")
        assert report.account_identity_verified is final_bound
        assert report.order_post_may_have_occurred is False
        assert report.live_authorization is False
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_potential_order_post_keeps_strict_final_uid_bookend():
    from unittest.mock import call
    def handler(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"success": True,
                                          "data": 1 if request.url.path == MODE else []})
    client = await make_client(handler)
    app = minimal_app(client, [])
    app._bound = AsyncMock(side_effect=[True, False])
    app._risk_trim_plan = AsyncMock(return_value=[])
    app._execute_risk_trims = AsyncMock(return_value=None)
    async def uncertain(report, **_kwargs):
        report.status = "V40_APP_WAIT_GENUINE_STAGE2"
        report.order_post_may_have_occurred = True
    app._entry = AsyncMock(side_effect=uncertain)
    try:
        report = await app.run_cycle()
        assert app._bound.await_args_list == [call(retry_transient=True), call()]
        assert report.status == "V40_APP_ACCOUNT_UID_BINDING_DRIFT"
        assert not report.account_identity_verified
    finally:
        await client.close()
