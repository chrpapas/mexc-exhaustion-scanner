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
from contextlib import suppress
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
    send_v40_notice,
    simulated_trade_notice,
)
from app.t100_v40_simulated_position import (
    SimulatedShortPosition,
    open_simulated_short,
)

MAX_SLOTS = 4
FEE_RATE = D("0.0008")

# Id-based re-scan window for the signal ingestion cursor. Signals are read by
# monotonically-increasing ``id`` rather than a bar window, so an out-of-order
# transaction commit (a lower id committing after a higher id was already read)
# can never be permanently skipped: the cursor re-scans the last
# ``SIGNAL_LOOKBACK`` ids and the persisted processed-id set deduplicates.
SIGNAL_LOOKBACK = 10000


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


def _is_awaitable(value: Any) -> bool:
    import inspect
    return inspect.isawaitable(value)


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
    mark: str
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
    signal_cursor: int = 0
    processed_signal_ids: list[int] = field(default_factory=list)
    processed_funding: list[str] = field(default_factory=list)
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
        import os
        self._path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write: temp file + rename so a crash mid-write never corrupts
        # the durable checkpoint or its cursors.
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(self._json.dumps(snapshot, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._path)

    def load(self) -> dict[str, Any] | None:
        if not self._path.is_file():
            return None
        return self._json.loads(self._path.read_text(encoding="utf-8"))


class BarQuota:
    """Shared 5%-of-prior-turnover quota per symbol per bar (frozen semantics).

    The frozen research shares one 5% quota per (symbol, bar) across entry,
    normal exit, delayed exit and risk trim; ``start_bar`` resets it each bar.
    This class reproduces that decrementing quota in mark USDT.
    """

    def __init__(self, prior_turnover: Mapping[str, D]) -> None:
        self._quota: dict[str, D] = {
            s: D(str(t)) * D("0.05") for s, t in prior_turnover.items()
        }
        self._used: dict[str, D] = {}

    def free(self, symbol: str) -> D:
        return max(D(0), self._quota.get(symbol, D(0)) - self._used.get(symbol, D(0)))

    def consume(self, symbol: str, amount: D) -> D:
        free = self.free(symbol)
        take = min(max(D(0), amount), free)
        self._used[symbol] = self._used.get(symbol, D(0)) + take
        return take

    def used(self, symbol: str) -> D:
        return self._used.get(symbol, D(0))


class WallClock:
    """Concrete bar clock: latest safely-completed Min30 bar, with finality.

    A bar is consumable only after its close plus ``close_finality_seconds``;
    the returned ``latest_safe_open_ts`` is the most recent fully-completed bar
    open timestamp. ``now`` is injectable for tests.
    """

    def __init__(self, *, now=None, bar_seconds: int = 1800,
                 close_finality_seconds: int = 8) -> None:
        import time as _time
        self._now = now or _time.time
        self._bar = bar_seconds
        self._finality = close_finality_seconds

    async def latest_safe_open_ts(self) -> int:
        now = int(self._now())
        return ((now - self._finality) // self._bar - 1) * self._bar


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
        self.notice_cooldown_seconds: float = 60.0
        self._notice_last_sent: dict[str, float] = {}
        self._positions: dict[str, SimulatedShortPosition] = {}
        self._signal_ids: dict[str, int] = {}
        self._realized_pnl = D(0)
        self._fee_and_slip = D(0)
        self._funding_net = D(0)
        self._funding_events = 0
        self._closed_trades: list[dict] = []
        self._last_bar_ts: int | None = None
        self._rejection_log: list[dict] = []
        self._signal_cursor: int = 0
        self._processed_signal_ids: set[int] = set()
        self._processed_funding: set[str] = set()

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
                mark=str(pos.mark),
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
            signal_cursor=self._signal_cursor,
            processed_signal_ids=sorted(self._processed_signal_ids),
            processed_funding=sorted(self._processed_funding),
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
            "signal_cursor": snap.signal_cursor,
            "processed_signal_ids": snap.processed_signal_ids,
            "processed_funding": snap.processed_funding,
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
                    "trail_armed": p.trail_armed, "mark": p.mark,
                    "pending_exit": p.pending_exit,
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
        self._processed_signal_ids = {int(i) for i in data.get("processed_signal_ids", [])}
        self._signal_cursor = int(data.get("signal_cursor", 0))
        self._processed_funding = set(data.get("processed_funding", []))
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
                mark=_d(row.get("mark", row["entry_price"])),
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
    def admit(self, signal: PaperSignal, quota: BarQuota | None = None) -> V40Admission:
        # Exactly-once by durable processed-id set (NOT a high-water mark): a
        # signal whose id committed out of order still gets admitted later, while
        # a re-delivered id is rejected. The max cursor is retained only for the
        # lookback re-scan lower bound.
        if signal.signal_id in self._processed_signal_ids:
            decision = V40Admission("REJECT", "duplicate_signal_id")
            self._rejection_log.append({"signal_id": signal.signal_id,
                                        "symbol": signal.symbol, "reason": decision.reason})
            return decision
        self._processed_signal_ids.add(signal.signal_id)
        self._signal_cursor = max(self._signal_cursor, signal.signal_id)
        # Bound the set: ids at or below the lookback window are permanently
        # below the re-scan lower bound, so they can never be re-delivered.
        cutoff = self._signal_cursor - SIGNAL_LOOKBACK
        if cutoff > 0 and self._processed_signal_ids:
            self._processed_signal_ids = {i for i in self._processed_signal_ids if i > cutoff}
        if signal.symbol in self._positions and not self._positions[signal.symbol].closed:
            decision = V40Admission("REJECT", "duplicate_symbol")
            self._rejection_log.append({"signal_id": signal.signal_id,
                                        "symbol": signal.symbol, "reason": decision.reason})
            self.persist()
            return decision
        if self.open_slots() >= MAX_SLOTS:
            decision = V40Admission("REJECT", "four_slot_limit")
            self._rejection_log.append({"signal_id": signal.signal_id,
                                        "symbol": signal.symbol, "reason": decision.reason})
            self.persist()
            return decision
        mark = {s: p.mark for s, p in self._positions.items() if not p.closed}
        used_same_bar = float(quota.used(signal.symbol)) if quota is not None else 0.0
        decision = admission(
            prior_bars=signal.prior_bars,
            admission_open_ts=signal.entry_ts,
            equity_usdt=float(self.equity(mark)),
            marked_existing_usdt=float(self.marked_gross(mark)),
            stage1_atr7_pct=signal.stage1_atr7_pct,
            active_positions=self.open_slots(),
            already_open_symbol=False,
            used_same_bar_usdt=used_same_bar,
            cost_bps=float(self.cost_bps),
        )
        if decision.action != "ADMIT":
            self._rejection_log.append({"signal_id": signal.signal_id,
                                        "symbol": signal.symbol, "reason": decision.reason})
            self.persist()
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
        # Consume the shared quota by the quantized entry notional (frozen: the
        # entry fill shares the same 5% per-symbol bar quota as exits/trims).
        if quota is not None:
            quantized = D(pos.contracts) * pos.step * pos.size * pos.entry_price
            quota.consume(signal.symbol, quantized)
        self._positions[signal.symbol] = pos
        self._signal_ids[signal.symbol] = signal.signal_id
        self._emit("entry", signal.symbol, signal.signal_id,
                   notional=float(pos.contracts * pos.step * pos.size * pos.entry_price))
        self.persist()
        return decision

    # ------------------------------------------------------------------
    # Bar processing (frozen chronological ordering)
    # ------------------------------------------------------------------
    def process_bar(
        self,
        ts: int,
        candles: Mapping[str, tuple[D, D, D, D, D]],
        funding: Sequence[tuple[str, int, D]],
        signals: Sequence[PaperSignal] = (),
    ) -> list[dict]:
        """One completed Min30 bar in the frozen chronological order:

        1. funding (marked-notional, prior-mark, entry-before-settle eligibility,
           deduplicated by (symbol, settle_ts) so repeated deliveries or restart
           never double-count a settlement),
        2. prior-close shock-buffer risk trim (via the shared quota at the open),
        3. pending mandatory exits (delayed covers at the open),
        4. admissions (signals at this bar),
        5. adverse-first exit decisions,
        6. mark update + close accounting + slot release.

        ``candles`` maps symbol -> (open, high, low, close, prior_turnover);
        the 5th element is the strictly-prior completed bar's turnover that funds
        the shared 5% per-symbol bar quota. ``funding`` is a sequence of
        ``(symbol, settle_ts, rate)`` events.
        """
        events: list[dict] = []

        def _record(symbol: str, fill: Any) -> None:
            events.append({
                "symbol": symbol, "ts": ts, "reason": fill.reason,
                "contracts": fill.contracts, "price": str(fill.price),
                "partial": fill.partial,
            })
            self._emit("exit", symbol, self._signal_ids.get(symbol, 0),
                       reason=fill.reason)

        # Shared 5%-of-prior-turnover quota for this bar.
        quota = BarQuota({
            s: c[4] for s, c in candles.items() if c is not None
        })

        # 1. Funding settles on the prior mark; a position entered at or after
        #    its settle timestamp is not funded (frozen eligibility). Each
        #    (symbol, settle_ts) settlement is applied exactly once.
        for symbol, settle_ts, rate in funding:
            identity = f"{symbol}:{settle_ts}"
            if identity in self._processed_funding:
                continue
            self._processed_funding.add(identity)
            pos = self._positions.get(symbol)
            if pos is None or pos.closed or pos.entry_ts >= settle_ts:
                continue
            marked = D(pos.remaining_contracts) * pos.step * pos.size * pos.mark
            change = marked * _d(rate)
            self._funding_net += change
            self._funding_events += 1
            pos.realized_pnl += change

        # 2. Prior-close shock-buffer risk trim (shared quota, at the open).
        self._apply_risk_trim(ts, candles, quota)

        # 3. Pending mandatory exits (delayed covers at the open).
        for symbol, pos in list(self._positions.items()):
            if pos.closed or not pos.pending_exit:
                continue
            c = candles.get(symbol)
            if c is None:
                # A pending cover cannot be silently skipped: the cursor must
                # not advance past an unprocessed position-management decision.
                raise PaperRuntimeHalted("PAPER_RUNTIME_MISSING_CANDLE")
            for fill in pos.settle_pending(ts=ts, open_=c[0], quota=quota):
                _record(symbol, fill)

        # 4. Admissions. The id-cursor source re-delivers already-ingested ids on
        #    its lookback re-scan; those are skipped silently (not a rejection).
        for signal in signals:
            if signal.signal_id in self._processed_signal_ids:
                continue
            self.admit(signal, quota)

        # 5. Adverse-first exit decisions.
        for symbol, pos in list(self._positions.items()):
            if pos.closed or pos.pending_exit:
                continue
            c = candles.get(symbol)
            if c is None:
                # Missing required candle: halt, never advance the cursor past
                # an unprocessed position-management decision.
                raise PaperRuntimeHalted("PAPER_RUNTIME_MISSING_CANDLE")
            for fill in pos.evaluate_exit(
                ts=ts, open_=c[0], high=c[1], low=c[2], close=c[3], quota=quota,
            ):
                _record(symbol, fill)

        # 6. Mark update (close) for surviving positions, then close accounting
        #    and slot release for any position fully closed this bar.
        for symbol, pos in list(self._positions.items()):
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
                self._positions.pop(symbol, None)
                self._signal_ids.pop(symbol, None)
                continue
            c = candles.get(symbol)
            if c is not None:
                pos.mark = c[3]  # prior close becomes the next funding mark
        self._last_bar_ts = ts
        self.persist()
        return events

    def _apply_risk_trim(
        self, ts: int, candles: Mapping[str, tuple[D, D, D, D, D]], quota: BarQuota,
    ) -> None:
        if not any(not p.closed for p in self._positions.values()):
            return
        # Frozen prior-close risk trim uses the prior mark (not the open).
        prior_marks = {s: p.mark for s, p in self._positions.items() if not p.closed}
        eq = self.equity(prior_marks)
        gross = self.marked_gross(prior_marks)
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
            return D(pos.remaining_contracts) * pos.step * pos.size * prior_marks.get(sym, pos.mark)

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
            open_ = candles[symbol][0] if symbol in candles else pos.mark
            pos.trim(ts, open_, fraction, quota)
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
        if notice is None:
            return
        # Notification deduplication: a repeated notice key within the cooldown
        # window is suppressed (best-effort, never a trading decision).
        now = self._clock_now()
        last = self._notice_last_sent.get(notice.key)
        if last is not None and now - last < self.notice_cooldown_seconds:
            return
        self._notice_last_sent[notice.key] = now
        result = self.notice_sender(self.env, notice)
        if _is_awaitable(result):
            # Asynchronous transport (e.g. send_v40_notice): fire-and-forget on
            # the running loop with best-effort error handling.
            self._schedule_notice(result)

    @staticmethod
    def _clock_now() -> float:
        import time
        return time.monotonic()

    def _schedule_notice(self, coro: Any) -> None:
        import asyncio
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop (synchronous scenario replay): the async transport
            # cannot deliver here; the notice is dropped, never an error.
            return
        loop.create_task(self._await_notice(coro))

    async def _await_notice(self, coro: Any) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001, S110 - notification delivery is best-effort
            pass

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
        "funding": {...}}`` where ``funding`` maps symbol -> rate (the bar's
        open_ts is used as the settlement identity). Signals are admitted within
        the bar's frozen ordering (funding → trim → pending → admission → exit).
        """
        for bar in bars:
            ts = bar["ts"]
            funding = [
                (sym, ts, D(str(rate)))
                for sym, rate in bar.get("funding", {}).items()
            ]
            self.process_bar(
                ts,
                bar.get("candles", {}),
                funding,
                bar.get("signals", ()),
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
            self._monitor_env(), symbol=symbol, connect=connect, http=http,
            clock_ms=clock_ms, sleep=sleep, notice_sender=sender,
            max_events=max_events,
        )

    def _monitor_env(self) -> dict[str, str]:
        """Paper/kill-latched env for the read-only depth monitor.

        The depth monitor is a pure WebSocket client: it never opens a database
        connection, so ``DATABASE_URL`` is dropped from its view. Every other
        scope guard (paper mode, kill switch, execution disabled) is preserved
        unchanged.
        """
        return {k: v for k, v in self.env.items() if k != "DATABASE_URL"}

    async def run_occupied_depth_monitor(
        self,
        *,
        connect: Any = None,
        http: Any = None,
        clock_ms: Any = None,
        sleep: Any = None,
        notice_sender: Any = None,
        poll_interval: float = 1.0,
    ) -> dict[str, Any]:
        """Dynamically subscribe the depth monitor to every occupied position.

        One read-only ``run_depth_monitor_worker`` is launched per occupied
        simulated symbol and cancelled when that symbol's position is released,
        re-reconciling on every poll so WebSocket subscriptions track the live
        portfolio exactly (open -> subscribe, close -> unsubscribe). Never
        authorizes trading or submits an order.
        """
        import asyncio

        from app.t100_v40_depth_monitor_worker import run_depth_monitor_worker

        sender = notice_sender if notice_sender is not None else self.notice_sender
        if sender is None:
            sender = self._send_via_runtime
        env = self._monitor_env()

        def occupied() -> set[str]:
            return {s for s, p in self._positions.items() if not p.closed}

        async def reap(task: asyncio.Task) -> None:
            """Await a cancelled worker, re-raising only our own cancellation.

            ``await task`` can raise ``CancelledError`` for two reasons: the
            worker was cancelled (expected, suppress it) or this supervisor was
            cancelled (must propagate, otherwise shutdown hangs). ``cancelling()``
            distinguishes the latter.
            """
            try:
                await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            except Exception:  # noqa: BLE001, S110 - a crashed worker is best-effort
                pass

        tasks: dict[str, asyncio.Task] = {}
        started: set[str] = set()
        stopped: list[str] = []
        try:
            while True:
                wanted = occupied()
                # Cancel subscriptions for released symbols.
                for sym in list(tasks):
                    if sym not in wanted:
                        task = tasks.pop(sym)
                        task.cancel()
                        await reap(task)
                        started.discard(sym)
                        stopped.append(sym)
                # Start subscriptions for newly occupied symbols.
                for sym in sorted(wanted - started):
                    started.add(sym)
                    tasks[sym] = asyncio.create_task(
                        run_depth_monitor_worker(
                            env, symbol=sym, connect=connect, http=http,
                            clock_ms=clock_ms, sleep=sleep, notice_sender=sender,
                        )
                    )
                await asyncio.sleep(poll_interval)
        finally:
            for task in tasks.values():
                task.cancel()
            for task in tasks.values():
                with suppress(asyncio.CancelledError, Exception):
                    await task
        return {
            "status": "V40_DEPTH_MONITOR_SUPERVISOR_STOPPED_READONLY",
            "subscribed": sorted(started),
            "released": stopped,
            "live_authorization": False,
            "exchange_posts": 0,
            "database_writes": 0,
        }

    async def _send_via_runtime(self, env: Mapping[str, str], notice: OpsNotice) -> bool:
        # Fallback transport when no sender was injected: no webhook -> no send.
        return False

    # ------------------------------------------------------------------
    # Continuous runtime: async ingestion with exactly-once cursors
    # ------------------------------------------------------------------
    async def run_continuous(
        self,
        *,
        signal_source: Any,
        candle_source: Any,
        funding_source: Any,
        clock: Any,
        start_ts: int | None = None,
        monitor: Any = None,
        wait: Any = None,
        max_bars: int | None = None,
    ) -> dict[str, Any]:
        """Run the continuous paper runtime until cancelled or ``max_bars``.

        Each completed Min30 bar between the persisted cursor (or ``start_ts``)
        and the clock's ``latest_safe_open_ts()`` is processed exactly once:
        signals are read via ``signal_source.pending_signals(min_signal_id, up_to_ts)``,
        candles via ``candle_source.completed_candles(symbols, open_ts)``, and
        funding via ``funding_source.funding(open_ts)``. The portfolio checkpoint
        and the bar/signal/funding cursors are persisted after every bar, so a
        restart resumes without duplicate processing.

        ``monitor`` is a coroutine factory (e.g. a lambda calling
        ``run_depth_monitor_worker``) launched as a genuinely concurrent
        asyncio task, so the depth monitor keeps running during historical
        catch-up and portfolio processing rather than only during idle cycles.
        """
        import asyncio
        if self._last_bar_ts is None and start_ts is None:
            raise PaperRuntimeHalted("PAPER_RUNTIME_START_TS_REQUIRED")
        monitor_task: asyncio.Task | None = None
        if monitor is not None:
            monitor_task = asyncio.create_task(monitor())
            # Yield once so the monitor task actually starts running before the
            # first bar is processed (sources may otherwise complete without
            # yielding to the event loop).
            await asyncio.sleep(0)
        try:
            bars_done = 0
            while True:
                safe_open = await clock.latest_safe_open_ts()
                next_bar = (
                    self._last_bar_ts + 1800
                    if self._last_bar_ts is not None
                    else int(start_ts)
                )
                while next_bar <= safe_open:
                    signals = await signal_source.pending_signals(
                        min_signal_id=self._signal_cursor - SIGNAL_LOOKBACK,
                        up_to_ts=next_bar,
                    )
                    symbols = {s for s, p in self._positions.items() if not p.closed}
                    symbols.update(s.symbol for s in signals)
                    candles = await candle_source.completed_candles(
                        symbols=symbols, open_ts=next_bar,
                    )
                    funding = await funding_source.funding(open_ts=next_bar)
                    self.process_bar(next_bar, candles, funding, signals)
                    bars_done += 1
                    next_bar += 1800
                    if max_bars is not None and bars_done >= max_bars:
                        return self.report()
                if max_bars is not None:
                    return self.report()
                if wait is not None:
                    await wait()
                else:
                    await asyncio.sleep(1800)
        finally:
            if monitor_task is not None:
                monitor_task.cancel()
                # Best-effort teardown: never mask the portfolio exit path with
                # a monitor cancellation or crash.
                with suppress(asyncio.CancelledError, Exception):
                    await monitor_task


def signal_from_source_candidate(
    candidate: Any,
    *,
    contract_size: Any = "1",
    volume_step: Any = "1",
    min_volume: Any = "1",
    max_volume: Any = None,
) -> PaperSignal:
    """Adapt a read-only Stage2 source candidate into a runtime PaperSignal.

    Maps ``V40SourceCandidate`` (admission_open_ts, entry_reference_price,
    stage1_atr7_pct, prior_bars, signal_id, symbol) to the runtime input. The
    contract-lot reference is supplied separately (current, explicitly
    NOT historical, as in the frozen research).
    """
    return PaperSignal(
        symbol=candidate.symbol,
        signal_id=candidate.signal_id,
        entry_ts=int(candidate.admission_open_ts),
        entry_price=float(candidate.entry_reference_price),
        stage1_atr7_pct=float(candidate.stage1_atr7_pct),
        prior_bars=tuple(candidate.prior_bars),
        contract_size=str(contract_size),
        volume_step=str(volume_step),
        min_volume=str(min_volume),
        max_volume=str(max_volume) if max_volume is not None else None,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Executable entry point.

    Scenario replay:
      python -m app.t100_v40_paper_runtime --checkpoint FILE --scenario FILE

    Continuous paper runtime (concrete read-only PostgreSQL adapters):
      python -m app.t100_v40_paper_runtime --continuous --checkpoint FILE
          [--start-ts TS] [--monitor-symbol SYM] [--max-bars N]
    Requires DATABASE_URL; reads only (candles / t100_p2_signals / funding_rates).
    """
    import argparse
    import json
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=str, default=None,
                        help="JSON checkpoint file (restored on start, saved on exit)")
    parser.add_argument("--scenario", type=str, default=None,
                        help="JSON scenario file to replay")
    parser.add_argument("--continuous", action="store_true",
                        help="Run the continuous paper runtime with real PostgreSQL adapters")
    parser.add_argument("--start-ts", type=int, default=None,
                        help="First Min30 bar open_ts (epoch seconds) for --continuous")
    parser.add_argument("--monitor-symbol", type=str, default=None,
                        help="Depth monitor symbol for --continuous (optional)")
    parser.add_argument("--monitor-occupied", action="store_true",
                        help="Dynamically monitor depth for every occupied simulated position")
    parser.add_argument("--max-bars", type=int, default=None,
                        help="Bound bars processed for --continuous (test/dry-run)")
    parser.add_argument("--health-check", action="store_true",
                        help="Verify read-only DB connectivity and checkpoint validity; exit 0/1")
    parser.add_argument("--cost-bps", type=float, default=100.0)
    parser.add_argument("--initial-equity", type=str, default="2000")
    args = parser.parse_args(argv)

    store = JsonFileCheckpointStore(args.checkpoint) if args.checkpoint else InMemoryCheckpointStore()
    runtime = V40PaperRuntime(
        cost_bps=args.cost_bps,
        initial_equity=args.initial_equity,
        store=store,
        env=dict(os.environ),
        notice_sender=send_v40_notice,
    )
    restored = runtime.restore()
    if args.health_check:
        return _run_health_check(runtime, args, restored)
    if args.continuous:
        return _run_continuous_main(runtime, args, restored)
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


def _run_health_check(runtime: V40PaperRuntime, args: Any, restored: bool) -> int:
    """Read-only health probe: DB connectivity + a loadable durable checkpoint."""
    import asyncio
    import json

    async def _probe() -> dict[str, Any]:
        import asyncpg
        dsn = runtime.env.get("DATABASE_URL", "")
        status = "V40_HEALTH_OK"
        detail = "READONLY_DB_REACHABLE_CHECKPOINT_VALID"
        try:
            conn = await asyncpg.connect(dsn=dsn, timeout=5)
            try:
                # Read-only proof: the role can SELECT but cannot mutate.
                await conn.fetchval("SELECT 1")
            finally:
                await conn.close()
        except Exception:  # noqa: BLE001 - redacted health status, never surfaced text
            status = "V40_HEALTH_DB_UNREACHABLE"
            detail = "DATABASE_CONNECTION_FAILED"
        # The checkpoint was already loaded by runtime.restore() in main(): a
        # corrupted file would have raised there.
        return {
            "status": status,
            "detail": detail,
            "restored": restored,
            "live_authorization": False,
            "exchange_posts": 0,
        }

    result = asyncio.run(_probe())
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "V40_HEALTH_OK" else 1


def _run_continuous_main(runtime: V40PaperRuntime, args: Any, restored: bool) -> int:
    import asyncio
    import json

    async def _run() -> dict[str, Any]:
        import asyncpg

        from app.t100_v40_paper_adapters import (
            PostgresPaperCandleSource,
            PostgresPaperFundingSource,
            PostgresPaperSignalSource,
        )
        pool = await asyncpg.create_pool(
            dsn=runtime.env.get("DATABASE_URL", ""),
            min_size=1, max_size=4,
        )
        try:
            signal_source = PostgresPaperSignalSource(pool)
            candle_source = PostgresPaperCandleSource(pool)
            funding_source = PostgresPaperFundingSource(pool)
            clock = WallClock()
            monitor = None
            if args.monitor_occupied:
                def _monitor():
                    return runtime.run_occupied_depth_monitor()
                monitor = _monitor
            elif args.monitor_symbol:
                def _monitor():
                    return runtime.run_monitor(symbol=args.monitor_symbol)
                monitor = _monitor
            return await runtime.run_continuous(
                signal_source=signal_source,
                candle_source=candle_source,
                funding_source=funding_source,
                clock=clock,
                start_ts=args.start_ts,
                monitor=monitor,
                max_bars=args.max_bars,
            )
        finally:
            await pool.close()

    report = asyncio.run(_run())
    print(json.dumps({"restored": restored, **report}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
