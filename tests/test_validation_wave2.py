"""Wave-2 suites (parameter / overfit / execution / data) + tearsheet tests."""
from __future__ import annotations

import json
import math

import numpy as np
import pytest

from breakq.application.validation.report.tearsheet import build_tearsheet_html
from breakq.application.validation.report.workspace import write_workspace
from breakq.application.validation.runner import run_validation
from breakq.application.validation.suites.base import FAIL, PASS, SKIP, WARN
from breakq.infrastructure.data import SyntheticProvider
from breakq.shared.config import EngineConfig


def _universe(bars=3000, seed=11, symbols=("ALPHA", "BETA", "GAMMA", "DELTA")):
    prov = SyntheticProvider(seed=seed)
    return {s: prov.fetch_ohlcv(s, "4h", limit=bars) for s in symbols}


def _cfg(tmp_path) -> EngineConfig:
    cfg = EngineConfig()
    # Explicitly tuned params -> the parameter suite has a surface to probe.
    cfg.strategies = {"breakout": {"enabled": True, "lookback": 20,
                                   "vol_z_min": 1.2}}
    cfg.risk.min_score = 25.0
    cfg.paths.runs_dir = str(tmp_path / "runs")
    v = cfg.validation
    v.execution.n_jobs = 1
    v.temporal.train_months = 6.0
    v.temporal.test_months = 2.0
    v.temporal.step_months = 2.0
    v.temporal.min_oos_trades = 1
    v.temporal.min_usable_folds = 3
    # Small but non-zero budgets so every wave-2 gate is exercised.
    b = v.standard
    b.permutations = 10
    b.random_entry = 8
    b.param_samples = 12
    b.cpcv_blocks = 8
    b.noise_seeds = 3
    b.drop_seeds = 2
    b.outage_runs = 1
    b.capacity_points = 0
    b.wf_folds = 6
    return cfg


@pytest.fixture(scope="module")
def full_report(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wave2")
    cfg = _cfg(tmp)
    report = run_validation(cfg, _universe(), "4h", calendar="crypto",
                            level="standard")
    return cfg, report


def _suite(report, name):
    for s in report.suites:
        if s.suite == name:
            return s
    raise AssertionError(f"suite {name} missing")


class TestParameterSuite:
    def test_gates_and_metrics(self, full_report):
        _, report = full_report
        s = _suite(report, "parameter")
        assert s.verdict in (PASS, WARN, FAIL)
        keys = {g.key for g in s.gates}
        assert {"profitable_fraction", "plateau_ratio", "robust_cv"} <= keys
        assert s.metrics["n_params"] == 2
        assert s.metrics["n_samples"] > 0
        assert "strategies.breakout.lookback" in s.metrics["sensitivities"]
        curves = s.details["curves"]
        assert set(curves) == {"strategies.breakout.lookback",
                               "strategies.breakout.vol_z_min"}
        for pts in curves.values():
            assert len(pts) >= 3

    def test_unperturbable_int_reported(self, tmp_path):
        cfg = _cfg(tmp_path)
        # range_bars=2 has no second lattice point within +/-20%.
        cfg.strategies = {"breakout": {"enabled": True},
                          "session_orb": {"enabled": False, "range_bars": 2}}
        from breakq.application.validation.suites.base import RunContext
        from breakq.application.validation.suites.parameter import ParameterSuite

        ctx = RunContext(cfg=cfg, budget=cfg.validation.standard, service=None,
                         baseline=None, level="standard", timeframe="4h",
                         calendar="crypto", root_seed=7)
        suite = ParameterSuite(ctx)
        assert suite.plan() == []      # disabled strategy -> nothing tuned
        cfg.strategies = {"breakout": {"enabled": True, "adx_min": 2}}
        suite = ParameterSuite(ctx)
        tasks = suite.plan()
        assert tasks == []
        assert suite._unperturbable == ["breakout.adx_min"]
        rep = suite.evaluate([])
        assert rep.verdict == SKIP
        assert "adx_min" in rep.reasons[0]


class TestOverfitSuite:
    def test_cpcv_paths_and_gates(self, full_report):
        _, report = full_report
        s = _suite(report, "overfit")
        cpcv = s.details["cpcv"]
        assert cpcv["n_paths"] == math.comb(cpcv["n_blocks"], cpcv["test_groups"])
        keys = {g.key for g in s.gates}
        assert {"cpcv_profitable_fraction", "cpcv_median_sharpe",
                "cpcv_tail_drawdown", "permutation_p",
                "random_entry_null", "pbo"} <= keys
        pbo_gate = next(g for g in s.gates if g.key == "pbo")
        assert pbo_gate.verdict == SKIP          # single-candidate mode
        perm = s.details["permutation"]
        assert 0.0 < perm["p_value"] <= 1.0
        assert len(perm["null_returns"]) == perm["n_effective"]
        null = s.details["random_entry"]
        assert len(null["null_avg_rs"]) == null["n_effective"]
        assert len(s.details["path_sharpes"]) == cpcv["n_paths"]

    def test_quick_level_skips_permutations(self, tmp_path):
        cfg = _cfg(tmp_path)
        report = run_validation(cfg, _universe(bars=1800), "4h",
                                calendar="crypto", level="quick",
                                suites=["overfit"])
        s = _suite(report, "overfit")
        perm_gate = next(g for g in s.gates if g.key == "permutation_p")
        null_gate = next(g for g in s.gates if g.key == "random_entry_null")
        assert perm_gate.verdict == SKIP
        assert null_gate.verdict == SKIP


class TestExecutionStressSuite:
    def test_friction_ladder(self, full_report):
        _, report = full_report
        s = _suite(report, "execution")
        gate = next(g for g in s.gates if g.key == "friction_survival")
        assert gate.verdict in (PASS, WARN, FAIL)
        rows = s.metrics["friction_rows"]
        assert [r["multiplier"] for r in rows] == [1.5, 2.0, 3.0]
        assert s.metrics["survives_multiplier"] in (0.0, 1.5, 2.0, 3.0)
        # Costs are monotone: higher friction can never IMPROVE the return.
        rets = [r["total_return"] for r in rows]
        assert rets[0] >= rets[-1] - 1e-9


class TestDataStressSuite:
    def test_retention_gate(self, full_report):
        _, report = full_report
        s = _suite(report, "data")
        if s.verdict == SKIP:
            pytest.skip("baseline sharpe non-positive on this fixture")
        gate = next(g for g in s.gates if g.key == "sharpe_retention")
        assert gate.verdict in (PASS, WARN, FAIL)
        assert set(s.metrics["per_kind"]) <= {"noise", "drop", "outage"}
        assert len(s.details["ratios"]) == 6      # 3 noise + 2 drop + 1 outage


class TestTearsheet:
    def test_real_distributions_rendered(self, full_report):
        cfg, report = full_report
        html = build_tearsheet_html(report)
        assert html.startswith("<!DOCTYPE html>")
        assert html.count("<svg") >= 3            # cpcv + perm/null + curves
        assert "Parameter response" in html
        assert "Overfit evidence" in html
        assert "<script" not in html              # no JS, self-contained

    def test_workspace_includes_tearsheet(self, full_report):
        cfg, report = full_report
        out = write_workspace(report, cfg.paths.runs_dir)
        assert "tearsheet" in out["artifacts"]["human"]
        from pathlib import Path

        ts = Path(out["root"]) / out["artifacts"]["human"]["tearsheet"]
        assert ts.exists()
        assert ts.read_text(encoding="utf-8").count("<svg") >= 3


class TestBudgetsScaleEvidenceOnly:
    def test_level_changes_counts_not_gates(self, tmp_path):
        cfg = _cfg(tmp_path)
        quick = cfg.validation.budget("quick")
        deep = cfg.validation.budget("deep")
        assert quick.permutations < deep.permutations
        assert quick.param_samples < deep.param_samples
        # Statistical thresholds are level-independent (config, not budget).
        assert not hasattr(quick, "perm_alpha_pass")
