from copy import deepcopy

import pytest

from app.t100_v40_portfolio_emergency_observation import compare_emergency_inventory


def fixture():
    positions = [
        {"positionId": str(i), "symbol": f"TEST{i}_USDT",
         "positionType": 2, "openType": 2, "state": 1, "holdVol": "4"}
        for i in range(1, 5)
    ]
    stops = [
        {"id": str(10 * i + j), "positionId": str(i),
         "symbol": f"TEST{i}_USDT", "state": 1,
         "vol": "2", "stopLossPrice": "175"}
        for i in range(2, 5) for j in (1, 2)
    ]
    return dict(
        target_position_id="1", ledger_position_ids=("1", "2", "3", "4"),
        before_positions=positions, before_stops=stops,
        after_positions=deepcopy(positions[1:]), after_stops=deepcopy(stops),
    )


def test_observe_target_absence_with_three_unchanged_peers():
    result = compare_emergency_inventory(**fixture())
    assert result.status == "TARGET_ABSENCE_AND_PEER_INVENTORY_OBSERVED"
    assert result.unchanged_peer_count == 3
    assert result.target_absent_observed is True
    assert result.close_verified is False
    assert result.slot_release_allowed is False
    assert result.live_authorization is False


@pytest.mark.parametrize("scenario", [
    "peer_missing", "peer_quantity_changed", "stop_missing",
    "stop_changed", "foreign_position", "foreign_stop", "target_still_open",
    "duplicate_position", "duplicate_stop", "ambiguous_ledger", "invalid_number",
    "underprotected_peer", "divergent_peer_stop",
])
def test_inconsistent_snapshots_do_not_report_success(scenario):
    data = fixture()
    if scenario == "peer_missing":
        data["after_positions"].pop()
    elif scenario == "peer_quantity_changed":
        data["after_positions"][0]["holdVol"] = "3"
    elif scenario == "stop_missing":
        data["after_stops"].pop()
    elif scenario == "stop_changed":
        data["after_stops"][0]["stopLossPrice"] = "176"
    elif scenario == "foreign_position":
        data["after_positions"][0]["positionId"] = "99"
    elif scenario == "foreign_stop":
        data["after_stops"][0]["positionId"] = "99"
    elif scenario == "target_still_open":
        data["after_positions"].append(deepcopy(data["before_positions"][0]))
    elif scenario == "duplicate_position":
        data["after_positions"].append(deepcopy(data["after_positions"][0]))
    elif scenario == "duplicate_stop":
        data["after_stops"].append(deepcopy(data["after_stops"][0]))
    elif scenario == "ambiguous_ledger":
        data["ledger_position_ids"] = ("1", "2", "3", "3")
    elif scenario == "invalid_number":
        data["after_positions"][0]["holdVol"] = "NaN"
    elif scenario == "underprotected_peer":
        data["before_stops"][0]["vol"] = "1"
        data["after_stops"][0]["vol"] = "1"
    elif scenario == "divergent_peer_stop":
        data["before_stops"][0]["stopLossPrice"] = "176"
        data["after_stops"][0]["stopLossPrice"] = "176"
    result = compare_emergency_inventory(**data)
    assert result.target_absent_observed is False
    assert result.close_verified is False
    assert result.slot_release_allowed is False
    assert result.live_authorization is False


@pytest.mark.asyncio
async def test_worker_review_observation_connects_existing_history_without_state_changes():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.t100_v40_portfolio_application import V40PortfolioApplication

    data = fixture()
    logicals = [
        {"position_id": str(i), "symbol": f"TEST{i}_USDT",
         "logical_id": f"v40l{i}", "state": "REVIEW" if i == 1 else "OPEN",
         "filled_contracts": "4"}
        for i in range(1, 5)
    ]
    app = object.__new__(V40PortfolioApplication)
    app._review_baseline = None
    app.accounting = SimpleNamespace(
        _closed_record=AsyncMock(return_value={
            "positionId": "1", "symbol": "TEST1_USDT", "state": 3,
            "closeVol": "4", "holdFee": "0", "positionType": 2,
            "holdVol": "0", "closeAvgPrice": "100", "realised": "0",
            "totalFee": "0", "updateTime": 123,
        }),
        collect_funding=AsyncMock(return_value=[]),
        finalize=AsyncMock(), sync_funding=AsyncMock(),
        observe_recorded_close_fills=AsyncMock(return_value={"verified": False}),
    )
    assert (await app._review_reconciliation(
        logicals, data["after_positions"], data["after_stops"],
    ))["status"] == "NO_MATCHING_PRIOR_OBSERVATION"
    assert (await app._review_reconciliation(
        logicals, data["before_positions"], data["before_stops"],
    ))["status"] == "BASELINE_OBSERVED_NONAUTHORIZING"
    result = await app._review_reconciliation(
        logicals, data["after_positions"], data["after_stops"],
    )
    assert result["unchanged_peer_count"] == 3
    assert result["closed_record_and_funding_observed"] is True
    assert result["close_verified"] is False
    assert result["slot_release_allowed"] is False
    assert result["live_authorization"] is False
    app.accounting.finalize.assert_not_awaited()
    app.accounting.sync_funding.assert_not_awaited()
    assert logicals[0]["state"] == "REVIEW"
    app.accounting._closed_record.return_value["closeVol"] = "3"
    result = await app._review_reconciliation(
        logicals, data["after_positions"], data["after_stops"],
    )
    assert result["closed_record_and_funding_observed"] is False
    assert not result["slot_release_allowed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("identity_ok", [True, False])
async def test_review_persists_only_after_account_bookend(identity_ok, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.t100_v40_portfolio_application import V40PortfolioApplication, V40AppCycleReport
    from app import t100_live_fill_ledger

    app = object.__new__(V40PortfolioApplication)
    app._review_baseline = None
    app.probe = SimpleNamespace(
        raw_open_positions=AsyncMock(return_value=[]),
        raw_open_stops=AsyncMock(return_value=[]),
        raw_open_order_counts=AsyncMock(return_value={"sumCount": 0}),
    )
    app._bound = AsyncMock(side_effect=[True, identity_ok])
    app._fence = AsyncMock()
    app.executor = SimpleNamespace(pool=object())
    evidence = object()

    async def observe(*args, verified_sets):
        verified_sets.append(evidence)
        return {"close_verified": False, "slot_release_allowed": False,
                "live_authorization": False}

    app._review_reconciliation = observe
    persist = AsyncMock(return_value="PERSISTED")
    monkeypatch.setattr(t100_live_fill_ledger, "PostgresVerifiedFillLedger",
                        lambda pool: SimpleNamespace(persist=persist))
    report = V40AppCycleReport("V40_APP_OPERATOR_REVIEW_REQUIRED")
    row = {"logical_id": "v40l1", "symbol": "TEST1_USDT", "state": "REVIEW",
           "position_id": "1", "native_stop_price": "175"}
    await app._observe_review_inventory([row], report)
    if identity_ok:
        persist.assert_awaited_once_with(evidence)
        app._fence.assert_awaited_once()
        assert report.review_inventory["reconciliation"]["recorded_fill_sets_persisted"] == 1
        assert report.review_inventory["reconciliation"]["slot_release_allowed"] is False
    else:
        persist.assert_not_awaited()
        app._fence.assert_not_awaited()
        assert report.review_inventory["status"] == "ACCOUNT_IDENTITY_DRIFT"
    assert row["state"] == "REVIEW"
    assert report.status == "V40_APP_OPERATOR_REVIEW_REQUIRED"
    assert report.live_authorization is False
