"""End-to-end Historical Fundamental Data Pipeline for BreakQ.

This script orchestrates the full pipeline:
  1. Generate deterministic historical news data (JSONL)
  2. Load historical economic calendar (YAML)
  3. Run baseline backtest (no fundamentals)
  4. Run filtered backtest (with fundamentals)
  5. Compare metrics and produce a report
  6. Analyze the JSONL ledger for veto/blackout statistics

Usage
-----
    python scripts/run_fundamentals_backtest.py [--seed 42] [--bars 3000]

Output goes to ``output/`` and is printed to the console.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone

# Add project root to sys.path
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from breakq.application.backtest import Backtester
from breakq.shared.config import EngineConfig
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import SyntheticProvider
from breakq.infrastructure.fundamentals import FundamentalFilter
from breakq.infrastructure.fundamentals.events import EventCalendar
from breakq.infrastructure.fundamentals.news import FileNewsProvider
from breakq.infrastructure.ledger import LedgerWriter, load_raw, reconstruct_ledger
from breakq.domain.signals import DonchianBreakout

# Import the news generator
from generate_historical_news import generate_headlines


def _separator(title: str) -> None:
    print(f"\n{'=' * 70}")
    print(f"  {title}")
    print(f"{'=' * 70}\n")


def _fmt(key: str, val) -> str:
    pct = {"total_return", "cagr", "max_drawdown", "win_rate", "volatility_ann"}
    if key in pct:
        return f"{val * 100:,.2f}%"
    if isinstance(val, float):
        return f"{val:,.3f}" if abs(val) < 1000 else f"{val:,.2f}"
    return str(val)


def run_pipeline(seed: int = 42, bars: int = 3000) -> dict:
    """Run the complete pipeline and return a summary dict."""

    os.makedirs("data", exist_ok=True)
    os.makedirs("output", exist_ok=True)
    os.makedirs("output/ledger", exist_ok=True)

    # ------------------------------------------------------------------
    # Step 1: Generate historical news data
    # ------------------------------------------------------------------
    _separator("Step 1: Generating Historical News Data")

    # Determine the data window from SyntheticProvider
    provider = SyntheticProvider(seed=seed)
    sample = provider.fetch_ohlcv("BTCUSDT", "4h", limit=bars)
    data_start = sample.index[0].to_pydatetime()
    data_end = sample.index[-1].to_pydatetime()

    # Add a small margin
    from datetime import timedelta
    news_start = data_start - timedelta(days=7)
    news_end = data_end + timedelta(days=1)

    print(f"Data window:  {data_start.date()} -> {data_end.date()}")
    print(f"News window:  {news_start.date()} -> {news_end.date()}")

    records = generate_headlines(news_start, news_end, seed=seed,
                                  avg_headlines_per_day=8.0)
    news_path = "data/historical_news.jsonl"
    with open(news_path, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"Generated {len(records)} headlines -> {news_path}")

    # Quick sentiment distribution
    from breakq.infrastructure.fundamentals.sentiment import score_text
    scores = [score_text(r["title"]) for r in records]
    pos = sum(1 for s in scores if s > 0.1)
    neg = sum(1 for s in scores if s < -0.1)
    neu = len(scores) - pos - neg
    print(f"Sentiment distribution: {pos} positive, {neg} negative, {neu} neutral")

    # ------------------------------------------------------------------
    # Step 2: Load economic calendar
    # ------------------------------------------------------------------
    _separator("Step 2: Loading Economic Calendar")

    calendar_path = "config/historical-calendar.yaml"
    calendar = EventCalendar.from_yaml(calendar_path)
    print(f"Loaded {len(calendar)} scheduled events from {calendar_path}")

    # Count events in the data window
    in_window = sum(1 for e in calendar.events
                    if data_start <= e.ts <= data_end)
    print(f"Events within data window: {in_window}")
    print(f"High-impact (global): {sum(1 for e in calendar.events if e.impact == 'high' and e.scope == 'global')}")
    print(f"Medium-impact (asset): {sum(1 for e in calendar.events if e.impact == 'medium')}")

    # ------------------------------------------------------------------
    # Step 3: Fetch data for all symbols
    # ------------------------------------------------------------------
    _separator("Step 3: Fetching Market Data")

    symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT",
               "ADAUSDT", "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT"]

    data = {}
    for sym in symbols:
        df = provider.fetch_ohlcv(sym, "4h", limit=bars)
        data[sym] = df
        print(f"  {sym}: {len(df)} bars  ({df.index[0].date()} -> {df.index[-1].date()})")

    # ------------------------------------------------------------------
    # Step 4: Baseline backtest (no fundamentals)
    # ------------------------------------------------------------------
    _separator("Step 4: Running Baseline Backtest (No Fundamentals)")

    cfg_base = EngineConfig()
    cfg_base.risk.min_score = 55.0
    cfg_base.backtest.bars = bars
    cfg_base.ledger.include_vetoed = True
    strategies = [DonchianBreakout()]

    ledger_base_path = "output/ledger/backtest_baseline.jsonl"
    ledger_base = LedgerWriter(ledger_base_path, buffer_size=50)

    bt_base = Backtester(strategies, cfg_base, calendar="crypto",
                          ledger=ledger_base)
    result_base = bt_base.run(data, "4h")
    ledger_base.close()

    m_base = result_base.metrics
    print(f"Signals:      {result_base.signals_total} qualified, {result_base.signals_dropped} dropped")
    print(f"Trades:       {m_base.get('trades', 0)}")
    print(f"Final equity: ${m_base.get('final_equity', 0):,.2f}")
    print(f"Total return: {m_base.get('total_return', 0) * 100:,.2f}%")
    print(f"Sharpe:       {m_base.get('sharpe', 0):.3f}")
    print(f"Max DD:       {m_base.get('max_drawdown', 0) * 100:,.2f}%")

    # ------------------------------------------------------------------
    # Step 5: Filtered backtest (with fundamentals)
    # ------------------------------------------------------------------
    _separator("Step 5: Running Filtered Backtest (With Fundamentals)")

    cfg_fund = EngineConfig()
    cfg_fund.risk.min_score = 55.0
    cfg_fund.backtest.bars = bars
    cfg_fund.ledger.include_vetoed = True
    cfg_fund.score_weights["news"] = 0.10
    # Rebalance remaining weights proportionally
    remaining = 1.0 - 0.10
    original_sum = sum(v for k, v in cfg_fund.score_weights.items() if k != "news")
    for k in cfg_fund.score_weights:
        if k != "news":
            cfg_fund.score_weights[k] = round(cfg_fund.score_weights[k] * remaining / original_sum, 4)

    news_provider = FileNewsProvider(news_path)
    flt = FundamentalFilter(
        cfg_fund.fundamentals,
        news=news_provider,
        calendar=calendar,
    )
    # Enable the config for snapshot logging
    cfg_fund.fundamentals.enabled = True

    ledger_fund_path = "output/ledger/backtest_fundamentals.jsonl"
    ledger_fund = LedgerWriter(ledger_fund_path, buffer_size=50)

    strategies_fund = [DonchianBreakout()]
    bt_fund = Backtester(strategies_fund, cfg_fund, calendar="crypto",
                          ledger=ledger_fund, fundamentals=flt)
    result_fund = bt_fund.run(data, "4h")
    ledger_fund.close()

    m_fund = result_fund.metrics
    print(f"Signals:      {result_fund.signals_total} qualified, {result_fund.signals_dropped} dropped")
    print(f"Trades:       {m_fund.get('trades', 0)}")
    print(f"Final equity: ${m_fund.get('final_equity', 0):,.2f}")
    print(f"Total return: {m_fund.get('total_return', 0) * 100:,.2f}%")
    print(f"Sharpe:       {m_fund.get('sharpe', 0):.3f}")
    print(f"Max DD:       {m_fund.get('max_drawdown', 0) * 100:,.2f}%")

    # ------------------------------------------------------------------
    # Step 6: Comparison Report
    # ------------------------------------------------------------------
    _separator("Step 6: Comparison Report")

    metrics_order = [
        "initial_equity", "final_equity", "total_return", "cagr",
        "sharpe", "sortino", "max_drawdown", "calmar",
        "volatility_ann", "trades", "win_rate", "profit_factor",
        "avg_r", "best_r", "worst_r", "avg_bars_held", "total_fees",
    ]

    print(f"{'Metric':<20} {'Baseline':>15} {'Filtered':>15} {'Delta':>15}")
    print("-" * 65)
    for key in metrics_order:
        b = m_base.get(key)
        f = m_fund.get(key)
        if b is None or f is None:
            continue
        delta = f - b if isinstance(f, (int, float)) else ""
        delta_str = ""
        if isinstance(delta, (int, float)):
            if key in {"total_return", "cagr", "max_drawdown", "win_rate", "volatility_ann"}:
                delta_str = f"{delta * 100:+,.2f}pp"
            elif isinstance(delta, float):
                delta_str = f"{delta:+,.3f}"
            else:
                delta_str = f"{delta:+d}"
        print(f"{key:<20} {_fmt(key, b):>15} {_fmt(key, f):>15} {delta_str:>15}")

    # Signal comparison
    print(f"\n{'Signal Flow':<30} {'Baseline':>12} {'Filtered':>12}")
    print("-" * 54)
    print(f"{'Signals qualified':<30} {result_base.signals_total:>12} {result_fund.signals_total:>12}")
    print(f"{'Signals dropped (exec)':<30} {result_base.signals_dropped:>12} {result_fund.signals_dropped:>12}")
    print(f"{'Trades executed':<30} {len(result_base.trades):>12} {len(result_fund.trades):>12}")

    # ------------------------------------------------------------------
    # Step 7: Ledger Analysis
    # ------------------------------------------------------------------
    _separator("Step 7: Ledger Analysis (Filtered Backtest)")

    fund_rows = load_raw(ledger_fund_path)
    signal_rows = [r for r in fund_rows if r["meta"]["row_type"] == "signal"]
    update_rows = [r for r in fund_rows if r["meta"]["row_type"] == "update"]

    # Count by lifecycle state
    from collections import Counter
    signal_states = Counter(r["lifecycle"]["state"] for r in signal_rows)
    update_states = Counter(r["lifecycle"]["state"] for r in update_rows)

    print(f"Total JSONL rows: {len(fund_rows)}")
    print(f"  Signal rows (Phase 1): {len(signal_rows)}")
    print(f"  Update rows (Phase 2): {len(update_rows)}")

    print("\nSignal States (Phase 1):")
    for state, count in signal_states.most_common():
        print(f"  {state:<25} {count:>6}")

    print("\nUpdate States (Phase 2):")
    for state, count in update_states.most_common():
        print(f"  {state:<25} {count:>6}")

    # Veto reasons breakdown
    veto_reasons = Counter()
    for r in signal_rows:
        if r["lifecycle"]["state"] == "VETOED":
            reason = r["lifecycle"].get("veto_reason", "unknown")
            veto_reasons[reason] += 1
    for r in update_rows:
        if r["lifecycle"]["state"] in ("BLOCKED_LIMIT", "BLOCKED_DUPLICATE", "BLOCKED_SIZING"):
            reason = r["lifecycle"].get("veto_reason", "unknown")
            veto_reasons[reason] += 1

    if veto_reasons:
        print("\nVeto/Block Reasons:")
        for reason, count in veto_reasons.most_common():
            print(f"  {reason:<35} {count:>6}")

    # Fundamentals snapshot presence
    fund_snaps = 0
    blackout_vetoes = 0
    sentiment_vetoes = 0
    for r in signal_rows:
        feat = r.get("features", {})
        if feat.get("fundamentals") is not None:
            fund_snaps += 1
        vr = r.get("lifecycle", {}).get("veto_reason", "")
        if vr and "news_blackout" in vr:
            blackout_vetoes += 1
        if vr == "sentiment_conflict":
            sentiment_vetoes += 1

    print(f"\nFundamentals Feature Snapshots: {fund_snaps} / {len(signal_rows)} signal rows")
    print(f"Blackout Vetoes:               {blackout_vetoes}")
    print(f"Sentiment Vetoes:              {sentiment_vetoes}")

    # Reconstruct and check join integrity
    df_recon = reconstruct_ledger(ledger_fund_path)
    closed = df_recon[df_recon["lifecycle_state"] == "CLOSED"] if len(df_recon) > 0 else df_recon
    print(f"\nReconstructed ledger rows:     {len(df_recon)}")
    print(f"Fully closed (with outcomes):  {len(closed)}")

    # ------------------------------------------------------------------
    # Step 8: Save results
    # ------------------------------------------------------------------
    _separator("Step 8: Saving Results")

    import pandas as pd

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    # Save equity curves
    eq_df = pd.DataFrame({
        "baseline": result_base.equity,
        "filtered": result_fund.equity,
    })
    eq_path = f"output/equity_comparison_{stamp}.csv"
    eq_df.to_csv(eq_path)
    print(f"Equity curves -> {os.path.abspath(eq_path)}")

    # Save trades
    if result_fund.trades:
        trades_df = pd.DataFrame([t.to_dict() for t in result_fund.trades])
        trades_path = f"output/trades_fundamentals_{stamp}.csv"
        trades_df.to_csv(trades_path, index=False)
        print(f"Trades (filtered) -> {os.path.abspath(trades_path)}")

    if result_base.trades:
        trades_df = pd.DataFrame([t.to_dict() for t in result_base.trades])
        trades_path = f"output/trades_baseline_{stamp}.csv"
        trades_df.to_csv(trades_path, index=False)
        print(f"Trades (baseline) -> {os.path.abspath(trades_path)}")

    # Save summary JSON
    summary = {
        "timestamp": stamp,
        "seed": seed,
        "bars": bars,
        "symbols": symbols,
        "news_headlines": len(records),
        "calendar_events": len(calendar),
        "baseline": {
            "signals_qualified": result_base.signals_total,
            "signals_dropped": result_base.signals_dropped,
            "trades": len(result_base.trades),
            **{k: v for k, v in m_base.items()},
        },
        "filtered": {
            "signals_qualified": result_fund.signals_total,
            "signals_dropped": result_fund.signals_dropped,
            "trades": len(result_fund.trades),
            **{k: v for k, v in m_fund.items()},
        },
        "fundamental_stats": {
            "signal_rows": len(signal_rows),
            "update_rows": len(update_rows),
            "fund_snapshots": fund_snaps,
            "blackout_vetoes": blackout_vetoes,
            "sentiment_vetoes": sentiment_vetoes,
            "veto_reasons": dict(veto_reasons),
        },
    }
    summary_path = f"output/fundamentals_report_{stamp}.json"
    with open(summary_path, "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, default=str)
    print(f"Summary JSON -> {os.path.abspath(summary_path)}")

    print(f"\nLedger (baseline)   -> {os.path.abspath(ledger_base_path)}")
    print(f"Ledger (filtered)   -> {os.path.abspath(ledger_fund_path)}")

    _separator("Pipeline Complete")
    print("All artifacts written to output/")

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="BreakQ Historical Fundamental Data Pipeline")
    parser.add_argument("--seed", type=int, default=42, help="RNG seed")
    parser.add_argument("--bars", type=int, default=3000, help="Bars per symbol")
    args = parser.parse_args()

    run_pipeline(seed=args.seed, bars=args.bars)


if __name__ == "__main__":
    main()
