#!/usr/bin/env python
"""FTMO / MetaTrader 5 live-readiness check — RUN THIS BEFORE GOING LIVE.

A standalone operator tool (not part of the breakq package or test suite) that
connects to the MetaTrader 5 terminal exactly the way `breakq live` would and
verifies, in one pass, everything that has to be true before real capital is at
risk on an FTMO account:

  * the MetaTrader5 package is installed and a terminal is reachable & logged in;
  * "Algo Trading" is enabled in the terminal (orders are refused otherwise);
  * the account mode (demo vs real) matches the config's testnet flag;
  * the account margin mode is supported — NETTING or HEDGING (FTMO's default);
    only EXCHANGE mode is refused;
  * every configured symbol is tradeable, and its profit currency is the account
    currency (else fixed-fractional risk sizing is off by an FX rate) — with its
    contract size, lot step and one risk-sized example order printed for sanity;
  * the CONFIGURED signal feed has enough bar history to fire from the first
    candle — the MT5 terminal's lazily-synced history for an mt5 feed, or the
    external feed (e.g. binance_futures through scan.symbol_map) for a hybrid
    signal-feed book, which also gets a live feed-vs-venue price-basis check
    (feed-anchored stops/sizing must sit tight to the venue's prices);
  * the FTMO loss guard (risk.daily_brake) triggers sit safely inside the
    5%-daily / 10%-total lines, in account-currency terms.

Usage (Windows, with the MT5 terminal running and logged into FTMO):
    python scripts/ftmo_preflight.py --config config/ftmo-live.yaml

Exits 0 when ready, non-zero (with the reason) on any hard failure.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from breakq.infrastructure.config_loader import load_config            # noqa: E402
from breakq.infrastructure.data import SymbolMappedProvider            # noqa: E402
from breakq.infrastructure.data.base import DataError                  # noqa: E402
from breakq.infrastructure.data.mt5 import MT5Provider                 # noqa: E402
from breakq.interface.cli import make_provider                         # noqa: E402
from breakq.domain.execution.orders import BrokerError                 # noqa: E402
from breakq.domain.risk.sizing import position_size                    # noqa: E402

# The signal warm-up floor: the EMA-200 trend filter needs 210 bars before any
# trend-filtered setup can fire (mirrors application.scanning.scanner).
TREND_FILTER_BARS = 210


def _h(title: str) -> None:
    print(f"\n{'='*70}\n{title}\n{'='*70}")


def main() -> int:
    ap = argparse.ArgumentParser(description="FTMO/MT5 live-readiness check")
    ap.add_argument("--config", default="config/ftmo-live.yaml")
    args = ap.parse_args()

    cfg = load_config(args.config)
    failures: list[str] = []
    warnings: list[str] = []

    _h(f"BreakQ FTMO/MT5 preflight — {args.config}")
    print(f"  broker={cfg.live.broker}  provider={cfg.scan.provider}  "
          f"timeframe={cfg.scan.timeframe}")
    print(f"  symbols={cfg.scan.symbols}")

    if cfg.live.broker not in ("mt5", "metatrader5", "ftmo"):
        print(f"\n[FAIL] live.broker is {cfg.live.broker!r}, not an MT5 venue. "
              "Use config/ftmo-live.yaml or set live.broker: mt5.")
        return 2

    # ── connect ───────────────────────────────────────────────────────────────
    _h("1. MetaTrader 5 terminal connection")
    try:
        from breakq.infrastructure.broker.mt5 import MT5Broker
        broker = MT5Broker.from_config(cfg)
    except BrokerError as exc:
        print(f"[FAIL] {exc}")
        print("  -> Install the package (`pip install MetaTrader5`, Windows), open "
              "the MT5 terminal, and log into your FTMO account.")
        return 2
    print("[ok] terminal initialised and an account is logged in.")

    # Populate per-symbol metadata so preflight()'s symbol audit has data.
    _h("2. Symbols")
    for sym in cfg.scan.symbols:
        try:
            f = broker.exchange_filters(sym)
            meta = broker._symbol_meta(sym)  # noqa: SLF001 - operator diagnostic
            print(f"[ok] {sym}: contract_size={meta['contract_size']:g} "
                  f"lot_step={meta['volume_step']:g} lot_min={meta['volume_min']:g} "
                  f"tick={float(f.tick_size):g} profit_ccy={meta['profit_ccy']}")
        except BrokerError as exc:
            failures.append(f"symbol {sym}: {exc}")
            print(f"[FAIL] {sym}: {exc}")

    # ── signal-feed history warm-up (fire-from-first-candle readiness) ──────────
    _h("2b. Signal-feed history warm-up (ready to fire from the first candle?)")
    want = cfg.scan.lookback_bars
    print(f"  target window: {want} bars on {cfg.scan.timeframe} "
          f"(need >= {TREND_FILTER_BARS} for the EMA-200 trend filter)")
    hybrid = bool(cfg.scan.symbol_map)
    if cfg.scan.provider in ("mt5", "metatrader5", "ftmo"):
        # Reuse the broker's already-initialised terminal handle so this triggers
        # the SAME lazy-history back-fill the live scanner relies on (and warms
        # the cache).
        provider = MT5Provider(
            mt5=broker._mt5,  # noqa: SLF001 - operator diagnostic; share the terminal
            sync_attempts=cfg.scan.history_sync_attempts,
            sync_backoff_s=cfg.scan.history_sync_backoff_s,
        )
        if hybrid:
            provider = SymbolMappedProvider(provider, cfg.scan.symbol_map)
    else:
        # Hybrid signal-feed book: signals come from cfg.scan.provider (e.g.
        # binance_futures), NOT the MT5 terminal — so readiness means THAT feed
        # is reachable and deep enough, through the symbol map, exactly as
        # `breakq live` will fetch it (a runtime internet dependency the old
        # MT5-only check never exercised).
        print(f"  hybrid signal feed: provider={cfg.scan.provider}" +
              (f", scan.symbol_map translates {len(cfg.scan.symbol_map)} "
               "venue ticker(s) to feed symbols" if hybrid else ""))
        provider = make_provider(cfg.scan.provider, cfg)
    for sym in cfg.scan.symbols:
        try:
            df = provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=want)
        except DataError as exc:
            failures.append(f"{sym}: no history ({exc})")
            print(f"[FAIL] {sym}: no history — {exc}")
            continue
        n = len(df)
        span = f"{df.index[0].date()} -> {df.index[-1].date()}" if n else "—"
        if n >= TREND_FILTER_BARS:
            print(f"[ok] {sym}: {n}/{want} bars ({span}) — warm, ready to fire")
        else:
            warnings.append(
                f"{sym}: only {n} bars (< {TREND_FILTER_BARS}); the trend filter "
                "cannot fire until the terminal syncs more history")
            print(f"[warn] {sym}: only {n}/{want} bars ({span}) — COLD, below the "
                  f"{TREND_FILTER_BARS}-bar trend-filter floor; open its "
                  f"{cfg.scan.timeframe} chart in MT5 and scroll back to force a sync")

    # ── feed-vs-venue price basis (hybrid signal-feed sanity) ───────────────────
    if hybrid:
        _h("2c. Feed-vs-venue price basis (hybrid sanity check)")
        print("  signal levels — stop, targets, sizing — are computed on the FEED's "
              "prices\n  and executed at the VENUE's; the basis must stay tiny next "
              "to an ATR-scale\n  stop distance (warn above 50 bps).")
        for sym in cfg.scan.symbols:
            try:
                tick = broker._mt5.symbol_info_tick(sym)  # noqa: SLF001
                bid = float(getattr(tick, "bid", 0.0) or 0.0) if tick else 0.0
                ask = float(getattr(tick, "ask", 0.0) or 0.0) if tick else 0.0
                mid = (bid + ask) / 2.0
                if mid <= 0:
                    print(f"[warn] {sym}: no venue quote (market closed?) — skipped")
                    continue
                # The feed's freshest 1m close is <= ~1 min old, so drift noise is
                # a few bps and a real venue/feed price divergence stands out.
                feed_px = float(provider.fetch_ohlcv(sym, "1m", limit=3)
                                ["close"].iloc[-1])
                basis_bps = (mid / feed_px - 1.0) * 1e4
                if abs(basis_bps) <= 50.0:
                    print(f"[ok] {sym}: venue mid {mid:g} vs feed close {feed_px:g} "
                          f"-> basis {basis_bps:+.1f} bps")
                else:
                    warnings.append(f"{sym}: feed-vs-venue basis {basis_bps:+.0f} bps "
                                    "(> 50) — feed-anchored stops/sizing are skewed")
                    print(f"[warn] {sym}: venue mid {mid:g} vs feed close {feed_px:g} "
                          f"-> basis {basis_bps:+.1f} bps EXCEEDS 50 bps")
            except Exception as exc:  # noqa: BLE001 - diagnostic only
                warnings.append(f"{sym}: basis check failed ({exc})")
                print(f"[warn] {sym}: basis check failed: {exc}")

    # ── the hard preflight gate (algo trading / account mode / netting) ─────────
    _h("3. Account safety gate")
    try:
        diag = broker.preflight()
    except BrokerError as exc:
        print(f"[FAIL] {exc}")
        broker.close()
        return 2
    for k, v in diag.items():
        if k == "symbols":
            continue
        print(f"  {k:>14}: {v}")
    for sym, status in diag.get("symbols", {}).items():
        if status != "ok":
            warnings.append(f"{sym}: {status}")
            print(f"[warn] {sym}: {status}")

    # margin mode: netting vs hedging (FTMO's default)
    if diag.get("hedging"):
        print("[note] RETAIL_HEDGING account (FTMO default): supported — the engine "
              "presents one net position per symbol and closes by ticket. No "
              "reduce-only TP1 rests on the venue; the LiveTrader banks the "
              "partial TP1 BY PRICE at the bar that touches the level (taker "
              "fill + breakeven ratchet), matching the simulator's structure.")

    # demo/real vs config intent
    venue = diag.get("venue", "")
    if venue == "mt5_real":
        print("[note] this is a REAL-money account — real-capital locks "
              "(--mainnet --confirm-live + live.confirm_live: true) are required.")
    else:
        print("[ok] demo/contest account — safe for the testnet soak.")

    # ── FTMO loss-line context ──────────────────────────────────────────────────
    _h("4. FTMO loss-guard vs the 5% / 10% lines")
    db = cfg.risk.daily_brake
    base = db.initial_balance or cfg.backtest.initial_equity
    equity = diag.get("equity", base)
    print(f"  loss-guard enabled : {db.enabled}")
    print(f"  static base (init) : {base:,.2f} {diag.get('currency','')}")
    print(f"  live equity now    : {equity:,.2f}")
    if not db.enabled:
        warnings.append("risk.daily_brake.enabled is false — no mechanical loss guard!")
        print("[warn] the mechanical loss guard is OFF.")
    if abs(base - equity) > 0.02 * max(base, 1) and venue == "mt5_real":
        warnings.append(
            f"daily_brake.initial_balance ({base:,.0f}) != live equity "
            f"({equity:,.0f}); set it to your real FTMO account size.")
        print(f"[warn] initial_balance {base:,.0f} differs from live equity "
              f"{equity:,.0f} — set it to the real account size.")
    daily_amt = db.daily_halt_loss * base
    floor_amt = db.static_floor_loss * base
    print(f"  daily halt  : -{db.daily_halt_loss*100:.2f}%  (-{daily_amt:,.0f}) "
          f"{'PASS' if db.daily_halt_loss < 0.05 else 'FAIL — >= 5% line!'}")
    print(f"  static floor: -{db.static_floor_loss*100:.2f}%  (-{floor_amt:,.0f}) "
          f"{'PASS' if db.static_floor_loss < 0.10 else 'FAIL — >= 10% line!'}")
    if db.daily_halt_loss >= 0.05:
        failures.append("daily_halt_loss >= 5% (would breach the FTMO daily line)")
    if db.static_floor_loss >= 0.10:
        failures.append("static_floor_loss >= 10% (would breach the FTMO total line)")

    # ── example risk-sized order per symbol ─────────────────────────────────────
    _h("5. Example risk-sized order (sanity-check the sizing)")
    for sym in cfg.scan.symbols:
        try:
            f = broker.exchange_filters(sym)
            meta = broker._symbol_meta(sym)  # noqa: SLF001
            tick = broker._mt5.symbol_info_tick(sym)  # noqa: SLF001
            px = float(getattr(tick, "ask", 0.0) or 0.0)
            if px <= 0:
                print(f"[warn] {sym}: no live price (market closed?)")
                continue
            stop = px * (1 - cfg.risk.stop_atr_mult * 0.01)  # ~illustrative stop
            qty = position_size(equity, px, stop, cfg.risk)
            qty = f.round_qty(qty)
            lots = qty / meta["contract_size"] if meta["contract_size"] else qty
            print(f"  {sym}: price~{px:g} risk {cfg.risk.risk_per_trade*100:.2f}% "
                  f"-> ~{qty:g} units = {lots:.4g} lots "
                  f"({'tradeable' if f.is_tradeable(qty, px) else 'BELOW MIN LOT'})")
            if not f.is_tradeable(qty, px):
                warnings.append(f"{sym}: risk-sized qty is below the minimum lot at "
                                f"equity {equity:,.0f}")
        except Exception as exc:  # noqa: BLE001 - diagnostic only
            print(f"[warn] {sym}: could not size example order: {exc}")

    broker.close()

    # ── verdict ──────────────────────────────────────────────────────────────────
    _h("VERDICT")
    for w in warnings:
        print(f"  [warn] {w}")
    if failures:
        for fl in failures:
            print(f"  [FAIL] {fl}")
        print("\nNOT READY — resolve the [FAIL] items above.")
        return 1
    print("  READY. Next: dry-run, then a demo soak (--live --testnet), then the "
          "challenge/funded account per docs/ftmo-runbook.md.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
