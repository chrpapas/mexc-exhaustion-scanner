"""Worker decision-output parity against the authoritative frozen V40 archive.

The pinned original archive (``v40_parity_for_live.zip``) is LOCAL-ONLY and is
never uploaded, so these tests skip when it is unavailable (path override:
``T100_V40_PARITY_ARCHIVE``). When present it is authenticated first with
``verify_original_v40_archive`` (SHA-256 2918f458... plus the frozen HYBRID
metrics). Raw archive rows are never printed; failures report counts only.

Every archived gate decision of the frozen REFERENCE scenario
``V32_VOL30_SKIP_H4_S100_CAP5`` (capitals 2000 / 10000 / 100000) is replayed
through the REAL worker cycle: Stage2 built by the real source validator from
the archived candidate and its 49 prior bars, frozen VOL30 gate,
``prepare_candidate`` -> ``plan_four_slot_v40`` -> ``admission``, executable
lot, CROSS context, signal-graph assembly and the supervisor (no permit), with
isolated non-executing account fixtures:

* SKIP gate rows  -> ``V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP`` and archived
  ``pre24_vol_pct`` parity; the account witness is never consulted.
* ADMIT gate rows -> modeled notional equals the archived REFERENCE notional
  using the archived ``equity_at_entry``; the executable lot equals
  ``lot_quantize_v39`` for the fixture contract grid.

Not demonstrated here: historical occupancy and marked exposure at each entry
(the archive proves the shock budget and same-bar quota were not binding for
these rows, which the test asserts), and any venue execution. The target
HYBRID scenario (integer lots with the replay's contract specifications,
reconstructed occupancy, the 14 occupancy-rejected candidates) is covered by
``test_t100_v40_render_four_slot_portfolio_worker_hybrid_parity.py``.
"""
from __future__ import annotations

import csv
import io
import math
import os
from collections import Counter, defaultdict
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path
from zipfile import ZipFile

import pytest

from app.t100_200_strategy import STRATEGY_ID
from app.t100_live_v40_stage2_source import inspect_stage2_candidate
from app.t100_v40_admission import causal_49_bar_features, lot_quantize_v39
from app.t100_v40_frozen_replay_identity import verify_original_v40_archive
from app.t100_v40_render_four_slot_portfolio_worker import run_portfolio_cycle
from tests.test_t100_v40_render_four_slot_portfolio_worker import (
    _deps,
    _env,
    _frame,
    _FramePin,
    _IsolatedWitness,
    _terms,
)

ARCHIVE = Path(
    os.environ.get("T100_V40_PARITY_ARCHIVE", "~/v40_parity_for_live.zip")
).expanduser()
SCENARIO = "V32_VOL30_SKIP_H4_S100_CAP5"  # REFERENCE (unrounded) entries
TOLERANCE = 3e-6  # identical to scripts/v40_historical_parity_audit.py
EXPECTED = {"2000": (108, 24), "10000": (108, 24), "100000": (108, 23)}
# Fine isolated contract grid so every archived notional is executable.
GRID = _terms(
    volume_step=D("0.0001"), min_volume=D("0.0001"),
    max_volume=D("1000000000000000"), price_tick=D("0.000000000001"),
)
_PERMIT_UNAVAILABLE = (
    "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
)
_VOL30 = "V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP"
# Operator limits that never bind at any archived capital, isolating the
# frozen strategy decision (the worker refuses a frozen lot above real caps).
HISTORICAL_LEVERAGE = 5
NON_BINDING_ENV = _env(
    T100_V40_PORTFOLIO_EXCHANGE_LEVERAGE=str(HISTORICAL_LEVERAGE),
    T100_V40_PORTFOLIO_MAX_ORDER_USDT="1000000000",
    T100_V40_PORTFOLIO_MAX_TOTAL_USDT="1000000000",
    T100_V40_PORTFOLIO_MAX_DAILY_LOSS_USDT="1000000000",
)


def _close(actual, expected, tol=TOLERANCE):
    return (
        type(actual) is float and math.isfinite(actual) and math.isfinite(expected)
        and abs(actual - expected) <= max(tol, 2e-10 * abs(expected))
    )


def _ts(text):
    return int(datetime.fromisoformat(text).timestamp())


def _historical_stage2(index, row, history):
    """Typed Stage2 from one archived candidate, via the REAL source validator."""
    p2_at = datetime.fromtimestamp(int(row["entry_ts"]), timezone.utc)
    atr = float(row["stage1_atr7_pct"])
    signal = {
        "id": index + 1, "strategy_id": STRATEGY_ID, "symbol": row["symbol"],
        "p2_at": p2_at, "feature_at": p2_at - timedelta(minutes=30),
        "created_at": p2_at + timedelta(seconds=8),
        "entry_price": float(row["entry_reference_price"]),
        "physical_episode_seq": int(row["episode_id"]), "stage_no": 2,
        # Not an archive column: every archived candidate passed the frozen
        # P15 Stage1 gate (pump24 >= 15%). The frozen admission never reads it.
        "stage1_return_24h": 0.15,
        "stage1_atr7_pct": atr, "stage1_strict365": True,
        "stage1_eligible": True,
        "t100_tier": "HIGH_225" if atr >= 5.7 else "LOW_100",
        "eligible_stage2": True,
    }
    bars = [{
        "open_time": datetime.fromtimestamp(int(b["open_ts"]), timezone.utc),
        "high": float(b["high"]), "close": float(b["close"]),
        "amount": float(b["amount"]),
    } for b in history]
    return inspect_stage2_candidate(
        signal, bars, observed_at=p2_at + timedelta(seconds=25),
    )


@pytest.fixture(scope="module")
def frozen_archive():
    if not ARCHIVE.is_file():
        pytest.skip(
            "pinned V40 parity archive is local-only (never uploaded); "
            "set T100_V40_PARITY_ARCHIVE to run the historical parity check"
        )
    verify_original_v40_archive(ARCHIVE)  # SHA-256 + frozen metric identity
    with ZipFile(ARCHIVE) as z:
        def rows(name):
            return list(csv.DictReader(io.StringIO(z.read(name).decode("utf-8-sig"))))
        candidates = rows("candidates.csv")
        prior = rows("prior49_bars.csv")
        capitals = {
            capital: (
                [r for r in rows(f"capital_{capital}/gate_decisions.csv")
                 if r["scenario"] == SCENARIO],
                [r for r in rows(f"capital_{capital}/entries.csv")
                 if r["scenario"] == SCENARIO],
            )
            for capital in EXPECTED
        }
    history = defaultdict(list)
    for bar in prior:
        history[(bar["signal_symbol"], int(bar["admission_ts"]))].append(bar)
    stage2 = {}
    for index, row in enumerate(candidates):
        key = (row["symbol"], int(row["entry_ts"]))
        stage2[key] = _historical_stage2(index, row, history[key])
    return stage2, capitals


@pytest.mark.asyncio
@pytest.mark.parametrize("capital", sorted(EXPECTED, key=int))
async def test_worker_decisions_reproduce_archived_gate_and_reference_entries(
    monkeypatch, frozen_archive, capital,
):
    stage2, capitals = frozen_archive
    gates, entry_rows = capitals[capital]
    entries = {(e["symbol"], _ts(e["time"])): e for e in entry_rows}
    flat_frame = await _frame(0, ())
    pin = _FramePin(monkeypatch, flat_frame)
    decided, mismatches = Counter(), Counter()

    for gate in gates:
        key = (gate["symbol"], _ts(gate["time"]))
        signal = stage2[key]
        pin.frame = replace(
            flat_frame, source=replace(flat_frame.source, candidates=(signal,)),
        )
        entry = entries.get(key)
        equity = entry["equity_at_entry"] if entry is not None else capital
        witness = _IsolatedWitness(
            pin.frame.snapshot, equity=equity, marked="0", available=equity,
            terms=GRID, operator_max_leverage=HISTORICAL_LEVERAGE,
        )
        out = await run_portfolio_cycle(NON_BINDING_ENV, deps=_deps() + (witness,))
        # Decision-output fields are read defensively so that a worker which
        # does not expose them is counted as a parity mismatch, not an error.
        action = getattr(out, "admission_action", None)
        if out.entry_allowed or out.live_authorization:
            mismatches["authorization"] += 1
        if not _close(getattr(out, "pre24_vol_pct", None),
                      float(gate["pre24_vol_pct"])):
            mismatches["pre24_vol_pct"] += 1
        if gate["action"] == "SKIP":
            decided["SKIP"] += 1
            if out.status != _VOL30 or action != "SKIP" or witness.calls:
                mismatches["vol30_skip"] += 1
            continue
        decided["ADMIT"] += 1
        if entry is None:
            mismatches["archived_entry_missing"] += 1
            continue
        # Archive preconditions for exact REFERENCE parity with zero marked
        # exposure: shock budget not binding, no same-bar quota consumed.
        atr = float(entry["atr"])
        desired = float(entry["equity_at_entry"]) * (0.625 if atr >= 5.7 else 0.25)
        prior30 = causal_49_bar_features(
            signal.prior_bars, admit_open_ts=signal.admission_open_ts,
        )[3]
        if not (
            _close(float(entry["desired_before_liquidity"]), desired)
            and _close(float(entry["prior_turnover_quota_usdt"]), 0.05 * prior30)
        ):
            mismatches["archive_precondition"] += 1
            continue
        if out.status != _PERMIT_UNAVAILABLE or action != "ADMIT":
            mismatches["admit_status"] += 1
            continue
        modeled = getattr(out, "modeled_notional_usdt", None)
        if not _close(modeled, float(entry["notional"])):
            mismatches["reference_notional"] += 1
            continue
        volume, notional, _children = lot_quantize_v39(
            modeled_notional=modeled,
            entry_price=signal.entry_reference_price,
            contract_size=str(GRID.contract_size),
            volume_step=str(GRID.volume_step),
            min_volume=str(GRID.min_volume),
            max_volume=str(GRID.max_volume),
        )
        if (
            D(out.order_volume_contracts) != volume
            or D(out.order_notional_usdt) != notional
            or out.supervisor_signal_id != signal.signal_id
        ):
            mismatches["executable_lot"] += 1

    admits, skips = EXPECTED[capital]
    assert decided == Counter({"ADMIT": admits, "SKIP": skips})
    assert sum(mismatches.values()) == 0, dict(mismatches)
