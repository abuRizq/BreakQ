#!/usr/bin/env python
"""Driver for the quant-micro-validator skill — the fast FILTER + feedback gate.

Runs a *fast* QSIM (anti-overfitting structural immunity) and MOFP (holistic
health) check on a single candidate parameter set and folds them into one verdict
**with detailed, machine-parseable failure reasons** — plus heuristic parameter
adjustment suggestions, so the optimizer agent can close the loop:

    reject  ->  read the specific reason  ->  deduce the parameter move  ->  retry

This is the middle stage of the closed-loop optimizer. It is much cheaper than
the full Robustness Framework, so it is the right gate to run on every promising
candidate the search (quant-wfo-explorer) surfaces.

It shells out to the production CLI:

    python -m breakq qsim    --json --quick --set p=v ...
    python -m breakq fitness --json         --set p=v ...   [--baseline CFG]

Usage (run from the repo root, D:\\projects\\BreakQ):

    # Validate a candidate on the production config
    python .claude/skills/quant-micro-validator/driver.py \
        --config config/backtest-fundamentals.yaml \
        --set strategies.breakout.lookback=30 --set risk.stop_atr_mult=1.5

    # With the trade-off veto vs a baseline (Goodhart check)
    python .claude/skills/quant-micro-validator/driver.py \
        --config config/candidate.yaml --baseline config/backtest-fundamentals.yaml

    # Offline smoke test
    python .claude/skills/quant-micro-validator/driver.py --bars 2000 \
        --set strategies.breakout.vol_z_min=1.5
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows console
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[3]   # repo root (…/BreakQ)


def run_breakq(subcmd: str, flags: list[str]) -> dict:
    """Run `breakq <subcmd> --json ...`; return the parsed envelope or an error dict."""
    cmd = [sys.executable, "-m", "breakq", subcmd, "--json", *flags]
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    out = (proc.stdout or "").strip()
    if not out:
        return {"verdict": "ERROR", "passed": False,
                "error": f"no JSON on stdout (exit {proc.returncode}); "
                         f"stderr tail: {(proc.stderr or '')[-400:]}"}
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        return {"verdict": "ERROR", "passed": False,
                "error": f"unparseable stdout ({exc}); head: {out[:200]}"}


# ── feedback extraction ─────────────────────────────────────────────────────

def qsim_failures(env: dict) -> list[dict]:
    """Per-engine FAIL/WARN findings from a qsim envelope."""
    fb = env.get("feedback") or {}
    out = []
    for e in fb.get("engines", []):
        if e.get("verdict") in ("FAIL", "WARN"):
            out.append({
                "engine": e.get("key"),
                "verdict": e.get("verdict"),
                "reasons": e.get("reasons", []),
                "metrics": e.get("metrics", {}),
            })
    return out


def mofp_failures(env: dict) -> list[dict]:
    """Kill-switches + penalty + sub-threshold reasons from a fitness envelope."""
    fb = env.get("feedback") or {}
    out = []
    for name in fb.get("tripped_switches", []):
        out.append({"type": "kill_switch", "name": name})
    pen = fb.get("penalty")
    if pen:
        out.append({"type": "penalty", "total_penalty": pen})
    # The narrative reasons carry the exact "KILL-SWITCH [x]: ..." / penalty text.
    for r in fb.get("reasons", []):
        out.append({"type": "reason", "text": r})
    return out


# ── failure -> parameter-adjustment heuristics ──────────────────────────────
# Maps a failure signature (by keyword) to a concrete, directional hint the agent
# can act on. The agent should still reason about the actual metric values.
_HEURISTICS = [
    (("max_drawdown", "drawdown", "ruin"),
     "Drawdown too deep: reduce risk — lower risk.stop_atr_mult, "
     "risk.max_position_pct, or risk.max_open_positions."),
    (("win_rate", "win rate"),
     "Win rate too low: widen the stop (raise risk.stop_atr_mult) or lower the "
     "first target (risk.target_r_multiples), and tighten entries "
     "(raise strategies.breakout.vol_z_min / adx_min)."),
    (("concentration", "single asset", "one asset", "leave_one_out", "asset"),
     "PnL/edge too concentrated in one asset: widen the symbol universe or cap "
     "per-asset exposure; do not over-fit to a single market."),
    (("profit_factor", "make money", "unprofitab", "net-negative", "loses money"),
     "Strategy is unprofitable: re-think entry quality — raise "
     "strategies.breakout.vol_z_min, keep use_trend_filter on, tighten "
     "max_width_atr; consider a higher risk.min_score."),
    (("significance", "trades", "trade count", "thin", "min_trades"),
     "Too few trades to be significant: loosen entries (lower vol_z_min / "
     "adx_min / risk.min_score) or extend history (--bars) / universe."),
    (("walk-forward", "walkforward", "wfe", "oos", "degradation", "collapse"),
     "Out-of-sample decay (overfit): move parameters toward defaults / the "
     "center of a robust plateau; reduce the number of tuned knobs."),
    (("perturbation", "fragile", "needle", "dispersion", "plateau"),
     "Parameter sits on a fragile needle: pick a value mid-plateau (re-run "
     "quant-wfo-explorer around the winner with a finer grid)."),
    (("goodhart", "penalty", "trade-off", "degrad", "sacrific"),
     "A structural pillar was sacrificed vs the baseline (Goodhart): inspect "
     "mofp.penalties to see which pillar degraded and relax that specific change."),
]


def suggestions(findings_text: str) -> list[str]:
    low = findings_text.lower()
    out = []
    for keywords, hint in _HEURISTICS:
        if any(k in low for k in keywords) and hint not in out:
            out.append(hint)
    return out


def main() -> int:
    p = argparse.ArgumentParser(
        prog="quant-micro-validator",
        description="Fast QSIM + MOFP gate on a candidate; JSON verdict + reasons.")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="candidate parameter override (repeatable)")
    p.add_argument("--config", help="base YAML config (default: offline synthetic)")
    p.add_argument("--baseline", help="baseline config for the MOFP trade-off veto")
    p.add_argument("--bars", type=int, help="history length in bars")
    p.add_argument("--full", action="store_true",
                   help="use the full QSIM budget (default is --quick)")
    args, extra = p.parse_known_args()

    # Shared flags forwarded to both subcommands.
    base = list(extra)
    if args.config:
        base += ["--config", args.config]
    elif "--provider" not in extra:
        base += ["--provider", "synthetic", "--symbols", "ALPHA,BETA"]
    if args.bars is not None:
        base += ["--bars", str(args.bars)]
    for s in args.set:
        base += ["--set", s]

    qsim_flags = list(base)
    if not args.full:
        qsim_flags.append("--quick")

    fit_flags = list(base)
    if args.baseline:
        fit_flags += ["--baseline", args.baseline]

    print("[micro-validator] running QSIM (structural immunity)...", file=sys.stderr, flush=True)
    qsim = run_breakq("qsim", qsim_flags)
    print("[micro-validator] running MOFP (holistic health)...", file=sys.stderr, flush=True)
    fit = run_breakq("fitness", fit_flags)

    qv = qsim.get("verdict")          # IMMUNE / CONDITIONAL / FRAGILE / ERROR
    mv = fit.get("verdict")           # HEALTHY / ACCEPTABLE / WEAK / REJECTED / NON_VIABLE / ERROR

    q_fail = qsim_failures(qsim)
    m_fail = mofp_failures(fit)

    # Fold into one verdict. REJECT is a hard stop; WARN survives with caution.
    rejected = qv in ("FRAGILE", "ERROR") or mv in ("NON_VIABLE", "REJECTED", "ERROR")
    warned = qv == "CONDITIONAL" or mv == "WEAK"
    if rejected:
        verdict = "REJECT"
        action = "reject"
    elif warned:
        verdict = "WARN"
        action = "promote_with_caution"
    else:
        verdict = "PASS"
        action = "promote"

    # Assemble human-readable failures and derive adjustment hints from them.
    failures: list[str] = []
    if qv == "ERROR":
        failures.append(f"QSIM error: {qsim.get('error')}")
    for f in q_fail:
        rs = "; ".join(f["reasons"]) or f["verdict"]
        failures.append(f"QSIM/{f['engine']} {f['verdict']}: {rs}")
    if mv == "ERROR":
        failures.append(f"MOFP error: {fit.get('error')}")
    for f in m_fail:
        if f["type"] == "kill_switch":
            failures.append(f"MOFP kill-switch: {f['name']}")
        elif f["type"] == "penalty":
            failures.append(f"MOFP trade-off penalty: {f['total_penalty']}")
        else:
            failures.append(f"MOFP: {f['text']}")

    fb_qsim = qsim.get("feedback") or {}
    fb_mofp = fit.get("feedback") or {}
    result = {
        "schema": "quant-micro-validator/1",
        "verdict": verdict,
        "passed": verdict != "REJECT",
        "recommended_action": action,
        "params": dict(s.split("=", 1) for s in args.set if "=" in s),
        "qsim": {
            "verdict": qv,
            "score": fb_qsim.get("score"),
            "workspace": qsim.get("workspace"),
            "failures": q_fail,
        },
        "mofp": {
            "verdict": mv,
            "score": fb_mofp.get("score"),
            "grade": fb_mofp.get("grade"),
            "category_scores": fb_mofp.get("category_scores"),
            "workspace": fit.get("workspace"),
            "failures": m_fail,
        },
        "failures": failures,
        "suggestions": suggestions(" || ".join(failures)),
        "note": ("verdict REJECT = drop this candidate and adjust per 'suggestions'; "
                 "WARN = borderline (promotable with caution); PASS = send to "
                 "quant-robustness-judge for final certification."),
    }
    print(json.dumps(result, indent=2, default=str))
    return 0 if verdict != "REJECT" else 1


if __name__ == "__main__":
    sys.exit(main())
