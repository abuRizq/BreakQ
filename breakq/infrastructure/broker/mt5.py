"""MetaTrader 5 **signed trading** adapter — the FTMO (and any MT5 broker) venue.

FTMO and most prop firms do not expose a crypto-exchange REST API; they hand the
trader a **MetaTrader 5** account.  This adapter implements the same
``domain.ports.Broker`` surface the ``LiveTrader``/OMS already drive (so nothing
above the port changes), translating BreakQ's Binance-shaped order vocabulary
onto MT5 semantics:

  * **Server-side protection lives on the position.**  Where Binance rests a
    separate ``STOP_MARKET closePosition`` order, MT5 attaches a Stop-Loss /
    Take-Profit *directly to the position* (``TRADE_ACTION_SLTP``).  That SL sits
    on the FTMO server and fires even if this process dies — the exact
    crash-safety guarantee the architecture promises.  ``account_snapshot``
    therefore **synthesises** a resting ``STOP_MARKET`` / ``TAKE_PROFIT_MARKET``
    ``OrderReport`` for every position that carries an SL / TP, so the
    ``Reconciler``'s naked-position check sees protection is armed.
  * **Lots vs base units.**  The shared ``risk.position_size`` sizes in *base
    units* (PnL = qty x price-move).  MT5 trades in *lots* (1 lot = a symbol's
    ``trade_contract_size`` base units).  This adapter exposes ``SymbolFilters``
    in base-unit space (``step = volume_step x contract_size`` etc.) so the OMS
    keeps using the *one* validated sizing path, then converts qty -> lots at
    ``place_order``.  This is exact when the symbol's profit currency equals the
    account currency (the usual case for a USD FTMO account trading USD-quoted
    instruments — XAUUSD, BTCUSD, the US index CFDs, EURUSD/GBPUSD); ``preflight``
    warns on any symbol where it is not, because the implied risk would be off by
    an FX rate.
  * **Typed errors + retry.**  Every failure surfaces as a ``BrokerError``
    subclass (``Transient`` is retryable; ``OrderRejected`` / ``AuthError`` are
    not), classified from the MT5 ``retcode``, so the application sees one
    resolved outcome.
  * **Idempotency** is best-effort: MT5 has no ``client_order_id``, so a
    re-submitted id returns the cached report from this session and the id is
    stamped into the order ``comment`` for forensics.  (Weaker than Binance's
    venue-enforced dedup; the resting SL on the position is the real safety net.)

The ``MetaTrader5`` package is an optional, Windows-only dependency, imported
lazily so the rest of BreakQ runs without it.  Network/terminal behaviour is
unit-tested with an injected fake MT5 module (see ``tests/test_mt5_broker.py``);
it is intentionally never exercised against a live terminal from the test suite.
"""
from __future__ import annotations

import logging
import os
import time
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal

from breakq.domain.ports import Broker
from breakq.shared.timeframes import snap_clock_offset
from breakq.domain.execution.orders import (
    AccountSnapshot, AuthError, BrokerError, BrokerPosition, OrderRejected,
    OrderReport, OrderRequest, OrderRole, OrderSide, OrderStatus, OrderType,
    SymbolFilters, TransientBrokerError,
)

log = logging.getLogger(__name__)

# MT5 trade_mode (account_info().trade_mode): which accounts move real capital.
TRADE_MODE_DEMO = 0
TRADE_MODE_CONTEST = 1
TRADE_MODE_REAL = 2

# MT5 margin_mode (account_info().margin_mode), per ENUM_ACCOUNT_MARGIN_MODE:
#   RETAIL_NETTING = 0  — one position per symbol (Binance-like)
#   EXCHANGE       = 1  — exchange execution (not supported)
#   RETAIL_HEDGING = 2  — several positions may coexist per symbol (FTMO's default!)
# The OMS assumes ONE position per symbol.  For a NETTING account that is native;
# for a HEDGING account this adapter *presents* one net position per symbol
# (``account_snapshot`` aggregates the tickets) and closes/flattens by iterating
# the underlying position tickets, so the OMS contract holds unchanged.  Only
# EXCHANGE mode is refused.
MARGIN_MODE_RETAIL_NETTING = 0
MARGIN_MODE_EXCHANGE = 1
MARGIN_MODE_RETAIL_HEDGING = 2

# order_send retcodes we must classify (subset of the MT5 TRADE_RETCODE_* set).
_RETCODE_DONE = frozenset({10009, 10008, 10010})  # done / placed / done-partial
_RETCODE_TRANSIENT = {10004, 10006, 10012, 10018, 10021, 10024, 10031}
#  requote / rejected-busy / timeout / market-closed / no-quotes / too-frequent / no-connection
_RETCODE_AUTH = {10027, 10028, 10017}            # autotrading disabled / locked / disabled by server

# Pure price-rejections: the server explicitly did NOT execute a deal because the
# price we sent was off the current quote.  Because no fill happened there is no
# double-fill risk, so re-reading the freshest best bid/ask and resubmitting is
# both SAFE and the textbook best-execution response — chase the live quote
# within the deviation guard instead of abandoning the fill.
_RETCODE_REQUOTE = frozenset({10004, 10015, 10020, 10021})
#  requote / invalid-price / price-changed / off-quotes
_RETCODE_INVALID_FILL = 10030     # filling policy unsupported -> fall back to the next mode


def _import_mt5():
    """Import the optional ``MetaTrader5`` package or raise a typed error."""
    try:
        import MetaTrader5 as mt5  # type: ignore
        return mt5
    except Exception as exc:  # noqa: BLE001 - ImportError + any DLL load failure
        raise AuthError(
            "the 'MetaTrader5' package is required for the FTMO/MT5 venue "
            "(`pip install MetaTrader5`, Windows only) and a running MT5 terminal"
        ) from exc


class MT5Broker(Broker):
    name = "mt5"
    _SENT_CACHE_MAX = 2048   # cap on the best-effort idempotency cache (LRU)

    def __init__(self, *, login: int | None = None, password: str = "",
                 server: str = "", terminal_path: str = "",
                 quote_asset: str = "USD", magic: int = 990905,
                 deviation_points: int = 20, max_requotes: int = 3,
                 requote_backoff_ms: int = 50, demo: bool | None = None,
                 mt5=None, connect: bool = True):
        self._mt5 = mt5 or _import_mt5()
        self._login = int(login) if login else None
        self._password = password
        self._server = server
        self._terminal_path = terminal_path
        self.quote_asset = quote_asset
        self.magic = int(magic)
        self.deviation = int(deviation_points)
        self.max_requotes = max(0, int(max_requotes))
        self.requote_backoff_ms = max(0, int(requote_backoff_ms))
        # `demo` from config is the *intent* (testnet flag); the real account mode
        # is verified against this in preflight().  is_live gates the confirmation
        # prompt, so default to the safe (non-live) reading until proven otherwise.
        self._demo_intent = bool(demo) if demo is not None else True
        self.is_live = not self._demo_intent
        # RETAIL_HEDGING account? (FTMO's default).  Set at connect/preflight; the
        # snapshot + close/flatten routing branch on it.  Default False (netting).
        self.hedging = False
        self._connected = False
        # symbol -> dict(contract_size, volume_step, volume_min, volume_max,
        #                tick_size, digits, filling, profit_ccy, filters)
        self._meta: dict[str, dict] = {}
        # Last good server-clock offset estimate (see clock_offset_s); None
        # until the first tick lands on the timezone grid.
        self._clock_offset_s: float | None = None
        # best-effort idempotency: client_order_id -> last OrderReport this session.
        # Bounded (LRU-evicted) — it only needs to cover in-flight retries, not the
        # whole session history, so it stays flat on a weeks-long live process.
        self._sent: "OrderedDict[str, OrderReport]" = OrderedDict()
        if connect:
            self._connect()

    # ── construction from config (env-var password) ───────────────────────────
    @classmethod
    def from_config(cls, cfg, mt5=None) -> "MT5Broker":
        live = cfg.live
        password = os.environ.get(live.broker_api_secret_env, "")
        login = live.mt5_login or None
        # A login+password+server triple drives an explicit terminal login; if any
        # is omitted MT5 attaches to whatever account the running terminal is
        # already logged into (the common, simplest FTMO setup).
        if login and not password:
            raise AuthError(
                f"set {live.broker_api_secret_env} in the environment to the MT5 "
                "account password for an explicit login (never store it in a config)"
            )
        return cls(
            login=login, password=password, server=live.mt5_server,
            terminal_path=live.mt5_terminal_path, quote_asset=live.quote_asset,
            magic=live.mt5_magic, deviation_points=live.mt5_deviation_points,
            max_requotes=live.mt5_max_requotes,
            requote_backoff_ms=live.mt5_requote_backoff_ms,
            demo=live.testnet, mt5=mt5,
        )

    # ── terminal connection ────────────────────────────────────────────────────
    def _connect(self) -> None:
        if self._connected:
            return
        mt5 = self._mt5
        kwargs: dict = {}
        if self._terminal_path:
            kwargs["path"] = self._terminal_path
        if self._login:
            kwargs.update(login=self._login, password=self._password,
                          server=self._server)
        ok = mt5.initialize(**kwargs) if kwargs else mt5.initialize()
        if not ok:
            err = mt5.last_error()
            raise AuthError(f"MT5 terminal initialize failed: {err}", code=_err_code(err))
        ai = mt5.account_info()
        if ai is None:
            err = mt5.last_error()
            raise AuthError(f"MT5 not logged into an account: {err}", code=_err_code(err))
        self.hedging = int(getattr(ai, "margin_mode", MARGIN_MODE_RETAIL_NETTING)) \
            == MARGIN_MODE_RETAIL_HEDGING
        self._connected = True

    def close(self) -> None:
        try:
            if self._connected:
                self._mt5.shutdown()
        finally:
            self._connected = False

    # ── Broker port ─────────────────────────────────────────────────────────────
    def server_time_ms(self) -> int:
        """MT5 has no server-time endpoint; use the freshest tick we can read,
        falling back to local time (the skew is only a diagnostic for MT5)."""
        for sym in self._meta:
            tick = self._mt5.symbol_info_tick(sym)
            if tick is not None and getattr(tick, "time", 0):
                return int(tick.time) * 1000
        return int(time.time() * 1000)

    @property
    def clock_offset_s(self) -> float | None:
        """The venue's day-anchor clock offset vs UTC (see the Broker port).

        MT5 stamps ticks in the *server's* wall clock rendered as epoch
        seconds, so the freshest tick minus local UTC time approximates the
        server offset — the clock FTMO's daily loss line resets on.  Estimated
        the same grid-snapped way as ``MT5Provider.clock_offset_s`` (only a
        delta near a half-hour multiple is trusted; a stale tick from a quiet
        market is ignored), re-read on every access so a DST shift is picked
        up within one guard sweep, and None until the first good estimate so
        the caller falls back to the data provider's clock."""
        for sym in self._meta:
            try:
                tick = self._mt5.symbol_info_tick(sym)
            except Exception:  # noqa: BLE001 - estimation must never break a sweep
                break
            t = float(getattr(tick, "time", 0) or 0) if tick is not None else 0.0
            if t <= 0:
                continue
            rounded = snap_clock_offset(t - time.time())
            if rounded is not None:
                if rounded != self._clock_offset_s:
                    log.info("MT5 venue clock offset estimated at %+.0f min vs UTC",
                             rounded / 60.0)
                self._clock_offset_s = rounded
                break
        return self._clock_offset_s

    def exchange_filters(self, symbol: str) -> SymbolFilters:
        meta = self._symbol_meta(symbol)
        return meta["filters"]

    def _symbol_meta(self, symbol: str) -> dict:
        if symbol in self._meta:
            return self._meta[symbol]
        mt5 = self._mt5
        info = mt5.symbol_info(symbol)
        if info is None:
            raise OrderRejected(f"symbol {symbol} not found on the MT5 venue", code=-1121)
        if not getattr(info, "visible", True):
            # Symbol must be in Market Watch before it can be traded / quoted.
            if not mt5.symbol_select(symbol, True):
                raise OrderRejected(f"could not select symbol {symbol}", code=-1121)
            info = mt5.symbol_info(symbol)
        contract = float(getattr(info, "trade_contract_size", 1.0)) or 1.0
        v_step = float(getattr(info, "volume_step", 0.01)) or 0.01
        v_min = float(getattr(info, "volume_min", v_step))
        v_max = float(getattr(info, "volume_max", 0.0)) or 1e12
        tick_size = float(getattr(info, "trade_tick_size", 0.0)) \
            or float(getattr(info, "point", 0.0)) or 0.00001
        filters = SymbolFilters(
            symbol=symbol,
            tick_size=_dec(tick_size),
            step_size=_dec(v_step * contract),
            min_qty=_dec(v_min * contract),
            max_qty=_dec(v_max * contract),
            min_notional=Decimal("0"),
        )
        meta = {
            "contract_size": contract, "volume_step": v_step,
            "volume_min": v_min, "volume_max": v_max,
            "tick_size": tick_size, "digits": int(getattr(info, "digits", 5)),
            "filling": int(getattr(info, "filling_mode", 0)),
            "profit_ccy": getattr(info, "currency_profit", self.quote_asset),
            "filters": filters,
        }
        self._meta[symbol] = meta
        return meta

    def set_leverage(self, symbol: str, leverage: int) -> None:
        # Leverage is an account-level setting on FTMO/MT5, fixed by the firm — no
        # per-symbol API.  No-op so the LiveTrader's preflight loop stays generic.
        return None

    def account_snapshot(self) -> AccountSnapshot:
        mt5 = self._mt5
        ai = mt5.account_info()
        if ai is None:
            raise TransientBrokerError("MT5 account_info() returned None",
                                       code=_err_code(mt5.last_error()))
        positions: dict[str, BrokerPosition] = {}
        synth_orders: list[OrderReport] = []
        # Group tickets by symbol and present ONE net position per symbol.  On a
        # netting account there is exactly one ticket per symbol (net == that
        # ticket); on a hedging account several may coexist and are aggregated,
        # so the OMS/Reconciler always see the "one position per symbol" contract.
        by_sym: dict[str, list] = {}
        for p in (mt5.positions_get() or ()):
            by_sym.setdefault(p.symbol, []).append(p)
        buy_type = int(getattr(mt5, "POSITION_TYPE_BUY", 0))
        for sym, plist in by_sym.items():
            meta = self._symbol_meta(sym)
            contract = meta["contract_size"]
            net_units = weighted = abs_units = upnl = 0.0
            mark = 0.0
            for p in plist:
                sign = 1.0 if int(p.type) == buy_type else -1.0
                units = sign * float(p.volume) * contract
                net_units += units
                weighted += float(p.price_open) * abs(units)
                abs_units += abs(units)
                upnl += float(getattr(p, "profit", 0.0))
                mark = float(getattr(p, "price_current", 0.0)) or float(p.price_open) or mark
                synth_orders.extend(self._synthesise_protection(p, sym))
            if abs(net_units) < 1e-12:
                continue   # fully hedged flat: no net exposure to report
            entry = weighted / abs_units if abs_units else 0.0
            positions[sym] = BrokerPosition(
                symbol=sym, qty=net_units, entry_price=entry,
                mark_price=mark or entry, leverage=1.0,
                unrealized_pnl=upnl, liquidation_price=0.0,
            )
        # Genuine resting pending orders (e.g. the partial-TP1 limit).
        for o in (mt5.orders_get() or ()):
            rep = self._parse_pending(o)
            if rep is not None:
                synth_orders.append(rep)
        return AccountSnapshot(
            ts=datetime.now(timezone.utc),
            total_wallet_balance=float(ai.balance),
            available_balance=float(getattr(ai, "margin_free", ai.balance)),
            equity=float(ai.equity),
            positions=positions,
            open_orders=tuple(synth_orders),
            quote_asset=getattr(ai, "currency", self.quote_asset),
        )

    def _synthesise_protection(self, pos, sym: str) -> list[OrderReport]:
        """Represent a position's attached SL / TP as resting protective orders so
        the Reconciler's naked-position / OCO logic works unchanged."""
        out: list[OrderReport] = []
        is_long = int(pos.type) == int(getattr(self._mt5, "POSITION_TYPE_BUY", 0))
        exit_side = OrderSide.SELL if is_long else OrderSide.BUY
        protection = (
            (float(getattr(pos, "sl", 0.0) or 0.0), OrderType.STOP_MARKET,
             OrderRole.STOP, "sl"),
            (float(getattr(pos, "tp", 0.0) or 0.0), OrderType.TAKE_PROFIT_MARKET,
             OrderRole.TAKE_PROFIT, "tp"),
        )
        for level, otype, role, tag in protection:
            if level > 0:
                out.append(OrderReport(
                    symbol=sym, client_order_id=f"mt5-{tag}-{pos.ticket}",
                    exchange_order_id=str(pos.ticket), side=exit_side, type=otype,
                    status=OrderStatus.NEW, orig_qty=float(pos.volume),
                    stop_price=level, close_position=True, role=role,
                    ts=datetime.now(timezone.utc),
                ))
        return out

    def open_orders(self, symbol: str | None = None) -> list[OrderReport]:
        snap = self.account_snapshot()
        return [o for o in snap.open_orders if symbol is None or o.symbol == symbol]

    # ── order placement ──────────────────────────────────────────────────────────
    def place_order(self, req: OrderRequest) -> OrderReport:
        # Idempotency (best-effort, session-scoped): never act twice on one id.
        if req.client_order_id in self._sent:
            return self._sent[req.client_order_id]

        if req.type is OrderType.MARKET:
            rep = self._place_market(req)
        elif req.type in (OrderType.STOP_MARKET, OrderType.TAKE_PROFIT_MARKET) \
                and req.close_position:
            rep = self._attach_protection(req)
        elif req.type in (OrderType.LIMIT, OrderType.TAKE_PROFIT_MARKET):
            if self.hedging and req.reduce_only:
                # A resting reduce-only order cannot exist on a hedging account: a
                # pending limit there OPENS an opposite hedge rather than scaling
                # the position out.  Skip it — the LiveTrader banks the partial
                # TP1 BY PRICE instead (a quantity-aware close-by-ticket market
                # deal at the bar that touches the level), and the position
                # keeps its server-side SL + final TP + the chandelier trail.
                # The only divergence from the simulator is the banked half's
                # taker fill (bounded by the spread).
                rep = self._skip_reduce_only_pending(req)
            else:
                rep = self._place_pending(req)
        else:  # pragma: no cover - defensive
            raise OrderRejected(f"unsupported order shape for MT5: {req.type}")
        self._sent[req.client_order_id] = rep
        if len(self._sent) > self._SENT_CACHE_MAX:
            self._sent.popitem(last=False)   # evict the oldest id
        return rep

    def _deal_request(self, symbol: str, is_buy: bool, volume: float,
                      ref: float, fill, *, position=None,
                      comment: str | None = None) -> dict:
        """Build a ``TRADE_ACTION_DEAL`` request dict (shared by the netting
        market path and the hedging close-by-ticket path)."""
        mt5 = self._mt5
        request = {
            "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": volume,
            "type": mt5.ORDER_TYPE_BUY if is_buy else mt5.ORDER_TYPE_SELL,
            "price": ref, "deviation": self.deviation, "magic": self.magic,
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": fill,
        }
        if position is not None:
            request["position"] = int(position)
        if comment is not None:
            request["comment"] = comment[:31]
        return request

    def _send_deal(self, request: dict, context: str):
        """``order_send`` a deal request and guard the None (transient) case,
        returning the raw result for retcode classification by the caller."""
        result = self._mt5.order_send(request)
        if result is None:
            err = self._mt5.last_error()
            suffix = f" {context}" if context else ""
            raise TransientBrokerError(
                f"MT5 order_send returned None{suffix}: {err}", code=_err_code(err))
        return result

    def _place_market(self, req: OrderRequest) -> OrderReport:
        """Submit a market deal with a best-execution retry loop.

        Each attempt re-reads the *freshest* best bid/ask and resubmits within the
        ``deviation`` guard, so a fast-moving quote is **chased** (capturing the
        current top-of-book) rather than abandoned on the first requote.  Only the
        pure price-rejection family (``_RETCODE_REQUOTE``) is retried — those
        retcodes mean the server did NOT execute a deal, so there is no
        double-fill risk; a timeout / connection error is surfaced and **never**
        retried in-loop because a deal may already have landed (the reconciler
        re-arms protection next cycle).  An unsupported filling policy falls back
        to the next venue-allowed mode at the same price."""
        meta = self._symbol_meta(req.symbol)
        is_buy = req.side is OrderSide.BUY
        # Hedging: a reduce-only MARKET (always a full flatten in this engine) must
        # close by position ticket, not send a naive opposite deal (which would
        # open a new hedge leg).  Close every ticket of the symbol -> truly flat.
        if req.reduce_only and self.hedging:
            return self._close_hedged(req, meta)
        volume = self._to_lots(req.quantity, meta)
        if req.reduce_only:
            # Netting: an opposite deal reduces; cap to the open volume so a stale
            # qty can never flip the position.
            pos = self._position(req.symbol)
            open_vol = float(getattr(pos, "volume", 0.0)) if pos else 0.0
            if open_vol <= 0:
                raise OrderRejected("reduce-only order with no position", code=-2022)
            volume = min(volume, open_vol)
        if volume <= 0:
            raise OrderRejected(f"volume rounds to zero for {req.symbol}", code=-1013)

        fills = self._fill_sequence(meta)
        fill_idx = 0
        attempts = self.max_requotes + 1
        last_err: BrokerError | None = None
        for attempt in range(attempts):
            tick = self._fresh_tick(req.symbol)
            ref = float(tick.ask if is_buy else tick.bid)
            request = self._deal_request(
                req.symbol, is_buy, volume, ref, fills[fill_idx],
                comment=req.client_order_id)
            result = self._send_deal(request, "")
            retcode = int(getattr(result, "retcode", 0))
            if retcode in _RETCODE_DONE:
                return self._report_from_deal(req, result, volume, meta,
                                              ref_price=ref, requotes=attempt)
            if retcode == _RETCODE_INVALID_FILL and fill_idx + 1 < len(fills):
                fill_idx += 1            # same price, try the next allowed fill mode
                continue
            if retcode in _RETCODE_REQUOTE:
                last_err = TransientBrokerError(
                    f"MT5 retcode {retcode} (requote/price moved): "
                    f"{getattr(result, 'comment', '')}", code=retcode)
                # brief pause so a fresh tick can arrive; skip after the last attempt
                if self.requote_backoff_ms > 0 and attempt < attempts - 1:
                    time.sleep(self.requote_backoff_ms / 1000.0)
                continue                # re-read the quote and chase the fill
            # Anything else is a genuine, non-retryable rejection (no-money,
            # invalid-stops, trade-disabled, …): classify and raise now.
            raise self._error_for_retcode(retcode, result)
        # Exhausted the requote budget without a fill — surface the last reason so
        # the caller retries the whole cycle (the entry never landed).
        raise last_err or TransientBrokerError(
            f"market order for {req.symbol} unfilled after {attempts} attempt(s)")

    # ── hedging-account close routing ─────────────────────────────────────────────
    def _close_hedged(self, req: OrderRequest, meta: dict) -> OrderReport:
        """Close a hedging symbol by iterating its position tickets and sending
        an opposite DEAL bound to each (``position=ticket``).

        A FLATTEN-role request (kill-switch / loss-guard / ``breakq flatten``)
        closes EVERY ticket fully — both legs of any hedge — leaving the symbol
        truly flat regardless of the request's net quantity.  Any other
        reduce-only MARKET (the by-price TP1 partial scale-out) closes only the
        requested quantity, partial-closing the last ticket as needed."""
        mt5 = self._mt5
        contract = meta["contract_size"]
        tickets = list(mt5.positions_get(symbol=req.symbol) or ())
        if not tickets:
            raise OrderRejected("reduce-only order with no position", code=-2022)
        buy_type = int(getattr(mt5, "POSITION_TYPE_BUY", 0))
        full_flatten = req.role is OrderRole.FLATTEN
        remaining = (float("inf") if full_flatten
                     else self._to_lots(req.quantity, meta))
        if remaining <= 0:
            raise OrderRejected(
                f"partial close volume rounds to zero for {req.symbol}", code=-1013)
        total_units = 0.0
        last_px = 0.0
        for p in tickets:
            if remaining <= 0:
                break
            vol = float(p.volume) if full_flatten else min(float(p.volume), remaining)
            close_side = OrderSide.SELL if int(p.type) == buy_type else OrderSide.BUY
            last_px = self._close_ticket(req.symbol, p, close_side, meta,
                                         volume=vol) or last_px
            total_units += vol * contract
            if not full_flatten:
                remaining -= vol
        return OrderReport(
            symbol=req.symbol, client_order_id=req.client_order_id,
            exchange_order_id=str(getattr(tickets[-1], "ticket", "") or ""),
            side=req.side, type=OrderType.MARKET, status=OrderStatus.FILLED,
            orig_qty=total_units, executed_qty=total_units, avg_price=last_px,
            reduce_only=True, role=req.role, ts=datetime.now(timezone.utc),
        )

    def _close_ticket(self, symbol: str, pos, close_side: OrderSide,
                      meta: dict, volume: float | None = None) -> float:
        """Close ONE position ticket (fully, or partially when *volume* is
        given) with an opposite MARKET DEAL bound to it (``position=ticket``),
        falling back through the venue-allowed filling modes.  Returns the
        fill price."""
        is_buy = close_side is OrderSide.BUY
        vol = float(pos.volume if volume is None else volume)
        fills = self._fill_sequence(meta)
        for i, fill in enumerate(fills):
            tick = self._fresh_tick(symbol)
            ref = float(tick.ask if is_buy else tick.bid)
            request = self._deal_request(
                symbol, is_buy, vol, ref, fill, position=pos.ticket)
            result = self._send_deal(request, f"closing {symbol} ticket {pos.ticket}")
            retcode = int(getattr(result, "retcode", 0))
            if retcode in _RETCODE_DONE:
                px = float(getattr(result, "price", 0.0) or 0.0) or ref
                log.info("MT5 CLOSE %s ticket=%s vol=%s @ %s", symbol, pos.ticket,
                         vol, px)
                return px
            if retcode == _RETCODE_INVALID_FILL and i + 1 < len(fills):
                continue                       # try the next allowed filling mode
            raise self._error_for_retcode(retcode, result)
        raise TransientBrokerError(
            f"could not close {symbol} ticket {getattr(pos, 'ticket', '?')}")

    def _skip_reduce_only_pending(self, req: OrderRequest) -> OrderReport:
        """Hedging accounts have no resting reduce-only order (see place_order):
        report it as CANCELED so the caller sees a resolved outcome and rests
        nothing on the venue."""
        log.info("MT5 hedging: skipping resting reduce-only %s on %s (a pending "
                 "would open a hedge leg; the LiveTrader banks TP1 by price "
                 "and SL + trail + final TP manage the rest)",
                 req.role.value, req.symbol)
        return OrderReport(
            symbol=req.symbol, client_order_id=req.client_order_id,
            exchange_order_id="", side=req.side, type=req.type,
            status=OrderStatus.CANCELED, orig_qty=float(req.quantity or 0.0),
            reduce_only=True, role=req.role, ts=datetime.now(timezone.utc),
        )

    def _fresh_tick(self, symbol: str):
        """The freshest best bid/ask, forcing the symbol into Market Watch once if
        quotes are not streaming yet."""
        tick = self._mt5.symbol_info_tick(symbol)
        if tick is None or not (getattr(tick, "bid", 0.0) and getattr(tick, "ask", 0.0)):
            self._mt5.symbol_select(symbol, True)
            tick = self._mt5.symbol_info_tick(symbol)
        if tick is None:
            raise TransientBrokerError(f"no tick for {symbol}", code=-4131)
        return tick

    def _attach_protection(self, req: OrderRequest) -> OrderReport:
        """Set the position's SL (STOP_MARKET) or TP (TAKE_PROFIT_MARKET).  This is
        how a protective level rests server-side on MT5; trail = re-attach a
        tighter SL (atomic, so there is no naked window)."""
        mt5 = self._mt5
        pos = self._position(req.symbol)
        if pos is None:
            raise OrderRejected(f"no position to protect on {req.symbol}", code=-2022)
        sl = float(getattr(pos, "sl", 0.0) or 0.0)
        tp = float(getattr(pos, "tp", 0.0) or 0.0)
        if req.type is OrderType.STOP_MARKET:
            sl = float(req.stop_price)
        else:
            tp = float(req.stop_price)
        request = {
            "action": mt5.TRADE_ACTION_SLTP, "symbol": req.symbol,
            "position": int(pos.ticket), "sl": sl, "tp": tp,
            "magic": self.magic,
        }
        self._send(request, req)
        role = OrderRole.STOP if req.type is OrderType.STOP_MARKET else OrderRole.TAKE_PROFIT
        return OrderReport(
            symbol=req.symbol, client_order_id=req.client_order_id,
            exchange_order_id=str(pos.ticket), side=req.side, type=req.type,
            status=OrderStatus.NEW, orig_qty=float(pos.volume),
            stop_price=req.stop_price, close_position=True, role=role,
            ts=datetime.now(timezone.utc),
        )

    def _place_pending(self, req: OrderRequest) -> OrderReport:
        """A resting limit order (the partial-TP1 reduce-only scale-out)."""
        mt5 = self._mt5
        meta = self._symbol_meta(req.symbol)
        volume = self._to_lots(req.quantity, meta)
        if volume <= 0:
            raise OrderRejected(f"pending volume rounds to zero for {req.symbol}",
                                code=-1013)
        limit = float(req.price if req.price is not None else req.stop_price)
        is_buy = req.side is OrderSide.BUY
        otype = mt5.ORDER_TYPE_BUY_LIMIT if is_buy else mt5.ORDER_TYPE_SELL_LIMIT
        request = {
            "action": mt5.TRADE_ACTION_PENDING, "symbol": req.symbol,
            "volume": volume, "type": otype, "price": limit,
            "magic": self.magic, "comment": req.client_order_id[:31],
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": self._filling(meta),
        }
        result = self._send(request, req)
        return OrderReport(
            symbol=req.symbol, client_order_id=req.client_order_id,
            exchange_order_id=str(getattr(result, "order", "") or ""),
            side=req.side, type=req.type, status=OrderStatus.NEW,
            orig_qty=volume, stop_price=req.stop_price, reduce_only=req.reduce_only,
            role=req.role, ts=datetime.now(timezone.utc),
        )

    # ── cancel ────────────────────────────────────────────────────────────────────
    def cancel_order(self, symbol: str, client_order_id: str) -> OrderReport:
        """Cancel a *pending* order by client id.  A protective SL/TP lives on the
        position (not a separate order): cancelling it here is a deliberate no-op
        so the trail's cancel-then-replace cannot open a naked window — the
        following SLTP attach overwrites the level atomically."""
        if client_order_id.startswith(("mt5-sl-", "mt5-tp-")):
            return _canceled(symbol, client_order_id)
        ticket = self._pending_ticket(symbol, client_order_id)
        if ticket is None:
            return _canceled(symbol, client_order_id)  # already gone
        mt5 = self._mt5
        self._send({"action": mt5.TRADE_ACTION_REMOVE, "order": int(ticket)},
                   None, allow_fail=True)
        return _canceled(symbol, client_order_id)

    def cancel_all(self, symbol: str) -> None:
        """Remove every genuine *pending* order for *symbol* (e.g. a leftover TP1
        limit).  Position SL/TP are intentionally left in place: they vanish with
        the position, and clearing them on a still-open position would strip its
        protection."""
        mt5 = self._mt5
        for o in (mt5.orders_get(symbol=symbol) or mt5.orders_get() or ()):
            if getattr(o, "symbol", None) != symbol:
                continue
            self._send({"action": mt5.TRADE_ACTION_REMOVE, "order": int(o.ticket)},
                       None, allow_fail=True)

    # ── preflight ─────────────────────────────────────────────────────────────────
    def preflight(self) -> dict:
        """Readiness checks the operator must pass before trading real capital:
        terminal connected & autotrading enabled, the account mode matches the
        intended demo/real flag, the account is in NETTING mode (the OMS assumes
        one position per symbol), and every configured symbol is tradeable with a
        profit currency that matches the account currency (else risk sizing is off
        by an FX rate).  Raises on a hard failure; returns a diagnostics dict."""
        self._connect()
        mt5 = self._mt5
        ai = mt5.account_info()
        if ai is None:
            raise AuthError("MT5 account_info() is None; terminal not logged in")
        term = mt5.terminal_info()
        if term is not None and not getattr(term, "trade_allowed", True):
            raise BrokerError(
                "Algo/automated trading is DISABLED in the MT5 terminal — enable "
                "'Algo Trading' (Tools > Options > Expert Advisors / the toolbar "
                "button) before live trading"
            )
        trade_mode = int(getattr(ai, "trade_mode", TRADE_MODE_DEMO))
        is_real = trade_mode == TRADE_MODE_REAL
        self.is_live = is_real
        if is_real and self._demo_intent:
            raise BrokerError(
                "SAFETY STOP: the MT5 account is a REAL-money account but the run "
                "is configured for demo/testnet (live.testnet: true). Set "
                "live.testnet: false and pass --mainnet --confirm-live to trade it."
            )
        if (not is_real) and (not self._demo_intent):
            raise BrokerError(
                "the run is configured for REAL capital (live.testnet: false) but "
                "the MT5 account is a demo/contest account; use --testnet instead."
            )
        margin_mode = int(getattr(ai, "margin_mode", MARGIN_MODE_RETAIL_NETTING))
        if margin_mode == MARGIN_MODE_EXCHANGE:
            raise BrokerError(
                "the MT5 account uses EXCHANGE margin mode, which this engine does "
                "not support; use a retail NETTING or HEDGING account."
            )
        self.hedging = margin_mode == MARGIN_MODE_RETAIL_HEDGING
        if self.hedging:
            log.info("MT5 account is RETAIL_HEDGING; presenting one net position "
                     "per symbol and closing by ticket (partial TP1 scale-out is "
                     "disabled on hedging accounts).")
        return {
            "venue": "mt5_real" if is_real else "mt5_demo",
            "login": getattr(ai, "login", self._login),
            "server": getattr(ai, "server", self._server),
            "currency": getattr(ai, "currency", self.quote_asset),
            "leverage": getattr(ai, "leverage", None),
            "equity": float(ai.equity), "balance": float(ai.balance),
            "netting": not self.hedging, "hedging": self.hedging,
            "margin_mode": margin_mode, "trade_allowed": True,
            "symbols": self._check_symbols(getattr(ai, "currency", self.quote_asset)),
        }

    def _check_symbols(self, account_ccy: str) -> dict:
        """Per-symbol readiness; flags any whose profit currency != account ccy."""
        out: dict[str, str] = {}
        # Inspect whatever symbols the terminal can see; the LiveTrader sets
        # leverage per configured symbol first, which populates self._meta.
        for sym, meta in list(self._meta.items()):
            ccy = meta.get("profit_ccy", account_ccy)
            if ccy != account_ccy:
                out[sym] = (f"WARN profit currency {ccy} != account {account_ccy}; "
                            "risk sizing will be off by the FX rate")
            else:
                out[sym] = "ok"
        return out

    # ── internals ───────────────────────────────────────────────────────────────
    def _to_lots(self, base_qty: float, meta: dict) -> float:
        """Convert a base-unit quantity to a valid MT5 lot volume (rounded down to
        the volume step, clamped to [min, max])."""
        contract = meta["contract_size"]
        step = meta["volume_step"]
        lots = float(base_qty) / contract if contract else float(base_qty)
        if step > 0:
            lots = (Decimal(str(lots)) / Decimal(str(step))).to_integral_value(
                rounding="ROUND_DOWN") * Decimal(str(step))
            lots = float(lots)
        if lots < meta["volume_min"]:
            return 0.0
        if meta["volume_max"] and lots > meta["volume_max"]:
            lots = meta["volume_max"]
        return lots

    def _fill_sequence(self, meta: dict) -> list:
        """Ordered list of venue-allowed filling modes (preferred first).  Lets a
        market order fall back FOK -> IOC -> RETURN when the server reports the
        filling policy unsupported (retcode 10030), instead of failing the fill."""
        mt5 = self._mt5
        mode = meta.get("filling", 0)
        fok = getattr(mt5, "SYMBOL_FILLING_FOK", 1)
        ioc = getattr(mt5, "SYMBOL_FILLING_IOC", 2)
        seq: list = []                # preferred-first, de-duped inline
        if mode & fok:
            seq.append(mt5.ORDER_FILLING_FOK)
        if mode & ioc and mt5.ORDER_FILLING_IOC not in seq:
            seq.append(mt5.ORDER_FILLING_IOC)
        ret = getattr(mt5, "ORDER_FILLING_RETURN", 2)
        if ret not in seq:
            seq.append(ret)
        return seq

    def _filling(self, meta: dict):
        """Pick the preferred order filling mode the symbol allows (FOK/IOC/RETURN)."""
        return self._fill_sequence(meta)[0]

    def _position(self, symbol: str):
        got = self._mt5.positions_get(symbol=symbol)
        return got[0] if got else None

    def _pending_ticket(self, symbol: str, client_order_id: str):
        for o in (self._mt5.orders_get(symbol=symbol) or ()):
            if getattr(o, "comment", "") == client_order_id[:31]:
                return o.ticket
        return None

    def _send(self, request: dict, req: OrderRequest | None, *,
              allow_fail: bool = False):
        """Submit an order_send request, classifying the retcode into typed errors.
        ``allow_fail`` swallows a failure (used for best-effort cancels)."""
        result = self._mt5.order_send(request)
        if result is None:
            err = self._mt5.last_error()
            if allow_fail:
                log.warning("MT5 order_send returned None (%s); ignoring", err)
                return None
            raise TransientBrokerError(f"MT5 order_send failed: {err}",
                                       code=_err_code(err))
        retcode = int(getattr(result, "retcode", 0))
        if retcode in _RETCODE_DONE:
            return result
        if allow_fail:
            log.warning("MT5 order_send retcode %s (%s); ignoring", retcode,
                        getattr(result, "comment", ""))
            return result
        raise self._error_for_retcode(retcode, result)

    @staticmethod
    def _error_for_retcode(retcode: int, result) -> BrokerError:
        """Map an MT5 ``order_send`` retcode to the typed broker-error vocabulary."""
        msg = f"MT5 retcode {retcode}: {getattr(result, 'comment', '')}"
        if retcode in _RETCODE_AUTH:
            return AuthError(msg, code=retcode)
        if retcode in _RETCODE_TRANSIENT:
            return TransientBrokerError(msg, code=retcode)
        return OrderRejected(msg, code=retcode)

    def _report_from_deal(self, req: OrderRequest, result, volume: float,
                          meta: dict, *, ref_price: float = 0.0,
                          requotes: int = 0) -> OrderReport:
        contract = meta["contract_size"]
        filled_lots = float(getattr(result, "volume", volume) or volume)
        fill_px = float(getattr(result, "price", 0.0) or 0.0)
        if fill_px <= 0:
            # Some MT5 servers (incl. the FTMO demo) return price=0 on the deal
            # result.  Recover the execution price so trade capture (ledger/audit/
            # managed entry) is never 0: for an OPEN, the resulting position's open
            # price is the exact fill; for a reduce-only CLOSE the position's
            # price_open is the *entry* (wrong for a close), so use the top-of-book
            # quote we submitted against instead.
            if not req.reduce_only:
                pos = self._position(req.symbol)
                fill_px = float(getattr(pos, "price_open", 0.0) or 0.0) if pos else 0.0
            if fill_px <= 0:
                fill_px = float(ref_price or 0.0)
        slip = self._slippage(req.side, ref_price, fill_px, meta)
        if ref_price > 0:
            log.info(
                "MT5 FILL %s %s lots=%s ref=%s fill=%s slip=%+.1fpts (%+.2fbps) requotes=%d",
                req.symbol, req.side.value, filled_lots, ref_price, fill_px,
                slip["slippage_points"], slip["slippage_bps"], requotes)
        return OrderReport(
            symbol=req.symbol, client_order_id=req.client_order_id,
            exchange_order_id=str(getattr(result, "order", "") or ""),
            side=req.side, type=OrderType.MARKET, status=OrderStatus.FILLED,
            orig_qty=volume * contract, executed_qty=filled_lots * contract,
            avg_price=fill_px,
            reduce_only=req.reduce_only, role=req.role,
            ts=datetime.now(timezone.utc),
            raw={"ref_price": ref_price, "requotes": requotes, **slip},
        )

    @staticmethod
    def _slippage(side: OrderSide, ref_price: float, fill_px: float,
                  meta: dict) -> dict:
        """Realized execution slippage of *fill_px* against the best quote we
        captured at submit.  Positive = adverse (paid up on a buy / sold lower on
        a sell), negative = price improvement.  This is the metric that proves
        live fills versus the backtest's theoretical adverse-slippage assumption."""
        if ref_price <= 0 or fill_px <= 0:
            return {"slippage_points": 0.0, "slippage_bps": 0.0}
        adverse = (fill_px - ref_price) if side is OrderSide.BUY \
            else (ref_price - fill_px)
        tick = float(meta.get("tick_size", 0.0)) or 0.0
        return {
            "slippage_points": (adverse / tick) if tick > 0 else 0.0,
            "slippage_bps": adverse / ref_price * 10_000.0,
        }

    def _parse_pending(self, o) -> OrderReport | None:
        """Map a genuine MT5 pending order to an OrderReport (best-effort)."""
        mt5 = self._mt5
        otype = int(getattr(o, "type", -1))
        buy_types = {getattr(mt5, "ORDER_TYPE_BUY_LIMIT", 2),
                     getattr(mt5, "ORDER_TYPE_BUY_STOP", 4)}
        side = OrderSide.BUY if otype in buy_types else OrderSide.SELL
        meta = self._meta.get(o.symbol)
        contract = meta["contract_size"] if meta else 1.0
        return OrderReport(
            symbol=o.symbol, client_order_id=getattr(o, "comment", "") or str(o.ticket),
            exchange_order_id=str(o.ticket), side=side, type=OrderType.LIMIT,
            status=OrderStatus.NEW, orig_qty=float(o.volume_current) * contract,
            stop_price=float(getattr(o, "price_open", 0.0)) or None,
            ts=datetime.now(timezone.utc),
        )


def _dec(v) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v))


def _err_code(err) -> int | None:
    """MT5 last_error() is a (code, description) tuple."""
    try:
        return int(err[0])
    except (TypeError, IndexError, ValueError):
        return None


def _canceled(symbol: str, client_order_id: str) -> OrderReport:
    return OrderReport(
        symbol=symbol, client_order_id=client_order_id, exchange_order_id="",
        side=OrderSide.SELL, type=OrderType.STOP_MARKET,
        status=OrderStatus.CANCELED, orig_qty=0.0, ts=datetime.now(timezone.utc),
    )


__all__ = ["MT5Broker", "TRADE_MODE_REAL", "TRADE_MODE_DEMO",
           "MARGIN_MODE_RETAIL_NETTING", "MARGIN_MODE_RETAIL_HEDGING",
           "MARGIN_MODE_EXCHANGE"]
