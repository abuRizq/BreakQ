# Running BreakQ on a real FTMO account (MetaTrader 5) — runbook

FTMO (like most prop firms) does not give you a crypto-exchange API key; it gives
you a **MetaTrader 5** account. BreakQ's live layer is venue-agnostic — the
`LiveTrader`, the OMS and the `Broker` port don't know what venue they're talking
to — so trading FTMO is "just another adapter": `MT5Broker`
(`breakq/infrastructure/broker/mt5.py`) implements the same port the validated
Binance adapter does, and `MT5Provider` reads bars from the same terminal so the
scanner runs on FTMO's feed.

This runbook is the **do-not-skip** path from zero to a funded account. The same
three-lock safety model as the Binance venue applies (see
[`live-trading.md`](live-trading.md)); everything below is the FTMO/MT5-specific
delta.

> **Status.** The MT5 adapter is implemented and unit/integration-tested against
> a deterministic fake terminal (`tests/test_mt5_broker.py`), including an
> end-to-end run through the real `LiveTrader`. It has **not** been soaked
> against a live MT5 terminal from this repo — that is step 3 below, and it is
> mandatory before real capital. The adapter is off and safe by default
> (dry-run, in-memory exchange).

---

## How the MT5 venue differs from a crypto exchange (and how the adapter handles it)

| Concern | Binance USD-M | FTMO / MetaTrader 5 | Adapter behaviour |
|---|---|---|---|
| Protective stop | separate `STOP_MARKET closePosition` order resting on the book | **SL attached to the position** (`TRADE_ACTION_SLTP`) | sets the position SL; **synthesises** a resting `STOP_MARKET` `OrderReport` in the snapshot so the `Reconciler`'s naked-position check still works |
| Take-profit | resting TP order | position TP (final) + a pending **limit** for the partial TP1 | final TP → position TP; TP1 → a real reduce-only `*_LIMIT` pending order |
| Size unit | base units (1 BTC) | **lots** (1 lot = `trade_contract_size` units) | `SymbolFilters` exposed in base-unit space (so the *one* shared `risk.position_size` is reused); converts qty → lots at `place_order` |
| Leverage | per-symbol API | account-level, set by FTMO | `set_leverage` is a no-op |
| Position model | one-way | **must be NETTING** (one position/symbol) | `preflight()` refuses a hedging account |
| Idempotency | venue-enforced `clientOrderId` | none | best-effort session cache + id stamped into the order `comment` |
| Trail | cancel + re-place the stop | re-attach a tighter SL (atomic) | the cancel is a deliberate no-op, so there is **no naked window** |

**Risk-sizing caveat (read this).** Fixed-fractional sizing assumes PnL = qty ×
price-move in the account currency. That is exact only when a symbol's *profit
currency* equals the *account currency* — true for a **USD** FTMO account trading
**USD-quoted** instruments (XAUUSD, BTCUSD/ETHUSD, the US index CFDs,
EURUSD/GBPUSD…). For a cross-currency symbol (e.g. USDJPY, profit currency JPY)
the implied risk is off by an FX rate. `preflight()` and `scripts/ftmo_preflight.py`
**warn** on every such symbol; prefer USD-quoted instruments, or re-validate the
sizing.

**The edge is validated on 4h crypto.** The default `config/ftmo-live.yaml`
symbol list is crypto CFDs (`BTCUSD`, `ETHUSD`) on `4h` to keep the validated
DonchianBreakout edge intact. Any other instrument class (FX, indices,
commodities) is a different return distribution and **must be re-validated** with
`breakq robustness` before you risk an evaluation.

---

## Prerequisites (Windows)

1. Install the **MetaTrader 5** desktop terminal and log into your FTMO account
   (the free trial / demo first).
2. In the terminal, enable **Algo Trading** (the toolbar button, or
   *Tools → Options → Expert Advisors → Allow algorithmic trading*). The adapter
   refuses to start without it.
3. Confirm the account is **Netting**, not Hedging (FTMO lets you choose at
   account creation; check *Tools → Options* / the account type). The OMS assumes
   one position per symbol.
4. Install the Python package: `pip install MetaTrader5` (already in
   `requirements.txt`, gated to Windows).
5. Set your FTMO MT5 symbol names in `config/ftmo-live.yaml` (`scan.symbols`) and
   set `risk.daily_brake.initial_balance` + `backtest.initial_equity` to your real
   account size ($10k / $25k / $100k / $200k).
6. (Optional, for a headless/explicit login) export the password and set
   `mt5_login` / `mt5_server`:
   ```powershell
   $env:BREAKQ_MT5_PASSWORD = "your-mt5-password"
   ```
   Otherwise leave `mt5_login: 0` and the engine attaches to whatever account the
   running terminal is logged into (simplest, recommended).

---

## The 5-step path to a funded account

### 1. Preflight — the readiness check
```powershell
python scripts/ftmo_preflight.py --config config/ftmo-live.yaml
```
Verifies the terminal is connected & algo-trading is on, the account mode
(demo/real) matches the config, the account is **netting**, every symbol is
tradeable with a matching profit currency, and the loss-guard triggers sit safely
inside the **5% daily / 10% total** lines (printed in account-currency terms). It
prints one risk-sized example order per symbol so you can sanity-check the lot
size. Fix every `[FAIL]` before continuing.

### 2. Dry-run — watch the orders without sending them
```powershell
breakq live --config config/ftmo-live.yaml
```
Routes real signals through the in-memory exchange (no order leaves the machine).
Confirm entries, bracket sizes, the trailing stop and reconciliation look right in
`sessions/` and the `orders` audit table. (Dry-run still reads bars from MT5; if
you don't have the terminal up yet, add `--provider binance` just to exercise the
signal/bracket flow.)

### 3. Demo soak — real orders, fake money (mandatory)
```powershell
breakq live --live --testnet --config config/ftmo-live.yaml
```
`--testnet` here means **your FTMO demo / free-trial account**. Run it for days
across real sessions. Verify: entries fill, the SL rests *on the position* in the
MT5 terminal, the SL fires, the trail tightens it, the loss guard and
`kill_switch_file` flatten the book, `breakq reconcile` re-arms a manually-removed
SL, and a forced process-kill leaves the position protected (the SL survives at
the broker).

### 4. The FTMO Challenge / funded account — real evaluation
Only after the demo soak is boringly uneventful. This is real money to FTMO (the
evaluation fee + your funded line), so all three locks are required:
```powershell
breakq live --live --mainnet --confirm-live --config config/ftmo-live.yaml
```
…and `live.confirm_live: true` must also be set in the config. The adapter's
`preflight()` cross-checks that the account is genuinely a **real** account and
refuses to start if the config still says demo (and vice versa). Start with a
small `risk_per_trade` and the conservative `daily_brake` already shipped.

### 5. Operate it
- Keep the kill switch one keystroke away — set `live.kill_switch_file` to a path
  and `touch` it to flatten + halt:
  ```powershell
  breakq live ... # set live.kill_switch_file: "FLATTEN.txt" in the config
  New-Item FLATTEN.txt   # flattens everything on the next cycle
  ```
- Emergency flatten by hand:
  ```powershell
  breakq flatten --live --mainnet --confirm-live --config config/ftmo-live.yaml
  ```
- Re-arm naked stops / clean stale orders without entering:
  ```powershell
  breakq reconcile --live --mainnet --confirm-live --config config/ftmo-live.yaml
  ```

---

## The FTMO loss lines and the loss guard

FTMO terminates an account that breaches **5% loss in one day** or **10% total
loss** (both measured from the *initial* balance, not a trailing peak). BreakQ's
shared `LossGuard` (`risk.daily_brake`, driven on the broker's **real account
equity** every cycle) is the mechanical backstop:

- `daily_halt_loss: 0.027` — flatten the book + halt new entries for the rest of
  the UTC day once equity is 2.7% below the day's opening equity. Sits *above* the
  worst historical day and *below* the 5% line, so a one-bar overshoot stays
  inside it.
- `static_floor_loss: 0.08` — flatten + **permanently** stop once equity is 8%
  below `initial_balance`. The throttle (`throttle_*`) de-risks progressively as
  loss approaches the floor so a bad start *survives and recovers* instead of
  being killed at the line.

This is the same guard the backtest is validated against (`config/ftmo-conservative.yaml`),
so the live account gets exactly the protection the research certified. **Set
`risk.daily_brake.initial_balance` to your real account size** — the lines are
measured from it.

> FTMO's own "max daily loss" is measured in FTMO's server timezone (often
> CE(S)T), while `LossGuard` rolls the day at **UTC**. The 2.7% trigger is
> conservative enough to absorb the offset, but if you trade close to the daily
> line, align your operating window accordingly or tighten `daily_halt_loss`.

---

## What this layer does *not* do

Process supervision/auto-restart, a metrics dashboard, secrets vaulting, and
news/earnings blackout calendars specific to FX/indices are deployment concerns to
run *around* the engine. A crash is safe (the SL rests at FTMO; state reconciles
on restart), but the engine is not a process supervisor — run it under one
(Windows Task Scheduler / NSSM / a supervised service).
