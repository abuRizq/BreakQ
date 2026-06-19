"""Tests for WFO-CV — the Hybrid Cross-Validation & Temporal Isolation Engine.

Engine *logic* is tested against an injectable ``FakeHarness`` whose backtest is a
deterministic return-generating model, so verdicts are reproducible and the suite
stays fast.  Two end-to-end tests then drive the **real** shared pipeline on
synthetic OHLCV to prove integration + determinism (the no-lookahead /
one-pipeline invariant the protocol inherits).
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
import pytest

from breakq.application.backtest.metrics import compute_metrics
from breakq.shared.config import EngineConfig
from breakq.infrastructure.config_loader import load_config
from breakq.domain.models import Trade
from breakq.application.wfocv import (
    CombinatorialPurgedCV,
    OverlappingWalkForward,
    PurgedCVBiasAudit,
    WFOCVHarness,
    WFOCVProtocol,
    build_tearsheet_html,
    grade,
    render_markdown,
    write_workspace,
)
from breakq.application.wfocv import EvalResult
from breakq.application.wfocv.result import (
    DEPLOYABLE,
    FAIL,
    INSTITUTIONAL,
    OVERFIT,
    PASS,
    ROBUST,
    SKIP,
    WARN,
    WEAK,
)
from breakq.application.wfocv.stats import (
    deflated_sharpe,
    norm_cdf,
    norm_ppf,
    path_metrics,
    per_bar_sharpe,
    probabilistic_sharpe,
)
from breakq.application.wfocv.windows import (
    bars_per_month,
    embargo_end,
    equal_time_blocks,
    span_months,
    walk_forward_windows,
)

BPY = 365.0 * 86400.0 / 14400.0   # 4h crypto bars per year (2190)


# ───────────────────────────── helpers ─────────────────────────────
def mk_trade(symbol="BTCUSDT", strategy="breakout", pnl=100.0, r=1.0):
    ts = pd.Timestamp("2024-01-01", tz="UTC")
    return Trade(
        symbol=symbol, strategy=strategy, direction="long",
        entry_ts=ts, exit_ts=ts, entry_price=100.0, exit_price=101.0,
        qty=1.0, pnl=pnl, fees=0.0, r_multiple=r, reason="target",
        bars_held=5, score=70.0,
    )


class FakeHarness:
    """Drop-in for WFOCVHarness whose backtest is a deterministic return model.

    ``mu`` is the per-bar drift: a positive edge produces profitable IS/OOS/paths,
    a negative one collapses every gate.  Each window's returns are seeded from
    its (start, end) bounds so the model is reproducible yet window-dependent.
    """

    def __init__(self, base_cfg, symbols, mu, sigma=0.012, n_total=4000,
                 timeframe="4h", calendar="crypto", seed=0, mu_oos=None):
        self.base_cfg = base_cfg
        self._symbols = list(symbols)
        self.mu, self.sigma = mu, sigma
        self.mu_oos = mu_oos      # if set, windows labelled "OOS*" use this drift
        self.timeframe, self.calendar = timeframe, calendar
        self.bars_per_year = BPY
        self._n = n_total
        self._seed = seed
        self.t_min = pd.Timestamp("2021-01-01", tz="UTC")
        self.t_max = self.t_min + pd.Timedelta(hours=4 * n_total)

    def symbols(self):
        return list(self._symbols)

    def n_bars(self):
        return self._n

    def min_bars(self):
        return self._n

    def bars_per_month(self):
        return self.bars_per_year / 12.0

    def span_months(self):
        return span_months(self.t_min, self.t_max)

    def evaluate(self, start=None, end=None, symbols=None, strategies=None,
                 cfg=None, label="", min_bars=2):
        s = start or self.t_min
        e = end or self.t_max
        nbars = max(3, int((e - s).total_seconds() // (4 * 3600)))
        seed = (self._seed + int(s.value % 1_000_003) + int(e.value % 7919) * 13) & 0x7FFFFFFF
        rng = np.random.default_rng(seed)
        mu = self.mu_oos if (self.mu_oos is not None and label.startswith("OOS")) else self.mu
        rets = rng.normal(mu, self.sigma, nbars)
        idx = pd.date_range(s, periods=nbars, freq="4h", tz="UTC")
        eq = pd.Series(100_000.0 * np.cumprod(1.0 + rets), index=idx)
        ntr = max(0, nbars // 25)
        p_win = min(0.95, max(0.05, 0.5 + 40.0 * mu))
        trades = []
        for i in range(ntr):
            win = rng.random() < p_win
            trades.append(mk_trade(symbol=self._symbols[i % len(self._symbols)],
                                   pnl=120.0 if win else -100.0,
                                   r=1.2 if win else -1.0))
        metrics = compute_metrics(eq, trades, self.bars_per_year)
        return EvalResult(label=label, metrics=metrics, trades=trades,
                          n_symbols=len(self._symbols), n_bars=nbars, equity=eq)


def _cfg():
    cfg = EngineConfig()
    cfg.scan.timeframe = "4h"
    return cfg


# ───────────────────────────── stats ───────────────────────────────
def test_norm_cdf_ppf_roundtrip():
    assert abs(norm_cdf(0.0) - 0.5) < 1e-9
    assert abs(norm_ppf(0.975) - 1.959963985) < 1e-4
    for p in (0.01, 0.1, 0.5, 0.9, 0.99):
        assert abs(norm_cdf(norm_ppf(p)) - p) < 1e-6


def test_psr_discounts_noise_and_fat_tails():
    rng = np.random.default_rng(1)
    signal = rng.normal(0.001, 0.01, 3000)
    noise = rng.normal(0.0, 0.01, 3000)
    assert probabilistic_sharpe(signal) > 0.95
    assert probabilistic_sharpe(noise) < 0.7
    # short samples are less certain than long ones at the same per-bar SR
    short = rng.normal(0.001, 0.01, 60)
    assert probabilistic_sharpe(short) < probabilistic_sharpe(signal)


def test_dsr_deflates_below_psr_under_many_trials():
    rng = np.random.default_rng(2)
    r = rng.normal(0.0008, 0.01, 3000)
    psr = probabilistic_sharpe(r)
    dsr, sr0 = deflated_sharpe(r, n_trials=50)
    assert sr0 > 0                 # the multiple-testing benchmark is positive
    assert dsr <= psr + 1e-9       # deflation never increases confidence
    # more searched configurations => a higher benchmark => a lower (never higher) DSR
    dsr_more, sr0_more = deflated_sharpe(r, n_trials=500)
    assert sr0_more >= sr0
    assert dsr_more <= dsr + 1e-9


def test_dsr_variance_basis_is_stable_not_fold_dispersion():
    # The DSR benchmark must come from the analytic Sharpe-estimator std, which is
    # independent of how many folds happen to be chopped out of the SAME series.
    # (The old implementation fed cross-fold Sharpe dispersion into the benchmark,
    # so the verdict swung with the fold count / fetch window.)
    from breakq.application.wfocv.stats import sharpe_estimator_std, expected_max_sharpe
    rng = np.random.default_rng(5)
    r = rng.normal(0.0006, 0.012, 4000)
    std = sharpe_estimator_std(r)
    assert std > 0
    # benchmark depends only on (std, n_trials), not on any fold partition
    _, sr0_a = deflated_sharpe(r, n_trials=20)
    assert abs(sr0_a - expected_max_sharpe(std, 20)) < 1e-12


def test_path_metrics_on_known_series():
    r = np.full(500, 0.001)        # constant positive return -> no drawdown
    m = path_metrics(r, BPY)
    assert m["total_return"] > 0
    assert m["max_drawdown"] == 0.0
    assert m["sharpe"] == 0.0 or math.isinf(m["sharpe"]) or m["sharpe"] > 0


# ──────────────────────────── windows ──────────────────────────────
def test_walk_forward_windows_overlap_and_separation():
    t0 = pd.Timestamp("2021-01-01", tz="UTC")
    t1 = t0 + pd.DateOffset(months=42)
    ws = walk_forward_windows(t0, t1, 24, 6, 6, scheme="rolling")
    assert len(ws) >= 2
    for w in ws:
        assert w.test_start >= w.train_end          # OOS strictly after train (no leak)
        assert w.test_end > w.test_start
    # consecutive OOS windows advance by the step (sequential, non-overlapping at 6/6)
    assert ws[1].test_start > ws[0].test_start


def test_anchored_scheme_expands_train():
    t0 = pd.Timestamp("2021-01-01", tz="UTC")
    t1 = t0 + pd.DateOffset(months=42)
    ws = walk_forward_windows(t0, t1, 24, 6, 6, scheme="anchored")
    assert all(w.train_start == t0 for w in ws)     # anchored train always starts at t0


def test_equal_time_blocks_partition():
    t0 = pd.Timestamp("2021-01-01", tz="UTC")
    t1 = t0 + pd.Timedelta(days=120)
    blocks = equal_time_blocks(t0, t1, 4)
    assert len(blocks) == 4
    assert blocks[0][0] == t0 and blocks[-1][1] == t1
    assert blocks[0][1] == blocks[1][0]             # contiguous


def test_embargo_trims_trailing_bars():
    t0 = pd.Timestamp("2021-01-01", tz="UTC")
    t1 = t0 + pd.Timedelta(hours=4 * 1000)
    end = embargo_end(t0, t1, embargo_frac=0.02, purge_bars=0, timeframe="4h")
    assert t0 < end < t1
    assert bars_per_month("4h") > 0


# ──────────────────────── grading rule ─────────────────────────────
def test_grade_is_deterministic_banding():
    assert grade(PASS, 85.0) == INSTITUTIONAL
    assert grade(PASS, 70.0) == ROBUST
    assert grade(PASS, 55.0) == DEPLOYABLE
    assert grade(PASS, 40.0) == WEAK
    assert grade(WARN, 60.0) == DEPLOYABLE
    assert grade(WARN, 30.0) == WEAK
    assert grade(FAIL, 20.0) == OVERFIT
    assert grade(FAIL, 50.0) == WEAK
    assert grade(SKIP, 99.0) == "INCONCLUSIVE"


# ─────────────────── walk-forward engine logic ─────────────────────
def test_walkforward_pass_on_persistent_edge():
    cfg = _cfg()
    h = FakeHarness(cfg, ["A", "B", "C"], mu=0.0010, n_total=6000)
    rep = OverlappingWalkForward(cfg.wfocv.walkforward).run(h)
    assert rep.verdict == PASS
    assert rep.metrics["oos_positive_fraction"] >= cfg.wfocv.walkforward.min_positive_fraction


def test_walkforward_fail_on_oos_collapse():
    cfg = _cfg()
    # in-sample edge is real, but it evaporates out-of-sample -> genuine collapse
    h = FakeHarness(cfg, ["A", "B", "C"], mu=0.0010, mu_oos=-0.0010, n_total=6000)
    rep = OverlappingWalkForward(cfg.wfocv.walkforward).run(h)
    assert rep.verdict == FAIL


def test_walkforward_adapts_short_history():
    cfg = _cfg()
    # ~11 months of 4h bars: far below the 24+6 target -> windows auto-shrink
    h = FakeHarness(cfg, ["A", "B", "C"], mu=0.0010, n_total=2000)
    rep = OverlappingWalkForward(cfg.wfocv.walkforward).run(h)
    assert rep.verdict in (PASS, WARN, FAIL)
    assert rep.metrics.get("adapted") is True


def test_walkforward_fail_when_unprofitable_in_and_out_of_sample():
    cfg = _cfg()
    # Losing money BOTH in- and out-of-sample must FAIL on the OOS-collapse floor.
    # Previously the `mean_is <= 0` branch was tested first and short-circuited to
    # a lenient WARN, masking the collapse — a strategy with no edge anywhere
    # could escape with only a warning.
    h = FakeHarness(cfg, ["A", "B", "C"], mu=-0.0008, n_total=6000)
    rep = OverlappingWalkForward(cfg.wfocv.walkforward).run(h)
    assert rep.verdict == FAIL


# ─────────────────── purged-CV / bias audit logic ──────────────────
def test_purged_cv_pass_on_significant_edge():
    cfg = _cfg()
    h = FakeHarness(cfg, ["A", "B", "C"], mu=0.0010, n_total=6000)
    rep = PurgedCVBiasAudit(cfg.wfocv.purged_cv).run(h)
    assert rep.verdict in (PASS, WARN)
    assert rep.metrics["psr"] > 0.5
    assert "dsr" in rep.metrics


def test_purged_cv_fail_without_edge():
    cfg = _cfg()
    h = FakeHarness(cfg, ["A", "B", "C"], mu=-0.0006, n_total=6000)
    rep = PurgedCVBiasAudit(cfg.wfocv.purged_cv).run(h)
    assert rep.verdict == FAIL


def test_dsr_trials_decoupled_from_fold_count():
    # The DSR multiple-testing trial count must reflect search breadth, NOT the CV
    # fold count: it must be stable across n_folds (and therefore across the
    # --quick budget, which used to shrink n_folds and silently change the verdict).
    from breakq.application.wfocv.purged_cv import DSR_DEFAULT_TRIALS

    cfg = _cfg()
    cfg.wfocv.purged_cv.n_trials = 0  # auto -> stable default, independent of folds
    h = FakeHarness(cfg, ["A", "B", "C"], mu=0.0009, n_total=6000)
    cfg.wfocv.purged_cv.n_folds = 4
    rep4 = PurgedCVBiasAudit(cfg.wfocv.purged_cv).run(h)
    cfg.wfocv.purged_cv.n_folds = 8
    rep8 = PurgedCVBiasAudit(cfg.wfocv.purged_cv).run(h)
    assert rep4.metrics["n_trials"] == DSR_DEFAULT_TRIALS
    assert rep8.metrics["n_trials"] == DSR_DEFAULT_TRIALS
    # an explicit positive n_trials still overrides the default
    cfg.wfocv.purged_cv.n_trials = 50
    rep = PurgedCVBiasAudit(cfg.wfocv.purged_cv).run(h)
    assert rep.metrics["n_trials"] == 50


# ────────────────────────── CPCV logic ─────────────────────────────
def test_cpcv_pass_on_path_robust_edge():
    cfg = _cfg()
    cfg.wfocv.cpcv.n_groups = 8
    cfg.wfocv.cpcv.test_groups = 5
    cfg.wfocv.cpcv.target_paths = 120
    h = FakeHarness(cfg, ["A", "B", "C"], mu=0.0012, n_total=6000)
    rep = CombinatorialPurgedCV(cfg.wfocv.cpcv, seed=7).run(h)
    assert rep.verdict == PASS
    assert rep.metrics["n_paths"] >= 56          # C(8,5)=56 combinatorial paths at least
    assert rep.metrics["profitable_fraction"] >= cfg.wfocv.cpcv.min_profitable_fraction


def test_cpcv_fail_on_path_dependent_drag():
    cfg = _cfg()
    cfg.wfocv.cpcv.n_groups = 8
    cfg.wfocv.cpcv.test_groups = 5
    cfg.wfocv.cpcv.target_paths = 120
    h = FakeHarness(cfg, ["A", "B", "C"], mu=-0.0006, n_total=6000)
    rep = CombinatorialPurgedCV(cfg.wfocv.cpcv, seed=7).run(h)
    assert rep.verdict == FAIL


def test_cpcv_path_count_reaches_target_via_bootstrap():
    cfg = _cfg()
    cfg.wfocv.cpcv.n_groups = 6
    cfg.wfocv.cpcv.test_groups = 3   # C(6,3)=20 combinatorial
    cfg.wfocv.cpcv.target_paths = 100
    h = FakeHarness(cfg, ["A", "B", "C"], mu=0.0010, n_total=6000)
    rep = CombinatorialPurgedCV(cfg.wfocv.cpcv, seed=7).run(h)
    assert rep.metrics["n_combinatorial"] == 20
    assert rep.metrics["n_paths"] == 100          # topped up with block-bootstrap
    assert rep.metrics["n_bootstrap"] == 80


# ──────────────────── protocol orchestration ───────────────────────
def test_protocol_institutional_on_strong_edge():
    cfg = _cfg()
    cfg.wfocv.cpcv.n_groups = 8
    cfg.wfocv.cpcv.test_groups = 5
    cfg.wfocv.cpcv.target_paths = 120
    h = FakeHarness(cfg, ["A", "B", "C", "D", "E"], mu=0.0012, n_total=6000)
    report = WFOCVProtocol(h, cfg).run()
    assert report.final_verdict in (INSTITUTIONAL, ROBUST, DEPLOYABLE)
    assert report.deployable
    assert len(report.engines) == 3
    json.dumps(report.to_dict(), default=str)
    json.dumps(report.summary(), default=str)


def test_protocol_overfit_on_drag():
    cfg = _cfg()
    cfg.wfocv.cpcv.n_groups = 8
    cfg.wfocv.cpcv.test_groups = 5
    cfg.wfocv.cpcv.target_paths = 120
    h = FakeHarness(cfg, ["A", "B", "C", "D", "E"], mu=-0.0007, n_total=6000)
    report = WFOCVProtocol(h, cfg).run()
    assert report.final_verdict in (OVERFIT, WEAK)
    assert not report.deployable


# ──────────────────────── reporting ────────────────────────────────
def test_tearsheet_and_workspace(tmp_path):
    cfg = _cfg()
    cfg.wfocv.cpcv.n_groups = 6
    cfg.wfocv.cpcv.test_groups = 4
    cfg.wfocv.cpcv.target_paths = 60
    h = FakeHarness(cfg, ["A", "B", "C", "D", "E"], mu=0.0011, n_total=6000)
    report = WFOCVProtocol(h, cfg).run()

    md = render_markdown(report)
    assert report.final_verdict in md
    htmldoc = build_tearsheet_html(report)
    assert "<!DOCTYPE html>" in htmldoc and report.final_verdict in htmldoc

    out = write_workspace(report, str(tmp_path))
    root = tmp_path / out["run_id"]
    assert (root / "machine" / "wfocv.json").exists()
    assert (root / "agent" / "wfocv_summary.json").exists()
    assert (root / "human" / "wfocv_report.md").exists()
    assert (root / "human" / "tearsheet.html").exists()
    assert (root / "manifest.json").exists()
    assert (tmp_path / "index.jsonl").exists()


# ─────────────────── real pipeline (end-to-end) ────────────────────
def _synth_universe(symbols, n=2200):
    data = {}
    for k, sym in enumerate(symbols):
        rng = np.random.default_rng(200 + k)
        idx = pd.date_range("2021-01-01", periods=n, freq="4h", tz="UTC")
        drift = np.linspace(0, 0.7 + 0.1 * k, n)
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
    cfg.risk.min_score = 0.0
    cfg.scan.timeframe = "4h"
    cfg.backtest.warmup_bars = 210
    cfg.strategies = {"breakout": {"enabled": True, "vol_z_min": 0.5, "max_width_atr": 6.0}}
    cfg.wfocv.purged_cv.n_folds = 4
    cfg.wfocv.cpcv.n_groups = 5
    cfg.wfocv.cpcv.test_groups = 3
    cfg.wfocv.cpcv.target_paths = 40
    data = _synth_universe(["AAA", "BBB", "CCC", "DDD", "EEE"], n=2200)
    return cfg, WFOCVHarness(cfg, data, calendar="crypto")


def test_real_harness_deterministic(real_harness):
    cfg, h = real_harness
    a = h.evaluate(label="a")
    b = h.evaluate(label="b")
    assert a.n_trades == b.n_trades
    assert a.metrics.get("sharpe") == b.metrics.get("sharpe")


def test_end_to_end_protocol_runs_real_pipeline(real_harness):
    cfg, h = real_harness
    report = WFOCVProtocol(h, cfg).run()
    assert report.final_verdict in (INSTITUTIONAL, ROBUST, DEPLOYABLE, WEAK, OVERFIT, "INCONCLUSIVE")
    assert len(report.engines) == 3
    keys = {e.key for e in report.engines}
    assert keys == {"walkforward", "purged_cv", "cpcv"}
    for e in report.engines:
        assert e.verdict in (PASS, WARN, FAIL, SKIP)
        assert 0.0 <= e.score <= 1.0
    assert 0.0 <= report.robustness_index <= 100.0
    json.dumps(report.to_dict(), default=str)


def test_production_config_loads_wfocv_section():
    cfg = load_config("config/backtest-fundamentals.yaml")
    assert hasattr(cfg, "wfocv")
    assert cfg.wfocv.walkforward.train_months == 24.0
    assert cfg.wfocv.cpcv.n_groups >= 2
