# Equity Scaling — the Variable-Risk System on the Static Floor (2026-07-06)

**Idea (user-directed):** FTMO 2-Step's 10% Maximum Loss is a fixed floor off the *initial* balance, so banked profit is genuine risk capacity — scale risk up as the cushion grows. **Built as `risk.equity_scaling`** (upside mirror of the floor throttle; a CPPI structure), **measured on the certified book** (`runs/screen/scaling-matrix.json`, `harvest-*.json`, `comp-harvest-*.json`). The lockbox is burned, so all measurements are in-sample (2019-09 → 2025-07); the sizing overlay leaves the signal path untouched (QSIM/WFO-CV signal verdicts carry; compliance re-measured here).

## The geometry (what bounds the idea)

1. **The daily 5% line is ALSO fixed dollars of initial.** It does not grow with equity, so compliant dollar risk per trade is capped at ~1.8–2.0× the base dial *forever*. Above ~1.8× equity the multiplier must decay (`max_scale × base/equity`) to hold dollars flat — "risk more as profits grow" is true only in the band between ~+10% and ~+80% equity, and **inverts** beyond it.
2. **Un-capped fixed-fractional (the base book, left to compound without harvest) eventually breaches the dollar daily line on its own**: its worst day is −2.5% of day-open, which at 2.68× equity is already −4.05% of initial, and would breach past ~3.3× equity. Compliance of the base book **assumes harvesting** — measured, not assumed, now.
3. **The ramp may only start above the worst-start excursion** (−9.79% measured): scale up at a peak and the next drawdown arrives at full size. Ramp 0.10→0.20 respects it.
4. Enabling scaling **dollar-anchors the daily brake** (`min(day-open, initial)` reference) — without it, a −3%-of-day-open halt drifts past the venue's fixed $500 line once equity exceeds ~1.67× initial (a latent defect for any no-harvest curve, now fixed).

## Measurements ($10k, certified dial vz1.5/r0.0052, in-sample)

**Full 5.8-yr runs (no harvest)** — the *wrong* lens for a funded account but instructive: scaled-1.8 ≈ base (+0.5 CAGR pt) because above the ~1.8× dollar-cap crossover the scaled book is *smaller* than uncapped fixed-fractional; scaled-1.5 is *worse* than base. The cap costs return exactly where the base book is quietly non-compliant.

**Fresh-start runs from both worst historical peaks** — the regime a funded account actually lives in:

| start | base CAGR | scaled-1.8 CAGR | uplift | scaled worst day ($ of initial) | compliant |
|---|---|---|---|---|---|
| 2022-11-05 | 24.5% | 26.6% | **+2.1 pts** | −3.78% | ✓ |
| 2024-01-08 | 26.5% | 30.3% | **+3.8 pts** | −2.42% | ✓ |

**The deployment recipe — cushion-band harvesting (the decisive comparison, total wealth = final + payouts):**

| posture | total wealth | payouts banked | worst LFI | worst day ($ of initial) |
|---|---|---|---|---|
| harvest to initial (base) | $18,359 | $8,380 | **−8.69% (!)** | −2.98% |
| **harvest above +25% + scaled-1.8** | **$26,857 (+46%)** | $14,375 | **−0.22%** | −4.98% (knife-edge) |
| (reference: no harvest, base) | $26,844 all at risk | $0 | −0.22% | −4.05% |

Three findings worth internalizing:

- **Harvesting to initial — the naive "safe" posture — nearly died on the static line** (−8.69% LFI; the throttle saved it): stripping the cushion re-exposes the 10% floor to an ordinary −12% drawdown. Keeping a working cushion is itself risk management.
- **The cushion-band recipe matches the full-compounding outcome ($26.9k) while banking half of it as secured payouts** — it converts the scaler's uplift into withdrawals instead of exposure.
- **The daily line is the price**: at the +25% ceiling a worst-day cluster consumes $498 of the $500 budget (halt overshoot on 4h-bar granularity). Ceiling +20% (`base_capital: 12000`) is the buffered sibling (~−4.6% worst day) at a small wealth cost. This matches the account owner's standing knife-edge preference; both dials are documented in the config.

## Ship state

`risk.equity_scaling` implemented (config + `LossGuard.risk_scale` + dollar-anchored daily reference + all four call sites incl. narration), covered by unit tests (549-test suite green), **disabled in the shipped config** so the certified baseline stays exactly as validated. At funded deployment: set `equity_scaling.enabled: true` + `auto_withdraw.enabled: true` (`base_capital` 12500 knife-edge / 12000 buffered). Inert until the account is +10% from initial, so it changes nothing during the demo soak's early life or any fresh start.
