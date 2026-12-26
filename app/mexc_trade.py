from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from app.mexc_price_stream import MexcTickerStream

LOGGER = logging.getLogger(__name__)


class MexcTradeError(RuntimeError):
    pass


class MexcTradeRejected(MexcTradeError):
    """Explicit MEXC success=false rejection (never an ambiguous timeout).

    ``api_code`` is the bounded numeric exchange code when present; callers
    must still reconcile by externalOid before treating an outcome as final.
    """

    def __init__(self, message: str, *, api_code: int | None = None) -> None:
        super().__init__(message)
        self.api_code = api_code


@dataclass(frozen=True, slots=True)
class ContractSpec:
    symbol: str
    contract_size: float
    vol_unit: float
    min_vol: float
    max_vol: float
    api_allowed: bool
    position_open_type: int

    def contracts_for_notional(self, notional_usdt: float, price: float) -> float:
        raw = notional_usdt / (price * self.contract_size)
        units = math.floor(raw / self.vol_unit + 1e-12)
        vol = units * self.vol_unit
        if vol < self.min_vol:
            raise MexcTradeError(
                f"notional {notional_usdt:.2f} USDT is below minimum contract volume for {self.symbol}"
            )
        return min(vol, self.max_vol)


_TRANSIENT_GET_HTTP = frozenset((408, 429, 500, 501, 502, 503, 504))
_TRANSIENT_GET_API_CODES = frozenset((500, 501, 510, 604, 801))
_AUTH_PERMISSION_GET_API_CODES = frozenset((
    401, 402, 406, 511, 602, 701, 703,
))


def _response_json(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _nonzero_mexc_error_code(payload: Any) -> int | None:
    if type(payload) is not dict or payload.get("success") is not False:
        return None
    code = payload.get("code")
    return code if type(code) is int and code != 0 else None


def _transient_private_get_failure(
    status: int, payload: Any,
) -> tuple[bool, bool]:
    """Return (retryable, rate_limited) from fixed status/API classes only."""
    api_code = _nonzero_mexc_error_code(payload)
    if status in (401, 403, 418) or api_code in _AUTH_PERMISSION_GET_API_CODES:
        return False, False
    if status == 429 or api_code == 510:
        return True, True
    if status in _TRANSIENT_GET_HTTP:
        return True, False
    if api_code in _TRANSIENT_GET_API_CODES:
        return True, False
    return False, False


# Fixed names only: never emit raw URLs, dynamic IDs, symbols or parameters.
_GET_ENDPOINTS = {
    "/api/v1/private/position/position_mode": "POSITION_MODE",
    "/api/v1/private/account/assets": "ACCOUNT_ASSETS",
    "/api/v1/private/account/asset/USDT": "ACCOUNT_ASSET",
    "/api/v1/private/position/leverage": "POSITION_LEVERAGE",
    "/api/v1/private/account/risk_limit": "RISK_LIMIT",
    "/api/v1/private/position/open_positions": "OPEN_POSITIONS",
    "/api/v1/private/order/open_order_total_count": "OPEN_ORDER_COUNT",
    "/api/v1/private/stoporder/open_orders": "OPEN_STOPS",
    "/api/v1/private/stoporder/list/orders": "STOP_HISTORY",
    "/api/v1/private/position/funding_records": "FUNDING_HISTORY",
    "/api/v1/private/position/list/history_positions": "POSITION_HISTORY",
    "/api/v1/private/order/list/history_orders": "ORDER_HISTORY",
    "/api/v1/contract/ping": "PING",
    "/api/v1/contract/ticker": "TICKER",
    "/api/v1/contract/detail": "CONTRACT_DETAIL",
}
_GET_PREFIXES = (
    ("/api/v1/private/order/external/", "EXTERNAL_ORDER"),
    ("/api/v1/private/order/get/", "ORDER_DETAIL"),
    ("/api/v1/private/order/deal_details/", "ORDER_DEALS"),
    ("/api/v1/contract/depth/", "DEPTH"),
)


def _get_endpoint(path: str) -> str:
    if path in _GET_ENDPOINTS:
        return _GET_ENDPOINTS[path]
    return next((name for prefix, name in _GET_PREFIXES if path.startswith(prefix)), "OTHER")


@dataclass(frozen=True, slots=True)
class MexcGetFailure:
    endpoint: str
    http_status: int | None
    api_code: int | None
    failure_class: str
    retryable: bool


def _get_diagnostic(path: str, status: int | None, payload: Any,
                    category: str, retryable: bool) -> MexcGetFailure:
    # Diagnostics do not relax retry classification. Capture a bounded code
    # even when the exchange's error envelope lacks a success field.
    code = payload.get("code") if type(payload) is dict else None
    if type(code) is str and len(code) <= 8 and code.lstrip("-").isascii() and code.lstrip("-").isdigit():
        try:
            code = int(code)
        except ValueError:
            code = None
    return MexcGetFailure(
        _get_endpoint(path),
        status if type(status) is int and 100 <= status <= 599 else None,
        code if type(code) is int and -9999999 <= code <= 9999999 else None,
        category, retryable,
    )


def _emit_get_failure(diagnostic: MexcGetFailure, attempt: int,
                      retrying: bool, error: Exception | None = None) -> None:
    if error is not None:
        error.mexc_get_failure = diagnostic
    print(json.dumps({
        "status": "MEXC_GET_FAILURE", "endpoint": diagnostic.endpoint,
        "http_status": diagnostic.http_status, "mexc_error_code": diagnostic.api_code,
        "failure_class": diagnostic.failure_class, "attempt": attempt + 1,
        "retrying": retrying, "retry_exhausted": diagnostic.retryable and not retrying,
    }, sort_keys=True), flush=True)


def _emit_get_recovery(path: str, attempt: int) -> None:
    if attempt:
        print(json.dumps({"status": "MEXC_GET_RECOVERED", "endpoint": _get_endpoint(path),
                          "attempt": attempt + 1}, sort_keys=True), flush=True)


def get_failure_evidence(error: BaseException) -> MexcGetFailure | None:
    """Inspect local typed read diagnostics through bounded exception wrappers."""
    current = error
    for _ in range(4):
        if current is None:
            break
        diagnostic = getattr(current, "mexc_get_failure", None)
        if type(diagnostic) is MexcGetFailure:
            return diagnostic
        current = current.__cause__ or current.__context__
    return None


class MexcTradeClient:
    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        api_secret: str | None = None,
        *,
        ws_url: str = "wss://contract.mexc.com/edge",
        get_retries: int = 0,
        public_get_retries: int = 0,
    ) -> None:
        if type(get_retries) is not int or not 0 <= get_retries <= 3:
            raise ValueError("MEXC_PRIVATE_GET_RETRIES_INVALID")
        self.get_retries = get_retries
        if type(public_get_retries) is not int or not 0 <= public_get_retries <= 3:
            raise ValueError("MEXC_PUBLIC_GET_RETRIES_INVALID")
        self.public_get_retries = public_get_retries
        self.api_key = api_key
        self.api_secret = api_secret
        self.ticker_stream = MexcTickerStream(ws_url)
        self.client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(20.0),
            headers={"User-Agent": "mexc-exhaustion-multislot-trader/1.2.0", "Language": "en-US"},
        )
        self._spec_cache: dict[str, ContractSpec] = {}
        self._get_metrics: dict[str, dict[str, int | float]] = {}
        self._mutation_lock = asyncio.Lock()
        self._last_mutation_at = 0.0

    async def close(self) -> None:
        await self.ticker_stream.close()
        await self.client.aclose()

    async def _measured_get(self, path: str, attempt: int, **kwargs: Any) -> Any:
        # Bounded in-memory transport counters: fixed endpoint labels only.
        bucket = self._get_metrics.setdefault(_get_endpoint(path), {
            "attempts": 0, "retries": 0, "transport_errors": 0, "http_non_2xx": 0,
            "latency_ms_total": 0.0, "latency_ms_max": 0.0,
        })
        bucket["attempts"] += 1
        bucket["retries"] += int(attempt > 0)
        started = time.monotonic()
        try:
            response = await self.client.get(path, **kwargs)
            bucket["http_non_2xx"] += int(not 200 <= response.status_code < 300)
            return response
        except httpx.TransportError:
            bucket["transport_errors"] += 1
            raise
        finally:
            elapsed = max(0.0, (time.monotonic() - started) * 1000.0)
            bucket["latency_ms_total"] += elapsed
            bucket["latency_ms_max"] = max(bucket["latency_ms_max"], elapsed)

    def take_get_metrics(self) -> dict[str, dict[str, int | float]]:
        """Return interval counters and reset; never log requests or responses."""
        metrics = self._get_metrics
        self._get_metrics = {}
        return {endpoint: {key: round(value, 2) if type(value) is float else value
                           for key, value in bucket.items()}
                for endpoint, bucket in metrics.items()}

    async def _public_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        for attempt in range(self.public_get_retries + 1):
            try:
                response = await self._measured_get(path, attempt, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as error:
                retryable = isinstance(error, (httpx.TimeoutException, httpx.NetworkError,
                                               httpx.RemoteProtocolError))
                retrying = retryable and attempt < self.public_get_retries
                diagnostic = _get_diagnostic(path, None, None,
                                             "TRANSIENT_TRANSPORT" if retryable else "TRANSPORT_REJECTED",
                                             retryable)
                _emit_get_failure(diagnostic, attempt, retrying, None if retrying else error)
                if retrying:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as error:
                payload = _response_json(response)
                retryable, rate_limited = _transient_private_get_failure(response.status_code, payload)
                retrying = retryable and attempt < self.public_get_retries
                diagnostic = _get_diagnostic(path, response.status_code, payload,
                                             "TRANSIENT_HTTP" if retryable else "HTTP_REJECTED", retryable)
                _emit_get_failure(diagnostic, attempt, retrying, None if retrying else error)
                if retrying:
                    await asyncio.sleep((3.0 if rate_limited else 1.0) * (attempt + 1))
                    continue
                raise
            try:
                payload = response.json()
            except Exception as error:
                diagnostic = _get_diagnostic(path, response.status_code, None, "RESPONSE_INVALID", False)
                _emit_get_failure(diagnostic, attempt, False, error)
                raise
            if isinstance(payload, dict) and payload.get("success") is False:
                retryable, rate_limited = _transient_private_get_failure(response.status_code, payload)
                retrying = retryable and attempt < self.public_get_retries
                error = MexcTradeError(f"MEXC error {payload.get('code')}: {payload.get('message')}")
                diagnostic = _get_diagnostic(path, response.status_code, payload,
                                             "TRANSIENT_API" if retryable else "API_REJECTED", retryable)
                _emit_get_failure(diagnostic, attempt, retrying, None if retrying else error)
                if retrying:
                    await asyncio.sleep((3.0 if rate_limited else 1.0) * (attempt + 1))
                    continue
                raise error
            _emit_get_recovery(path, attempt)
            return payload.get("data", payload) if isinstance(payload, dict) else payload
        raise MexcTradeError("MEXC public GET retries exhausted")

    def _auth_headers(self, timestamp: str, parameter_string: str) -> dict[str, str]:
        if not self.api_key or not self.api_secret:
            raise MexcTradeError("MEXC API credentials are not configured")
        target = f"{self.api_key}{timestamp}{parameter_string}".encode()
        signature = hmac.new(self.api_secret.encode(), target, hashlib.sha256).hexdigest()
        return {
            "ApiKey": self.api_key,
            "Request-Time": timestamp,
            "Signature": signature,
            "Recv-Window": "10",
            "Content-Type": "application/json",
        }

    async def _private_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        parameter_string = urlencode(sorted(params.items()))
        for attempt in range(self.get_retries + 1):
            timestamp = str(int(time.time() * 1000))
            try:
                response = await self._measured_get(
                    path, attempt, params=params,
                    headers=self._auth_headers(timestamp, parameter_string),
                )
            except (httpx.TimeoutException, httpx.TransportError) as error:
                retryable = isinstance(error, (httpx.TimeoutException, httpx.NetworkError,
                                               httpx.RemoteProtocolError))
                retrying = retryable and attempt < self.get_retries
                diagnostic = _get_diagnostic(path, None, None,
                                             "TRANSIENT_TRANSPORT" if retryable else "TRANSPORT_REJECTED",
                                             retryable)
                _emit_get_failure(diagnostic, attempt, retrying, None if retrying else error)
                if retrying:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                raise
            if response.status_code >= 400:
                error_payload = _response_json(response)
                retryable, rate_limited = _transient_private_get_failure(
                    response.status_code, error_payload,
                )
                retrying = retryable and attempt < self.get_retries
                diagnostic = _get_diagnostic(path, response.status_code, error_payload,
                                             "TRANSIENT_HTTP" if retryable else "HTTP_REJECTED", retryable)
                if retrying:
                    _emit_get_failure(diagnostic, attempt, True)
                    await asyncio.sleep(
                        (3.0 if rate_limited else 1.0) * (attempt + 1)
                    )
                    continue
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as error:
                    _emit_get_failure(diagnostic, attempt, False, error)
                    raise
            try:
                payload = response.json()
            except Exception as error:
                diagnostic = _get_diagnostic(path, response.status_code, None, "RESPONSE_INVALID", False)
                _emit_get_failure(diagnostic, attempt, False, error)
                raise
            if not isinstance(payload, dict) or payload.get("success") is not True:
                retryable, rate_limited = _transient_private_get_failure(
                    response.status_code, payload,
                )
                retrying = retryable and attempt < self.get_retries
                diagnostic = _get_diagnostic(path, response.status_code, payload,
                                             "TRANSIENT_API" if retryable else "API_REJECTED", retryable)
                error = MexcTradeError(
                    f"MEXC private GET failed: {payload.get('code') if isinstance(payload, dict) else ''} "
                    f"{payload.get('message') if isinstance(payload, dict) else payload}"
                )
                _emit_get_failure(diagnostic, attempt, retrying, None if retrying else error)
                if retrying:
                    await asyncio.sleep(
                        (3.0 if rate_limited else 1.0) * (attempt + 1)
                    )
                    continue
                raise error
            _emit_get_recovery(path, attempt)
            return payload.get("data")
        raise MexcTradeError("MEXC private GET retries exhausted")

    async def _private_post(self, path: str, body: dict[str, Any], *, throttle: bool = True) -> Any:
        body = {k: v for k, v in body.items() if v is not None}
        if throttle:
            async with self._mutation_lock:
                wait = 0.55 - (time.monotonic() - self._last_mutation_at)
                if wait > 0:
                    await asyncio.sleep(wait)
                result = await self._private_post(path, body, throttle=False)
                self._last_mutation_at = time.monotonic()
                return result
        raw = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        timestamp = str(int(time.time() * 1000))
        response = await self.client.post(
            path, content=raw, headers=self._auth_headers(timestamp, raw)
        )
        if response.status_code >= 400:
            error_payload = _response_json(response)
            if isinstance(error_payload, dict) and error_payload.get("success") is False:
                raw_code = error_payload.get("code")
                api_code = raw_code if type(raw_code) is int else None
                raise MexcTradeRejected(
                    f"MEXC private POST rejected: {api_code if api_code is not None else ''} "
                    f"{error_payload.get('message') if isinstance(error_payload.get('message'), str) else ''}",
                    api_code=api_code,
                )
            response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("success") is not True:
            if isinstance(payload, dict) and payload.get("success") is False:
                raw_code = payload.get("code")
                api_code = raw_code if type(raw_code) is int else None
                raise MexcTradeRejected(
                    f"MEXC private POST rejected: {api_code if api_code is not None else ''} "
                    f"{payload.get('message') if isinstance(payload.get('message'), str) else ''}",
                    api_code=api_code,
                )
            raise MexcTradeError(
                f"MEXC private POST failed: {payload.get('code') if isinstance(payload, dict) else ''}"
            )
        return payload.get("data")

    async def ping(self) -> int:
        data = await self._public_get("/api/v1/contract/ping")
        return int(data)

    async def last_price(self, symbol: str) -> float:
        try:
            return await self.ticker_stream.last_price(symbol)
        except Exception as exc:
            LOGGER.warning("Ticker WebSocket unavailable for %s (%s); using REST fallback", symbol, exc)
            return await self._rest_last_price(symbol)

    async def _rest_last_price(self, symbol: str) -> float:
        delay = 1.0
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                data = await self._public_get("/api/v1/contract/ticker", {"symbol": symbol})
                if isinstance(data, list):
                    data = next((row for row in data if str(row.get("symbol")) == symbol), None)
                if not isinstance(data, dict) or not data.get("lastPrice"):
                    raise MexcTradeError(f"No ticker for {symbol}")
                return float(data["lastPrice"])
            except MexcTradeError as exc:
                last_error = exc
                if "510" not in str(exc) or attempt == 2:
                    raise
                await asyncio.sleep(delay)
                delay *= 2.0
        raise MexcTradeError(f"No ticker for {symbol}: {last_error}")

    async def refresh_contract_specs(self) -> None:
        data = await self._public_get("/api/v1/contract/detail")
        rows = data if isinstance(data, list) else [data]
        for row in rows:
            if not isinstance(row, dict) or not row.get("symbol") or not row.get("contractSize"):
                continue
            symbol = str(row["symbol"])
            self._spec_cache[symbol] = ContractSpec(
                symbol=symbol,
                contract_size=float(row["contractSize"]),
                vol_unit=float(row.get("volUnit") or 1),
                min_vol=float(row.get("minVol") or 1),
                max_vol=float(row.get("maxVol") or 1e18),
                api_allowed=bool(row.get("apiAllowed", False)),
                position_open_type=int(row.get("positionOpenType") or 3),
            )

    async def contract_spec(self, symbol: str) -> ContractSpec:
        cached = self._spec_cache.get(symbol)
        if cached is not None:
            return cached
        data = await self._public_get("/api/v1/contract/detail", {"symbol": symbol})
        rows = data if isinstance(data, list) else [data]
        row = next((r for r in rows if isinstance(r, dict) and str(r.get("symbol")) == symbol), None)
        if row is None:
            raise MexcTradeError(f"No contract spec for {symbol}")
        spec = ContractSpec(
            symbol=symbol,
            contract_size=float(row["contractSize"]),
            vol_unit=float(row.get("volUnit") or 1),
            min_vol=float(row.get("minVol") or 1),
            max_vol=float(row.get("maxVol") or 1e18),
            api_allowed=bool(row.get("apiAllowed", False)),
            position_open_type=int(row.get("positionOpenType") or 3),
        )
        self._spec_cache[symbol] = spec
        return spec

    async def usdt_asset(self) -> dict[str, Any]:
        data = await self._private_get("/api/v1/private/account/asset/USDT")
        if not isinstance(data, dict):
            raise MexcTradeError("Unexpected USDT asset response")
        return data

    async def usdt_equity(self) -> float:
        return float((await self.usdt_asset()).get("equity") or 0.0)

    async def usdt_available_balance(self) -> float:
        """Return spendable USDT in the MEXC futures account.

        MEXC currently exposes ``availableBalance`` on the contract asset endpoint.
        The fallbacks cover older/variant payload names without guessing from equity.
        """
        asset = await self.usdt_asset()
        for key in ("availableBalance", "availableCash", "available"): 
            value = asset.get(key)
            if value is None or value == "":
                continue
            try:
                return max(0.0, float(value))
            except (TypeError, ValueError):
                continue
        # If no explicit availability field is present, fail closed rather than sizing
        # live orders from total equity that may already be committed as margin.
        raise MexcTradeError("MEXC USDT asset response has no usable available-balance field")

    async def open_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        data = await self._private_get("/api/v1/private/position/open_positions", {"symbol": symbol})
        return [row for row in (data or []) if isinstance(row, dict)]

    async def position_mode(self) -> int | None:
        data = await self._private_get("/api/v1/private/position/position_mode")
        if isinstance(data, dict):
            data = data.get("positionMode") or data.get("mode")
        if isinstance(data, (int, float, str)) and str(data).strip():
            try:
                return int(data)
            except (TypeError, ValueError):
                return None
        # Some current MEXC documentation examples for this endpoint are inconsistent;
        # an unparseable response is treated as unknown rather than guessed.
        return None

    async def order(self, order_id: int) -> dict[str, Any]:
        data = await self._private_get(f"/api/v1/private/order/get/{order_id}")
        if not isinstance(data, dict):
            raise MexcTradeError(f"Unexpected order response for {order_id}")
        return data

    async def submit_market_short(
        self, *, symbol: str, contracts: float, open_type: int, reference_price: float,
        external_oid: str, leverage: int = 1,
    ) -> int:
        data = await self._private_post(
            "/api/v1/private/order/create",
            {
                "symbol": symbol,
                "price": reference_price,
                "vol": contracts,
                "leverage": leverage,
                "side": 3,
                "type": 5,
                "openType": open_type,
                "externalOid": external_oid,
                "positionMode": 1,
            },
        )
        order_id = data.get("orderId") if isinstance(data, dict) else data
        return int(order_id)

    async def close_market_short(
        self, *, symbol: str, contracts: float, open_type: int, reference_price: float,
        position_id: int | None, external_oid: str, leverage: int = 1,
    ) -> int:
        data = await self._private_post(
            "/api/v1/private/order/create",
            {
                "symbol": symbol,
                "price": reference_price,
                "vol": contracts,
                "leverage": leverage,
                "side": 2,
                "type": 5,
                "openType": open_type,
                "positionId": position_id,
                "externalOid": external_oid,
                "positionMode": 1,
            },
        )
        order_id = data.get("orderId") if isinstance(data, dict) else data
        return int(order_id)

    async def place_position_stop(
        self, *, position_id: int, contracts: float, stop_price: float
    ) -> int:
        data = await self._private_post(
            "/api/v1/private/stoporder/place",
            {
                "lossTrend": 1,
                "profitTrend": 1,
                "positionId": position_id,
                "vol": contracts,
                "stopLossPrice": stop_price,
                "priceProtect": 0,
                # Current MEXC reference documents these optional fields and
                # stopLossType (conditional requirement), but prior pilot
                # rejected this combination. DO NOT use this method for a
                # live pilot until its venue semantics are verified.
                "profitLossVolType": "SAME",
                "volType": 2,
                "stopLossReverse": 2,
                "stopLossType": 0,
            },
        )
        if isinstance(data, list) and data:
            data = data[0].get("id") if isinstance(data[0], dict) else data[0]
        if isinstance(data, dict):
            data = data.get("id") or data.get("stopPlanOrderId")
        return int(data)

    async def modify_position_stop(self, *, stop_order_id: int, stop_price: float) -> None:
        await self._private_post(
            "/api/v1/private/stoporder/change_plan_price",
            {"stopPlanOrderId": stop_order_id, "lossTrend": 1, "stopLossPrice": stop_price},
        )

    async def cancel_position_stop(self, stop_order_id: int) -> None:
        await self._private_post(
            "/api/v1/private/stoporder/cancel",
            {"orders": [{"stopPlanOrderId": stop_order_id}]},
        )

    async def open_stop_orders(self, symbol: str | None = None) -> list[dict[str, Any]]:
        data = await self._private_get(
            "/api/v1/private/stoporder/open_orders", {"symbol": symbol}
        )
        return [row for row in (data or []) if isinstance(row, dict)]

    async def stop_orders(self, *, symbol: str, finished: bool | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"symbol": symbol, "page_num": 1, "page_size": 100}
        if finished is not None:
            params["is_finished"] = 1 if finished else 0
        data = await self._private_get("/api/v1/private/stoporder/list/orders", params)
        if isinstance(data, dict):
            data = data.get("resultList") or data.get("rows") or []
        return [row for row in (data or []) if isinstance(row, dict)]
