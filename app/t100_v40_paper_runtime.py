"""Unified, continuously-running V40 paper-trading runtime.

Connects the existing frozen-policy components into one executable, non-executing
runtime that a single process drives end-to-end:

  * ``t100_v40_admission.admission`` / ``lot_quantize_v39`` — VOL30 admission and
    integer contract-lot sizing,
  * ``t100_v40_simulated_position.SimulatedShortPosition`` — the frozen adverse-first
    SL75 / A14 / G0.5 simulated short lifecycle (partial + delayed cover, open_worst),
  * a four-slot portfolio with a serializable checkpoint snapshot so simulated
    positions survive process termination and restart,
  * funding accounting and the frozen prior-close shock-buffer risk-trim,
  * ``t100_v40_discord_events`` — simulated entry/exit notices through the runtime,
  * ``t100_v40_depth_monitor_worker`` — the continuous read-only depth monitor,
    launched from the same runtime entry point.

No exchange order is ever submitted; fills are simulated from completed Min30 bars.
``LIVE_ADAPTER_STATUS`` and all production authorization controls are untouched.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal as D
from decimal import InvalidOperation
from typing import Any, Protocol

from app.t100_v40_admission import (
    PriorBar,
    V40Admission,
    admission,
)
from app.t100_v40_discord_events import (
    OpsNotice,
    simulated_trade_notice,
)
from app.t100_v40_simulated_position import (
    SimulatedShortPosition,
    open_simulated_short,
)

MAX_SLOTS = 4
FEE_RATE = D("0.0008")


class PaperRuntimeHalted(ValueError):
    """Fixed redacted status; never carries credentials or exchange payloads."""


def _d(value: Any) -> D:
    try:
        d = D(str(value))
    except (InvalidOperation, ValueError):
        raise PaperRuntimeHalted("PAPER_RUNTIME_NON_DECIMAL") from None
    if not d.is_finite():
        raise PaperRuntimeHalted("PAPER_RUNTIME_NON_FINITE")
    return d


@dataclass(frozen=True)
class PaperSignal:
    """A Stage2 candidate with the point-in-time inputs admission needs."""

    symbol: str
    signal_id: int
    entry_ts: int
    entry_price: float
    stage1_atr7_pct: float
    prior_bars: tuple[PriorBar, ...] = ()
    contract_size: str = "1"
    volume_step: str = "1"
    min_volume: str = "1"
    max_volume: str | None = None


@dataclass
class PaperPositionSnapshot:
    symbol: str
    signal_id: int
    entry_price: str
    entry_ts: int
    contracts: int
    remaining_contracts: int
    contract_size: str
    volume_step: str
    min_volume: str
    max_volume: str | None
    best_profit_pct: str
    trail_armed: bool
    pending_exit: bool
    closed: bool
    realized_pnl: str
    fee_and_slip: str


@dataclass
class PaperPortfolioSnapshot:
    initial_equity: str
    realized_pnl: str
    fee_and_slip: str
    funding_net: str
    funding_events: int
    last_bar_ts: int
    positions: list[PaperPositionSnapshot] = field(default_factory=list)
    closed_trades: list[dict] = field(default_factory=list)


class PaperCheckpointStore(Protocol):
    def save(self, snapshot: dict[str, Any]) -> None: ...
    def load(self) -> dict[str, Any] | None: ...


class InMemoryCheckpointStore:
    def __init__(self) -> None:
        self._data: dict[str, Any] | None = None

    def save(self, snapshot: dict[str, Any]) -> None:
        self._data = snapshot

    def load(self) -> dict[str, Any] | None:
        return self._data


class JsonFileCheckpointStore:
    def __init__(self, path: str) -> None:
        import json
        from pathlib import Path
        self._json = json
        self._path = Path(path)

    def save(self, snapshot: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(self._json.dumps(snapshot, sort_keys=True), encoding="utf-8")

    def load(self) -> dict[str, Any] | None:
        if not self._path.is_file():
            return None
        return self._json.loads(self._path.read_text(encoding="utf-8"))


class V40PaperRuntime:
    """Four-slot simulated portfolio driven by the frozen V40 policy.

    State is kept in serializable snapshots and persisted through an injected
    :class:`PaperCheckpointStore`, so positions survive termination and restart.
    """

    def __init__(
        self,
        *,
        cost_bps: float = 100.0,
        initial_equity: Any = D(2000),
        store: PaperCheckpointStore | None = None,
        notice_sender: Callable[[Mapping[str, str], OpsNotice], Any] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        if cost_bps not in (100.0, 200.0):
            raise PaperRuntimeHalted("PAPER_RUNTIME_BAD_COST_BPS")
        self.cost_bps = D(str(cost_bps))
        self.initial_equity = _d(initial_equity)
        self.store = store or InMemoryCheckpointStore()
        self.notice_sender = notice_sender
        self.env = env or {}
        self._positions: dict[str, SimulatedShortPosition] = {}
        self._signal_ids: dict[str, int] = {}
        self._realized_pnl = D(0)
        self._fee_and_slip = D(0)
        self._funding_net = D(0)
        self._funding_events = 0
        self._closed_trades: list[dict] = []
        self._last_bar_ts: int | None = None
        self._rejection_log: list[dict] = []

    # ------------------------------------------------------------------
    # Persistence / restart
    # ------------------------------------------------------------------
    def snapshot(self) -> PaperPortfolioSnapshot:
        positions = []
        for symbol, pos in self._positions.items():
            positions.append(PaperPositionSnapshot(
                symbol=symbol,
                signal_id=self._signal_ids.get(symbol, 0),
                entry_price=str(pos.entry_price),
                entry_ts=pos.entry_ts,
                contracts=pos.contracts,
                remaining_contracts=pos.remaining_contracts,
                contract_size=str(pos.size),
                volume_step=str(pos.step),
                min_volume=str(pos.minimum),
                max_volume=str(pos.maximum) if pos.maximum is not None else None,
                best_profit_pct=str(pos.best_profit_pct),
                trail_armed=pos.trail_armed,
                pending_exit=pos.pending_exit,
                closed=pos.closed,
                realized_pnl=str(pos.realized_pnl),
                fee_and_slip=str(pos.fee_and_slip),
            ))
        return PaperPortfolioSnapshot(
            initial_equity=str(self.initial_equity),
            realized_pnl=str(self._realized_pnl),
            fee_and_slip=str(self._fee_and_slip),
            funding_net=str(self._funding_net),
            funding_events=self._funding_events,
            last_bar_ts=self._last_bar_ts if self._last_bar_ts is not None else 0,
            positions=positions,
            closed_trades=list(self._closed_trades),
        )

    def persist(self) -> None:
        snap = self.snapshot()
        self.store.save({
            "initial_equity": snap.initial_equity,
            "realized_pnl": snap.realized_pnl,
            "fee_and_slip": snap.fee_and_slip,
            "funding_net": snap.funding_net,
            "funding_events": snap.funding_events,
            "last_bar_ts": snap.last_bar_ts,
            "positions": [
                {
                    "symbol": p.symbol, "signal_id": p.signal_id,
                    "entry_price": p.entry_price, "entry_ts": p.entry_ts,
                    "contracts": p.contracts,
                    "remaining_contracts": p.remaining_contracts,
                    "contract_size": p.contract_size,
                    "volume_step": p.volume_step,
                    "min_volume": p.min_volume, "max_volume": p.max_volume,
                    "best_profit_pct": p.best_profit_pct,
                    "trail_armed": p.trail_armed, "pending_exit": p.pending_exit,
                    "closed": p.closed, "realized_pnl": p.realized_pnl,
                    "fee_and_slip": p.fee_and_slip,
                }
                for p in snap.positions
            ],
            "closed_trades": snap.closed_trades,
        })

    def restore(self) -> bool:
        data = self.store.load()
        if data is None:
            return False
        self.initial_equity = _d(data["initial_equity"])
        self._realized_pnl = _d(data["realized_pnl"])
        self._fee_and_slip = _d(data["fee_and_slip"])
        self._funding_net = _d(data["funding_net"])
        self._funding_events = int(data["funding_events"])
        self._last_bar_ts = int(data["last_bar_ts"]) or None
        self._closed_trades = list(data["closed_trades"])
        self._positions = {}
        self._signal_ids = {}
        for row in data["positions"]:
            pos = SimulatedShortPosition(
                symbol=row["symbol"],
                entry_price=_d(row["entry_price"]),
                entry_ts=int(row["entry_ts"]),
                contracts=int(row["contracts"]),
                size=_d(row["contract_size"]),
                step=_d(row["volume_step"]),
                minimum=_d(row["min_volume"]),
                maximum=_d(row["max_volume"]) if row["max_volume"] is not None else None,
                cost_bps=self.cost_bps,
                best_profit_pct=_d(row["best_profit_pct"]),
                trail_armed=bool(row["trail_armed"]),
                remaining_contracts=int(row["remaining_contracts"]),
                pending_exit=bool(row["pending_exit"]),
                closed=bool(row["closed"]),
                fee_and_slip=_d(row["fee_and_slip"]),
                realized_pnl=_d(row["realized_pnl"]),
            )
            self._positions[row["symbol"]] = pos
            self._signal_ids[row["symbol"]] = int(row["signal_id"])
        return True

    # ------------------------------------------------------------------
    # Accounting helpers
    # ------------------------------------------------------------------
    def marked_gross(self, mark_by_symbol: Mapping[str, D]) -> D:
        total = D(0)
        for symbol, pos in self._positions.items():
            if pos.closed:
                continue
            mark = mark_by_symbol.get(symbol, pos.entry_price)
            total += D(pos.remaining_contracts) * pos.step * pos.size * mark
        return total

    def equity(self, mark_by_symbol: Mapping[str, D]) -> D:
        equity = self.initial_equity + self._realized_pnl
        for symbol, pos in self._positions.items():
            if pos.closed:
                continue
            # Open positions contribute their own realized pnl (partial fills
            # and settled funding) plus mark-to-market on the remaining basis.
            equity += pos.realized_pnl
            mark = mark_by_symbol.get(symbol, pos.entry_price)
            basis = D(pos.remaining_contracts) * pos.step * pos.size * pos.entry_price
            equity += basis * (D(1) - mark / pos.entry_price)
        return equity

    def open_slots(self) -> int:
        return sum(1 for p in self._positions.values() if not p.closed)

    # ------------------------------------------------------------------
    # Admission / open
    # ------------------------------------------------------------------
    def admit(self, signal: PaperSignal) -> V40Admission:
        if signal.symbol in self._positions and not self._positions[signal.symbol].closed:
            decision = V40Admission("REJECT", "duplicate_symbol")
            self._rejection_log.append({"signal_id": signal.signal_id,
                                        "symbol": signal.symbol, "reason": decision.reason})
            return decision
        if self.open_slots() >= MAX_SLOTS:
            decision = V40Admission("REJECT", "four_slot_limit")
            self._rejection_log.append({"signal_id": signal.signal_id,
                                        "symbol": signal.symbol, "reason": decision.reason})
            return decision
        mark = {s: p.entry_price for s, p in self._positions.items() if not p.closed}
        decision = admission(
            prior_bars=signal.prior_bars,
            admission_open_ts=signal.entry_ts,
            equity_usdt=float(self.equity(mark)),
            marked_existing_usdt=float(self.marked_gross(mark)),
            stage1_atr7_pct=signal.stage1_atr7_pct,
            active_positions=self.open_slots(),
            already_open_symbol=False,
            cost_bps=float(self.cost_bps),
        )
        if decision.action != "ADMIT":
            self._rejection_log.append({"signal_id": signal.signal_id,
                                        "symbol": signal.symbol, "reason": decision.reason})
            return decision
        pos = open_simulated_short(
            symbol=signal.symbol,
            signal_id=signal.signal_id,
            entry_price=signal.entry_price,
            entry_ts=signal.entry_ts,
            modeled_notional=decision.modeled_notional_usdt,
            contract_size=signal.contract_size,
            volume_step=signal.volume_step,
            min_volume=signal.min_volume,
            max_volume=signal.max_volume,
            cost_bps=float(self.cost_bps),
        )
        self._positions[signal.symbol] = pos
        self._signal_ids[signal.symbol] = signal.signal_id
        self._emit("entry", signal.symbol, signal.signal_id,
                   notional=float(pos.contracts * pos.step * pos.size * pos.entry_price))
        self.persist()
        return decision

    # ------------------------------------------------------------------
    # Bar processing: exits + funding + risk trim
    # ------------------------------------------------------------------
    def process_bar(
        self,
        ts: int,
        candles: Mapping[str, tuple[D, D, D, D, D]],
        funding: Mapping[str, D],
    ) -> list[dict]:
        """One completed Min30 bar: funding, then risk trim, then exits.

        ``candles`` maps symbol -> (open, high, low, close, turnover) as Decimals.
        ``funding`` maps symbol -> funding rate (decimal) settled this bar.
        """
        events: list[dict] = []
        # Funding settles on the prior mark before this bar's activity.
        for symbol, rate in funding.items():
            pos = self._positions.get(symbol)
            if pos is None or pos.closed:
                continue
            marked = D(pos.remaining_contracts) * pos.step * pos.size * pos.entry_price
            change = marked * _d(rate)
            self._funding_net += change
            self._funding_events += 1
            pos.realized_pnl += change

        # Frozen prior-close shock-buffer risk trim (usually a no-op at 100 bps).
        self._apply_risk_trim(ts, candles)

        # Adverse-first exit evaluation per open position.
        for symbol, pos in list(self._positions.items()):
            if pos.closed:
                continue
            c = candles.get(symbol)
            if c is None:
                continue
            open_, high, low, close, turnover = c
            for fill in pos.process_bar(
                ts=ts, open_=open_, high=high, low=low, close=close, turnover=turnover,
            ):
                events.append({
                    "symbol": symbol, "ts": ts, "reason": fill.reason,
                    "contracts": fill.contracts, "price": str(fill.price),
                    "partial": fill.partial,
                })
                self._emit("exit", symbol, self._signal_ids.get(symbol, 0),
                           reason=fill.reason)
            if pos.closed:
                self._realized_pnl += pos.realized_pnl
                self._fee_and_slip += pos.fee_and_slip
                self._closed_trades.append({
                    "symbol": symbol,
                    "entry_ts": pos.entry_ts,
                    "exit_ts": ts,
                    "contracts": pos.contracts,
                    "realized_pnl": str(pos.realized_pnl),
                })
                # Slot release: a fully-closed position leaves the portfolio.
                self._positions.pop(symbol, None)
                self._signal_ids.pop(symbol, None)
        self._last_bar_ts = ts
        self.persist()
        return events

    def _apply_risk_trim(
        self, ts: int, candles: Mapping[str, tuple[D, D, D, D, D]],
    ) -> None:
        if not any(not p.closed for p in self._positions.values()):
            return
        open_marks = {s: c[0] for s, c in candles.items() if c is not None}
        eq = self.equity(open_marks)
        gross = self.marked_gross(open_marks)
        if gross <= 0:
            return
        b = D("0.20") + D("1.20") / (D(5) * D("0.95"))
        cost_rate = FEE_RATE + self.cost_bps / D(10000)
        if eq <= 0:
            reduce = gross
        else:
            excess = b * gross - eq * D("0.998")
            reduce = min(gross, max(D(0), excess / (b - cost_rate)))
        if reduce <= D(0):
            return
        def _marked(sym: str, pos: SimulatedShortPosition) -> D:
            open_ = open_marks.get(sym, pos.entry_price)
            return D(pos.remaining_contracts) * pos.step * pos.size * open_

        ranked = sorted(
            ((s, p) for s, p in self._positions.items() if not p.closed),
            key=lambda sp: -_marked(sp[0], sp[1]),
        )
        for symbol, pos in ranked:
            if reduce <= D(0):
                break
            marked = _marked(symbol, pos)
            if marked <= 0:
                continue
            fraction = min(D(1), reduce / marked)
            pos.trim(ts, open_marks.get(symbol, pos.entry_price), fraction)
            reduce -= marked * fraction

    # ------------------------------------------------------------------
    # Notifications
    # ------------------------------------------------------------------
    def _emit(self, kind: str, symbol: str, signal_id: int, *, notional: Any = None,
              reason: str | None = None) -> None:
        if self.notice_sender is None:
            return
        from types import SimpleNamespace
        report = SimpleNamespace(kind=kind, symbol=symbol, signal_id=signal_id)
        if kind == "entry":
            report.notional_usdt = notional
        else:
            report.exit_reason = reason
        notice = simulated_trade_notice(report)
        if notice is not None:
            self.notice_sender(self.env, notice)

    # ------------------------------------------------------------------
    # Report
    # ------------------------------------------------------------------
    def report(self) -> dict[str, Any]:
        mark = {s: p.entry_price for s, p in self._positions.items() if not p.closed}
        return {
            "open_positions": self.open_slots(),
            "equity": str(self.equity(mark)),
            "realized_pnl": str(self._realized_pnl),
            "funding_net": str(self._funding_net),
            "funding_events": self._funding_events,
            "closed_trades": len(self._closed_trades),
            "last_bar_ts": self._last_bar_ts,
            "rejections": self._rejection_log,
            "live_authorization": False,
            "exchange_posts": 0,
        }

    # ------------------------------------------------------------------
    # Unified drive / entry point
    # ------------------------------------------------------------------
    def drive(self, bars: Sequence[dict[str, Any]]) -> dict[str, Any]:
        """Deterministic single-process scenario replay.

        Each bar is ``{"ts": int, "signals": [...], "candles": {...},
        "funding": {...}}``. Signals are admitted then the bar is processed
        (funding, risk trim, adverse-first exits, persistence).
        """
        for bar in bars:
            ts = bar["ts"]
            for signal in bar.get("signals", ()):
                self.admit(signal)
            self.process_bar(
                ts,
                bar.get("candles", {}),
                bar.get("funding", {}),
            )
        return self.report()

    async def run_monitor(
        self,
        *,
        symbol: str,
        connect: Any = None,
        http: Any = None,
        clock_ms: Any = None,
        sleep: Any = None,
        notice_sender: Any = None,
        max_events: int | None = None,
    ) -> Any:
        """Run the continuous read-only depth monitor from this runtime.

        Delegates to the existing depth-monitor worker, reusing the runtime's
        notice sender so connection failure/recovery reaches the same Discord
        transport as simulated entry/exit notices.
        """
        from app.t100_v40_depth_monitor_worker import run_depth_monitor_worker
        sender = notice_sender if notice_sender is not None else self.notice_sender
        if sender is None:
            sender = self._send_via_runtime
        return await run_depth_monitor_worker(
            self.env, symbol=symbol, connect=connect, http=http,
            clock_ms=clock_ms, sleep=sleep, notice_sender=sender,
            max_events=max_events,
        )

    async def _send_via_runtime(self, env: Mapping[str, str], notice: OpsNotice) -> bool:
        # Fallback transport when no sender was injected: no webhook -> no send.
        return False


def main(argv: Sequence[str] | None = None) -> int:
    """Executable entry point: restore a checkpoint, replay a scenario, persist.

    Usage:
      python -m app.t100_v40_paper_runtime --checkpoint FILE --scenario FILE
    The scenario JSON is a list of bars:
      [{"ts": ..., "signals": [...], "candles": {...}, "funding": {...}}, ...]
    """
    import argparse
    import json
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=str, default=None,
                        help="JSON checkpoint file (restored on start, saved on exit)")
    parser.add_argument("--scenario", type=str, default=None,
                        help="JSON scenario file to replay")
    parser.add_argument("--cost-bps", type=float, default=100.0)
    parser.add_argument("--initial-equity", type=str, default="2000")
    args = parser.parse_args(argv)

    store = JsonFileCheckpointStore(args.checkpoint) if args.checkpoint else InMemoryCheckpointStore()
    runtime = V40PaperRuntime(
        cost_bps=args.cost_bps,
        initial_equity=args.initial_equity,
        store=store,
        env=dict(os.environ),
    )
    restored = runtime.restore()
    if args.scenario:
        with open(args.scenario, encoding="utf-8") as fh:
            bars = json.load(fh)
        # Convert JSON Decimals to the runtime's Decimal tuples.
        from decimal import Decimal
        normalized = []
        for bar in bars:
            candles = {
                sym: tuple(Decimal(str(x)) for x in c)
                for sym, c in bar.get("candles", {}).items()
            }
            funding = {sym: Decimal(str(r)) for sym, r in bar.get("funding", {}).items()}
            signals = []
            for sig in bar.get("signals", []):
                signals.append(PaperSignal(
                    symbol=sig["symbol"], signal_id=sig["signal_id"],
                    entry_ts=sig["entry_ts"], entry_price=sig["entry_price"],
                    stage1_atr7_pct=sig["stage1_atr7_pct"],
                    prior_bars=tuple(
                        PriorBar(open_ts=p["open_ts"], high=p["high"],
                                 close=p["close"], amount_usdt=p["amount_usdt"])
                        for p in sig.get("prior_bars", [])
                    ),
                    contract_size=sig.get("contract_size", "1"),
                    volume_step=sig.get("volume_step", "1"),
                    min_volume=sig.get("min_volume", "1"),
                    max_volume=sig.get("max_volume"),
                ))
            normalized.append({"ts": bar["ts"], "signals": signals,
                               "candles": candles, "funding": funding})
        runtime.drive(normalized)
    runtime.persist()
    print(json.dumps({"restored": restored, **runtime.report()}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
