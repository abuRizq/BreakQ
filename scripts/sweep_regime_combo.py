"""Engine-based optimization of the Market Regime Classifier gate for the combo
(breakout + regime-gated momentum). Unlike the trade-level scan, this runs the
REAL backtester on P1 and P2 separately for every gate setting and selects on
worst-period PF/Sharpe -- the honest, deployable metric. Goal: lift the combo's
worst-regime PF as high as possible while keeping Sharpe>1.0 in both regimes and
a real return boost over breakout-alone.

Usage: python scripts/sweep_regime_combo.py
"""
from __future__ import annotations

import copy
import logging

import pandas as pd

from breakq.backtest import Backtester
from breakq.config import load_config
from breakq.ledger.writer import NullLedgerWriter
from breakq.signals import REGISTRY
from validate_regime_system import load_data, slice_data, SPLIT, W_BO

logging.basicConfig(level=logging.ERROR)
pd.set_option("display.width", 260)


def cfg(er_min, ci_max, adx_max, mom=True):
    c = load_config("config/backtest-fundamentals.yaml")
    bo, sq, mo = c.strategies["breakout"], c.strategies["squeeze"], c.strategies["momentum"]
    sq["enabled"] = False
    bo["enabled"] = True; bo["max_width_atr"] = 3.5; bo["vol_z_min"] = 1.5
    mo["enabled"] = mom
    mo["adx_min"] = 20; mo["max_adx"] = adx_max; mo["max_stack_atr"] = 99.0; mo["trend_slope_bars"] = 0
    mo["regime_gate"] = True; mo["regime_er_min"] = er_min; mo["regime_er_max"] = 1.01
    mo["regime_ci_max"] = ci_max
    c.score_weights.update(W_BO)
    return c


def run(c, data):
    strat = [REGISTRY[n](p) for n, p in c.strategies.items() if (p or {}).get("enabled", True)]
    return Backtester(strat, c, calendar="crypto", ledger=NullLedgerWriter()).run(
        copy.deepcopy(data), c.scan.timeframe).metrics


def main():
    cfg0 = load_config("config/backtest-fundamentals.yaml")
    data = load_data(cfg0)
    p1, p2 = slice_data(data, hi=SPLIT), slice_data(data, lo=SPLIT)

    # breakout-only baseline
    base = cfg(0, 100, 99, mom=False)
    b1, b2, bf = run(base, p1), run(base, p2), run(base, data)
    print(f"baseline breakout: full PF={bf['profit_factor']:.2f}/SH={bf['sharpe']:.2f} "
          f"ret={bf['total_return']*100:+.0f}%  P1 {b1['profit_factor']:.2f}/{b1['sharpe']:.2f}  "
          f"P2 {b2['profit_factor']:.2f}/{b2['sharpe']:.2f}\n")

    rows = []
    for er_min in [0.20, 0.25, 0.30]:
        for ci_max in [38.0, 42.0, 45.0]:
            for adx_max in [26, 30]:
                c = cfg(er_min, ci_max, adx_max)
                m1, m2 = run(c, p1), run(c, p2)
                mf = run(c, data)
                rows.append({"er": er_min, "ci": ci_max, "adx": adx_max,
                             "fN": mf["trades"], "fPF": round(mf["profit_factor"], 2),
                             "fSH": round(mf["sharpe"], 2), "fRet": round(mf["total_return"]*100),
                             "fDD": round(mf["max_drawdown"]*100, 1),
                             "P1PF": round(m1["profit_factor"], 2), "P1SH": round(m1["sharpe"], 2),
                             "P2PF": round(m2["profit_factor"], 2), "P2SH": round(m2["sharpe"], 2),
                             "minPF": round(min(m1["profit_factor"], m2["profit_factor"]), 2),
                             "minSH": round(min(m1["sharpe"], m2["sharpe"]), 2)})
    res = pd.DataFrame(rows).sort_values(["minPF", "fRet"], ascending=False)
    print(res.to_string(index=False))


if __name__ == "__main__":
    main()
