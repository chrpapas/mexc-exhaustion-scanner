"""Application-level historical parity: the real application vs frozen HYBRID.

Local-only evidence (skips when absent) + CI-only isolated PostgreSQL. The
REAL ``V40PortfolioApplication`` is driven through the frozen 146-candidate
history (``tests/v40_historical_app_replay.py``); its actual decisions,
quantities, exits, funding, trims and final equity are then compared with the
pinned HYBRID S100 capital-2000 outputs. Release statuses are certified
in-process only (test permits); nothing can reach MEXC.
"""
from __future__ import annotations

import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest

from app import t100_live_authorization as authorization
from app.mexc_trade import MexcTradeClient
from app.t100_live_execution import LiveCaps
from app.t100_v40_portfolio_application import V40PortfolioApplication
from tests.test_t100_v40_portfolio_application import KEY, SECRET, UID, certify_in_test_only, env
from tests.v40_app_postgres import OWNER_DSN, provision_full_schema, reset_public_schema, role_pool
from tests.v40_historical_app_replay import (
    BAR,
    CAPITAL,
    END,
    FEE_AND_SLIPPAGE,
    START,
    HistoricalApplicationReplay,
    ReplayVenue,
    evidence_available,
    load_hybrid,
    load_inputs,
)

LEVERAGE = 5
EVIDENCE_OUT = os.environ.get("T100_V40_APP_REPLAY_EVIDENCE_OUT") or None


def _ts(text: str) -> int:
    return int(datetime.fromisoformat(text).timestamp())


def _permit(signal_id, symbol):
    return authorization.LiveMutationPermit(
        max_position_notional_usdt=D("1e9"), max_total_notional_usdt=D("1e9"),
        max_daily_loss_usdt=D("1e9"), leverage=LEVERAGE,
        scope=authorization.V40_PORTFOLIO_SCOPE, signal_id=signal_id, symbol=symbol,
        _sentinel=authorization._PERMIT_SENTINEL,
    )


async def run_replay(*, start=START, end=END, log=print):
    import asyncpg

    inputs = load_inputs()
    await provision_full_schema()
    source = await role_pool("t100_v40_signal_reader", readonly=True)
    runtime = await role_pool("t100_live_executor_runtime", readonly=False, size=3)
    owner = await asyncpg.connect(OWNER_DSN)
    # The live source now REQUIRES exactly one valid CURRENT execution epoch.
    # Seed a research-only boundary before the frozen window in this disposable
    # schema: every replayed signal is strictly after it, so candidate selection
    # is byte-for-byte the historical behavior while production stays fail-closed.
    await owner.execute(
        "INSERT INTO public.t100_v40_execution_epochs(activated_at,reason) "
        "VALUES ($1,$2)",
        datetime.fromtimestamp(START - BAR, timezone.utc),
        "V40_HISTORICAL_REPLAY_RESEARCH_EPOCH",
    )
    clock = {"now": float(start)}
    venue = ReplayVenue(clock=clock, api_key=KEY, api_secret=SECRET, uid=UID,
                        cash=str(CAPITAL), leverage=LEVERAGE,
                        taker_fee_rate=str(D("0.0008") + D("0.01")))
    client = MexcTradeClient("https://api.mexc.com", api_key=KEY, api_secret=SECRET)
    client.client = venue.client(timeout=httpx.Timeout(5.0))
    caps = LiveCaps(max_order_usdt=D("1e9"), max_portfolio_usdt=D("1e9"),
                    max_daily_loss_usdt=D("1e9"), leverage=LEVERAGE,
                    risk_profile="T100_V40_FOUR_SLOT_PRODUCTION_TRIAL")

    async def daily_loss():
        return D(0)

    def build():
        return V40PortfolioApplication(
            env=env(), source_pool=source, runtime_pool=runtime, client=client,
            public_get=venue.client(), caps=caps, permit_provider=_permit,
            daily_loss=daily_loss, clock_s=lambda: clock["now"],
        )

    replay = HistoricalApplicationReplay(
        inputs=inputs, build_app=build, venue=venue, owner=owner, clock=clock,
        start=start, end=end, log=log,
    )
    try:
        result = await replay.run()
        ledger = {
            "logical": [dict(r) for r in await owner.fetch(
                "SELECT * FROM public.t100_v40_logical_positions ORDER BY signal_id")],
            "children": [dict(r) for r in await owner.fetch(
                "SELECT * FROM public.t100_v40_child_orders ORDER BY created_at")],
            "funding": [dict(r) for r in await owner.fetch(
                "SELECT * FROM public.t100_v40_funding_settlements")],
            "accounting": [dict(r) for r in await owner.fetch(
                "SELECT * FROM public.t100_v40_logical_accounting")],
        }
        stop_rows = await owner.fetch(
            "SELECT * FROM public.t100_v40_native_stop_fills"
        ) if await owner.fetchval(
            "SELECT to_regclass('public.t100_v40_native_stop_fills') IS NOT NULL") else []
        ledger["native_stop_fills"] = [dict(r) for r in stop_rows]
    finally:
        replay.close()
        await owner.close()
        await source.close()
        await runtime.close()
        await reset_public_schema()
    return inputs, venue, result, ledger


def application_fills(venue, ledger):
    """Every venue fill, with its durable logical and frozen event identity."""
    children = {c["external_oid"]: c for c in ledger["children"]}
    stop_orders = {int(s["placeOrderId"]) for s in venue.stops.values() if s["placeOrderId"]}
    fills = []
    for order in venue.orders.values():
        vol = D(str(order["dealVol"]))
        if vol <= 0:
            continue
        size = venue.contracts[order["symbol"]].contract_size
        price = D(str(order["dealAvgPrice"]))
        child = children.get(order.get("externalOid"))
        logical_id = child["logical_id"] if child else None
        if order["side"] == 3:
            kind = model_kind = "entry"
        elif int(order["orderId"]) in stop_orders:
            kind, model_kind = "native_stop", "normal_exit"
            native = next((r for r in ledger["native_stop_fills"]
                           if int(r["order_id"]) == int(order["orderId"])), None)
            logical_id = native["logical_id"] if native else None
        elif child is not None:
            kind = "app_exit"
            model_kind = child["exit_kind"]
            if model_kind is None:             # interrupted pre-050 journal: fail comparison
                model_kind = "unknown"
        else:
            kind = model_kind = "unknown"
        fills.append({"bar": order["createTime"] // 1000 // BAR * BAR, "symbol": order["symbol"],
                      "kind": kind, "model_kind": model_kind, "logical_id": logical_id,
                      "order_id": str(order["orderId"]), "contracts": vol, "price": price,
                      "usdt": vol * size * price})
    return sorted(fills, key=lambda f: (f["bar"], f["symbol"], f["model_kind"], f["order_id"]))


def _relative(a, b):
    return abs(D(a) - D(b)) / abs(D(b)) if D(b) else abs(D(a))


def _ceil_tick_removing_float_noise(price: D, tick: D) -> D:
    scaled = price / tick
    nearest = scaled.to_integral_value()
    if abs(scaled - nearest) <= D("1e-8"):
        scaled = nearest
    return scaled.to_integral_value(rounding=ROUND_CEILING) * tick


def _reference_occupancy(inputs, hybrid):
    """Prescribed HYBRID position trace; labels omitted candidate identities."""
    candidates = defaultdict(list)
    for c in inputs["candidates"]:
        candidates[c.entry_ts].append(c)
    gates = {(r["symbol"], _ts(r["time"])): r["action"] for r in hybrid["gate_decisions.csv"]}
    entries = {(r["symbol"], _ts(r["time"])): D(r["notional"]) for r in hybrid["entries.csv"]}
    exits = defaultdict(list)
    for row in hybrid["exits.csv"]:
        exits[_ts(row["exit_time"])].append(row)
    active, capacity, duplicate, unexpected = {}, set(), set(), set()

    def close(row):
        symbol = row["symbol"]
        remaining = active[symbol] - D(row["notional"])
        if remaining <= D("0.001"):
            active.pop(symbol, None)
        else:
            active[symbol] = remaining

    for t in sorted(set(candidates) | set(exits)):
        for row in exits[t]:
            if row["kind"] != "normal_exit":
                close(row)
        for c in candidates[t]:
            key = (c.symbol, c.entry_ts)
            action = gates.get(key)
            if action == "ADMIT":
                active[c.symbol] = entries[key]
            elif action is None:
                if c.symbol in active:
                    duplicate.add(key)
                elif len(active) >= 4:
                    capacity.add(key)
                else:
                    unexpected.add(key)
        for row in exits[t]:
            if row["kind"] == "normal_exit":
                close(row)
    return {"capacity": capacity, "duplicate": duplicate, "unexpected": unexpected,
            "open_symbols": set(active)}


def compare(inputs, venue, result, ledger, hybrid, *, end=END):
    """Application ledger vs HYBRID: decisions exact, quantities measured."""
    specs = inputs["specs"]
    hybrid = {name: [r for r in rows if _ts(r.get("time") or r.get("exit_time")) <= end]
              if name not in ("metrics.csv", "monthly_equity.csv") else rows
              for name, rows in hybrid.items()}
    metrics = hybrid["metrics.csv"][0]
    lots = {(r["symbol"], _ts(r["time"]), r["kind"]): r
            for r in hybrid["current_lot_child_orders.csv"]}
    fills = application_fills(venue, ledger)
    counts, timeline, quantity_details = Counter(), [], []
    worst = {"entry_quantity": D(0), "exit_quantity": D(0), "exit_price_ticks": D(0),
             "passthrough_exit_quantity": D(0)}

    def miss(kind, key, detail=""):
        counts[kind] += 1
        timeline.append((key[1], f"{kind} {key[0]} {detail}"))

    # All 146 candidate decisions, including candidates omitted from the gate CSV.
    occupancy = _reference_occupancy(inputs, hybrid)
    candidates = {c.signal_id: c for c in inputs["candidates"]}
    gates = {(r["symbol"], _ts(r["time"])): r["action"] for r in hybrid["gate_decisions.csv"]}
    app_entries = {(f["symbol"], f["bar"]) for f in fills if f["kind"] == "entry"}
    app_skips = {(candidates[s].symbol, candidates[s].entry_ts)
                 for s, r in result.rejections.items() if r.action == "SKIP"}
    app_rejects = {(candidates[s].symbol, candidates[s].entry_ts)
                   for s, r in result.rejections.items() if r.action == "REJECT"}
    for c in candidates.values():
        key = (c.symbol, c.entry_ts)
        expected = gates.get(key, "REJECT")
        actual = "ADMIT" if key in app_entries else "SKIP" if key in app_skips else \
            "REJECT" if key in app_rejects else "MISSING"
        if actual != expected:
            miss("candidate_decision_differs", key, f"{actual} vs {expected}")
    if occupancy["unexpected"]:
        for key in occupancy["unexpected"]:
            miss("reference_occupancy_unexplained", key)

    # Entries: the same (symbol, bar) decisions; contracts (spec symbols) or
    # notional (pass-through symbols) measured against HYBRID.
    hybrid_entries = {(e["symbol"], _ts(e["time"])): e for e in hybrid["entries.csv"]}
    entries = defaultdict(lambda: [D(0), D(0)])
    for f in fills:
        if f["kind"] == "entry":
            entries[(f["symbol"], f["bar"])][0] += f["contracts"]
            entries[(f["symbol"], f["bar"])][1] += f["usdt"]
    for key in sorted(set(hybrid_entries) | set(entries), key=lambda k: k[1]):
        if key not in entries:
            miss("entry_missing_in_application", key)
            continue
        if key not in hybrid_entries:
            miss("entry_not_in_hybrid", key)
            continue
        contracts, usdt = entries[key]
        lot = lots.get((key[0], key[1], "entry"))
        app_q, ref_q = (contracts, D(lot["qty_contracts"])) if key[0] in specs and lot \
            else (usdt, D(hybrid_entries[key]["notional"]))
        if lot:
            candidate = next(c for c in candidates.values()
                             if (c.symbol, c.entry_ts) == key)
            logical = next(p for p in ledger["logical"] if p["signal_id"] == candidate.signal_id)
            app_children = sum(1 for c in ledger["children"]
                               if c["logical_id"] == logical["logical_id"] and c["purpose"] == "ENTRY")
            if app_children != int(lot["children"]):
                miss("entry_child_count_differs", key,
                     f"{app_children} vs {lot['children']}")
        if app_q != ref_q:
            relative = _relative(app_q, ref_q)
            miss("entry_quantity_differs", key, f"{app_q} vs {ref_q}")
            quantity_details.append({"kind": "entry", "symbol": key[0], "bar": key[1],
                                     "application": app_q, "hybrid": ref_q,
                                     "relative": relative})
            worst["entry_quantity"] = max(worst["entry_quantity"], relative)

    # Exits: one-to-one normal/delayed/trim event identity, quantity and price.
    hybrid_exits, app_exits = defaultdict(list), defaultdict(list)
    for f in hybrid["fills.csv"]:
        if f["kind"] != "entry":
            hybrid_exits[(f["symbol"], _ts(f["time"]), f["kind"])].append(f)
    for f in fills:
        if f["kind"] != "entry":
            app_exits[(f["symbol"], f["bar"], f["model_kind"])].append(f)
    for key in sorted(set(hybrid_exits) | set(app_exits), key=lambda k: (k[1], k[0], k[2])):
        h, a = hybrid_exits.get(key, []), app_exits.get(key, [])
        if not a:
            miss("exit_missing_in_application", key, key[2])
            continue
        if not h:
            miss("exit_not_in_hybrid", key, str([x["model_kind"] for x in a]))
            continue
        if key[0] in specs:
            app_q = sum((x["contracts"] for x in a), D(0))
            ref_q = sum((D(x["current_contract_units"]) for x in h), D(0))
            tick = D(str(specs[key[0]]["priceUnit"]))
        else:
            app_q = sum((x["usdt"] for x in a), D(0))
            ref_q = sum((D(x["filled_usdt"]) for x in h), D(0))
            tick = venue.contracts[key[0]].price_unit
            worst["passthrough_exit_quantity"] = max(
                worst["passthrough_exit_quantity"], _relative(app_q, ref_q))
        if app_q != ref_q:
            relative = _relative(app_q, ref_q)
            miss("exit_quantity_differs", key, f"{key[2]} {app_q} vs {ref_q}")
            quantity_details.append({"kind": key[2], "symbol": key[0], "bar": key[1],
                                     "application": app_q, "hybrid": ref_q,
                                     "relative": relative,
                                     "application_orders": [x["order_id"] for x in a]})
            worst["exit_quantity"] = max(worst["exit_quantity"], relative)
        reference_children = sum(int(x["modeled_child_orders"] or 0) for x in h)
        if all(x["modeled_child_orders"] for x in h) and len(a) != reference_children:
            miss("exit_child_count_differs", key,
                 f"{len(a)} vs {reference_children}")
        for x in a:
            ticks = min(abs(x["price"] - D(y["price"])) for y in h) / tick
            worst["exit_price_ticks"] = max(worst["exit_price_ticks"], ticks)

    # Exact venue-tick-aware expectations for symbols with pinned real specs.
    # Start with actual admitted integer inventory, then carry EXPECTED (not
    # application) residuals through each normal/delayed sequence.
    expected_remaining = {p["logical_id"]: D(p["filled_contracts"]) for p in ledger["logical"]}
    snapshots = {s["t"]: s for s in result.equity_snapshots}
    tick_quantity_errors, tick_price_errors = [], []
    for key in sorted(app_exits, key=lambda k: (k[1], k[0], k[2])):
        symbol, at, kind = key
        if symbol not in specs or key not in hybrid_exits:
            continue
        rows = app_exits[key]
        ids = {r["logical_id"] for r in rows}
        if len(ids) != 1 or None in ids:
            continue                         # already a hard identity mismatch above
        logical_id = ids.pop()
        reference = hybrid_exits[key][0]
        spec = specs[symbol]
        size, step = D(str(spec["contractSize"])), D(str(spec["volUnit"]))
        minimum, tick = D(str(spec["minVol"])), D(str(spec["priceUnit"]))
        reference_price = D(reference["price"])
        expected_price = reference_price
        if kind == "normal_exit":
            bar = snapshots[at]["bars"][symbol]
            open_price = bar[0]
            if reference_price != open_price or any(r["price"] != open_price for r in rows):
                expected_price = _ceil_tick_removing_float_noise(reference_price, tick)
        available_units = int((expected_remaining[logical_id] / step).to_integral_value(
            rounding=ROUND_FLOOR))
        unit_notional = step * size * expected_price
        full_marked = unit_notional * available_units
        requested_marked = D(reference["desired_usdt"]) if kind == "trim" else full_marked
        quota_total = D(reference["quota_total_usdt"])
        used_before = D(reference["quota_used_usdt"]) - D(reference["filled_usdt"])
        free = max(D(0), quota_total - used_before)
        request_full = requested_marked >= full_marked - D("1e-8")
        if request_full and free + D("1e-8") >= full_marked:
            take_units = available_units
        else:
            cash_cap = min(free, requested_marked)
            take_units = min(available_units, int((cash_cap / unit_notional).to_integral_value(
                rounding=ROUND_FLOOR)))
            if take_units < available_units and unit_notional * (take_units + 1) \
                    <= cash_cap + D("1e-8"):
                take_units += 1
        min_units = int((minimum / step).to_integral_value(rounding=ROUND_CEILING))
        if 0 < take_units < available_units and available_units - take_units < min_units:
            adjusted = available_units - min_units
            take_units = adjusted if adjusted >= min_units else 0
        expected_q = step * take_units
        actual_q = sum((r["contracts"] for r in rows), D(0))
        if actual_q != expected_q:
            tick_quantity_errors.append({"symbol": symbol, "bar": at, "kind": kind,
                                         "application": actual_q, "tick_aware_expected": expected_q})
        for row in rows:
            if row["price"] != expected_price:
                tick_price_errors.append({"symbol": symbol, "bar": at, "kind": kind,
                                          "application": row["price"], "expected": expected_price})
        expected_remaining[logical_id] = step * (available_units - take_units)

    entry_equity = {(r["symbol"], r["t"] // BAR * BAR): r["equity_before"]
                    for r in result.reports if r["status"] == "V40_APP_ENTRY_OPENED"}
    drifts = [(key[1], key[0], entry_equity[key] - D(e["equity_at_entry"]),
               _relative(entry_equity[key], e["equity_at_entry"]))
              for key, e in sorted(hybrid_entries.items(), key=lambda kv: kv[0][1])
              if key in entry_equity]
    funding = sum((D(str(r["funding"])) for r in venue.funding), D(0))
    trims = sum(1 for r in result.reports for e in r["events"] if "RISK_TRIM" in e)
    trim_bars = sum(1 for r in result.reports
                    if r["trim_required_usdt"] is not None and D(r["trim_required_usdt"]) > 0)
    stop_fills = ledger["native_stop_fills"]
    logical_by_id = {p["logical_id"]: p for p in ledger["logical"]}
    reference_partial = {
        (r["symbol"], _ts(r["exit_time"]), r["kind"])
        for r in hybrid["exits.csv"] if r["reason"].endswith("_partial")
    }
    application_partial = set()
    for key, rows in app_exits.items():
        ids = {r["logical_id"] for r in rows}
        if len(ids) != 1 or None in ids:
            miss("exit_logical_identity_unverified", key)
            continue
        logical_id = ids.pop()
        later = any(r["logical_id"] == logical_id and r["bar"] > key[1]
                    for r in fills if r["kind"] != "entry")
        if later or logical_by_id[logical_id]["state"] != "CLOSED":
            application_partial.add(key)
    for key in sorted(reference_partial | application_partial, key=lambda k: (k[1], k[0], k[2])):
        if key not in application_partial:
            miss("partial_exit_missing_in_application", key)
        elif key not in reference_partial:
            miss("partial_exit_not_in_hybrid", key)
    reference_delayed_origins = {(r["symbol"], r["entry_time"])
                                 for r in hybrid["exits.csv"] if r["kind"] == "delayed_exit"}
    reference_delayed_completed = 0
    for symbol, entry_time in reference_delayed_origins:
        entry = next(e for (s, _t), e in hybrid_entries.items()
                     if s == symbol and e["time"] == entry_time)
        remaining = D(entry["notional"]) - sum((D(r["notional"]) for r in hybrid["exits.csv"]
                    if r["symbol"] == symbol and r["entry_time"] == entry_time), D(0))
        reference_delayed_completed += remaining <= D("0.001")
    application_delayed_ids = {r["logical_id"] for rows in app_exits.values() for r in rows
                               if r["model_kind"] == "delayed_exit"}
    application_delayed_completed = sum(
        logical_by_id[logical_id]["state"] == "CLOSED" for logical_id in application_delayed_ids)
    delays = []
    for logical_id in application_delayed_ids:
        normal_bar = logical_by_id[logical_id]["normal_exit_bar_ts"]
        last_delayed = max(r["bar"] for rows in app_exits.values() for r in rows
                           if r["logical_id"] == logical_id and r["model_kind"] == "delayed_exit")
        delays.append((last_delayed - normal_bar) // BAR)
    application_max_delay = max(delays, default=0)

    # Open positions and their exact remaining entry-denominated inventory.
    reference_open, reference_open_quantities = {}, {}
    exit_rows_by_event = {(r["symbol"], _ts(r["exit_time"]), r["kind"]): r
                          for r in hybrid["exits.csv"]}
    for key, entry in hybrid_entries.items():
        exits = [r for r in hybrid["exits.csv"]
                 if r["symbol"] == key[0] and r["entry_time"] == entry["time"]]
        remaining = D(entry["notional"]) - sum((D(r["notional"]) for r in exits), D(0))
        if remaining <= D("0.001"):
            continue
        reference_open[key[0]] = key
        if key[0] in specs:
            lot = lots.get((key[0], key[1], "entry"))
            units = D(lot["qty_contracts"])
            for r in exits:
                event = (r["symbol"], _ts(r["exit_time"]), r["kind"])
                fill = next(f for f in hybrid_exits[event]
                            if exit_rows_by_event[event]["entry_time"] == entry["time"])
                units -= D(fill["current_contract_units"])
            reference_open_quantities[key[0]] = units
        else:
            reference_open_quantities[key[0]] = remaining
    application_open = {p.symbol: p for p in venue.positions.values()}
    for symbol in sorted(set(reference_open) | set(application_open)):
        key = reference_open.get(symbol, (symbol, application_open[symbol].created_ms // 1000
                                          if symbol in application_open else 0))
        if symbol not in reference_open:
            miss("open_position_not_in_hybrid", key)
        elif symbol not in application_open:
            miss("open_position_missing_in_application", key)
        else:
            position = application_open[symbol]
            size = venue.contracts[symbol].contract_size
            app_q = position.hold_vol if symbol in specs else \
                position.hold_vol * size * position.hold_avg_price
            ref_q = reference_open_quantities[symbol]
            if app_q != ref_q:
                miss("open_position_quantity_differs", key, f"{app_q} vs {ref_q}")

    reference_months = {r["month"]: D(r["last_observed_equity"])
                        for r in hybrid["monthly_equity.csv"]}
    month_differences = []
    for month in sorted(set(reference_months) | set(result.monthly_equity)):
        if month not in reference_months or month not in result.monthly_equity:
            counts["monthly_equity_identity_differs"] += 1
            continue
        relative = _relative(result.monthly_equity[month], reference_months[month])
        month_differences.append((month, result.monthly_equity[month] - reference_months[month],
                                  relative))
    fee_and_slippage = sum((f["usdt"] * FEE_AND_SLIPPAGE for f in fills), D(0))
    native_positive = sum(1 for f in fills if f["kind"] == "native_stop")
    journaled_positive = sum(1 for r in stop_fills if r["filled_contracts"] > 0)
    if native_positive != journaled_positive:
        counts["native_fill_journal_identity_differs"] += 1
    return {
        "scenario": "V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID capital 2000",
        "window": [datetime.fromtimestamp(START, timezone.utc).isoformat(),
                   datetime.fromtimestamp(end, timezone.utc).isoformat()],
        "bars_driven": result.bars, "application_cycles": result.cycles,
        "seconds": round(result.seconds), "halted": result.halted,
        "statuses": dict(Counter(r["status"] for r in result.reports)),
        "candidate_decisions": {
            "candidates": len(candidates), "entries": len(app_entries),
            "vol30_skips": len(app_skips), "capacity_rejections": len(occupancy["capacity"]),
            "duplicate_rejections": len(occupancy["duplicate"]),
            "unexplained_reference_rejections": len(occupancy["unexpected"]),
        },
        "entries": {"application": len(entries), "hybrid": len(hybrid_entries)},
        "closed_positions": {
            "application": sum(p["state"] == "CLOSED" for p in ledger["logical"]),
            "hybrid": int(metrics["closed"]),
        },
        "exit_bars": {"application": len(app_exits), "hybrid": len(hybrid_exits)},
        "partial_exits": {"application": len(application_partial),
                          "hybrid": int(metrics["partial_exits"])},
        "delayed_exits": {
            "application_completed": application_delayed_completed,
            "hybrid_completed": int(metrics["completed_delayed_exits"]),
            "application_max_delay_bars": application_max_delay,
            "hybrid_max_delay_bars": int(metrics["max_exit_delay_bars"]),
            "application_pending": sum(p["state"] == "CLOSING" for p in ledger["logical"]),
            "hybrid_pending": int(metrics["pending_mandatory_exits"]),
        },
        "fills_by_kind": dict(Counter(f["kind"] for f in fills)),
        "native_stop_fills_journaled": {
            "rows": len(stop_fills),
            "filled": sum(1 for r in stop_fills if r["filled_contracts"] > 0)},
        "bar_liquidity_overspend_by_application": [list(map(str, o)) for o in venue.overspend],
        "funding": {"application_usdt": str(funding), "hybrid_usdt": metrics["funding_net"],
                    "relative_difference": str(_relative(funding, metrics["funding_net"])),
                    "application_events": len(venue.funding),
                    "hybrid_events": int(metrics["funding_events"]),
                    "persisted_settlements": len(ledger["funding"])},
        "trims": {"application_executed": trims, "application_bars_requiring": trim_bars,
                  "hybrid": int(metrics["trim_actions"])},
        "final_equity": {"application": str(result.final_equity),
                         "hybrid": metrics["final_equity"],
                         "relative_difference": str(_relative(result.final_equity,
                                                              metrics["final_equity"]))},
        "return_multiple": {"application": str(result.final_equity / CAPITAL),
                            "hybrid": metrics["multiple"]},
        "fee_and_slippage": {"application": str(fee_and_slippage),
                             "hybrid": metrics["fee_and_slip"],
                             "relative_difference": str(_relative(
                                 fee_and_slippage, metrics["fee_and_slip"]))},
        "monthly_equity": {
            "application_months": len(result.monthly_equity),
            "hybrid_months": len(reference_months),
            "worst_relative_difference": str(max((d[2] for d in month_differences), default=D(0))),
            "worst_absolute_difference": str(max((abs(d[1]) for d in month_differences), default=D(0))),
            "first_differences": [(m, str(delta)) for m, delta, _r in month_differences
                                  if abs(delta) > D("0.000001")][:5],
        },
        "drawdown": {
            "application_high_pct": str(result.max_high_dd_pct),
            "hybrid_high_pct": metrics["high_envelope_dd_pct"],
            "application_close_pct": str(result.max_close_dd_pct),
            "hybrid_close_pct": metrics["close_dd_pct"],
        },
        "open_at_end": {"application": sorted(application_open),
                        "hybrid": sorted(reference_open),
                        "hybrid_count": int(metrics["open_positions"])},
        "decision_mismatches": {k: v for k, v in counts.items()
                                if not k.endswith("_quantity_differs")},
        "quantity_differences": {k: v for k, v in counts.items()
                                 if k.endswith("_quantity_differs")},
        "quantity_difference_details": [
            {**d, "bar": datetime.fromtimestamp(d["bar"], timezone.utc).isoformat()}
            for d in sorted(quantity_details, key=lambda d: d["relative"], reverse=True)],
        "worst_relative": {k: str(v) for k, v in worst.items()},
        "tick_aware_known_exits": {
            "quantity_mismatches": len(tick_quantity_errors),
            "price_mismatches": len(tick_price_errors),
            "quantity_details": [{**d, "bar": datetime.fromtimestamp(
                d["bar"], timezone.utc).isoformat()} for d in tick_quantity_errors],
            "price_details": [{**d, "bar": datetime.fromtimestamp(
                d["bar"], timezone.utc).isoformat()} for d in tick_price_errors],
        },
        "entry_equity_worst_relative_drift": str(max((d[3] for d in drifts), default=D(0))),
        "entry_equity_first_drifts": [
            f"{datetime.fromtimestamp(t, timezone.utc).isoformat()} {s} {d}"
            for t, s, d, _r in drifts if abs(d) > D("0.000001")][:5],
        "first_differences": [f"{datetime.fromtimestamp(t, timezone.utc).isoformat()} {m}"
                              for t, m in sorted(timeline)[:10]],
    }


def test_tick_ceiling_snaps_only_csv_float_noise():
    assert _ceil_tick_removing_float_noise(
        D("0.04791700000000001"), D("0.000001")) == D("0.047917")
    assert _ceil_tick_removing_float_noise(
        D("0.01402215"), D("0.00001")) == D("0.01403")


@pytest.mark.asyncio
async def test_application_replays_frozen_hybrid_history(monkeypatch):
    if not evidence_available():
        pytest.skip("pinned V40 historical evidence is local-only (never uploaded)")
    if os.environ.get("T100_V40_APP_HISTORICAL_REPLAY") != "yes":
        pytest.skip("long application replay: set T100_V40_APP_HISTORICAL_REPLAY=yes")
    certify_in_test_only(monkeypatch)
    hybrid = load_hybrid()
    end = int(os.environ.get("T100_V40_APP_REPLAY_END") or END)
    inputs, venue, result, ledger = await run_replay(end=end)
    summary = compare(inputs, venue, result, ledger, hybrid, end=end)
    summary["controls"] = {
        "real_exchange_orders_sent": 0, "live_authorization": False,
        "historical_venue_executable_certified": False,
        "production_infrastructure_modified": False,
    }
    if EVIDENCE_OUT:
        Path(EVIDENCE_OUT).write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps(summary, indent=2, default=str))
    # Decisions: identical to HYBRID.
    assert result.halted is None, result.halted
    assert summary["decision_mismatches"] == {}
    assert summary["candidate_decisions"] == {
        "candidates": 146, "entries": 108, "vol30_skips": 24,
        "capacity_rejections": 12, "duplicate_rejections": 2,
        "unexplained_reference_rejections": 0,
    }
    assert summary["entries"]["application"] == summary["entries"]["hybrid"]
    assert summary["closed_positions"] == {"application": 105, "hybrid": 105}
    assert summary["exit_bars"] == {"application": 128, "hybrid": 128}
    assert summary["partial_exits"] == {"application": 23, "hybrid": 23}
    assert summary["delayed_exits"] == {
        "application_completed": 16, "hybrid_completed": 16,
        "application_max_delay_bars": 3, "hybrid_max_delay_bars": 3,
        "application_pending": 0, "hybrid_pending": 0,
    }
    assert summary["funding"]["application_events"] == summary["funding"]["hybrid_events"]
    assert summary["funding"]["persisted_settlements"] == summary["funding"]["application_events"]
    assert summary["trims"] == {"application_executed": 0, "application_bars_requiring": 0,
                                "hybrid": 0}
    assert summary["open_at_end"]["application"] == summary["open_at_end"]["hybrid"]
    assert len(summary["open_at_end"]["application"]) == summary["open_at_end"]["hybrid_count"]
    # Native stop fills share the bar quota: the application never spent a
    # (symbol, bar) budget a native stop had already consumed.
    assert venue.overspend == []
    # Prices: every exit within one venue tick of the frozen trigger/open.
    assert D(summary["worst_relative"]["exit_price_ticks"]) <= 1
    # Quantities and money: tick-rounded stop levels move equity by cents,
    # which can move a floored integer lot by a few contracts.
    assert D(summary["entry_equity_worst_relative_drift"]) < D("0.001")
    assert D(summary["worst_relative"]["entry_quantity"]) < D("0.001")
    # Known contracts are exact against the independent venue-tick-aware
    # expectation; no aggregate 0.1% tolerance is applied to them. HYBRID
    # pass-through symbols retain the original raw-reference bound.
    assert summary["tick_aware_known_exits"]["quantity_mismatches"] == 0
    assert summary["tick_aware_known_exits"]["price_mismatches"] == 0
    assert D(summary["worst_relative"]["passthrough_exit_quantity"]) < D("0.001")
    assert D(summary["funding"]["relative_difference"]) < D("0.001")
    assert D(summary["fee_and_slippage"]["relative_difference"]) < D("0.001")
    assert D(summary["monthly_equity"]["worst_relative_difference"]) < D("0.001")
    assert abs(D(summary["drawdown"]["application_high_pct"])
               - D(summary["drawdown"]["hybrid_high_pct"])) < D("0.1")
    assert abs(D(summary["drawdown"]["application_close_pct"])
               - D(summary["drawdown"]["hybrid_close_pct"])) < D("0.1")
    assert D(summary["final_equity"]["relative_difference"]) < D("0.001")
