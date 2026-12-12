"""Numerical regression tests for the frozen-accounting corrections.

Verifies (1) the shared 5%-per-symbol-bar turnover quota across entries/exits/
trims, (2) marked-notional funding with entry-before-settle eligibility, and
(3) risk trims that go through the shared quota with integer-lot / residual
constraints. All offline, deterministic, no network/SQL/credentials.
"""
from __future__ import annotations

from decimal import Decimal as D

from app.t100_v40_paper_runtime import (
    BarQuota,
    InMemoryCheckpointStore,
    JsonFileCheckpointStore,
    V40PaperRuntime,
)
from app.t100_v40_simulated_position import SimulatedShortPosition
from tests.test_t100_v40_paper_runtime_e2e import candle, make_signal

BAR = 1800


def t0():
    return 49 * BAR


def position(*, contracts=20, entry="100", minimum="1"):
    return SimulatedShortPosition(
        symbol="PIPPIN_USDT", entry_price=D(entry), entry_ts=0, contracts=contracts,
        size=D(1), step=D(1), minimum=D(minimum), maximum=D(10000),
        cost_bps=D(100),
    )


def test_bar_quota_is_shared_and_decrements():
    quota = BarQuota({"PIPPIN_USDT": D(10000)})  # 5% -> 500 USDT
    assert quota.free("PIPPIN_USDT") == D(500)
    assert quota.consume("PIPPIN_USDT", D(200)) == D(200)
    assert quota.free("PIPPIN_USDT") == D(300)
    assert quota.consume("PIPPIN_USDT", D(300)) == D(300)
    assert quota.free("PIPPIN_USDT") == D(0)
    # Exhausted: further consumption is zero, never negative.
    assert quota.consume("PIPPIN_USDT", D(100)) == D(0)
    assert quota.used("PIPPIN_USDT") == D(500)


def test_fill_close_respects_the_shared_quota():
    pos = position(contracts=20, entry="100")
    quota = BarQuota({"PIPPIN_USDT": D(10000)})  # 500 USDT quota
    fills = pos.fill_close(
        ts=1800, price=D(100),
        request_entry_notional=pos.entry_basis(),  # full close request
        reason="pretrail_stop", kind="normal_exit", quota=quota,
    )
    # 5% of 10000 = 500 USDT at price 100 => 5 contracts, not the full 20.
    assert len(fills) == 1
    assert fills[0].contracts == 5
    assert fills[0].partial is True
    assert pos.remaining_contracts == 15
    assert quota.used("PIPPIN_USDT") == D(500)
    # The same bar's remaining quota is now exhausted: a second fill defers.
    assert pos.fill_close(
        ts=1800, price=D(100), request_entry_notional=pos.entry_basis(),
        reason="delayed_forced_exit", kind="delayed_exit", quota=quota,
    ) == []


def test_funding_uses_marked_notional_not_entry_basis():
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    t = t0()
    runtime.admit(make_signal("AAA_USDT", 1, t))
    # Bar 1: no exit, closes at 99 so the mark advances to 99.
    runtime.process_bar(t + BAR, {"AAA_USDT": candle(100, 100, 99, 99, 10_000_000)}, [])
    assert runtime._positions["AAA_USDT"].mark == D(99)
    # Bar 2: funding rate 0.001 settles on the prior mark (99), not entry (100).
    runtime.process_bar(t + 2 * BAR, {"AAA_USDT": candle(99, 99, 98, 98, 10_000_000)},
                        [("AAA_USDT", t + 2 * BAR, D("0.001"))])
    # 12 contracts * 1 * 1 * 99 * 0.001 = 1.188 (mark basis).
    assert runtime._funding_net == D("1.188")
    assert runtime._funding_events == 1


def test_funding_is_skipped_when_entered_at_or_after_settle():
    runtime = V40PaperRuntime(initial_equity=D(2000), store=InMemoryCheckpointStore())
    t = t0()
    # Signal admitted in this bar: entry_ts == settle_ts, so no funding accrues.
    runtime.process_bar(t, {"AAA_USDT": candle(100, 100, 100, 100, 10_000_000)},
                        [("AAA_USDT", t, D("0.001"))],
                        [make_signal("AAA_USDT", 1, t)])
    assert runtime._funding_events == 0
    assert runtime._funding_net == D(0)


def test_risk_trim_goes_through_the_shared_quota():
    pos = position(contracts=20, entry="100")
    quota = BarQuota({"PIPPIN_USDT": D(10000)})  # 500 USDT
    # A 50% trim requests 10 contracts, but the 500 USDT quota caps it at 5.
    fills = pos.trim(ts=1800, price=D(100), fraction=D("0.5"), quota=quota)
    assert len(fills) == 1
    assert fills[0].contracts == 5
    assert pos.remaining_contracts == 15
    assert quota.used("PIPPIN_USDT") == D(500)


def test_risk_trim_never_strands_a_sub_minimum_residual():
    # 15 contracts, minimum 10: a 30% trim requests 4 contracts (which would
    # leave 11, valid), but a fraction that would leave <10 is reduced.
    pos = position(contracts=15, entry="100", minimum="10")
    quota = BarQuota({"PIPPIN_USDT": D(100000)})  # 5000 USDT, ample
    # fraction 0.4 -> 6 contracts -> leaves 9 (<10): dust guard defers.
    fills = pos.trim(ts=1800, price=D(100), fraction=D("0.4"), quota=quota)
    assert fills == []
    assert pos.remaining_contracts == 15


def test_funding_dedup_survives_restart(tmp_path):
    checkpoint = tmp_path / "ck.json"
    t = t0()

    runtime1 = V40PaperRuntime(
        initial_equity=D(2000), store=JsonFileCheckpointStore(str(checkpoint)),
    )
    runtime1.admit(make_signal("AAA_USDT", 1, t))
    # Bar 1: funding settles on the entry mark (100) before the mark update.
    runtime1.process_bar(
        t + BAR, {"AAA_USDT": candle(100, 100, 99, 99, 10_000_000)},
        [("AAA_USDT", t + BAR, D("0.001"))],
    )
    assert runtime1._funding_events == 1
    assert runtime1._funding_net == D("1.2000")
    runtime1.persist()

    # Restart: the processed (symbol, settle_ts) identity is restored.
    runtime2 = V40PaperRuntime(
        initial_equity=D(2000), store=JsonFileCheckpointStore(str(checkpoint)),
    )
    assert runtime2.restore() is True
    assert runtime2._funding_events == 1
    assert runtime2._processed_funding == {"AAA_USDT:" + str(t + BAR)}

    # Re-delivering the same settlement after restart is deduped (no re-count).
    runtime2.process_bar(
        t + 2 * BAR, {"AAA_USDT": candle(99, 99, 98, 98, 10_000_000)},
        [("AAA_USDT", t + BAR, D("0.001"))],
    )
    assert runtime2._funding_events == 1
    assert runtime2._funding_net == D("1.2000")

    # A genuinely new settlement is applied exactly once (prior mark now 98).
    runtime2.process_bar(
        t + 3 * BAR, {"AAA_USDT": candle(98, 98, 97, 97, 10_000_000)},
        [("AAA_USDT", t + 3 * BAR, D("0.001"))],
    )
    assert runtime2._funding_events == 2
    # 12 contracts * 98 (prior mark) * 0.001 = 1.176 on top of the first 1.2000.
    assert runtime2._funding_net == D("2.376")
