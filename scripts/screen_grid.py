#!/usr/bin/env python
"""Phase-2 coarse feasibility screen — the portfolio campaign's grid runner.

Runs the pre-registered (family x class x timeframe x feed) grid at the §4
default parameters — NO tuning — charging the Phase-0 measured cost model,
in-sample only (--end at the lockbox boundary). Each cell is one
`python -m breakq backtest --json` run; the stdout envelope's metrics are
scored against the §5 thresholds:

    advance  <=>  net PnL > 0  AND  PF >= 1.15  AND  trades >= 40
                  AND  Sharpe >= 0.4

Resumable: finished cells (keyed by cell id) are skipped on re-run.

    python scripts/screen_grid.py                # the full grid
    python scripts/screen_grid.py --only crypto  # one class
    python scripts/screen_grid.py --dry-list     # print the cell plan

Outputs:
    runs/screen/configs/<cell>.yaml              (exact config per cell)
    docs/portfolio-campaign/05-screen-results.jsonl   (one row per cell)
    docs/portfolio-campaign/05-screen-results.md      (ranked summary)
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "docs" / "portfolio-campaign"
CFG_DIR = ROOT / "runs" / "screen" / "configs"
RESULTS = OUT_DIR / "05-screen-results.jsonl"
PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"

LOCKBOX_START = "2025-07-01"          # §2: in-sample ends here
# Per-timeframe in-sample start. A far-past start makes providers clamp to
# their real depth (an end-only binance request silently returns just the
# last 1000 bars) — but MT5 rejects copy_rates_range spans beyond the
# terminal's max-bars cap ("Invalid params"), so 1h starts later (which also
# window-matches the binance 1h feed's 2019 inception).
IN_SAMPLE_START = {"1h": "2019-01-01", "2h": "2015-01-01",
                   "4h": "2011-01-01", "1d": "2011-01-01"}
TIMEFRAMES = ["4h", "1d", "1h"]       # fastest/most-informative first
BARS = {"1h": 60_000, "2h": 30_000, "4h": 21_000, "1d": 3_600}

# §4/§8 family specs: strategy params + exit-structure translation
FAMILIES = {
    "A_breakout": {
        "strategies": {"breakout": {"enabled": True, "lookback": 20,
                                    "vol_z_min": 1.0, "adx_min": 18,
                                    "use_trend_filter": True,
                                    "max_width_atr": 99.0}},
        "risk": {"stop_atr_mult": 2.0, "target_r_multiples": [2.0, 3.0, 4.0]},
        "execution": {"tp1_fraction": 0.5, "breakeven_after_tp1": True,
                      "trail_atr_mult": 2.5, "exit_at_final_target": True},
    },
    # non-A families must explicitly disable breakout: load_config deep-merges
    # the YAML over the defaults, and the default config carries breakout
    "B_compression": {
        "strategies": {"breakout": {"enabled": False},
                       "compression": {"enabled": True}},
        "risk": {"stop_atr_mult": 2.0, "target_r_multiples": [2.0, 3.0, 4.0]},
        "execution": {"tp1_fraction": 0.5, "breakeven_after_tp1": True,
                      "trail_atr_mult": 2.5, "exit_at_final_target": True},
    },
    "C_tsmom": {
        "strategies": {"breakout": {"enabled": False},
                       "tsmom": {"enabled": True}},
        "risk": {"stop_atr_mult": 2.5, "target_r_multiples": [2.5, 3.5, 5.0]},
        "execution": {"tp1_fraction": 0.0, "breakeven_after_tp1": True,
                      "trail_atr_mult": 3.0, "exit_at_final_target": True},
    },
    "D_snapback": {
        "strategies": {"breakout": {"enabled": False},
                       "snapback": {"enabled": True}},
        "risk": {"stop_atr_mult": 1.5, "target_r_multiples": [1.35, 1.35]},
        "execution": {"tp1_fraction": 1.0, "breakeven_after_tp1": False,
                      "trail_atr_mult": 99.0, "exit_at_final_target": True},
    },
    "E_session_orb": {
        "strategies": {"breakout": {"enabled": False},
                       "session_orb": {"enabled": True}},   # session set per class
        "risk": {"stop_atr_mult": 1.5, "target_r_multiples": [2.0, 2.0]},
        "execution": {"tp1_fraction": 1.0, "breakeven_after_tp1": False,
                      "trail_atr_mult": 99.0, "exit_at_final_target": True},
    },
}

THRESH = {"pf": 1.15, "trades": 40, "sharpe": 0.4}


def build_cells(model: dict, only: set[str]) -> list[dict]:
    cells = []
    for cls, m in model["classes"].items():
        if only and cls not in only:
            continue
        feeds = ["mt5"]
        if m.get("symbol_map"):
            feeds.append("binance_futures")
        for fam in FAMILIES:
            for tf in TIMEFRAMES:
                for feed in feeds:
                    if fam == "E_session_orb" and tf == "1d" and cls != "crypto":
                        continue   # day-session ORB is degenerate on 1d bars
                    cells.append({"id": f"{cls}.{fam}.{tf}.{feed}",
                                  "cls": cls, "family": fam, "tf": tf,
                                  "feed": feed})
    return cells


def cell_config(cell: dict, model: dict) -> dict:
    cls, fam, tf, feed = cell["cls"], cell["family"], cell["tf"], cell["feed"]
    m = model["classes"][cls]
    spec = FAMILIES[fam]
    strategies = json.loads(json.dumps(spec["strategies"]))   # deep copy
    if fam == "E_session_orb":
        strategies["session_orb"]["session"] = "week" if cls == "crypto" else "day"

    cfg = {
        "risk": {
            "risk_per_trade": 0.01, "max_position_pct": 1.0,
            "max_open_positions": 6, "min_score": 0.0, "allow_short": True,
            "max_portfolio_heat": 0.0,
            **spec["risk"],
        },
        "execution": {
            "slippage_bps": float(m["slippage_bps"]),
            "commission_bps": float(m["commission_bps"]),
            **spec["execution"],
            "futures": {
                "enabled": True, "leverage": float(m["leverage"]),
                "maintenance_margin_rate": 0.005,
                "funding_rate": 0.0, "funding_interval_hours": 8.0,
                "swap_annual_pct": float(m["swap_annual_pct"]),
            },
        },
        "scan": {
            "provider": feed,
            "symbols": list(m["universe"]),
            "timeframe": tf,
            "lookback_bars": 420,
        },
        "backtest": {"initial_equity": 10_000.0, "bars": BARS[tf],
                     "warmup_bars": 210},
        "ledger": {"enabled": False},
        "fundamentals": {"enabled": False},
        "strategies": strategies,
        "paths": {"db_path": "data/breakq.db", "runs_dir": "runs",
                  "sessions_dir": "sessions",
                  "jsonl_path": "sessions/signals.jsonl", "cache_dir": ".cache"},
    }
    if feed == "binance_futures" and m.get("symbol_map"):
        cfg["scan"]["symbol_map"] = dict(m["symbol_map"])
    return cfg


def run_cell(cell: dict, cfg_path: Path) -> dict:
    cmd = [str(PYTHON), "-m", "breakq", "backtest", "--config", str(cfg_path),
           "--json", "--start", IN_SAMPLE_START[cell["tf"]],
           "--end", LOCKBOX_START]
    t0 = datetime.now(timezone.utc)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              cwd=str(ROOT), timeout=3600)
        out = proc.stdout.strip()
        env = json.loads(out[out.index("{"):])   # pretty-printed envelope
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    except Exception as exc:  # noqa: BLE001
        tail = ""
        try:
            tail = (proc.stderr or "")[-400:]
        except Exception:  # noqa: BLE001
            pass
        return {"error": f"{type(exc).__name__}: {exc}", "stderr_tail": tail}
    row: dict = {"elapsed_s": round(
        (datetime.now(timezone.utc) - t0).total_seconds(), 1)}
    if env.get("verdict") == "ERROR" or not env.get("passed", False):
        row["error"] = str(env.get("feedback"))[:400]
        return row
    met = env["feedback"]["metrics"]
    row.update({
        "trades": met.get("trades", 0),
        "net_pnl": round(met.get("final_equity", 0.0)
                         - met.get("initial_equity", 0.0), 2),
        "pf": met.get("profit_factor"),
        "sharpe": met.get("sharpe"),
        "cagr": met.get("cagr"),
        "max_dd": met.get("max_drawdown"),
        "win_rate": met.get("win_rate"),
        "avg_r": met.get("avg_r"),
        "workspace": env.get("workspace"),
    })
    return row


def verdict(row: dict) -> str:
    if row.get("error"):
        return "ERROR"
    try:
        ok = (row["net_pnl"] > 0
              and (row["pf"] or 0) >= THRESH["pf"]
              and (row["trades"] or 0) >= THRESH["trades"]
              and (row["sharpe"] or -9) >= THRESH["sharpe"])
    except Exception:  # noqa: BLE001
        return "ERROR"
    return "ADVANCE" if ok else "DROP"


def write_summary(rows: list[dict]) -> None:
    rows = sorted(rows, key=lambda r: (r.get("sharpe") or -9), reverse=True)
    md = ["# Phase-2 Coarse Screen Results", "",
          f"Updated {datetime.now(timezone.utc).isoformat()}. Thresholds: "
          f"net>0, PF≥{THRESH['pf']}, trades≥{THRESH['trades']}, "
          f"Sharpe≥{THRESH['sharpe']}. In-sample only (--end {LOCKBOX_START}).",
          "",
          "| cell | verdict | trades | net | PF | Sharpe | CAGR | maxDD | WR | avgR |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(
            f"| {r['id']} | {r['verdict']} | {r.get('trades', '-')} "
            f"| {r.get('net_pnl', '-')} | {r.get('pf', '-')} "
            f"| {r.get('sharpe', '-')} | {r.get('cagr', '-')} "
            f"| {r.get('max_dd', '-')} | {r.get('win_rate', '-')} "
            f"| {r.get('avg_r', '-')} |")
    (OUT_DIR / "05-screen-results.md").write_text("\n".join(md),
                                                  encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", default="",
                    help="comma-separated screen classes (default: all)")
    ap.add_argument("--cells", default="",
                    help="substring filter on cell ids (e.g. '1d.binance')")
    ap.add_argument("--dry-list", action="store_true")
    args = ap.parse_args()
    only = {c.strip() for c in args.only.split(",") if c.strip()}

    model = json.loads((OUT_DIR / "04-cost-model.json").read_text(encoding="utf-8"))
    cells = build_cells(model, only)
    if args.cells:
        cells = [c for c in cells if args.cells in c["id"]]

    done: dict[str, dict] = {}
    if RESULTS.exists():
        for line in RESULTS.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if r.get("verdict") == "ERROR":
                    done.pop(r["id"], None)   # errored cells retry on re-run
                else:
                    done[r["id"]] = r

    if args.dry_list:
        for c in cells:
            mark = "done" if c["id"] in done else "todo"
            print(f"  [{mark}] {c['id']}")
        print(f"{len(cells)} cells, {len(done)} done")
        return 0

    CFG_DIR.mkdir(parents=True, exist_ok=True)
    todo = [c for c in cells if c["id"] not in done]
    print(f"[screen] {len(cells)} cells, {len(done)} already done, "
          f"{len(todo)} to run")
    for n, cell in enumerate(todo, 1):
        cfg = cell_config(cell, model)
        cfg_path = CFG_DIR / f"{cell['id']}.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False),
                            encoding="utf-8")
        row = {"id": cell["id"], **cell, **run_cell(cell, cfg_path)}
        row["verdict"] = verdict(row)
        with RESULTS.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")
        done[row["id"]] = row
        print(f"  [{n}/{len(todo)}] {row['id']:38s} {row['verdict']:8s} "
              f"trades={row.get('trades', '-'):>5} pf={row.get('pf', '-')} "
              f"sharpe={row.get('sharpe', '-')} "
              f"({row.get('elapsed_s', '-')}s)"
              + (f" ERR {row.get('error', '')[:80]}" if row.get("error") else ""))
        write_summary(list(done.values()))
    print("[screen] complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
