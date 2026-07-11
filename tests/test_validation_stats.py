"""Reference tests for the validation-stack statistics library.

Every stochastic test is seeded; cross-checks go against scipy/statsmodels or
closed-form identities rather than magic snapshot numbers wherever possible.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest
from scipy import stats as sps

from breakq.application.validation.stats.bootstrap import (
    circular_block_indices,
    percentile_ci,
    politis_white_block_length,
    stationary_bootstrap_indices,
    stationary_bootstrap_stat,
)
from breakq.application.validation.stats.inference import (
    hac_mean_test,
    mean_ci_stationary,
    paired_fold_test,
)
from breakq.application.validation.stats.multiple_testing import (
    benjamini_hochberg,
    hansen_spa,
    romano_wolf_stepm,
    whites_reality_check,
)
from breakq.application.validation.stats.pbo import cscv_pbo
from breakq.application.validation.stats.permutation import (
    max_drawdown_from_pnls,
    permutation_pvalue,
    trade_sequence_nulls,
)
from breakq.application.validation.stats.regimes import label_regimes, regime_stats
from breakq.application.validation.stats.sharpe import (
    deflated_sharpe,
    expected_max_sharpe,
    hac_variance_ratio,
    min_track_record_length,
    per_bar_sharpe,
    probabilistic_sharpe,
    sharpe_inference,
    sharpe_moments,
    sharpe_se,
)


def _ar1(n: int, phi: float, rng: np.random.Generator, mu: float = 0.0) -> np.ndarray:
    eps = rng.normal(size=n)
    x = np.empty(n)
    x[0] = eps[0]
    for t in range(1, n):
        x[t] = phi * x[t - 1] + eps[t]
    return x + mu


# ── sharpe.py ────────────────────────────────────────────────────────────────

class TestSharpeMoments:
    def test_matches_scipy_basis(self):
        rng = np.random.default_rng(7)
        x = rng.normal(0.001, 0.01, size=500)
        m = sharpe_moments(x)
        assert m.sharpe == pytest.approx(np.mean(x) / np.std(x, ddof=1))
        assert m.skew == pytest.approx(sps.skew(x, bias=False))
        assert m.kurtosis == pytest.approx(sps.kurtosis(x, fisher=False, bias=False))
        assert m.n == 500

    def test_degenerate_inputs_are_nan(self):
        assert math.isnan(per_bar_sharpe([1.0, 1.0, 1.0, 1.0]))   # zero variance
        assert math.isnan(per_bar_sharpe([0.01, 0.02]))            # too short
        assert math.isnan(per_bar_sharpe([]))


class TestPSR:
    def test_gaussian_closed_form(self):
        """For skew=0 / kurt=3 the PSR reduces to Phi(SR * sqrt(n-1))."""
        rng = np.random.default_rng(3)
        x = rng.normal(0.02, 1.0, size=4000)
        m = sharpe_moments(x)
        psr = probabilistic_sharpe(x)
        var_num = 1.0 - m.skew * m.sharpe + (m.kurtosis - 1.0) / 4.0 * m.sharpe ** 2
        expected = sps.norm.cdf(m.sharpe * math.sqrt(m.n - 1) / math.sqrt(var_num))
        assert psr == pytest.approx(expected, abs=1e-12)

    def test_monotonic_in_history_length(self):
        rng = np.random.default_rng(5)
        x = rng.normal(0.05, 1.0, size=4000)
        assert probabilistic_sharpe(x[:400]) < probabilistic_sharpe(x)

    def test_hac_reduces_significance_for_autocorrelated_returns(self):
        rng = np.random.default_rng(11)
        x = _ar1(3000, 0.5, rng, mu=0.05)
        assert probabilistic_sharpe(x, hac=True) < probabilistic_sharpe(x, hac=False)


class TestHACVarianceRatio:
    def test_iid_close_to_one(self):
        rng = np.random.default_rng(1)
        vr = hac_variance_ratio(rng.normal(size=5000))
        assert 0.7 < vr < 1.3

    def test_ar1_inflates(self):
        rng = np.random.default_rng(2)
        vr = hac_variance_ratio(_ar1(5000, 0.6, rng))
        assert vr > 1.5   # theory: (1+phi)/(1-phi) = 4; Bartlett truncation shrinks it

    def test_se_hac_ordering(self):
        rng = np.random.default_rng(4)
        inf = sharpe_inference(_ar1(3000, 0.5, rng, mu=0.03))
        assert inf.se_hac > inf.se > 0


class TestExpectedMaxSharpe:
    def test_against_monte_carlo(self):
        sr_std, n_trials = 0.1, 50
        rng = np.random.default_rng(9)
        mc = rng.normal(0.0, sr_std, size=(20000, n_trials)).max(axis=1).mean()
        analytic = expected_max_sharpe(sr_std, n_trials)
        assert analytic == pytest.approx(mc, rel=0.03)

    def test_single_trial_is_zero(self):
        assert expected_max_sharpe(0.1, 1) == 0.0
        assert expected_max_sharpe(0.1, 0) == 0.0


class TestDSR:
    def test_deflates_below_psr_and_monotone_in_trials(self):
        rng = np.random.default_rng(13)
        x = rng.normal(0.03, 1.0, size=2000)
        r1 = deflated_sharpe(x, 1)
        r20 = deflated_sharpe(x, 20)
        r200 = deflated_sharpe(x, 200)
        assert r1.dsr == pytest.approx(r1.psr)          # no haircut for one trial
        assert r200.dsr < r20.dsr < r1.dsr
        assert r20.sr_benchmark > 0.0


class TestMinTRL:
    def test_self_consistency_with_psr(self):
        """At n = minTRL the PSR z-statistic equals z_alpha by construction."""
        rng = np.random.default_rng(17)
        x = rng.normal(0.05, 1.0, size=1500)
        alpha = 0.05
        m = sharpe_moments(x)
        trl = min_track_record_length(x, alpha=alpha)
        var_num = 1.0 - m.skew * m.sharpe + (m.kurtosis - 1.0) / 4.0 * m.sharpe ** 2
        z = m.sharpe * math.sqrt(trl - 1) / math.sqrt(var_num)
        assert z == pytest.approx(sps.norm.ppf(1 - alpha), rel=1e-9)

    def test_infinite_when_no_edge(self):
        rng = np.random.default_rng(19)
        x = rng.normal(-0.05, 1.0, size=1000)
        assert min_track_record_length(x) == float("inf")


# ── bootstrap.py ─────────────────────────────────────────────────────────────

class TestBlockLength:
    def test_ar1_longer_than_iid(self):
        rng = np.random.default_rng(23)
        iid = politis_white_block_length(rng.normal(size=2000)).stationary
        ar = politis_white_block_length(_ar1(2000, 0.9, np.random.default_rng(23))).stationary
        assert ar > iid
        assert iid < 12

    def test_short_series_fallback(self):
        b = politis_white_block_length(np.arange(10.0))
        assert b.stationary >= 1.0


class TestBootstrapIndices:
    def test_stationary_shape_range_determinism(self):
        i1 = stationary_bootstrap_indices(500, 20.0, np.random.default_rng(7))
        i2 = stationary_bootstrap_indices(500, 20.0, np.random.default_rng(7))
        assert i1.shape == (500,)
        assert i1.min() >= 0 and i1.max() < 500
        np.testing.assert_array_equal(i1, i2)

    def test_stationary_mean_block_length(self):
        rng = np.random.default_rng(29)
        target = 25.0
        breaks = []
        for _ in range(40):
            idx = stationary_bootstrap_indices(2000, target, rng)
            cont = (idx[1:] == (idx[:-1] + 1) % 2000)
            breaks.append(1 + int(np.sum(~cont)))
        observed_mean_block = 2000 * 40 / sum(breaks)
        assert observed_mean_block == pytest.approx(target, rel=0.2)

    def test_circular_shape_range(self):
        idx = circular_block_indices(500, 50, np.random.default_rng(1))
        assert idx.shape == (500,)
        assert idx.min() >= 0 and idx.max() < 500

    def test_mean_ci_contains_truth(self):
        rng = np.random.default_rng(31)
        x = rng.normal(0.5, 1.0, size=800)
        ci = mean_ci_stationary(x, 500, np.random.default_rng(31))
        assert ci.lo < 0.5 < ci.hi

    def test_stat_distribution_and_ci(self):
        rng = np.random.default_rng(37)
        x = rng.normal(0.0, 1.0, size=400)
        dist = stationary_bootstrap_stat(x, lambda r: float(np.mean(r)), 300,
                                         np.random.default_rng(37))
        assert dist.shape == (300,)
        ci = percentile_ci(dist)
        assert ci.lo < ci.hi


# ── permutation.py ───────────────────────────────────────────────────────────

class TestPermutation:
    def test_pvalue_exact_counting(self):
        nulls = list(range(1, 10))  # 1..9
        assert permutation_pvalue(5.0, nulls, alternative="greater") == pytest.approx(6 / 10)
        assert permutation_pvalue(5.0, nulls, alternative="less") == pytest.approx(6 / 10)
        assert math.isnan(permutation_pvalue(1.0, []))

    def test_max_drawdown(self):
        assert max_drawdown_from_pnls(np.array([1.0, -2.0, 1.0])) == pytest.approx(2.0)
        assert max_drawdown_from_pnls(np.array([-1.0, -1.0])) == pytest.approx(2.0)

    def test_trade_sequence_nulls_flags_pathological_ordering(self):
        rng = np.random.default_rng(41)
        wins = np.full(30, 1.0)
        losses = np.full(30, -0.9)
        worst_order = np.concatenate([losses, wins])   # all losses first
        res = trade_sequence_nulls(worst_order, 400, np.random.default_rng(41))
        assert res.p_dd < 0.10   # ordering luck alone rarely this bad
        shuffled = rng.permutation(worst_order)
        res2 = trade_sequence_nulls(shuffled, 400, np.random.default_rng(41))
        assert res2.p_dd > res.p_dd


# ── inference.py ─────────────────────────────────────────────────────────────

class TestPairedFoldTest:
    def test_matches_scipy(self):
        is_v = [1.2, 0.8, 1.5, 0.9, 1.1, 1.3]
        oos_v = [0.4, 0.2, 0.9, -0.1, 0.5, 0.6]
        res = paired_fold_test(is_v, oos_v)
        delta = np.array(oos_v) - np.array(is_v)
        assert res.wilcoxon_p == pytest.approx(
            sps.wilcoxon(delta, alternative="less").pvalue)
        assert res.ttest_p == pytest.approx(
            sps.ttest_rel(oos_v, is_v, alternative="less").pvalue)
        assert res.median_delta < 0

    def test_identical_folds_not_significant(self):
        res = paired_fold_test([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])
        assert res.wilcoxon_p == pytest.approx(1.0)


class TestHACMeanTest:
    def test_detects_positive_mean_iid(self):
        rng = np.random.default_rng(43)
        res = hac_mean_test(rng.normal(0.5, 1.0, size=400))
        assert res.p_value < 0.001
        assert res.mean > 0

    def test_autocorrelation_widens_p(self):
        rng = np.random.default_rng(47)
        x = _ar1(800, 0.6, rng, mu=0.25)   # solidly positive mean
        hac = hac_mean_test(x)
        iid_t = hac_mean_test(x, max_lags=0)
        assert hac.lrv > iid_t.lrv          # NW long-run variance inflates
        assert hac.p_value > iid_t.p_value  # so significance is harder to claim


# ── multiple_testing.py ──────────────────────────────────────────────────────

def _candidate_matrix(rng, planted: int = 0, m: int = 10, t: int = 500,
                      edge: float = 0.15) -> np.ndarray:
    perf = rng.normal(0.0, 1.0, size=(m, t))
    for k in range(planted):
        perf[k] += edge
    return perf


class TestRealityCheckAndSPA:
    def test_detects_planted_superior_candidate(self):
        perf = _candidate_matrix(np.random.default_rng(53), planted=1)
        rc = whites_reality_check(perf, 300, np.random.default_rng(53))
        spa = hansen_spa(perf, 300, np.random.default_rng(53))
        assert rc.p_value < 0.05
        assert spa.p_value < 0.05
        assert rc.best_index == 0

    def test_null_matrix_not_significant(self):
        perf = _candidate_matrix(np.random.default_rng(59), planted=0)
        rc = whites_reality_check(perf, 300, np.random.default_rng(59))
        spa = hansen_spa(perf, 300, np.random.default_rng(59))
        assert rc.p_value > 0.10
        assert spa.p_value > 0.10


class TestStepM:
    def test_identifies_all_planted_candidates(self):
        perf = _candidate_matrix(np.random.default_rng(61), planted=2, edge=0.35)
        res = romano_wolf_stepm(perf, 300, np.random.default_rng(61), alpha=0.05)
        # FWER control is probabilistic: both planted candidates must be found;
        # at most one null may slip through on any given seed.
        assert {0, 1} <= set(res.rejected)
        assert len(res.rejected) <= 3

    def test_null_matrix_rejects_nothing(self):
        perf = _candidate_matrix(np.random.default_rng(101), planted=0)
        res = romano_wolf_stepm(perf, 300, np.random.default_rng(101), alpha=0.05)
        assert res.rejected == ()


class TestBenjaminiHochberg:
    def test_known_rejection_set(self):
        res = benjamini_hochberg([0.001, 0.02, 0.04, 0.2], alpha=0.05)
        assert set(res.rejected) == {0, 1}
        assert len(res.adjusted_p) == 4


# ── pbo.py ───────────────────────────────────────────────────────────────────

class TestCSCVPBO:
    def test_pure_noise_pbo_calibrated_near_half(self):
        # A single noise matrix has huge PBO variance (CSCV combinations share
        # blocks), so calibration is asserted on the MEAN over several matrices.
        vals = []
        for seed in range(12):
            perf = np.random.default_rng(seed).normal(0.0, 1.0, size=(20, 800))
            res = cscv_pbo(perf, n_splits=8)
            vals.append(res.pbo)
        assert res.n_combinations == math.comb(8, 4)
        assert 0.30 < float(np.mean(vals)) < 0.65

    def test_true_edge_pbo_near_zero(self):
        rng = np.random.default_rng(71)
        perf = rng.normal(0.0, 1.0, size=(20, 800))
        perf[0] += 0.3   # one genuinely superior config
        res = cscv_pbo(perf, n_splits=8)
        assert res.pbo < 0.15
        assert res.prob_oos_loss < 0.2

    def test_combination_sampling_cap(self):
        rng = np.random.default_rng(73)
        perf = rng.normal(0.0, 1.0, size=(5, 1600))
        res = cscv_pbo(perf, n_splits=16, max_combinations=100,
                       rng=np.random.default_rng(73))
        assert res.n_combinations == 100

    def test_degenerate_inputs(self):
        res = cscv_pbo(np.random.default_rng(1).normal(size=(1, 100)), n_splits=8)
        assert math.isnan(res.pbo)


# ── regimes.py ───────────────────────────────────────────────────────────────

class TestRegimes:
    def _frames(self):
        idx = pd.date_range("2024-01-01", periods=200, freq="4h", tz="UTC")
        rng = np.random.default_rng(79)
        frames = {}
        for sym in ("AAA", "BBB"):
            close = pd.Series(100 + np.cumsum(rng.normal(0, 1, size=200)), index=idx)
            frames[sym] = pd.DataFrame({
                "close": close,
                "ema_trend": close.rolling(20, min_periods=1).mean(),
                "natr": pd.Series(np.abs(rng.normal(0.02, 0.01, size=200)), index=idx),
            })
        return frames

    def test_labels_and_stats(self):
        frames = self._frames()
        labels = label_regimes(frames)
        assert set(labels.columns) == {"vol_regime", "trend_regime", "label"}
        assert len(labels) == 200
        rng = np.random.default_rng(83)
        rets = pd.Series(rng.normal(0.0, 0.01, size=200), index=labels.index)
        stats = regime_stats(rets, labels)
        assert stats
        assert sum(s.share for s in stats) == pytest.approx(1.0)
        assert all(s.n_bars > 0 for s in stats)

    def test_empty_universe(self):
        assert label_regimes({}).empty
