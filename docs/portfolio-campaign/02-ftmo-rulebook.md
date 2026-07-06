# FTMO Rulebook Verification (Phase 0)

**Verified 2026-07-05 from FTMO's published pages** (trading objectives, Swing FAQ, forbidden-practices search). This artifact — not memory or repo history — is the campaign's compliance source.

## Account type decision

Multi-day and weekend holds require the **Swing** variant ("does not have any restrictions on trading during news releases or on holding positions overnight … or over the weekend"). Swing is **only available on the 2-Step Challenge**. The campaign therefore designs to the **2-Step Swing rule set**:

| Rule | Value | Definition (as published) |
|---|---|---|
| Maximum Daily Loss | **5%** of initial capital | Floor recalculated daily at **00:00 CE(S)T** as (balance at 00:00 CE(S)T) − (5% × initial). Breach measured on **equity** = balance + open PnL ± swaps − commissions. |
| Maximum Loss | **10%** of initial capital | **Static** on 2-Step (set once at account opening), measured on equity. |
| Profit targets | 10% (Challenge) / 5% (Verification) / none (funded) | Informational for the deliverable's CAGR framing. |
| Min trading days | 4 per 2-Step phase (day = a position *opened* between 00:00:00–23:59:59 CE(S)T) | Trivially satisfied at the campaign's frequency target. |

Note: the 1-Step program (3% daily, **end-of-day trailing** 10% from the highest balance) has no Swing variant, so it is out of scope for a book holding positions overnight/weekends.

## Compliance measurement spec (binds Phases 2–4)

1. **Daily line:** for each day anchored at 00:00 CE(S)T, min(intraday equity) must stay above (day-open balance − 5%·initial). Backtest grouping approximates day-open balance with day-open equity; the live loss guard enforces intraday on the broker's real equity.
2. **Day-anchor sensitivity:** CE(S)T is UTC+1 (winter) / UTC+2 (summer), while MT5 venue server stamps may differ. Zero-breach must hold when equity days are re-grouped at **UTC+0, +1, +2, and +3** — covering the rule anchor, DST, and the server clock.
3. **Total line:** equity must never close more than 10% below the *initial* balance (static). Worst-start stresses re-anchor both lines at historical equity peaks.
4. **Operational bounds (forbidden practices):** algorithmic trading/EAs explicitly allowed; account must not exceed **~2,000 server requests/day** (bar-close cycles + 60 s manage sweeps are read-mostly and far below this, but the deliverable documents the request budget); no third-party account access; strategy must be **replicable on live accounts** — bar-close signal generation with multi-hour/-day holds qualifies; quote-feed latency arbitrage does not and is excluded by design.

Sources: [FTMO Trading Objectives](https://ftmo.com/en/trading-objectives/) · [FTMO Swing account type](https://ftmo.com/en/faq/ftmo-swing-account-type/) · [Forbidden Trading Practices](https://ftmo.com/en/forbidden-trading-practices/) · [Instruments & allowed strategies FAQ](https://ftmo.com/en/faq/which-instruments-can-i-trade-and-what-strategies-am-i-allowed-to-use/)
