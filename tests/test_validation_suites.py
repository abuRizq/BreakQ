"""Suites wave 1 + verdict engine + runner integration + CLI envelope tests."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from breakq.application.validation.report.envelope import (
    SCHEMA as ENVELOPE_SCHEMA,
    build_envelope,
    build_error_envelope,
)
from breakq.application.validation.report.model import ValidationReport
from breakq.application.validation.report.workspace import write_workspace
from breakq.application.validation.runner import run_validation
from breakq.application.validation.suites.base import (
    FAIL,
    Gate,
    PASS,
    SKIP,
    WARN,
    SuiteReport,
    banded_gate,
    fold_gates,
)
from breakq.application.validation.suites.fitness import (
    composite_score,
    evaluate_kill_switches,
    evaluate_penalties,
    fitness_inputs,
    score_categories,
)
from breakq.application.validation.verdict import (
    APPROVED,
    CERTIFIED,
    EXIT_CODES,
    INCONCLUSIVE,
    PROVISIONAL,
    REJECTED,
    VETOED,
    fold,
)
from breakq.infrastructure.data import SyntheticProvider
from breakq.shared.config import EngineConfig


# ── gate helpers ─────────────────────────────────────────────────────────────

class TestGates:
    def test_banded_gate_bands(self):
        assert banded_gate("x", 0.96, pass_at=0.95, warn_at=0.90).verdict == PASS
        assert banded_gate("x", 0.92, pass_at=0.95, warn_at=0.90).verdict == WARN
        assert banded_gate("x", 0.80, pass_at=0.95, warn_at=0.90).verdict == FAIL
        assert banded_gate("x", 0.04, op="<=", pass_at=0.05).verdict == PASS
        assert banded_gate("x", 0.20, op="<=", pass_at=0.05, warn_at=0.10).verdict == FAIL

    def test_nan_fails(self):
        g = banded_gate("x", float("nan"), pass_at=0.5)
        assert g.verdict == FAIL
        assert "not computable" in g.message

    def test_fold_gates_worst_wins(self):
        mk = lambda v: Gate("k", v, 1.0, 1.0, ">=", "")
        assert fold_gates([mk(PASS), mk(WARN)]) == WARN
        assert fold_gates([mk(PASS), mk(FAIL), mk(WARN)]) == FAIL
        assert fold_gates([mk(PASS)]) == PASS
        assert fold_gates([]) == SKIP


# ── verdict engine ───────────────────────────────────────────────────────────

def _suite(name, verdict, score, *, kills=(), inconclusive=False):
    return SuiteReport(suite=name, verdict=verdict, score=score,
                       kill_switches=list(kills), inconclusive=inconclusive)


def _vcfg():
    return EngineConfig().validation.verdict


class TestVerdictFold:
    def test_all_pass_high_score_certified(self):
        reports = [_suite("significance", PASS, 90), _suite("temporal", PASS, 85),
                   _suite("fitness", PASS, 80), _suite("asset", PASS, 88)]
        final = fold(reports, _vcfg())
        assert final.verdict == CERTIFIED
        assert final.exit_code == 0

    def test_all_pass_low_score_bands_down(self):
        reports = [_suite("significance", PASS, 70), _suite("temporal", PASS, 66),
                   _suite("fitness", PASS, 60)]
        final = fold(reports, _vcfg())
        assert final.verdict == APPROVED
        reports = [_suite("significance", PASS, 55), _suite("temporal", PASS, 52),
                   _suite("fitness", PASS, 50)]
        assert fold(reports, _vcfg()).verdict == PROVISIONAL

    def test_critical_warn_caps_below_certified(self):
        reports = [_suite("significance", WARN, 95), _suite("temporal", PASS, 95),
                   _suite("fitness", PASS, 95)]
        final = fold(reports, _vcfg())
        assert final.verdict == APPROVED           # capped at 79 -> not CERTIFIED
        assert final.score <= 79.0
        assert final.caps_applied

    def test_non_critical_warn_does_not_cap(self):
        reports = [_suite("significance", PASS, 95), _suite("temporal", PASS, 95),
                   _suite("asset", WARN, 60)]
        final = fold(reports, _vcfg())
        assert final.verdict == CERTIFIED

    def test_any_fail_rejects(self):
        reports = [_suite("significance", PASS, 95), _suite("temporal", FAIL, 20)]
        final = fold(reports, _vcfg())
        assert final.verdict == REJECTED
        assert final.score <= 49.0
        assert final.exit_code == 1

    def test_kill_switch_vetoes_everything(self):
        reports = [_suite("significance", PASS, 95),
                   _suite("fitness", FAIL, 0, kills=["max_drawdown"])]
        final = fold(reports, _vcfg())
        assert final.verdict == VETOED
        assert final.score == 0.0
        assert final.kill_switches == ["max_drawdown"]

    def test_critical_inconclusive_wins_over_pass_but_not_fail(self):
        reports = [_suite("significance", PASS, 90),
                   _suite("temporal", SKIP, 0, inconclusive=True)]
        assert fold(reports, _vcfg()).verdict == INCONCLUSIVE
        reports = [_suite("significance", FAIL, 30),
                   _suite("temporal", SKIP, 0, inconclusive=True)]
        assert fold(reports, _vcfg()).verdict == REJECTED

    def test_skipped_suites_renormalize_weights(self):
        reports = [_suite("significance", PASS, 90), _suite("temporal", PASS, 90),
                   _suite("asset", SKIP, 0)]
        final = fold(reports, _vcfg())
        assert final.score == pytest.approx(90.0)

    def test_exit_code_table(self):
        assert EXIT_CODES[CERTIFIED] == 0
        assert EXIT_CODES[APPROVED] == 0
        assert EXIT_CODES[PROVISIONAL] == 2
        assert EXIT_CODES[REJECTED] == 1
        assert EXIT_CODES[VETOED] == 1
        assert EXIT_CODES[INCONCLUSIVE] == 3


# ── fitness suite units ──────────────────────────────────────────────────────

def _inputs(**over):
    base = {
        "cagr": 0.30, "profit_factor": 1.8, "max_drawdown": 0.15,
        "dd_duration_frac": 0.2, "win_rate": 0.45, "avg_r": 0.3,
        "trades_per_year": 80.0, "n_trades": 400,
        "concentration_hhi": 0.2, "top_asset_share": 0.3,
        "top_asset": "AAA", "n_assets": 5, "total_return": 1.0,
    }
    base.update(over)
    return base


class TestFitnessCore:
    def test_balanced_inputs_score_reasonably(self):
        fcfg = EngineConfig().validation.fitness
        cats = score_categories(_inputs(), fcfg.normalization, fcfg.weights)
        assert set(cats) == {"growth", "capital_protection", "operational_health"}
        score = composite_score(cats, fcfg.weights)
        assert 40.0 < score < 90.0

    def test_kill_switches(self):
        ks = EngineConfig().validation.fitness.kill_switch
        assert evaluate_kill_switches(_inputs(), ks) == []
        tripped = evaluate_kill_switches(_inputs(max_drawdown=0.55), ks)
        assert [name for name, _ in tripped] == ["max_drawdown"]
        tripped = evaluate_kill_switches(_inputs(profit_factor=0.9), ks)
        assert [name for name, _ in tripped] == ["profit_factor"]
        tripped = evaluate_kill_switches(
            _inputs(top_asset_share=0.9, n_assets=5), ks)
        assert [name for name, _ in tripped] == ["profit_concentration"]
        # concentration needs a universe
        assert evaluate_kill_switches(
            _inputs(top_asset_share=0.9, n_assets=2), ks) == []

    def test_goodhart_penalty_amplified_and_rejected(self):
        pcfg = EngineConfig().validation.fitness.penalty
        base = _inputs()
        worse = _inputs(cagr=0.60, max_drawdown=0.35, win_rate=0.30,
                        avg_r=0.1, dd_duration_frac=0.45)
        res = evaluate_penalties(base, worse, pcfg)
        assert res["headline_up"] is True
        assert any(i["amplified"] for i in res["items"])
        assert res["rejected"] is True

    def test_balanced_improvement_no_penalty(self):
        pcfg = EngineConfig().validation.fitness.penalty
        better = _inputs(cagr=0.40, max_drawdown=0.12, win_rate=0.5)
        res = evaluate_penalties(_inputs(), better, pcfg)
        assert res["total"] == 0.0
        assert res["rejected"] is False

    def test_degradation_without_headline_gain_not_amplified(self):
        pcfg = EngineConfig().validation.fitness.penalty
        worse = _inputs(cagr=0.20, max_drawdown=0.35)
        res = evaluate_penalties(_inputs(), worse, pcfg)
        assert all(not i["amplified"] for i in res["items"])


# ── runner integration (synthetic universe) ──────────────────────────────────

def _integration_cfg(tmp_path, **tweaks) -> EngineConfig:
    cfg = EngineConfig()
    cfg.strategies = {"breakout": {"enabled": True}}
    cfg.risk.min_score = 25.0
    cfg.paths.runs_dir = str(tmp_path / "runs")
    v = cfg.validation
    v.execution.n_jobs = 1
    # Windows sized for a ~19-month synthetic universe.
    v.temporal.train_months = 6.0
    v.temporal.test_months = 2.0
    v.temporal.step_months = 2.0
    v.temporal.min_oos_trades = 1
    v.temporal.min_usable_folds = 3
    for key, val in tweaks.items():
        setattr(v, key, val)
    return cfg


def _universe(bars=3500, seed=11):
    prov = SyntheticProvider(seed=seed)
    return {s: prov.fetch_ohlcv(s, "4h", limit=bars)
            for s in ("ALPHA", "BETA", "GAMMA", "DELTA")}


@pytest.fixture(scope="module")
def integration_report(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("val")
    cfg = _integration_cfg(tmp)
    report = run_validation(cfg, _universe(), "4h", calendar="crypto",
                            level="quick",
                            suites=["significance", "fitness", "temporal", "asset"])
    return cfg, report


class TestRunnerIntegration:
    def test_report_structure(self, integration_report):
        _, report = integration_report
        assert report.final_verdict in (CERTIFIED, APPROVED, PROVISIONAL,
                                        REJECTED, VETOED, INCONCLUSIVE)
        names = [s.suite for s in report.suites]
        assert names == ["significance", "fitness", "temporal", "asset"]
        for s in report.suites:
            assert s.verdict in (PASS, WARN, FAIL, SKIP)
            assert 0.0 <= s.score <= 100.0
            for g in s.gates:
                assert g.verdict in (PASS, WARN, FAIL, SKIP)
        assert report.budget["backtests_run"] > 1
        assert report.baseline["n_trades"] > 0

    def test_json_serializable_and_tiers(self, integration_report):
        _, report = integration_report
        summary = json.dumps(report.summary(), default=str)
        full = json.dumps(report.to_dict(), default=str)
        assert len(full) >= len(summary)
        parsed = json.loads(summary)
        assert parsed["schema"] == "validation/1"
        assert "suites" in parsed and "failures" in parsed
        # agent tier has no bulky details
        assert "details" not in next(iter(parsed["suites"].values()))

    def test_envelope_shape(self, integration_report):
        _, report = integration_report
        env = build_envelope("validate", report, workspace="x",
                             artifacts={"machine": {}})
        assert env["schema"] == ENVELOPE_SCHEMA == "breakq.agent/2"
        for key in ("verdict", "score", "passed", "exit_code", "level",
                    "suites", "failures", "warnings", "suggestions",
                    "kill_switches", "n_trials", "budget"):
            assert key in env
        err = build_error_envelope("validate", "boom")
        assert err["verdict"] == "ERROR" and err["exit_code"] == 4

    def test_workspace_files(self, integration_report):
        cfg, report = integration_report
        out = write_workspace(report, cfg.paths.runs_dir)
        from pathlib import Path

        root = Path(out["root"])
        assert (root / "machine" / "validation.json").exists()
        assert (root / "agent" / "validation_summary.json").exists()
        assert (root / "human" / "validation_report.md").exists()
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["mode"] == "validation"
        assert manifest["final_verdict"] == report.final_verdict
        assert (Path(cfg.paths.runs_dir) / "index.jsonl").exists()

    def test_determinism_same_seed(self, integration_report, tmp_path):
        cfg1, report1 = integration_report
        cfg2 = _integration_cfg(tmp_path)
        report2 = run_validation(cfg2, _universe(), "4h", calendar="crypto",
                                 level="quick",
                                 suites=["significance", "fitness", "temporal",
                                         "asset"])

        def strip(d):
            d = dict(d)
            d.pop("created", None)
            d.pop("elapsed_s", None)
            d.pop("budget", None)
            return json.loads(json.dumps(d, default=str))

        assert strip(report1.summary()) == strip(report2.summary())


class TestCLIEnvelope:
    def test_validate_json_subprocess(self, tmp_path):
        result = subprocess.run(
            [sys.executable, "-m", "breakq", "validate", "--json",
             "--provider", "synthetic", "--symbols", "ALPHA,BETA,GAMMA",
             "--bars", "1500", "--timeframe", "4h", "--level", "quick",
             "--suites", "significance,fitness,asset",
             "--set", "risk.min_score=25",
             "--set", f"paths.runs_dir={(tmp_path / 'runs').as_posix()}",
             "--set", "validation.execution.n_jobs=1"],
            capture_output=True, text=True, encoding="utf-8", timeout=300,
        )
        env = json.loads(result.stdout)
        assert env["schema"] == "breakq.agent/2"
        assert env["command"] == "validate"
        assert env["exit_code"] == result.returncode
        assert env["verdict"] in ("CERTIFIED", "APPROVED", "PROVISIONAL",
                                  "REJECTED", "VETOED", "INCONCLUSIVE")
        assert set(env["suites"]) == {"significance", "fitness", "asset"}
