"""Tests for the run-workspace artifact architecture (breakq/artifacts).

Covers the three-tier layout, manifest + discovery index, the compact agent
summary, the dependency-free human dashboard, end-to-end finalize from a real
backtest, and the (previously buggy) Max-Drawdown report icons.
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

from breakq.application.artifacts import (
    RunWorkspace,
    build_agent_summary,
    build_dashboard_html,
    finalize_backtest,
)
from breakq.application.backtest import Backtester
from breakq.application.backtest.analyzer import BacktestAnalyzer
from breakq.shared.config import EngineConfig
from breakq.infrastructure.data import SyntheticProvider
from breakq.infrastructure.ledger import LedgerWriter
from breakq.domain.signals import DonchianBreakout


# ─────────────────────────────────────────────────────────────────
# RunWorkspace
# ─────────────────────────────────────────────────────────────────

class TestRunWorkspace:
    def test_creates_tier_dirs(self, tmp_path):
        ws = RunWorkspace(tmp_path / "runs", run_id="20260101T000000Z")
        for tier in RunWorkspace.TIERS:
            assert (ws.root / tier).is_dir()

    def test_unique_root_on_collision(self, tmp_path):
        a = RunWorkspace(tmp_path / "runs", run_id="20260101T000000Z")
        b = RunWorkspace(tmp_path / "runs", run_id="20260101T000000Z")
        assert a.root != b.root
        assert b.run_id.startswith("20260101T000000Z-")

    def test_tier_path_helpers(self, tmp_path):
        ws = RunWorkspace(tmp_path / "runs", run_id="r1")
        assert ws.machine("trades.csv") == ws.root / "machine" / "trades.csv"
        assert ws.agent("summary.json") == ws.root / "agent" / "summary.json"
        assert ws.human("report.md") == ws.root / "human" / "report.md"

    def test_unknown_tier_raises(self, tmp_path):
        ws = RunWorkspace(tmp_path / "runs", run_id="r1")
        with pytest.raises(ValueError):
            ws.path("ml", "x.csv")

    def test_relpath_is_posix_relative(self, tmp_path):
        ws = RunWorkspace(tmp_path / "runs", run_id="r1")
        assert ws.relpath(ws.machine("trades.csv")) == "machine/trades.csv"

    def test_manifest_and_index(self, tmp_path):
        ws = RunWorkspace(tmp_path / "runs", run_id="r1")
        ws.write_manifest({"run_id": "r1", "hello": "world"})
        m = json.loads(ws.manifest_path.read_text())
        assert m["schema_version"] >= 1
        assert m["hello"] == "world"

        ws.register({"trades": 7})
        index = (tmp_path / "runs" / "index.jsonl").read_text().strip().splitlines()
        assert len(index) == 1
        row = json.loads(index[0])
        assert row["run_id"] == "r1" and row["trades"] == 7
        latest = json.loads((tmp_path / "runs" / "latest.json").read_text())
        assert latest["run_id"] == "r1"

    def test_find_and_latest_run(self, tmp_path):
        runs = tmp_path / "runs"
        a = RunWorkspace(runs, run_id="20260101T000000Z")
        a.write_manifest({"run_id": a.run_id})
        b = RunWorkspace(runs, run_id="20260102T000000Z")
        b.write_manifest({"run_id": b.run_id})
        found = RunWorkspace.find_runs(runs)
        assert len(found) == 2
        assert RunWorkspace.latest_run(runs) in found


# ─────────────────────────────────────────────────────────────────
# End-to-end finalize from a real backtest
# ─────────────────────────────────────────────────────────────────

SYMBOLS = ["ALPHA", "BETA"]


def _run_backtest(tmp_path):
    provider = SyntheticProvider(seed=11)
    data = {s: provider.fetch_ohlcv(s, "1h", limit=2200) for s in SYMBOLS}
    cfg = EngineConfig()
    cfg.risk.min_score = 40.0
    strategies = [DonchianBreakout()]
    ws = RunWorkspace(tmp_path / "runs", mode="backtest")
    ledger = LedgerWriter(str(ws.machine("ledger.jsonl")), buffer_size=50)
    bt = Backtester(strategies, cfg, calendar="crypto", ledger=ledger)
    result = bt.run(data, "1h")
    ledger.close()
    manifest = finalize_backtest(
        ws, result, cfg, symbols=list(data), timeframe="1h",
        strategies=[s.name for s in strategies],
        ledger_path=ws.machine("ledger.jsonl"), include_monte_carlo=False,
    )
    return ws, result, manifest


class TestFinalize:
    def test_all_three_tiers_written(self, tmp_path):
        ws, result, manifest = _run_backtest(tmp_path)
        assert ws.machine("equity.csv").exists()
        assert ws.machine("trades.csv").exists()
        assert ws.machine("ledger.jsonl").exists()
        assert ws.agent("summary.json").exists()
        assert ws.human("report.md").exists()
        assert ws.human("dashboard.html").exists()
        assert ws.manifest_path.exists()

    def test_manifest_has_provenance(self, tmp_path):
        ws, result, manifest = _run_backtest(tmp_path)
        assert manifest["universe"]["symbols"] == SYMBOLS
        assert manifest["universe"]["timeframe"] == "1h"
        assert "risk" in manifest["config"]          # full config snapshot
        assert manifest["artifacts"]["machine"]["ledger"] == "machine/ledger.jsonl"
        assert manifest["trades"] == len(result.trades)

    def test_per_run_ledger_isolated(self, tmp_path):
        """The per-run ledger must contain only this run's signal rows."""
        ws, result, manifest = _run_backtest(tmp_path)
        rows = [json.loads(l) for l in
                ws.machine("ledger.jsonl").read_text(encoding="utf-8").splitlines()]
        closed = [r for r in rows if r.get("meta", {}).get("row_type") == "update"
                  and r.get("lifecycle", {}).get("state") == "CLOSED"]
        assert len(closed) == len(result.trades)

    def test_index_registered(self, tmp_path):
        ws, result, manifest = _run_backtest(tmp_path)
        index = (tmp_path / "runs" / "index.jsonl").read_text().strip()
        assert ws.run_id in index

    def test_report_title_uses_run_id(self, tmp_path):
        ws, result, manifest = _run_backtest(tmp_path)
        report = ws.human("report.md").read_text(encoding="utf-8")
        assert ws.run_id in report.splitlines()[0]
        assert "`trades`" not in report.splitlines()[0]

    def test_from_run_reads_workspace(self, tmp_path):
        ws, result, manifest = _run_backtest(tmp_path)
        a = BacktestAnalyzer.from_run(ws.root)
        assert a.run_id == ws.run_id
        assert len(a.trades) == len(result.trades)


# ─────────────────────────────────────────────────────────────────
# Agent summary + human dashboard
# ─────────────────────────────────────────────────────────────────

class TestAgentSummary:
    def test_shape_and_compactness(self, tmp_path):
        ws, result, manifest = _run_backtest(tmp_path)
        a = BacktestAnalyzer.from_run(ws.root)
        s = build_agent_summary(a, run_id=ws.run_id, include_monte_carlo=False)
        for key in ("run_id", "headline", "verdict", "by_strategy",
                    "recommendations", "period"):
            assert key in s
        for key in ("sharpe", "max_drawdown", "profit_factor", "trades"):
            assert key in s["headline"]
        # Compact enough to drop into a context window.
        assert len(json.dumps(s)) < 16_000

    def test_summary_has_no_per_trade_rows(self, tmp_path):
        ws, result, manifest = _run_backtest(tmp_path)
        a = BacktestAnalyzer.from_run(ws.root)
        s = build_agent_summary(a, run_id=ws.run_id, include_monte_carlo=False)
        # aggregations only — never a row count equal to the raw trade count
        assert len(s["by_strategy"]) <= 3


class TestDashboard:
    def test_self_contained_html(self, tmp_path):
        ws, result, manifest = _run_backtest(tmp_path)
        a = BacktestAnalyzer.from_run(ws.root)
        html = build_dashboard_html(a, run_id=ws.run_id)
        assert html.startswith("<!DOCTYPE html>")
        assert "<svg" in html and "<polyline" in html      # inline chart, no deps
        assert "http://" not in html and "https://" not in html  # no external assets
        assert ws.run_id in html


# ─────────────────────────────────────────────────────────────────
# Max-Drawdown report icon (regression for the two fixed bugs)
# ─────────────────────────────────────────────────────────────────

def _write_csvs(tmp_path, equity_values):
    eq_idx = pd.date_range("2025-01-01", periods=len(equity_values), freq="4h", tz="UTC")
    pd.Series(equity_values, index=eq_idx, name="equity").to_csv(tmp_path / "equity.csv")
    n = 6
    t_idx = pd.date_range("2025-01-01", periods=n, freq="4h", tz="UTC")
    trades = pd.DataFrame({
        "symbol": ["ALPHA"] * n, "strategy": ["breakout"] * n,
        "direction": ["long"] * n, "reason": ["stop"] * n,
        "pnl": [10, -5, 8, -3, 6, -2], "r_multiple": [1, -1, 1, -1, 1, -1],
        "fees": [1] * n, "bars_held": [5] * n,
        "entry_ts": t_idx, "exit_ts": t_idx,
    })
    trades.to_csv(tmp_path / "trades.csv", index=False)
    return tmp_path / "trades.csv", tmp_path / "equity.csv"


class TestMaxDrawdownIcon:
    def test_deep_drawdown_is_red(self, tmp_path):
        # 100k -> 70k -> 90k  =>  max DD = -30%  (deeper than -20%)
        t, e = _write_csvs(tmp_path, [100_000, 70_000, 90_000])
        report = BacktestAnalyzer(t, e).generate_report(include_monte_carlo=False)
        line = next(l for l in report.splitlines() if "Max Drawdown" in l)
        assert "🔴" in line and "🟢" not in line

    def test_shallow_drawdown_is_green(self, tmp_path):
        # 100k -> 95k -> 110k  =>  max DD = -5%  (shallower than -20%)
        t, e = _write_csvs(tmp_path, [100_000, 95_000, 110_000])
        report = BacktestAnalyzer(t, e).generate_report(include_monte_carlo=False)
        line = next(l for l in report.splitlines() if "Max Drawdown" in l)
        assert "🟢" in line and "🔴" not in line
