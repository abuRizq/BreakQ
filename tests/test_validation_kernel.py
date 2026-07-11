"""Kernel property tests: enrich-once equivalence, memoization, determinism
under parallelism, transform invariants, window geometry, the random-entry
null, and pickle-safety of everything that crosses a process boundary.
"""
from __future__ import annotations

import pickle

import numpy as np
import pandas as pd
import pytest

from breakq.application.backtest import Backtester
from breakq.application.validation.kernel.nulls import RandomEntryNull, entry_counts_from_trades
from breakq.application.validation.kernel.service import ExecutionService
from breakq.application.validation.kernel.tasks import (
    CAPTURE_FULL,
    CAPTURE_SUMMARY,
    EvalRecord,
    TaskSpec,
    TradeLite,
    TransformSpec,
)
from breakq.application.validation.kernel.transforms import apply_transform
from breakq.application.validation.kernel.windows import (
    equal_time_blocks,
    walk_forward_folds,
    was_adapted,
)
from breakq.application.validation.kernel.worker import _scale_frictions, build_strategies
from breakq.domain.signals import enrich
from breakq.infrastructure.data import SyntheticProvider
from breakq.shared.config import EngineConfig

SYMBOLS = ("ALPHA", "BETA")


def _universe(bars: int = 1200, symbols=SYMBOLS, seed: int = 11):
    prov = SyntheticProvider(seed=seed)
    return {s: prov.fetch_ohlcv(s, "4h", limit=bars) for s in symbols}


def _cfg(tmp_path=None, n_jobs: int = 1) -> EngineConfig:
    cfg = EngineConfig()
    cfg.strategies = {"breakout": {"enabled": True}}
    cfg.risk.min_score = 30.0
    cfg.validation.execution.n_jobs = n_jobs
    if tmp_path is not None:
        cfg.paths.runs_dir = str(tmp_path / "runs")
    return cfg


def _frame_hash(df: pd.DataFrame) -> int:
    return int(pd.util.hash_pandas_object(df, index=True).sum())


# ── assume_enriched equivalence ──────────────────────────────────────────────

class TestAssumeEnriched:
    def test_pre_enriched_run_equals_legacy(self):
        data = _universe()
        cfg = _cfg()
        legacy = Backtester(build_strategies(cfg.strategies), cfg,
                            calendar="crypto").run(dict(data), "4h")
        pre = {s: enrich(df) for s, df in data.items()}
        fresh = Backtester(build_strategies(cfg.strategies), cfg,
                           calendar="crypto").run(pre, "4h", assume_enriched=True)
        assert len(legacy.trades) == len(fresh.trades)
        pd.testing.assert_series_equal(legacy.equity, fresh.equity)

    def test_service_baseline_equals_direct_run(self, tmp_path):
        data = _universe()
        cfg = _cfg(tmp_path)
        direct = Backtester(build_strategies(cfg.strategies), cfg,
                            calendar="crypto").run(dict(data), "4h")
        svc = ExecutionService(cfg, data, "4h")
        rec = svc.baseline()
        assert rec.ok
        assert rec.n_trades == len(direct.trades)
        pd.testing.assert_series_equal(rec.equity, direct.equity)


# ── memoization & capture upgrade ────────────────────────────────────────────

class TestMemoization:
    def test_identical_tasks_execute_once(self, tmp_path):
        svc = ExecutionService(_cfg(tmp_path), _universe(), "4h")
        t = svc.baseline_task()
        r1 = svc.run([t])[0]
        r2 = svc.run([t])[0]
        assert svc.counters["backtests_run"] == 1
        assert svc.counters["cache_hits"] >= 1
        assert r1 is r2

    def test_summary_then_full_upgrades(self, tmp_path):
        svc = ExecutionService(_cfg(tmp_path), _universe(), "4h")
        summary = svc.baseline_task(capture=CAPTURE_SUMMARY)
        full = svc.baseline_task(capture=CAPTURE_FULL)
        r1 = svc.run([summary])[0]
        assert r1.trades is None
        r2 = svc.run([full])[0]
        assert r2.trades is not None
        assert svc.counters["backtests_run"] == 2

    def test_cache_frames_never_mutated(self, tmp_path):
        data = _universe()
        svc = ExecutionService(_cfg(tmp_path), data, "4h")
        before = {s: _frame_hash(df) for s, df in svc.enriched.items()}
        raw_before = {s: _frame_hash(df) for s, df in svc.raw.items()}
        mid = str(svc.t_min + (svc.t_max - svc.t_min) / 2)
        svc.run([svc.baseline_task(),
                 TaskSpec(task_id="w1", window=(mid, str(svc.t_max)))])
        assert {s: _frame_hash(df) for s, df in svc.enriched.items()} == before
        assert {s: _frame_hash(df) for s, df in svc.raw.items()} == raw_before


# ── windowing ────────────────────────────────────────────────────────────────

class TestWindowedEvaluation:
    def test_returns_trimmed_to_window(self, tmp_path):
        svc = ExecutionService(_cfg(tmp_path), _universe(), "4h")
        start = svc.t_min + (svc.t_max - svc.t_min) * 0.5
        end = svc.t_min + (svc.t_max - svc.t_min) * 0.8
        rec = svc.run([TaskSpec(task_id="w", window=(str(start), str(end)))])[0]
        assert rec.ok
        series = rec.returns_series()
        assert not series.empty
        assert series.index[0] >= start
        assert series.index[-1] <= end

    def test_empty_window_fails_gracefully(self, tmp_path):
        svc = ExecutionService(_cfg(tmp_path), _universe(), "4h")
        beyond = str(svc.t_max + pd.Timedelta(days=30))
        far = str(svc.t_max + pd.Timedelta(days=60))
        rec = svc.run([TaskSpec(task_id="empty", window=(beyond, far))])[0]
        assert not rec.ok
        assert "no symbols" in rec.error


# ── determinism under parallelism ────────────────────────────────────────────

class TestParallelDeterminism:
    def test_parallel_equals_serial(self, tmp_path):
        data = _universe(bars=900)
        mk = lambda n: ExecutionService(_cfg(tmp_path, n_jobs=n), data, "4h")
        svc_serial = mk(1)
        span = svc_serial.t_max - svc_serial.t_min
        windows = [
            (str(svc_serial.t_min + span * a), str(svc_serial.t_min + span * b))
            for a, b in ((0.0, 0.5), (0.4, 0.9), (0.5, 1.0))
        ]
        tasks = [TaskSpec(task_id=f"w{i}", window=w) for i, w in enumerate(windows)]
        serial = svc_serial.run(tasks)

        svc_par = mk(2)
        assert svc_par.n_jobs == 2
        parallel = svc_par.run(tasks)
        svc_par.cleanup()

        for a, b in zip(serial, parallel):
            assert a.ok == b.ok
            assert a.n_trades == b.n_trades
            assert set(a.metrics) == set(b.metrics)
            assert a.metrics == pytest.approx(b.metrics, nan_ok=True)
            np.testing.assert_array_equal(a.returns, b.returns)


# ── transforms ───────────────────────────────────────────────────────────────

def _ohlc_invariants_ok(df: pd.DataFrame) -> bool:
    o, h, low, c = (df[k].to_numpy() for k in ("open", "high", "low", "close"))
    return bool(np.all(h >= np.maximum(o, c) - 1e-9)
                and np.all(low <= np.minimum(o, c) + 1e-9)
                and np.all(low > 0))


class TestTransforms:
    def test_permute_bars_invariants_and_return_multiset(self):
        data = _universe(bars=400)
        spec = TransformSpec.make("permute_bars", seed=5)
        out = apply_transform(data, spec)
        for sym in data:
            assert _ohlc_invariants_ok(out[sym])
            orig = np.log(data[sym]["close"]).diff().dropna().to_numpy()
            perm = np.log(out[sym]["close"]).diff().dropna().to_numpy()
            np.testing.assert_allclose(np.sort(orig), np.sort(perm), rtol=1e-9)

    def test_permute_bars_deterministic_and_seed_sensitive(self):
        data = _universe(bars=300)
        a = apply_transform(data, TransformSpec.make("permute_bars", seed=5))
        b = apply_transform(data, TransformSpec.make("permute_bars", seed=5))
        c = apply_transform(data, TransformSpec.make("permute_bars", seed=6))
        pd.testing.assert_frame_equal(a["ALPHA"], b["ALPHA"])
        assert not a["ALPHA"]["close"].equals(c["ALPHA"]["close"])

    def test_permute_bars_shared_cross_sectional_order(self):
        base = _universe(bars=300, symbols=("ALPHA",))["ALPHA"]
        double = base.copy()
        for col in ("open", "high", "low", "close"):
            double[col] = base[col] * 2.0
        data = {"AAA": base, "BBB": double}
        out = apply_transform(data, TransformSpec.make("permute_bars", seed=9))
        ratio = out["BBB"]["close"] / out["AAA"]["close"]
        np.testing.assert_allclose(ratio.to_numpy(), 2.0, rtol=1e-9)

    def test_noise_invariants(self):
        data = _universe(bars=300)
        out = apply_transform(data, TransformSpec.make("noise", seed=3, noise_frac=0.25))
        for sym in data:
            assert _ohlc_invariants_ok(out[sym])
            assert not out[sym]["close"].equals(data[sym]["close"])

    def test_drop_bars_and_outage(self):
        data = _universe(bars=400)
        dropped = apply_transform(data, TransformSpec.make("drop_bars", seed=1, drop_frac=0.01))
        for sym in data:
            assert len(dropped[sym]) == 400 - 4
        outage = apply_transform(data, TransformSpec.make("symbol_outage", seed=2, outage_frac=0.2))
        shorter = [s for s in data if len(outage[s]) < 400]
        assert len(shorter) == 1
        assert len(outage[shorter[0]]) == 400 - 80


# ── window geometry ──────────────────────────────────────────────────────────

class TestWindows:
    def test_walk_forward_purge_gap(self):
        t0 = pd.Timestamp("2020-01-01", tz="UTC")
        t1 = pd.Timestamp("2024-01-01", tz="UTC")
        purge = pd.Timedelta(days=7)
        folds = walk_forward_folds(t0, t1, train_months=24, test_months=6,
                                   step_months=6, purge=purge)
        assert folds
        for f in folds:
            assert f.test_start - f.train_end == purge
            assert f.train_start >= t0
            assert f.test_end <= t1
            assert f.test_end > f.test_start

    def test_short_history_adapts(self):
        t0 = pd.Timestamp("2023-01-01", tz="UTC")
        t1 = pd.Timestamp("2024-01-01", tz="UTC")   # 12 months < 24+6
        folds = walk_forward_folds(t0, t1, train_months=24, test_months=6,
                                   step_months=6)
        assert folds                                 # still produces evidence
        assert was_adapted(24, 6, t0, t1)

    def test_equal_time_blocks_embargo(self):
        t0 = pd.Timestamp("2020-01-01", tz="UTC")
        t1 = pd.Timestamp("2021-01-01", tz="UTC")
        blocks = equal_time_blocks(t0, t1, 4, embargo_frac=0.02)
        assert len(blocks) == 4
        assert blocks[0].start == t0
        assert blocks[-1].end == t1
        for prev, nxt in zip(blocks, blocks[1:]):
            assert nxt.start > prev.end              # interior guard bands


# ── random-entry null ────────────────────────────────────────────────────────

class TestRandomEntryNull:
    def _frame(self, n=300):
        idx = pd.date_range("2024-01-01", periods=n, freq="4h", tz="UTC")
        rng = np.random.default_rng(3)
        close = pd.Series(100 + np.cumsum(rng.normal(0, 1, n)), index=idx)
        df = pd.DataFrame({"open": close, "high": close * 1.01,
                           "low": close * 0.99, "close": close,
                           "volume": 1000.0}, index=idx)
        df.attrs["symbol"] = "AAA"
        return df

    def test_counts_and_determinism(self):
        counts = {("AAA", "long"): 5, ("AAA", "short"): 3}
        null = RandomEntryNull(counts, seed=7, warmup_bars=50)
        fdf = self._frame()
        long_mask, short_mask, _ = null.compute(fdf)
        assert int(long_mask.sum()) == 5
        assert int(short_mask.sum()) == 3
        assert not long_mask.iloc[:50].any()
        again, _, _ = RandomEntryNull(counts, seed=7, warmup_bars=50).compute(fdf)
        pd.testing.assert_series_equal(long_mask, again)
        other, _, _ = RandomEntryNull(counts, seed=8, warmup_bars=50).compute(fdf)
        assert not long_mask.equals(other)

    def test_neutral_components(self):
        null = RandomEntryNull({}, seed=1)
        comps = null.components(self._frame(), 100, "long")
        assert set(comps) == {"trend", "velocity", "volume", "quality", "structure"}
        assert all(v == 0.5 for v in comps.values())

    def test_entry_counts_from_trades(self):
        trades = [TradeLite("AAA", "s", "long", 1.0, 0.5, "t", "t", "tp"),
                  TradeLite("AAA", "s", "long", -1.0, -0.5, "t", "t", "stop"),
                  TradeLite("BBB", "s", "short", 2.0, 1.0, "t", "t", "tp")]
        counts = entry_counts_from_trades(trades)
        assert counts == {("AAA", "long"): 2, ("BBB", "short"): 1}


# ── pickle-safety & misc ─────────────────────────────────────────────────────

class TestPickleSafety:
    def test_engine_config_round_trip(self):
        cfg = _cfg()
        cfg.validation.significance.dsr_pass = 0.61
        clone = pickle.loads(pickle.dumps(cfg))
        assert clone.validation.significance.dsr_pass == 0.61
        assert clone.strategies == cfg.strategies

    def test_taskspec_round_trip_and_stable_key(self):
        t = TaskSpec(task_id="x", overrides=(("risk.min_score", "40"),),
                     transform=TransformSpec.make("noise", seed=3, noise_frac=0.1))
        clone = pickle.loads(pickle.dumps(t))
        assert clone.cache_key() == t.cache_key()
        # capture level does not change identity
        assert TaskSpec(task_id="y", overrides=t.overrides,
                        transform=t.transform,
                        capture=CAPTURE_FULL).cache_key() == t.cache_key()


class TestFrictionScaling:
    def test_scales_every_cost_knob(self):
        cfg = _cfg()
        cfg.execution.slippage_bps = 5.0
        cfg.execution.commission_bps = 10.0
        cfg.execution.futures.swap_annual_pct = -30.0
        _scale_frictions(cfg, 2.0)
        assert cfg.execution.slippage_bps == 10.0
        assert cfg.execution.commission_bps == 20.0
        assert cfg.execution.tca.taker_spread_bps == 10.0
        assert cfg.execution.futures.swap_annual_pct == -60.0
