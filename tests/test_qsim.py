"""Tests for the QSIM (Quantitative Stress-test & Structural Immunity Matrix).

Engine *logic* is tested against an injectable :class:`FakeHarness` so the
verdicts are deterministic and the suite stays fast (no real backtests per
assertion).  A single end-to-end test then drives the **real** shared pipeline
on synthetic data to prove integration + determinism (the no-lookahead /
one-pipeline invariant).
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from breakq.config import EngineConfig, load_config
from breakq.models import Trade
from breakq.qsim import (
    EngineReport,
    LeaveOneOutIsolator,
    ParameterPerturbationEngine,
    QSIMHarness,
    QSIMMatrix,
    SignificanceGate,
    WalkForwardValidator,
    build_strategies,
    numeric_params,
    worst_verdict,
)
from breakq.qsim.harness import EvalResult
from breakq.qsim.report import render_markdown, write_workspace
from breakq.qsim.result import FAIL, PASS, SKIP, WARN


# ───────────────────────────── helpers ─────────────────────────────
def mk_trade(symbol="BTCUSDT", strategy="breakout", pnl=100.0, r=1.0):
    ts = pd.Timestamp("2024-01-01", tz="UTC")
    return Trade(
        symbol=symbol, strategy=strategy, direction="long",
        entry_ts=ts, exit_ts=ts, entry_price=100.0, exit_price=101.0,
        qty=1.0, pnl=pnl, fees=0.0, r_multiple=r, reason="target",
        bars_held=5, score=70.0,
    )


def mk_eval(metrics=None, trades=None, n_symbols=5, n_bars=3000, label="x"):
    return EvalResult(
        label=label, metrics=metrics or {}, trades=trades or [],
        n_symbols=n_symbols, n_bars=n_bars,
    )


class FakeHarness:
    """Drop-in for QSIMHarness whose backtest is a deterministic ``model``.

    ``model(params, symbols, lo, hi) -> (metrics_dict, trades_list)`` where
    ``params`` is ``{strategy_name: {param: value}}`` extracted from the strategy
    instances — exactly what the engines vary.
    """

    def __init__(self, base_cfg, symbols, model, n_bars=3000, timeframe="4h"):
        self.base_cfg = base_cfg
        self._symbols = list(symbols)
        self.model = model
        self._n_bars = n_bars
        self.timeframe = timeframe
        self.calendar = "crypto"

    def symbols(self):
        return list(self._symbols)

    def n_bars(self):
        return self._n_bars

    def evaluate(self, strategies=None, cfg=None, symbols=None, lo=0.0, hi=1.0, label=""):
        cfg = cfg or self.base_cfg
        if strategies is None:
            strategies = build_strategies(cfg.strategies)
        params = {s.name: dict(s.p) for s in strategies}
        syms = symbols if symbols is not None else list(self._symbols)
        metrics, trades = self.model(params, syms, lo, hi)
        return EvalResult(label=label, metrics=metrics, trades=trades,
                          n_symbols=len(syms), n_bars=self._n_bars)


def _cfg_with_breakout(vol_z_min=1.5):
    cfg = EngineConfig()
    cfg.strategies = {"breakout": {"enabled": True, "vol_z_min": vol_z_min}}
    return cfg


# ───────────────────────── verdict vocabulary ──────────────────────
def test_worst_verdict_ordering():
    assert worst_verdict([PASS, PASS, PASS]) == PASS
    assert worst_verdict([PASS, WARN, PASS]) == WARN
    assert worst_verdict([PASS, WARN, FAIL]) == FAIL
    assert worst_verdict([SKIP, SKIP]) == SKIP
    assert worst_verdict([SKIP, PASS]) == PASS  # SKIP is neutral


def test_engine_report_summary_excludes_details():
    rep = EngineReport("E", "k", PASS, 0.9, "ok", metrics={"a": 1}, details={"big": list(range(100))})
    s = rep.summary()
    assert "details" not in s
    assert s["verdict"] == PASS and s["metrics"] == {"a": 1}
    assert "details" in rep.to_dict()
    json.dumps(rep.to_dict())  # serializable


# ─────────────────────── significance gate ─────────────────────────
def test_significance_pass_on_significant_sample():
    trades = [mk_trade(r=1.0) for _ in range(40)] + [mk_trade(pnl=-100, r=-1.0) for _ in range(20)]
    rep = SignificanceGate(EngineConfig().qsim.significance, seed=1).run(mk_eval(trades=trades))
    assert rep.verdict == PASS
    assert rep.metrics["p_value"] < 0.05


def test_significance_fail_below_trade_floor():
    trades = [mk_trade(r=1.0) for _ in range(10)]
    rep = SignificanceGate(EngineConfig().qsim.significance, seed=1).run(mk_eval(trades=trades))
    assert rep.verdict == FAIL
    assert any("floor" in r for r in rep.reasons)


def test_significance_warns_on_thin_leg():
    # 50 strong breakout trades (significant) + a 5-trade squeeze overlay (thin)
    trades = ([mk_trade(strategy="breakout", r=1.0) for _ in range(34)]
              + [mk_trade(strategy="breakout", pnl=-100, r=-1.0) for _ in range(16)]
              + [mk_trade(strategy="squeeze", r=1.0) for _ in range(5)])
    rep = SignificanceGate(EngineConfig().qsim.significance, seed=1).run(mk_eval(trades=trades))
    assert rep.verdict == WARN
    assert "squeeze" in rep.metrics["leg_counts"]
    assert rep.details["thin_legs"].get("squeeze") == 5


def test_significance_warns_when_mean_r_not_significant():
    trades = [mk_trade(r=1.0) for _ in range(20)] + [mk_trade(pnl=-100, r=-1.0) for _ in range(20)]
    rep = SignificanceGate(EngineConfig().qsim.significance, seed=1).run(mk_eval(trades=trades))
    assert rep.verdict == WARN
    assert rep.metrics["p_value"] >= 0.05


def test_significance_fail_on_zero_trades():
    rep = SignificanceGate(EngineConfig().qsim.significance, seed=1).run(mk_eval(trades=[]))
    assert rep.verdict == FAIL


# ───────────────────── parameter perturbation ──────────────────────
def _plateau_model(params, symbols, lo, hi):
    x = params["breakout"]["vol_z_min"]
    sharpe = 2.0 - 0.3 * abs(x - 1.5)            # broad plateau
    return ({"sharpe": sharpe, "profit_factor": 1.8, "total_return": 0.5,
             "max_drawdown": -0.1}, [mk_trade() for _ in range(50)])


def _needle_model(params, symbols, lo, hi):
    x = params["breakout"]["vol_z_min"]
    d = abs(x - 1.5)
    sharpe = 2.0 if d < 1e-9 else max(-2.0, 2.0 - 60.0 * d)   # sharp needle
    pf = 1.8 if d < 1e-9 else 0.6
    return ({"sharpe": sharpe, "profit_factor": pf, "total_return": 0.5,
             "max_drawdown": -0.1}, [mk_trade() for _ in range(50)])


def test_perturbation_pass_on_plateau():
    cfg = _cfg_with_breakout(1.5)
    h = FakeHarness(cfg, ["A", "B", "C"], _plateau_model)
    eng = ParameterPerturbationEngine(cfg.qsim.perturbation, seed=3)
    rep = eng.run(h, h.evaluate(label="baseline"))
    assert rep.verdict == PASS
    assert rep.metrics["pass_rate"] >= 0.7
    assert rep.metrics["most_sensitive"] == "breakout.vol_z_min"


def test_perturbation_fail_on_needle():
    cfg = _cfg_with_breakout(1.5)
    h = FakeHarness(cfg, ["A", "B", "C"], _needle_model)
    eng = ParameterPerturbationEngine(cfg.qsim.perturbation, seed=3)
    rep = eng.run(h, h.evaluate(label="baseline"))
    assert rep.verdict == FAIL
    assert rep.metrics["pass_rate"] < 0.5


def test_perturbation_skips_without_tunable_params():
    cfg = EngineConfig()
    cfg.strategies = {"breakout": {"enabled": True}}   # no explicit numeric knob
    h = FakeHarness(cfg, ["A", "B"], _plateau_model)
    rep = ParameterPerturbationEngine(cfg.qsim.perturbation, seed=1).run(h, h.evaluate())
    assert rep.verdict == SKIP


def test_numeric_params_filters_sentinels_bools_zeros():
    cfg_strats = {"momentum": {"enabled": True, "regime_er_min": 0.5, "max_stack_atr": 99.0,
                               "regime_gate": True, "trend_slope_bars": 0}}
    out = numeric_params(cfg_strats)
    assert out == {"momentum": {"regime_er_min": 0.5}}


# ───────────────────────── walk-forward ────────────────────────────
def _wf_model(oos_sharpe):
    def model(params, symbols, lo, hi):
        # anchored IS windows start at 0; OOS windows start later (lo > 0)
        sharpe = 2.0 if lo == 0.0 else oos_sharpe
        return ({"sharpe": sharpe, "profit_factor": 1.5, "total_return": 0.3,
                 "max_drawdown": -0.1}, [mk_trade() for _ in range(20)])
    return model


def test_walkforward_pass_when_oos_holds():
    cfg = EngineConfig()
    h = FakeHarness(cfg, ["A", "B", "C"], _wf_model(oos_sharpe=1.8))
    rep = WalkForwardValidator(cfg.qsim.walkforward).run(h, h.evaluate())
    assert rep.verdict == PASS
    assert rep.metrics["wfe"] >= cfg.qsim.walkforward.min_wfe


def test_walkforward_fail_on_oos_collapse():
    cfg = EngineConfig()
    h = FakeHarness(cfg, ["A", "B", "C"], _wf_model(oos_sharpe=-0.5))
    rep = WalkForwardValidator(cfg.qsim.walkforward).run(h, h.evaluate())
    assert rep.verdict == FAIL


def test_walkforward_fail_on_low_efficiency():
    cfg = EngineConfig()
    # OOS positive but tiny -> WFE below floor
    h = FakeHarness(cfg, ["A", "B", "C"], _wf_model(oos_sharpe=0.1))
    rep = WalkForwardValidator(cfg.qsim.walkforward).run(h, h.evaluate())
    assert rep.verdict == FAIL
    assert rep.metrics["wfe"] < cfg.qsim.walkforward.min_wfe


# ───────────────────────── leave-one-out ───────────────────────────
def _loo_model(contrib):
    """contrib: {symbol: total_return_contribution}. Baseline trades carry the
    per-symbol PnL used for the concentration measure."""
    syms_all = list(contrib)

    def model(params, symbols, lo, hi):
        total = sum(contrib[s] for s in symbols)
        # trades reflect per-symbol pnl so the concentration index is computed
        trades = []
        for s in symbols:
            pnl = contrib[s] * 1000.0
            trades.append(mk_trade(symbol=s, pnl=pnl, r=1.0 if pnl > 0 else -1.0))
        wins = sum(t.pnl for t in trades if t.pnl > 0)
        loss = -sum(t.pnl for t in trades if t.pnl <= 0)
        pf = (wins / loss) if loss > 0 else (float("inf") if wins > 0 else 0.0)
        return ({"sharpe": total, "profit_factor": pf, "total_return": total,
                 "max_drawdown": -0.1}, trades)
    return model


def test_loo_pass_when_alpha_distributed():
    contrib = {f"S{i}": 0.2 for i in range(5)}   # evenly spread, all positive
    cfg = EngineConfig()
    h = FakeHarness(cfg, list(contrib), _loo_model(contrib))
    rep = LeaveOneOutIsolator(cfg.qsim.leave_one_out).run(h, h.evaluate())
    assert rep.verdict == PASS
    assert rep.metrics["top_pnl_share"] <= cfg.qsim.leave_one_out.max_pnl_share


def test_loo_fail_when_alpha_hijacked():
    # one asset carries everything; the rest are net-negative
    contrib = {"WINNER": 0.9, "A": -0.05, "B": -0.05, "C": -0.05, "D": -0.05}
    cfg = EngineConfig()
    h = FakeHarness(cfg, list(contrib), _loo_model(contrib))
    rep = LeaveOneOutIsolator(cfg.qsim.leave_one_out).run(h, h.evaluate())
    assert rep.verdict == FAIL
    assert rep.metrics["top_contributor"] == "WINNER"
    assert "WINNER" in rep.metrics["broke_when_dropped"]


def test_loo_skips_on_tiny_universe():
    contrib = {"A": 0.5, "B": 0.5}
    cfg = EngineConfig()
    h = FakeHarness(cfg, list(contrib), _loo_model(contrib))
    rep = LeaveOneOutIsolator(cfg.qsim.leave_one_out).run(h, h.evaluate())
    assert rep.verdict == SKIP


# ───────────────────── matrix orchestration ────────────────────────
def test_matrix_overall_is_worst_engine(monkeypatch):
    cfg = _cfg_with_breakout(1.5)
    h = FakeHarness(cfg, ["A", "B", "C", "D", "E"], _plateau_model)
    matrix = QSIMMatrix(h, cfg)

    # Force a known mix of verdicts.
    matrix.significance.run = lambda baseline: EngineReport("S", "significance", PASS, 1.0, "ok")
    matrix.walkforward.run = lambda harness, baseline: EngineReport("W", "walkforward", WARN, 0.5, "meh")
    matrix.loo.run = lambda harness, baseline: EngineReport("L", "leave_one_out", PASS, 0.9, "ok")
    matrix.perturbation.run = lambda harness, baseline: EngineReport("P", "perturbation", PASS, 0.9, "ok")

    report = matrix.run()
    assert report.overall == "CONDITIONAL"   # worst was WARN
    assert len(report.engines) == 4
    json.dumps(report.to_dict(), default=str)
    json.dumps(report.summary(), default=str)


def test_matrix_fail_fast(monkeypatch):
    cfg = _cfg_with_breakout(1.5)
    cfg.qsim.fail_fast = True
    h = FakeHarness(cfg, ["A", "B", "C", "D", "E"], _plateau_model)
    matrix = QSIMMatrix(h, cfg)
    matrix.significance.run = lambda baseline: EngineReport("S", "significance", FAIL, 0.0, "noise")
    report = matrix.run()
    assert report.overall == "FRAGILE"
    assert len(report.engines) == 1   # stopped after the first FAIL


# ─────────────────────── real pipeline (e2e) ───────────────────────
def _synth_universe(symbols, n=900):
    """Distinct trending + noisy OHLCV per symbol so the real strategies fire."""
    data = {}
    for k, sym in enumerate(symbols):
        rng = np.random.default_rng(100 + k)
        idx = pd.date_range("2021-01-01", periods=n, freq="4h", tz="UTC")
        drift = np.linspace(0, 0.6 + 0.1 * k, n)
        close = 100.0 * np.exp(drift + np.cumsum(rng.normal(0, 0.02, n)))
        open_ = np.roll(close, 1); open_[0] = close[0]
        high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.01, n)))
        low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.01, n)))
        vol = rng.lognormal(10, 0.5, n)
        data[sym] = pd.DataFrame(
            {"open": open_, "high": high, "low": low, "close": close, "volume": vol},
            index=idx,
        )
    return data


@pytest.fixture(scope="module")
def real_harness():
    cfg = EngineConfig()
    cfg.risk.min_score = 0.0          # admit signals so the engines have trades
    cfg.scan.timeframe = "4h"
    cfg.backtest.warmup_bars = 210
    cfg.strategies = {"breakout": {"enabled": True, "vol_z_min": 0.5, "max_width_atr": 6.0}}
    data = _synth_universe(["AAA", "BBB", "CCC", "DDD", "EEE"], n=900)
    return cfg, QSIMHarness(cfg, data, calendar="crypto")


def test_harness_is_deterministic(real_harness):
    cfg, h = real_harness
    a = h.evaluate(label="a")
    b = h.evaluate(label="b")
    assert a.n_trades == b.n_trades
    assert a.metrics.get("sharpe") == b.metrics.get("sharpe")


def test_end_to_end_matrix_runs_real_pipeline(real_harness):
    cfg, h = real_harness
    # small but real budget
    cfg.qsim.perturbation.samples = 4
    cfg.qsim.perturbation.grid_points = 2
    cfg.qsim.walkforward.n_splits = 3
    cfg.qsim.significance.bootstrap = 200
    report = QSIMMatrix(h, cfg).run()
    assert report.overall in ("IMMUNE", "CONDITIONAL", "FRAGILE", "INCONCLUSIVE")
    assert len(report.engines) == 4
    keys = {e.key for e in report.engines}
    assert keys == {"perturbation", "walkforward", "leave_one_out", "significance"}
    for e in report.engines:
        assert e.verdict in (PASS, WARN, FAIL, SKIP)
        assert 0.0 <= e.score <= 1.0
    json.dumps(report.to_dict(), default=str)   # fully serializable


def test_write_workspace_creates_tiers(real_harness, tmp_path):
    cfg, h = real_harness
    cfg.qsim.perturbation.samples = 3
    cfg.qsim.perturbation.grid_points = 2
    cfg.qsim.walkforward.n_splits = 3
    cfg.qsim.significance.bootstrap = 100
    report = QSIMMatrix(h, cfg).run()
    out = write_workspace(report, str(tmp_path))
    root = tmp_path / out["run_id"]
    assert (root / "machine" / "qsim.json").exists()
    assert (root / "agent" / "qsim_summary.json").exists()
    assert (root / "human" / "qsim_report.md").exists()
    assert (root / "manifest.json").exists()
    assert (tmp_path / "index.jsonl").exists()
    # markdown renders without error and mentions the verdict
    md = render_markdown(report)
    assert report.overall in md


def test_production_config_loads_qsim_section():
    cfg = load_config("config/backtest-fundamentals.yaml")
    assert hasattr(cfg, "qsim")
    assert cfg.qsim.significance.min_trades >= 1
