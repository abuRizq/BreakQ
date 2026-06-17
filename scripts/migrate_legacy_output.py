"""Migrate pre-overhaul flat ``output/`` artifacts into run workspaces.

Before the *Separation of Consumption Concerns* overhaul, backtests dumped
``output/backtest_trades_<stamp>.csv`` + ``output/backtest_equity_<stamp>.csv``
(and a shared per-day ledger) flat into ``output/``.  This tool folds each such
legacy run into the new ``runs/<stamp>/`` workspace, rebuilding all three
consumer tiers (machine / agent / human) and a manifest from the CSVs.

Usage::

    python scripts/migrate_legacy_output.py                 # migrate all, copy
    python scripts/migrate_legacy_output.py --limit 5       # first 5 only
    python scripts/migrate_legacy_output.py --move          # move (delete originals)
    python scripts/migrate_legacy_output.py --with-ledger   # also copy the day ledger

Note on ledgers: legacy ledgers were per-DAY and shared across every run that
day, so a migrated per-run ledger would re-aggregate unrelated signals.  By
default the ledger is therefore NOT copied (signal-quality sections are skipped);
``--with-ledger`` copies the shared day file anyway and records the caveat in the
manifest.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from breakq.application.artifacts import RunWorkspace, build_agent_summary, build_dashboard_html
from breakq.application.backtest.analyzer import BacktestAnalyzer


def legacy_runs(output_dir: Path) -> list[str]:
    out = []
    for p in sorted(output_dir.glob("backtest_trades_*.csv")):
        stamp = p.name.replace("backtest_trades_", "").replace(".csv", "")
        if (output_dir / f"backtest_equity_{stamp}.csv").exists():
            out.append(stamp)
    return out


def migrate_one(stamp: str, runs_dir: Path, output_dir: Path,
                move: bool, with_ledger: bool) -> str:
    if (runs_dir / stamp / "manifest.json").exists():
        return "skip (exists)"

    src_trades = output_dir / f"backtest_trades_{stamp}.csv"
    src_equity = output_dir / f"backtest_equity_{stamp}.csv"
    src_ledger = output_dir / "ledger" / f"backtest_{stamp[:8]}.jsonl"

    ws = RunWorkspace(runs_dir, mode="backtest", run_id=stamp)
    xfer = shutil.move if move else shutil.copy2
    xfer(str(src_trades), str(ws.machine("trades.csv")))
    xfer(str(src_equity), str(ws.machine("equity.csv")))

    ledger_path = None
    if with_ledger and src_ledger.exists():
        shutil.copy2(str(src_ledger), str(ws.machine("ledger.jsonl")))
        ledger_path = ws.machine("ledger.jsonl")

    analyzer = BacktestAnalyzer(ws.machine("trades.csv"), ws.machine("equity.csv"),
                               ledger_path, run_id=stamp)
    s = analyzer.equity_summary()

    ws.agent("summary.json").write_text(
        json.dumps(build_agent_summary(analyzer, run_id=stamp, mode="backtest"), indent=2),
        encoding="utf-8")
    ws.human("report.md").write_text(analyzer.generate_report(), encoding="utf-8")
    ws.human("dashboard.html").write_text(
        build_dashboard_html(analyzer, run_id=stamp), encoding="utf-8")

    artifacts = {
        "machine": {"trades": "machine/trades.csv", "equity": "machine/equity.csv"},
        "agent": {"summary": "agent/summary.json"},
        "human": {"report": "human/report.md", "dashboard": "human/dashboard.html"},
    }
    if ledger_path:
        artifacts["machine"]["ledger"] = "machine/ledger.jsonl"

    ws.write_manifest({
        "run_id": stamp, "mode": "backtest",
        "migrated_from_legacy": True,
        "migrated_utc": datetime.now(timezone.utc).isoformat(),
        "ledger_caveat": ("legacy ledger was per-day shared; not migrated"
                          if not ledger_path else
                          "legacy per-day shared ledger copied as-is (day-aggregated)"),
        "period": {"start": str(analyzer.equity.index[0])[:19],
                   "end": str(analyzer.equity.index[-1])[:19],
                   "bars": int(len(analyzer.equity))},
        "metrics": {k: (None if v != v else v) for k, v in s.items()
                    if isinstance(v, (int, float))},
        "artifacts": artifacts,
        "trades": int(len(analyzer.trades)),
    })
    ws.register({"trades": int(len(analyzer.trades)),
                 "total_return": s["total_return"], "sharpe": s["sharpe"],
                 "max_drawdown": s["max_drawdown"], "migrated": True})
    return f"ok -> {ws.root.name}"


def main() -> int:
    ap = argparse.ArgumentParser(description="Migrate legacy output/ into runs/.")
    ap.add_argument("--runs-dir", default=str(ROOT / "runs"))
    ap.add_argument("--output-dir", default=str(ROOT / "output"))
    ap.add_argument("--limit", type=int, default=None, help="Migrate at most N runs.")
    ap.add_argument("--move", action="store_true", help="Move CSVs (delete originals).")
    ap.add_argument("--with-ledger", action="store_true",
                    help="Also copy the shared per-day ledger (day-aggregated).")
    args = ap.parse_args()

    runs_dir, output_dir = Path(args.runs_dir), Path(args.output_dir)
    stamps = legacy_runs(output_dir)
    if args.limit:
        stamps = stamps[:args.limit]
    if not stamps:
        print(f"No legacy runs found under {output_dir}/.")
        return 0

    print(f"Migrating {len(stamps)} legacy run(s) -> {runs_dir}/ "
          f"({'move' if args.move else 'copy'})\n")
    ok = 0
    for stamp in stamps:
        try:
            status = migrate_one(stamp, runs_dir, output_dir, args.move, args.with_ledger)
            print(f"  {stamp}  {status}")
            ok += status.startswith("ok")
        except Exception as exc:  # noqa: BLE001 — research tool, keep going
            print(f"  {stamp}  FAILED: {exc.__class__.__name__}: {exc}")
    print(f"\nDone. {ok}/{len(stamps)} migrated.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
