# Portfolio Specification — Zero-Inheritance FTMO Campaign (Final Deliverable)

> **2026-07-06 v2 addendum — the per-family research campaign added a second leg.**
> The dedicated follow-on campaign (`10-family-research.md`) validated a **Family-E
> weekly opening-range-breakout leg** and assembled the **v2 book**
> (`config/portfolio-v2-hybrid-live.yaml`): Leg A unchanged + Leg E (weekly ORB,
> `range_bars 4 / vol_z ≥ 2.0 / EMA-200-aligned`, risk-capped at 0.4× via the new
> `risk.strategy_risk_scale`), joint knife-edge **r 0.0056**, same guard/universe/feed.
> In-sample: **CAGR 21.0% · Sharpe 1.92 · Sortino 2.35 · PF 1.63 · ~124 trades/yr ·
> worst day −2.74% · zero breach days (4 anchors) · worst-start LFI −1.9%** — better
> than Leg-A-only on every axis. Held-out-year preview: +20.6% / Sharpe 1.42 / 150
> trades-yr vs v1's +16.5% / 1.27 / 117. E's leg holdout formally FAILED its ratio
> floors (PF 1.11 / Sharpe 0.42 — the same weak-year shape as v1's lockbox), so **v2
> carries the same demo-soak gate as v1**; preflight READY (magic 990908). Full verdict
> trail incl. the registered corr-criterion deviation: `10-family-research.md`.
> Families C/D: measured dead (parked; C Round-2 registered). Family B: validated
> standalone but failed the synergy gate — not in the book.

**Campaign:** 2026-07-05 → 2026-07-06 · **Config:** `config/portfolio-hybrid-live.yaml` · **Account basis:** $10,000 FTMO **2-Step Swing** (the only variant permitting overnight/weekend holds — verified from FTMO's published rules, `02-ftmo-rulebook.md`).

Every number below traces to a fresh campaign artifact (censuses `01/03`, cost model `04`, screen `05`, frontier `06`, lockbox `07`, tuning/sizing under `runs/screen/`). No prior repo result was inherited.

---

## 1. The portfolio

The campaign pre-registered five orthogonal strategy families and screened them across six asset classes × three timeframes × two signal feeds (100 cells, honest venue costs). **One leg earned certification; four families and five asset classes were measured dead** (§4). The deliverable is therefore a single-leg book — a deliberate, evidence-forced outcome, not a design preference: on this venue's tradeable universe, diversification-by-mechanism failed validation, and the diversification the book does carry is cross-sectional (12 instruments), directional (long + short), and regime-based (the trend filter + calm-regime governor).

### Leg A — Tight-base range-expansion continuation (long/short)

| Dimension | Specification |
|---|---|
| Asset class / pairs | FTMO crypto CFDs, the 12 most liquid by measured spread: **BTCUSD, BNBUSD, AAVUSD, LNKUSD, ETHUSD, SOLUSD, UNIUSD, ICPUSD, XLMUSD, DASHUSD, FETUSD, IMXUSD** |
| Signal feed | **binance USD-M perpetual klines** via `scan.symbol_map` (hybrid architecture; execution on FTMO/MT5). Measured, not assumed: window-matched walk-forward gives binance ~2× the venue feed's OOS Sharpe (1.94 vs 0.95). Bar-close signals, multi-day holds — no quote-feed latency arbitrage. |
| Timeframe | **4h** (1h/2h/1d all failed validation — §4) |
| **Entry (long)** | First close above the prior **20-bar Donchian high** (channel shifted one bar; only the first bar of a run fires), with **volume z-score ≥ 1.5** (50-bar), **ADX(14) ≥ 18** or ≥ 13 and rising over 3 bars, close **above the EMA-200**, and pre-breakout channel width **≤ 3.5 ATR(14)** (the tight-base gate — the load-bearing quality lever: it turns a PF-1.12 screen cell into an OOS-Sharpe-1.94 INSTITUTIONAL plateau). Short is the exact mirror below the channel low / EMA-200. |
| **Exit structure** | Stop **2.0 × ATR(14)** from entry. **TP1: bank 50% at 2R** and ratchet the stop to breakeven. **Final target 4R** on the remainder. **Chandelier trail 2.5 × ATR** (active after TP1). Live-faithful on FTMO's hedging accounts via the by-price TP1 bank (taker fill on the banked half, bounded by the ~4 bps measured spread). |
| **Risk management** | **`risk_per_trade` 0.0052** (fixed-fractional, ATR-stop-based; the measured knife-edge — §3), max 6 concurrent positions, correlation-aware heat governor **H = √(w′Cw) ≤ 0.0173** (3.33 × r) with a rolling realized-loss entry pause (5 × r over 42 bars), gross exposure ≤ 2×, leverage 2×. |
| **Mechanical FTMO guard** | Two-stage daily brake on the broker's **real equity**, evaluated every 60 s: **−2% intraday → no new entries today; −3% → flatten everything + halt the day.** Responsive floor throttle de-risks size *and* heat linearly from −3% loss-from-initial toward the −9% floor (min scale 0.10); static floor −9.3% = flatten + permanent stop, inside FTMO's 10% line even with one-bar overshoot. |
| Expected frequency | **~93 trades/yr** backtested (~117/yr realized in the holdout year) |

## 2. Certified performance (in-sample 2019-09 → 2025-07, all measured costs, $10k basis)

CAGR **18.5%** · Sharpe **1.83** · Sortino **2.10** · PF **1.65** · win rate **47%** · avg R **+0.36** · maxDD **−9.8%** · avg hold ~4.3 days · 543 trades.

**Validation:** Robustness Framework **CERTIFIED 84.16** — QSIM **IMMUNE 95** (perturbation plateau, walk-forward, leave-one-out, significance), MOFP ACCEPTABLE 61/C, WFO-CV **INSTITUTIONAL_GRADE 96** (`runs/20260706T051414Z`).

**FTMO compliance (the 2-Step Swing spec):** worst day **−2.50%** with **zero breach days** at all four day-anchors (UTC+0/+1/+2/+3) over the full history; loss-from-initial **−0.22%**; worst-start stress (fresh account funded at the 2022-11 pre-drawdown peak): LFI **−9.79%**, zero daily breaches — the knife-edge the user selected (r 0.0054 breaches the 10% line). Dial fallbacks in `06-frontier.md`.

## 3. Sizing frontier & the ~400 trades/yr target

The **10% static line through a worst-start** is the binding wall (not the daily 5% line — the two-stage brake keeps worst days ≤ −3.1% at every tested dial). The certified frontier tops out at **~93 trades/yr**; the ~400/yr target is **not reachable at professional KPI floors** — every measured frequency route (other families, other classes, faster timeframes, looser gates) failed validation with artifacts on record. Full table + dead-end ledger: `06-frontier.md`.

## 4. What was measured dead (the campaign's negative results)

- **Families B–E** (compression→expansion, ts-momentum, snap-back, session-ORB): no advancing cell in any of 100 (family × class × timeframe × feed) screen cells at pre-registered defaults.
- **Non-crypto classes** (forex, exotics, indices, metals, energy, ags): PF 0.53–1.11, negative Sharpe after measured spreads/swap/commissions — every family, every timeframe.
- **Timeframes:** 1h fails everywhere; 2h WEAK even wall-clock-matched (OOS 0.62); 1d collapses out-of-sample (WFE 0.05 — its strong full-history PF was a 2011-2017 artifact).
- **The venue's own signal feed:** half the OOS edge of the binance feed at identical params/window.

## 5. Lockbox verdict (single-shot holdout, reported unedited)

Window **2025-07-01 → 2026-07-06** (never touched by any campaign decision): return **+16.45%** (CAGR 16.2%, vs 18.5% in-sample) · 119 trades (~117/yr) · maxDD −7.05% · **compliance perfect** (worst day −2.42%, zero breaches, LFI −0.79%) · Sharpe 1.27 · Sortino 1.83 · PF 1.40.

**Formal verdict vs the pre-registered floors: FAIL** (Sharpe/PF/Sortino under 1.5/1.5/2.0; compliance floors passed). Per the pre-registration, no re-tuning followed this result. Statistical context (reporting, not iteration): at ~1 year the sampling std of an annualized Sharpe estimate is ≈1.0, so a true-Sharpe-1.8 process shows a sub-1.5 year with ~35–40% probability — the holdout is *consistent with* the certified edge (positive, compliant, frequency on target) while failing to *prove* the ratio floors at this sample size.

## 6. Deployment recommendation

Because the lockbox missed the ratio floors, the ladder is gated conservatively:

1. **Now:** dry-run (`breakq live --config config/portfolio-hybrid-live.yaml`) — in-memory, no orders.
2. **Demo soak (required):** `--live --testnet` on FTMO-Demo for ≥ 1 signal-rich month; preflight is already **READY** (12/12 symbols warm via the hybrid feed, basis ≤ 9 bps, guard inside the lines).
3. **Funded/challenge only after the soak**, and only with the knife-edge posture re-confirmed (or the buffered r 0.005 / quality vz 2.0 fallbacks from `06-frontier.md`). Requires `--live --mainnet --confirm-live` + `live.confirm_live: true` — three independent locks.
4. On a funded account: **harvest payouts** to keep equity near initial (both FTMO lines are static dollar lines; the guard's anchors match them exactly when equity ≈ initial), and expect ≤ 2,000 server requests/day by design.

**Operational dependencies:** MT5 terminal logged into the (Swing) account with Algo Trading enabled; internet to fapi.binance.com (cycle fails safe without it — server-side stops + final TPs keep protecting the book); `scripts/ftmo_preflight.py` green before any live mode.
