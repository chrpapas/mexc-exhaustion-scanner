"""Isolated, in-memory MEXC futures venue served at the HTTP layer (TEST ONLY).

Every application HTTP client is routed here through ``httpx.MockTransport``:
the application's own request building, HMAC signing, response parsing and
transports run unmodified; only the network endpoint is replaced. Nothing in
this module can reach MEXC. It is a deterministic fixture, not venue evidence:
its matching, stop-trigger and funding semantics are modelled on the current
public MEXC documentation and are NOT a certification of real venue behaviour.

Modelled (hedge mode, CROSS margin, USDT-settled perpetuals):
* signed private GET/POST (futures ``ApiKey``/``Request-Time``/``Signature``)
  and signed Spot V3 GET (``X-MEXC-APIKEY`` + query signature);
* market open-short / close-short orders walking a configurable book, with
  partial fills when depth or price protection runs out (remainder cancelled);
* TP/SL plan orders attached at order creation, amended through
  ``stoporder/change_plan_price``, triggered by ``move_price`` (possibly
  partially, if the ask book is thin) and invalidated when a position closes;
* funding settlement records, history positions, deal details, fees, equity,
  available margin and position margin;
* fault injection for ambiguous outcomes (timeout after execution, timeout
  before execution, HTTP 5xx, ``success=false``, missing ACK).
"""
from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import time
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, ROUND_HALF_UP
from decimal import Decimal as D
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx

FUTURES_HOSTS = {"contract.mexc.com", "api.mexc.com"}
OPEN_SHORT, CLOSE_SHORT = 3, 2
ORDER_FILLED, ORDER_CANCELLED = 3, 4
STOP_UNTRIGGERED, STOP_CANCELLED, STOP_EXECUTED, STOP_INVALIDATED = 1, 2, 3, 4


def _num(value: D) -> float | int:
    """JSON number for a Decimal (MEXC returns JSON numbers)."""
    value = D(value)
    if value == value.to_integral_value():
        return int(value)
    return float(value.quantize(D("0.000000000001")).normalize())


@dataclass
class Contract:
    symbol: str
    contract_size: D
    vol_unit: D = D(1)
    min_vol: D = D(1)
    max_vol: D = D(1000000)
    price_unit: D = D("0.0001")
    max_leverage: int = 20
    min_leverage: int = 1
    position_open_type: int = 3
    api_allowed: bool = True
    state: int = 0

    def row(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol, "displayName": self.symbol,
            "positionOpenType": self.position_open_type,
            "baseCoin": self.symbol.split("_")[0],
            "quoteCoin": "USDT", "settleCoin": "USDT", "futureType": 1,
            "contractSize": _num(self.contract_size),
            "volUnit": _num(self.vol_unit), "minVol": _num(self.min_vol),
            "maxVol": _num(self.max_vol), "priceUnit": _num(self.price_unit),
            "minLeverage": self.min_leverage,
            "maxLeverage": self.max_leverage,
            "countryConfigContractMaxLeverage": self.max_leverage,
            "apiAllowed": self.api_allowed, "state": self.state,
            "takerFeeRate": 0.0004, "makerFeeRate": 0.0,
        }


@dataclass
class Book:
    """Price levels in contracts. Bids absorb short opens; asks absorb closes."""
    bids: list[list[D]] = field(default_factory=list)
    asks: list[list[D]] = field(default_factory=list)
    version: int = 1


@dataclass
class Position:
    position_id: int
    symbol: str
    hold_vol: D
    hold_avg_price: D
    leverage: int
    open_avg_price: D
    created_ms: int
    close_vol: D = D(0)
    close_value: D = D(0)
    realised: D = D(0)
    fees: D = D(0)
    funding: D = D(0)
    state: int = 1
    updated_ms: int = 0

    def row(self, contract: Contract, fair_price: D | None = None) -> dict[str, Any]:
        margin = self.hold_vol * contract.contract_size * self.hold_avg_price / D(self.leverage)
        fair = self.hold_avg_price if fair_price is None else D(fair_price)
        unrealized = ((self.hold_avg_price - fair) * self.hold_vol
                      * contract.contract_size)
        return {
            "positionId": self.position_id, "symbol": self.symbol,
            "positionType": 2, "openType": 2, "state": self.state,
            "holdVol": _num(self.hold_vol), "frozenVol": 0,
            "closeVol": _num(self.close_vol),
            "holdAvgPrice": _num(self.hold_avg_price),
            "openAvgPrice": _num(self.open_avg_price),
            "closeAvgPrice": _num(
                self.close_value / self.close_vol if self.close_vol else D(0)
            ),
            "liquidatePrice": 0, "oim": _num(margin), "im": _num(margin),
            "unRealizedPnl": _num(unrealized),
            "holdFee": _num(self.funding), "realised": _num(self.realised),
            "totalFee": _num(self.fees),
            "leverage": self.leverage, "createTime": self.created_ms,
            "updateTime": self.updated_ms or self.created_ms,
            "autoAddIm": False,
        }


class VenueFault(Exception):
    pass


class IsolatedMexcVenue:
    """Deterministic MEXC futures account + market (single sub-account)."""

    def __init__(
        self, *, api_key: str, api_secret: str, uid: str = "73000001",
        cash: D | str = "10000", leverage: int = 3, taker_fee_rate: str = "0.0004",
        price_protection: str = "0.05",
        permissions: str = (
            "SPOT_ACCOUNT_READ,CONTRACT_ACCOUNT_READ,CONTRACT_DEAL_READ,"
            "CONTRACT_DEAL_WRITE"
        ),
    ) -> None:
        self.api_key, self.api_secret, self.uid = api_key, api_secret, uid
        self.permissions = permissions
        self.cash = D(cash)
        self.leverage = leverage
        self.taker_fee_rate = D(taker_fee_rate)
        self.price_protection = D(price_protection)
        self.position_mode = 1
        self.uid_sequence: list[str | int] = []          # successive /api/v3/uid answers
        self.risk_max_leverage: int | None = None  # account tier cap (None: contract)
        self.funding_count_lie = 0                 # inflate funding totalCount
        # Unverified real-venue semantics, selectable per test.
        self.stop_aggregation = "per_order"      # per_order | merge | replace
        self.stop_trigger_scope = "own_vol"      # own_vol | position
        self.contracts: dict[str, Contract] = {}
        self.books: dict[str, Book] = {}
        self.last: dict[str, D] = {}
        self.fair: dict[str, D] = {}
        self.positions: dict[int, Position] = {}
        self.history: list[Position] = []
        self.orders: dict[int, dict[str, Any]] = {}
        self.orders_by_oid: dict[tuple[str, str], int] = {}
        self.deals: dict[int, list[dict[str, Any]]] = {}
        self.stops: dict[int, dict[str, Any]] = {}
        self.funding: list[dict[str, Any]] = []
        self.requests: list[tuple[str, str]] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.rejected: list[tuple[str, str]] = []
        self._faults: list[tuple[str, str]] = []
        self._ids = itertools.count(1000)
        self._clock_offset_ms = 0
        self.frozen_ms: int | None = None

    # ------------------------------------------------------------------
    # Test controls (never reachable over HTTP)
    # ------------------------------------------------------------------
    def now_ms(self) -> int:
        if self.frozen_ms is not None:
            return self.frozen_ms
        return int(time.time() * 1000) + self._clock_offset_ms

    def list_contract(self, contract: Contract, *, price: str | D,
                      depth_vol: str | D = "1000000", levels: int = 5,
                      tick_steps: int = 1) -> None:
        price = D(price)
        self.contracts[contract.symbol] = contract
        self.last[contract.symbol] = self.fair[contract.symbol] = price
        self.set_book(contract.symbol, price=price, depth_vol=depth_vol,
                      levels=levels, tick_steps=tick_steps)

    def set_book(self, symbol: str, *, price: str | D, depth_vol: str | D,
                 levels: int = 5, tick_steps: int = 1) -> None:
        tick = self.contracts[symbol].price_unit * tick_steps
        price, vol = D(price), D(depth_vol)
        book = self.books.setdefault(symbol, Book())
        book.bids = [[price - tick * (i + 1), vol] for i in range(levels)]
        book.asks = [[price + tick * (i + 1), vol] for i in range(levels)]
        book.version += 1

    def inject(self, path_suffix: str, mode: str) -> None:
        """Queue one fault for the next request whose path ends with suffix.

        modes: timeout_after (execute, then the client times out),
        timeout_before (time out without executing), http_500,
        success_false, no_ack (execute, return data=null).
        """
        self._faults.append((path_suffix, mode))

    def move_price(self, symbol: str, price: str | D, *, rebook: bool = True) -> list[int]:
        """Move last/fair price; trigger short stop-losses at or below it.

        ``rebook`` re-centres the book on the new price (same depth); pass
        False to keep a book prepared with ``set_asks``/``thin_bids``.
        """
        price = D(price)
        self.last[symbol] = self.fair[symbol] = price
        if rebook:
            book = self.books[symbol]
            levels = max(len(book.asks), 1)
            depth = sum(level[1] for level in book.asks) or D("1000000")
            self.set_book(symbol, price=price, depth_vol=depth / levels, levels=levels)
        fired = []
        for stop in sorted(self.stops.values(), key=lambda s: s["id"]):
            if (
                stop["symbol"] == symbol and stop["state"] == STOP_UNTRIGGERED
                and price >= D(str(stop["stopLossPrice"]))
            ):
                fired.append(self._trigger_stop(stop, price))
        return fired

    def set_asks(self, symbol: str, levels: list[tuple[str, str]]) -> None:
        """Replace the ask side, e.g. a thin book above a stop (partial cover)."""
        book = self.books[symbol]
        book.asks = [[D(price), D(vol)] for price, vol in levels]
        book.version += 1

    def thin_bids(self, symbol: str, vol: str | D) -> None:
        book = self.books[symbol]
        book.bids = [[book.bids[0][0], D(vol)]]
        book.version += 1

    def settle_funding(self, symbol: str, rate: str | D) -> list[dict[str, Any]]:
        """Settle funding for open positions; a SHORT receives a positive rate."""
        rate = D(rate)
        settle = self.now_ms()
        rows = []
        contract = self.contracts[symbol]
        for pos in self.positions.values():
            if pos.symbol != symbol or pos.hold_vol <= 0:
                continue
            value = pos.hold_vol * contract.contract_size * self.fair[symbol]
            amount = (value * rate).quantize(D("0.00000001"), ROUND_HALF_UP)
            pos.funding += amount
            pos.realised += amount
            self.cash += amount
            row = {
                "id": next(self._ids), "symbol": symbol, "positionType": 2,
                "positionValue": _num(value), "funding": _num(amount),
                "rate": _num(rate), "settleTime": settle,
                "positionId": pos.position_id,
            }
            self.funding.append(row)
            rows.append(row)
        return rows

    # ------------------------------------------------------------------
    # Account economics
    # ------------------------------------------------------------------
    def unrealized(self) -> D:
        total = D(0)
        for pos in self.positions.values():
            size = self.contracts[pos.symbol].contract_size
            total += (pos.hold_avg_price - self.fair[pos.symbol]) * pos.hold_vol * size
        return total

    def position_margin(self) -> D:
        total = D(0)
        for pos in self.positions.values():
            size = self.contracts[pos.symbol].contract_size
            total += pos.hold_vol * size * pos.hold_avg_price / D(pos.leverage)
        return total

    def equity(self) -> D:
        return self.cash + self.unrealized()

    def available(self) -> D:
        return max(D(0), self.equity() - self.position_margin())

    def asset_row(self) -> dict[str, Any]:
        return {
            "currency": "USDT", "positionMargin": _num(self.position_margin()),
            "availableBalance": _num(self.available()),
            "cashBalance": _num(self.cash), "frozenBalance": 0,
            "equity": _num(self.equity()), "unrealized": _num(self.unrealized()),
            "bonus": 0, "debtAmount": 0, "contributeMarginAmount": 0,
            "availableCash": _num(self.available()),
            "availableOpen": _num(self.available()),
        }

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------
    def _walk(self, symbol: str, side_levels: list[list[D]], vol: D,
              reference: D, *, buy: bool) -> tuple[D, D]:
        """Fill up to ``vol`` within price protection; consume the book."""
        limit = (
            reference * (D(1) + self.price_protection) if buy
            else reference * (D(1) - self.price_protection)
        )
        filled, value = D(0), D(0)
        for level in side_levels:
            price, available = level
            if (buy and price > limit) or (not buy and price < limit):
                break
            take = min(vol - filled, available)
            if take <= 0:
                continue
            level[1] -= take
            filled += take
            value += take * price
            if filled >= vol:
                break
        side_levels[:] = [lvl for lvl in side_levels if lvl[1] > 0]
        unit = self.contracts[symbol].vol_unit
        filled = (filled / unit).to_integral_value(ROUND_DOWN) * unit
        return filled, value

    def _record_order(self, *, symbol: str, side: int, vol: D, price: D,
                      external_oid: str | None, position: Position | None,
                      filled: D, value: D, leverage: int,
                      stop_loss: D | None) -> dict[str, Any]:
        order_id = next(self._ids)
        avg = (value / filled) if filled else D(0)
        size = self.contracts[symbol].contract_size
        fee = (filled * size * avg * self.taker_fee_rate).quantize(
            D("0.00000001"), ROUND_HALF_UP,
        )
        now = self.now_ms()
        order = {
            "orderId": str(order_id), "symbol": symbol,
            "positionId": position.position_id if position else 0,
            "price": _num(price), "vol": _num(vol), "leverage": leverage,
            "side": side, "category": 1, "orderType": 5,
            "dealAvgPrice": _num(avg), "dealVol": _num(filled),
            "orderMargin": 0, "takerFee": _num(fee), "makerFee": 0,
            "profit": 0, "feeCurrency": "USDT", "openType": 2,
            "state": ORDER_FILLED if filled == vol else ORDER_CANCELLED,
            "externalOid": external_oid, "errorCode": 0, "usedMargin": 0,
            "createTime": now, "updateTime": now, "positionMode": 1,
        }
        if stop_loss is not None:
            order["stopLossPrice"] = _num(stop_loss)
        self.orders[order_id] = order
        if external_oid:
            self.orders_by_oid[(symbol, external_oid)] = order_id
        self.deals[order_id] = [] if not filled else [{
            "id": next(self._ids), "symbol": symbol, "side": side,
            "vol": _num(filled), "price": _num(avg), "fee": _num(fee),
            "feeCurrency": "USDT", "profit": 0, "isTaker": True,
            "category": 1, "orderId": str(order_id), "timestamp": now,
            "positionMode": 1,
        }]
        self.cash -= fee
        if position is not None:
            position.fees += fee
            position.realised -= fee
        return order

    def _open_short(self, body: dict[str, Any]) -> dict[str, Any]:
        symbol = body["symbol"]
        contract = self.contracts[symbol]
        vol, price = D(str(body["vol"])), D(str(body["price"]))
        # Current MEXC order/create requires leverage when opening a position.
        # The order-level leverage selects the new position's leverage even
        # when the contract's current/default preference (GET position/leverage)
        # is still 1x.  This models that documented per-order behavior, within
        # the contract and current account risk-tier ceiling.
        if type(body.get("leverage")) is not int:
            raise VenueFault("2018:leverage must be provided when opening")
        leverage = body["leverage"]
        stop_loss = (
            D(str(body["stopLossPrice"])) if body.get("stopLossPrice") is not None
            else None
        )
        if (
            vol <= 0 or vol % contract.vol_unit or vol < contract.min_vol
            or vol > contract.max_vol
        ):
            raise VenueFault("2015:order quantity is invalid")
        account_ceiling = min(
            contract.max_leverage,
            self.risk_max_leverage
            if self.risk_max_leverage is not None else contract.max_leverage,
        )
        if not contract.min_leverage <= leverage <= account_ceiling:
            raise VenueFault("2018:leverage does not match position setting")
        if stop_loss is not None and stop_loss <= self.last[symbol]:
            raise VenueFault("2021:stop-loss price invalid for short")
        notional = vol * contract.contract_size * price
        if notional / D(leverage) + notional * self.taker_fee_rate > self.available():
            raise VenueFault("2005:insufficient balance")
        filled, value = self._walk(
            symbol, self.books[symbol].bids, vol, self.last[symbol], buy=False,
        )
        position = next(
            (p for p in self.positions.values() if p.symbol == symbol), None,
        )
        if filled > 0:
            avg = value / filled
            now = self.now_ms()
            if position is None:
                position = Position(
                    position_id=next(self._ids), symbol=symbol, hold_vol=filled,
                    hold_avg_price=avg, open_avg_price=avg, leverage=leverage,
                    created_ms=now,
                )
                self.positions[position.position_id] = position
            else:
                total = position.hold_vol + filled
                position.hold_avg_price = (
                    position.hold_avg_price * position.hold_vol + avg * filled
                ) / total
                position.open_avg_price = position.hold_avg_price
                position.hold_vol = total
                position.updated_ms = now
        order = self._record_order(
            symbol=symbol, side=OPEN_SHORT, vol=vol, price=price,
            external_oid=body.get("externalOid"), position=position,
            filled=filled, value=value, leverage=leverage, stop_loss=stop_loss,
        )
        if stop_loss is not None and filled > 0:
            self._attach_stop(position, filled, stop_loss, int(order["orderId"]))
        return order

    def _attach_stop(self, position: Position, filled: D, price: D, order_id: int) -> None:
        """Attached TP/SL on a later order into an already protected position.

        Real MEXC behaviour here is NOT verified. ``stop_aggregation`` models
        the candidate behaviours the application must survive:
        per_order (one stop per child), merge (the venue folds the new volume
        into the existing stop and re-prices it), replace (the new stop
        cancels the previous one: an under-coverage hazard).
        """
        existing = [
            s for s in self.stops.values()
            if s["positionId"] == position.position_id and s["state"] == STOP_UNTRIGGERED
        ]
        if existing and self.stop_aggregation == "merge":
            stop = existing[0]
            stop.update(vol=_num(D(str(stop["vol"])) + filled),
                        stopLossPrice=_num(price), version=stop["version"] + 1,
                        updateTime=self.now_ms())
            return
        if existing and self.stop_aggregation == "replace":
            for stop in existing:
                stop.update(state=STOP_CANCELLED, isFinished=1, updateTime=self.now_ms())
        self._place_stop(position, filled, price, order_id)

    def _close_short(self, body: dict[str, Any], *, reference: D | None = None) -> dict[str, Any]:
        symbol = body["symbol"]
        vol = D(str(body["vol"]))
        position = next(
            (p for p in self.positions.values() if p.symbol == symbol), None,
        )
        if body.get("positionId") is not None and (
            position is None or int(body["positionId"]) != position.position_id
        ):
            raise VenueFault("2009:position does not exist")
        if position is None or vol <= 0 or vol > position.hold_vol:
            raise VenueFault("2009:close quantity exceeds position")
        filled, value = self._walk(
            symbol, self.books[symbol].asks, vol,
            reference if reference is not None else self.last[symbol], buy=True,
        )
        self._reduce(position, filled, value)
        return self._record_order(
            symbol=symbol, side=CLOSE_SHORT, vol=vol, price=D(str(body["price"])),
            external_oid=body.get("externalOid"), position=position,
            filled=filled, value=value, leverage=position.leverage, stop_loss=None,
        )

    def _reduce(self, position: Position, filled: D, value: D) -> None:
        if filled <= 0:
            return
        size = self.contracts[position.symbol].contract_size
        pnl = (position.hold_avg_price * filled - value) * size
        position.realised += pnl
        position.close_vol += filled
        position.close_value += value
        position.hold_vol -= filled
        position.updated_ms = self.now_ms()
        self.cash += pnl
        if position.hold_vol <= 0:
            position.state = 3
            self.positions.pop(position.position_id, None)
            self.history.append(position)
            for stop in self.stops.values():
                if (
                    stop["positionId"] == position.position_id
                    and stop["state"] == STOP_UNTRIGGERED
                ):
                    stop.update(state=STOP_INVALIDATED, isFinished=1,
                                updateTime=self.now_ms())

    def _place_stop(self, position: Position, vol: D, price: D, order_id: int) -> dict[str, Any]:
        stop_id = next(self._ids)
        now = self.now_ms()
        stop = {
            "id": stop_id, "orderId": order_id, "symbol": position.symbol,
            "positionId": position.position_id, "stopLossPrice": _num(price),
            "takeProfitPrice": None, "state": STOP_UNTRIGGERED,
            "triggerSide": 0, "positionType": 2, "vol": _num(vol),
            "realityVol": 0, "placeOrderId": 0, "errorCode": 0, "version": 1,
            "isFinished": 0, "priceProtect": 0, "profitLossVolType": "SAME",
            "lossTrend": 1, "stopLossReverse": 2, "createTime": now,
            "updateTime": now,
        }
        self.stops[stop_id] = stop
        return stop

    def _trigger_stop(self, stop: dict[str, Any], price: D) -> int:
        position = self.positions.get(stop["positionId"])
        stop.update(state=STOP_EXECUTED, triggerSide=2, isFinished=1,
                    updateTime=self.now_ms())
        if position is None:
            stop["state"] = STOP_INVALIDATED
            return stop["id"]
        vol = min(D(str(stop["vol"])), position.hold_vol)
        if self.stop_trigger_scope == "position":
            vol = position.hold_vol                 # one trigger closes all
        order = self._close_short(
            {"symbol": stop["symbol"], "vol": str(vol), "price": str(price)},
            reference=price,
        )
        stop["realityVol"] = order["dealVol"]
        stop["placeOrderId"] = int(order["orderId"])
        return stop["id"]

    # ------------------------------------------------------------------
    # HTTP surface
    # ------------------------------------------------------------------
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def client(self, base_url: str = "https://api.mexc.com", **kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=base_url, transport=self.transport(), **kwargs)

    def patch_httpx(self, monkeypatch: Any) -> None:
        """Route EVERY httpx.AsyncClient the application builds to this venue."""
        real = httpx.AsyncClient
        venue = self

        class _Routed(real):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                kwargs.pop("transport", None)
                kwargs["transport"] = venue.transport()
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", _Routed)

    @staticmethod
    def _ok(data: Any) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": 0, "data": data})

    @staticmethod
    def _err(code: int, message: str) -> httpx.Response:
        return httpx.Response(200, json={"success": False, "code": code, "message": message})

    def _fault_for(self, path: str) -> str | None:
        for index, (suffix, mode) in enumerate(self._faults):
            if path.endswith(suffix):
                del self._faults[index]
                return mode
        return None

    def _verify_futures(self, request: httpx.Request, parameter_string: str) -> bool:
        key, stamp = request.headers.get("ApiKey"), request.headers.get("Request-Time")
        signature = request.headers.get("Signature")
        if key != self.api_key or not stamp or not signature:
            return False
        expected = hmac.new(
            self.api_secret.encode(), f"{key}{stamp}{parameter_string}".encode(),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, signature)

    def _verify_spot(self, request: httpx.Request) -> bool:
        pairs = parse_qsl(request.url.query.decode(), keep_blank_values=True)
        signature = dict(pairs).get("signature")
        unsigned = urlencode([(k, v) for k, v in pairs if k != "signature"])
        if request.headers.get("X-MEXC-APIKEY") != self.api_key or not signature:
            return False
        expected = hmac.new(
            self.api_secret.encode(), unsigned.encode(), hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, signature)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        self.requests.append((method, path))
        if request.url.host not in FUTURES_HOSTS:
            self.rejected.append((method, path))
            return httpx.Response(404, json={"success": False, "code": 404})
        fault = self._fault_for(path)
        if fault == "timeout_before":
            raise httpx.ReadTimeout("isolated venue timeout", request=request)
        if fault == "http_500":
            return httpx.Response(500, text="isolated venue error")
        if fault == "success_false":
            return self._err(9999, "isolated venue rejection")
        if fault == "reject_leverage" and method == "POST":
            return self._err(2018, "leverage does not match position setting")
        try:
            if path.startswith("/api/v3/"):
                response = self._spot(request, path)
            elif path.startswith("/api/v1/private/"):
                response = self._private(request, method, path)
            elif path.startswith("/api/v1/contract/"):
                response = self._public(request, path)
            else:
                response = httpx.Response(404, json={"success": False, "code": 404})
        except VenueFault as error:
            code, _, message = str(error).partition(":")
            response = self._err(int(code), message)
        if fault == "timeout_after":
            raise httpx.ReadTimeout("isolated venue timeout after execution",
                                    request=request)
        if fault == "no_ack" and method == "POST":
            return self._ok(None)
        if response.status_code == 404:
            self.rejected.append((method, path))
        return response

    def _spot(self, request: httpx.Request, path: str) -> httpx.Response:
        if not self._verify_spot(request):
            return httpx.Response(401, json={"code": 700002, "msg": "Signature invalid"})
        if path == "/api/v3/uid":
            uid = self.uid_sequence.pop(0) if self.uid_sequence else self.uid
            if type(uid) is int and uid == 700022:
                return httpx.Response(400, json={"code": 700022, "msg": "isolated UID read unavailable"})
            return httpx.Response(200, json={"uid": uid})
        if path == "/api/v3/apiKeyInfo":
            return httpx.Response(200, json={
                "accessKey": self.api_key, "status": "VALID",
                "remainingValidity": -999, "permissions": self.permissions,
            })
        return httpx.Response(404, json={"code": 404})

    def _public(self, request: httpx.Request, path: str) -> httpx.Response:
        params = dict(request.url.params)
        if path == "/api/v1/contract/ping":
            return self._ok(self.now_ms())
        if path in ("/api/v1/contract/detail", "/api/v1/contract/detail/country"):
            symbol = params.get("symbol")
            if symbol:
                if symbol not in self.contracts:
                    raise VenueFault("1001:contract does not exist")
                return self._ok(self.contracts[symbol].row())
            return self._ok([c.row() for c in self.contracts.values()])
        if path.startswith("/api/v1/contract/depth/"):
            symbol = path.rsplit("/", 1)[1]
            book = self.books[symbol]
            return self._ok({
                "asks": [[_num(p), _num(v), 1] for p, v in book.asks],
                "bids": [[_num(p), _num(v), 1] for p, v in book.bids],
                "version": book.version, "timestamp": self.now_ms(),
            })
        if path == "/api/v1/contract/ticker":
            symbol = params.get("symbol")
            rows = [
                {"symbol": s, "lastPrice": _num(self.last[s]),
                 "fairPrice": _num(self.fair[s]), "indexPrice": _num(self.fair[s]),
                 "timestamp": self.now_ms()}
                for s in self.contracts if symbol in (None, s)
            ]
            return self._ok(rows[0] if symbol else rows)
        if path.startswith("/api/v1/contract/fair_price/"):
            symbol = path.rsplit("/", 1)[1]
            return self._ok({"symbol": symbol, "fairPrice": _num(self.fair[symbol]),
                             "timestamp": self.now_ms()})
        return httpx.Response(404, json={"success": False, "code": 404})

    def _private(self, request: httpx.Request, method: str, path: str) -> httpx.Response:
        if method == "GET":
            params = parse_qsl(request.url.query.decode(), keep_blank_values=True)
            if not self._verify_futures(request, urlencode(sorted(params))):
                return self._err(602, "signature verification failed")
            return self._private_get(path, dict(params))
        raw = request.content.decode()
        if not self._verify_futures(request, raw):
            return self._err(602, "signature verification failed")
        body = json.loads(raw)
        self.posts.append((path, body))
        return self._private_post(path, body)

    def _private_get(self, path: str, params: dict[str, str]) -> httpx.Response:
        symbol = params.get("symbol")
        if path == "/api/v1/private/position/position_mode":
            return self._ok(self.position_mode)
        if path == "/api/v1/private/account/assets":
            return self._ok([self.asset_row()])
        if path == "/api/v1/private/account/asset/USDT":
            return self._ok(self.asset_row())
        if path == "/api/v1/private/position/leverage":
            return self._ok([
                {"positionType": side, "openType": 2, "leverage": self.leverage,
                 "maxLeverageView": self.risk_max_leverage
                 or self.contracts[symbol].max_leverage,
                 "limitVol": _num(self.contracts[symbol].max_vol), "level": 1,
                 "symbol": symbol}
                for side in (1, 2)
            ])
        if path == "/api/v1/private/account/risk_limit":
            symbols = [symbol] if symbol else list(self.contracts)
            return self._ok({
                s: [{"symbol": s, "positionType": side, "level": 1,
                     "maxVol": _num(self.contracts[s].max_vol), "openType": 2,
                     "leverage": self.leverage,
                     "maxLeverage": self.risk_max_leverage
                     or self.contracts[s].max_leverage,
                     "mmr": 0.01, "imr": 0.05}
                    for side in (1, 2)]
                for s in symbols
            })
        if path == "/api/v1/private/position/open_positions":
            rows = [
                p.row(self.contracts[p.symbol], self.fair[p.symbol])
                for p in self.positions.values()
                if symbol in (None, p.symbol)
                and params.get("positionId") in (None, str(p.position_id))
            ]
            return self._ok(rows)
        if path == "/api/v1/private/order/open_order_total_count":
            stops = sum(1 for s in self.stops.values() if s["state"] == STOP_UNTRIGGERED)
            return self._ok({"sumCount": stops, "limitOrderCount": 0,
                             "stopOrderCount": stops, "planOrderCount": 0,
                             "trackOrderCount": 0})
        if path == "/api/v1/private/stoporder/open_orders":
            return self._ok([
                dict(s) for s in self.stops.values()
                if s["state"] == STOP_UNTRIGGERED and symbol in (None, s["symbol"])
            ])
        if path == "/api/v1/private/stoporder/list/orders":
            finished = params.get("is_finished")
            rows = [
                dict(s) for s in sorted(self.stops.values(), key=lambda s: -s["id"])
                if symbol in (None, s["symbol"])
                and (finished is None or int(finished) == s["isFinished"])
            ]
            page, size = int(params.get("page_num", 1)), int(params.get("page_size", 20))
            return self._ok(rows[(page - 1) * size: page * size])
        if path == "/api/v1/private/position/funding_records":
            rows = [
                r for r in self.funding
                if str(r["positionId"]) == params.get("position_id")
                and symbol in (None, r["symbol"])
            ]
            page, size = int(params.get("page_num", 1)), int(params.get("page_size", 20))
            chunk = rows[(page - 1) * size: page * size]
            count = len(rows) + self.funding_count_lie
            return self._ok({
                "pageSize": size, "totalCount": count,
                "totalPage": (count + size - 1) // size,
                "currentPage": page, "resultList": chunk,
            })
        if path == "/api/v1/private/position/list/history_positions":
            rows = [
                p.row(self.contracts[p.symbol], self.fair[p.symbol])
                for p in reversed(self.history)
                if symbol in (None, p.symbol)
            ]
            page, size = int(params.get("page_num", 1)), int(params.get("page_size", 20))
            chunk = rows[(page - 1) * size: page * size]
            return self._ok({
                "pageSize": size, "totalCount": len(rows),
                "totalPage": (len(rows) + size - 1) // size,
                "currentPage": page, "resultList": chunk,
            })
        if path == "/api/v1/private/order/list/history_orders":
            states = {
                int(value) for value in params.get("states", "").split(",")
                if value.isdigit()
            }
            return self._ok([
                dict(row) for row in self.orders.values()
                if symbol in (None, row.get("symbol"))
                and (not states or row.get("state") in states)
            ])
        if path.startswith("/api/v1/private/order/external/"):
            _, sym, oid = path.rsplit("/", 2)
            order_id = self.orders_by_oid.get((sym, oid))
            return self._ok(dict(self.orders[order_id]) if order_id else None)
        if path.startswith("/api/v1/private/order/get/"):
            order_id = int(path.rsplit("/", 1)[1])
            if order_id not in self.orders:
                raise VenueFault("2040:order does not exist")
            return self._ok(dict(self.orders[order_id]))
        if path.startswith("/api/v1/private/order/deal_details/"):
            return self._ok(list(self.deals.get(int(path.rsplit("/", 1)[1]), [])))
        return httpx.Response(404, json={"success": False, "code": 404})

    def _private_post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        if path == "/api/v1/private/order/create":
            symbol = body.get("symbol")
            if symbol not in self.contracts or not self.contracts[symbol].api_allowed:
                raise VenueFault("1001:contract not tradable via API")
            if body.get("openType") != 2 or body.get("positionMode") not in (1, None):
                raise VenueFault("2019:only hedge-mode CROSS is configured")
            if body.get("type") != 5:
                raise VenueFault("2013:only market orders are modelled")
            oid = body.get("externalOid")
            if oid and (symbol, oid) in self.orders_by_oid:
                raise VenueFault("2036:duplicate externalOid")
            if body.get("side") == OPEN_SHORT:
                order = self._open_short(body)
            elif body.get("side") == CLOSE_SHORT:
                order = self._close_short(body)
            else:
                raise VenueFault("2014:side not modelled")
            return self._ok({"orderId": order["orderId"], "ts": self.now_ms()})
        if path == "/api/v1/private/stoporder/change_plan_price":
            stop = self.stops.get(int(body.get("stopPlanOrderId", 0)))
            if stop is None or stop["state"] != STOP_UNTRIGGERED:
                raise VenueFault("2042:stop order does not exist or is finished")
            price = D(str(body.get("stopLossPrice")))
            if price <= self.last[stop["symbol"]]:
                raise VenueFault("2021:stop-loss price invalid for short")
            stop.update(stopLossPrice=_num(price), version=stop["version"] + 1,
                        updateTime=self.now_ms())
            return self._ok(None)
        if path == "/api/v1/private/stoporder/cancel":
            for item in body.get("orders", []):
                stop = self.stops.get(int(item.get("stopPlanOrderId", 0)))
                if stop is not None and stop["state"] == STOP_UNTRIGGERED:
                    stop.update(state=STOP_CANCELLED, isFinished=1,
                                updateTime=self.now_ms())
            return self._ok(None)
        return httpx.Response(404, json={"success": False, "code": 404})
