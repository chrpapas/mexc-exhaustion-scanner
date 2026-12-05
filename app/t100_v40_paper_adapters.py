"""Concrete read-only PostgreSQL adapters for the continuous V40 paper runtime.

These are the actual data-source implementations (not protocols): they issue
read-only queries against the scanner's ``candles``, ``t100_p2_signals`` and
``funding_rates`` tables through an injected asyncpg pool, and adapt the rows
into the runtime's inputs (``PaperSignal``, completed-bar tuples, funding
events). Each adapter is read-only and carries no trading authority.
"""
from __future__ import annotations

from decimal import Decimal as D
from typing import Any

from app.t100_200_strategy import STRATEGY_ID
from app.t100_v40_admission import PriorBar
from app.t100_v40_paper_runtime import PaperSignal

BAR = 1800

_SIGNALS_SQL = """
SELECT id, symbol, p2_at, feature_at, entry_price, stage1_atr7_pct
FROM public.t100_p2_signals
WHERE strategy_id = $1 AND eligible_stage2 = true
  AND p2_at > $2 AND p2_at <= $3
ORDER BY p2_at, id
"""

_PRIOR_BARS_SQL = """
SELECT open_time, high, close, amount
FROM public.candles
WHERE symbol = $1 AND interval = 'Min30' AND open_time < $2
ORDER BY open_time DESC
LIMIT 49
"""

_CANDLE_SQL = """
SELECT open, high, low, close FROM public.candles
WHERE symbol = $1 AND interval = 'Min30' AND open_time = $2
"""

_PRIOR_TURNOVER_SQL = """
SELECT amount FROM public.candles
WHERE symbol = $1 AND interval = 'Min30' AND open_time = $2
"""

_FUNDING_SQL = """
SELECT symbol, settle_time, funding_rate FROM public.funding_rates
WHERE settle_time >= $1 AND settle_time < $2
ORDER BY settle_time
"""


class PostgresPaperSignalSource:
    """Read-only Stage2 signal adapter (t100_p2_signals -> PaperSignal)."""

    def __init__(self, pool: Any, *, contract_specs: dict[str, dict] | None = None) -> None:
        self.pool = pool
        self.contract_specs = contract_specs or {}

    async def pending_signals(self, *, after_ts: int, up_to_ts: int) -> list[PaperSignal]:
        from datetime import datetime, timezone
        rows = await self.pool.fetch(
            _SIGNALS_SQL, STRATEGY_ID,
            datetime.fromtimestamp(after_ts, tz=timezone.utc),
            datetime.fromtimestamp(up_to_ts, tz=timezone.utc),
        )
        signals: list[PaperSignal] = []
        for row in rows:
            row = dict(row)
            symbol = row["symbol"]
            p2_at = int(row["p2_at"].timestamp())
            entry_price = float(row["entry_price"])
            atr7 = float(row["stage1_atr7_pct"])
            prior = await self.pool.fetch(_PRIOR_BARS_SQL, symbol, row["p2_at"])
            bars = tuple(
                PriorBar(
                    open_ts=int(r["open_time"].timestamp()),
                    high=float(r["high"]), close=float(r["close"]),
                    amount_usdt=float(r["amount"]),
                )
                for r in reversed(list(prior))
            )
            spec = self.contract_specs.get(symbol, {})
            signals.append(PaperSignal(
                symbol=symbol,
                signal_id=int(row["id"]),
                entry_ts=p2_at,
                entry_price=entry_price,
                stage1_atr7_pct=atr7,
                prior_bars=bars,
                contract_size=str(spec.get("contractSize", "1")),
                volume_step=str(spec.get("volUnit", "1")),
                min_volume=str(spec.get("minVol", "1")),
                max_volume=(
                    str(spec["maxVol"]) if spec.get("maxVol") not in (None, "", "null")
                    else None
                ),
            ))
        return signals


class PostgresPaperCandleSource:
    """Read-only completed-Min30 candle adapter.

    Returns, per symbol, ``(open, high, low, close, prior_turnover)`` where the
    5th element is the strictly-prior completed bar's amount that funds the
    shared 5% turnover quota.
    """

    def __init__(self, pool: Any) -> None:
        self.pool = pool

    async def completed_candles(
        self, *, symbols: set[str], open_ts: int,
    ) -> dict[str, tuple[D, D, D, D, D]]:
        from datetime import datetime, timezone
        out: dict[str, tuple[D, D, D, D, D]] = {}
        bar_ts = datetime.fromtimestamp(open_ts, tz=timezone.utc)
        prev_ts = datetime.fromtimestamp(open_ts - BAR, tz=timezone.utc)
        for symbol in sorted(symbols):
            candle = await self.pool.fetchrow(_CANDLE_SQL, symbol, bar_ts)
            if candle is None:
                continue
            prior = await self.pool.fetchval(_PRIOR_TURNOVER_SQL, symbol, prev_ts)
            out[symbol] = (
                D(str(candle["open"])), D(str(candle["high"])),
                D(str(candle["low"])), D(str(candle["close"])),
                D(str(prior if prior is not None else 0)),
            )
        return out


class PostgresPaperFundingSource:
    """Read-only funding-settlement adapter (funding_rates -> (symbol, settle_ts, rate))."""

    def __init__(self, pool: Any) -> None:
        self.pool = pool

    async def funding(self, *, open_ts: int) -> list[tuple[str, int, D]]:
        from datetime import datetime, timezone
        start = datetime.fromtimestamp(open_ts, tz=timezone.utc)
        end = datetime.fromtimestamp(open_ts + BAR, tz=timezone.utc)
        rows = await self.pool.fetch(_FUNDING_SQL, start, end)
        return [
            (str(r["symbol"]), int(r["settle_time"].timestamp()), D(str(r["funding_rate"])))
            for r in rows
        ]
