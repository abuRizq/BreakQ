"""Comprehensive backtest result analyzer.

Loads trades CSV + equity CSV (+ optional ledger JSONL) produced by
``breakq backtest`` and generates a rich Markdown analysis report.

Usage as a library::

    from breakq.backtest.analyzer import BacktestAnalyzer
    a = BacktestAnalyzer("output/backtest_trades_XXX.csv",
                         "output/backtest_equity_XXX.csv")
    print(a.generate_report())

Or via the CLI wrapper ``scripts/backtest_analyzer.py``.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from .metrics import (
    compute_metrics,
    drawdown_details,
    exposure_ratio,
    max_drawdown,
    rolling_sharpe,
)


# ─────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────

def _pf(pnls: np.ndarray) -> float:
    """Profit factor from a PnL array."""
    wins = pnls[pnls > 0].sum()
    losses = -pnls[pnls <= 0].sum()
    return float(wins / losses) if losses > 0 else float("inf")


def _wr(pnls: np.ndarray) -> float:
    if len(pnls) == 0:
        return 0.0
    return float((pnls > 0).sum() / len(pnls))


def _fmt_pct(v: float) -> str:
    return f"{v * 100:+.2f}%" if math.isfinite(v) else "N/A"


def _fmt_f(v: float, decimals: int = 2) -> str:
    return f"{v:,.{decimals}f}" if math.isfinite(v) else "N/A"


def _icon(v: float, good_positive: bool = True) -> str:
    if not math.isfinite(v):
        return "⚪"
    positive = v > 0 if good_positive else v < 0
    return "🟢" if positive else "🔴"


def _ts_str(ts) -> str:
    if ts is None:
        return "—"
    if hasattr(ts, "strftime"):
        return ts.strftime("%Y-%m-%d")
    return str(ts)[:10]


# ─────────────────────────────────────────────────────────────────
# BacktestAnalyzer
# ─────────────────────────────────────────────────────────────────

class BacktestAnalyzer:
    """Comprehensive analyzer for BreakQ backtest output files."""

    BARS_PER_YEAR_4H = 2190.0  # 365.25 * 6

    # A max drawdown shallower than this is treated as "healthy" by the report
    # icon; deeper than this is flagged red.  (Every drawdown is <= 0, so the
    # icon must reflect *severity*, not merely its sign.)
    DD_HEALTHY = -0.20

    def __init__(
        self,
        trades_path: str | Path,
        equity_path: str | Path,
        ledger_path: str | Path | None = None,
        bars_per_year: float = BARS_PER_YEAR_4H,
        run_id: str | None = None,
    ):
        self.trades_path = Path(trades_path)
        self.equity_path = Path(equity_path)
        self.ledger_path = Path(ledger_path) if ledger_path else None
        self.bars_per_year = bars_per_year
        self.run_id = run_id

        # Load data
        self.trades = pd.read_csv(self.trades_path)
        self.trades["entry_ts"] = pd.to_datetime(self.trades["entry_ts"])
        self.trades["exit_ts"] = pd.to_datetime(self.trades["exit_ts"])

        eq_raw = pd.read_csv(self.equity_path, index_col=0, parse_dates=True)
        self.equity = eq_raw.iloc[:, 0] if eq_raw.shape[1] >= 1 else eq_raw
        self.equity.name = "equity"

        # Precompute common arrays
        self._pnls = self.trades["pnl"].to_numpy(dtype=float)
        self._rs = self.trades["r_multiple"].to_numpy(dtype=float)

        # Ledger (lazy)
        self._ledger_rows: list[dict] | None = None

    @classmethod
    def from_run(cls, run_dir: str | Path,
                 bars_per_year: float = BARS_PER_YEAR_4H) -> "BacktestAnalyzer":
        """Build an analyzer from a run workspace (``runs/<run_id>/``).

        Reads the machine tier: ``machine/trades.csv``, ``machine/equity.csv``
        and ``machine/ledger.jsonl`` (the latter optional).
        """
        run = Path(run_dir)
        machine = run / "machine"
        ledger = machine / "ledger.jsonl"
        return cls(
            machine / "trades.csv",
            machine / "equity.csv",
            ledger if ledger.exists() else None,
            bars_per_year=bars_per_year,
            run_id=run.name,
        )

    # ── Ledger loading ─────────────────────────────────────────

    def _load_ledger(self) -> list[dict]:
        if self._ledger_rows is not None:
            return self._ledger_rows
        if self.ledger_path is None or not self.ledger_path.exists():
            self._ledger_rows = []
            return self._ledger_rows
        rows = []
        with open(self.ledger_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
        self._ledger_rows = rows
        return rows

    # ── Equity analysis ────────────────────────────────────────

    def equity_summary(self) -> dict:
        """Core equity metrics."""
        eq = self.equity
        n = len(eq)
        first, last = float(eq.iloc[0]), float(eq.iloc[-1])
        total_return = last / first - 1.0 if first > 0 else float("nan")

        if first > 0 and last > 0 and n > 1:
            cagr = (last / first) ** (self.bars_per_year / n) - 1.0
        else:
            cagr = -1.0 if last <= 0 else float("nan")

        rets = eq.pct_change().fillna(0.0)
        std = float(rets.std(ddof=0))
        sharpe = float(rets.mean()) / std * math.sqrt(self.bars_per_year) if std > 0 else 0.0
        downside = rets[rets < 0]
        dstd = float(downside.std(ddof=0)) if len(downside) else 0.0
        sortino = float(rets.mean()) / dstd * math.sqrt(self.bars_per_year) if dstd > 0 else 0.0
        mdd = max_drawdown(eq)
        calmar = cagr / abs(mdd) if mdd < 0 and math.isfinite(cagr) else 0.0
        vol_ann = std * math.sqrt(self.bars_per_year)

        return {
            "initial_equity": first,
            "final_equity": last,
            "total_return": total_return,
            "cagr": cagr,
            "sharpe": sharpe,
            "sortino": sortino,
            "max_drawdown": mdd,
            "calmar": calmar,
            "volatility_ann": vol_ann,
            "bars": n,
            "trades": len(self.trades),
            "win_rate": _wr(self._pnls),
            "profit_factor": _pf(self._pnls),
            "avg_r": float(self._rs.mean()) if len(self._rs) else 0.0,
            "best_r": float(self._rs.max()) if len(self._rs) else 0.0,
            "worst_r": float(self._rs.min()) if len(self._rs) else 0.0,
            "total_fees": float(self.trades["fees"].sum()) if "fees" in self.trades else 0.0,
            "avg_bars_held": float(self.trades["bars_held"].mean()) if "bars_held" in self.trades else float("nan"),
            "exposure": exposure_ratio(self.equity),
        }

    def get_drawdown_details(self, top_n: int = 5) -> list[dict]:
        return drawdown_details(self.equity, top_n)

    def get_rolling_sharpe(self, window_bars: int = 540) -> pd.Series:
        """Default window ~90 days on 4h bars."""
        return rolling_sharpe(self.equity, window_bars, self.bars_per_year)

    def underwater_series(self) -> pd.Series:
        """Drawdown series: equity / cummax - 1."""
        return self.equity / self.equity.cummax() - 1.0

    # ── Trade analysis ─────────────────────────────────────────

    def _group_stats(self, group_col: str | list[str]) -> pd.DataFrame:
        """Aggregate trades by the given column(s)."""
        df = self.trades
        g = df.groupby(group_col)
        stats = g.agg(
            trades=("pnl", "count"),
            wins=("pnl", lambda x: (x > 0).sum()),
            net_pnl=("pnl", "sum"),
            avg_r=("r_multiple", "mean"),
            best_r=("r_multiple", "max"),
            worst_r=("r_multiple", "min"),
            avg_bars=("bars_held", "mean"),
        ).reset_index()
        stats["win_rate"] = stats["wins"] / stats["trades"]
        stats["pf"] = stats.apply(
            lambda r: _pf(df.loc[g.groups[r[group_col] if isinstance(group_col, str) else tuple(r[c] for c in group_col)], "pnl"].values),
            axis=1,
        )
        return stats

    def by_strategy(self) -> pd.DataFrame:
        return self._group_stats("strategy")

    def by_symbol(self) -> pd.DataFrame:
        return self._group_stats("symbol")

    def by_direction(self) -> pd.DataFrame:
        return self._group_stats("direction")

    def by_exit_reason(self) -> pd.DataFrame:
        return self._group_stats("reason")

    def by_period(self, freq: str = "M") -> pd.DataFrame:
        """Monthly or weekly PnL breakdown."""
        df = self.trades.copy()
        df["period"] = df["entry_ts"].dt.tz_localize(None).dt.to_period(freq).apply(lambda r: r.start_time)
        g = df.groupby("period")
        stats = g.agg(
            trades=("pnl", "count"),
            net_pnl=("pnl", "sum"),
            wins=("pnl", lambda x: (x > 0).sum()),
            avg_r=("r_multiple", "mean"),
        ).reset_index()
        stats["win_rate"] = stats["wins"] / stats["trades"]
        return stats

    def r_distribution(self) -> dict:
        """Statistics about the R-multiple distribution."""
        rs = self._rs
        if len(rs) == 0:
            return {}
        return {
            "mean": float(rs.mean()),
            "median": float(np.median(rs)),
            "std": float(rs.std()),
            "skewness": float(pd.Series(rs).skew()),
            "kurtosis": float(pd.Series(rs).kurtosis()),
            "pct_positive": float((rs > 0).sum() / len(rs)),
            "pct_above_2r": float((rs >= 2.0).sum() / len(rs)),
            "pct_above_3r": float((rs >= 3.0).sum() / len(rs)),
            "min": float(rs.min()),
            "max": float(rs.max()),
            "p10": float(np.percentile(rs, 10)),
            "p25": float(np.percentile(rs, 25)),
            "p75": float(np.percentile(rs, 75)),
            "p90": float(np.percentile(rs, 90)),
        }

    def streak_analysis(self) -> dict:
        """Longest consecutive win/loss streaks."""
        pnls = self._pnls
        if len(pnls) == 0:
            return {"max_win_streak": 0, "max_loss_streak": 0}
        wins = pnls > 0
        max_win = max_loss = cur_win = cur_loss = 0
        for w in wins:
            if w:
                cur_win += 1
                cur_loss = 0
            else:
                cur_loss += 1
                cur_win = 0
            max_win = max(max_win, cur_win)
            max_loss = max(max_loss, cur_loss)
        return {"max_win_streak": max_win, "max_loss_streak": max_loss}

    # ── Risk analysis ──────────────────────────────────────────

    def concentration_analysis(self) -> pd.DataFrame:
        """PnL contribution by symbol as % of gross profit/loss."""
        df = self.trades.groupby("symbol")["pnl"].agg(["sum", "count"]).reset_index()
        total_abs = df["sum"].abs().sum()
        df["pct_contribution"] = df["sum"].abs() / total_abs if total_abs > 0 else 0
        return df.sort_values("sum", ascending=False)

    def monte_carlo(self, n_sims: int = 1000, seed: int = 42) -> dict:
        """Shuffle trade PnLs and estimate drawdown confidence intervals.

        Returns the median and 95th-percentile max drawdown across simulations.
        """
        pnls = self._pnls.copy()
        if len(pnls) < 5:
            return {}
        rng = np.random.default_rng(seed)
        initial = float(self.equity.iloc[0])
        max_dds = []
        for _ in range(n_sims):
            rng.shuffle(pnls)
            eq = np.cumsum(pnls) + initial
            peak = np.maximum.accumulate(eq)
            dd = eq / peak - 1.0
            max_dds.append(float(dd.min()))
        max_dds.sort()
        return {
            "n_sims": n_sims,
            "median_max_dd": float(np.median(max_dds)),
            "p95_max_dd": float(np.percentile(max_dds, 5)),  # 5th percentile = worst 95%
            "p99_max_dd": float(np.percentile(max_dds, 1)),
            "actual_max_dd": float(max_drawdown(self.equity)),
        }

    # ── Signal quality (ledger) ────────────────────────────────

    def signal_funnel(self) -> dict | None:
        """Qualification funnel from the ledger: how many signals at each stage."""
        rows = self._load_ledger()
        if not rows:
            return None
        states: dict[str, int] = {}
        for row in rows:
            meta = row.get("meta", {})
            lc = row.get("lifecycle", {})
            state = lc.get("state", "")
            if meta.get("row_type") == "signal":
                states[state] = states.get(state, 0) + 1
            elif meta.get("row_type") == "update" and state.startswith("BLOCKED"):
                states[state] = states.get(state, 0) + 1
        return states

    def score_vs_outcome(self) -> dict | None:
        """Compare signal scores against realized R-multiples using the ledger."""
        rows = self._load_ledger()
        if not rows:
            return None

        sig_scores: dict[str, float] = {}
        sig_outcomes: dict[str, float] = {}
        for row in rows:
            meta = row.get("meta", {})
            sid = meta.get("signal_id", "")
            if meta.get("row_type") == "signal" and row.get("lifecycle", {}).get("state") == "QUALIFIED":
                sig_scores[sid] = row.get("scoring", {}).get("composite_score", 0)
            elif meta.get("row_type") == "update" and row.get("lifecycle", {}).get("state") == "CLOSED":
                r = row.get("execution", {}).get("r_multiple")
                if r is not None:
                    sig_outcomes[sid] = r

        matched = [(sig_scores[s], sig_outcomes[s]) for s in sig_outcomes if s in sig_scores]
        if len(matched) < 10:
            return None

        scores, rs = zip(*matched)
        scores_arr = np.array(scores)
        rs_arr = np.array(rs)
        corr = float(np.corrcoef(scores_arr, rs_arr)[0, 1])

        # Tercile analysis
        terciles = {}
        cuts = np.percentile(scores_arr, [33.3, 66.7])
        for label, lo, hi in [("low", -999, cuts[0]), ("mid", cuts[0], cuts[1]), ("high", cuts[1], 999)]:
            mask = (scores_arr >= lo) & (scores_arr < hi)
            sub = rs_arr[mask]
            if len(sub) > 0:
                terciles[label] = {
                    "n": int(mask.sum()),
                    "avg_r": float(sub.mean()),
                    "pf": _pf(sub),
                    "win_rate": _wr(sub),
                }

        return {
            "correlation": corr,
            "n_matched": len(matched),
            "terciles": terciles,
        }

    def feature_correlation(self) -> pd.DataFrame | None:
        """Correlation of entry-time features with realized R-multiple (ledger)."""
        rows = self._load_ledger()
        if not rows:
            return None

        sig_data: dict[str, dict] = {}
        outcome: dict[str, float] = {}
        for row in rows:
            meta = row.get("meta", {})
            sid = meta.get("signal_id", "")
            if meta.get("row_type") == "signal" and row.get("lifecycle", {}).get("state") == "QUALIFIED":
                f = row.get("features", {})
                rec = {
                    "score": row.get("scoring", {}).get("composite_score"),
                    "adx": f.get("velocity_trend", {}).get("adx"),
                    "rsi": f.get("velocity_trend", {}).get("rsi"),
                    "vol_z": f.get("velocity_trend", {}).get("vol_z"),
                    "natr_rank": f.get("volatility", {}).get("natr_rank"),
                    "rs_rank": f.get("cross_sectional", {}).get("rs_rank"),
                }
                comps = row.get("scoring", {}).get("components", {})
                rec.update({f"c_{k}": v for k, v in comps.items()})
                sig_data[sid] = rec
            elif meta.get("row_type") == "update" and row.get("lifecycle", {}).get("state") == "CLOSED":
                r = row.get("execution", {}).get("r_multiple")
                if r is not None:
                    outcome[sid] = r

        matched = [{**sig_data[s], "r": outcome[s]} for s in outcome if s in sig_data]
        if len(matched) < 10:
            return None

        df = pd.DataFrame(matched)
        feat_cols = [c for c in df.columns if c != "r"]
        corrs = []
        for c in feat_cols:
            valid = df[[c, "r"]].dropna()
            if len(valid) > 10:
                corr = float(np.corrcoef(valid[c], valid["r"])[0, 1])
                corrs.append({"feature": c, "corr_with_r": corr, "n": len(valid)})
        return pd.DataFrame(corrs).sort_values("corr_with_r", ascending=False, key=abs)

    # ── Recommendations ────────────────────────────────────────

    def _generate_recommendations(self) -> list[str]:
        """Auto-generate actionable recommendations from the analysis."""
        recs = []
        summary = self.equity_summary()

        # Check per-symbol performance
        sym = self.by_symbol()
        for _, row in sym.iterrows():
            if row["trades"] >= 5 and row["pf"] < 0.8:
                recs.append(
                    f"⚠️ **{row['symbol']}** shows PF {row['pf']:.2f} across "
                    f"{int(row['trades'])} trades — consider excluding or reviewing filters."
                )

        # Direction bias
        dirs = self.by_direction()
        for _, row in dirs.iterrows():
            if row["trades"] >= 10 and row["pf"] < 0.9:
                recs.append(
                    f"⚠️ **{row['direction']}** direction has PF {row['pf']:.2f} — "
                    f"evaluate whether allowing {row['direction']} is adding edge."
                )

        # Exit reason analysis
        reasons = self.by_exit_reason()
        stop_row = reasons[reasons["reason"] == "stop"]
        target_row = reasons[reasons["reason"] == "target"]
        if len(stop_row) > 0 and len(target_row) > 0:
            stop_pct = int(stop_row.iloc[0]["trades"]) / len(self.trades) * 100
            if stop_pct > 75:
                recs.append(
                    f"⚠️ {stop_pct:.0f}% of trades exit at stop — consider widening stops "
                    f"or tightening entry criteria."
                )

        # Score effectiveness
        svo = self.score_vs_outcome()
        if svo and svo["correlation"] < 0.05:
            recs.append(
                f"⚠️ Score-to-R correlation is only {svo['correlation']:+.3f} — "
                f"scoring weights may need recalibration."
            )
        if svo and "terciles" in svo:
            t = svo["terciles"]
            if "high" in t and "low" in t:
                if t["high"]["pf"] < t["low"]["pf"]:
                    recs.append(
                        "🔴 High-score trades underperform low-score trades — "
                        "scoring system may be ANTI-predictive."
                    )

        # Drawdown severity
        if summary["max_drawdown"] < -0.20:
            recs.append(
                f"🔴 Max drawdown of {summary['max_drawdown']:.1%} is severe — "
                f"consider enabling the portfolio heat governor."
            )

        # Exposure
        if summary["exposure"] < 0.3:
            recs.append(
                f"💡 Market exposure is only {summary['exposure']:.1%} — "
                f"capital is idle most of the time. Consider adding more symbols or strategies."
            )

        # Good news
        if summary["sharpe"] > 1.5 and summary["profit_factor"] > 1.5:
            recs.append(
                f"✅ Strong risk-adjusted returns (Sharpe {summary['sharpe']:.2f}, "
                f"PF {summary['profit_factor']:.2f}) — edge appears robust."
            )

        streaks = self.streak_analysis()
        if streaks["max_loss_streak"] >= 8:
            recs.append(
                f"⚠️ Longest losing streak is {streaks['max_loss_streak']} trades — "
                f"plan for psychological resilience."
            )

        return recs

    # ── Report generation ──────────────────────────────────────

    def generate_report(self, include_monte_carlo: bool = True) -> str:
        """Generate a comprehensive Markdown analysis report."""
        stamp = self.run_id or self.trades_path.stem.replace("backtest_trades_", "")
        lines: list[str] = []
        lines.append(f"# 📊 Backtest Analysis Report — `{stamp}`\n")

        # ── Executive Summary ──
        s = self.equity_summary()
        lines.append("## Executive Summary\n")
        lines.append("| Metric | Value |")
        lines.append("|--------|-------|")
        lines.append(f"| Total Return | {_icon(s['total_return'])} {_fmt_pct(s['total_return'])} |")
        lines.append(f"| CAGR | {_icon(s['cagr'])} {_fmt_pct(s['cagr'])} |")
        lines.append(f"| Sharpe Ratio | {_icon(s['sharpe'])} {_fmt_f(s['sharpe'])} |")
        lines.append(f"| Sortino Ratio | {_icon(s['sortino'])} {_fmt_f(s['sortino'])} |")
        lines.append(f"| Max Drawdown | {_icon(s['max_drawdown'] - self.DD_HEALTHY)} {_fmt_pct(s['max_drawdown'])} |")
        lines.append(f"| Calmar Ratio | {_icon(s['calmar'])} {_fmt_f(s['calmar'])} |")
        lines.append(f"| Profit Factor | {_icon(s['profit_factor'] - 1)} {_fmt_f(s['profit_factor'])} |")
        lines.append(f"| Trades | {s['trades']} |")
        lines.append(f"| Win Rate | {_icon(s['win_rate'] - 0.5)} {s['win_rate'] * 100:.1f}% |")
        lines.append(f"| Avg R-Multiple | {_icon(s['avg_r'])} {_fmt_f(s['avg_r'])} |")
        lines.append(f"| Best / Worst R | {_fmt_f(s['best_r'])} / {_fmt_f(s['worst_r'])} |")
        lines.append(f"| Avg Bars Held | {_fmt_f(s['avg_bars_held'], 1)} |")
        lines.append(f"| Total Fees | ${_fmt_f(s['total_fees'])} |")
        lines.append(f"| Market Exposure | {_fmt_pct(s['exposure'])} |")
        lines.append(f"| Initial → Final Equity | ${_fmt_f(s['initial_equity'])} → ${_fmt_f(s['final_equity'])} |")
        date_range = f"{_ts_str(self.equity.index[0])} → {_ts_str(self.equity.index[-1])}"
        lines.append(f"| Period | {date_range} |")
        lines.append("")

        # ── Drawdown Analysis ──
        lines.append("## Drawdown Analysis\n")
        dds = self.get_drawdown_details()
        if dds:
            lines.append("### Deepest Drawdown Episodes\n")
            lines.append("| # | Start | Trough | Recovery | Depth | Duration (bars) | Recovery (bars) |")
            lines.append("|---|-------|--------|----------|-------|-----------------|-----------------|")
            for i, dd in enumerate(dds, 1):
                rec_str = _ts_str(dd["recovery"])
                rec_bars = str(dd["recovery_bars"]) if dd["recovery_bars"] is not None else "⏳ open"
                dur = str(dd["duration_bars"])
                lines.append(
                    f"| {i} | {_ts_str(dd['start'])} | {_ts_str(dd['trough'])} | "
                    f"{rec_str} | {dd['depth']:.2%} | {dur} | {rec_bars} |"
                )
            lines.append("")

        # Underwater summary
        uw = self.underwater_series()
        underwater_bars = (uw < 0).sum()
        underwater_pct = underwater_bars / len(uw) if len(uw) > 0 else 0
        lines.append(f"> **Underwater time**: {underwater_pct:.1%} of all bars "
                     f"({underwater_bars:,} / {len(uw):,})\n")

        # ── Strategy Breakdown ──
        lines.append("## Performance by Strategy\n")
        strats = self.by_strategy()
        lines.append("| Strategy | Trades | Win Rate | Avg R | PF | Net PnL |")
        lines.append("|----------|--------|----------|-------|----|---------|")
        for _, r in strats.sort_values("net_pnl", ascending=False).iterrows():
            lines.append(
                f"| {r['strategy']} | {int(r['trades'])} | {r['win_rate']:.1%} | "
                f"{r['avg_r']:+.2f} | {r['pf']:.2f} | ${r['net_pnl']:,.2f} |"
            )
        lines.append("")

        # ── Symbol Breakdown ──
        lines.append("## Performance by Symbol\n")
        syms = self.by_symbol()
        lines.append("| Symbol | Trades | Win Rate | Avg R | PF | Net PnL |")
        lines.append("|--------|--------|----------|-------|----|---------|")
        for _, r in syms.sort_values("net_pnl", ascending=False).iterrows():
            icon = "🟢" if r["net_pnl"] > 0 else "🔴"
            lines.append(
                f"| {icon} {r['symbol']} | {int(r['trades'])} | {r['win_rate']:.1%} | "
                f"{r['avg_r']:+.2f} | {r['pf']:.2f} | ${r['net_pnl']:,.2f} |"
            )
        lines.append("")

        # ── Direction Breakdown ──
        lines.append("## Performance by Direction\n")
        dirs = self.by_direction()
        lines.append("| Direction | Trades | Win Rate | Avg R | PF | Net PnL |")
        lines.append("|-----------|--------|----------|-------|----|---------|")
        for _, r in dirs.sort_values("net_pnl", ascending=False).iterrows():
            lines.append(
                f"| {r['direction']} | {int(r['trades'])} | {r['win_rate']:.1%} | "
                f"{r['avg_r']:+.2f} | {r['pf']:.2f} | ${r['net_pnl']:,.2f} |"
            )
        lines.append("")

        # ── Exit Reason Breakdown ──
        lines.append("## Performance by Exit Reason\n")
        reasons = self.by_exit_reason()
        lines.append("| Reason | Trades | % of Total | Win Rate | Avg R | Net PnL |")
        lines.append("|--------|--------|------------|----------|-------|---------| ")
        total_trades = len(self.trades)
        for _, r in reasons.sort_values("trades", ascending=False).iterrows():
            pct = int(r["trades"]) / total_trades * 100
            lines.append(
                f"| {r['reason']} | {int(r['trades'])} | {pct:.1f}% | {r['win_rate']:.1%} | "
                f"{r['avg_r']:+.2f} | ${r['net_pnl']:,.2f} |"
            )
        lines.append("")

        # ── R-Multiple Distribution ──
        lines.append("## R-Multiple Distribution\n")
        rd = self.r_distribution()
        if rd:
            lines.append("| Statistic | Value |")
            lines.append("|-----------|-------|")
            lines.append(f"| Mean R | {rd['mean']:+.3f} |")
            lines.append(f"| Median R | {rd['median']:+.3f} |")
            lines.append(f"| Std Dev | {rd['std']:.3f} |")
            lines.append(f"| Skewness | {rd['skewness']:+.3f} |")
            lines.append(f"| P10 / P25 / P75 / P90 | {rd['p10']:+.2f} / {rd['p25']:+.2f} / {rd['p75']:+.2f} / {rd['p90']:+.2f} |")
            lines.append(f"| Trades ≥ 2R | {rd['pct_above_2r']:.1%} |")
            lines.append(f"| Trades ≥ 3R (runners) | {rd['pct_above_3r']:.1%} |")
            lines.append("")

            # ASCII histogram
            lines.append("### R-Multiple Histogram\n")
            lines.append("```")
            rs = self._rs
            bins = np.arange(math.floor(rs.min()), math.ceil(rs.max()) + 0.5, 0.5)
            counts, edges = np.histogram(rs, bins=bins)
            max_count = max(counts) if len(counts) > 0 else 1
            for c, lo, hi in zip(counts, edges[:-1], edges[1:]):
                bar = "█" * int(c / max_count * 40) if max_count > 0 else ""
                lines.append(f"  {lo:+5.1f} to {hi:+5.1f} | {bar} ({c})")
            lines.append("```\n")

        # ── Streaks ──
        streaks = self.streak_analysis()
        lines.append("## Win/Loss Streaks\n")
        lines.append(f"- Longest winning streak: **{streaks['max_win_streak']}** trades")
        lines.append(f"- Longest losing streak: **{streaks['max_loss_streak']}** trades\n")

        # ── Monthly Performance ──
        lines.append("## Monthly Performance\n")
        monthly = self.by_period("M")
        if len(monthly) > 0:
            lines.append("| Month | Trades | Win Rate | Avg R | Net PnL |")
            lines.append("|-------|--------|----------|-------|---------|")
            for _, r in monthly.iterrows():
                icon = "🟢" if r["net_pnl"] > 0 else "🔴"
                month_str = r["period"].strftime("%Y-%m") if hasattr(r["period"], "strftime") else str(r["period"])[:7]
                lines.append(
                    f"| {icon} {month_str} | {int(r['trades'])} | {r['win_rate']:.0%} | "
                    f"{r['avg_r']:+.2f} | ${r['net_pnl']:,.2f} |"
                )
            lines.append("")

        # ── Monte Carlo ──
        if include_monte_carlo:
            lines.append("## Monte Carlo Drawdown Simulation\n")
            mc = self.monte_carlo(n_sims=1000)
            if mc:
                lines.append(f"Shuffled trade PnLs {mc['n_sims']:,} times to estimate drawdown confidence intervals:\n")
                lines.append("| Metric | Value |")
                lines.append("|--------|-------|")
                lines.append(f"| Actual Max DD | {mc['actual_max_dd']:.2%} |")
                lines.append(f"| Median Simulated DD | {mc['median_max_dd']:.2%} |")
                lines.append(f"| 95th Percentile DD | {mc['p95_max_dd']:.2%} |")
                lines.append(f"| 99th Percentile DD | {mc['p99_max_dd']:.2%} |")
                lines.append("")
                if mc["actual_max_dd"] < mc["p95_max_dd"]:
                    lines.append("> ⚠️ Actual drawdown exceeds the 95th percentile of shuffled trades — "
                                 "this suggests trade sequence dependency (correlated losses).\n")
                else:
                    lines.append("> ✅ Actual drawdown is within the 95th percentile — "
                                 "no evidence of unusual sequence dependency.\n")

        # ── Signal Quality (ledger) ──
        funnel = self.signal_funnel()
        if funnel:
            lines.append("## Signal Quality Analysis\n")
            lines.append("### Signal Funnel\n")
            lines.append("| State | Count | % |")
            lines.append("|-------|-------|---|")
            total = sum(funnel.values())
            for state in sorted(funnel, key=funnel.get, reverse=True):
                pct = funnel[state] / total * 100 if total > 0 else 0
                lines.append(f"| {state} | {funnel[state]:,} | {pct:.1f}% |")
            lines.append("")

        svo = self.score_vs_outcome()
        if svo:
            lines.append("### Score vs Outcome\n")
            lines.append(f"- Score-to-R correlation: **{svo['correlation']:+.3f}** "
                         f"(n={svo['n_matched']})\n")
            if svo.get("terciles"):
                lines.append("| Score Tercile | Trades | Win Rate | Avg R | PF |")
                lines.append("|---------------|--------|----------|-------|----|")
                for label in ["low", "mid", "high"]:
                    t = svo["terciles"].get(label)
                    if t:
                        lines.append(
                            f"| {label.capitalize()} | {t['n']} | {t['win_rate']:.1%} | "
                            f"{t['avg_r']:+.2f} | {t['pf']:.2f} |"
                        )
                lines.append("")

        feat_corr = self.feature_correlation()
        if feat_corr is not None and len(feat_corr) > 0:
            lines.append("### Feature Correlation with R-Multiple\n")
            lines.append("| Feature | Correlation | N |")
            lines.append("|---------|-------------|---|")
            for _, r in feat_corr.iterrows():
                c = r["corr_with_r"]
                icon = "🟢" if abs(c) > 0.1 else "⚪"
                lines.append(f"| {icon} {r['feature']} | {c:+.3f} | {int(r['n'])} |")
            lines.append("")

        # ── Recommendations ──
        recs = self._generate_recommendations()
        if recs:
            lines.append("## 🔍 Recommendations\n")
            for rec in recs:
                lines.append(f"- {rec}")
            lines.append("")

        lines.append("---\n")
        lines.append(f"*Generated by BreakQ Backtest Analyzer • "
                     f"Data: `{self.trades_path.name}` + `{self.equity_path.name}`*\n")

        return "\n".join(lines)
