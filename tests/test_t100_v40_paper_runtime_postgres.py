"""Real PostgreSQL integration of the continuous V40 paper runtime.

Verifies the concrete read-only adapters, durable signal identities with late
arrival, atomic checkpoint consistency under restart, and the executable
continuous CLI — all against an isolated PostgreSQL instance (never production,
never MEXC, never an order submission).

Gated by the same CI-only opt-in as the protected-commit integration
(``require_isolated_ci``); the paper schema lives in migrations 001 + 022 and is
exercised through the adapters that ``--continuous`` actually uses.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio

from app.t100_200_strategy import STRATEGY_ID
from app.t100_v40_paper_adapters import (
    PostgresPaperCandleSource,
    PostgresPaperFundingSource,
    PostgresPaperSignalSource,
)
from app.t100_v40_paper_runtime import JsonFileCheckpointStore, V40PaperRuntime
from tests.test_t100_live_v40_postgres_integration import require_isolated_ci

BAR = 1800
TEST_PASSWORD = "t100-ci-only-local-postgres"
DATABASE = "mexc_exhaustion"
ROOT = Path(__file__).resolve().parents[1]

PAPER_MIGRATIONS = ("001_init.sql", "022_t100_200_strategy.sql")

# A clean admission bar: 49 strictly-prior candles (high/close = 100, turnover
# 200000) feed ``causal_49_bar_features``; the admission candle then follows.
T = 49 * BAR


def _dt(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, tz=timezone.utc)


async def _seed_contract(db, symbol: str) -> None:
    await db.execute(
        """
        INSERT INTO public.contracts
            (symbol, base_coin, quote_coin, settle_coin, state,
             is_hidden, api_allowed, metadata, first_seen_at, last_seen_at)
        VALUES ($1, $2, 'USDT', 'USDT', 1, false, true, '{}', now(), now())
        ON CONFLICT (symbol) DO NOTHING
        """,
        symbol, symbol.replace("_USDT", ""),
    )


async def _seed_prior_candles(db, symbol: str, *, through: int) -> None:
    """49 strictly-prior Min30 candles (the causal admission history)."""
    for i in range(49):
        open_ts = through - (49 - i) * BAR
        await db.execute(
            """
            INSERT INTO public.candles
                (symbol, interval, open_time, open, high, low, close, volume, amount)
            VALUES ($1, 'Min30', $2, 100, 100, 100, 100, 200000, 200000)
            ON CONFLICT (symbol, interval, open_time) DO NOTHING
            """,
            symbol, _dt(open_ts),
        )


async def _seed_candle(db, symbol: str, open_ts: int, *, o, h, l, c, amount) -> None:
    await db.execute(
        """
        INSERT INTO public.candles
            (symbol, interval, open_time, open, high, low, close, volume, amount)
        VALUES ($1, 'Min30', $2, $3, $4, $5, $6, $7, $8)
        ON CONFLICT (symbol, interval, open_time) DO UPDATE SET
            open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,
            close=EXCLUDED.close, volume=EXCLUDED.volume, amount=EXCLUDED.amount
        """,
        symbol, _dt(open_ts), o, h, l, c, amount, amount,
    )


async def _seed_signal(
    db, symbol: str, signal_id: int, p2_at: int, *, entry_price: float, atr7: float,
) -> None:
    await db.execute(
        """
        INSERT INTO public.t100_p2_signals
            (strategy_id, symbol, p2_at, feature_at, entry_price,
             scanner_risk_tier, physical_episode_seq, stage_no,
             stage1_atr7_pct, eligible_stage2)
        VALUES ($1, $2, $3, $4, $5, 'standard', $6, 2, $7, true)
        ON CONFLICT (symbol, p2_at) DO NOTHING
        """,
        STRATEGY_ID, symbol, _dt(p2_at), _dt(p2_at - BAR),
        entry_price, signal_id, atr7,
    )


async def _seed_funding(db, symbol: str, settle_ts: int, rate: float) -> None:
    await db.execute(
        """
        INSERT INTO public.funding_rates (symbol, settle_time, funding_rate)
        VALUES ($1, $2, $3)
        ON CONFLICT (symbol, settle_time) DO NOTHING
        """,
        symbol, _dt(settle_ts), rate,
    )


async def _seed_full_scenario(db, symbol: str) -> None:
    """Admission + SL75 partial (T+BAR) + delayed cover (T+2*BAR)."""
    await _seed_contract(db, symbol)
    await _seed_prior_candles(db, symbol, through=T)
    # The admission bar's amount is the SL75 bar's prior-turnover: 5% of 20_000
    # (1000 USDT) is below the 1250 USDT position, forcing a partial cover.
    await _seed_candle(db, symbol, T, o=100, h=100, l=100, c=100, amount=20_000)
    await _seed_candle(db, symbol, T + BAR, o=100, h=176, l=99, c=99, amount=20_000)
    await _seed_candle(db, symbol, T + 2 * BAR, o=99, h=99, l=98, c=98, amount=10_000_000)
    await _seed_signal(db, symbol, 1, T, entry_price=100.0, atr7=6.0)
    await _seed_funding(db, symbol, T + BAR, 0.0001)


@pytest_asyncio.fixture
async def db_pool():
    require_isolated_ci()
    pool = await asyncpg.create_pool(
        host="127.0.0.1", port=5432, user="postgres", password=TEST_PASSWORD,
        database=DATABASE, min_size=1, max_size=4, timeout=5,
    )
    async with pool.acquire() as db:
        if await db.fetchval("SELECT current_database()") != DATABASE:
            raise RuntimeError("V40_PG_INCORRECT_DATABASE")
        for migration in PAPER_MIGRATIONS:
            await db.execute((ROOT / "migrations" / migration).read_text())
        await db.execute(
            """
            TRUNCATE TABLE public.t100_p2_signals, public.candles,
                public.funding_rates, public.contracts
            RESTART IDENTITY CASCADE
            """
        )
    yield pool
    await pool.close()


class _FakeClock:
    def __init__(self, safe_open_ts: int):
        self.safe_open_ts = safe_open_ts

    async def latest_safe_open_ts(self) -> int:
        return self.safe_open_ts


class _NullWait:
    async def __call__(self):
        return None


# ---------------------------------------------------------------------------
# Item 2: concrete adapters against real PostgreSQL tables
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_adapters_against_real_tables(db_pool):
    async with db_pool.acquire() as db:
        await _seed_full_scenario(db, "PIPPIN_USDT")

    signal_source = PostgresPaperSignalSource(db_pool, contract_specs={
        "PIPPIN_USDT": {"contractSize": 1, "volUnit": 1, "minVol": 1, "maxVol": 10000},
    })
    candle_source = PostgresPaperCandleSource(db_pool)
    funding_source = PostgresPaperFundingSource(db_pool)

    # 1. Signal source: one eligible Stage2 signal with 49 causal prior bars.
    signals = await signal_source.pending_signals(min_signal_id=0, up_to_ts=T)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.symbol == "PIPPIN_USDT"
    assert sig.signal_id == 1
    assert sig.entry_ts == T
    assert sig.entry_price == 100.0
    assert sig.stage1_atr7_pct == 6.0
    assert len(sig.prior_bars) == 49
    assert sig.prior_bars[0].open_ts == T - 49 * BAR
    assert sig.prior_bars[-1].open_ts == T - BAR
    assert sig.contract_size == "1"

    # 2. Candle source: the admission bar plus its prior-turnover (T - BAR).
    candles = await candle_source.completed_candles(symbols={"PIPPIN_USDT"}, open_ts=T)
    o, h, l, c, turnover = candles["PIPPIN_USDT"]
    assert (o, h, l, c) == (D("100"), D("100"), D("100"), D("100"))
    assert turnover == D("200000")  # prior-bar amount feeds the shared 5% quota

    # 3. Funding source: the T+BAR settlement inside the [T+BAR, T+2*BAR) window.
    events = await funding_source.funding(open_ts=T + BAR)
    assert events == [("PIPPIN_USDT", T + BAR, D("0.0001"))]
    assert await funding_source.funding(open_ts=T) == []


# ---------------------------------------------------------------------------
# Item 3: durable signal identities + late-arriving signals
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_durable_signal_identity_and_late_arrival(tmp_path, db_pool):
    async with db_pool.acquire() as db:
        await _seed_full_scenario(db, "AAA_USDT")

    signal_source = PostgresPaperSignalSource(db_pool, contract_specs={
        "AAA_USDT": {"contractSize": 1, "volUnit": 1, "minVol": 1, "maxVol": 10000},
    })
    candle_source = PostgresPaperCandleSource(db_pool)
    funding_source = PostgresPaperFundingSource(db_pool)

    checkpoint = tmp_path / "ck.json"
    store = JsonFileCheckpointStore(str(checkpoint))

    # First run: process bars T and T+BAR (admit + SL75 partial), then persist.
    rt1 = V40PaperRuntime(initial_equity=D(2000), store=store)
    report = await rt1.run_continuous(
        signal_source=signal_source, candle_source=candle_source,
        funding_source=funding_source, clock=_FakeClock(T + BAR),
        start_ts=T, wait=_NullWait(), max_bars=2,
    )
    assert report["open_positions"] == 1
    # Durable identity: the cursor is the high-water mark of processed signal ids.
    assert rt1._signal_cursor == 1

    # Restart from the persisted checkpoint: the signal is NOT re-admitted and
    # the partial exit survives.
    rt2 = V40PaperRuntime(initial_equity=D(2000), store=store)
    assert rt2.restore() is True
    assert rt2._signal_cursor == 1
    assert set(rt2._positions) == {"AAA_USDT"}
    assert rt2._positions["AAA_USDT"].pending_exit is True

    # Re-delivering the SAME signal id is a visible rejection, never a second fill.
    dup = await signal_source.pending_signals(min_signal_id=0, up_to_ts=T)
    assert [s.signal_id for s in dup] == [1]
    decision = rt2.admit(dup[0])
    assert decision.action == "REJECT"
    assert decision.reason == "duplicate_signal_id"
    assert rt2.open_slots() == 1

    # A genuinely new late-arriving signal (higher id) is delivered by the real
    # source and admitted, never silently discarded. The id-cursor query also
    # returns the already-processed id 1; the processed-id set deduplicates it.
    async with db_pool.acquire() as db:
        await _seed_contract(db, "BBB_USDT")
        await _seed_prior_candles(db, "BBB_USDT", through=T + 2 * BAR)
        await _seed_signal(db, "BBB_USDT", 2, T + 2 * BAR, entry_price=100.0, atr7=6.0)
    late = await signal_source.pending_signals(min_signal_id=0, up_to_ts=T + 2 * BAR)
    late_ids = [s.signal_id for s in late]
    assert 1 in late_ids and 2 in late_ids  # both delivered; id 1 is already processed
    new_signal = next(s for s in late if s.signal_id == 2)
    assert rt2.admit(new_signal).action == "ADMIT"
    assert rt2.open_slots() == 2


@pytest.mark.asyncio
async def test_out_of_order_commit_does_not_lose_signal(tmp_path, db_pool):
    """A lower id committing after a higher id must still be ingested.

    Signal 1 (AAA_USDT) is inserted first but held in an uncommitted transaction;
    signal 2 (BBB_USDT) is inserted second and commits immediately. The runtime
    ingests id 2 first (id 1 is still invisible), advances its cursor, then id 1
    commits. The persisted processed-id set (not a high-water mark) must admit
    id 1 instead of permanently skipping it.
    """
    symbol_a, symbol_b = "AAA_USDT", "BBB_USDT"
    async with db_pool.acquire() as db:
        for sym in (symbol_a, symbol_b):
            await _seed_contract(db, sym)
            await _seed_prior_candles(db, sym, through=T)
            await _seed_candle(db, sym, T, o=100, h=100, l=100, c=100, amount=20_000)
            await _seed_candle(db, sym, T + BAR, o=100, h=100, l=100, c=100, amount=20_000)

    # Signal 1 (AAA) inserted first (lowest id) but held uncommitted.
    conn_a = await db_pool.acquire()
    await conn_a.execute("BEGIN")
    await conn_a.execute(
        """
        INSERT INTO public.t100_p2_signals
            (strategy_id, symbol, p2_at, feature_at, entry_price,
             scanner_risk_tier, physical_episode_seq, stage_no,
             stage1_atr7_pct, eligible_stage2)
        VALUES ($1, $2, $3, $4, 100.0, 'standard', 1, 2, 6.0, true)
        """,
        STRATEGY_ID, symbol_a, _dt(T), _dt(T - BAR),
    )

    # Signal 2 (BBB) inserted second (higher id) and committed immediately.
    async with db_pool.acquire() as db:
        await _seed_signal(db, symbol_b, 2, T, entry_price=100.0, atr7=6.0)

    signal_source = PostgresPaperSignalSource(db_pool, contract_specs={
        symbol_a: {"contractSize": 1, "volUnit": 1, "minVol": 1, "maxVol": 10000},
        symbol_b: {"contractSize": 1, "volUnit": 1, "minVol": 1, "maxVol": 10000},
    })
    candle_source = PostgresPaperCandleSource(db_pool)
    funding_source = PostgresPaperFundingSource(db_pool)

    store = JsonFileCheckpointStore(str(tmp_path / "ck.json"))
    rt = V40PaperRuntime(initial_equity=D(2000), store=store)

    # First run: only id 2 is visible; id 1 is still uncommitted.
    await rt.run_continuous(
        signal_source=signal_source, candle_source=candle_source,
        funding_source=funding_source, clock=_FakeClock(T),
        start_ts=T, wait=_NullWait(), max_bars=1,
    )
    assert 2 in rt._processed_signal_ids
    assert 1 not in rt._processed_signal_ids

    # Commit id 1 after the cursor has already advanced past 2.
    await conn_a.execute("COMMIT")
    await db_pool.release(conn_a)

    # Second run: the late-committed id 1 is re-scanned by the lookback and
    # admitted via the persisted processed-id set — never lost.
    await rt.run_continuous(
        signal_source=signal_source, candle_source=candle_source,
        funding_source=funding_source, clock=_FakeClock(T + BAR),
        start_ts=T, wait=_NullWait(), max_bars=1,
    )
    assert 1 in rt._processed_signal_ids  # out-of-order commit did not lose id 1
    assert 2 in rt._processed_signal_ids
    assert set(rt._positions) == {symbol_a, symbol_b}


# ---------------------------------------------------------------------------
# Item 6: atomic checkpoint consistency between portfolio state and processed
# event identities under termination/restart
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_atomic_checkpoint_consistency_under_restart(tmp_path, db_pool):
    async with db_pool.acquire() as db:
        await _seed_full_scenario(db, "PIPPIN_USDT")

    signal_source = PostgresPaperSignalSource(db_pool, contract_specs={
        "PIPPIN_USDT": {"contractSize": 1, "volUnit": 1, "minVol": 1, "maxVol": 10000},
    })
    candle_source = PostgresPaperCandleSource(db_pool)
    funding_source = PostgresPaperFundingSource(db_pool)

    checkpoint = tmp_path / "ck.json"
    store = JsonFileCheckpointStore(str(checkpoint))

    # Capture simulated trade notices (paper entry/exit) through the runtime.
    notices = []
    rt1 = V40PaperRuntime(
        initial_equity=D(2000), store=store,
        notice_sender=lambda env, n: notices.append(n.key),
    )
    # Drive the full scenario (admit, SL75 partial, delayed cover) to a close.
    await rt1.run_continuous(
        signal_source=signal_source, candle_source=candle_source,
        funding_source=funding_source, clock=_FakeClock(T + 2 * BAR),
        start_ts=T, wait=_NullWait(), max_bars=3,
    )
    assert rt1.open_slots() == 0
    assert rt1._funding_events == 1
    assert rt1._processed_funding == {f"PIPPIN_USDT:{T + BAR}"}
    # A paper entry notice and (at least one) paper exit notice were emitted.
    assert any("entry" in key for key in notices)
    assert any("exit" in key for key in notices)

    # Simulate termination: load the on-disk checkpoint into a fresh runtime.
    rt2 = V40PaperRuntime(initial_equity=D(2000), store=store)
    assert rt2.restore() is True

    # Portfolio state and processed event identities are mutually consistent:
    # no open position, the signal cursor and the processed funding settlement
    # both survived the restart exactly.
    assert rt2.open_slots() == 0
    assert rt2._signal_cursor == 1
    assert rt2._processed_funding == {f"PIPPIN_USDT:{T + BAR}"}
    assert rt2._funding_events == 1
    assert rt2._last_bar_ts == T + 2 * BAR
    # Re-delivering the same settlement after restart is deduped (no re-count).
    rt2.process_bar(
        T + 3 * BAR, {}, [("PIPPIN_USDT", T + BAR, D("0.0001"))],
    )
    assert rt2._funding_events == 1


# ---------------------------------------------------------------------------
# Item 5: the executable continuous CLI against the isolated database
# ---------------------------------------------------------------------------
def test_continuous_cli_against_isolated_db(tmp_path):
    require_isolated_ci()

    # Align the seed to the live WallClock so the completed bars are consumable.
    latest_safe = ((int(time.time()) - 8) // BAR - 1) * BAR
    t = latest_safe - 3 * BAR

    async def _seed() -> None:
        pool = await asyncpg.create_pool(
            host="127.0.0.1", port=5432, user="postgres", password=TEST_PASSWORD,
            database=DATABASE, min_size=1, max_size=2, timeout=5,
        )
        try:
            async with pool.acquire() as db:
                for migration in PAPER_MIGRATIONS:
                    await db.execute((ROOT / "migrations" / migration).read_text())
                await db.execute(
                    "TRUNCATE TABLE public.t100_p2_signals, public.candles, "
                    "public.funding_rates, public.contracts RESTART IDENTITY CASCADE"
                )
                await _seed_contract(db, "PIPPIN_USDT")
                await _seed_prior_candles(db, "PIPPIN_USDT", through=t)
                # Admission-bar amount (20_000) is the SL75 bar's prior-turnover,
                # forcing a partial cover then a delayed cover.
                await _seed_candle(db, "PIPPIN_USDT", t, o=100, h=100, l=100, c=100,
                                   amount=20_000)
                await _seed_candle(db, "PIPPIN_USDT", t + BAR, o=100, h=176, l=99, c=99,
                                   amount=20_000)
                await _seed_candle(db, "PIPPIN_USDT", t + 2 * BAR, o=99, h=99, l=98, c=98,
                                   amount=10_000_000)
                await _seed_signal(db, "PIPPIN_USDT", 1, t, entry_price=100.0, atr7=6.0)
                await _seed_funding(db, "PIPPIN_USDT", t + BAR, 0.0001)
        finally:
            await pool.close()

    asyncio.run(_seed())

    checkpoint = tmp_path / "checkpoint.json"
    env = dict(os.environ)
    env["DATABASE_URL"] = (
        f"postgresql://postgres:{TEST_PASSWORD}@127.0.0.1:5432/{DATABASE}"
    )
    env.setdefault("PYTHONPATH", ".")

    cmd = [
        sys.executable, "-m", "app.t100_v40_paper_runtime", "--continuous",
        "--checkpoint", str(checkpoint), "--start-ts", str(t), "--max-bars", "3",
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=60, cwd=ROOT,
        env=env, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout.strip().splitlines()[-1])

    # Three completed candle cycles were processed to a full simulated close.
    assert report["last_bar_ts"] == t + 2 * BAR
    assert report["closed_trades"] == 1
    assert report["open_positions"] == 0
    assert report["funding_events"] == 1
    assert report["live_authorization"] is False
    assert report["exchange_posts"] == 0

    # The checkpoint was durably persisted with the closed trade and cursor.
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert saved["last_bar_ts"] == t + 2 * BAR
    assert saved["signal_cursor"] == 1
    assert saved["closed_trades"]

    # Restart: re-running the CLI resumes from the checkpoint without
    # re-admitting the signal (durable identity) and without new fills.
    proc2 = subprocess.run(
        cmd, capture_output=True, text=True, timeout=60, cwd=ROOT, env=env,
        check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    report2 = json.loads(proc2.stdout.strip().splitlines()[-1])
    assert report2["restored"] is True
    assert report2["closed_trades"] == 1
    assert report2["open_positions"] == 0
    assert report2["exchange_posts"] == 0
