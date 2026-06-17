#!/usr/bin/env python
"""Driver for the quant-robustness-judge skill — the FINAL certification gate.

Submits a fully-tuned candidate to the **complete Robustness Framework** (QSIM +
MOFP + WFO-CV, including combinatorial purged CV / path simulation) and returns
the single folded verdict as JSON, with the path to the written certification
artifacts (the machine "tearsheet" + the human committee memo).

This is the *last* stage of the closed-loop optimizer. It is the most expensive
gate, so it should only ever be run on the **best surviving candidate** — the one
that already cleared quant-micro-validator — not on every trial.

It shells out to the production CLI:

    python -m breakq robustness --json --set p=v ...   [--protocols ...] [--quick]

Usage (run from the repo root, D:\\projects\\BreakQ):

    # Certify the best surviving candidate on the production config
    python .claude/skills/quant-robustness-judge/driver.py \
        --config config/backtest-fundamentals.yaml \
        --set strategies.breakout.lookback=30 --set risk.stop_atr_mult=1.5

    # Faster pass (reduced budget) while iterating; drop --quick for the real run
    python .claude/skills/quant-robustness-judge/driver.py \
        --config config/candidate.yaml --quick

    # Offline smoke test
    python .claude/skills/quant-robustness-judge/driver.py --bars 3000 --quick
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

# Verdicts that clear the bar for (paper) deployment.
_DEPLOYABLE = ("CERTIFIED", "ROBUST", "CONDITIONAL")


def run_robustness(flags: list[str]) -> dict:
    cmd = [sys.executable, "-m", "breakq", "robustness", "--json", *flags]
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


def resolve_artifact(workspace: str | None, artifacts: dict, tier: str, key: str):
    """Join a run-root-relative artifact path onto the workspace root (posix-ish)."""
    if not workspace:
        return None
    rel = ((artifacts or {}).get(tier) or {}).get(key)
    if not rel:
        return None
    return str(Path(workspace) / rel)


def main() -> int:
    p = argparse.ArgumentParser(
        prog="quant-robustness-judge",
        description="Full Robustness Framework certification; JSON verdict + artifact paths.")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="final tuned parameter override (repeatable)")
    p.add_argument("--config", help="base YAML config (default: offline synthetic)")
    p.add_argument("--bars", type=int, help="history length in bars")
    p.add_argument("--quick", action="store_true",
                   help="reduced validation budget (faster; not for the final run)")
    p.add_argument("--protocols", help="subset to run, e.g. qsim,mofp,wfocv")
    args, extra = p.parse_known_args()

    flags = list(extra)
    if args.config:
        flags += ["--config", args.config]
    elif "--provider" not in extra:
        flags += ["--provider", "synthetic", "--symbols", "ALPHA,BETA"]
    if args.bars is not None:
        flags += ["--bars", str(args.bars)]
    if args.quick:
        flags.append("--quick")
    if args.protocols:
        flags += ["--protocols", args.protocols]
    for s in args.set:
        flags += ["--set", s]

    print("[robustness-judge] running the full Robustness Framework "
          "(QSIM + MOFP + WFO-CV); this may take several minutes...", file=sys.stderr, flush=True)
    env = run_robustness(flags)

    if env.get("verdict") == "ERROR":
        print(json.dumps({
            "schema": "quant-robustness-judge/1",
            "verdict": "ERROR", "certified": False, "deployable": False,
            "error": env.get("error"),
        }, indent=2))
        return 1

    fb = env.get("feedback") or {}
    final = fb.get("final_verdict") or env.get("verdict")
    workspace = env.get("workspace")
    artifacts = env.get("artifacts") or {}

    result = {
        "schema": "quant-robustness-judge/1",
        "verdict": final,                       # CERTIFIED/ROBUST/CONDITIONAL/FRAGILE/NON_VIABLE/INCONCLUSIVE
        "certified": final == "CERTIFIED",
        "deployable": final in _DEPLOYABLE,
        "robustness_index": fb.get("robustness_index"),
        "gates": fb.get("gates", []),
        "reasons": fb.get("reasons", []),
        "params": dict(s.split("=", 1) for s in args.set if "=" in s),
        "workspace": workspace,
        # The machine "tearsheet" = the full folded certification (every protocol's
        # granular to_dict). The human committee memo is the narrative review.
        "tearsheet": resolve_artifact(workspace, artifacts, "machine", "robustness"),
        "report": resolve_artifact(workspace, artifacts, "human", "report"),
        "note": ("CERTIFIED/ROBUST/CONDITIONAL clear the deployment bar; "
                 "FRAGILE/NON_VIABLE/INCONCLUSIVE do not. For the full inline-SVG "
                 "HTML tear-sheet, run `breakq wfocv` on the same params "
                 "(human/tearsheet.html)."),
    }
    print(json.dumps(result, indent=2, default=str))
    return 0 if result["deployable"] else 1


if __name__ == "__main__":
    sys.exit(main())
