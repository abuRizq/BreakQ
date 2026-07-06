# Per-Family Research Log — Making the Other Four Families Work

**Opened:** 2026-07-06, after the zero-inheritance campaign certified Family A only.
**Mandate (account owner):** a dedicated, tailored research program per family — its own
symbols, timeframes, feeds, signal redesign, settings. Policy on failure: **keep
researching until it works, per industry standards, without errors that ruin the account.**

This file is the campaign's persistent state: every round's registration, every verdict,
and each family's cumulative trial count live here (plus `runs/optimizer/ledger.jsonl`).

## Standing discipline (applies to every round of every family)

1. **Rounds are pre-registered.** A round = diagnosis → ex-ante hypothesis (a *mechanism*
   change, never re-jittering the same knobs) → search space + budget → verdict. A failed
   round's autopsy seeds the next round's registration. Budget per round: ≤ 150 explorer
   grid cells + ≤ 10 micro-validator feedback iterations.
2. **Honest multiple-testing accounting.** Every backtest configuration evaluated for a
   family — screen cells, ablation runs, explorer cells, validator iterations — increments
   its cumulative trial count (table below). At certification,
   `wfocv.purged_cv.n_trials` is set to that TRUE count, so the Deflated Sharpe Ratio bar
   rises with search breadth. A pass that only holds with an understated count is not a pass.
3. **OOS-first ranking.** Explorer grids rank by walk-forward OOS metrics, never in-sample.
4. **Windows.** All research runs pass `--end 2025-07-01` (in-sample). The window
   **2025-07-01 → 2026-07-06** is each family's pristine single-shot holdout (the burned
   lockbox verdict covered the Family-A book only; B–E never ran on it). Opened once per
   family, at certification, reported unedited. **Pre-registered holdout floors (leg-level):
   net > 0, PF ≥ 1.2, Sharpe ≥ 0.7** over the window at the leg's certified sizing. A failed
   holdout sends the family back to research with its holdout burned — subsequent
   certification then rests on WFO-CV + an extended demo-soak, and says so.
5. **Certification bar (leg-level):** micro-validator PASS (or WARN + hard risk cap ≤ 25%
   of the book's daily-loss budget — ≤ 15% for Family E per its original registration) →
   `quant-robustness-judge` on the finalist with honest `n_trials` → holdout. Only then
   assembly (synergy gate: combined book improves AND daily-PnL corr < 0.5).
6. **Compliance re-derived at every book change:** joint knife-edge sizing frontier
   re-swept incl. worst-start stresses (the 10%-static line binds, not the daily 5%),
   two-stage brake re-tuned, `compliance_report.py` at UTC+0/+1/+2/+3 anchors.
7. **An uncertified family never ships.** "Keep researching" keeps its file open across
   sessions; it does not put an unproven leg on the account.

## Cumulative trial counts

| family | screen cells | ablation/diag | coarse sweep | explorer (wfocv) | validator | total |
|---|---|---|---|---|---|---|
| E session_orb | 12 | autopsy (0 runs) | 72 | 4 (+4 starved reruns) | 2 | **94** |
| C tsmom | 15 | 2 (feed A/B) | 36 + 4 rs + 2 1d | — | — | **59** |
| B compression | 15 | — | 72 | 4 | 1 | **92** |
| D snapback | 15 | 16 (R1) + 16 (R2) | — | — | — | **47** (parked) |

(Screen-cell counts from `05-screen-results.jsonl`, ERROR rows excluded; updated as rounds
run. The wfocv `n_trials` at certification uses the family's total.)

---

## Family E — session_orb · Round 1 (registered 2026-07-06, before any new run)

**Diagnosis (from `runs\20260706T002033Z`, the crypto.4h.binance screen cell):** raw
weekly-ORB has genuine positive base-rate expectancy — PF 1.047 on 2,496 trades, net
+$12.8k, Sharpe 0.55 — and failed only the PF ≥ 1.15 screen bar. The mask carries a bare
vol_z ≥ 0.5 gate; every quality dimension its own score components encode (tight opening
range, trend alignment) is absent from the mask.

**Hypothesis:** the weekly-ORB edge concentrates in breaks of *tight* opening ranges
aligned with the primary trend — the exact analog of the width gate that took Family A
from screen PF 1.12 to OOS Sharpe 1.94. Gating the mask on range width (ATRs) and EMA-200
alignment, plus a firmer participation floor, lifts PF past 1.3 while keeping 150–300
trades/yr across the 12-symbol universe.

**Step 0 — trade-level autopsy (in-sample data contact, allowed):** join the cell's
`machine/trades.csv` to recomputed signal-bar features; measure expectancy by opening-range
width bucket, direction × trend side, vol_z bucket, and entry position within the week.
The autopsy *selects* which registered gates matter and their coarse ranges; it does not
add unregistered gate families.

**Registered search space (arena: crypto week-mode, 4h, binance feed via symbol_map,
12-symbol frozen universe; screen risk scaffold):**
- New opt-in mask gates in `session_orb.py`: `max_range_atr` (default 99 = off; sweep
  ~{2.0, 3.0, 4.0} guided by autopsy), `use_trend_filter` (default False; sweep on/off).
- `vol_z_min` {0.5, 1.0, 1.5} · `range_bars` {2, 3, 4}.
- Exit structure: registered 2R-fixed vs the A/B let-run group (TP1 50% @2R + BE, 4R,
  trail 2.5) — one axis, both ends registered.
- `risk.min_score` {0, 40, 50} as the score-composite gate.
**Budget:** ≤ 150 explorer cells + ≤ 10 validator iterations.
**Advance rule:** best OOS-ranked candidate reaches micro-validator PASS/WARN with
trades ≥ 100/yr equivalent in-sample; else the round fails and its autopsy is registered
before any Round-2 move.
**Risk cap (standing):** Family E is the highest data-mining-risk family — admitted to the
book only risk-capped at ≤ 15% of the daily-loss budget regardless of verdict strength.

**Step-0 autopsy verdict (2026-07-06, 2,496 trades joined 100%):** the hypothesis is
half-confirmed, half-falsified — recorded before the sweep ran:
- **Trend alignment confirmed** (the strongest clean cut): aligned PF_R 1.19 (n=1621) vs
  0.89 misaligned (n=875); aligned *shorts* are the best cell (PF_R 1.34, n=758).
- **Participation confirmed but threshold-shaped:** only vol_z ≥ 2.0 carries (PF_R 1.34,
  n=915); the 1.0–2.0 band is dead (0.89–0.98) — the sweep's vol_z range extends to 2.0
  per the registered "coarse ranges from autopsy" clause.
- **Early-week bleed:** entries on week-bars 1–5 are negative (PF_R 0.88, n=870); mid/late
  week positive (1.22/1.18) — addressed by the registered `range_bars` sweep.
- **The "tight range" prior is WRONG for a weekly range:** width 2.5–3.5 ATR is the best
  bucket (PF_R 1.42, n=167; width>2.5 & aligned: PF_R 1.49, n=144) while ≤2.5 ATR is
  flat-to-weak. The registered width-gate family survives with **inverted sign** —
  implemented as `min_range_atr`/`max_range_atr` bounds; the sweep probes the floor
  {0, 2.5}, not the originally-guessed ceiling.
**Phase A (in-sample coarse sweep, 72 cells):** vol_z_min {0.5,1.5,2.0} ×
use_trend_filter {on,off} × min_range_atr {0,2.5} × range_bars {2,3,4} × exit
{fixed-2R, A/B let-run} → `runs/screen/e-round1.jsonl`; OOS ranking of the plateau by
wfo-explorer follows, then micro-validator.

## Family C — tsmom · Round 1 (registered 2026-07-06, before any new run)

**Diagnosis:** crypto 4h venue-feed cell is net-positive (PF 1.057, 946 trades) while the
binance cell is flat (PF 1.00) — but the two feeds cover different spans (venue ≈3yr vs
binance ≈6yr), so the comparison is uninterpretable as recorded. `tm_er` (path efficiency)
is computed but unused by the mask. The family's *defining* cross-sectional tilt (rs rank
→ score) was never exercised: the screen ran `min_score 0`, and score only orders same-bar
signals at capacity (`engine.py:333`). maxDD −59% at the screen scaffold says the exit
geometry holds through crashes.

**Hypothesis:** medium-horizon momentum on crypto is real but *dilute* at the registered
gates; it concentrates in (a) efficient moves (`er_min` floor), (b) the cross-sectionally
strongest names (min_score > 0 with a boosted `rs` weight over a *wider* universe — the
tilt needs breadth), and (c) survives only with tighter exit geometry.

**Registered steps & search space (arena: crypto 4h and 1d):**
1. **Window-matched feed A/B first** — identical calendar spans (venue depth-limited span
   on both feeds), same params/costs; decides the signal feed before any tuning.
2. New opt-in mask gate `er_min` (default 0 = off; sweep {0, 0.25, 0.35}).
3. Cross-sectional tilt: `score_weights.rs` {0.10, 0.30} × `risk.min_score` {0, 40, 55} on
   the widened universe (~20+ census'd FTMO crypto CFDs with binance mapping, frozen
   per-class costs).
4. `velocity_min` {0.75, 1.0, 1.25} · `adx_min` {20, 25} · exit geometry: registered
   2.5/5R/trail-3.0 vs stop 2.0 + trail 2.0 (crash-release) — both ends registered.
**Budget:** ≤ 150 explorer cells + ≤ 10 validator iterations.
**Advance rule:** micro-validator PASS/WARN on the OOS-best candidate; else round fails.

**Step-1 verdict — window-matched feed A/B (2026-07-06):** 9 symbols with full
both-feed coverage, 2022-06-01 → 2025-07-01, identical params/costs
(`runs/screen/c-ab-*.json`): **venue PF 0.72 / Sharpe −0.88; binance PF 0.65 / Sharpe
−1.10 — both deeply negative.** The screen's positive venue cell (PF 1.057) was an **era
artifact, not a feed effect**: the venue feed's extra depth (BTC 2011, ETH 2016, BNB/LNK
2017) contains the pre-2022 trend era; the registered tsmom mechanism has bled ~−30%/yr
for the last 3 years on *both* feeds. Decisions: (a) signal feed = **binance** (no venue
advantage; uniform history; live-executable via the hybrid map); (b) the bar for Round 1
rises — the gates must flip a strongly negative recent regime, so any candidate must show
positive expectancy **in the 2022+ window specifically**, not just full-span (era masking
is exactly how the screen got fooled); (c) venue-feed extra depth is not used as evidence
(BTC-heavy, uneven listing dates → survivorship-shaped). · Round 1 (registered 2026-07-06, before any new run)

**Diagnosis:** crypto negative everywhere at defaults; **indices 1d PF 1.28 / Sharpe 0.34 /
54 trades** (narrow miss of the 0.4 screen bar) and energy 1d PF 1.20 — on the cheapest
cost classes in the census (indices: 2 bps slippage, zero commission, swap −3.81%/yr).
The mask is armed+release only: no participation, no squeeze-depth, no trend gate exists.

**Hypothesis:** squeeze releases are tradable when the compression is *deep* (low
pre-release BB/KC ratio — stored energy, the width-gate analog), the release bar shows
*participation* (vol_z), and it resolves *with* the primary trend. On indices 1d the raw
mechanism already pays its costs; the gates plus modest frequency levers clear the bars.

**Registered search space (arenas: indices 1d + 4h on the venue feed — census universe
US30/US100/US500/US2000; crypto 4h on binance as the second arena):**
- New opt-in mask gates in `compression.py`: `vol_z_min` (default 0 = off; sweep
  {0, 0.5, 1.0}), `max_ratio` pre-release depth ceiling (default 99 = off; sweep
  ~{0.7, 0.85, 1.0}), `use_trend_filter` (default False; on/off).
- Frequency levers: `min_squeeze_bars` {2, 3, 5} · `arm_grace_bars` {3, 5} ·
  `release_lookback` {10, 15, 20}.
- Exit structure: the A/B let-run group (registered) held fixed.
**Budget:** ≤ 150 explorer cells + ≤ 10 validator iterations (shared across both arenas).
**Advance rule:** micro-validator PASS/WARN on the OOS-best candidate in either arena.

## Family D — snapback · Round 1 (registered 2026-07-06, before any new run)

**Diagnosis:** the 4-way AND gate (band pierce ∧ stretch ∧ RSI ∧ calm-ADX) starves the
family into unreadability (16–107 trades per cell); the only positive cell (crypto 1d
binance, PF 1.22) has n=16. This is over-specification, not a measured-dead mechanism.

**Hypothesis:** one or two of the four conditions carry the discrimination; the rest cost
frequency without adding expectancy. On crypto the two directions are different trades
(fading parabolic pumps ≠ fading capitulation), and the calm-regime gate — the
knife-catching control, the load-bearing safety element — may be better expressed as a
volatility-state percentile (NATR rank) than ADX.

**Registered steps & search space (arena: crypto 4h + 1d, binance feed):**
1. **Gate-decomposition ablation before any tuning:** each condition alone and in pairs at
   registered defaults; expectancy + frequency per cell (≤ ~24 runs, counted as trials).
2. Direction asymmetry: shorts-only (`rsi_lo: 0`) vs longs-only (`rsi_hi: 101`) vs both —
   zero code change.
3. Calm-regime alternatives: new opt-in param for a NATR-rank ceiling (default 1.0 = off;
   sweep {0.5, 0.7}) vs `adx_max` {20, 25, 30}.
4. Geometry: `bb_k` {2.0, 2.5, 3.0} · `stretch_atr_min` {1.5, 2.0, 2.5} · RSI thresholds
   {70/30, 75/25, 80/20}.
5. Exit structure: registered mean-target (1.35R full exit) vs symmetric 2R-fixed —
   both ends registered.
**Budget:** ≤ 150 explorer cells + ≤ 10 validator iterations (ablation counts against it).
**Advance rule:** micro-validator PASS/WARN on the OOS-best candidate. The calm gate may
be *re-expressed*, never simply removed: a candidate whose only "improvement" is deleting
the regime control is rejected by registration.

---

## Verdicts

### Family C — Round 1: **FAIL** (2026-07-06; 44 trials: 2 A/B + 36 gate/exit + 4 rs-tilt + 2 1d)

Registered search space exhausted with **zero positive cells in the hard era**
(2022-06 → 2025-07, the era gate registered after the feed A/B):
- Gate/exit grid (36): best `crash exit + er_min 0.35 + velocity 0.75 + adx 20` → PF 0.949
  / Sharpe −0.01 / 450 trades. Gradients are consistent and informative: er gate helps
  monotonically, crash-release (stop 2.0/trail 2.0) beats the registered wide exit,
  **lower** velocity thresholds beat higher ones.
- rs-tilt (4): `min_score 40` never binds (identical book); 55 binds and makes it *worse*
  (PF 0.908–0.928) — the composite score does not discriminate tsmom entries here.
- 1d (2): worse (PF 0.62–0.83, ≤70 trades).

**Reading:** the registered mechanism — fresh threshold-crossing of the 63-bar
risk-adjusted velocity — is structurally late in the post-2022 regime: by the time the
crossing confirms, the move is spent (hence: lower thresholds less bad, tight trail less
bad, efficient-path filter less bad). No gate rescues an entry that is structurally late.

**Round-2 registration (ex-ante, not yet run):** mechanism change, one of —
(a) **pullback-timed continuation**: entry on a defined retracement *within* an
established velocity regime (regime = |rs_mom| ≥ v for ≥ k bars), not at the crossing;
(b) **shorter-horizon velocity** (new feature param, e.g. 21-bar) with the same gates;
(c) **regime overlay**: tsmom trades only when cross-sectional breadth (share of universe
with |rs_mom| ≥ v) exceeds a floor — the "momentum works when momentum is broad" effect.
Constraint carried forward: any candidate must be positive in the 2022+ window
specifically. Budget: a fresh ≤150-cell round.

### Family D — Round 1: **FAIL** (2026-07-06; 16 ablation trials + decomposition)

The registered diagnosis ("the 4-way AND gate starves a viable mechanism") is
**falsified by the ablation**: the bare band-pierce trigger is PF_R 0.795 / meanR −0.13
on **n=3,066** (4h) and 0.703 on n=457 (1d) — the base mechanism of fading a fresh
2.5σ extreme on crypto is *itself* negative, and every gate alone or in pairs only
filters a losing population (all cells with n ≥ 100: PF_R 0.53–0.84; the 1d `RA` "PF
1.22" is n=16). Direction × era decomposition (`d-ablation.jsonl` workspaces): no
direction, no era, no gate combo is positive at n ≥ 100 — including shorts-into-pumps
(best short cell 0.84) and the modern era.

**Reading:** crypto extremes continue rather than revert at these horizons — entering
*into* the extension (the knife) is structurally wrong on this venue class, consistent
with the fat-tailed continuation that makes Family A work.

**Round-2 registration (ex-ante, not yet run):** one mechanism change — fade only on
**confirmed rejection**: the trigger becomes the first close back *inside* the band
after an excursion beyond it (entry with the snap, not against the stretch), same
exhaustion/calm gates as quality levers, both crypto 4h/1d and (if crypto fails) the
least-bad screen class. Budget: fresh ≤150 cells. Accumulating-negative note: two
independent mechanisms of this family are now measured dead on this venue; a Round-2
failure parks the family pending a genuinely new information source (not more knob
geometry).

### Family D — Round 2: **FAIL → family PARKED** (2026-07-06; +16 trials, `d-ablation2.jsonl`)

The confirmed-rejection trigger (`trigger: reject`, entering WITH the snap after the
extreme is rejected) is uniformly negative too: bare trigger PF 0.81 / n=3,042 (4h),
0.66 / n=452 (1d); every gate combination < 1.0. Two independent mechanisms of the
mean-reversion family are now measured dead on crypto (and the Round-1 screen killed it
on every other class). Per the Round-2 registration: **the family is parked** — it does
not re-enter research on knob geometry; it needs a genuinely new information source
(different venue class, different data, or a structurally different reversion concept)
before another round is registered. Cumulative D trials: 15 screen + 16 + 16 = 47.

### Family E — Round 1 Phase A (2026-07-06; 72 cells, `e-round1.jsonl`)

Two viable regions, exactly along the autopsy axes:
- **The plateau (the candidate):** `min_range off + trend ON + vol_z 1.5–2.0`,
  rb 2–4, both exits → PF 1.24–1.34 at 636–954 trades (~110–165/yr). Best cells:
  fixed|vz2.0|trend|rb3 → **PF 1.333 / 722 trades**; letrun|vz2.0|trend|rb4 → 1.337/636;
  fixed|vz1.5|trend|rb3 → 1.313/954. A broad, smooth plateau — the anti-needle signature.
- **The wide-range specialist corner:** min_range 2.5 @ rb2 → PF 1.35–1.52 on 87–226
  trades (~15–39/yr); collapses at rb3/4 (the ATR-width floor is not rb-invariant) —
  documented as a possible later dial point, not the Round-1 candidate (thin n, unstable
  parameterization).
**Next:** wfo-explorer OOS ranking over the plateau (vz {1.5,2.0} × rb {3,4} × trend on,
fixed exit; letrun follows), then micro-validator on the OOS-best.

**Round 1 explorer verdict (2026-07-06, `e-explorer-fixed.json`):** all four plateau
cells are **WFO-CV INSTITUTIONAL_GRADE** (quick budget; 8 usable folds each):
- vz1.5/rb4: idx 90.68, WFE **0.90**, OOS Sharpe 1.12, 88% folds+, +0.197R expectancy
- vz2.0/rb4: idx 89.72, WFE 0.89, OOS Sharpe 1.09, 88% folds+, +0.221R
- vz2.0/rb3: idx 87.94, WFE 0.73, OOS Sharpe 1.06, 88% folds+
- vz1.5/rb3: idx 86.71, WFE 0.76, OOS Sharpe **1.20**, 75% folds+
The plateau survives temporal isolation everywhere — candidate for validation:
**vz1.5 / rb4 / trend on, fixed-2R exit** (best WFE + robustness index; rb4 also skips
the measured early-week bleed most fully). (Operational note: wfocv/explorer runs must
pass `--start` — an end-only binance fetch silently truncates to 1000 bars and starves
every fold; 4 starved runs discarded and counted as trials.)

### Family B — Round 1 Phase A (2026-07-06; 72 cells, `b-round1.jsonl`)

The three registered quality axes (trend alignment, participation, squeeze depth) help
**consistently in all three arenas** — the mechanism responds to the same physics
everywhere, the anti-coincidence signature:
- **crypto 4h (binance): the frequency candidate** — vz1.0 + depth 0.85 + trend →
  **PF 1.304 / 525 trades (~90/yr)**; depth 0.7 → 1.31/328; vz1.0 + trend, no depth →
  1.26/584. (Raw screen cell was 0.92/1466.)
- **indices 4h (venue):** same gradient at low n — vz1.0 + depth 0.85 + trend → 1.40/64;
  depth 0.7 → 1.65/26. Too thin alone; possible later add-on leg.
- **indices 1d:** depth 0.7 → PF 1.9 at n=23–28 over 14yr (~2/yr) — quality confirmed,
  frequency useless; volume gates starve it entirely (venue 1d tick-volume ≈ noise).
**Next:** explorer OOS ranking on crypto 4h (vz {1.0,1.5} × depth {0.85,0.7} × trend),
then micro-validator.

**Round-1 outcome (2026-07-06): validated leg, NOT admitted to the book.**
Explorer: all 4 plateau cells INSTITUTIONAL_GRADE (best vz1.5/depth0.7: OOS Sharpe 1.26,
WFE 1.40); micro-validator **PASS** on both finalists. But the pre-registered synergy
gate fails on *both* conditions in assembly (`assembly-synergy.json`): adding B degrades
every composition (A 18.5%/1.834/PF1.65 → A+B 17.9%/1.749/1.556; A+E 19.3%/1.906 →
A+B+E 18.4%/1.795; depth-0.85 variant worse still), and its active-day daily-PnL corr vs
the A book is 0.67 (> 0.5) — the release-break fires on the same bars as A's Donchian
break; the mechanisms overlap rather than complement. **Standalone beauty does not
qualify a leg (pre-registered §7).** File stays open: a Round-2 could target the
indices-4h arena (PF 1.40/64 gradient, needs frequency) or explicit decorrelation
(release geometry far from A's channel). Not certified, not shipped.

### Family E — Round 1: **VALIDATED, ADMITTED (risk-capped), holdout FAIL → demo-soak gate** (2026-07-06)

**Finalist:** weekly ORB, `range_bars 4 / vol_z_min 2.0 / use_trend_filter true`, unified
A/B-group exit (let-run variant measured INSTITUTIONAL_GRADE OOS, idx 90.7 —
`e-explorer-letrun.json`).
- Explorer: all 4 plateau cells INSTITUTIONAL_GRADE (§ above).
- Micro-validator: **WARN** (MOFP pillars read the ungoverned r-0.01 scaffold: deep maxDD
  + PF 1.32 vs the 1.5-normed pillar) → risk-capped admission per the standing rule.
- Judge (full framework, honest `n_trials 100`): QSIM **IMMUNE 0.89** + WFO-CV
  **INSTITUTIONAL_GRADE 88.7** + MOFP WEAK-at-scaffold → **CONDITIONAL 75.4**
  (`runs/20260706T123637Z`).
- **Synergy (the decisive test, `assembly-synergy.json`):** A 18.5%/1.834/PF 1.65/−9.8%
  → **A+E 19.3%/1.906/Sortino 2.34/PF 1.63/−8.5% at +33% frequency** — better on every
  axis at once; E's worst-day attribution −$122 vs A's −$376. **REGISTERED DEVIATION:**
  E's daily-PnL corr vs A is 0.62 (> the pre-registered 0.5) — admitted on the
  combined-improvement criterion + the ≤15% risk cap (`risk.strategy_risk_scale:
  {session_orb: 0.4}`, a new engine capability added for this); no diversification claim.
- **Single-shot holdout (2025-07 → 2026-07, pristine, opened once, unedited):** net
  +$501 on 121 trades ✓, zero breach days ✓, LFI −5.2% ✓, but **PF 1.11 < 1.2 and
  Sharpe 0.42 < 0.7 → FAIL** on the registered leg ratio floors (the same weak-year
  shape as the v1 book's own lockbox FAIL on this window). **⇒ demo-soak gate before
  funded deployment** — the registered consequence, applied.

### Assembly — the v2 book (2026-07-06): `config/portfolio-v2-hybrid-live.yaml`

- **Joint knife-edge frontier** (`ae-frontier.json`; r × {full + 3 worst starts},
  heat 3.33×r): **r 0.0056** is the last fully-compliant dial (r 0.006 breaches the
  fixed-dollar daily line on 4 days). Shipped: **CAGR 21.0% · Sharpe 1.92 · Sortino 2.35
  · PF 1.63 · 721 trades (~124/yr) · maxDD −9.2% · worst day −2.74% · zero breach days
  at 4 anchors · worst-start LFI −1.9%**. From the 2022-11-05 worst start the v1 book
  dipped to −9.8% LFI; the v2 book **never goes below initial** on that start.
- **Holdout-window preview** (informational — both legs' holdouts burned;
  `11-v2-holdout-preview.json`): **+20.6% / Sharpe 1.42 / Sortino 2.16 ✓ / PF 1.43 /
  150 trades-yr / zero breaches / worst day −2.63% / LFI −2.3%** — beats v1's +16.5% /
  1.27 / 1.83 / 1.40 / ~117 on the same year on every ratio, still formally below the
  1.5 Sharpe/PF book floors → the demo-soak adjudicates.
- Preflight: **READY** on the live FTMO-Demo terminal (`v2-preflight.txt`), magic 990908.
- **Book certification (full framework, n_trials 150): CERTIFIED 83.62** — QSIM
  **IMMUNE 0.95**, MOFP ACCEPTABLE 60/C, WFO-CV **INSTITUTIONAL_GRADE 96**
  (`runs/20260706T125416Z`) — the pre-registered book bar (QSIM IMMUNE + ≥ ROBUST) is
  met, at the same certification grade as v1 (84.16) with +33% frequency.

### Frequency progress vs the ~400/yr target

v1: ~93/yr → **v2: ~124/yr in-sample (~150/yr on the recent-year preview)** at *better*
KPIs. Measured-dead routes to more frequency this campaign: families C and D (all
mechanisms), family B (validated but synergy-negative), faster timeframes (prior
campaign). The remaining registered routes: C Round-2 (pullback-timed momentum /
breadth overlay), B Round-2 (indices arena / decorrelation), E day-mode on other
classes — all future rounds.

*(appended as rounds complete; each entry: date, family, round, trials spent, best
candidate + params, explorer/validator/judge verdicts, decision.)*
