# Portfolio Campaign — Pre-Registration Document

**Registered:** 2026-07-05, before any strategy backtest of this campaign was run.
**Mandate:** build an integrated, FTMO-compliant portfolio of strategies under a **zero-inheritance rule** — no prior empirical result, legacy backtest, or historical bias of this repository informs any decision below. Every empirical claim in the campaign's deliverables must trace to a run executed *after* this document was committed.

Standing decisions by the account owner: **quality-first** (the deliverable is the maximum-frequency portfolio that holds the KPI floors below; ~400 trades/yr is a target to be discovered, reported via a frequency-vs-KPI frontier) and **knife-edge daily sizing** (the combined book is sized to the edge of the daily loss line, accepting minimal buffer).

## 1. Zero-inheritance rules of engagement

1. The BreakQ engine, its validation stack (QSIM, MOFP, WFO-CV, Robustness Framework), the closed-loop optimizer skills, the hybrid `scan.symbol_map` capability, the loss guard, and the portfolio governor are **instruments**: they mechanically enforce causality (no-lookahead) and anti-overfitting. They are never cited as evidence.
2. No legacy config file is copied as a starting point. No previously deleted strategy code is restored from git history. New strategy legs are new code.
3. The one existing registered strategy class (`breakout`, a canonical Donchian range-expansion implementation) may be used as the **implementation vehicle** for Family A below, because the mechanism is textbook-canonical — but *every* parameter it runs with in this campaign is pre-registered in §4 or swept inside the registered Phase-2 budget. Its shipped defaults and any tuned values from prior work are not used as anchors.
4. Venue facts (tradeable instruments, contract specs, swap/commission/spread, history depth) and the FTMO rulebook are measured/verified fresh in Phase 0 and cited from the census artifacts only.

## 2. Lockbox holdout (fixed now, opened once)

- **Lockbox window:** 2025-07-01 00:00 UTC → present.
- **In-sample window:** each series' measured start → 2025-06-30 23:59 UTC. Every Phase 1–3 run passes `--end 2025-07-01`.
- The lockbox is evaluated **exactly once**, in Phase 4, on the final assembled portfolio at its final sizing. Pass/fail is judged against §3 and reported unedited. No parameter, gate, weight, or sizing decision may be revisited after the lockbox is opened. If the lockbox fails, the campaign reports the failure and stops — it does not iterate.

## 3. KPI floors and compliance spec (fixed now)

**Assembled-book floors (in-sample, all costs charged):**

| Metric | Floor |
|---|---|
| Sharpe (annualized, daily equity) | ≥ 1.5 |
| Profit factor | ≥ 1.5 |
| Sortino | ≥ 2.0 |
| Win rate | judged only against the R-structure (a let-run book at 35–50% WR is healthy; a fixed-target book must clear its breakeven WR with margin ≥ 10 pts) |
| Trades/yr | maximized subject to the above (target ~400; frontier reported) |
| FTMO daily line | **zero** breach days over full in-sample history AND all worst-start stresses, at the shipped dial |
| FTMO total line | loss-from-initial inside the line everywhere, including worst-start stresses |
| Validation | QSIM **IMMUNE** + Robustness Framework ≥ **ROBUST** for the assembled book |

**Per-leg admission:** a leg enters assembly only at micro-validator PASS, or WARN with an explicit risk cap (≤ 25% of the book's daily-loss budget) and a demo-soak condition attached in the deliverable.

**Compliance measurement spec** (encoded from the Phase-0 rulebook verification; numbers below are placeholders until verified, the *method* is fixed now): daily loss measured on account equity (closed + open PnL) vs the day-anchor balance/equity per FTMO's definition, day boundary at FTMO's server midnight (sensitivity check: UTC and server-midnight re-groupings must both show zero breaches); total loss measured from initial balance (static line). **Worst-start stresses:** re-run the final book with the account (re)starting at each of the three worst in-sample equity peaks; loss lines re-anchored to those starts.

## 4. Strategy families (ex-ante specs — written before any data contact)

Shared vocabulary: every family emits the engine's scoring components (trend/velocity/volume/quality/structure); entries fill next-bar-open with adverse slippage; stops are ATR-based; sizing is fixed-fractional risk per trade. Exit structure is config-level in the engine, so each family pre-registers its own exit structure and assembly groups legs by exit compatibility (§7).

### Family A — Trend continuation via range expansion
- **Hypothesis:** after a consolidation, the first close beyond the prior N-bar extreme marks initiative flow with positive autocorrelation of returns over days; participation (volume surge) and an emerging directional regime raise the conditional expectancy.
- **Entry:** first close beyond the prior 20-bar high/low (channel shifted one bar; first bar of a run only), volume z-score ≥ 1.0, directional regime established-or-strengthening (ADX-family gate), optional EMA-200 alignment (registered ON).
- **Exit/risk:** stop 2.0×ATR(14); let-run structure — TP1 banks 50% at 2R + move to breakeven, final target 4R, chandelier trail 2.5×ATR.
- **Regime map:** earns in trending/expansion regimes; bleeds in chop. Expected frequency: low-to-mid tens of trades/yr per ~10-symbol universe on 4h; scales up on 1h.
- **Implementation:** existing `breakout` class as vehicle, all parameters set explicitly per this spec.

### Family B — Volatility compression → expansion
- **Hypothesis:** when realized volatility compresses far below its recent norm (Bollinger width inside Keltner width — the canonical squeeze), the subsequent expansion is directional and tradable at the release bar.
- **Entry:** squeeze state = BB(20, 2.0) fully inside KC(20, 1.5) for ≥ 3 bars; fire on the first close outside the 10-bar Donchian extreme *while or immediately after* the squeeze releases; direction = side of the break.
- **Exit/risk:** stop 2.0×ATR(14); let-run — TP1 50% at 2R + breakeven, final 4R, trail 2.5×ATR (exit-compatible with Family A).
- **Regime map:** earns at chop→trend transitions; orthogonal trigger geometry to A (A needs a prior channel extreme; B needs a compression state). Expected frequency: similar order to A.
- **Implementation:** new `Strategy` subclass.

### Family C — Time-series momentum with cross-sectional tilt
- **Hypothesis:** medium-horizon risk-adjusted momentum (≈ 63-bar velocity) persists; conditioning on an established regime filters false persistence. Cross-sectional strength (relative rank across the universe) tilts capital toward the strongest names via the scoring layer's `rs` weight — the architecture's native cross-sectional channel.
- **Entry:** 63-bar risk-adjusted velocity crosses above +0.75 (long) / below −0.75 (short) with ADX ≥ 20 and EMA-200 alignment; first bar of the crossing only.
- **Exit/risk:** stop 2.5×ATR(14); no TP1; final target 5R; trail 3.0×ATR (a looser, longer-hold structure — its own exit group).
- **Regime map:** earns in sustained trends; the slowest family; complements A/B by holding through what they re-trigger on. Expected frequency: low tens/yr per universe on 4h.
- **Implementation:** new `Strategy` subclass; `score_weights.rs > 0` in its configs.

### Family D — Overextension mean-reversion (snap-back)
- **Hypothesis:** in a *non-trending* regime, statistically extreme extension from the local mean reverts; the edge is structurally inverse to A/B (it monetizes the chop that bleeds them).
- **Entry:** close beyond 2.5σ Bollinger(20) **and** stretch from EMA-20 ≥ 2.0×ATR(14) **and** RSI(14) ≥ 75 (short) / ≤ 25 (long), gated by ADX(14) < 25; fade toward the mean; first bar of the condition only.
- **Exit/risk:** stop 1.5×ATR beyond the extreme; fixed target at the EMA-20 (mean) — no trail, no TP1 (its own exit group; breakeven WR by R-structure ≈ 45–55%, so its WR floor is ≥ 60%).
- **Regime map:** earns in range/chop; expected to anti-correlate with A/B daily PnL — the main diversification candidate. Expected frequency: mid tens to low hundreds/yr per universe on 4h/1h.
- **Implementation:** new `Strategy` subclass.

### Family E — Session/calendar structure
- **Hypothesis:** venue session boundaries impose repeatable liquidity/flow structure: (E-i) on session-structured assets (indices, FX, metals), the break of the first-hours opening range continues intraday (ORB); (E-ii) on 24/7 crypto, the week boundary (Monday open vs the weekend range) plays the same role.
- **Entry:** range = first 2 bars of the session/week; enter on the first close beyond that range during the same session/week; volume z ≥ 0.5.
- **Exit/risk:** stop 1.5×ATR; fixed target 2R; flat by session close (time-stop) where sessions exist; no trail.
- **Regime map:** frequency-dense, highest data-mining risk ⇒ strictest bar: admitted only at micro-validator PASS (WARN insufficient), and only risk-capped (≤ 15% of the daily budget). Expected frequency: hundreds/yr if it survives — the main frequency candidate.
- **Implementation:** new `Strategy` subclass (causal session bookkeeping from bar timestamps only).

## 5. Phase-2 coarse feasibility screen (thresholds fixed now)

Grid: (family × asset class × timeframe {1h, 4h, 1d} × feed per §6), **default parameters exactly as registered in §4, no tuning**, in-sample only, measured costs from the Phase-0 census charged in full.

A cell **advances** iff all of: net PnL > 0 · PF ≥ 1.15 · trades ≥ 40 · Sharpe ≥ 0.4. Everything else is dropped and logged. 2h enters only in Phase-2 tuning as a neighbor of a surviving 1h/4h cell.

**Tuning budgets (fixed):** per surviving family ≤ 40 explorer grid cells + ≤ 6 micro-validator feedback iterations; every trial recorded in the optimizer ledger. A family that cannot reach PASS/WARN inside its budget is dead — documented, not extended.

## 6. Universe, feeds, timeframes

- **Universe:** every FTMO-tradeable instrument from the Phase-0 census, grouped by class (crypto CFDs, FX, indices, metals, energy, ags). Per-class screen universes = the most liquid ~8–12 symbols by census spread/volume figures.
- **Feeds:** the venue MT5 feed is always a candidate; `binance_futures` is a candidate signal feed for crypto (execution stays on FTMO via `scan.symbol_map`); `yahoo` is a fallback signal feed for indices/metals if venue depth is insufficient. **Feed choice per class is decided by the Phase-2 screen, not assumed.** Hybrid pairings are bar-close signal generation with multi-day/-hour holds — no quote-feed latency arbitrage.
- **History:** each (class × timeframe × feed) uses its full measured depth (census), minus the lockbox.

## 7. Assembly, synergy, sizing (methodology fixed now)

1. **Synergy gate:** a validated leg earns a book slot only if adding it improves the combined in-sample book — CAGR/Sharpe up at equal-or-better worst-day, or trades/yr up at equal KPIs — **and** its daily-PnL correlation to the existing book is < 0.5. Standalone quality does not qualify a leg.
2. **Grouping:** legs sharing timeframe + feed + exit structure combine into one config (native multi-strategy); other legs run as separate processes with distinct `mt5_magic` on the one account (flatten/reconcile scope isolation verified in code before wiring).
3. **Joint sizing frontier (knife-edge):** sweep the common risk dial on the *merged* daily-PnL distribution (server-day anchored, across all processes); ship the last dial with zero daily breaches in-sample **and** in all worst-start stresses. Per-leg caps from §3/§4 bind before the common dial. Governor heat cap re-derived at ~3–4× the shipped per-trade risk (swept, not assumed).
4. **Mechanical guard:** `risk.daily_brake` two-stage (soft entry-cutoff + hard flatten) + floor throttle, tuned fresh on the assembled book so the guard is an *enforcer* of §3's compliance spec, sized inside the FTMO lines to absorb one-bar overshoot.

## 8. Addendum — screen operationalization (registered 2026-07-05, before any screen run)

Engine-level translations of §4, fixed before the first Phase-2 backtest:

- **Score gate at the screen:** `risk.min_score: 0` — the screen measures the raw mechanism; the composite-score gate is a tuning lever inside the Phase-2 budget, not a screen input.
- **Screen risk scaffold (identical across cells so cells compare):** `risk_per_trade 0.01`, `max_open_positions 6`, `allow_short true`, governor off (`max_portfolio_heat 0`), no daily brake (compliance sizing happens at assembly, §7).
- **Exit-structure translations** (the simulator arms TP1 at `targets[0]`; `tp1_fraction 1.0` = full fixed-target exit; the chandelier trail activates only after `targets[0]` is touched; `trail_atr_mult 0` is NOT a disable and must never be used):
  - **A / B:** `stop_atr_mult 2.0`, `targets [2.0, 3.0, 4.0]`, `tp1_fraction 0.5`, `breakeven_after_tp1 true`, `trail_atr_mult 2.5`, `exit_at_final_target true`.
  - **C:** `stop_atr_mult 2.5`, `targets [2.5, 3.5, 5.0]`, `tp1_fraction 0.0` (no scale-out; touching 2.5R arms breakeven+trail — the "activation by price" translation of "no TP1"), `breakeven_after_tp1 true`, `trail_atr_mult 3.0`, `exit_at_final_target true`.
  - **D:** `stop_atr_mult 1.5`, `targets [1.35, 1.35]` (the ≈2.0-ATR stretch back to the mean ≈ 1.35R), `tp1_fraction 1.0` (full exit at the mean), `breakeven_after_tp1 false`, `trail_atr_mult 99.0` (inert).
  - **E:** `stop_atr_mult 1.5`, `targets [2.0, 2.0]`, `tp1_fraction 1.0`, `breakeven_after_tp1 false`, `trail_atr_mult 99.0` (inert). Family E runs `session: "week"` on 24/7 crypto and `session: "day"` on session-structured classes.
- **Family A vehicle params:** `breakout: {lookback 20, vol_z_min 1.0, adx_min 18, use_trend_filter true, max_width_atr 99.0}` (the base-width gate neutral at the screen — a §5 tuning lever only).
- **Costs:** every cell charges the Phase-0 measured cost model (venue swap via `execution.futures.swap_annual_pct`, per-class commission_bps, slippage from measured spreads), `futures.enabled true`, `leverage 2`.
- **Windows:** every cell passes `--end 2025-07-01` (§2); per-TF fetch depth = the measured census depth.

## 9. Addendum — tuning-stage interpretation (registered 2026-07-06, after the screen ran, BEFORE any tuning run)

§5's budget is **per family**; a family earns its tuning budget when **any** screen cell advances. The budget may be spent in the advancing cell's **neighborhood**: adjacent timeframes (incl. 2h, per §5), either feed, and the §4/§5 quality levers (family params, `min_score`, exit-structure variants) — **within the same asset class only**. A class where the family advanced nowhere is dead for that family; a family with no advancing cell anywhere is dead outright (documented, not extended). Timeframe/feed are cell coordinates the explorer may move along exactly like parameters; new asset classes and new families are not.

## 10. Deliverables (unchanged from the approved plan)

Portfolio specification document (per-strategy pairs/timeframe/entry/exit/risk with exact certified parameters) · frequency-vs-KPI frontier table · fresh `config/portfolio-*.yaml` live configs, `ftmo_preflight` READY · lockbox verdict, unedited · CLAUDE.md + memory updates.
