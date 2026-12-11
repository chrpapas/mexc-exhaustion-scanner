"""Application-level chronological replay of the frozen HYBRID history (TEST ONLY).

Drives the REAL ``V40PortfolioApplication`` (isolated PostgreSQL, separated
roles, the application's own signed MEXC client) bar by bar through the frozen
146-candidate history of ``V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID`` at capital
2000, and records what the application actually decided and executed so that
it can be compared with the pinned HYBRID outputs.

Inputs are the frozen INPUTS only (never the HYBRID outputs):
* candidates and their prior-49 bars from the pinned parity archive;
* Min30 candles and funding rates from the local historical SQLite snapshots
  (read immutable), written into PostgreSQL as the scanner would write them;
* the pinned current contract-spec snapshot (symbols without a current spec,
  which HYBRID passes through with V32 continuous quantities, are listed with
  a synthetic micro-lot contract so integer lots approximate that quantity).

The isolated venue is configured with the frozen model's ENVIRONMENT
conventions, each one an input rather than an application decision:
* entries fill at the candidate's reference price, other fills at the bar
  open (gap) or at the native stop level (intrabar), as ``open_worst``;
* fee = 0.08 % + 100 bps of filled value (frozen fee and slippage);
* a shared per-(symbol, bar) liquidity budget of 5 % of the prior bar's
  turnover: native stop fills are capped by what is left of it (this is how
  HYBRID partial exits arise); application orders are never capped but any
  application fill beyond it is recorded as an overspend (a parity failure);
* funding settles at the prior close for positions entered before the
  settlement; the mark of a position entered in the current bar is its entry.

Per bar ``t`` (only bars with an open position or a candidate):
  1. candles up to ``t-1`` and Stage2 rows of bar ``t`` are written;
  2. funding of bar ``t`` settles and prices move to the open of ``t``;
  3. application cycles at ``t+25 s`` perform opening risk/delayed/trims and
     all admissions; only then do stops crossed by the open trigger at the open;
  4. stops crossed by the bar high trigger at their level;
  5. if any stop fired in bar ``t``: one more application cycle at ``t+600 s``
     (same bar, Stage2 still visible) - the shared-quota and late-admission
     probe;
  6. marks move to the close of ``t``.
No network, no real orders, no credentials.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_FLOOR
from decimal import Decimal as D
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from tests.v40_isolated_venue import (
    CLOSE_SHORT,
    STOP_UNTRIGGERED,
    Contract,
    IsolatedMexcVenue,
)

ROOT = Path(__file__).resolve().parents[1]
HYBRID = "V32_VOL30_SKIP_H4_S100_CAP5_V39_HYBRID"
BAR = 1800
START = int(datetime.fromisoformat("2023-02-03T02:30:00+00:00").timestamp())
END = int(datetime.fromisoformat("2026-09-25T08:30:00+00:00").timestamp())
CAPITAL = D(2000)
FEE_AND_SLIPPAGE = D("0.0008") + D(100) / D(10000)
TURNOVER_FRACTION = D("0.05")
EPS = D("0.00000001")

ARCHIVE = Path(os.environ.get("T100_V40_PARITY_ARCHIVE", "~/v40_parity_for_live.zip")).expanduser()
DATA_ROOT = Path(os.environ.get("T100_V40_HISTORICAL_DATA_ROOT",
                                "/Volumes/The BOX/trader-backtest"))
CAPITAL_2000 = Path(os.environ.get("T100_V40_CAPITAL_2000_EVIDENCE",
                                   str(DATA_ROOT / "t100-v40-capital-2000")))
SPEC_SNAPSHOT = DATA_ROOT / "t100-cross-margin-solvency-v36/mexc_current_public_contract_specs.json"
CANDLE_DB = DATA_ROOT / "historical-market-data-min30-v1/historical-market-data-min30-v1.sqlite"
FUNDING_DB = DATA_ROOT / "mexc-certification-cache-v1.sqlite"


def evidence_available() -> bool:
    return all(p.exists() for p in (ARCHIVE, CAPITAL_2000, SPEC_SNAPSHOT, CANDLE_DB, FUNDING_DB))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _immutable(path: Path) -> sqlite3.Connection:
    path = path.resolve()
    if Path(str(path) + "-journal").exists():
        raise RuntimeError("HISTORICAL_SQLITE_PENDING_JOURNAL")
    wal = Path(str(path) + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise RuntimeError("HISTORICAL_SQLITE_PENDING_WAL")
    conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    conn.execute("PRAGMA query_only=ON")
    return conn


# ----------------------------------------------------------------------
# Frozen inputs and pinned outputs
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class Candidate:
    signal_id: int
    symbol: str
    entry_ts: int
    reference_price: D
    stage1_atr7_pct: float
    episode_id: int


def load_inputs() -> dict[str, Any]:
    from app.t100_v40_frozen_replay_identity import verify_original_v40_archive

    verify_original_v40_archive(ARCHIVE)
    with ZipFile(ARCHIVE) as z:
        def rows(name: str) -> list[dict[str, str]]:
            return list(csv.DictReader(io.StringIO(z.read(name).decode("utf-8-sig"))))
        raw = rows("candidates.csv")
        prior = rows("prior49_bars.csv")
    candidates = [
        Candidate(i + 1, r["symbol"], int(r["entry_ts"]), D(r["entry_reference_price"]),
                  float(r["stage1_atr7_pct"]), int(r["episode_id"]))
        for i, r in enumerate(raw)
    ]
    archived_prior: dict[tuple[str, int], list[dict[str, str]]] = defaultdict(list)
    for bar in prior:
        archived_prior[(bar["signal_symbol"], int(bar["admission_ts"]))].append(bar)
    manifest = json.loads((ROOT / "docs/V40_SOURCE_MANIFEST.json").read_text())
    pin = manifest["relocated_historical_data"]["contract_specs"]
    snapshot = json.loads(SPEC_SNAPSHOT.read_text())
    if (
        snapshot.get("NOT_HISTORICAL") is not True or snapshot["fetched_at_utc"] != pin["asof"]
        or len(snapshot["specifications"]) != pin["known_contracts"]
        or snapshot["missing_symbols"] != pin["missing_symbols"]
    ):
        raise RuntimeError("CONTRACT_SPEC_SNAPSHOT_PIN_MISMATCH")
    return {"candidates": candidates, "prior": archived_prior,
            "specs": snapshot["specifications"]}


def load_hybrid() -> dict[str, Any]:
    """Pinned HYBRID outputs (hash-checked) - comparison only, never input."""
    manifest = json.loads((ROOT / "docs/V40_SOURCE_MANIFEST.json").read_text())
    pinned = manifest["relocated_historical_data"]["v40_capital_2000_output"]
    provenance = json.loads((ROOT / "docs/evidence/issue-14/provenance.json").read_text())
    pins = {name: pinned[name] for name in ("entries.csv", "exits.csv", "fills.csv",
                                            "gate_decisions.csv", "metrics.csv")}
    for name in ("current_lot_child_orders.csv", "monthly_equity.csv"):
        pins[name] = provenance["fresh_replay_output_sha256"]["fresh_baseline"][name]
    out: dict[str, Any] = {}
    for name, digest in pins.items():
        if _sha256(CAPITAL_2000 / name) != digest:
            raise RuntimeError("HYBRID_OUTPUT_HASH_DRIFT " + name)
        with (CAPITAL_2000 / name).open(newline="") as handle:
            out[name] = [r for r in csv.DictReader(handle) if r["scenario"] == HYBRID]
    return out


# ----------------------------------------------------------------------
# Replay venue: isolated venue + frozen liquidity/price conventions
# ----------------------------------------------------------------------
class ReplayVenue(IsolatedMexcVenue):
    def __init__(self, *, clock: dict[str, float], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.clock = clock
        self.budget: dict[str, D] = {}
        self.used: dict[str, D] = {}
        self.capping = False
        self.overspend: list[tuple[int, str, str]] = []
        self.stop_fills: list[dict[str, Any]] = []

    def now_ms(self) -> int:
        return int(self.clock["now"] * 1000)

    def begin_bar(self, symbol: str, *, quota: D) -> None:
        self.budget[symbol] = quota
        self.used[symbol] = D(0)

    def quote(self, symbol: str, *, bid: D, ask: D, fair: D) -> None:
        book = self.books[symbol]
        book.bids = [[D(bid), D("1e30")]]
        book.asks = [[D(ask), D("1e30")]]
        book.version += 1
        self.last[symbol] = self.fair[symbol] = D(fair)

    def _walk(self, symbol: str, side_levels: list[list[D]], vol: D,
              reference: D, *, buy: bool) -> tuple[D, D]:
        contract = self.contracts[symbol]
        price = side_levels[0][0]
        unit_value = contract.contract_size * price
        left = self.budget.get(symbol, D(0)) - self.used.get(symbol, D(0))
        if self.capping:
            units = ((max(D(0), left) + EPS) / (unit_value * contract.vol_unit)
                     ).to_integral_value(rounding=ROUND_FLOOR)
            filled = min(vol, units * contract.vol_unit)
        else:
            filled = vol
            if filled * unit_value > left + D("0.000001"):
                self.overspend.append((int(self.clock["now"]), symbol,
                                       str(filled * unit_value - left)))
        self.used[symbol] = self.used.get(symbol, D(0)) + filled * unit_value
        return filled, filled * price

    def trigger_crossed(self, symbol: str, level_price: D, *, at_open: bool) -> int:
        """Fire every untriggered stop of ``symbol`` at or below ``level_price``.

        At the open the fill is the open (gap); intrabar it is the stop level.
        Fills are capped by the remaining shared bar liquidity."""
        fired = 0
        for stop in sorted(self.stops.values(), key=lambda s: s["id"]):
            if stop["symbol"] != symbol or stop["state"] != STOP_UNTRIGGERED:
                continue
            level = D(str(stop["stopLossPrice"]))
            if level > level_price:
                continue
            fill = level_price if at_open else level
            self.books[symbol].asks = [[fill, D("1e30")]]
            self.capping = True
            try:
                self._trigger_stop(stop, fill)
            finally:
                self.capping = False
            order = self.orders.get(int(stop["placeOrderId"] or 0))
            self.stop_fills.append({
                "time": int(self.clock["now"]), "symbol": symbol, "price": fill,
                "contracts": D(str(order["dealVol"])) if order else D(0),
                "stop_id": stop["id"],
            })
            fired += 1
        return fired

    def close_orders(self) -> list[dict[str, Any]]:
        return [o for o in self.orders.values() if o["side"] == CLOSE_SHORT]


def _synthetic_contract(symbol: str, price: D) -> Contract:
    """Micro-lot contract for a symbol without a current spec (HYBRID pass-through)."""
    exponent = math.floor(math.log10(float(price)))
    return Contract(
        symbol, contract_size=D(10) ** (-6 - exponent), vol_unit=D(1), min_vol=D(1),
        max_vol=D("1e18"), price_unit=D(10) ** (exponent - 8), max_leverage=20,
    )


def _spec_contract(symbol: str, spec: dict[str, Any]) -> Contract:
    return Contract(
        symbol, contract_size=D(str(spec["contractSize"])), vol_unit=D(str(spec["volUnit"])),
        min_vol=D(str(spec["minVol"])), max_vol=D(str(spec["maxVol"])),
        price_unit=D(str(spec["priceUnit"])), max_leverage=20,
        api_allowed=spec.get("apiAllowed") is True, state=int(spec.get("state", 0)),
    )


# ----------------------------------------------------------------------
# Driver
# ----------------------------------------------------------------------
@dataclass
class ReplayResult:
    reports: list[dict[str, Any]] = field(default_factory=list)
    halted: dict[str, Any] | None = None
    final_equity: D | None = None
    bars: int = 0
    cycles: int = 0
    seconds: float = 0.0
    rejections: dict[int, Any] = field(default_factory=dict)
    monthly_equity: dict[str, D] = field(default_factory=dict)
    peak_equity: D = CAPITAL
    max_close_dd_pct: D = D(0)
    max_high_dd_pct: D = D(0)
    equity_snapshots: list[dict[str, Any]] = field(default_factory=list)


class HistoricalApplicationReplay:
    def __init__(self, *, inputs: dict[str, Any], build_app: Any, venue: ReplayVenue,
                 owner: Any, clock: dict[str, float], start: int = START, end: int = END,
                 log: Any = None) -> None:
        self.inputs, self.build_app, self.venue = inputs, build_app, venue
        self.owner, self.clock = owner, clock
        self.start, self.end = start, end
        self.log = log or (lambda *a: None)
        self.candles = _immutable(CANDLE_DB)
        self.funding_db = _immutable(FUNDING_DB)
        self.inserted: set[tuple[str, int]] = set()
        self.symbols_listed: set[str] = set()
        self.by_ts: dict[int, list[Candidate]] = defaultdict(list)
        for c in inputs["candidates"]:
            if start <= c.entry_ts <= end:
                self.by_ts[c.entry_ts].append(c)
        self.funding = self._funding_events()
        self.entry_bar: dict[str, int] = {}
        self.entry_price: dict[str, D] = {}

    def close(self) -> None:
        self.candles.close()
        self.funding_db.close()

    def _funding_events(self) -> dict[int, list[tuple[str, int, D]]]:
        out: dict[int, list[tuple[str, int, D]]] = defaultdict(list)
        for symbol in sorted({c.symbol for c in self.inputs["candidates"]}):
            for settle, rate in self.funding_db.execute(
                "SELECT settle_ts, rate FROM funding WHERE symbol=? AND settle_ts>=? "
                "AND settle_ts<=? ORDER BY settle_ts", (symbol, self.start, self.end),
            ):
                if not math.isfinite(rate):
                    raise RuntimeError("BAD_FUNDING_RATE")
                apply = (int(settle) + BAR - 1) // BAR * BAR
                out[apply].append((symbol, int(settle), D(repr(float(rate)))))
        return out

    def bar(self, symbol: str, ts: int) -> tuple[D, D, D, D, D] | None:
        row = self.candles.execute(
            "SELECT open, high, low, close, amount FROM candles WHERE symbol=? AND "
            "interval='Min30' AND open_ts=?", (symbol, ts),
        ).fetchone()
        return None if row is None else tuple(D(repr(float(v))) for v in row)  # type: ignore[return-value]

    async def _insert_bars(self, symbol: str, stamps: list[int]) -> None:
        rows = []
        for ts in stamps:
            if (symbol, ts) in self.inserted:
                continue
            bar = self.bar(symbol, ts)
            if bar is None:
                continue                         # absent: the application must notice
            o, h, l, c, a = bar
            rows.append((symbol, datetime.fromtimestamp(ts, UTC),
                         float(o), float(h), float(l), float(c), float(a)))
            self.inserted.add((symbol, ts))
        if rows:
            await self.owner.executemany(
                "INSERT INTO public.candles (symbol, interval, open_time, open, high, low,"
                " close, volume, amount) VALUES ($1,'Min30',$2,$3,$4,$5,$6,1,$7)"
                " ON CONFLICT DO NOTHING", rows,
            )

    async def _list_symbol(self, symbol: str, price: D) -> None:
        if symbol in self.symbols_listed:
            return
        spec = self.inputs["specs"].get(symbol)
        contract = _spec_contract(symbol, spec) if spec else _synthetic_contract(symbol, price)
        self.venue.list_contract(contract, price=price)
        await self.owner.execute("""
            INSERT INTO public.contracts (symbol, base_coin, quote_coin, settle_coin,
              state, is_hidden, api_allowed, metadata, first_seen_at, last_seen_at)
            VALUES ($1, $2, 'USDT', 'USDT', 0, false, true, '{}', now(), now())
            ON CONFLICT DO NOTHING""", symbol, symbol.split("_")[0])
        self.symbols_listed.add(symbol)

    async def _add_signal(self, c: Candidate) -> None:
        from app.t100_200_strategy import STRATEGY_ID

        await self._list_symbol(c.symbol, c.reference_price)
        stamps = [c.entry_ts - BAR * i for i in range(49, 0, -1)]
        await self._insert_bars(c.symbol, stamps)
        archived = self.inputs["prior"][(c.symbol, c.entry_ts)]
        for row in archived:                     # archive prior bars == candle snapshot
            o, h, l, cl, a = self.bar(c.symbol, int(row["open_ts"]))
            if (h, cl, a) != tuple(D(repr(float(row[k]))) for k in ("high", "close", "amount")):
                raise RuntimeError("PRIOR49_ARCHIVE_CANDLE_MISMATCH")
        at = datetime.fromtimestamp(c.entry_ts, UTC)
        await self.owner.execute("""
            INSERT INTO public.t100_p2_signals (id, strategy_id, symbol, p2_at, feature_at,
              entry_price, scanner_risk_tier, physical_episode_seq, stage_no,
              stage1_return_24h, stage1_atr7_pct, stage1_strict365, stage1_eligible,
              t100_tier, eligible_stage2, trade_decision, created_at)
            VALUES ($1,$2,$3,$4,$5,$6,'standard',$7,2,0.15,$8,true,true,$9,true,
                    'accepted',$10)""",
            c.signal_id, STRATEGY_ID, c.symbol, at, at - timedelta(minutes=30),
            float(c.reference_price), c.episode_id, c.stage1_atr7_pct,
            "HIGH_225" if c.stage1_atr7_pct >= 5.7 else "LOW_100",
            at + timedelta(seconds=8))

    def _held(self) -> set[str]:
        return {p.symbol for p in self.venue.positions.values()}

    async def _cycle(self, app: Any, result: ReplayResult, at: int, phase: str) -> Any:
        self.clock["now"] = at
        equity_before = self.venue.equity()
        report = await app.run_cycle()
        result.cycles += 1
        row = {"t": at, "phase": phase, "status": report.status,
               "signal_id": report.signal_id, "symbol": report.symbol,
               "order_contracts": report.order_contracts, "events": list(report.events),
               "trim_required_usdt": report.trim_required_usdt,
               "modeled_notional_usdt": report.modeled_notional_usdt,
               "equity_before": equity_before}
        result.reports.append(row)
        if report.status == "V40_APP_ENTRY_OPENED":
            self.entry_bar[report.symbol] = at // BAR * BAR
            c = next(x for x in self.by_ts[at // BAR * BAR] if x.signal_id == report.signal_id)
            self.entry_price[report.symbol] = c.reference_price
            # Frozen mark of a position entered in this bar: its entry price.
            self.venue.fair[report.symbol] = self.venue.last[report.symbol] = c.reference_price
        if not report.ordinary:
            result.halted = row
        return report

    async def _measure_equity(self, result: ReplayResult) -> None:
        normal_oids = {r["external_oid"] for r in await self.owner.fetch(
            "SELECT external_oid FROM public.t100_v40_child_orders "
            "WHERE exit_kind='normal_exit'")}
        native_order_ids = {int(s["placeOrderId"]) for s in self.venue.stops.values()
                            if s.get("placeOrderId")}
        normal = defaultdict(list)
        for order in self.venue.orders.values():
            if order["side"] != CLOSE_SHORT:
                continue
            if int(order["orderId"]) in native_order_ids or order.get("externalOid") in normal_oids:
                normal[order["createTime"] // 1000 // BAR * BAR].append(order)
        for snapshot in result.equity_snapshots:
            t = snapshot["t"]
            positions = {symbol: (hold, avg) for symbol, hold, avg in snapshot["positions"]}
            prior = snapshot["prior_marks"]
            entries = snapshot["entry_marks"]
            bars = snapshot["bars"]

            def stale(symbol: str) -> D:
                if symbol in prior:
                    return prior[symbol]
                if symbol in entries:
                    return entries[symbol]
                return positions[symbol][1]

            def observed(high: bool) -> D:
                value = snapshot["cash"]
                for symbol, (hold, avg) in positions.items():
                    bar = bars.get(symbol)
                    mark = bar[1] if high and bar is not None else \
                        bar[3] if bar is not None else stale(symbol)
                    if not high:
                        mark = stale(symbol)
                    value += (avg - mark) * hold * self.venue.contracts[symbol].contract_size
                for order in normal[t]:
                    symbol = order["symbol"]
                    bar = bars.get(symbol)
                    mark = bar[1] if high and bar is not None else stale(symbol)
                    quantity = D(str(order["dealVol"]))
                    price = D(str(order["dealAvgPrice"]))
                    fee = sum((D(str(order.get(k) or 0)) for k in ("takerFee", "makerFee")), D(0))
                    value += fee + (price - mark) * quantity * \
                        self.venue.contracts[symbol].contract_size
                return value

            observation = observed(False)
            result.peak_equity = max(result.peak_equity, observation)
            if result.peak_equity > 0:
                result.max_close_dd_pct = min(
                    result.max_close_dd_pct,
                    (observation / result.peak_equity - 1) * 100,
                )
                result.max_high_dd_pct = min(
                    result.max_high_dd_pct,
                    (observed(True) / result.peak_equity - 1) * 100,
                )
            post = snapshot["post_equity"]
            result.peak_equity = max(result.peak_equity, post)
            if result.peak_equity > 0:
                result.max_close_dd_pct = min(
                    result.max_close_dd_pct, (post / result.peak_equity - 1) * 100,
                )

    async def run(self) -> ReplayResult:
        app = self.build_app()
        result = ReplayResult()
        began = time.time()
        t = self.start
        month0 = None
        while t <= self.end:
            month = datetime.fromtimestamp(t, UTC).strftime("%Y-%m")
            if month0 is not None and month != month0:
                result.monthly_equity[month0] = self.venue.equity()
            month0 = month
            held = self._held()
            arriving = self.by_ts.get(t, [])
            if not held and not arriving:
                t += BAR
                continue
            result.bars += 1
            # 1. candles completed up to t-1 for held symbols; Stage2 of bar t.
            for symbol in held:
                await self._insert_bars(symbol, [t - BAR])
            for c in arriving:
                await self._add_signal(c)
            # 2. funding (mark = prior close, set at the end of the prior bar).
            self.clock["now"] = t
            for symbol, settle, rate in self.funding.get(t, []):
                if symbol in held:
                    self.venue.settle_funding(symbol, rate)
            prior_marks = {symbol: self.venue.fair[symbol] for symbol in held}
            entry_marks = {c.symbol: c.reference_price for c in arriving}
            active_symbols = held | set(entry_marks)
            fired = 0
            for symbol in sorted(active_symbols):
                bar = self.bar(symbol, t)
                prior = self.bar(symbol, t - BAR)
                quota = prior[4] * TURNOVER_FRACTION if prior else D(0)
                self.venue.begin_bar(symbol, quota=quota)
                if bar is None:
                    continue
                entry = next((c.reference_price for c in arriving if c.symbol == symbol), bar[0])
                self.venue.quote(symbol, bid=entry, ask=bar[0], fair=bar[0])
            # 3. application at the open, until no further entry is decided.
            for _ in range(12):
                report = await self._cycle(app, result, t + 25, "open")
                if result.halted or report.status not in (
                    "V40_APP_ENTRY_OPENED", "V40_APP_VOL30_SKIP",
                    "V40_APP_FROZEN_ADMISSION_REJECTED",
                    "V40_APP_FROZEN_LOT_UNQUANTIZABLE_REJECTED",
                ):
                    break
            if result.halted:
                break
            # Frozen admission precedes this bar's normal exits at the open.
            for symbol in sorted(held):
                bar = self.bar(symbol, t)
                if bar is not None:
                    fired += self.venue.trigger_crossed(symbol, bar[0], at_open=True)
            # 4. intrabar: stops at or below the bar high fire at their level.
            self.clock["now"] = t + 300
            for symbol in sorted(self._held()):
                bar = self.bar(symbol, t)
                if bar is not None:
                    fired += self.venue.trigger_crossed(symbol, bar[1], at_open=False)
            # 5. same-bar probe after a stop fill.
            if fired:
                await self._cycle(app, result, t + 600, "after_stop")
                if result.halted:
                    break
            # 6. marks to the close.
            for symbol in self._held():
                bar = self.bar(symbol, t)
                if bar is not None:
                    self.venue.fair[symbol] = self.venue.last[symbol] = bar[3]
            result.equity_snapshots.append({
                "t": t, "cash": self.venue.cash,
                "positions": [(p.symbol, p.hold_vol, p.hold_avg_price)
                              for p in self.venue.positions.values()],
                "prior_marks": prior_marks, "entry_marks": entry_marks,
                "bars": {symbol: self.bar(symbol, t) for symbol in active_symbols},
                "post_equity": self.venue.equity(),
            })
            if result.bars % 500 == 0:
                self.log(json.dumps({"bar": datetime.fromtimestamp(t, UTC).isoformat(),
                                     "bars": result.bars, "cycles": result.cycles,
                                     "held": sorted(self._held()),
                                     "equity": str(self.venue.equity()),
                                     "elapsed_s": round(time.time() - began)}))
            t += BAR
        await self._measure_equity(result)
        result.monthly_equity[month0] = self.venue.equity()
        result.final_equity = self.venue.equity()
        result.rejections = dict(app.frozen_rejections)
        result.seconds = time.time() - began
        return result
