"""Grid-mode tests: axis parsing, the search statistics, candidate ranking."""
from __future__ import annotations

import json

import pytest

from breakq.application.validation.gridsearch import (
    parse_grid_axes,
    run_grid_validation,
)
from breakq.application.validation.report.envelope import build_envelope
from breakq.infrastructure.data import SyntheticProvider
from breakq.shared.config import EngineConfig


class TestParseGridAxes:
    def test_cartesian_product(self):
        cands = parse_grid_axes(["a.b=1,2,3", "c.d=x,y"])
        assert len(cands) == 6
        assert cands[0] == {"a.b": "1", "c.d": "x"}
        assert {"a.b": "3", "c.d": "y"} in cands

    def test_single_axis(self):
        assert parse_grid_axes(["k=5"]) == [{"k": "5"}]

    def test_bad_axis_raises(self):
        with pytest.raises(ValueError):
            parse_grid_axes(["novalue"])
        with pytest.raises(ValueError):
            parse_grid_axes(["k="])


def _universe(bars=2200, seed=11):
    prov = SyntheticProvider(seed=seed)
    return {s: prov.fetch_ohlcv(s, "4h", limit=bars)
            for s in ("ALPHA", "BETA", "GAMMA")}


def _cfg(tmp_path) -> EngineConfig:
    cfg = EngineConfig()
    cfg.strategies = {"breakout": {"enabled": True}}
    cfg.risk.min_score = 25.0
    cfg.paths.runs_dir = str(tmp_path / "runs")
    cfg.validation.execution.n_jobs = 1
    b = cfg.validation.quick
    b.cscv_splits = 6
    b.bootstrap = 200
    return cfg


@pytest.fixture(scope="module")
def grid_report(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("grid")
    cfg = _cfg(tmp)
    candidates = parse_grid_axes(["strategies.breakout.lookback=15,20,25",
                                  "strategies.breakout.vol_z_min=1.0,1.5"])
    report = run_grid_validation(cfg, _universe(), "4h", candidates,
                                 calendar="crypto", level="quick")
    return cfg, report


class TestGridRun:
    def test_structure_and_vocabulary(self, grid_report):
        _, report = grid_report
        assert report.mode == "grid"
        assert report.final_verdict in ("CERTIFIED", "APPROVED", "PROVISIONAL",
                                        "REJECTED", "INCONCLUSIVE")
        assert len(report.suites) == 1
        search = report.suites[0]
        assert search.suite == "search"
        keys = {g.key for g in search.gates}
        assert {"pbo", "rc_pvalue", "spa_pvalue", "fdr_survivors"} <= keys

    def test_search_statistics(self, grid_report):
        _, report = grid_report
        s = report.search
        assert 0.0 <= s["pbo"] <= 1.0
        assert 0.0 < s["rc_pvalue"] <= 1.0
        assert 0.0 < s["spa_pvalue"] <= 1.0
        assert s["n_candidates"] == 6
        assert s["n_usable"] >= 2
        assert s["matrix_bars"] > 100
        assert 0 <= s["fdr_survivors"] <= s["n_usable"]

    def test_candidates_ranked_by_ci_lower_bound(self, grid_report):
        _, report = grid_report
        cands = report.candidates
        assert len(cands) == 6
        assert [c["rank"] for c in cands] == list(range(1, 7))
        bounds = [c["oos_sharpe_ci"][0] for c in cands]
        assert bounds == sorted(bounds, reverse=True)
        for c in cands:
            assert set(c["params"]) == {"strategies.breakout.lookback",
                                        "strategies.breakout.vol_z_min"}
            assert c["oos_sharpe_ci"][0] <= c["oos_sharpe_ci"][1]
            assert isinstance(c["fdr_significant"], bool)
            assert c["stepm_significant"] is None      # deep-level only

    def test_n_trials_carries_grid_size(self, grid_report):
        _, report = grid_report
        assert report.n_trials["grid"] == 6
        assert report.n_trials["effective"] >= 6

    def test_envelope_grid_fields(self, grid_report):
        _, report = grid_report
        env = build_envelope("validate", report)
        assert env["mode"] == "grid"
        assert env["best"] == env["candidates"][0]
        assert env["search"]["n_candidates"] == 6
        json.dumps(env, default=str)      # fully serializable

    def test_too_few_candidates_raises(self, grid_report, tmp_path):
        cfg = _cfg(tmp_path)
        with pytest.raises(ValueError):
            run_grid_validation(cfg, _universe(bars=800), "4h",
                                [{"strategies.breakout.lookback": "20"}],
                                calendar="crypto", level="quick")
