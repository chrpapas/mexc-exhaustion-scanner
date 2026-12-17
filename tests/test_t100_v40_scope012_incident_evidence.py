"""Scope-012 incident evidence collection and disposition regressions."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.t100_v40_scope012_incident_evidence import (
    assess_incident_disposition,
    collect_incident_evidence,
)

START, END = 1_000_000, 2_000_000


class FakeProbe:
    def __init__(self, *, order_rows=None, bare_orders=False, open_positions=None,
                 open_stops=None, fail_orders=False, fail_history=False,
                 uid_bound=True, deals=None):
        self._client = SimpleNamespace(client=object())
        self.order_rows = order_rows or []
        self.bare_orders = bare_orders
        self.open_positions = open_positions or []
        self.open_stops = open_stops or []
        self.fail_orders = fail_orders
        self.fail_history = fail_history
        self.uid_bound = uid_bound
        self.deals = deals or {}
        self.gets = []

    async def raw_history_orders_page(self, *, page, size):
        self.gets.append(("orders", page, size))
        if self.fail_orders:
            raise RuntimeError("secret host")
        if self.bare_orders:
            return self.order_rows
        return {
            "pageSize": size, "currentPage": page,
            "totalPage": 1 if self.order_rows else 0,
            "totalCount": len(self.order_rows),
            "resultList": self.order_rows if page == 1 else [],
        }

    async def raw_open_positions(self):
        return self.open_positions

    async def raw_open_stops(self):
        return self.open_stops

    async def raw_history_positions_page(self, symbol, *, page, size):
        if self.fail_history:
            raise RuntimeError("secret host")
        return {
            "pageSize": size, "currentPage": page,
            "totalPage": 0, "totalCount": 0, "resultList": [],
        }

    async def raw_stop_page(self, page, size, *, is_finished):
        return {
            "pageSize": size, "currentPage": page,
            "totalPage": 0, "totalCount": 0, "resultList": [],
        }

    async def raw_open_order_counts(self):
        return {
            "sumCount": 0, "limitOrderCount": 0, "stopOrderCount": 0,
            "planOrderCount": 0, "trackOrderCount": 0,
        }

    async def raw_position_mode(self):
        return 1

    async def raw_account_assets(self):
        return [{"currency": "USDT", "equity": 1000, "availableBalance": 900}]

    async def raw_position_leverage(self, symbol):
        return [{"positionType": 2, "openType": 2, "leverage": 3}]

    async def raw_order_deal_details(self, order_id):
        return self.deals.get(order_id, [])


async def binding(**_kwargs):
    return SimpleNamespace(account_uid_bound=True)


def order(*, create=START + 100, update=START + 200, deal_vol=0):
    return {
        "orderId": "9001", "symbol": "ALPHA_USDT", "side": 3, "state": 3,
        "externalOid": "v40e41c1", "positionId": "1000", "vol": 10,
        "dealVol": deal_vol, "dealAvgPrice": "100" if deal_vol else "0",
        "createTime": create, "updateTime": update,
    }


def position(*, position_id="1000", hold_vol=0, close_vol=10):
    return {
        "positionId": position_id, "symbol": "ALPHA_USDT", "positionType": 2,
        "openType": 2, "state": 3, "holdVol": hold_vol, "closeVol": close_vol,
        "holdAvgPrice": "100", "closeAvgPrice": "101", "holdFee": "0.01",
        "realised": "1", "totalFee": "0.01", "leverage": 3,
        "updateTime": START + 300,
    }


async def collect(probe):
    return await collect_incident_evidence(
        probe, scope="unused", window_start_ms=START, window_end_ms=END,
        pinned_uid_sha256="0" * 64, key="k", secret="s",
        binding_reader=binding,
    )


@pytest.mark.asyncio
async def test_scope_012_is_mandatory():
    with pytest.raises(ValueError, match="INCIDENT_WINDOW_OR_SCOPE_INVALID"):
        await collect_incident_evidence(
            FakeProbe(), scope="REPLACEMENT_SCOPE_NOT_ALLOWED",
            window_start_ms=START, window_end_ms=END,
            pinned_uid_sha256="0" * 64, key="k", secret="s",
            binding_reader=binding,
        )


@pytest.mark.asyncio
async def test_complete_history_and_flat_account_reconciles_without_post():
    # Scope pin is validated by the collector, so use the real constant here.
    from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
    async def collect_scoped(probe):
        return await collect_incident_evidence(
            probe, scope=RECOVERY_SCOPE_012,
            window_start_ms=START, window_end_ms=END,
            pinned_uid_sha256="0" * 64, key="k", secret="s",
            binding_reader=binding,
        )
    bundle = await collect_scoped(FakeProbe())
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


@pytest.mark.asyncio
async def test_bare_array_cannot_prove_no_other_order_or_recovery():
    from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
    async def collect_scoped(probe):
        return await collect_incident_evidence(
            probe, scope=RECOVERY_SCOPE_012,
            window_start_ms=START, window_end_ms=END,
            pinned_uid_sha256="0" * 64, key="k", secret="s",
            binding_reader=binding,
        )
    bundle = await collect_scoped(FakeProbe(order_rows=[order()], bare_orders=True))
    report = assess_incident_disposition(bundle)
    assert report.status == "RECOVERY_EVIDENCE_INCOMPLETE"
    assert report.verified_recovery is False
    assert report.order_post_may_have_occurred is True
    assert "ORDER_HISTORY_INCOMPLETE" in report.unresolved
    assert "ORDER_OUTCOME_UNKNOWN" in report.unresolved


@pytest.mark.asyncio
async def test_uid_mismatch_is_not_recovery():
    from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
    async def collect_scoped(probe):
        return await collect_incident_evidence(
            probe, scope=RECOVERY_SCOPE_012,
            window_start_ms=START, window_end_ms=END,
            pinned_uid_sha256="0" * 64, key="k", secret="s",
            binding_reader=lambda **_kwargs: SimpleNamespace(account_uid_bound=False),
        )
    bundle = await collect_scoped(FakeProbe(uid_bound=False))
    report = assess_incident_disposition(bundle)
    assert report.verified_recovery is False
    assert "IDENTITY_MISMATCH" in report.unresolved


@pytest.mark.asyncio
async def test_open_position_is_unexpected_activity_not_flat_recovery():
    from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
    async def collect_scoped(probe):
        return await collect_incident_evidence(
            probe, scope=RECOVERY_SCOPE_012,
            window_start_ms=START, window_end_ms=END,
            pinned_uid_sha256="0" * 64, key="k", secret="s",
            binding_reader=binding,
        )
    bundle = await collect_scoped(FakeProbe(open_positions=[position(hold_vol=2, close_vol=0)]))
    report = assess_incident_disposition(bundle)
    assert report.status == "UNEXPECTED_EXCHANGE_ACTIVITY"
    assert report.verified_recovery is False
    assert "OPEN_POSITIONS_PRESENT" in report.unexpected_activity


@pytest.mark.asyncio
async def test_unavailable_history_is_explicitly_unresolved():
    from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
    async def collect_scoped(probe):
        return await collect_incident_evidence(
            probe, scope=RECOVERY_SCOPE_012,
            window_start_ms=START, window_end_ms=END,
            pinned_uid_sha256="0" * 64, key="k", secret="s",
            binding_reader=binding,
        )
    bundle = await collect_scoped(FakeProbe(fail_orders=True))
    report = assess_incident_disposition(bundle)
    assert report.status == "RECOVERY_EVIDENCE_INCOMPLETE"
    assert "HISTORY_ORDERS_UNAVAILABLE" in bundle.errors
    assert report.verified_recovery is False


@pytest.mark.asyncio
async def test_exact_order_and_deals_reconcile_but_mismatch_blocks():
    from app.t100_v40_guardian_recovery_012 import RECOVERY_SCOPE_012
    async def collect_scoped(probe):
        return await collect_incident_evidence(
            probe, scope=RECOVERY_SCOPE_012,
            window_start_ms=START, window_end_ms=END,
            pinned_uid_sha256="0" * 64, key="k", secret="s",
            binding_reader=binding,
        )
    deals = {"9001": [{"id": "d1", "vol": "5", "price": "100", "fee": "0.01", "timestamp": START + 250, "category": 1}]}
    bundle = await collect_scoped(FakeProbe(order_rows=[order(deal_vol=5)], deals=deals))
    report = assess_incident_disposition(bundle)
    assert report.order_post_may_have_occurred is True
    assert report.order_outcome == "ORDER_OBSERVED_RECONCILED"
    assert report.verified_recovery is True
    bad_deals = {"9001": [{"id": "d1", "vol": "4", "price": "100", "fee": "0.01", "timestamp": START + 250, "category": 1}]}
    bundle = await collect_scoped(FakeProbe(order_rows=[order(deal_vol=5)], deals=bad_deals))
    report = assess_incident_disposition(bundle)
    assert report.verified_recovery is False
    assert "ORDER_DEAL_VOLUME_MISMATCH" in report.unresolved
