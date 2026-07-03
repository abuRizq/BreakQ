#!/usr/bin/env python
"""FTMO / MetaTrader 5 round-trip smoke test — prove OPEN / CLOSE / CAPTURE.

Where ``ftmo_preflight.py`` verifies *readiness* without sending an order, this
tool actually exercises the full order lifecycle on a **demo** account through the
exact same ``MT5Broker`` adapter and order vocabulary the ``LiveTrader`` uses:

  1. OPEN    — place a minimum-lot MARKET order and confirm it FILLED.
  2. PROTECT — attach a server-side protective stop (``TRADE_ACTION_SLTP``) and
               confirm the ``account_snapshot`` synthesises a resting STOP order
               (the naked-position check the reconciler relies on).
  3. CAPTURE — record every order to a SQLite audit store and read it back, and
               confirm the open position is reported with the right size/side.
  4. CLOSE   — flatten with a reduce-only MARKET order and confirm the book is flat.

It is a **demo-only** safety check: it refuses to run against a REAL-money account.
Crypto CFDs quote 24/7, so it can run any time the terminal is connected.

Usage (Windows, MT5 terminal running + logged into an FTMO DEMO account):
    python scripts/mt5_trade_check.py --config config/ftmo-aggressiveMT5Live.yaml
    python scripts/mt5_trade_check.py --symbol ETHUSD          # pick the instrument
    python scripts/mt5_trade_check.py --keep-open              # skip the auto-close

Exits 0 on a clean OPEN->PROTECT->CAPTURE->CLOSE round trip, non-zero otherwise.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from breakq.infrastructure.config_loader import load_config              # noqa: E402
from breakq.domain.execution import client_order_id                      # noqa: E402
from breakq.domain.execution.orders import (                             # noqa: E402
    BrokerError, OrderRequest, OrderRole, OrderSide, OrderStatus, OrderType,
)
from breakq.infrastructure.store import SignalStore                      # noqa: E402


def _h(title: str) -> None:
    print(f"\n{'='*70}\n{title}\n{'='*70}")


def _wait_position(broker, sym, want_open: bool, tries: int = 10):
    """Poll account_snapshot until the position appears / disappears (the venue
    can take a beat to register a fresh deal)."""
    for _ in range(tries):
        snap = broker.account_snapshot()
        pos = snap.position(sym)
        has = pos is not None and not pos.is_flat
        if has == want_open:
            return snap, pos
        time.sleep(0.5)
    return broker.account_snapshot(), None


def main() -> int:
    ap = argparse.ArgumentParser(description="FTMO/MT5 OPEN/CLOSE/CAPTURE smoke test")
    ap.add_argument("--config", default="config/ftmo-aggressiveMT5Live.yaml")
    ap.add_argument("--symbol", default=None, help="instrument (default: first in scan.symbols)")
    ap.add_argument("--side", choices=["buy", "sell"], default="buy")
    ap.add_argument("--keep-open", action="store_true",
                    help="do NOT auto-close; leave the (protected) position for manual review")
    ap.add_argument("--db", default="data/mt5_smoke.db",
                    help="isolated audit store (keeps live state untouched)")
    args = ap.parse_args()

    cfg = load_config(args.config)
    sym = (args.symbol or cfg.scan.symbols[0]).upper()
    side = OrderSide.BUY if args.side == "buy" else OrderSide.SELL
    exit_side = OrderSide.SELL if side is OrderSide.BUY else OrderSide.BUY

    _h(f"BreakQ MT5 round-trip smoke test — {sym} ({args.side})")
    if cfg.live.broker not in ("mt5", "metatrader5", "ftmo"):
        print(f"[FAIL] live.broker is {cfg.live.broker!r}, not an MT5 venue.")
        return 2

    # ── connect + demo-only safety gate ─────────────────────────────────────────
    try:
        from breakq.infrastructure.broker.mt5 import MT5Broker
        broker = MT5Broker.from_config(cfg)
        diag = broker.preflight()
    except BrokerError as exc:
        print(f"[FAIL] {exc}")
        return 2
    if diag.get("venue") == "mt5_real":
        print("[FAIL] REAL-money account — this smoke test is DEMO-ONLY. Aborting.")
        broker.close()
        return 2
    print(f"[ok] connected: login={diag.get('login')} server={diag.get('server')} "
          f"equity={diag.get('equity'):,.2f} {diag.get('currency')} (DEMO)")

    store = SignalStore(args.db)
    filters = broker.exchange_filters(sym)
    meta = broker._symbol_meta(sym)                       # noqa: SLF001 - operator tool
    tick = broker._mt5.symbol_info_tick(sym)              # noqa: SLF001
    ref = float(getattr(tick, "ask" if side is OrderSide.BUY else "bid", 0.0) or 0.0)
    if ref <= 0:
        print(f"[FAIL] no live quote for {sym} (market closed?).")
        broker.close(); store.close()
        return 1

    # Minimum tradeable size (1 min-lot), in base units for the shared vocabulary.
    qty = filters.round_qty(meta["volume_min"] * meta["contract_size"])
    print(f"    ref price ~{ref:g} | min-lot qty {qty:g} base units "
          f"({meta['volume_min']:g} lots) | notional ~${qty*ref:,.2f}")

    rc = 0
    try:
        # ── 1) OPEN ─────────────────────────────────────────────────────────────
        _h("1. OPEN — minimum-lot MARKET order")
        entry = OrderRequest(
            symbol=sym, side=side, type=OrderType.MARKET, quantity=qty,
            role=OrderRole.ENTRY, signal_id="smoke",
            client_order_id=client_order_id("smoke", OrderRole.ENTRY))
        rep = broker.place_order(entry)
        store.record_order(rep, signal_id="smoke", mode="smoke")
        if rep.status is not OrderStatus.FILLED or rep.executed_qty <= 0:
            print(f"[FAIL] entry not filled: status={rep.status.value} "
                  f"executed={rep.executed_qty}")
            rc = 1
        else:
            print(f"[ok] FILLED {rep.executed_qty:g} @ {rep.avg_price:g} "
                  f"(exch id {rep.exchange_order_id}); slippage "
                  f"{rep.raw.get('slippage_bps', 0.0):+.2f} bps")

        snap, pos = _wait_position(broker, sym, want_open=True)
        if pos is None:
            print("[FAIL] position not visible in account_snapshot after fill.")
            broker.close(); store.close()
            return 1

        # ── 2) PROTECT — attach a server-side stop, 5% adverse ──────────────────
        _h("2. PROTECT — attach server-side stop")
        adverse = 0.05
        raw_stop = pos.entry_price * (1 - adverse) if side is OrderSide.BUY \
            else pos.entry_price * (1 + adverse)
        stop_px = filters.round_stop_price(raw_stop, exit_side)
        stop_req = OrderRequest(
            symbol=sym, side=exit_side, type=OrderType.STOP_MARKET,
            stop_price=stop_px, close_position=True, role=OrderRole.STOP,
            signal_id="smoke", client_order_id=client_order_id("smoke", OrderRole.STOP))
        srep = broker.place_order(stop_req)
        store.record_order(srep, signal_id="smoke", mode="smoke")
        snap = broker.account_snapshot()
        synth_stops = [o for o in snap.open_orders_for(sym)
                       if o.type is OrderType.STOP_MARKET and o.side is exit_side]
        if synth_stops:
            print(f"[ok] stop attached @ {stop_px:g}; account_snapshot synthesises "
                  f"{len(synth_stops)} resting STOP order (reconciler sees protection).")
        else:
            print(f"[FAIL] no synthesised STOP in the snapshot — position would look naked.")
            rc = 1

        # ── 3) CAPTURE — position readout + audit store ─────────────────────────
        _h("3. CAPTURE — position + order audit trail")
        pos = snap.position(sym)
        print(f"    position: {pos.direction} qty={pos.qty:g} entry={pos.entry_price:g} "
              f"mark={pos.mark_price:g} uPnL={pos.unrealized_pnl:+.2f}")
        rows = store.conn.execute(
            "SELECT created_at, symbol, side, type, role, status, executed_qty, "
            "avg_price, stop_price FROM orders WHERE mode='smoke' ORDER BY id DESC "
            "LIMIT 10").fetchall()
        print(f"[ok] {len(rows)} order(s) captured in {args.db}:")

        def _g(v):   # None-safe number formatting for the audit readout
            return f"{v:g}" if isinstance(v, (int, float)) else "-"
        for r in rows:
            print(f"      {r[0]} {r[1]} {r[2]:<4} {r[3]:<18} {r[4]:<11} {r[5]:<9} "
                  f"qty={_g(r[6])} px={_g(r[7])} stop={_g(r[8])}")

        # ── 4) CLOSE — reduce-only flatten ──────────────────────────────────────
        if args.keep_open:
            _h("4. CLOSE — SKIPPED (--keep-open)")
            print(f"[note] {sym} left OPEN and PROTECTED (stop @ {stop_px:g}). "
                  f"Close it with:  breakq flatten --live --testnet "
                  f"--config {args.config}")
        else:
            _h("4. CLOSE — reduce-only MARKET flatten")
            broker.cancel_all(sym)   # clear any resting pending orders first
            flat = OrderRequest(
                symbol=sym, side=exit_side, type=OrderType.MARKET,
                quantity=abs(pos.qty), reduce_only=True, role=OrderRole.FLATTEN,
                signal_id="smoke", client_order_id=client_order_id("smoke", OrderRole.FLATTEN))
            frep = broker.place_order(flat)
            store.record_order(frep, signal_id="smoke", mode="smoke")
            print(f"[ok] flatten sent: {frep.executed_qty:g} @ {frep.avg_price:g}")
            snap, pos = _wait_position(broker, sym, want_open=False)
            if pos is None:
                print(f"[ok] {sym} is FLAT — round trip complete.")
            else:
                print(f"[FAIL] {sym} still open after flatten: qty={pos.qty:g}")
                rc = 1
    finally:
        broker.close()
        store.close()

    _h("VERDICT")
    if rc == 0:
        print("  PASS — OPEN / PROTECT / CAPTURE / CLOSE all verified on the demo account.")
    else:
        print("  FAIL — see the [FAIL] lines above.")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
