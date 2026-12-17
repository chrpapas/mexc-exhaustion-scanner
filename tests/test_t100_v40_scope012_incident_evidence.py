"""Scope-012 incident evidence collection and disposition regressions."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.t100_live_readonly_probe import ReadOnlyMexcProbe
from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
from app.t100_v40_scope012_incident_evidence import (
    assess_incident_disposition,
    collect_incident_evidence,
)

START = 1_797_000_000_000
END = START + 60_000
PAGE = 100


def _page(
    rows, *, page=1, size=PAGE, metadata=True,
    total_count=None, total_page=None, current_page=None,
):
    if not metadata:
        return list(rows[(page - 1) * size: page * size])
    total = len(rows) if total_count is None else total_count
    start = (page - 1) * size
    return {
        "pageSize": size,
        "currentPage": page if current_page is None else current_page,
        "totalPage": (
            (total + size - 1) // size if total_page is None else total_page
        ),
        "totalCount": total,
        "resultList": list(rows[start:start + size]),
    }


def _resolve(value, page, size):
    return value(page, size) if callable(value) else value


class FakeProbe:
    def __init__(
        self, *,
        orders=None, orders_bare=False, orders_pages=None, orders_fail=False,
        positions=None, positions_bare=False, positions_pages=None,
        positions_fail=False,
        stops=None, stops_metadata=True, stops_pages=None, stops_fail=False,
        open_positions=None, open_stops=None, deals=None,
        counts=None, mode=1, leverage=None, assets=None,
    ):
        self.orders = list(orders or [])
        self.orders_bare = orders_bare
        self.orders_pages = orders_pages
        self.orders_fail = orders_fail
        self.positions = list(positions or [])
        self.positions_bare = positions_bare
        self.positions_pages = positions_pages
        self.positions_fail = positions_fail
        self.stops = list(stops or [])
        self.stops_metadata = stops_metadata
        self.stops_pages = stops_pages
        self.stops_fail = stops_fail
        self.open_positions = list(open_positions or [])
        self.open_stops = list(open_stops or [])
        self.deals = deals or {}
        self.counts = counts or {
            "sumCount": 0, "limitOrderCount": 0, "stopOrderCount": 0,
            "planOrderCount": 0, "trackOrderCount": 0,
        }
        self.mode = mode
        self.leverage = leverage
        self.assets = assets or [
            {"currency": "USDT", "equity": 1000, "availableBalance": 900},
        ]
        self.calls = []

    async def raw_history_orders_page(self, *, page, size):
        self.calls.append(("orders", page, size))
        if self.orders_fail:
            raise RuntimeError("secret host and body")
        if self.orders_pages is not None:
            return _resolve(self.orders_pages[page], page, size)
        return _page(
            self.orders, page=page, size=size,
            metadata=not self.orders_bare,
        )

    async def raw_open_positions(self):
        self.calls.append(("open_positions",))
        return self.open_positions

    async def raw_open_stops(self):
        self.calls.append(("open_stops",))
        return self.open_stops

    async def raw_history_positions_page(self, symbol, *, page, size):
        self.calls.append(("positions", symbol, page, size))
        if self.positions_fail:
            raise RuntimeError("secret host and body")
        if self.positions_pages is not None:
            return _resolve(self.positions_pages[(symbol, page)], page, size)
        rows = [row for row in self.positions if row.get("symbol") == symbol]
        return _page(
            rows, page=page, size=size, metadata=not self.positions_bare,
        )

    async def raw_stop_page(self, page, size, *, is_finished):
        self.calls.append(("stops", page, size, is_finished))
        if self.stops_fail:
            raise RuntimeError("secret host and body")
        if self.stops_pages is not None:
            return _resolve(self.stops_pages[page], page, size)
        return _page(
            self.stops, page=page, size=size, metadata=self.stops_metadata,
        )

    async def raw_open_order_counts(self):
        self.calls.append(("counts",))
        return self.counts

    async def raw_position_mode(self):
        self.calls.append(("mode",))
        return self.mode

    async def raw_account_assets(self):
        self.calls.append(("assets",))
        return self.assets

    async def raw_position_leverage(self, symbol):
        self.calls.append(("leverage", symbol))
        if self.leverage is not None:
            return self.leverage
        return [{"positionType": 2, "openType": 2, "leverage": 3}]

    async def raw_order_deal_details(self, order_id):
        self.calls.append(("deals", order_id))
        return self.deals.get(order_id, [])


async def binding(**_kwargs):
    return SimpleNamespace(account_uid_bound=True)


def order(
    *, order_id="9001", symbol="ALPHA_USDT", side=2, state=3,
    position_id="1000", deal_vol=5, vol="5", deal_avg_price=None,
    create=START + 100, update=START + 200, external_oid="v40e41c1",
):
    price = (
        str(deal_avg_price) if deal_avg_price is not None
        else ("100" if deal_vol else "0")
    )
    return {
        "orderId": order_id, "symbol": symbol, "side": side, "state": state,
        "externalOid": external_oid, "positionId": position_id,
        "vol": str(vol), "dealVol": str(deal_vol), "dealAvgPrice": price,
        "createTime": create, "updateTime": update,
    }


def position(
    *, position_id="1000", symbol="ALPHA_USDT", hold_vol=0, close_vol=5,
    create=START - 10_000, update=START + 300,
):
    return {
        "positionId": position_id, "symbol": symbol, "positionType": 2,
        "openType": 2, "state": 3, "holdVol": str(hold_vol),
        "closeVol": str(close_vol), "holdAvgPrice": "100",
        "closeAvgPrice": "101", "holdFee": "0.01", "realised": "1",
        "totalFee": "0.01", "leverage": 3,
        "createTime": create, "updateTime": update,
    }


def stop(
    *, stop_id="7001", position_id="1000", symbol="ALPHA_USDT",
    state=2, is_finished=1, trigger_side=0, order_id="0",
    place_order_id="0", create=START + 250, update=START + 350,
):
    return {
        "id": stop_id, "positionId": position_id, "symbol": symbol,
        "state": state, "isFinished": is_finished,
        "positionType": 2, "orderId": order_id,
        "placeOrderId": place_order_id, "triggerSide": trigger_side,
        "errorCode": 0, "stopLossType": 0, "stopLossReverse": 2,
        "lossTrend": 1, "stopLossPrice": "100", "vol": "5",
        "realityVol": "5", "volType": 2, "profitLossVolType": "SAME",
        "createTime": create, "updateTime": update,
    }


def deal(
    *, deal_id="501", order_id="9001", vol="5", price="100",
    ts=START + 250,
):
    return {
        "id": deal_id, "orderId": order_id, "vol": vol, "price": price,
        "fee": "0.01", "timestamp": ts, "category": 1,
    }


async def _collect(
    probe, *, binding_reader=binding, start=START, end=END,
):
    return await collect_incident_evidence(
        probe, scope=RECOVERY_SCOPE_012,
        window_start_ms=start, window_end_ms=end,
        pinned_uid_sha256="0" * 64, key="k" * 12, secret="s" * 16,
        binding_reader=binding_reader,
    )


@pytest.mark.asyncio
async def test_scope_012_is_mandatory():
    with pytest.raises(ValueError, match="INCIDENT_WINDOW_OR_SCOPE_INVALID"):
        await collect_incident_evidence(
            FakeProbe(), scope="REPLACEMENT_SCOPE_NOT_ALLOWED",
            window_start_ms=START, window_end_ms=END,
            pinned_uid_sha256="0" * 64, key="k" * 12, secret="s" * 16,
            binding_reader=binding,
        )


@pytest.mark.asyncio
async def test_complete_history_and_flat_account_reconciles_without_post():
    probe = FakeProbe()
    bundle = await _collect(probe)
    report = assess_incident_disposition(bundle)
    assert report.status == "RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING"
    assert report.verified_recovery is True
    assert report.order_post_may_have_occurred is False
    assert report.order_outcome == "NO_ORDER_OBSERVED"
    assert report.unresolved == () and report.unexpected_activity == ()
    assert report.flat_account_observed is True
    assert report.identity_verified is True
    assert report.live_authorization is False and report.mexc_orders_sent == 0
    assert len(report.evidence_sha256) == 64
    assert all(
        call[0] in {
            "orders", "open_positions", "open_stops", "positions", "stops",
            "counts", "mode", "assets", "leverage", "deals",
        }
        for call in probe.calls
    )


@pytest.mark.asyncio
async def test_bare_array_observed_order_is_positive_but_not_complete():
    probe = FakeProbe(
        orders=[order()], orders_bare=True,
        positions=[position()], deals={"9001": [deal()]},
    )
    bundle = await _collect(probe)
    report = assess_incident_disposition(bundle)
    assert bundle.order_history_complete is False
    assert bundle.position_history_complete is True
    assert bundle.stop_history_complete is True
    assert report.order_post_may_have_occurred is True
    assert report.order_outcome == "ORDER_OBSERVED_RECONCILED"
    assert report.status == "RECOVERY_EVIDENCE_INCOMPLETE"
    assert report.verified_recovery is False
    assert "ORDER_HISTORY_INCOMPLETE" in report.unresolved


@pytest.mark.asyncio
async def test_bare_empty_order_array_cannot_prove_absence():
    bundle = await _collect(FakeProbe(orders=[], orders_bare=True))
    report = assess_incident_disposition(bundle)
    assert bundle.order_history_complete is False
    assert report.order_post_may_have_occurred is None
    assert report.order_outcome == "ORDER_OUTCOME_UNKNOWN"
    assert report.status == "RECOVERY_EVIDENCE_INCOMPLETE"
    assert report.verified_recovery is False
    assert "ORDER_HISTORY_INCOMPLETE" in report.unresolved
    assert "ORDER_OUTCOME_UNKNOWN" in report.unresolved


@pytest.mark.asyncio
async def test_uid_mismatch_is_not_recovery():
    async def mismatched(**_kwargs):
        return SimpleNamespace(account_uid_bound=False)

    bundle = await _collect(FakeProbe(), binding_reader=mismatched)
    report = assess_incident_disposition(bundle)
    assert report.status == "IDENTITY_MISMATCH"
    assert report.verified_recovery is False
    assert "IDENTITY_MISMATCH" in report.unresolved


@pytest.mark.asyncio
async def test_open_position_is_unexpected_activity_not_flat_recovery():
    bundle = await _collect(FakeProbe(
        open_positions=[position(
            hold_vol=2, close_vol=0,
            create=START + 150, update=START + 300,
        )],
    ))
    report = assess_incident_disposition(bundle)
    assert report.status == "UNEXPECTED_EXCHANGE_ACTIVITY"
    assert report.verified_recovery is False
    assert report.flat_account_observed is False
    assert "OPEN_POSITIONS_PRESENT" in report.unexpected_activity


@pytest.mark.asyncio
async def test_unavailable_history_is_explicitly_unresolved():
    orders_bundle = await _collect(FakeProbe(orders_fail=True))
    assert "HISTORY_ORDERS_UNAVAILABLE" in orders_bundle.errors
    assert orders_bundle.order_history_complete is False
    assert assess_incident_disposition(
        orders_bundle,
    ).verified_recovery is False

    canceled = order(
        order_id="9002", side=4, state=4, position_id="0", deal_vol=0,
    )
    position_bundle = await _collect(FakeProbe(
        orders=[canceled], positions_fail=True, deals={"9002": []},
    ))
    assert "HISTORY_POSITIONS_UNAVAILABLE" in position_bundle.errors
    assert position_bundle.position_history_complete is False
    assert assess_incident_disposition(
        position_bundle,
    ).verified_recovery is False

    stop_bundle = await _collect(FakeProbe(stops_fail=True))
    assert "FINISHED_STOPS_UNAVAILABLE" in stop_bundle.errors
    assert stop_bundle.stop_history_complete is False
    assert assess_incident_disposition(
        stop_bundle,
    ).verified_recovery is False


@pytest.mark.asyncio
async def test_exact_order_and_deals_reconcile_but_mismatch_blocks():
    bundle = await _collect(FakeProbe(
        orders=[order(side=2, deal_vol=5)],
        positions=[position(close_vol=5)],
        deals={"9001": [deal()]},
    ))
    report = assess_incident_disposition(bundle)
    assert report.order_post_may_have_occurred is True
    assert report.order_outcome == "ORDER_OBSERVED_RECONCILED"
    assert report.verified_recovery is True

    bad_bundle = await _collect(FakeProbe(
        orders=[order(side=2, deal_vol=5)],
        positions=[position(close_vol=5)],
        deals={"9001": [deal(vol="4")]},
    ))
    bad_report = assess_incident_disposition(bad_bundle)
    assert bad_report.verified_recovery is False
    assert "ORDER_DEAL_VOLUME_MISMATCH" in bad_report.unresolved


@pytest.mark.asyncio
async def test_historical_position_activity_without_order_or_stop_is_unexpected():
    # A pre-window order supplies the symbol for the symbol-scoped history GET.
    probe = FakeProbe(
        orders=[order(
            order_id="8001", side=4, state=4, position_id="0",
            deal_vol=0, create=START - 5000, update=START - 4000,
        )],
        positions=[position(position_id="1000", close_vol=5)],
    )
    bundle = await _collect(probe)
    report = assess_incident_disposition(bundle)
    assert report.status == "UNEXPECTED_EXCHANGE_ACTIVITY"
    assert report.verified_recovery is False
    assert "HISTORICAL_POSITION_UNACCOUNTED" in report.unexpected_activity
    assert "POSITION_CLOSE_UNRECONCILED" in report.unexpected_activity


@pytest.mark.asyncio
async def test_finished_stop_for_unobserved_position_is_unexpected():
    probe = FakeProbe(
        stops=[stop(
            state=2, trigger_side=0, order_id="0", place_order_id="0",
        )],
    )
    bundle = await _collect(probe)
    report = assess_incident_disposition(bundle)
    assert report.status == "UNEXPECTED_EXCHANGE_ACTIVITY"
    assert report.verified_recovery is False
    assert "FINISHED_STOP_UNACCOUNTED" in report.unexpected_activity


@pytest.mark.asyncio
async def test_executed_stop_links_to_observed_order_and_blocks_unknown_order():
    good = FakeProbe(
        orders=[order(order_id="9002", side=2, deal_vol=5)],
        positions=[position(close_vol=5)],
        deals={"9002": [deal(deal_id="502", order_id="9002")]},
        stops=[stop(
            state=3, trigger_side=2, order_id="0", place_order_id="9002",
        )],
    )
    good_report = assess_incident_disposition(await _collect(good))
    assert good_report.verified_recovery is True

    bad = FakeProbe(
        orders=[order(order_id="9002", side=2, deal_vol=5)],
        positions=[position(close_vol=5)],
        deals={"9002": [deal(deal_id="502", order_id="9002")]},
        stops=[stop(
            state=3, trigger_side=2, order_id="0",
            place_order_id="9999",
        )],
    )
    bad_report = assess_incident_disposition(await _collect(bad))
    assert bad_report.verified_recovery is False
    assert "FINISHED_STOP_ORDER_UNRECONCILED" in bad_report.unexpected_activity


@pytest.mark.asyncio
async def test_order_position_missing_and_close_volume_mismatch_block():
    missing = await _collect(FakeProbe(
        orders=[order(side=2, deal_vol=5, position_id="1000")],
        positions=[], deals={"9001": [deal()]},
    ))
    missing_report = assess_incident_disposition(missing)
    assert missing_report.verified_recovery is False
    assert "ORDER_POSITION_MISSING" in missing_report.unresolved

    mismatch = await _collect(FakeProbe(
        orders=[order(side=2, deal_vol=5)],
        positions=[position(close_vol=3)],
        deals={"9001": [deal()]},
    ))
    mismatch_report = assess_incident_disposition(mismatch)
    assert mismatch_report.verified_recovery is False
    assert "POSITION_CLOSE_VOLUME_MISMATCH" in mismatch_report.unresolved


@pytest.mark.asyncio
async def test_entry_order_closed_without_closing_evidence_is_unexpected():
    bundle = await _collect(FakeProbe(
        orders=[order(side=3, deal_vol=5, position_id="1000")],
        positions=[position(close_vol=5)],
        deals={"9001": [deal()]},
    ))
    report = assess_incident_disposition(bundle)
    assert report.status == "UNEXPECTED_EXCHANGE_ACTIVITY"
    assert report.verified_recovery is False
    assert "POSITION_CLOSE_UNRECONCILED" in report.unexpected_activity


@pytest.mark.asyncio
async def test_pagination_metadata_and_row_counts_are_validated():
    unstable_rows = [
        order(
            order_id=str(9000 + index), side=4, state=4,
            position_id="0", deal_vol=0,
            create=START - 5000, update=START - 4000,
        )
        for index in range(PAGE + 2)
    ]
    unstable_bundle = await _collect(FakeProbe(orders_pages={
        1: _page(
            unstable_rows, page=1, size=PAGE,
            total_count=PAGE + 1, total_page=2,
        ),
        2: _page(
            unstable_rows, page=2, size=PAGE,
            total_count=PAGE + 2, total_page=2,
        ),
    }))
    assert "HISTORY_METADATA_UNSTABLE" in unstable_bundle.errors

    mismatch_bundle = await _collect(FakeProbe(orders_pages={
        1: _page(
            [order()], page=1, size=PAGE,
            total_count=5, total_page=1,
        ),
    }))
    assert "HISTORY_ROW_COUNT_MISMATCH" in mismatch_bundle.errors

    invalid_meta_bundle = await _collect(FakeProbe(orders_pages={
        1: _page(
            [order()], page=1, size=PAGE,
            total_count=2, total_page=5,
        ),
    }))
    assert "HISTORY_PAGINATION_METADATA_INVALID" in invalid_meta_bundle.errors


@pytest.mark.asyncio
async def test_duplicate_identities_and_invalid_timestamps_are_rejected():
    duplicate_orders = await _collect(FakeProbe(orders_pages={
        1: _page(
            [order(order_id="9001"), order(order_id="9001")],
            page=1, size=PAGE, total_count=2, total_page=1,
        ),
    }))
    assert "HISTORY_DUPLICATE_ORDER_ID" in duplicate_orders.errors

    duplicate_positions = await _collect(FakeProbe(
        orders=[
            order(
                order_id="8001", symbol="ALPHA_USDT", side=4, state=4,
                position_id="0", deal_vol=0,
                create=START - 5000, update=START - 4000,
            ),
            order(
                order_id="8002", symbol="BETA_USDT", side=4, state=4,
                position_id="0", deal_vol=0,
                create=START - 5000, update=START - 4000,
            ),
        ],
        positions=[
            position(position_id="1000", symbol="ALPHA_USDT"),
            position(position_id="1000", symbol="BETA_USDT"),
        ],
    ))
    assert "HISTORY_DUPLICATE_POSITION_ID" in duplicate_positions.errors

    duplicate_stops = await _collect(FakeProbe(
        stops=[stop(stop_id="7001"), stop(stop_id="7001")],
    ))
    assert "HISTORY_DUPLICATE_STOP_ID" in duplicate_stops.errors

    bad_order_time = await _collect(FakeProbe(
        orders=[order(create=0)],
    ))
    assert "TIMESTAMP_INVALID" in bad_order_time.errors

    bad_position_time = await _collect(FakeProbe(
        orders=[order(
            order_id="8001", side=4, state=4, position_id="0",
            deal_vol=0, create=START - 5000, update=START - 4000,
        )],
        positions=[position(update="bad")],
    ))
    assert "TIMESTAMP_INVALID" in bad_position_time.errors

    bad_stop_time = await _collect(FakeProbe(
        stops=[stop(create="bad")],
    ))
    assert "TIMESTAMP_INVALID" in bad_stop_time.errors

    non_monotonic_order = await _collect(FakeProbe(
        orders=[order(create=START + 500, update=START + 100)],
    ))
    assert "TIMESTAMP_INVALID" in non_monotonic_order.errors

    non_monotonic_position = await _collect(FakeProbe(
        orders=[order(
            order_id="8001", side=4, state=4, position_id="0",
            deal_vol=0, create=START - 5000, update=START - 4000,
        )],
        positions=[position(create=START + 500, update=START + 100)],
    ))
    assert "TIMESTAMP_INVALID" in non_monotonic_position.errors

    non_monotonic_stop = await _collect(FakeProbe(
        stops=[stop(create=START + 500, update=START + 100)],
    ))
    assert "TIMESTAMP_INVALID" in non_monotonic_stop.errors

    non_ascii_identity = await _collect(FakeProbe(
        orders=[order(order_id="９００１")],
    ))
    assert "ORDER_IDENTITY_INVALID" in non_ascii_identity.errors


@pytest.mark.asyncio
async def test_historical_position_updated_in_window_must_be_accounted():
    bundle = await _collect(FakeProbe(
        orders=[order(
            order_id="8001", side=4, state=4, position_id="0",
            deal_vol=0, create=START - 5000, update=START - 4000,
        )],
        positions=[position(
            position_id="1000", hold_vol=2, close_vol=0,
            create=START - 10_000, update=START + 300,
        )],
    ))
    report = assess_incident_disposition(bundle)
    assert report.status == "RECOVERY_EVIDENCE_INCOMPLETE"
    assert report.verified_recovery is False
    assert "HISTORICAL_POSITION_STILL_OPEN" in report.unresolved


@pytest.mark.asyncio
async def test_executed_stop_requires_in_window_execution_order():
    bundle = await _collect(FakeProbe(
        orders=[order(
            order_id="9002", side=2, deal_vol=5,
            create=START - 5000, update=START - 4000,
        )],
        positions=[position(close_vol=5)],
        stops=[stop(
            state=3, trigger_side=2, order_id="0", place_order_id="9002",
        )],
    ))
    report = assess_incident_disposition(bundle)
    assert report.status == "RECOVERY_EVIDENCE_INCOMPLETE"
    assert report.verified_recovery is False
    assert "STOP_EXECUTION_ORDER_NOT_IN_WINDOW" in report.unresolved


@pytest.mark.asyncio
async def test_position_close_volume_reconciles_across_closing_orders():
    bundle = await _collect(FakeProbe(
        orders=[order(side=2, deal_vol=3, vol=3)],
        positions=[position(close_vol=5)],
        deals={"9001": [deal(vol="3")]},
    ))
    report = assess_incident_disposition(bundle)
    assert report.status == "UNEXPECTED_EXCHANGE_ACTIVITY"
    assert report.verified_recovery is False
    assert "POSITION_CLOSE_VOLUME_INCOMPLETE" in report.unexpected_activity


class FakePrivateGet:
    """Fake signed-GET client returning the data contracts probe methods expect."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def _private_get(self, path, params=None):
        normalized = tuple(sorted((params or {}).items()))
        self.calls.append((path, normalized))
        if (path, normalized) not in self.responses:
            raise AssertionError(f"unexpected GET {path} {normalized}")
        value = self.responses[(path, normalized)]
        return value() if callable(value) else value


def _actual_responses(
    *, orders_page, stops_pages=None, positions_pages=None,
    deals=None,
):
    responses = {
        (
            "/api/v1/private/order/list/history_orders",
            (("page_num", 1), ("page_size", PAGE)),
        ): orders_page,
        ("/api/v1/private/position/open_positions", ()): [],
        ("/api/v1/private/stoporder/open_orders", ()): [],
        (
            "/api/v1/private/order/open_order_total_count", (),
        ): {
            "sumCount": 0, "limitOrderCount": 0, "stopOrderCount": 0,
            "planOrderCount": 0, "trackOrderCount": 0,
        },
        ("/api/v1/private/position/position_mode", ()): 1,
        ("/api/v1/private/account/assets", ()): [
            {"currency": "USDT", "equity": 1000, "availableBalance": 900},
        ],
    }
    if stops_pages is not None:
        for page, payload in stops_pages.items():
            responses[(
                "/api/v1/private/stoporder/list/orders",
                (
                    ("is_finished", 1),
                    ("page_num", page),
                    ("page_size", PAGE),
                ),
            )] = payload
    else:
        responses[(
            "/api/v1/private/stoporder/list/orders",
            (("is_finished", 1), ("page_num", 1), ("page_size", PAGE)),
        )] = []
    if positions_pages is not None:
        for (symbol, page), payload in positions_pages.items():
            responses[(
                "/api/v1/private/position/list/history_positions",
                (
                    ("page_num", page),
                    ("page_size", PAGE),
                    ("symbol", symbol),
                ),
            )] = payload
    for symbol in ({"ALPHA_USDT", "BETA_USDT"} if positions_pages else set()):
        responses[(
            "/api/v1/private/position/leverage",
            (("symbol", symbol),),
        )] = [{"positionType": 2, "openType": 2, "leverage": 3}]
    for order_id, rows in (deals or {}).items():
        responses[(
            f"/api/v1/private/order/deal_details/{order_id}", (),
        )] = rows
    responses[(
        "/api/v1/private/position/leverage",
        (("symbol", "ALPHA_USDT"),),
    )] = [{"positionType": 2, "openType": 2, "leverage": 3}]
    return responses


@pytest.mark.asyncio
async def test_actual_probe_bare_history_arrays_are_positive_not_complete():
    responses = _actual_responses(
        orders_page=_page([order()], page=1, size=PAGE),
        positions_pages={
            ("ALPHA_USDT", 1): [position()],
        },
        stops_pages={1: []},
        deals={"9001": [deal()]},
    )
    client = FakePrivateGet(responses)
    bundle = await _collect(ReadOnlyMexcProbe(client))
    report = assess_incident_disposition(bundle)

    assert bundle.order_history_complete is True
    assert bundle.position_history_complete is False
    assert bundle.stop_history_complete is False
    assert bundle.errors == ()
    assert report.status == "RECOVERY_EVIDENCE_INCOMPLETE"
    assert report.verified_recovery is False
    assert "POSITION_HISTORY_INCOMPLETE" in report.unresolved
    assert "STOP_HISTORY_INCOMPLETE" in report.unresolved
    assert report.order_post_may_have_occurred is True
    assert any(
        path == "/api/v1/private/order/list/history_orders"
        for path, _ in client.calls
    )
    assert any(
        path == "/api/v1/private/stoporder/list/orders"
        for path, _ in client.calls
    )


@pytest.mark.asyncio
async def test_actual_probe_bare_empty_order_array_cannot_prove_absence():
    responses = _actual_responses(orders_page=[])
    bundle = await _collect(ReadOnlyMexcProbe(FakePrivateGet(responses)))
    report = assess_incident_disposition(bundle)
    assert bundle.order_history_complete is False
    assert bundle.position_history_complete is True
    assert bundle.stop_history_complete is False
    assert report.order_post_may_have_occurred is None
    assert report.order_outcome == "ORDER_OUTCOME_UNKNOWN"
    assert report.status == "RECOVERY_EVIDENCE_INCOMPLETE"
    assert "ORDER_HISTORY_INCOMPLETE" in report.unresolved
    assert "ORDER_OUTCOME_UNKNOWN" in report.unresolved
    assert "STOP_HISTORY_INCOMPLETE" in report.unresolved


@pytest.mark.asyncio
async def test_actual_probe_stop_array_full_page_is_not_complete_and_paginates():
    stop_rows = [
        stop(
            stop_id=str(7000 + index),
            position_id=str(1000 + index),
            state=2, trigger_side=0,
        )
        for index in range(PAGE)
    ]
    responses = _actual_responses(
        orders_page=_page([], page=1, size=PAGE),
        positions_pages={
            ("ALPHA_USDT", 1): _page([], page=1, size=PAGE),
        },
        stops_pages={1: stop_rows, 2: []},
    )
    client = FakePrivateGet(responses)
    bundle = await _collect(ReadOnlyMexcProbe(client))
    assert len(bundle.finished_stops) == PAGE
    assert bundle.stop_history_complete is False
    assert any(
        path == "/api/v1/private/stoporder/list/orders"
        and dict(params).get("page_num") == 2
        for path, params in client.calls
    )
    assert assess_incident_disposition(bundle).verified_recovery is False


class FakeHttpResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http failure")

    def json(self):
        return self.payload


class FakeHttpxClient:
    base_url = "https://api.mexc.com"

    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []

    async def get(self, path, params=None, headers=None):
        normalized = tuple(sorted((params or [])))
        self.calls.append((path, normalized, dict(headers or {})))
        data = self.payloads[(path, normalized)]
        return FakeHttpResponse({"success": True, "code": 0, "data": data})


@pytest.mark.asyncio
async def test_cli_transport_allows_history_orders_get_only_with_no_post():
    from app.t100_v40_scope012_incident_evidence_cli import (
        HISTORY_ORDERS_PATH, V40Scope012IncidentGetOnly,
    )
    from app.t100_live_guardian_readonly_once import GuardianOnceHalted
    page = _page([order()], page=1, size=PAGE)
    client = FakeHttpxClient({
        (HISTORY_ORDERS_PATH, (("page_num", 1), ("page_size", PAGE))): page,
    })
    transport = V40Scope012IncidentGetOnly(
        client, api_key="k" * 12, api_secret="s" * 16,
    )
    probe = ReadOnlyMexcProbe(transport)
    assert await probe.raw_history_orders_page(page=1, size=PAGE) == page
    assert client.calls[0][0] == HISTORY_ORDERS_PATH
    assert "Signature" in client.calls[0][2]
    assert not hasattr(transport, "_private_post")
    assert V40Scope012IncidentGetOnly._allowed(HISTORY_ORDERS_PATH)
    assert not V40Scope012IncidentGetOnly._allowed("/api/v1/private/order")
    with pytest.raises(
        GuardianOnceHalted, match="INCIDENT_HISTORY_QUERY_NOT_ALLOWLISTED",
    ):
        await transport._private_get(HISTORY_ORDERS_PATH, {"page_num": 1})



@pytest.mark.asyncio
async def test_cli_transport_allows_only_symbol_scoped_leverage_get():
    from app.t100_v40_scope012_incident_evidence_cli import (
        LEVERAGE_PATH, V40Scope012IncidentGetOnly,
    )
    from app.t100_live_guardian_readonly_once import GuardianOnceHalted

    rows = [{"positionType": 2, "openType": 2, "leverage": 1}]
    client = FakeHttpxClient({
        (LEVERAGE_PATH, (("symbol", "ALPHA_USDT"),)): rows,
    })
    transport = V40Scope012IncidentGetOnly(
        client, api_key="k" * 12, api_secret="s" * 16,
    )
    probe = ReadOnlyMexcProbe(transport)
    assert await probe.raw_position_leverage("ALPHA_USDT") == rows
    assert client.calls[0][0] == LEVERAGE_PATH
    assert "Signature" in client.calls[0][2]
    assert not hasattr(transport, "_private_post")
    for params in (
        None, {}, {"symbol": "alpha_usdt"},
        {"symbol": "ALPHA_USDT", "leverage": 5},
        {"symbol": 1},
    ):
        with pytest.raises(
            GuardianOnceHalted, match="INCIDENT_LEVERAGE_QUERY_NOT_ALLOWLISTED",
        ):
            await transport._private_get(LEVERAGE_PATH, params)
    assert len(client.calls) == 1
    assert not transport._allowed("/api/v1/private/position/change_leverage")


ENV = {
    "T100_V40_SCOPE012_INCIDENT_EVIDENCE_READONLY": "true",
    "T100_V40_ACCOUNT_PROFILE": "DEDICATED_WEB_PILOT",
    "MEXC_API_KEY": "K" * 12,
    "MEXC_API_SECRET": "S" * 16,
    "T100_V40_ACCOUNT_UID_SHA256": "a" * 64,
}


@pytest.mark.asyncio
async def test_cli_config_requires_existing_account_configuration():
    from app.t100_v40_scope012_incident_evidence_cli import (
        STATUS_CONFIG_INVALID, run_diagnostic,
    )
    mutations = (
        {"T100_V40_SCOPE012_INCIDENT_EVIDENCE_READONLY": "false"},
        {"T100_V40_ACCOUNT_PROFILE": "OTHER"},
        {"MEXC_API_KEY": ""},
        {"MEXC_API_SECRET": ""},
        {"T100_V40_ACCOUNT_UID_SHA256": "bad"},
    )
    for mutation in mutations:
        env = dict(ENV)
        env.update(mutation)
        result = await run_diagnostic(env)
        assert result["status"] == STATUS_CONFIG_INVALID
        assert result["read_only"] is True
        assert result["entry_allowed"] is False
        assert result["live_authorization"] is False
        assert result["mexc_orders_sent"] == 0


@pytest.mark.asyncio
async def test_cli_redacts_output_and_never_authorizes():
    from app.t100_v40_scope012_incident_evidence_cli import (
        STATUS_RECONCILED, run_diagnostic,
    )
    sentinel_order = "987654321987654321"
    sentinel_position = "123456789123456789"
    sentinel_symbol = "SENTINEL99_USDT"
    sentinel_oid = "SENTINEL_EXTERNAL_OID"
    probe = FakeProbe(
        orders=[order(
            order_id=sentinel_order, symbol=sentinel_symbol,
            position_id=sentinel_position, external_oid=sentinel_oid,
        )],
        positions=[position(
            position_id=sentinel_position, symbol=sentinel_symbol,
        )],
        deals={sentinel_order: [deal(order_id=sentinel_order)]},
    )
    result = await run_diagnostic(
        ENV, windows=((START, END),), probe=probe,
        binding_reader=binding,
    )
    assert result["status"] == STATUS_RECONCILED
    assert result["mexc_orders_sent"] == 0
    assert result["entry_allowed"] is False
    assert result["live_authorization"] is False
    window = result["windows"][0]
    assert window["status"] == "RECOVERY_EVIDENCE_RECONCILED_NONAUTHORIZING"
    assert set(window) == {
        "window_start_ms", "window_end_ms", "status", "verified_recovery",
        "order_post_may_have_occurred", "order_outcome",
        "identity_verified", "flat_account_observed", "unresolved",
        "unexpected_activity", "evidence_sha256", "complete", "counts",
        "errors", "read_only", "entry_allowed", "live_authorization",
        "mexc_orders_sent",
    }
    rendered = __import__("json").dumps(result, sort_keys=True)
    assert "SENTINEL" not in rendered
    assert sentinel_order not in rendered
    assert sentinel_position not in rendered
    assert ENV["MEXC_API_KEY"] not in rendered
    assert ENV["MEXC_API_SECRET"] not in rendered


@pytest.mark.asyncio
async def test_cli_unresolved_window_is_nonzero_non_authorizing_status():
    from app.t100_v40_scope012_incident_evidence_cli import (
        STATUS_UNRESOLVED, run_diagnostic,
    )
    result = await run_diagnostic(
        ENV, windows=((START, END),),
        probe=FakeProbe(orders=[], orders_bare=True),
        binding_reader=binding,
    )
    assert result["status"] == STATUS_UNRESOLVED
    assert result["windows"][0]["status"] == (
        "RECOVERY_EVIDENCE_INCOMPLETE"
    )
    assert result["windows"][0]["order_post_may_have_occurred"] is None
    assert result["mexc_orders_sent"] == 0
