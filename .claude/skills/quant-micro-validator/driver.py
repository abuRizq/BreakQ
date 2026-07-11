#!/usr/bin/env python
"""Driver for the quant-micro-validator skill — the fast filter + feedback gate.

Runs the cheap half of the Validation Stack v2 on one candidate parameter set
(``breakq validate --level quick --suites significance,fitness,temporal,parameter``)
and returns a PASS / WARN / REJECT verdict with the exact gate-level failures
and the TYPED directional suggestions the suites emit — the machine feedback
that lets an optimizer deduce its next parameter move.

Usage (run from the repo root, D:\\projects\\BreakQ):

    # Validate a candidate against the production config (cached market data)
    python .claude/skills/quant-micro-validator/driver.py \
        --config config/backtest-fundamentals.yaml \
        --set strategies.breakout.lookback=30 --set risk.stop_atr_mult=1.5

    # Add the trade-off veto vs a baseline (Goodhart's-Law check)
    python .claude/skills/quant-micro-validator/driver.py \
        --config config/candidate.yaml --baseline config/backtest-fundamentals.yaml

    # Offline smoke test (synthetic, no network)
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
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[3]

SUITES = "significance,fitness,temporal,parameter"

_VERDICT_MAP = {
    "CERTIFIED": ("PASS", "promote"),
    "APPROVED": ("PASS", "promote"),
    "PROVISIONAL": ("WARN", "promote_with_caution"),
    "REJECTED": ("REJECT", "reject"),
    "VETOED": ("REJECT", "reject"),
    "INCONCLUSIVE": ("WARN", "gather_more_evidence"),
    "ERROR": ("REJECT", "fix_configuration"),
}


def run_validate(args, extra: list[str]) -> dict:
    cmd = [sys.executable, "-m", "breakq", "validate", "--json",
           "--level", args.level, "--suites", args.suites]
    for s in args.set or []:
        cmd += ["--set", s]
    if args.config:
        cmd += ["--config", args.config]
    elif "--provider" not in extra:
        cmd += ["--provider", "synthetic", "--symbols", "ALPHA,BETA"]
    if args.baseline:
        cmd += ["--baseline", args.baseline]
    if args.bars is not None:
        cmd += ["--bars", str(args.bars)]
    cmd += extra
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    out = (proc.stdout or "").strip()
    if not out:
        return {"verdict": "ERROR",
                "error": f"no JSON on stdout (exit {proc.returncode}); "
                         f"stderr tail: {(proc.stderr or '')[-400:]}"}
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        return {"verdict": "ERROR",
                "error": f"unparseable stdout ({exc}); head: {out[:200]}"}


def main() -> int:
    p = argparse.ArgumentParser(
        prog="quant-micro-validator",
        description="Fast validation gate; returns PASS/WARN/REJECT with "
                    "gate-level failures and typed suggestions as JSON.")
    p.add_argument("--set", action="append", metavar="KEY=VALUE",
                   help="candidate parameter override (repeatable)")
    p.add_argument("--config", help="base YAML config (default: offline synthetic)")
    p.add_argument("--baseline", metavar="CONFIG",
                   help="comparison config (enables the fitness trade-off veto)")
    p.add_argument("--bars", type=int, help="history length in bars")
    p.add_argument("--level", choices=["quick", "standard", "deep"],
                   default="quick", help="validation effort (default quick)")
    p.add_argument("--suites", default=SUITES,
                   help=f"suites to run (default: {SUITES})")
    args, extra = p.parse_known_args()

    print(f"[micro-validator] validating candidate "
          f"({args.level}, suites={args.suites})...", file=sys.stderr, flush=True)
    env = run_validate(args, extra)

    raw_verdict = env.get("verdict", "ERROR")
    verdict, action = _VERDICT_MAP.get(raw_verdict, ("REJECT", "reject"))

    failures = [f"{f['suite']}/{f['gate']}: {f['message']}"
                for f in env.get("failures", [])]
    warnings = [f"{w['suite']}/{w['gate']}: {w['message']}"
                for w in env.get("warnings", [])]
    for k in env.get("kill_switches", []):
        failures.insert(0, f"KILL-SWITCH: {k}")
    if raw_verdict == "ERROR":
        failures.append(env.get("error", "unknown error"))

    suites_compact = {}
    for name, s in (env.get("suites") or {}).items():
        suites_compact[name] = {"verdict": s.get("verdict"),
                                "score": s.get("score"),
                                "metrics": s.get("metrics")}

    result = {
        "schema": "quant-micro-validator/2",
        "verdict": verdict,                       # PASS | WARN | REJECT
        "passed": verdict != "REJECT",
        "recommended_action": action,
        "params": dict(kv.split("=", 1) for kv in (args.set or []) if "=" in kv),
        "validation": {
            "verdict": raw_verdict,
            "score": env.get("score"),
            "level": env.get("level"),
            "suites": suites_compact,
            "caps_applied": env.get("caps_applied", []),
            "n_trials": env.get("n_trials"),
        },
        "failures": failures,
        "warnings": warnings,
        "suggestions": env.get("suggestions", []),
        "workspace": env.get("workspace"),
        "note": ("suggestions[] are TYPED: {target: dotted-config-path, "
                 "direction, reason: suite/gate, text}. Apply the directional "
                 "move and re-validate. PASS here is necessary but not "
                 "sufficient — only quant-robustness-judge certifies."),
    }
    print(json.dumps(result, indent=2, default=str))
    return 1 if verdict == "REJECT" else 0


if __name__ == "__main__":
    sys.exit(main())
