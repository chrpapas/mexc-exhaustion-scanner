"""Deterministic simulated (paper) V40 short-position lifecycle.

Reuses the frozen pure policy primitives to drive a single simulated short from
entry through completed Min30 bars to a (possibly partial) close:

  * ``evaluate_completed_bar`` — the frozen adverse-first SL75/A14/G0.5 exit rule
    (from ``app.t100_200_strategy``),
  * ``lot_quantize_v39`` — integer contract-step rounding (from
    ``app.t100_v40_admission``),
  * a 5% prior-completed-30m turnover fill quota with partial / delayed cover.

Pure and offline: no network, credentials, SQL, or order submission. A simulated
fill is never a venue fill and is never a certification of executable depth.

This is a *paper-engine* primitive. The live executor remains separately gated
behind ``LIVE_ADAPTER_STATUS`` and never consumes this module for pricing.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, InvalidOperation
from decimal import Decimal as D

from app.t100_200_strategy import evaluate_completed_bar
from app.t100_v40_admission import lot_quantize_v39

TRAIL_ACTIVATION_PCT = 14.0
TRAIL_GAP_PCT = 0.5
STOP_PCT = 75.0
FEE_RATE = D("0.0008")
TURNOVER_FRACTION = D("0.05")
EPS = D("0.00000001")


class SimulatedPositionHalted(ValueError):
    """Fixed redacted status; never carries exchange or account data."""


def _dec(value) -> D:
    try:
        d = D(str(value))
    except (InvalidOperation, ValueError):
        raise SimulatedPositionHalted("SIM_POSITION_NON_DECIMAL") from None
    if not d.is_finite() or d <= 0:
        raise SimulatedPositionHalted("SIM_POSITION_NON_POSITIVE")
    return d


@dataclass(frozen=True)
class SimulatedExit:
    symbol: str
    exit_ts: int
    price: D
    contracts: int
    notional_entry_basis: D
    reason: str
    partial: bool


@dataclass
class SimulatedShortPosition:
    """One simulated short, tracked in integer contract-step units."""

    symbol: str
    entry_price: D
    entry_ts: int
    contracts: int
    size: D
    step: D
    minimum: D
    maximum: D | None = None
    cost_bps: D = D(100)
    best_profit_pct: D = D(0)
    trail_armed: bool = False
    remaining_contracts: int = -1  # sentinel: -1 => default to full contracts
    pending_exit: bool = False
    closed: bool = False
    fee_and_slip: D = D(0)
    realized_pnl: D = D(0)
    exits: list[SimulatedExit] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.contracts <= 0:
            raise SimulatedPositionHalted("SIM_POSITION_ZERO_CONTRACTS")
        for name, value in (
            ("size", self.size), ("step", self.step), ("minimum", self.minimum),
        ):
            if value <= 0:
                raise SimulatedPositionHalted("SIM_POSITION_BAD_LOT")
        if self.maximum is not None and self.maximum < self.minimum:
            raise SimulatedPositionHalted("SIM_POSITION_MAX_LT_MIN")
        if self.remaining_contracts < 0:
            self.remaining_contracts = self.contracts

    @property
    def rate(self) -> D:
        return FEE_RATE + self.cost_bps / D(10000)

    def settle_pending(self, *, ts: int, open_: D, turnover: D) -> list[SimulatedExit]:
        """Cover a previously-triggered exit at this bar's OPEN (delayed forced exit).

        Called before admissions, matching the frozen research ordering. While
        pending, no new stop/trail is evaluated.
        """
        if self.closed or not self.pending_exit:
            return []
        if open_ <= 0 or turnover <= 0:
            raise SimulatedPositionHalted("SIM_POSITION_BAD_BAR")
        return self._cover(ts, open_, "delayed_forced_exit", turnover)

    def evaluate_exit(
        self,
        *,
        ts: int,
        open_: D,
        high: D,
        low: D,
        close: D,
        turnover: D,
    ) -> list[SimulatedExit]:
        """Adverse-first SL75/A14/G0.5 exit decision for a non-pending position."""
        if self.closed or self.pending_exit:
            return []
        for value in (open_, high, low, close, turnover):
            if value <= 0:
                raise SimulatedPositionHalted("SIM_POSITION_BAD_BAR")
        if high < max(open_, close) or low > min(open_, close):
            raise SimulatedPositionHalted("SIM_POSITION_BAD_OHLC")

        decision = evaluate_completed_bar(
            entry=float(self.entry_price),
            high=float(high),
            low=float(low),
            trail_active=self.trail_armed,
            best_profit_pct=float(self.best_profit_pct),
            trail_activation_pct=TRAIL_ACTIVATION_PCT,
            trail_gap_pct=TRAIL_GAP_PCT,
        )
        self.best_profit_pct = D(str(decision.best_profit_pct))
        self.trail_armed = decision.trail_active

        if decision.exit_price is None:
            return []
        # Frozen V40 "open_worst" fill: a short that gaps above its stop or
        # trailing threshold covers at the WORSE of the bar open and the
        # trigger, never optimistically at the pre-gap trigger price.
        trigger = D(str(decision.exit_price))
        fill_price = max(open_, trigger)
        reason = (
            "pretrail_stop" if decision.reason == "sl75"
            else "trail" if decision.reason.startswith("trail")
            else decision.reason
        )
        return self._cover(ts, fill_price, reason, turnover)

    def process_bar(
        self,
        *,
        ts: int,
        open_: D,
        high: D,
        low: D,
        close: D,
        turnover: D,
    ) -> list[SimulatedExit]:
        """Convenience wrapper: settle a pending cover, else evaluate the exit.

        Retained for backward compatibility with position-level tests; the
        runtime drives `settle_pending` and `evaluate_exit` separately to
        preserve the frozen funding → trim → pending → admit → exit ordering.
        """
        if self.closed:
            return []
        if self.pending_exit:
            return self.settle_pending(ts=ts, open_=open_, turnover=turnover)
        return self.evaluate_exit(
            ts=ts, open_=open_, high=high, low=low, close=close, turnover=turnover,
        )

    def _cover(
        self, ts: int, price: D, reason: str, turnover: D,
    ) -> list[SimulatedExit]:
        if self.remaining_contracts <= 0:
            return []
        # 5% of strictly-prior completed turnover, in quote USDT, is the fill cap.
        quote_quota = turnover * TURNOVER_FRACTION
        unit_exit_notional = self.step * self.size * price
        take = int(
            (min(D(self.remaining_contracts), quote_quota / unit_exit_notional))
            .to_integral_value(rounding=ROUND_FLOOR)
        )
        if take <= 0:
            self.pending_exit = True
            return []
        if 0 < self.remaining_contracts - take < self._min_units():
            # Do not strand an unclosable sub-minimum residual.
            adjusted = self.remaining_contracts - self._min_units()
            take = adjusted if adjusted >= self._min_units() else 0
        if take <= 0:
            self.pending_exit = True
            return []
        basis = D(take) * self.step * self.size * self.entry_price
        pnl = basis * (D(1) - price / self.entry_price)
        cost = basis * price / self.entry_price * self.rate
        self.fee_and_slip += cost
        self.realized_pnl += pnl - cost
        self.remaining_contracts -= take
        partial = self.remaining_contracts > 0
        self.pending_exit = partial
        if not partial:
            self.closed = True
        self.exits.append(SimulatedExit(
            symbol=self.symbol, exit_ts=ts, price=price, contracts=take,
            notional_entry_basis=basis, reason=reason if not partial else reason + "_partial",
            partial=partial,
        ))
        return [self.exits[-1]]

    def _min_units(self) -> int:
        return int((self.minimum / self.step).to_integral_value(rounding=ROUND_FLOOR))

    def trim(self, ts: int, price: D, fraction: D) -> list[SimulatedExit]:
        """Forced prior-close risk trim at the open price (integer lots + dust).

        Uses the same integer-lot and sub-minimum-residual guards as a normal
        cover, but the reduction is margin-driven (a fraction), not turnover-driven.
        """
        if self.closed:
            return []
        frac = fraction
        if not (D("0") < frac <= D("1")):
            raise SimulatedPositionHalted("SIM_POSITION_BAD_TRIM_FRACTION")
        target = int(
            (D(self.remaining_contracts) * frac)
            .to_integral_value(rounding=ROUND_FLOOR)
        )
        if target <= 0:
            return []
        min_units = self._min_units()
        if 0 < self.remaining_contracts - target < min_units:
            adjusted = self.remaining_contracts - min_units
            target = adjusted if adjusted >= min_units else 0
        if target <= 0:
            return []
        basis = D(target) * self.step * self.size * self.entry_price
        pnl = basis * (D("1") - price / self.entry_price)
        cost = basis * price / self.entry_price * self.rate
        self.fee_and_slip += cost
        self.realized_pnl += pnl - cost
        self.remaining_contracts -= target
        partial = self.remaining_contracts > 0
        if not partial:
            self.closed = True
        self.exits.append(SimulatedExit(
            symbol=self.symbol, exit_ts=ts, price=price, contracts=target,
            notional_entry_basis=basis,
            reason="risk_trim" if not partial else "risk_trim_partial",
            partial=partial,
        ))
        return [self.exits[-1]]


def open_simulated_short(
    *,
    symbol: str,
    signal_id: int,
    entry_price,
    entry_ts: int,
    modeled_notional,
    contract_size,
    volume_step,
    min_volume,
    max_volume,
    cost_bps=100.0,
) -> SimulatedShortPosition:
    """Open a simulated short using the frozen integer-lot quantization.

    ``modeled_notional`` is the admission-sized entry basis in USDT; it is
    quantized down to whole contract steps exactly as the V39.1 research did.
    """
    volume, notional, children = lot_quantize_v39(
        modeled_notional=float(modeled_notional),
        entry_price=float(entry_price),
        contract_size=str(contract_size),
        volume_step=str(volume_step),
        min_volume=str(min_volume),
        max_volume=str(max_volume) if max_volume is not None else None,
    )
    if children == 0 or notional <= 0:
        raise SimulatedPositionHalted("SIM_POSITION_ENTRY_UNQUANTIZABLE")
    contracts = int(volume)
    return SimulatedShortPosition(
        symbol=symbol,
        entry_price=_dec(entry_price),
        entry_ts=entry_ts,
        contracts=contracts,
        size=_dec(contract_size),
        step=_dec(volume_step),
        minimum=_dec(min_volume),
        maximum=_dec(max_volume) if max_volume is not None else None,
        cost_bps=D(str(cost_bps)),
    )
