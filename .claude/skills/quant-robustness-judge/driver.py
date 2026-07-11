#!/usr/bin/env python
"""Driver for the quant-robustness-judge skill — the final certification gate.

Submits one tuned strategy/config to the FULL Validation Stack v2
(``breakq validate --level deep``: all eight suites — significance with
HAC-adjusted PSR/DSR, purged walk-forward + regimes, canonical CPCV +
~1000 Monte-Carlo permutations + random-entry nulls, Sobol parameter
plateaus, leave-k-out assets, friction/capacity stress, data stress,
holistic fitness with kill-switches) and returns the folded verdict plus
artifact paths as JSON.

Run ONLY on the best survivor of quant-micro-validator — the deep level runs
on the order of a thousand backtests (kernel-parallel; expect minutes).

Usage (run from the repo root, D:\\projects\\BreakQ):

    python .claude/skills/quant-robustness-judge/driver.py \
        --config config/backtest-fundamentals.yaml \
        --set strategies.breakout.lookback=30

    # Faster preliminary certification
    python .claude/skills/quant-robustness-judge/driver.py \
        --config config/candidate.yaml --level standard
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[3]

_DEPLOYABLE = ("CERTIFIED", "APPROVED")


def resolve_artifact(env: dict, tier: str, key: str) -> str | None:
    ws = env.get("workspace")
    rel = ((env.get("artifacts") or {}).get(tier) or {}).get(key)
    if ws and rel:
        return str(Path(ws) / rel)
    return None


def main() -> int:
    p = argparse.ArgumentParser(
        prog="quant-robustness-judge",
        description="Full Validation Stack v2 certification; returns the "
                    "folded verdict + artifact paths as JSON.")
    p.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="parameter override (repeatable)")
    p.add_argument("--config", help="YAML config (default: offline synthetic)")
    p.add_argument("--bars", type=int, help="history length in bars")
    p.add_argument("--level", choices=["quick", "standard", "deep"],
                   default="deep", help="validation effort (default deep)")
    p.add_argument("--suites", help="optional suite subset (default: all eight)")
    args, extra = p.parse_known_args()

    cmd = [sys.executable, "-m", "breakq", "validate", "--json",
           "--level", args.level]
    if args.suites:
        cmd += ["--suites", args.suites]
    for s in args.set or []:
        cmd += ["--set", s]
    if args.config:
        cmd += ["--config", args.config]
    elif "--provider" not in extra:
        cmd += ["--provider", "synthetic", "--symbols", "ALPHA,BETA"]
    if args.bars is not None:
        cmd += ["--bars", str(args.bars)]
    cmd += extra

    print(f"[robustness-judge] running the full validation stack "
          f"({args.level}); this executes many backtests...",
          file=sys.stderr, flush=True)
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    out = (proc.stdout or "").strip()
    if not out:
        print(json.dumps({"schema": "quant-robustness-judge/2",
                          "verdict": "ERROR",
                          "error": f"no JSON on stdout (exit {proc.returncode}); "
                                   f"stderr tail: {(proc.stderr or '')[-400:]}"},
                         indent=2))
        return 1
    try:
        env = json.loads(out)
    except json.JSONDecodeError as exc:
        print(json.dumps({"schema": "quant-robustness-judge/2",
                          "verdict": "ERROR",
                          "error": f"unparseable stdout ({exc})"}, indent=2))
        return 1

    verdict = env.get("verdict", "ERROR")
    suites = {name: {"verdict": s.get("verdict"), "score": s.get("score")}
              for name, s in (env.get("suites") or {}).items()}
    result = {
        "schema": "quant-robustness-judge/2",
        "verdict": verdict,       # CERTIFIED | APPROVED | PROVISIONAL |
                                  # REJECTED | VETOED | INCONCLUSIVE | ERROR
        "certified": verdict == "CERTIFIED",
        "deployable": verdict in _DEPLOYABLE,
        "score": env.get("score"),
        "level": env.get("level"),
        "suites": suites,
        "kill_switches": env.get("kill_switches", []),
        "failures": [f"{f['suite']}/{f['gate']}: {f['message']}"
                     for f in env.get("failures", [])],
        "suggestions": env.get("suggestions", []),
        "n_trials": env.get("n_trials"),
        "params": dict(kv.split("=", 1) for kv in (args.set or []) if "=" in kv),
        "machine_report": resolve_artifact(env, "machine", "validation"),
        "tearsheet": resolve_artifact(env, "human", "tearsheet"),
        "report": resolve_artifact(env, "human", "report"),
        "workspace": env.get("workspace"),
        "exit_code": env.get("exit_code"),
        "note": ("CERTIFIED/APPROVED = deployable (exit 0); PROVISIONAL = "
                 "deployable only with explicit sign-off (exit 2); "
                 "REJECTED/VETOED = do not deploy (exit 1); INCONCLUSIVE = "
                 "insufficient evidence (exit 3)."),
    }
    if verdict == "ERROR":
        result["error"] = env.get("error")
    print(json.dumps(result, indent=2, default=str))
    code = env.get("exit_code")
    return int(code) if isinstance(code, int) else 1


if __name__ == "__main__":
    sys.exit(main())
