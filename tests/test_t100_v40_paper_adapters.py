"""Tests for the concrete read-only PostgreSQL adapters (fake asyncpg pool)."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from app.t100_200_strategy import STRATEGY_ID
from app.t100_v40_paper_adapters import (
    PostgresPaperCandleSource,
    PostgresPaperFundingSource,
    PostgresPaperSignalSource,
)

BAR = 1800
T = 49 * BAR


class FakePool:
    """Minimal asyncpg-pool stand-in keyed by SQL substrings."""

    def __init__(self, rows, val=None):
        self.rows = rows
        self.val = val
        self.queries = []

    async def fetch(self, sql, *args):
        self.queries.append(("fetch", sql, args))
        if "t100_p2_signals" in sql:
            return self.rows.get("signals", [])
        if "funding_rates" in sql:
            return self.rows.get("funding", [])
        if "ORDER BY open_time DESC" in sql:
            return self.rows.get("prior_bars", [])
        return []

    async def fetchrow(self, sql, *args):
        self.queries.append(("fetchrow", sql, args))
        return self.rows.get("candle")

    async def fetchval(self, sql, *args):
        self.queries.append(("fetchval", sql, args))
        return self.val


def _dt(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc)


@pytest.mark.asyncio
async def test_signal_source_adapter_builds_paper_signals():
    rows = {
        "signals": [{
            "id": 606, "symbol": "PIPPIN_USDT", "p2_at": _dt(T),
            "feature_at": _dt(T - BAR), "entry_price": 100.0,
            "stage1_atr7_pct": 6.0,
        }],
        "prior_bars": [
            {"open_time": _dt(T - (49 - i) * BAR), "high": 100.0,
             "close": 100.0, "amount": 200000.0}
            for i in range(49)
        ],
    }
    pool = FakePool(rows)
    source = PostgresPaperSignalSource(pool, contract_specs={
        "PIPPIN_USDT": {"contractSize": 0.01, "volUnit": 1, "minVol": 1, "maxVol": 10000},
    })
    signals = await source.pending_signals(after_ts=T - BAR, up_to_ts=T)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.symbol == "PIPPIN_USDT"
    assert sig.signal_id == 606
    assert sig.entry_ts == T
    assert sig.entry_price == 100.0
    assert sig.stage1_atr7_pct == 6.0
    assert len(sig.prior_bars) == 49
    assert sig.contract_size == "0.01"
    assert sig.max_volume == "10000"
    # The signal query filters by strategy id and the p2_at window (as datetimes).
    assert pool.queries[0][0] == "fetch"
    assert pool.queries[0][2] == (STRATEGY_ID, _dt(T - BAR), _dt(T))


@pytest.mark.asyncio
async def test_candle_source_adapter_returns_prior_turnover():
    rows = {
        "candle": {"open": 100.0, "high": 176.0, "low": 99.0, "close": 99.0},
    }
    pool = FakePool(rows, val=20000.0)  # prior bar amount
    source = PostgresPaperCandleSource(pool)
    candles = await source.completed_candles(symbols={"PIPPIN_USDT"}, open_ts=T + BAR)
    assert set(candles) == {"PIPPIN_USDT"}
    o, h, l, c, turnover = candles["PIPPIN_USDT"]
    assert (o, h, l, c) == (D("100"), D("176"), D("99"), D("99"))
    assert turnover == D("20000")  # prior-bar amount feeds the shared quota


@pytest.mark.asyncio
async def test_funding_source_adapter_returns_settlement_events():
    rows = {
        "funding": [
            {"symbol": "PIPPIN_USDT", "settle_time": _dt(T + BAR),
             "funding_rate": 0.001},
            {"symbol": "PIPPIN_USDT", "settle_time": _dt(T + BAR + 30),
             "funding_rate": 0.002},
        ],
    }
    pool = FakePool(rows)
    source = PostgresPaperFundingSource(pool)
    events = await source.funding(open_ts=T + BAR)
    assert events == [
        ("PIPPIN_USDT", T + BAR, D("0.001")),
        ("PIPPIN_USDT", T + BAR + 30, D("0.002")),
    ]
