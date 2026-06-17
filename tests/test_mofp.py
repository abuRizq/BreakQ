"""Tests for the MOFP (Multi-Objective Fitness & Penalty Engine).

The engine is pure (no backtest needed): it consumes any object exposing
``.metrics`` / ``.trades`` / ``.equity``.  Most tests drive it directly with
crafted :class:`FitnessInputs` so each pillar, kill-switch and penalty is
deterministically isolated; a couple of tests build a lightweight ``FakeResult``
to exercise :meth:`FitnessInputs.from_result`, and one runs the **real** shared
backtest pipeline on synthetic data to prove integration.
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from breakq.shared.config import EngineConfig
from breakq.infrastructure.config_loader import load_config
from breakq.domain.models import Trade
from breakq.application.mofp import (
    FitnessInputs,
    MOFPEngine,
    composite_score,
    evaluate_kill_switches,
    evaluate_penalties,
    longest_drawdown_bars,
    profit_concentration,
    render_markdown,
    score_categories,
    write_workspace,
)
from breakq.application.mofp.engine import ACCEPTABLE, HEALTHY, NON_VIABLE, REJECTED, WEAK


# ───────────────────────────── helpers ─────────────────────────────
def mk_trade(symbol="BTCUSDT", strategy="breakout", pnl=100.0, r=1.0, direction="long"):
    ts = pd.Timestamp("2024-01-01", tz="UTC")
    return Trade(
        symbol=symbol, strategy=strategy, direction=direction,
        entry_ts=ts, exit_ts=ts, entry_price=100.0, exit_price=101.0,
        qty=1.0, pnl=pnl, fees=0.0, r_multiple=r, reason="target",
        bars_held=5, score=70.0,
    )


class FakeResult:
    """A minimal stand-in for a BacktestResult / EvalResult."""

    def __init__(self, metrics=None, trades=None, equity=None, n_bars=3000):
        self.metrics = metrics or {}
        self.trades = trades or []
        self.equity = equity
        self.n_bars = n_bars


def healthy_inputs(**over) -> FitnessInputs:
    base = dict(
        label="cand", cagr=0.30, profit_factor=1.84, max_drawdown=-0.08,
        max_dd_duration_bars=300, max_dd_duration_frac=0.10, win_rate=0.56,
        avg_r=0.44, trades=118, trades_per_year=24.0, profit_concentration=0.18,
        top_asset_share=0.22, top_asset="BTCUSDT", n_assets=10, total_return=0.57,
        sharpe=1.87, sortino=2.5, n_bars=3000, bars_per_year=2190.0,
    )
    base.update(over)
    return FitnessInputs(**base)


def cfg() -> EngineConfig:
    return EngineConfig()


# ───────────────────────── metric helpers ──────────────────────────
def test_longest_drawdown_bars():
    # peak at idx0(100), underwater 95,96,97,98 for 4 bars, then new high 101.
    eq = pd.Series([100, 95, 96, 97, 98, 101, 99, 102])
    assert longest_drawdown_bars(eq) == 4


def test_longest_drawdown_bars_degenerate():
    assert longest_drawdown_bars(None) == 0
    assert longest_drawdown_bars(pd.Series([100.0])) == 0
    # monotonic up never underwater
    assert longest_drawdown_bars(pd.Series([1, 2, 3, 4])) == 0


def test_profit_concentration_diversified_vs_single():
    even = [mk_trade(symbol=s, pnl=100.0) for s in ("A", "B", "C", "D")]
    herf, top, sym, n = profit_concentration(even)
    assert n == 4
    assert math.isclose(herf, 0.25, abs_tol=1e-9)   # 4 * (0.25^2)
    assert math.isclose(top, 0.25, abs_tol=1e-9)

    concentrated = [mk_trade(symbol="A", pnl=900.0), mk_trade(symbol="B", pnl=100.0)]
    herf2, top2, sym2, _ = profit_concentration(concentrated)
    assert sym2 == "A"
    assert math.isclose(top2, 0.9, abs_tol=1e-9)
    assert herf2 > herf  # more concentrated

    # no positive PnL -> degenerate maximal concentration
    losers = [mk_trade(symbol="A", pnl=-50.0)]
    herf3, top3, sym3, n3 = profit_concentration(losers)
    assert herf3 == 1.0 and top3 == 1.0 and n3 == 0


def test_from_result_derives_inputs():
    eq = pd.Series(
        np.linspace(100_000, 150_000, 3000),
        index=pd.date_range("2024-01-01", periods=3000, freq="4h", tz="UTC"),
    )
    trades = [mk_trade(symbol="BTCUSDT", pnl=500.0) for _ in range(50)]
    trades += [mk_trade(symbol="ETHUSDT", pnl=300.0) for _ in range(50)]
    res = FakeResult(
        metrics={"cagr": 0.4, "profit_factor": 2.0, "max_drawdown": -0.1,
                 "win_rate": 0.6, "avg_r": 0.5, "total_return": 0.5, "sharpe": 2.0},
        trades=trades, equity=eq, n_bars=3000,
    )
    inp = FitnessInputs.from_result(res, timeframe="4h", calendar="crypto")
    assert inp.trades == 100
    assert inp.n_assets == 2
    # 3000 bars at 2190 bars/yr ~= 1.37 yr -> ~73 trades/yr
    assert 60 < inp.trades_per_year < 85
    assert inp.profit_factor == 2.0


def test_from_result_infinite_pf_clamped():
    res = FakeResult(metrics={"profit_factor": float("inf")}, trades=[mk_trade()])
    inp = FitnessInputs.from_result(res, bars_per_year=2190.0)
    assert inp.profit_factor == 999.0


# ───────────────────────────── scoring ─────────────────────────────
def test_composite_score_in_range_and_balanced_beats_lopsided():
    c = cfg()
    cats = score_categories(healthy_inputs(), c.mofp)
    s = composite_score(cats)
    assert 0.0 <= s <= 100.0
    assert s > 60.0  # a balanced strategy scores well

    # lopsided: huge growth but terrible protection + ops
    lop = healthy_inputs(cagr=5.0, profit_factor=5.0, max_drawdown=-0.29,
                         max_dd_duration_frac=0.49, win_rate=0.31, avg_r=0.01,
                         trades_per_year=4.0)
    lop_score = composite_score(score_categories(lop, c.mofp))
    assert lop_score < s   # blend refuses to reward the lopsided strategy


def test_score_monotonic_in_cagr():
    c = cfg()
    low = composite_score(score_categories(healthy_inputs(cagr=0.05), c.mofp))
    high = composite_score(score_categories(healthy_inputs(cagr=0.45), c.mofp))
    assert high > low


def test_trade_frequency_penalizes_inactivity():
    c = cfg()
    cats_active = score_categories(healthy_inputs(trades_per_year=24.0), c.mofp)
    cats_idle = score_categories(healthy_inputs(trades_per_year=1.0), c.mofp)
    assert (cats_active["operational_health"].components["trade_frequency"]["score"]
            > cats_idle["operational_health"].components["trade_frequency"]["score"])
    assert cats_idle["operational_health"].components["trade_frequency"]["score"] == 0.0


# ─────────────────────────── kill-switches ─────────────────────────
def test_killswitch_max_drawdown():
    c = cfg()
    ks = {k.name: k for k in evaluate_kill_switches(healthy_inputs(max_drawdown=-0.55), c.mofp)}
    assert ks["max_drawdown"].triggered
    ok = {k.name: k for k in evaluate_kill_switches(healthy_inputs(max_drawdown=-0.10), c.mofp)}
    assert not ok["max_drawdown"].triggered


def test_killswitch_win_rate_floor():
    c = cfg()
    ks = {k.name: k for k in evaluate_kill_switches(healthy_inputs(win_rate=0.20), c.mofp)}
    assert ks["win_rate"].triggered


def test_killswitch_concentration_needs_universe():
    c = cfg()
    # toxic share but only 2 assets -> gate does not apply
    small = {k.name: k for k in evaluate_kill_switches(
        healthy_inputs(top_asset_share=0.95, n_assets=2), c.mofp)}
    assert not small["profit_concentration"].triggered
    # same share with a real universe -> trips
    big = {k.name: k for k in evaluate_kill_switches(
        healthy_inputs(top_asset_share=0.95, n_assets=10), c.mofp)}
    assert big["profit_concentration"].triggered


def test_killswitch_profit_factor():
    c = cfg()
    ks = {k.name: k for k in evaluate_kill_switches(healthy_inputs(profit_factor=0.9), c.mofp)}
    assert ks["profit_factor"].triggered


def test_engine_non_viable_zeroes_score():
    c = cfg()
    eng = MOFPEngine(c.mofp)
    # a stellar headline but ruinous drawdown
    rep = eng.evaluate_inputs(healthy_inputs(cagr=4.0, sharpe=3.0, max_drawdown=-0.6))
    assert rep.status == NON_VIABLE
    assert rep.score == 0.0
    assert not rep.viable
    assert any("KILL-SWITCH" in r for r in rep.reasons)


# ──────────────────────── trade-off penalties ──────────────────────
def test_penalty_balanced_improvement_not_rejected():
    c = cfg()
    base = healthy_inputs()
    better = healthy_inputs(cagr=0.35, profit_factor=1.9, win_rate=0.58, avg_r=0.46,
                            max_drawdown=-0.075, trades=120)
    pen = evaluate_penalties(base, better, c.mofp)
    assert pen.total_penalty == 0.0
    assert not pen.rejected


def test_penalty_goodhart_tradeoff_rejected_and_amplified():
    c = cfg()
    base = healthy_inputs()
    # headline up, structural pillars destroyed
    bad = healthy_inputs(cagr=0.70, total_return=1.2, sharpe=2.2, max_drawdown=-0.22,
                         max_dd_duration_frac=0.30, win_rate=0.40, avg_r=0.30,
                         profit_factor=1.4, trades=55, top_asset_share=0.55)
    pen = evaluate_penalties(base, bad, c.mofp)
    assert pen.rejected
    assert pen.total_penalty >= c.mofp.penalty.reject_threshold
    # the win-rate collapse coincides with a headline rise -> amplified
    wr = next(p for p in pen.pillars if p.name == "win_rate")
    assert wr.degradation > 0 and wr.amplified


def test_penalty_degradation_without_headline_gain_not_amplified():
    c = cfg()
    base = healthy_inputs()
    # win rate drops but headline (CAGR) also drops -> just worse, not Goodhart
    worse = healthy_inputs(cagr=0.10, win_rate=0.40)
    pen = evaluate_penalties(base, worse, c.mofp)
    wr = next(p for p in pen.pillars if p.name == "win_rate")
    assert wr.degradation > 0
    assert not wr.amplified


def test_engine_rejects_tradeoff_status():
    c = cfg()
    eng = MOFPEngine(c.mofp)
    base = healthy_inputs()
    bad = healthy_inputs(cagr=0.70, win_rate=0.40, max_drawdown=-0.22, avg_r=0.25,
                         profit_factor=1.4, trades=55)
    rep = eng.evaluate_inputs(bad, base)
    assert rep.status == REJECTED
    assert rep.score < rep.raw_score   # penalty discounted the score
    assert rep.penalties is not None


# ───────────────────────────── statuses ────────────────────────────
def test_status_bands():
    c = cfg()
    eng = MOFPEngine(c.mofp)
    healthy = eng.evaluate_inputs(healthy_inputs(cagr=0.6, profit_factor=2.2,
                                                 max_drawdown=-0.05, win_rate=0.62, avg_r=0.55))
    assert healthy.status == HEALTHY
    weak = eng.evaluate_inputs(healthy_inputs(cagr=0.05, profit_factor=1.15,
                                              max_drawdown=-0.25, max_dd_duration_frac=0.45,
                                              win_rate=0.33, avg_r=0.05, trades_per_year=5.0))
    assert weak.status in (WEAK, ACCEPTABLE)
    assert weak.viable


# ──────────────────────── report serialization ─────────────────────
def test_report_to_dict_and_summary_tiers():
    c = cfg()
    eng = MOFPEngine(c.mofp)
    rep = eng.evaluate_inputs(healthy_inputs(), healthy_inputs(cagr=0.32))
    summary = rep.summary()
    full = rep.to_dict()
    # summary is the compact tier — no bulky granular blocks
    assert "categories" not in summary
    assert "kill_switches" not in summary
    assert "category_scores" in summary
    # full machine tier carries everything + round-trips through JSON
    for key in ("categories", "kill_switches", "penalties", "baseline"):
        assert key in full
    json.loads(json.dumps(full, default=str))  # serializable


def test_render_markdown_explains_verdict():
    c = cfg()
    eng = MOFPEngine(c.mofp)
    rep = eng.evaluate_inputs(healthy_inputs(cagr=0.70, win_rate=0.40, max_drawdown=-0.22,
                                             avg_r=0.25, profit_factor=1.4, trades=55),
                              healthy_inputs())
    md = render_markdown(rep)
    assert "MOFP" in md
    assert "Trade-off degradation" in md
    assert rep.status in md


def test_write_workspace_tiers(tmp_path):
    c = cfg()
    eng = MOFPEngine(c.mofp)
    rep = eng.evaluate_inputs(healthy_inputs())
    out = write_workspace(rep, str(tmp_path))
    root = tmp_path / out["run_id"]
    assert (root / "machine" / "mofp.json").exists()
    assert (root / "agent" / "mofp_summary.json").exists()
    assert (root / "human" / "mofp_report.md").exists()
    assert (root / "manifest.json").exists()
    # registered in the discovery index
    assert (tmp_path / "index.jsonl").exists()
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["mode"] == "mofp"
    assert manifest["status"] == rep.status


# ────────────────────────── config + e2e ───────────────────────────
def test_production_config_loads_mofp_section():
    cfg_prod = load_config("config/backtest-fundamentals.yaml")
    assert cfg_prod.mofp.enabled
    assert cfg_prod.mofp.kill_switch.max_drawdown_limit > 0
    assert cfg_prod.mofp.penalty.goodhart_amplifier >= 1.0


def test_end_to_end_on_real_pipeline():
    """Drive the real Backtester on synthetic data, then evaluate fitness."""
    from breakq.application.backtest import Backtester
    from breakq.infrastructure.data import SyntheticProvider
    from breakq.infrastructure.ledger.writer import NullLedgerWriter
    from breakq.interface.cli import build_strategies

    c = load_config("config/backtest-fundamentals.yaml")
    c.scan.provider = "synthetic"
    c.scan.symbols = ["ALPHA", "BETA", "GAMMA", "DELTA", "EPSILON"]
    c.backtest.bars = 2500
    prov = SyntheticProvider()
    data = {s: prov.fetch_ohlcv(s, c.scan.timeframe, limit=c.backtest.bars)
            for s in c.scan.symbols}
    bt = Backtester(build_strategies(c), c, calendar="crypto", ledger=NullLedgerWriter())
    result = bt.run(data, c.scan.timeframe)

    eng = MOFPEngine(c.mofp)
    rep = eng.evaluate(result, timeframe=c.scan.timeframe, calendar="crypto")
    assert rep.status in (HEALTHY, ACCEPTABLE, WEAK, REJECTED, NON_VIABLE)
    assert 0.0 <= rep.score <= 100.0
    assert set(rep.categories) == {"growth", "capital_protection", "operational_health"}
    # deterministic: same inputs -> identical verdict
    rep2 = eng.evaluate(result, timeframe=c.scan.timeframe, calendar="crypto")
    assert rep2.score == rep.score and rep2.status == rep.status
