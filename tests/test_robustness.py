"""Tests for the unified Robustness Framework.

The *fold* + *gate-mapping* logic is tested against lightweight fake protocol
reports so the verdicts are deterministic and the suite stays fast.  A single
end-to-end test then drives the **real** facade over one protocol on synthetic
data to prove integration (the framework wires to a live protocol, folds, and
writes a discoverable run-workspace).
"""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from breakq.shared.config import EngineConfig
from breakq.application.robustness import (
    CERTIFIED,
    CONDITIONAL,
    FINAL_VERDICTS,
    FRAGILE,
    INCONCLUSIVE,
    NON_VIABLE,
    ROBUST,
    GateResult,
    RobustnessFramework,
)
from breakq.application.robustness.framework import (
    _gate_from_mofp,
    _gate_from_qsim,
    _gate_from_wfocv,
)
from breakq.application.robustness.result import FAIL, PASS, SKIP, WARN

# Native protocol verdict constants (the real strings the mappers key on).
from breakq.application.qsim.matrix import (
    CONDITIONAL as Q_COND,
    FRAGILE as Q_FRAG,
    IMMUNE,
    INCONCLUSIVE as Q_INC,
)
from breakq.application.mofp.engine import (
    ACCEPTABLE,
    HEALTHY,
    NON_VIABLE as M_NV,
    REJECTED,
    WEAK as M_WEAK,
)
from breakq.application.wfocv.result import (
    DEPLOYABLE,
    INSTITUTIONAL,
    OVERFIT,
    ROBUST as W_ROBUST,
    WEAK as W_WEAK,
    INCONCLUSIVE as W_INC,
)


# ───────────────────────────── fakes ───────────────────────────────
class FakeQSIM:
    def __init__(self, overall, score=0.9):
        self.overall = overall
        self.score = score
        self.baseline = {"n_trades": 12}
        self.engines = [object(), object(), object(), object()]

    def summary(self):
        return {"overall": self.overall}

    def to_dict(self):
        return {"overall": self.overall, "engines": []}


class FakeMOFP:
    def __init__(self, status, score=85.0, grade="A", non_viable=False):
        self.status = status
        self.score = score
        self.grade = grade
        self.non_viable = non_viable

    def summary(self):
        return {"status": self.status}

    def to_dict(self):
        return {"status": self.status, "categories": {}}


class FakeWFOCV:
    def __init__(self, final_verdict, robustness_index=90.0):
        self.final_verdict = final_verdict
        self.robustness_index = robustness_index

    def summary(self):
        return {"final_verdict": self.final_verdict}

    def to_dict(self):
        return {"final_verdict": self.final_verdict, "engines": []}


def _framework(cfg=None, data=None):
    cfg = cfg or EngineConfig()
    data = data or {"AAA": _mk_df(40), "BBB": _mk_df(40, seed=1)}
    return RobustnessFramework(cfg, data, timeframe="1h", calendar="crypto")


def _gate(key, gate, score):
    return GateResult(key=key, protocol=key.upper(), native_verdict="X",
                      gate=gate, score=score, headline="h")


def _mk_df(n, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    close = 100.0 + np.linspace(0.0, 1.0, n) + rng.normal(0.0, 0.1, n)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) + 0.1
    low = np.minimum(open_, close) - 0.1
    volume = 1000.0 * (1.0 + rng.normal(0.0, 0.05, n)).clip(0.5)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=idx,
    )


# ─────────────────────── gate-mapping logic ────────────────────────
@pytest.mark.parametrize("overall,gate", [
    (IMMUNE, PASS), (Q_COND, WARN), (Q_FRAG, FAIL), (Q_INC, SKIP),
])
def test_gate_from_qsim(overall, gate):
    g = _gate_from_qsim(FakeQSIM(overall, score=0.8))
    assert g.key == "qsim"
    assert g.gate == gate
    assert g.score == pytest.approx(80.0)  # 0.8 -> 0-100


@pytest.mark.parametrize("status,gate", [
    (HEALTHY, PASS), (ACCEPTABLE, PASS), (M_WEAK, WARN),
    (REJECTED, FAIL), (M_NV, FAIL),
])
def test_gate_from_mofp(status, gate):
    g = _gate_from_mofp(FakeMOFP(status, score=72.0))
    assert g.key == "mofp"
    assert g.gate == gate
    assert g.score == pytest.approx(72.0)


@pytest.mark.parametrize("verdict,gate", [
    (INSTITUTIONAL, PASS), (W_ROBUST, PASS), (DEPLOYABLE, PASS),
    (W_WEAK, WARN), (OVERFIT, FAIL), (W_INC, SKIP),
])
def test_gate_from_wfocv(verdict, gate):
    g = _gate_from_wfocv(FakeWFOCV(verdict, robustness_index=66.0))
    assert g.key == "wfocv"
    assert g.gate == gate
    assert g.score == pytest.approx(66.0)


# ───────────────────────────── fold ────────────────────────────────
def test_fold_all_pass_certified_when_index_high():
    fw = _framework()
    gates = [_gate("qsim", PASS, 90), _gate("mofp", PASS, 90), _gate("wfocv", PASS, 90)]
    rep = fw._fold(gates, None, None, None, 0.0)
    assert rep.final_verdict == CERTIFIED
    assert rep.robustness_index == pytest.approx(90.0, abs=0.1)
    assert rep.deployable and rep.certified


def test_fold_all_pass_robust_when_index_below_floor():
    fw = _framework()
    gates = [_gate("qsim", PASS, 60), _gate("mofp", PASS, 60), _gate("wfocv", PASS, 60)]
    rep = fw._fold(gates, None, None, None, 0.0)
    assert rep.final_verdict == ROBUST
    assert rep.deployable and not rep.certified


def test_fold_warn_is_conditional():
    fw = _framework()
    gates = [_gate("qsim", PASS, 90), _gate("mofp", WARN, 55), _gate("wfocv", PASS, 90)]
    rep = fw._fold(gates, None, None, None, 0.0)
    assert rep.final_verdict == CONDITIONAL
    assert rep.deployable  # CONDITIONAL still clears the (caveated) deploy bar


def test_fold_fail_is_fragile():
    fw = _framework()
    gates = [_gate("qsim", PASS, 90), _gate("mofp", WARN, 55), _gate("wfocv", FAIL, 20)]
    rep = fw._fold(gates, None, None, None, 0.0)
    assert rep.final_verdict == FRAGILE
    assert not rep.deployable and rep.fragile


def test_fold_non_viable_hard_floor_overrides_everything():
    fw = _framework()
    # even with two PASS gates, a tripped MOFP kill-switch forces NON_VIABLE.
    gates = [_gate("qsim", PASS, 95), _gate("mofp", FAIL, 0), _gate("wfocv", PASS, 95)]
    rep = fw._fold(gates, None, FakeMOFP(M_NV, score=0.0, non_viable=True), None, 0.0)
    assert rep.final_verdict == NON_VIABLE
    assert not rep.deployable and rep.non_viable


def test_fold_all_skip_is_inconclusive():
    fw = _framework()
    gates = [_gate("qsim", SKIP, 0), _gate("wfocv", SKIP, 0)]
    rep = fw._fold(gates, None, None, None, 0.0)
    assert rep.final_verdict == INCONCLUSIVE
    assert not rep.deployable


def test_composite_index_weighting_excludes_skip():
    fw = _framework()
    # qsim weight .34 * 100, mofp weight .33 * 0, wfocv SKIP excluded.
    gates = [_gate("qsim", PASS, 100), _gate("mofp", WARN, 0), _gate("wfocv", SKIP, 99)]
    idx = fw._composite_index(gates)
    assert idx == pytest.approx((0.34 * 100 + 0.33 * 0) / (0.34 + 0.33), abs=0.05)


# ──────────────────────── selection + config ───────────────────────
def test_select_honors_subset_and_enabled():
    cfg = EngineConfig()
    cfg.wfocv.enabled = False
    fw = _framework(cfg=cfg)
    # asked for all three, but wfocv is disabled -> dropped.
    assert fw._select(("qsim", "mofp", "wfocv")) == {"qsim", "mofp"}
    # explicit subset further restricts.
    assert fw._select(("mofp",)) == {"mofp"}


def test_weights_default_when_no_config():
    fw = _framework()
    w = fw._weights()
    assert set(w) == {"qsim", "mofp", "wfocv"}
    assert all(v > 0 for v in w.values())


# ─────────────────────── report serialization ──────────────────────
def test_report_summary_and_to_dict_shape():
    fw = _framework()
    gates = [_gate("qsim", PASS, 90), _gate("mofp", PASS, 80)]
    rep = fw._fold(gates, FakeQSIM(IMMUNE), FakeMOFP(HEALTHY), None, 1.5)
    s = rep.summary()
    assert s["schema"] == "robustness/1"
    assert s["final_verdict"] in FINAL_VERDICTS
    assert isinstance(s["gates"], list) and len(s["gates"]) == 2
    assert s["protocols"]["wfocv"] is None        # not run
    assert s["protocols"]["qsim"] == {"overall": IMMUNE}
    # full machine tier embeds granular per-protocol payloads
    d = rep.to_dict()
    assert d["protocols"]["qsim"] == {"overall": IMMUNE, "engines": []}
    # round-trips through JSON (default=str safety)
    json.dumps(d, default=str)


# ─────────────────────────── integration ───────────────────────────
def test_end_to_end_real_pipeline_mofp(tmp_path):
    """Drive the real facade over the MOFP protocol on synthetic data and write
    a discoverable run-workspace."""
    from breakq.application.robustness import write_workspace

    cfg = EngineConfig()
    cfg.strategies = {"breakout": {"enabled": True, "vol_z_min": 1.5}}
    cfg.paths.runs_dir = str(tmp_path / "runs")
    data = {"AAA": _mk_df(320), "BBB": _mk_df(320, seed=2), "CCC": _mk_df(320, seed=3)}

    fw = RobustnessFramework(cfg, data, timeframe="1h", calendar="crypto")
    rep = fw.run(protocols=["mofp"])

    assert rep.final_verdict in FINAL_VERDICTS
    assert rep.mofp is not None                    # the protocol actually ran
    assert [g.key for g in rep.gates] == ["mofp"]
    assert rep.context["protocols_run"] == ["mofp"]

    out = write_workspace(rep, cfg.paths.runs_dir)
    root = out["root"]
    import os
    assert os.path.exists(os.path.join(root, "machine", "robustness.json"))
    assert os.path.exists(os.path.join(root, "agent", "robustness_summary.json"))
    assert os.path.exists(os.path.join(root, "human", "robustness_report.md"))
    assert os.path.exists(os.path.join(root, "manifest.json"))
