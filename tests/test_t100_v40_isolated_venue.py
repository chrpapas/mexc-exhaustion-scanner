"""Conformance of the isolated MEXC venue against the application's REAL clients.

The application code under test (MexcTradeClient signing and envelopes,
ReadOnlyMexcProbe validation, the Spot V3 key-permission reader) is not
modified or mocked; only the network endpoint is the in-memory venue.
"""
from __future__ import annotations

from decimal import Decimal as D

import httpx
import pytest

from app.mexc_trade import MexcTradeClient, MexcTradeError
from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from tests.v40_isolated_venue import Contract, IsolatedMexcVenue

KEY, SECRET = "mx0isolatedkey01", "isolated-secret-0123456789"
SYMBOL = "ALPHA_USDT"


def _venue(**kwargs):
    venue = IsolatedMexcVenue(api_key=KEY, api_secret=SECRET, **kwargs)
    venue.list_contract(
        Contract(SYMBOL, contract_size=D("1"), max_vol=D("5000"),
                 price_unit=D("0.01")),
        price="100", depth_vol="10000",
    )
    return venue


def _client(venue, secret=SECRET):
    client = MexcTradeClient("https://api.mexc.com", api_key=KEY, api_secret=secret)
    client.client = venue.client(timeout=httpx.Timeout(5.0))
    return client


def _open_body(oid, vol="10", stop="175"):
    # Field-for-field the body V40PortfolioOrderTransport sends.
    return {
        "symbol": SYMBOL, "price": "100", "vol": vol, "leverage": 3,
        "side": 3, "type": 5, "openType": 2, "positionMode": 1,
        "externalOid": oid, "stopLossPrice": stop, "lossTrend": 1,
    }


@pytest.mark.asyncio
async def test_signed_reads_through_real_probe_and_bad_signature_rejected():
    venue = _venue()
    probe = ReadOnlyMexcProbe(_client(venue))
    assert await probe.raw_position_mode() == 1
    [asset] = await probe.raw_account_assets()
    assert D(str(asset["equity"])) == D("10000")
    assert await probe.raw_open_positions() == []
    leverage = await probe.raw_position_leverage(SYMBOL)
    assert {row["positionType"] for row in leverage} == {1, 2}
    assert set(await probe.raw_account_risk_limits(SYMBOL)) == {SYMBOL}
    counts = await probe.raw_open_order_counts()
    assert counts["sumCount"] == 0
    bad = ReadOnlyMexcProbe(_client(venue, secret="wrong-secret-0123456"))
    with pytest.raises(Exception):
        await bad.raw_open_positions()


@pytest.mark.asyncio
async def test_open_short_with_attached_stop_then_amend_and_trigger():
    venue = _venue()
    client = _client(venue)
    probe = ReadOnlyMexcProbe(client)
    ack = await client._private_post("/api/v1/private/order/create", _open_body("t100v40e1"))
    order = await probe.raw_order_by_external_oid(SYMBOL, "t100v40e1")
    assert order["orderId"] == ack["orderId"] and order["state"] == 3
    [position] = await probe.raw_open_positions(SYMBOL)
    assert D(str(position["holdVol"])) == D("10")
    [stop] = await probe.raw_open_stops(SYMBOL)
    assert stop["positionId"] == position["positionId"]
    assert D(str(stop["stopLossPrice"])) == D("175") and D(str(stop["vol"])) == 10
    deals = await probe.raw_order_deal_details(order["orderId"])
    assert sum(D(str(d["vol"])) for d in deals) == D("10")

    await client.modify_position_stop(stop_order_id=stop["id"], stop_price=120.5)
    [stop] = await probe.raw_open_stops(SYMBOL)
    assert D(str(stop["stopLossPrice"])) == D("120.5")

    venue.move_price(SYMBOL, "121")             # crosses the amended stop
    assert await probe.raw_open_positions(SYMBOL) == []
    assert await probe.raw_open_stops(SYMBOL) == []
    history = await probe.raw_history_positions_page(SYMBOL, page=1, size=20)
    [closed] = history["resultList"]
    assert closed["positionId"] == position["positionId"] and closed["state"] == 3
    assert D(str(closed["closeVol"])) == D("10")
    finished = await probe.raw_stop_page(1, 20, is_finished=1)
    assert finished[0]["state"] == 3 and D(str(finished[0]["realityVol"])) == 10


@pytest.mark.asyncio
async def test_thin_book_partial_fill_and_partial_stop_leave_exact_residuals():
    venue = _venue()
    client = _client(venue)
    probe = ReadOnlyMexcProbe(client)
    venue.thin_bids(SYMBOL, "6")
    await client._private_post("/api/v1/private/order/create", _open_body("t100v40e2"))
    order = await probe.raw_order_by_external_oid(SYMBOL, "t100v40e2")
    assert order["state"] == 4 and D(str(order["dealVol"])) == 6   # remainder cancelled
    [stop] = await probe.raw_open_stops(SYMBOL)
    assert D(str(stop["vol"])) == 6                                 # covers the fill only
    # Only 4 contracts offered just above the stop: the stop covers partially.
    venue.set_asks(SYMBOL, [("175.5", "4")])
    venue.move_price(SYMBOL, "175", rebook=False)
    [position] = await probe.raw_open_positions(SYMBOL)
    assert D(str(position["holdVol"])) == D("2")                    # 6 - 4 residual
    assert await probe.raw_open_stops(SYMBOL) == []


@pytest.mark.asyncio
async def test_funding_settlement_and_close_order():
    venue = _venue()
    client = _client(venue)
    probe = ReadOnlyMexcProbe(client)
    await client._private_post("/api/v1/private/order/create", _open_body("t100v40e3"))
    [position] = await probe.raw_open_positions(SYMBOL)
    venue.settle_funding(SYMBOL, "0.0001")
    page = await probe.raw_funding_page(str(position["positionId"]), page=1, size=20)
    [record] = page["resultList"]
    assert D(str(record["funding"])) == D("0.1")      # 10 x 1 x 100 x 0.0001
    order_id = await client.close_market_short(
        symbol=SYMBOL, contracts=10, open_type=2, reference_price=100,
        position_id=int(position["positionId"]), external_oid="t100v40x3",
    )
    order = await probe.raw_order_by_id(str(order_id))
    assert order["side"] == 2 and D(str(order["dealVol"])) == 10
    assert await probe.raw_open_positions(SYMBOL) == []


@pytest.mark.asyncio
async def test_spot_signed_key_info_and_uid():
    from app.t100_v40_canary_key_permissions import read_v40_key_permissions_signed_get

    venue = _venue(uid="73000042")
    public = venue.client()
    observed = await read_v40_key_permissions_signed_get(
        key=KEY, secret=SECRET, client=public,
    )
    assert observed.api_key_identity_verified is True
    assert observed.futures_order_write_scope_verified is True
    wrong = await read_v40_key_permissions_signed_get(
        key=KEY, secret="wrong-secret-0123456", client=public,
    )
    assert wrong.futures_order_write_scope_verified is not True


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout_after", "no_ack"])
async def test_ambiguous_post_outcomes_still_executed_and_reconcilable(mode):
    venue = _venue()
    client = _client(venue)
    probe = ReadOnlyMexcProbe(client)
    venue.inject("/order/create", mode)
    try:
        result = await client._private_post(
            "/api/v1/private/order/create", _open_body("t100v40e4"),
        )
    except httpx.ReadTimeout:
        result = "timeout"
    assert result in ("timeout", None)
    # The order executed despite the ambiguous outcome: exact-oid GET finds it.
    order = await probe.raw_order_by_external_oid(SYMBOL, "t100v40e4")
    assert D(str(order["dealVol"])) == 10


@pytest.mark.asyncio
async def test_timeout_before_execution_leaves_no_order_and_rejections():
    venue = _venue()
    client = _client(venue)
    probe = ReadOnlyMexcProbe(client)
    venue.inject("/order/create", "timeout_before")
    with pytest.raises(httpx.ReadTimeout):
        await client._private_post("/api/v1/private/order/create", _open_body("t100v40e5"))
    assert await probe.raw_order_by_external_oid(SYMBOL, "t100v40e5") is None
    with pytest.raises(MexcTradeError, match="duplicate|invalid|2015"):
        await client._private_post(
            "/api/v1/private/order/create", _open_body("t100v40e6", vol="10.5"),
        )
    assert venue.positions == {}


@pytest.mark.asyncio
async def test_unknown_hosts_never_leave_the_process():
    venue = _venue()
    async with httpx.AsyncClient(transport=venue.transport()) as other:
        response = await other.get("https://example.com/anything")
    assert response.status_code == 404
    assert venue.rejected == [("GET", "/anything")]
