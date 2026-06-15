"""Baseline + funnel measurement for the momentum high-frequency redesign.

CTO directive (2026-06-15): the momentum strategy must fire >50 trades
STANDALONE in the recent 3000-bar window, while the overall production combo
keeps max-DD <= -12.0% and clears QSIM / MOFP / WFO-CV.

This script measures the *current* state and the throttle funnel on the exact
window the target is scored on (recent 3000 bars, prod universe/timeframe):

  * raw momentum setups   : how many compute() mask fires exist (the ceiling)
  * after regime gate     : how many survive er>=floor / ci<=cap / adx band
  * standalone trades      : what actually fills momentum-only (count + PF/SH/DD)
  * score-floor sweep      : trades vs a per-strategy momentum score floor
  * combo DD               : overall production combo drawdown

Usage: .venv/Scripts/python scripts/measure_momentum_freq.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.data import BinanceProvider, CachedProvider
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import REGISTRY
from breakq.signals.features import enrich

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 200)

CONFIG = "config/backtest-fundamentals.yaml"


def load_recent(cfg):
    provider = CachedProvider(BinanceProvider(), cache_dir=cfg.paths.cache_dir)
    return {sym: provider.fetch_ohlcv(sym, cfg.scan.timeframe, limit=cfg.backtest.bars)
            for sym in cfg.scan.symbols}


def build(cfg):
    return [REGISTRY[n](p) for n, p in cfg.strategies.items() if (p or {}).get("enabled", True)]


def run(cfg, data):
    bt = Backtester(build(cfg), cfg, calendar="crypto", ledger=NullLedgerWriter())
    return bt.run(copy.deepcopy(data), cfg.scan.timeframe)


def momentum_only(cfg):
    c = copy.deepcopy(cfg)
    c.strategies["breakout"]["enabled"] = False
    c.strategies["squeeze"]["enabled"] = False
    c.strategies["momentum"]["enabled"] = True
    return c


def m(res):
    x = res.metrics
    if not x or not x.get("trades"):
        return "  NO TRADES"
    return (f"  n={x['trades']:3d}  WR={x['win_rate']*100:5.1f}%  PF={x['profit_factor']:5.2f}  "
            f"SH={x['sharpe']:6.2f}  avgR={x['avg_r']:+5.2f}  DD={x['max_drawdown']*100:6.1f}%  "
            f"ret={x['total_return']*100:+8.1f}%")


def raw_setups(cfg, data):
    """Count momentum compute() mask fires (post-warmup) with and WITHOUT the
    regime gate, to expose how much each gate throttles frequency."""
    warmup = int(cfg.backtest.warmup_bars)
    mp = copy.deepcopy(cfg.strategies["momentum"])
    mp["enabled"] = True
    # ungated clone (regime gate off, no exhaustion cap) -> raw setup ceiling
    ungated = copy.deepcopy(mp)
    ungated.update(regime_gate=False, max_adx=99.0, regime_er_min=0.0, regime_ci_max=1000.0)
    strat_g = REGISTRY["momentum"](mp)
    strat_u = REGISTRY["momentum"](ungated)
    tot_g = tot_u = 0
    for sym, df in data.items():
        fdf = enrich(df)
        for strat, acc in ((strat_u, "u"), (strat_g, "g")):
            lm, sm, _ = strat.compute(fdf.copy())
            n = 0
            for mask in (lm, sm):
                mm = mask.to_numpy(dtype=bool).copy()
                mm[: min(warmup, len(mm))] = False
                n += int(mm.sum())
            if acc == "u":
                tot_u += n
            else:
                tot_g += n
    return tot_u, tot_g


def main():
    cfg = load_config(CONFIG)
    data = load_recent(cfg)
    n_bars = max(len(d) for d in data.values())
    print(f"recent window: {n_bars} bars x {len(data)} symbols ({cfg.scan.timeframe})")
    print(f"  range: {min(d.index.min() for d in data.values()).date()} .. "
          f"{max(d.index.max() for d in data.values()).date()}")
    mp = cfg.strategies["momentum"]
    print(f"  momentum gates: regime_gate={mp.get('regime_gate')} er_min={mp.get('regime_er_min')} "
          f"ci_max={mp.get('regime_ci_max')} adx[{mp.get('adx_min')},{mp.get('max_adx')}] "
          f"pb_win={mp.get('pullback_window', 6)} pb_atr={mp.get('pullback_atr', 0.5)}")
    print(f"  momentum score floor: {cfg.risk.min_score_by_strategy.get('momentum', cfg.risk.min_score)}\n")

    print("=== FUNNEL: raw momentum setups (recent 3000) ===")
    tot_u, tot_g = raw_setups(cfg, data)
    print(f"  ungated setups (no regime gate / no adx cap): {tot_u}")
    print(f"  after regime gate (er/ci/adx as configured):  {tot_g}")
    print(f"  regime gate throttle: {100*(1-tot_g/max(tot_u,1)):.0f}% of setups cut\n")

    print("=== MOMENTUM ONLY (standalone, recent 3000) -- TARGET >50 trades ===")
    base = momentum_only(cfg)
    mo = run(base, data)
    print(m(mo))
    n_mo = mo.metrics.get("trades", 0) if mo.metrics else 0
    print(f"  >>> momentum standalone trades = {n_mo}  ({'PASS' if n_mo > 50 else 'FAIL'} vs >50)\n")

    print("=== SCORE-FLOOR SWEEP (momentum-only; how much the score cutoff throttles) ===")
    print(f"  {'floor':>6} {'trades':>7} {'PF':>6} {'SH':>6} {'DD%':>7}")
    for floor in (55, 50, 45, 40, 35, 30, 0):
        c = momentum_only(cfg)
        c.risk.min_score_by_strategy = {"momentum": float(floor)}
        r = run(c, data)
        x = r.metrics or {}
        if x.get("trades"):
            print(f"  {floor:>6} {x['trades']:>7} {x['profit_factor']:>6.2f} {x['sharpe']:>6.2f} {x['max_drawdown']*100:>7.1f}")
        else:
            print(f"  {floor:>6} {0:>7}")

    print("\n=== PRODUCTION COMBO (recent 3000) -- TARGET DD >= -12.0% ===")
    combo = run(cfg, data)
    print(m(combo))
    dd = combo.metrics.get("max_drawdown", 0) * 100 if combo.metrics else 0
    print(f"  >>> overall max-DD = {dd:.1f}%  ({'PASS' if dd >= -12.0 else 'FAIL'} vs >=-12.0%)")
    by = {}
    for t in combo.trades:
        by.setdefault(t.strategy, []).append(t)
    print("  per-strategy contribution inside the combo:")
    for strat, ts_ in sorted(by.items(), key=lambda kv: -sum(t.pnl for t in kv[1])):
        n = len(ts_)
        wr = sum(1 for t in ts_ if t.pnl > 0) / n * 100
        ar = sum(t.r_multiple for t in ts_) / n
        pnl = sum(t.pnl for t in ts_)
        print(f"    {strat:10} n={n:3d}  win={wr:4.1f}%  avgR={ar:+.2f}  pnl={pnl:+,.0f}")


if __name__ == "__main__":
    main()
