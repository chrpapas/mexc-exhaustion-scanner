"""Worker decision parity for the target V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID.

Local-only evidence (never uploaded; tests skip when it is absent):
* the pinned parity archive, authenticated by ``verify_original_v40_archive``;
* the pinned capital-2000 output folder: entries/exits/fills/gate_decisions/
  metrics SHA-256 from ``docs/V40_SOURCE_MANIFEST.json`` and the same run's
  ``current_lot_child_orders.csv`` SHA-256 from issue-14 ``provenance.json``;
* the CURRENT contract-spec snapshot the HYBRID replay used. It is explicitly
  NOT historical and not hash-pinned, so it is first validated against the
  manifest's pinned attributes and cross-checked against every hash-pinned
  HYBRID fill (units x contractSize x price == filled USDT).

Each aspect is asserted separately and labelled by what the evidence supports:

  historical integer-lot sizing  reproduced per entry; quantities above the
                                 current maxVol needed child orders and are
                                 refused by the live single-order path
  occupied-slot admission        reproduced at the occupancy (and exact held
                                 symbols) reconstructed from pinned exits
  marked portfolio exposure      bounded by the archive, not reconstructed
  shared turnover quota          entry quota reproduced; no S100 fill ever
                                 shared a (symbol, bar) quota group
  capacity/duplicate rejections  all 14 omissions rejected via the worker
                                 before any witness; 12 reason labels match.
                                 The 2 archived duplicates occurred with four
                                 slots full and the supervisor checks capacity
                                 first, so it labels them FOUR_SLOTS_OCCUPIED
  funding/partial/delayed/trims  pinned evidence counts only: these are not
                                 worker entry decisions and are not reproduced
Raw rows are never printed; failures report counts only.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from collections import Counter, defaultdict
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path

import pytest

from app.t100_live_execution import EntryIntent
from app.t100_live_four_slot_snapshot_coordinator import (
    FourSlotSnapshotCoordinator,
    LedgerSnapshot,
)
from app.t100_live_v40_entry_coordinator import V40ContractTerms
from app.t100_live_v40_stage2_source import V40SourceBatch
from app.t100_v40_admission import admission, causal_49_bar_features
from app.t100_v40_live_portfolio_supervisor import V40PortfolioCycleFrame
from app.t100_v40_render_four_slot_portfolio_worker import run_portfolio_cycle
from tests.test_t100_live_durable_recovery import (
    checkpoint,
    intent,
    order,
    position,
    revisions_for,
    stop,
)
from tests.test_t100_live_four_slot_snapshot_coordinator import (
    Completeness,
    Ledger,
    Venue,
    report,
)
from tests.test_t100_live_v40_stage2_source import T
from tests.test_t100_v40_live_portfolio_supervisor import flat_guardian, owned_guardian
from tests.test_t100_v40_render_four_slot_portfolio_worker import (
    _deps,
    _FramePin,
    _IsolatedWitness,
)
from tests.test_t100_v40_render_four_slot_portfolio_worker_historical_parity import (  # noqa: F401
    ARCHIVE,
    GRID,
    HISTORICAL_LEVERAGE,
    NON_BINDING_ENV,
    _close,
    _ts,
    frozen_archive,
)

ROOT = Path(__file__).resolve().parents[1]
HYBRID = "V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID"
CAPITAL_2000 = Path(os.environ.get(
    "T100_V40_CAPITAL_2000_EVIDENCE",
    "/Volumes/The BOX/trader-backtest/t100-v40-capital-2000",
))
SPEC_SNAPSHOT = Path(os.environ.get(
    "T100_V40_CONTRACT_SPEC_SNAPSHOT",
    "/Volumes/The BOX/trader-backtest/t100-cross-margin-solvency-v36/"
    "mexc_current_public_contract_specs.json",
))
_PERMIT_UNAVAILABLE = (
    "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_ENTRY_PERMIT_UNAVAILABLE"
)
_VOL30 = "V40_PORTFOLIO_WORKER_GENUINE_VOL30_SKIP"
_LOT_REFUSED = "V40_PORTFOLIO_WORKER_FROZEN_DECISION_HALT"
# Frozen research shock-budget constants (app.t100_v40_admission.shock_budget).
_B = 0.20 + 1.20 / (5. * .95)
_FEE_AND_SLIP = .0008 + 100. / 10000.
_CENT = D("0.001")
# _FramePin patches the class method; frames are built with the real one.
_REAL_SNAPSHOT_INSPECT = FourSlotSnapshotCoordinator.inspect


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@pytest.fixture(scope="module")
def capital_2000():
    if not CAPITAL_2000.is_dir():
        pytest.skip("pinned capital-2000 evidence folder is local-only")
    manifest = json.loads((ROOT / "docs/V40_SOURCE_MANIFEST.json").read_text())
    pinned = manifest["relocated_historical_data"]["v40_capital_2000_output"]
    provenance = json.loads(
        (ROOT / "docs/evidence/issue-14/provenance.json").read_text()
    )["fresh_replay_output_sha256"]["fresh_baseline"]
    pins = {name: pinned[name] for name in (
        "entries.csv", "exits.csv", "fills.csv", "gate_decisions.csv",
        "metrics.csv",
    )}
    # Same replay run: every file shared with the manifest has the same hash.
    assert all(provenance[name] == digest for name, digest in pins.items())
    pins["current_lot_child_orders.csv"] = provenance["current_lot_child_orders.csv"]
    for name, digest in pins.items():
        assert _sha256(CAPITAL_2000 / name) == digest, f"{name} hash drift"
    data = {}
    for name in pins:
        with (CAPITAL_2000 / name).open(newline="") as handle:
            data[name] = [r for r in csv.DictReader(handle) if r["scenario"] == HYBRID]
    data["contract_specs_pin"] = manifest["relocated_historical_data"]["contract_specs"]
    return data


@pytest.fixture(scope="module")
def specs(capital_2000):
    if not SPEC_SNAPSHOT.is_file():
        pytest.skip("current contract-spec snapshot is local-only")
    payload = json.loads(SPEC_SNAPSHOT.read_text())
    pin = capital_2000["contract_specs_pin"]
    assert payload["NOT_HISTORICAL"] is True
    assert payload["purpose"] == "CURRENT_CONTRACT_SPEC_REFERENCE_ONLY"
    assert payload["fetched_at_utc"] == pin["asof"]
    assert payload["matched_symbols"] == pin["known_contracts"]
    assert len(payload["specifications"]) == pin["known_contracts"]
    assert payload["missing_symbols"] == pin["missing_symbols"]
    known = unknown = 0
    for fill in capital_2000["fills.csv"]:
        spec = payload["specifications"].get(fill["symbol"])
        if spec is None:
            unknown += 1
            continue
        known += 1
        exact = (
            D(fill["current_contract_units"]) * D(str(spec["contractSize"]))
            * D(fill["price"])
        )
        assert abs(exact - D(fill["filled_usdt"])) <= _CENT, "spec/fill drift"
    assert (known, unknown) == (213, 23)   # independent-*-lot-capacity.json
    return payload["specifications"]


def _spec_terms(spec):
    return V40ContractTerms(
        contract_size=D(str(spec["contractSize"])),
        volume_step=D(str(spec["volUnit"])),
        min_volume=D(str(spec["minVol"])), max_volume=D(str(spec["maxVol"])),
        price_tick=D(str(spec["priceUnit"])),
        private_order_permission_verified=True,
        market_state_and_country_verified=True,
    )


def _modeled(signal, equity, *, occupied=0, marked=0.):
    return admission(
        prior_bars=signal.prior_bars, admission_open_ts=signal.admission_open_ts,
        equity_usdt=float(equity), marked_existing_usdt=float(marked),
        stage1_atr7_pct=signal.stage1_atr7_pct, active_positions=occupied,
        already_open_symbol=False, cost_bps=100.,
    )


async def _held_frame(symbols, candidates):
    """Typed frame holding EXACTLY ``symbols`` (real snapshot coordinator)."""
    cps, revs, intents, orders, positions, stops = [], [], [], [], [], []
    for i, symbol in enumerate(sorted(symbols)):
        oid, orderid, posid, stopid = f"t100v1e{i}", str(100 + i), str(10 + i), str(90 + i)
        cp = checkpoint(
            symbol=symbol, external_oid=oid, exchange_order_id=orderid,
            position_id=posid, stop_order_id=stopid,
        )
        cps.append(cp)
        revs.extend(revisions_for(cp))
        intents.append(intent(symbol=symbol, external_oid=oid, exchange_order_id=orderid))
        orders.append(order(symbol=symbol, externalOid=oid, orderId=orderid, positionId=posid))
        positions.append(position(symbol=symbol, positionId=posid))
        stops.append(stop(symbol=symbol, positionId=posid, id=stopid))
    snap = await _REAL_SNAPSHOT_INSPECT(FourSlotSnapshotCoordinator(
        ledger=Ledger(LedgerSnapshot(cps, revs, intents, [], True)),
        venue=Venue(orders, positions, stops),
        completeness=Completeness(report(len(cps))),
    ))
    source = V40SourceBatch(
        "FROZEN_V40_STAGE2_SOURCE_VALIDATED_NONAUTHORIZING",
        observed_at=T, candidates=tuple(candidates),
    )
    if not symbols:
        assert snap.status == "FLAT_OBSERVED_NONAUTHORIZING"
        return V40PortfolioCycleFrame(snap, flat_guardian(), source, None)
    assert snap.status == "NONFLAT_PROVENANCE_MATCHED_NONAUTHORIZING"
    return V40PortfolioCycleFrame(
        snap, owned_guardian(), source, None,
        no_bar_due_ids=tuple(p.position_id for p in snap.recovery.recovered),
    )


async def _decide(pin, frame, *, equity, terms, marked="0"):
    pin.frame = frame
    witness = _IsolatedWitness(
        frame.snapshot, equity=str(equity), marked=str(marked),
        available=str(equity), terms=terms,
        operator_max_leverage=HISTORICAL_LEVERAGE,
    )
    out = await run_portfolio_cycle(NON_BINDING_ENV, deps=_deps() + (witness,))
    return out, witness


def _key(row, field="time"):
    return row["symbol"], _ts(row[field])


def _trace(candidates, gates, entries, exits):
    """Held symbols at each candidate's admission (audit-script semantics):
    delayed exits apply at the bar open before admission, normal exits after."""
    per_bar = defaultdict(list)
    for row in candidates:
        per_bar[int(row["entry_ts"])].append((row["symbol"], int(row["entry_ts"])))
    gate = {_key(g): g["action"] for g in gates}
    entered = {_key(e): D(e["notional"]) for e in entries}
    exit_bars = defaultdict(list)
    for row in exits:
        exit_bars[_ts(row["exit_time"])].append(row)
    active, states = {}, {}

    def close(row):
        symbol = row["symbol"]
        assert symbol in active and active[symbol][0] == _ts(row["entry_time"])
        remaining = active[symbol][1] - D(row["notional"])
        if remaining <= _CENT:
            del active[symbol]
        else:
            active[symbol] = (active[symbol][0], remaining)

    for t in sorted(set(per_bar) | set(exit_bars)):
        for row in exit_bars[t]:
            if row["kind"] != "normal_exit":
                close(row)
        for key in per_bar[t]:
            states[key] = frozenset(active)
            if gate.get(key) == "ADMIT":
                active[key[0]] = (t, entered[key])
        for row in exit_bars[t]:
            if row["kind"] == "normal_exit":
                close(row)
    assert len(active) == 3          # metrics open_positions
    return states


def _expected_entry(signal, entry, specs):
    """(category, expected order notional or modeled) for one HYBRID entry."""
    modeled = _modeled(signal, entry["equity_at_entry"])
    assert modeled.action == "ADMIT"
    spec = specs.get(signal.symbol)
    if spec is None:
        # HYBRID kept the unrounded modeled notional for these symbols.
        assert _close(float(entry["notional"]), modeled.modeled_notional_usdt)
        return "passthrough", modeled.modeled_notional_usdt
    unbounded = EntryIntent.build(
        signal_id=signal.signal_id, symbol=signal.symbol,
        reference_price=D(str(signal.entry_reference_price)),
        notional_usdt=D(str(modeled.modeled_notional_usdt)),
        contract_size=D(str(spec["contractSize"])), volume_step=D(str(spec["volUnit"])),
        min_volume=D(str(spec["minVol"])), max_volume=D("1e30"),
        price_tick=D(str(spec["priceUnit"])),
    )
    assert abs(unbounded.notional_usdt - D(entry["notional"])) <= _CENT
    if unbounded.volume_contracts > D(str(spec["maxVol"])):
        return "child_orders", unbounded
    return "single_order", unbounded


def _check_entry(out, witness, category, expected, mismatches):
    if category == "passthrough":
        # No current spec: HYBRID kept the unrounded modeled quantity.
        if out.status != _PERMIT_UNAVAILABLE or not _close(
            out.modeled_notional_usdt, expected,
        ):
            mismatches["passthrough"] += 1
    elif category == "single_order":
        if (
            out.status != _PERMIT_UNAVAILABLE
            or D(out.order_volume_contracts) != expected.volume_contracts
            or D(out.order_notional_usdt) != expected.notional_usdt
        ):
            mismatches["single_order_lot"] += 1
    else:
        # Live path places ONE order; HYBRID split this lot into children.
        if (
            out.status != _LOT_REFUSED
            or out.precheck_failure_code
            != "V40_CONTRACT_LOT_CANNOT_EXECUTE_MODELED_SIZE"
            or out.order_post_may_have_occurred is not False
            or witness.calls != [("inspect", expected.signal_id)]
        ):
            mismatches["child_order_refusal"] += 1


# ---------------------------------------------------------------------------
# Historical integer-lot sizing (all archived capitals)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("capital,expected_counts", [
    ("2000", {"single_order": 86, "child_orders": 12, "passthrough": 10}),
    ("10000", {"single_order": 79, "child_orders": 19, "passthrough": 10}),
    ("100000", {"single_order": 73, "child_orders": 25, "passthrough": 10}),
])
async def test_hybrid_gate_decisions_and_integer_lots(
    monkeypatch, frozen_archive, specs, capital, expected_counts,
):
    stage2, _capitals = frozen_archive
    archive_capital = _hybrid_archive(capital)
    flat_frame = await _held_frame((), ())
    pin = _FramePin(monkeypatch, flat_frame)
    entries = {_key(e): e for e in archive_capital["entries"]}
    counts, mismatches = Counter(), Counter()
    for gate in archive_capital["gates"]:
        signal = stage2[_key(gate)]
        entry = entries.get(_key(gate))
        frame = replace(flat_frame, source=replace(flat_frame.source, candidates=(signal,)))
        if gate["action"] == "SKIP":
            out, witness = await _decide(pin, frame, equity=capital, terms=GRID)
            counts["skip"] += 1
            if out.status != _VOL30 or witness.calls:
                mismatches["vol30_skip"] += 1
            continue
        category, expected = _expected_entry(signal, entry, specs)
        counts[category] += 1
        terms = GRID if category == "passthrough" else _spec_terms(specs[signal.symbol])
        out, witness = await _decide(
            pin, frame, equity=entry["equity_at_entry"], terms=terms,
        )
        _check_entry(out, witness, category, expected, mismatches)
    assert counts == Counter({**expected_counts, "skip": 24 if capital != "100000" else 23})
    assert sum(mismatches.values()) == 0, dict(mismatches)


def _hybrid_archive(capital):
    import csv as _csv
    import io
    from zipfile import ZipFile
    with ZipFile(ARCHIVE) as z:
        def rows(name):
            return [r for r in _csv.DictReader(io.StringIO(
                z.read(name).decode("utf-8-sig"))) if r["scenario"] == HYBRID]
        return {
            "gates": rows(f"capital_{capital}/gate_decisions.csv"),
            "entries": rows(f"capital_{capital}/entries.csv"),
            "metrics": rows(f"capital_{capital}/metrics.csv")[0],
            "candidates": list(_csv.DictReader(io.StringIO(
                z.read("candidates.csv").decode("utf-8-sig")))),
        }


@pytest.mark.asyncio
async def test_hybrid_lots_match_pinned_fills_and_child_orders(
    frozen_archive, capital_2000, specs,
):
    stage2, _capitals = frozen_archive
    fills = {_key(f): f for f in capital_2000["fills.csv"] if f["kind"] == "entry"}
    children = {
        _key(c): c for c in capital_2000["current_lot_child_orders.csv"]
        if c["kind"] == "entry"
    }
    checked = Counter()
    for entry in capital_2000["entries.csv"]:
        signal = stage2[_key(entry)]
        category, expected = _expected_entry(signal, entry, specs)
        checked[category] += 1
        fill = fills[_key(entry)]
        assert D(fill["price"]) == D(str(signal.entry_reference_price))
        if category == "passthrough":
            assert _key(entry) not in children
            continue
        child = children[_key(entry)]
        assert D(child["qty_contracts"]) == expected.volume_contracts
        assert D(fill["current_contract_units"]) == expected.volume_contracts
        assert (int(child["children"]) > 1) is (category == "child_orders")
    assert checked == Counter(single_order=86, child_orders=12, passthrough=10)


def test_hybrid_child_order_counts_match_logical_position_split(
    frozen_archive, capital_2000, specs,
):
    """Every pinned HYBRID entry child count equals the live child split."""
    from app.t100_v40_logical_position import plan_child_volumes

    children = {
        _key(c): c for c in capital_2000["current_lot_child_orders.csv"]
        if c["kind"] == "entry"
    }
    checked = Counter()
    for key, row in children.items():
        spec = specs[key[0]]
        split = plan_child_volumes(
            D(row["qty_contracts"]), min_vol=D(str(spec["minVol"])),
            max_vol=D(str(spec["maxVol"])), vol_unit=D(str(spec["volUnit"])),
        )
        assert sum(split) == D(row["qty_contracts"])
        assert len(split) == int(row["children"])
        checked["multi" if len(split) > 1 else "single"] += 1
    assert checked == Counter(single=86, multi=12)


# ---------------------------------------------------------------------------
# Occupied-slot admission and marked exposure (capital 2000, pinned exits)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hybrid_decisions_at_reconstructed_occupancy(
    monkeypatch, frozen_archive, capital_2000, specs,
):
    stage2, _capitals = frozen_archive
    archive = _hybrid_archive("2000")
    states = _trace(
        archive["candidates"], capital_2000["gate_decisions.csv"],
        capital_2000["entries.csv"], capital_2000["exits.csv"],
    )
    entries = {_key(e): e for e in capital_2000["entries.csv"]}
    pin = _FramePin(monkeypatch, await _held_frame((), ()))
    occupancy, mismatches = Counter(), Counter()
    for gate in capital_2000["gate_decisions.csv"]:
        key = _key(gate)
        held = states[key]
        assert len(held) <= 3 and key[0] not in held
        occupancy[len(held)] += 1
        signal = stage2[key]
        frame = await _held_frame(held, (signal,))
        if gate["action"] == "SKIP":
            out, witness = await _decide(pin, frame, equity="2000", terms=GRID)
            if out.status != _VOL30 or out.observed_slots != len(held):
                mismatches["vol30_skip"] += 1
            continue
        entry = entries[key]
        category, expected = _expected_entry(signal, entry, specs)
        terms = GRID if category == "passthrough" else _spec_terms(specs[signal.symbol])
        out, witness = await _decide(pin, frame, equity=entry["equity_at_entry"], terms=terms)
        if out.observed_slots != len(held):
            mismatches["occupancy"] += 1
        _check_entry(out, witness, category, expected, mismatches)
    assert sum(occupancy.values()) == 132
    assert set(occupancy) <= {0, 1, 2, 3} and occupancy[0] < 132
    assert sum(mismatches.values()) == 0, dict(mismatches)


@pytest.mark.asyncio
async def test_hybrid_marked_exposure_is_bounded_not_reconstructed(
    monkeypatch, frozen_archive, capital_2000,
):
    """The archive records no marked exposure; it proves only that the shock
    budget never bound (requested == desired). Inside that bound the decision
    is identical; beyond the critical exposure it changes."""
    stage2, _capitals = frozen_archive
    archive = _hybrid_archive("2000")
    states = _trace(
        archive["candidates"], capital_2000["gate_decisions.csv"],
        capital_2000["entries.csv"], capital_2000["exits.csv"],
    )
    pin = _FramePin(monkeypatch, await _held_frame((), ()))
    checked, mismatches = 0, Counter()
    for entry in capital_2000["entries.csv"]:
        key = _key(entry)
        held = states[key]
        if not held:
            continue                   # no open position: exposure exactly 0
        signal = stage2[key]
        equity = float(entry["equity_at_entry"])
        desired = equity * (0.625 if signal.stage1_atr7_pct >= 5.7 else 0.25)
        assert _close(float(entry["desired_before_liquidity"]), desired)
        modeled = _modeled(signal, equity, occupied=len(held)).modeled_notional_usdt
        archive_bound = (equity - desired * (_B + _FEE_AND_SLIP)) / _B
        critical = (equity - modeled * (_B + _FEE_AND_SLIP)) / _B
        frame = await _held_frame(held, (signal,))
        inside, _w = await _decide(
            pin, frame, equity=entry["equity_at_entry"], terms=GRID,
            marked=D(repr(archive_bound * 0.999)),
        )
        beyond, _w = await _decide(
            pin, frame, equity=entry["equity_at_entry"], terms=GRID,
            marked=D(repr(critical * 1.01)),
        )
        checked += 1
        if not _close(inside.modeled_notional_usdt, modeled):
            mismatches["inside_bound_changed"] += 1
        if not (beyond.modeled_notional_usdt or 0.) < modeled:
            mismatches["beyond_bound_unchanged"] += 1
    assert checked > 0
    assert sum(mismatches.values()) == 0, dict(mismatches)


# ---------------------------------------------------------------------------
# Shared turnover quota (capital 2000, pinned fills)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hybrid_entry_quota_reproduced_and_never_shared(
    frozen_archive, capital_2000,
):
    stage2, _capitals = frozen_archive
    fills = capital_2000["fills.csv"]
    groups = Counter(_key(f) for f in fills)
    # No entry, normal exit or delayed exit ever shared a quota group, so the
    # worker's used_same_bar_usdt = 0 is exact for every historical entry.
    assert len(fills) == 236 and set(groups.values()) == {1}
    entries = {_key(e): e for e in capital_2000["entries.csv"]}
    for fill in (f for f in fills if f["kind"] == "entry"):
        signal = stage2[_key(fill)]
        prior30 = causal_49_bar_features(
            signal.prior_bars, admit_open_ts=signal.admission_open_ts,
        )[3]
        quota = D(str(0.05 * prior30))
        assert abs(D(fill["quota_total_usdt"]) - quota) <= _CENT
        assert abs(D(fill["quota_used_usdt"]) - D(fill["filled_usdt"])) <= _CENT
        modeled = _modeled(signal, entries[_key(fill)]["equity_at_entry"])
        assert D(str(modeled.modeled_notional_usdt)) <= quota + _CENT


# ---------------------------------------------------------------------------
# Capacity and duplicate rejections (capital 2000, pinned exits)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hybrid_capacity_and_duplicate_rejections_route_through_worker(
    monkeypatch, frozen_archive, capital_2000,
):
    from scripts.v40_candidate_occupancy_audit import audit_candidate_coverage

    stage2, _capitals = frozen_archive
    audited = audit_candidate_coverage(ARCHIVE, CAPITAL_2000)
    metrics = capital_2000["metrics.csv"][0]
    archive = _hybrid_archive("2000")
    states = _trace(
        archive["candidates"], capital_2000["gate_decisions.csv"],
        capital_2000["entries.csv"], capital_2000["exits.csv"],
    )
    gated = {_key(g) for g in capital_2000["gate_decisions.csv"]}
    pin = _FramePin(monkeypatch, await _held_frame((), ()))
    outcome = Counter()
    for row in archive["candidates"]:
        key = (row["symbol"], int(row["entry_ts"]))
        if key in gated:
            continue
        held = states[key]
        # The replay (and its audit) test a held symbol BEFORE capacity.
        archive_reason = "duplicate" if key[0] in held else "four_slots"
        out, witness = await _decide(
            pin, await _held_frame(held, (stage2[key],)), equity="2000", terms=GRID,
        )
        # Decision parity: rejected before any account witness or entry.
        assert witness.calls == [], "rejected candidate reached the witness"
        assert out.observed_slots == len(held)
        assert out.entry_allowed is False and out.order_post_may_have_occurred is False
        # Reason: the supervisor tests capacity FIRST, so with four occupied
        # slots it reports FOUR_SLOTS_OCCUPIED even for a held symbol.
        assert out.status == (
            "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_FOUR_SLOTS_OCCUPIED"
            if len(held) == 4 else
            "V40_PORTFOLIO_WORKER_SUPERVISOR_V40_SUPERVISOR_DUPLICATE_SYMBOL_SKIP"
        )
        outcome[archive_reason, len(held)] += 1
    assert Counter(
        duplicate=int(metrics["duplicate_rejections"]),
        four_slots=int(metrics["capacity_rejections"]),
    ) == Counter(
        duplicate=audited["explained_duplicate_position"],
        four_slots=audited["explained_four_slots"],
    ) == Counter(duplicate=2, four_slots=12)
    # Both archived duplicate rejections happened with all four slots full:
    # same decision, but the worker's reason label is FOUR_SLOTS_OCCUPIED.
    assert outcome == Counter({("four_slots", 4): 12, ("duplicate", 4): 2})


# ---------------------------------------------------------------------------
# Funding, partial exits, delayed exits and trims: evidence only
# ---------------------------------------------------------------------------
def test_hybrid_exit_funding_and_trim_evidence_is_not_worker_parity(capital_2000):
    """The worker decides entries only. Exit, funding and trim behaviour lives
    in the idle graph / original replay; here the pinned evidence is merely
    checked for internal consistency and is NOT reproduced by the worker."""
    metrics = capital_2000["metrics.csv"][0]
    exits = capital_2000["exits.csv"]
    fills = capital_2000["fills.csv"]
    reasons = Counter(x["reason"] for x in exits)
    kinds = Counter(f["kind"] for f in fills)
    assert len(exits) == 128 == kinds["normal_exit"] + kinds["delayed_exit"]
    assert sum(v for k, v in reasons.items() if k.endswith("_partial")) == int(
        metrics["partial_exits"]) == 23
    assert reasons["delayed_forced_exit"] == int(metrics["completed_delayed_exits"]) == 16
    assert kinds["trim"] == 0 == int(metrics["trim_actions"])
    assert int(metrics["entered"]) == 108 == kinds["entry"]
    assert int(metrics["closed"]) + int(metrics["open_positions"]) == 108
    # Funding exists only as frozen aggregates; no per-event evidence is pinned.
    assert int(metrics["funding_events"]) == 2536
    assert D(metrics["funding_net"]) < 0
