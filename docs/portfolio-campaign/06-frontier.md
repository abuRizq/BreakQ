# Frequency-vs-KPI Frontier (Phase 3)

> **2026-07-06 update — the per-family research campaign moved the frontier.**
> The Family-E weekly-ORB leg (`docs/portfolio-campaign/10-family-research.md`) was
> validated and admitted risk-capped: the **v2 book**
> (`config/portfolio-v2-hybrid-live.yaml`, A + E at joint knife-edge r 0.0056) delivers
> **~124 trades/yr at CAGR 21.0% / Sharpe 1.92 / Sortino 2.35 / PF 1.63 / worst day
> −2.74% / zero breach days** — more frequency at *better* KPIs than every row below
> (v1's frontier was ~93/yr at 18.5%/1.83). E-leg holdout formally failed its ratio
> floors (weak year, same shape as v1's lockbox) ⇒ v2 sits behind the same demo-soak
> gate. Families C/D measured dead (C Round-2 registered), B validated-but-synergy-failed.
> The rows below are the v1 (breakout-only) frontier, kept for the record.

**All rows:** assembled book (governor + two-stage daily brake + floor throttle active), in-sample 2019-09 → 2025-07-01 (lockbox untouched), full measured costs (−30%/yr swap, 3.25 bps/side commission, 4 bps slippage, TCA off / futures margin on, 2× leverage), $10k basis, harvest-aware compliance at four day-anchors + worst-start stresses. Source: `runs/screen/sizing-frontier.json` + the r-probes.

**Pre-registered floors:** Sharpe ≥ 1.5 · PF ≥ 1.5 · Sortino ≥ 2.0 · zero daily-line breaches · LFI inside 10% incl. worst starts.

## The compliant frontier (10% static line binds via worst-start; r = per-trade risk)

| dial | trades/yr | CAGR | Sharpe | Sortino | PF | maxDD | worst day | stress LFI | floors | compliant |
|---|---|---|---|---|---|---|---|---|---|---|
| vz1.0 r0.005 | ~111 | 16.3% | 1.58 | 1.85 | 1.46 | −8.9% | −2.25% | −8.92% | **✗** (PF, Sortino) | ✓ |
| **vz1.5 r0.0052 — SHIPPED** | **~93** | **18.5%** | **1.83** | **2.10** | **1.65** | **−9.8%** | **−2.50%** | **−9.79%** | **✓ all** | **✓ (knife-edge: 0.21% buffer)** |
| vz1.5 r0.005 (buffered) | ~93 | 17.8% | 1.83 | 2.10 | 1.65 | −9.4% | −2.40% | −9.42% | ✓ all | ✓ |
| vz2.0 r0.005 (quality) | ~81 | 17.4% | 1.91 | 2.16 | 1.80 | −8.4% | −2.40% | −8.42% | ✓ all | ✓ |
| vz1.5 r0.0054 | ~93 | ~19% | 1.83 | 2.10 | 1.65 | −10.2% | −2.59% | **−10.15% BREACH** | ✓ | **✗** |
| vz1.5 r0.006 | ~93 | 20.7% | 1.77 | 2.02 | 1.62 | −11.2% | −2.88% | **−11.24% BREACH** | ✓ | ✗ |
| vz1.5 r0.007 | ~93 | 24.6% | 1.78 | 2.03 | 1.63 | −13.0% | −3.06% | **−13.04% BREACH** | ✓ | ✗ |

Two structural facts the sweep measured:

1. **The daily 5% line is not the wall at compliant sizing.** With the two-stage brake (−2% entry cutoff, −3% flatten), worst days sit at −2.2…−3.1% with zero breach days at every anchor. **The 10% static line through a worst-start (a fresh account funded at the 2022-11 pre-drawdown peak) is what binds** — it caps r at 0.0052.
2. **Frequency and floor-quality trade against each other on one leg.** Loosening the volume gate to vz1.0 buys +18 trades/yr but drops PF to 1.46 and Sortino to 1.85 — below floors. vz1.5 is the max-frequency floor-compliant point.

## The honest answer to the ~400 trades/yr target

**Not reachable at professional KPI floors on the measured evidence.** The certified book delivers **~93 trades/yr**. Every measured route to higher frequency died validation in this campaign, each with a recorded artifact:

- **Other strategy families** (compression→expansion, ts-momentum, snap-back, session-ORB): no advancing cell in any (class × timeframe × feed) — 100-cell screen, `05-screen-results.jsonl`.
- **Other asset classes** (forex, indices, metals, energy, ags): PF 0.53–1.11 with negative Sharpe after measured costs, every family, every timeframe.
- **Faster timeframes:** 1h fails everywhere (crypto A: PF 1.00); 2h is WEAK even wall-clock-matched (OOS Sharpe 0.62 vs 4h's 1.94); 1d collapses out-of-sample (WFE 0.05).
- **Looser gates:** vz1.0 (+18/yr) already breaks the PF/Sortino floors; the volume gate is load-bearing.

Under the quality-first decision, ~93/yr at Sharpe 1.83 / PF 1.65 / Sortino 2.10 / zero breach days **is the frontier**. Reaching ~400/yr would require accepting sub-floor per-trade economics (measured: PF → ~1.0–1.46 as frequency rises) — the definition of paying for turnover with edge.

## Dial fallbacks (documented per the knife-edge decision)

- **Buffered:** `risk_per_trade: 0.005` — same KPIs, stress LFI −9.42% (0.58% buffer), CAGR 17.8%.
- **Quality:** `strategies.breakout.vol_z_min: 2.0` at r 0.005 — Sharpe 1.91/PF 1.80, ~81 trades/yr, stress LFI −8.42%.
