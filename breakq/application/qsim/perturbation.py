"""Engine 1 — Parameter Perturbation (the Fragility Scanner / "lucky cell" detector).

An optimized parameter accepted at face value is a landmine: the optimizer may
have parked it on a sharp, isolated *needle* of profitability surrounded by
losses.  A real edge instead sits on a broad *plateau* — small, adversarial
nudges to the knobs barely move the result.

This engine perturbs the tuned parameter vector inside a relative noise envelope
and re-runs the **same** backtest pipeline, two complementary ways:

    * Joint Monte-Carlo: every tuned knob is jittered simultaneously by an
      independent uniform draw in [-noise, +noise].  The distribution of outcomes
      *is* the local geometry of the objective surface.  A plateau keeps a high
      fraction profitable with low dispersion; a needle shatters.
    * Per-parameter 1-D sweeps: each knob is walked across the envelope alone,
      isolating *which* parameter (if any) the strategy is fragile to.

Verdict logic (plateau vs. needle):
    PASS  perturbed runs stay profitable at >= min_pass_rate, the median metric
          holds >= min_median_ratio of baseline, and dispersion (CV) <= max_cv.
    FAIL  most perturbations break (pass_rate < 0.5) or the median collapses
          (< 0.4x baseline): an over-fit needle.
    WARN  in between, or the baseline itself is not profitable (nothing to probe).
"""
from __future__ import annotations

import copy
import logging

import numpy as np

from breakq.shared.config import QSIMPerturbationConfig
from .harness import QSIMHarness, build_strategies, numeric_params
from .result import FAIL, PASS, WARN, EngineReport, skip_report

log = logging.getLogger(__name__)

ENGINE = "Parameter Perturbation"
KEY = "perturbation"


def _apply_overrides(base_cfg_strategies: dict, overrides: dict) -> dict:
    """Deep-copy the strategy config and apply ``{strat: {param: value}}``."""
    out = copy.deepcopy(base_cfg_strategies)
    for strat, params in overrides.items():
        out.setdefault(strat, {}).update(params)
    return out


def _coerce(original, new_value: float):
    """Keep ints integral and clamp every knob to a sane positive domain."""
    if isinstance(original, bool):  # never reached (filtered upstream) but safe
        return original
    if isinstance(original, int):
        return max(1, int(round(new_value)))
    return max(1e-9, float(new_value))


def _perturb_vector(flat: list, deltas: np.ndarray) -> dict:
    """Build a ``{strat: {param: value}}`` override from a flat delta vector."""
    overrides: dict = {}
    for (strat, key, val), d in zip(flat, deltas):
        overrides.setdefault(strat, {})[key] = _coerce(val, val * (1.0 + d))
    return overrides


class ParameterPerturbationEngine:
    def __init__(self, cfg: QSIMPerturbationConfig, seed: int = 7):
        self.cfg = cfg
        self.rng = np.random.default_rng(seed)

    def run(self, harness: QSIMHarness, baseline) -> EngineReport:
        c = self.cfg
        if not c.enabled:
            return skip_report(ENGINE, KEY, "disabled in config")

        params = numeric_params(harness.base_cfg.strategies, allow=c.params or None)
        flat = [(strat, key, val)
                for strat, kv in params.items() for key, val in kv.items()]
        if not flat:
            return skip_report(ENGINE, KEY, "no numeric tunable params to perturb")

        m = c.metric
        base_metric = baseline.metric(m)
        base_profitable = baseline.is_profitable(c.profit_sharpe_floor, c.profit_pf_floor)

        # ── joint Monte-Carlo over the full knob vector ────────────────
        samples: list = []
        for s in range(c.samples):
            deltas = self.rng.uniform(-c.noise, c.noise, size=len(flat))
            overrides = _perturb_vector(flat, deltas)
            cfg_strats = _apply_overrides(harness.base_cfg.strategies, overrides)
            try:
                strategies = build_strategies(cfg_strats)
                res = harness.evaluate(strategies=strategies, label=f"perturb-{s}")
            except Exception as exc:  # noqa: BLE001 - invalid knob combo counts as a break
                log.debug("perturbation sample %d failed to evaluate: %s", s, exc)
                samples.append({"ok": False, "metric": float("nan"),
                                "sharpe": float("-inf"), "pf": 0.0, "trades": 0})
                continue
            samples.append({
                "ok": True,
                "metric": res.metric(m),
                "sharpe": res.sharpe,
                "pf": res.profit_factor,
                "ret": res.total_return,
                "trades": res.n_trades,
                "profitable": res.is_profitable(c.profit_sharpe_floor, c.profit_pf_floor),
            })

        vals = np.array([s["metric"] for s in samples if s["ok"]
                         and np.isfinite(s["metric"])], dtype=float)
        n_ok = len(vals)
        profit_flags = [bool(s.get("profitable")) for s in samples]
        pass_rate = float(np.mean(profit_flags)) if profit_flags else 0.0
        median_val = float(np.median(vals)) if n_ok else float("nan")
        mean_val = float(np.mean(vals)) if n_ok else float("nan")
        std_val = float(np.std(vals)) if n_ok else float("nan")
        median_ratio = (median_val / base_metric) if base_metric > 0 else float("nan")
        cv = (std_val / abs(mean_val)) if n_ok and abs(mean_val) > 1e-9 else float("inf")

        # ── per-parameter 1-D sensitivity sweeps ───────────────────────
        offsets = [o for o in np.linspace(-c.noise, c.noise, c.grid_points) if abs(o) > 1e-9]
        sensitivities: list = []
        for (strat, key, val) in flat:
            scan: list = []
            for off in offsets:
                overrides = {strat: {key: _coerce(val, val * (1.0 + off))}}
                cfg_strats = _apply_overrides(harness.base_cfg.strategies, overrides)
                try:
                    res = harness.evaluate(strategies=build_strategies(cfg_strats),
                                           label=f"{strat}.{key}{off:+.2f}")
                    scan.append((off, res.metric(m), res.profit_factor))
                except Exception as exc:  # noqa: BLE001 - record as broken cell
                    log.debug("1-D sweep %s.%s%+.2f failed: %s", strat, key, off, exc)
                    scan.append((off, float("nan"), 0.0))
            scan_vals = np.array([v for _, v, _ in scan if np.isfinite(v)], dtype=float)
            worst = float(scan_vals.min()) if len(scan_vals) else float("nan")
            # fragility = relative worst-case drop along this single axis
            drop = (base_metric - worst) / abs(base_metric) if base_metric > 0 and np.isfinite(worst) else float("nan")
            sensitivities.append({
                "param": f"{strat}.{key}", "baseline_value": val,
                "worst_metric": round(worst, 4) if np.isfinite(worst) else None,
                "max_drop": round(drop, 4) if np.isfinite(drop) else None,
                "scan": [(round(o, 4), round(v, 4) if np.isfinite(v) else None) for o, v, _ in scan],
            })
        sensitivities.sort(key=lambda d: (d["max_drop"] is None, -(d["max_drop"] or 0.0)))

        # ── verdict ────────────────────────────────────────────────────
        reasons: list = []
        if not base_profitable:
            verdict = WARN
            reasons.append("baseline is not profitable at the configured floors; "
                           "plateau geometry is undefined")
        elif (pass_rate >= c.min_pass_rate
              and (np.isnan(median_ratio) or median_ratio >= c.min_median_ratio)
              and cv <= c.max_cv):
            verdict = PASS
            reasons.append(
                f"robust plateau: {pass_rate*100:.0f}% of perturbations profitable, "
                f"median {m} holds {median_ratio*100:.0f}% of baseline, CV {cv:.2f}"
            )
        elif pass_rate < 0.5 or (np.isfinite(median_ratio) and median_ratio < 0.4):
            verdict = FAIL
            reasons.append(
                f"over-fit needle: only {pass_rate*100:.0f}% of perturbations profitable, "
                f"median {m} {median_ratio*100:.0f}% of baseline"
            )
        else:
            verdict = WARN
            reasons.append(
                f"borderline: {pass_rate*100:.0f}% profitable, median ratio {median_ratio:.2f}, "
                f"CV {cv:.2f}"
            )
        if sensitivities and sensitivities[0]["max_drop"] is not None:
            top = sensitivities[0]
            reasons.append(f"most sensitive knob: {top['param']} "
                           f"(worst-case {m} drop {top['max_drop']*100:.0f}%)")

        score = round(
            0.55 * pass_rate
            + 0.30 * (min(1.0, median_ratio) if np.isfinite(median_ratio) else 0.0)
            + 0.15 * max(0.0, 1.0 - min(cv, 2.0) / 2.0),
            4,
        )

        metrics = {
            "metric": m,
            "baseline": round(base_metric, 4),
            "noise": c.noise,
            "samples": c.samples,
            "n_evaluable": n_ok,
            "pass_rate": round(pass_rate, 4),
            "median_ratio": round(median_ratio, 4) if np.isfinite(median_ratio) else None,
            "median_metric": round(median_val, 4) if np.isfinite(median_val) else None,
            "cv": round(cv, 4) if np.isfinite(cv) else None,
            "n_params": len(flat),
            "most_sensitive": sensitivities[0]["param"] if sensitivities else None,
        }
        headline = (
            f"+/-{c.noise*100:.0f}% noise: {pass_rate*100:.0f}% profitable, "
            f"median {m} {median_ratio*100:.0f}% of base, CV {cv:.2f}"
            if np.isfinite(median_ratio) else
            f"+/-{c.noise*100:.0f}% noise: {pass_rate*100:.0f}% of perturbations profitable"
        )
        return EngineReport(
            ENGINE, KEY, verdict, score, headline,
            metrics=metrics,
            details={
                "params": params,
                "samples": samples,
                "sensitivities": sensitivities,
            },
            reasons=reasons,
        )
