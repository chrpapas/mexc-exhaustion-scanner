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
from decimal import ROUND_CEILING, ROUND_FLOOR, InvalidOperation
from decimal import Decimal as D
from typing import Any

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
    mark: D = D(0)  # last observed close, for funding; 0 => entry_price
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
        if self.mark <= 0:
            self.mark = self.entry_price

    @property
    def rate(self) -> D:
        return FEE_RATE + self.cost_bps / D(10000)

    def settle_pending(self, *, ts: int, open_: D, quota: Any) -> list[SimulatedExit]:
        """Cover a previously-triggered exit at this bar's OPEN (delayed forced exit).

        Called before admissions, matching the frozen research ordering. While
        pending, no new stop/trail is evaluated.
        """
        if self.closed or not self.pending_exit:
            return []
        if open_ <= 0:
            raise SimulatedPositionHalted("SIM_POSITION_BAD_BAR")
        return self.fill_close(
            ts=ts, price=open_, request_entry_notional=self.entry_basis(),
            reason="delayed_forced_exit", kind="delayed_exit", quota=quota,
        )

    def evaluate_exit(
        self,
        *,
        ts: int,
        open_: D,
        high: D,
        low: D,
        close: D,
        quota: Any,
    ) -> list[SimulatedExit]:
        """Adverse-first SL75/A14/G0.5 exit decision for a non-pending position."""
        if self.closed or self.pending_exit:
            return []
        for value in (open_, high, low, close):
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
        return self.fill_close(
            ts=ts, price=fill_price, request_entry_notional=self.entry_basis(),
            reason=reason, kind="normal_exit", quota=quota,
        )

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
        """Convenience wrapper (position-level tests only).

        Builds a single-symbol shared quota from the prior turnover so a lone
        position can be exercised directly. The runtime uses ``fill_close`` /
        ``settle_pending`` / ``evaluate_exit`` with a shared ``BarQuota``.
        """
        class _Quota:
            def __init__(self, sym, turnover):
                self._sym = sym
                self._q = turnover * TURNOVER_FRACTION
                self._used = D(0)
            def free(self, symbol):
                return max(D(0), self._q - self._used)
            def consume(self, symbol, amount):
                take = min(max(D(0), amount), self.free(symbol))
                self._used += take
                return take
        quota = _Quota(self.symbol, turnover)
        if self.closed:
            return []
        if self.pending_exit:
            return self.settle_pending(ts=ts, open_=open_, quota=quota)
        return self.evaluate_exit(
            ts=ts, open_=open_, high=high, low=low, close=close, quota=quota,
        )

    def fill_close(
        self,
        *,
        ts: int,
        price: D,
        request_entry_notional: Any,
        reason: str,
        kind: str,
        quota: Any,
    ) -> list[SimulatedExit]:
        """Faithful V39.1 integer-lot cover subject to a shared turnover quota.

        ``quota`` provides ``free(symbol)`` and ``consume(symbol, amount)`` in
        mark USDT, shared across entry/normal-exit/delayed-exit/trim for the same
        symbol and bar. Reproduces the V39.1 full-close unit shortcut, sub-cent
        rounding recovery, and the sub-minimum-residual (dust) invariant.
        """
        if self.closed or self.remaining_contracts <= 0:
            return []
        if price <= 0:
            raise SimulatedPositionHalted("SIM_POSITION_BAD_EXIT_PRICE")
        request_entry_notional = D(str(request_entry_notional))
        if request_entry_notional <= 0:
            return []
        sz, step, minimum, maximum = self.size, self.step, self.minimum, self.maximum
        available_units = int(
            (D(self.remaining_contracts) / step).to_integral_value(rounding=ROUND_FLOOR)
        )
        if available_units <= 0:
            raise SimulatedPositionHalted("SIM_POSITION_ZERO_INVENTORY")
        min_units = int((minimum / step).to_integral_value(rounding=ROUND_CEILING))
        unit_exit_notional = step * sz * price
        free = quota.free(self.symbol)
        full_marked = unit_exit_notional * available_units
        remaining_notional = D(self.remaining_contracts) * sz * self.entry_price
        request_full = request_entry_notional >= remaining_notional - EPS
        if request_full and free + EPS >= full_marked:
            # Full-close request with ample quota: take the stored units exactly.
            take_units = available_units
        else:
            requested_marked = request_entry_notional * price / self.entry_price
            cash_cap = min(free, requested_marked)
            take_units = min(
                available_units,
                int((cash_cap / unit_exit_notional).to_integral_value(rounding=ROUND_FLOOR)),
            )
            # Recover only sub-cent binary rounding errors, never add volume.
            if take_units < available_units and unit_exit_notional * (take_units + 1) <= cash_cap + EPS:
                take_units += 1
        if 0 < take_units < available_units:
            remaining = available_units - take_units
            if remaining < min_units:
                adjusted = available_units - min_units
                if adjusted >= min_units:
                    take_units = adjusted
                else:
                    take_units = 0
        if take_units < min_units or take_units == 0:
            if kind in ("normal_exit", "delayed_exit"):
                self.pending_exit = True
            return []
        q = step * take_units
        children = self._order_children(q, (sz, step, minimum, maximum))
        if children == 0:
            raise SimulatedPositionHalted("SIM_POSITION_NO_SPLIT_FOR_VALID_LOT")
        close_n = q * sz * self.entry_price
        marked = q * sz * price
        if close_n > remaining_notional + EPS or marked > free + EPS:
            raise SimulatedPositionHalted("SIM_POSITION_OVEREXECUTED")
        pnl = close_n * (D(1) - price / self.entry_price)
        costs = marked * self.rate
        accepted = quota.consume(self.symbol, marked)
        if abs(accepted - marked) > EPS:
            raise SimulatedPositionHalted("SIM_POSITION_QUOTA_CHANGED")
        self.realized_pnl += pnl - costs
        self.fee_and_slip += costs
        left_units = available_units - take_units
        self.remaining_contracts = int((step * left_units).to_integral_value())
        full = left_units == 0
        if left_units and left_units < min_units:
            raise SimulatedPositionHalted("SIM_POSITION_REMAINING_DUST_INVARIANT_BROKEN")
        if full:
            self.closed = True
            self.pending_exit = False
        elif kind in ("normal_exit", "delayed_exit"):
            self.pending_exit = True
        partial = not full
        self.exits.append(SimulatedExit(
            symbol=self.symbol, exit_ts=ts, price=price,
            contracts=int(q.to_integral_value()),
            notional_entry_basis=close_n,
            reason=reason if not partial else reason + "_partial",
            partial=partial,
        ))
        return [self.exits[-1]]

    def trim(self, ts: int, price: D, fraction: D, quota: Any) -> list[SimulatedExit]:
        """Frozen prior-close risk trim: a forced partial cover at the open price.

        The requested entry-basis notional is ``notional × fraction``, and the
        fill goes through the same shared turnover quota and integer-lot /
        residual-contract guards as a normal cover.
        """
        if self.closed:
            return []
        if not (D(0) < fraction <= D(1)):
            raise SimulatedPositionHalted("SIM_POSITION_BAD_TRIM_FRACTION")
        return self.fill_close(
            ts=ts, price=price,
            request_entry_notional=self.entry_basis() * fraction,
            reason="risk_trim", kind="trim", quota=quota,
        )

    def entry_basis(self) -> D:
        return D(self.remaining_contracts) * self.step * self.size * self.entry_price

    def _min_units(self) -> int:
        return int((self.minimum / self.step).to_integral_value(rounding=ROUND_CEILING))

    @staticmethod
    def _order_children(qty: D, meta: tuple[D, D, D, D | None]) -> int:
        """Minimum same-bar/same-price child count (0 = unsplittable)."""
        _, step, minimum, maximum = meta
        units = int((qty / step).to_integral_value(rounding=ROUND_FLOOR))
        if qty != step * units or units == 0:
            return 0
        min_u = int((minimum / step).to_integral_value(rounding=ROUND_CEILING))
        if units < min_u:
            return 0
        if maximum is None:
            return 1
        max_u = int((maximum / step).to_integral_value(rounding=ROUND_FLOOR))
        if max_u < min_u:
            return 0
        n = (units + max_u - 1) // max_u
        if units < n * min_u:
            return 0
        return n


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
