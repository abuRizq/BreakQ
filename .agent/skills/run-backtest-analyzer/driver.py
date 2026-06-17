#!/usr/bin/env python
"""Driver for the BreakQ Backtest Analyzer (run-workspace architecture).

Since the *Separation of Consumption Concerns* overhaul, every ``breakq
backtest`` writes a self-contained run workspace:

    runs/<run_id>/
      machine/   trades.csv · equity.csv · ledger.jsonl   (ML — raw, immutable)
      agent/     summary.json                              (LLM — compact telemetry)
      human/     report.md · dashboard.html               (PM — narrative)
      manifest.json
    runs/index.jsonl · runs/latest.json                   (O(1) discovery)

So the report is generated *for* you at backtest time.  This driver is the agent
entry point for working with those runs:

  * ``--list``                list runs newest-first (from runs/index.jsonl)
  * (default) / ``--stamp``   SHOW a run: print its agent summary.json + tier paths
  * ``--report [--stamp ID]`` print the full human report.md
  * ``--fresh``               run a backtest (offline synthetic), then show it
  * ``--compare [A B]``       side-by-side diff (regenerates via the analyzer)

Run with the repo root as CWD.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows console
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[3]            # repo root (…/BreakQ)
ANALYZER = ROOT / "scripts" / "backtest_analyzer.py"
RUNS_DIR = ROOT / "runs"
OUTPUT_DIR = ROOT / "output"                          # legacy flat layout
LEGACY_RE = re.compile(r"backtest_trades_(\d{8}T\d{6}Z)\.csv$")


# ── discovery ───────────────────────────────────────────────────────

def list_runs() -> list[tuple[str, Path]]:
    """(run_id, run_dir) for every workspace, newest first by mtime."""
    if not RUNS_DIR.exists():
        return []
    runs = [p.parent for p in RUNS_DIR.glob("*/manifest.json")]
    runs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [(p.name, p) for p in runs]


def legacy_stamps() -> list[str]:
    """Pre-overhaul flat runs still under output/ (both CSVs present)."""
    if not OUTPUT_DIR.exists():
        return []
    out = []
    for p in OUTPUT_DIR.glob("backtest_trades_*.csv"):
        m = LEGACY_RE.search(p.name)
        if m and (OUTPUT_DIR / f"backtest_equity_{m.group(1)}.csv").exists():
            out.append(m.group(1))
    out.sort(reverse=True)
    return out


def resolve_run(run_id: str) -> Path | None:
    d = RUNS_DIR / run_id
    return d if (d / "manifest.json").exists() else None


# ── subprocess helpers ──────────────────────────────────────────────

def _run(cmd: list[str], capture: bool = False) -> subprocess.CompletedProcess:
    print(f">>> {' '.join(str(c) for c in cmd)}", flush=True)
    return subprocess.run(cmd, cwd=str(ROOT), capture_output=capture, text=True,
                          encoding="utf-8", errors="replace")


def fresh(extra: list[str], config: str | None) -> str | None:
    """Run a backtest; return the new run_id (read from runs/latest.json)."""
    cmd = [sys.executable, "-m", "breakq", "backtest"]
    if config:
        cmd += ["--config", config]
    else:  # offline, deterministic — works on a clean machine with no network
        cmd += ["--provider", "synthetic", "--symbols", "ALPHA,BETA", "--bars", "4000"]
    cmd += extra
    proc = _run(cmd, capture=True)
    sys.stdout.write(proc.stdout)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        return None
    m = re.search(r"run workspace ->\s*(\S+)", proc.stdout)
    if m:
        return Path(m.group(1)).name
    latest = RUNS_DIR / "latest.json"
    return json.loads(latest.read_text()).get("run_id") if latest.exists() else None


# ── views ───────────────────────────────────────────────────────────

def show_run(run_id: str, *, no_monte_carlo: bool) -> int:
    """Print the agent summary.json for a run (the compact telemetry tier)."""
    run = resolve_run(run_id)
    if run is not None:
        summary = run / "agent" / "summary.json"
        if summary.exists():
            s = json.loads(summary.read_text(encoding="utf-8"))
            _print_summary(s)
            print(f"\n[driver] tiers under {run}:")
            print(f"  machine/  trades.csv · equity.csv · ledger.jsonl   (ML)")
            print(f"  agent/    summary.json                             (this view)")
            print(f"  human/    report.md · dashboard.html               (PM)")
            return 0
        print(f"[driver] {run_id} has no agent/summary.json; rendering report instead.")
    # Legacy or summary-less run → regenerate the report via the analyzer.
    return _analyze(run_id, no_monte_carlo=no_monte_carlo)


def _print_summary(s: dict) -> None:
    h = s.get("headline", {})
    v = s.get("verdict", {})
    print(f"# Run {s.get('run_id')} ({s.get('mode')})  {s.get('period', {}).get('start')} "
          f"-> {s.get('period', {}).get('end')}")
    print("\n## Headline")
    for k in ("total_return", "cagr", "sharpe", "sortino", "max_drawdown", "calmar",
              "profit_factor", "win_rate", "avg_r", "exposure", "trades"):
        if k in h:
            print(f"  {k:<15} {h[k]}")
    if v:
        print(f"\n## Verdict  {v}")
    best = s.get("symbols", {}).get("best", [])
    worst = s.get("symbols", {}).get("worst", [])
    if best:
        print("\n## Best symbols:  " + ", ".join(f"{b['symbol']}(${b['net_pnl']:,.0f})" for b in best))
    if worst:
        print("## Worst symbols: " + ", ".join(f"{b['symbol']}(${b['net_pnl']:,.0f})" for b in worst))
    sq = s.get("signal_quality")
    if sq:
        print(f"\n## Signal quality: score->R corr={sq.get('score_to_r_corr')} "
              f"(n={sq.get('n_matched')}); funnel={sq.get('funnel')}")
    recs = s.get("recommendations", [])
    if recs:
        print("\n## Recommendations")
        for r in recs:
            print(f"  - {r}")


def _analyze(run_id: str, *, no_monte_carlo: bool, save: str | None = None) -> int:
    cmd = [sys.executable, str(ANALYZER), run_id,
           "--runs-dir", str(RUNS_DIR), "--output-dir", str(OUTPUT_DIR)]
    if no_monte_carlo:
        cmd.append("--no-monte-carlo")
    if save:
        cmd += ["--save", save]
    return _run(cmd).returncode


def cmd_report(run_id: str, no_monte_carlo: bool) -> int:
    """Print the full human-tier report.md (or regenerate if absent/legacy)."""
    run = resolve_run(run_id)
    if run is not None and (run / "human" / "report.md").exists():
        print((run / "human" / "report.md").read_text(encoding="utf-8"))
        return 0
    return _analyze(run_id, no_monte_carlo=no_monte_carlo)


def cmd_list() -> int:
    runs = list_runs()
    legacy = legacy_stamps()
    if not runs and not legacy:
        print(f"No runs in {RUNS_DIR}. Generate one:  python "
              f"{Path(__file__).name} --fresh")
        return 1
    if runs:
        print(f"{len(runs)} run(s) in runs/ (newest first):\n")
        for rid, path in runs[:25]:
            led = "ledger" if (path / "machine" / "ledger.jsonl").exists() else "      "
            print(f"  {rid}   [{led}]")
    if legacy:
        print(f"\n{len(legacy)} legacy flat run(s) under output/ "
              f"(analyzable via --stamp):")
        for s in legacy[:10]:
            print(f"  {s}")
    return 0


def cmd_compare(a: str, b: str) -> int:
    return _run([sys.executable, str(ANALYZER), a, b,
                 "--runs-dir", str(RUNS_DIR), "--output-dir", str(OUTPUT_DIR)]).returncode


# ── main ────────────────────────────────────────────────────────────

def main() -> int:
    p = argparse.ArgumentParser(
        prog="run-backtest-analyzer",
        description="Discover, run, and read BreakQ backtest run workspaces.")
    p.add_argument("--stamp", help="Run id to show (default: latest).")
    p.add_argument("--list", action="store_true", help="List runs and exit.")
    p.add_argument("--fresh", action="store_true",
                   help="Run a backtest first (offline synthetic by default), then show it.")
    p.add_argument("--config", help="With --fresh: backtest config YAML (else offline synthetic).")
    p.add_argument("--report", action="store_true",
                   help="Print the full human report.md instead of the agent summary.")
    p.add_argument("--compare", nargs="*", metavar="ID",
                   help="Compare two runs. No args = latest vs previous; or pass A B.")
    p.add_argument("--no-monte-carlo", action="store_true")
    args, extra = p.parse_known_args()

    if args.list:
        return cmd_list()

    if args.compare is not None:
        if len(args.compare) == 2:
            a, b = args.compare
        elif len(args.compare) == 0:
            runs = list_runs()
            if len(runs) < 2:
                print("Need at least two runs to compare. Use --fresh twice or --list.")
                return 1
            (b, _), (a, _) = runs[0], runs[1]   # A older, B newer
            print(f"[driver] comparing previous {a} vs latest {b}")
        else:
            p.error("--compare takes 0 args (latest vs previous) or exactly 2 ids.")
        return cmd_compare(a, b)

    if args.fresh:
        run_id = fresh(extra, args.config)
        if not run_id:
            print("[driver] fresh backtest failed.")
            return 1
        print(f"\n[driver] fresh run: {run_id}\n")
    elif args.stamp:
        run_id = args.stamp
    else:
        runs = list_runs()
        if not runs:
            legacy = legacy_stamps()
            if legacy:
                run_id = legacy[0]
                print(f"[driver] no runs/ workspace; showing latest legacy run {run_id}")
            else:
                print(f"No runs in {RUNS_DIR}. Generate one:  python "
                      f"{Path(__file__).name} --fresh")
                return 1
        else:
            run_id = runs[0][0]
            print(f"[driver] latest run: {run_id}\n")

    if args.report:
        return cmd_report(run_id, args.no_monte_carlo)
    return show_run(run_id, no_monte_carlo=args.no_monte_carlo)


if __name__ == "__main__":
    sys.exit(main())
