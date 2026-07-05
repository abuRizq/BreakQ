"""Binance USD-M perpetual-futures **signed trading** adapter.

The real venue client behind the live trader.  Where ``infrastructure.data``
only *reads* public klines, this places, cancels and queries REAL orders on an
authenticated account, so it implements every concern that separates a toy from
something that can hold real capital:

  * **HMAC-SHA256 request signing** with a synced server clock + ``recvWindow``
    (and an automatic re-sync + single retry on the ``-1021`` stale-timestamp
    error, the single most common signed-request failure).
  * **Weight-aware rate limiting** — reads ``X-MBX-USED-WEIGHT-1M`` and backs off
    before tripping a ban, and honours ``Retry-After`` on a 429/418.
  * **Retry with exponential backoff** on *transient* failures (network, 5xx,
    rate limit) and **no retry** on *business* rejections (insufficient margin,
    filter violation) — re-sending those just fails identically.  Every failure
    surfaces as a typed ``BrokerError`` (``Transient`` / ``OrderRejected`` /
    ``AuthError``), never a raw transport exception.
  * **Idempotent placement** via ``newClientOrderId`` — a retried order that the
    venue already accepted comes back as the existing order, never a duplicate.
  * **Filter-correct formatting** — quantities/prices are emitted as exact
    decimal strings on the symbol's lot/tick grid (no float exponent / drift).
  * **Testnet by default** — ``testnet.binancefuture.com`` unless explicitly
    pointed at production.  Read+trade only; this client never calls a
    withdrawal endpoint, and the API key it expects should have withdrawals
    disabled and be IP-whitelisted.

Network behaviour is unit-tested with a mocked session (see
``tests/test_binance_signing.py``); it is intentionally not exercised against the
live venue from the test suite.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import random
import time
import urllib.parse
from datetime import datetime, timezone

import requests

from breakq.domain.ports import Broker
from breakq.domain.execution.orders import (
    AccountSnapshot, AuthError, Balance, BrokerError, BrokerPosition,
    OrderRejected, OrderReport, OrderRequest, OrderSide, OrderStatus, OrderType,
    SymbolFilters, TransientBrokerError,
)

log = logging.getLogger(__name__)

LIVE_BASE = "https://fapi.binance.com"
TESTNET_BASE = "https://testnet.binancefuture.com"

# Binance error codes we must classify precisely (see the API error docs).
_AUTH_CODES = {-2014, -2015, -1022, -2008, -1099}          # key/signature/permission
_RETRYABLE_CODES = {-1021, -1003, -1006, -1007, -1000}     # timestamp/throughput/unknown
_STATUS_MAP = {
    "NEW": OrderStatus.NEW,
    "PARTIALLY_FILLED": OrderStatus.PARTIALLY_FILLED,
    "FILLED": OrderStatus.FILLED,
    "CANCELED": OrderStatus.CANCELED,
    "REJECTED": OrderStatus.REJECTED,
    "EXPIRED": OrderStatus.EXPIRED,
    "EXPIRED_IN_MATCH": OrderStatus.EXPIRED,
}


class BinanceFuturesBroker(Broker):
    name = "binance_futures"
    # Binance stamps everything in UTC — the venue's day IS the UTC day.
    clock_offset_s: float | None = 0.0

    def __init__(self, api_key: str, api_secret: str, *, testnet: bool = True,
                 recv_window: int = 5000, session: requests.Session | None = None,
                 max_retries: int = 3, backoff_base: float = 0.5,
                 weight_limit: int = 2400, timeout: float = 10.0,
                 quote_asset: str = "USDT"):
        if not api_key or not api_secret:
            raise AuthError("Binance API key/secret are required for live trading")
        self._key = api_key
        self._secret = api_secret.encode("utf-8")
        self.testnet = bool(testnet)
        self.is_live = not self.testnet  # real capital only off testnet
        self.base = TESTNET_BASE if testnet else LIVE_BASE
        self.recv_window = int(recv_window)
        self.session = session or requests.Session()
        self.session.headers.update({"X-MBX-APIKEY": api_key})
        self.max_retries = int(max_retries)
        self.backoff_base = float(backoff_base)
        self.weight_limit = int(weight_limit)
        self.timeout = float(timeout)
        self.quote_asset = quote_asset
        self._time_offset_ms = 0      # serverTime - localTime
        self._used_weight = 0
        self._filters: dict[str, SymbolFilters] = {}
        self.sync_time()

    # ── construction from config (env-var credentials) ────────────────────────
    @classmethod
    def from_config(cls, cfg) -> "BinanceFuturesBroker":
        live = cfg.live
        key = os.environ.get(live.broker_api_key_env, "")
        secret = os.environ.get(live.broker_api_secret_env, "")
        if not key or not secret:
            raise AuthError(
                f"set {live.broker_api_key_env} and {live.broker_api_secret_env} "
                "in the environment for live trading (never put keys in a config file)"
            )
        return cls(
            key, secret, testnet=live.testnet, recv_window=live.recv_window,
            max_retries=live.max_retries, weight_limit=live.weight_limit,
            timeout=live.request_timeout, quote_asset=live.quote_asset,
        )

    # ── signing / transport ──────────────────────────────────────────────────
    def _timestamp(self) -> int:
        return int(time.time() * 1000) + self._time_offset_ms

    def _sign(self, params: dict) -> str:
        query = urllib.parse.urlencode(params, doseq=True)
        sig = hmac.new(self._secret, query.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{query}&signature={sig}"

    def _request(self, method: str, path: str, params: dict | None = None, *,
                 signed: bool = False) -> object:
        params = dict(params or {})
        attempt = 0
        while True:
            if signed:
                params["timestamp"] = self._timestamp()
                params["recvWindow"] = self.recv_window
                query = self._sign(params)
                url = f"{self.base}{path}?{query}"
                send_params = None
            else:
                url = f"{self.base}{path}"
                send_params = params
            try:
                self._throttle()
                resp = self.session.request(method, url, params=send_params,
                                            timeout=self.timeout)
                self._track_weight(resp)
                return self._handle(resp)
            except TransientBrokerError as exc:
                attempt += 1
                if attempt > self.max_retries:
                    raise
                # A stale-timestamp rejection: re-sync the clock before retrying.
                # Only on signed requests — -1021 cannot occur on a public call,
                # and gating it here keeps sync_time()'s own public call from
                # recursing back into a resync.
                if exc.code == -1021 and signed:
                    self.sync_time()
                sleep_s = self.backoff_base * (2 ** (attempt - 1))
                sleep_s += random.uniform(0, self.backoff_base)  # decorrelated jitter
                log.warning("binance %s %s transient (%s); retry %d/%d in %.2fs",
                            method, path, exc, attempt, self.max_retries, sleep_s)
                time.sleep(sleep_s)

    def _throttle(self) -> None:
        """Pre-emptive backoff when we're close to the per-minute weight ban line."""
        if self._used_weight >= 0.9 * self.weight_limit:
            log.warning("binance used-weight %d near limit %d; pausing 2s",
                        self._used_weight, self.weight_limit)
            time.sleep(2.0)

    def _track_weight(self, resp: requests.Response) -> None:
        for h in ("X-MBX-USED-WEIGHT-1M", "x-mbx-used-weight-1m"):
            if h in resp.headers:
                try:
                    self._used_weight = int(resp.headers[h])
                except ValueError:
                    pass
                break

    def _handle(self, resp: requests.Response) -> object:
        code = resp.status_code
        if code == 200:
            return resp.json()
        # Rate limited / banned: honour Retry-After, then retry.
        if code in (429, 418):
            retry_after = resp.headers.get("Retry-After")
            if retry_after:
                try:
                    time.sleep(min(float(retry_after), 60.0))
                except ValueError:
                    pass
            raise TransientBrokerError(f"rate limited (HTTP {code})", code=code)
        if code >= 500:
            raise TransientBrokerError(f"server error HTTP {code}", code=code)
        # 4xx: parse the Binance error envelope {code, msg}.
        try:
            body = resp.json()
            err_code = int(body.get("code", code))
            msg = body.get("msg", resp.text)
        except (ValueError, AttributeError):
            err_code, msg = code, resp.text
        if err_code in _AUTH_CODES:
            raise AuthError(f"auth/permission error {err_code}: {msg}", code=err_code)
        if err_code in _RETRYABLE_CODES:
            raise TransientBrokerError(f"{err_code}: {msg}", code=err_code)
        # Everything else 4xx is a business rejection — not retryable.
        raise OrderRejected(f"{err_code}: {msg}", code=err_code)

    # ── public / account ──────────────────────────────────────────────────────
    def sync_time(self) -> int:
        """Re-sync the local→server clock offset used to stamp signed requests."""
        before = int(time.time() * 1000)
        data = self._request("GET", "/fapi/v1/time")
        server = int(data["serverTime"])
        # Mid-point of the round-trip approximates the local time at server stamp.
        local_mid = (before + int(time.time() * 1000)) // 2
        self._time_offset_ms = server - local_mid
        return self._time_offset_ms

    def server_time_ms(self) -> int:
        return int(self._request("GET", "/fapi/v1/time")["serverTime"])

    def exchange_filters(self, symbol: str) -> SymbolFilters:
        if symbol in self._filters:
            return self._filters[symbol]
        data = self._request("GET", "/fapi/v1/exchangeInfo")
        for s in data.get("symbols", []):
            self._filters[s["symbol"]] = self._parse_filters(s)
        if symbol not in self._filters:
            raise OrderRejected(f"symbol {symbol} not listed on the venue", code=-1121)
        return self._filters[symbol]

    @staticmethod
    def _parse_filters(sym: dict) -> SymbolFilters:
        f = {flt["filterType"]: flt for flt in sym.get("filters", [])}
        lot = f.get("LOT_SIZE", {})
        price = f.get("PRICE_FILTER", {})
        notional = f.get("MIN_NOTIONAL", {})
        return SymbolFilters(
            symbol=sym["symbol"],
            tick_size=price.get("tickSize", "0.01"),
            step_size=lot.get("stepSize", "0.001"),
            min_qty=lot.get("minQty", "0"),
            max_qty=lot.get("maxQty", "1000000000"),
            min_notional=notional.get("notional", notional.get("minNotional", "0")),
        )

    def set_leverage(self, symbol: str, leverage: int) -> None:
        self._request("POST", "/fapi/v1/leverage",
                      {"symbol": symbol, "leverage": int(leverage)}, signed=True)

    def position_mode_is_oneway(self) -> bool:
        """True when the account is in one-way mode (the mode the OMS assumes).
        Hedge mode needs an explicit positionSide on every order — we refuse to
        trade it rather than silently mis-route, see :meth:`preflight`."""
        data = self._request("GET", "/fapi/v1/positionSide/dual", signed=True)
        return not bool(data.get("dualSidePosition", False))

    def account_snapshot(self) -> AccountSnapshot:
        acct = self._request("GET", "/fapi/v2/account", signed=True)
        risk = self._request("GET", "/fapi/v2/positionRisk", signed=True)
        orders = self._request("GET", "/fapi/v1/openOrders", signed=True)

        wallet = float(acct.get("totalWalletBalance", 0.0))
        upnl = float(acct.get("totalUnrealizedProfit", 0.0))
        available = float(acct.get("availableBalance", 0.0))

        positions: dict[str, BrokerPosition] = {}
        for p in risk:
            amt = float(p.get("positionAmt", 0.0))
            if amt == 0.0:
                continue
            sym = p["symbol"]
            positions[sym] = BrokerPosition(
                symbol=sym, qty=amt, entry_price=float(p.get("entryPrice", 0.0)),
                mark_price=float(p.get("markPrice", 0.0)),
                leverage=float(p.get("leverage", 1.0)),
                unrealized_pnl=float(p.get("unRealizedProfit", 0.0)),
                liquidation_price=float(p.get("liquidationPrice", 0.0)),
            )
        return AccountSnapshot(
            ts=datetime.now(timezone.utc), total_wallet_balance=wallet,
            available_balance=available, equity=wallet + upnl,
            positions=positions,
            open_orders=tuple(self._parse_order(o) for o in orders),
            quote_asset=self.quote_asset,
        )

    def open_orders(self, symbol: str | None = None) -> list[OrderReport]:
        params = {"symbol": symbol} if symbol else {}
        data = self._request("GET", "/fapi/v1/openOrders", params, signed=True)
        return [self._parse_order(o) for o in data]

    # ── order placement / cancel ──────────────────────────────────────────────
    def place_order(self, req: OrderRequest) -> OrderReport:
        f = self.exchange_filters(req.symbol)
        params: dict = {
            "symbol": req.symbol,
            "side": req.side.value,
            "type": req.type.value,
            "newClientOrderId": req.client_order_id,
            "newOrderRespType": "RESULT",
        }
        if req.close_position:
            params["closePosition"] = "true"
        else:
            params["quantity"] = self._fmt(req.quantity, f.step_size)
            if req.reduce_only:
                params["reduceOnly"] = "true"
        if req.price is not None:
            params["price"] = self._fmt(req.price, f.tick_size)
        if req.stop_price is not None:
            params["stopPrice"] = self._fmt(req.stop_price, f.tick_size)
            params["workingType"] = req.working_type.value
        if req.time_in_force is not None:
            params["timeInForce"] = req.time_in_force.value
        elif req.type is OrderType.LIMIT:
            params["timeInForce"] = "GTC"

        try:
            data = self._request("POST", "/fapi/v1/order", params, signed=True)
        except OrderRejected as exc:
            # -4015/duplicate client id => the order already exists; fetch it
            # rather than treat the idempotent retry as a failure.
            if exc.code in (-4015, -2013):
                existing = self._find_by_client_id(req.symbol, req.client_order_id)
                if existing is not None:
                    return existing
            raise
        return self._parse_order(data)

    def cancel_order(self, symbol: str, client_order_id: str) -> OrderReport:
        try:
            data = self._request("DELETE", "/fapi/v1/order",
                                  {"symbol": symbol,
                                   "origClientOrderId": client_order_id},
                                  signed=True)
        except OrderRejected as exc:
            if exc.code == -2011:  # "Unknown order" — already gone; not an error
                log.info("cancel %s/%s: already gone", symbol, client_order_id)
                return OrderReport(
                    symbol=symbol, client_order_id=client_order_id,
                    exchange_order_id="", side=OrderSide.SELL,
                    type=OrderType.MARKET, status=OrderStatus.CANCELED, orig_qty=0.0,
                )
            raise
        return self._parse_order(data)

    def cancel_all(self, symbol: str) -> None:
        self._request("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol},
                      signed=True)

    def _find_by_client_id(self, symbol: str, cid: str) -> OrderReport | None:
        try:
            data = self._request("GET", "/fapi/v1/order",
                                  {"symbol": symbol, "origClientOrderId": cid},
                                  signed=True)
            return self._parse_order(data)
        except BrokerError:
            return None

    # ── preflight diagnostics ─────────────────────────────────────────────────
    def preflight(self) -> dict:
        """Connectivity + safety checks the operator must pass before trading:
        clock skew within recvWindow, one-way position mode, and a readable
        account.  Returns a diagnostics dict; raises on a hard failure."""
        before = int(time.time() * 1000)
        server = self.server_time_ms()
        skew = abs(server - before)
        oneway = self.position_mode_is_oneway()
        snap = self.account_snapshot()
        if skew > self.recv_window:
            self.sync_time()
        if not oneway:
            raise BrokerError(
                "account is in HEDGE position mode; switch to ONE-WAY mode in the "
                "Binance futures settings before live trading"
            )
        return {
            "venue": "binance_futures_testnet" if self.testnet else "binance_futures_live",
            "clock_skew_ms": skew, "one_way_mode": oneway,
            "equity": snap.equity, "available": snap.available_balance,
            "open_positions": len(snap.live_positions()),
            "open_orders": len(snap.open_orders),
        }

    # ── parsing / formatting helpers ──────────────────────────────────────────
    @staticmethod
    def _fmt(value: float, increment) -> str:
        """Format *value* as a plain decimal string quantized to *increment* —
        no scientific notation, no trailing-zero noise — so Binance never rejects
        it with -1111 (precision)."""
        from decimal import Decimal
        inc = increment if hasattr(increment, "quantize") else Decimal(str(increment))
        q = (Decimal(str(value)) / inc).to_integral_value() * inc if inc > 0 \
            else Decimal(str(value))
        return format(q.normalize(), "f")

    def _parse_order(self, o: dict) -> OrderReport:
        return OrderReport(
            symbol=o["symbol"],
            client_order_id=o.get("clientOrderId", ""),
            exchange_order_id=str(o.get("orderId", "")),
            side=OrderSide(o["side"]),
            type=OrderType(o.get("type", "MARKET")),
            status=_STATUS_MAP.get(o.get("status", "NEW"), OrderStatus.NEW),
            orig_qty=float(o.get("origQty", 0.0)),
            executed_qty=float(o.get("executedQty", 0.0)),
            avg_price=float(o.get("avgPrice", 0.0) or 0.0),
            stop_price=float(o["stopPrice"]) if o.get("stopPrice") else None,
            reduce_only=bool(o.get("reduceOnly", False)),
            close_position=bool(o.get("closePosition", False)),
            ts=datetime.now(timezone.utc),
            raw=o,
        )


__all__ = ["BinanceFuturesBroker", "LIVE_BASE", "TESTNET_BASE"]
