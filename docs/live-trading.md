# Live Trading — architecture, safety model & deployment runbook

BreakQ began life as a research **signal engine** with *simulated* execution. The
live-execution layer documented here closes the gap to real capital: it places,
manages, reconciles and protects **real orders** on a real venue, while reusing
the *exact same signal pipeline* the backtest/QSIM/WFO-CV stack validated (the
core no-lookahead, one-pipeline invariant is unchanged).

> **Status.** The layer is fully implemented, unit- and integration-tested
> against a deterministic in-memory exchange, and structured to plug into the
> real Binance USD-M venue. It is **off and safe by default** and ships in
> *dry-run* mode. Real capital requires the deliberate, multi-lock opt-in below.
> Do not skip the runbook.

---

## The three modes (and how to reach them)

| Command | Venue | Money | Locks required |
|---|---|---|---|
| `breakq live` | in-memory `FakeBroker` | none | — (default) |
| `breakq live --live` | exchange **testnet** | fake | `--live` |
| `breakq live --live --mainnet --confirm-live` | exchange **mainnet** | **REAL** | `--live` + `--mainnet` + `--confirm-live` **and** `live.confirm_live: true` in the config |

Real capital therefore needs **three independent locks** plus a config opt-in,
and the refusal is checked *before any network connection is opened*.

```
# practise safely (no orders leave the machine)
breakq live --dry-run --config config/live-trading.yaml

# soak on the exchange testnet (real orders, fake money)
export BREAKQ_BINANCE_KEY=...        # TESTNET key
export BREAKQ_BINANCE_SECRET=...
breakq live --live --testnet --config config/live-trading.yaml

# real capital — only after the runbook
breakq live --live --mainnet --confirm-live --config config/live-trading.yaml
```

Auxiliary commands (same flags):

```
breakq reconcile --live --testnet     # re-arm naked stops, clean stale orders, report orphans
breakq flatten   --live --testnet     # EMERGENCY: cancel all orders + market-close everything
```

---

## Architecture (Clean Architecture, dependencies point inward)

```
interface/cli.py  ──(composition root: builds + injects the broker)
        │
application/live/trader.py   LiveTrader — the cycle orchestrator
        │  uses
domain/execution/oms.py      OrderPlanner + Reconciler  (PURE: no IO)
domain/execution/orders.py   OrderRequest/Report, SymbolFilters, AccountSnapshot, errors
domain/ports.py::Broker      the port the trader depends on
        ▲ implemented by
infrastructure/broker/fake.py            FakeBroker  (dry-run + tests)
infrastructure/broker/binance_futures.py BinanceFuturesBroker (real venue)
```

* **`domain/execution/orders.py`** — the IO-free vocabulary. The safety-critical
  piece is `SymbolFilters`, which rounds quantities/prices onto the exchange's
  lot/tick grid using `Decimal` (never binary floats — drift there is exactly
  what gets an order rejected with `-1111` or mis-sizes real money). Quantities
  round **down** (never over-size); protective stops round to the **safe side**.
* **`domain/execution/oms.py`** — pure planning. `OrderPlanner.plan_entry`
  sizes the entry with the *same* `risk.position_size` the backtest uses;
  `plan_protection` builds the server-side bracket; `Reconciler` classifies every
  divergence between intent and the venue's truth. All exhaustively unit-tested.
* **`domain/ports.py::Broker`** — the abstraction. Adapters raise typed
  `BrokerError`s (never raw transport exceptions), are idempotent on
  `client_order_id`, and own their own retry/backoff so the application sees one
  resolved outcome.
* **`infrastructure/broker/binance_futures.py`** — the real client: HMAC-SHA256
  signing with a synced clock + `recvWindow`, weight-aware rate limiting,
  retry-with-backoff on transient failures and **no retry** on business
  rejections, idempotent placement, and filter-correct decimal formatting.
* **`infrastructure/broker/mt5.py`** — the **MetaTrader 5** client (FTMO and any
  MT5 prop firm / broker). Same `Broker` port; translates the OMS's Binance-shaped
  vocabulary onto MT5 (protective stop = SL *attached to the position*, sizing in
  lots, NETTING-only, account-level leverage). See the dedicated
  **[FTMO runbook](ftmo-runbook.md)**.

---

## Venues

| Venue | Adapter | `live.broker` | `scan.provider` | Money path |
|---|---|---|---|---|
| Binance USD-M perps | `binance_futures.py` | `binance_futures` | `binance_futures` | testnet → mainnet |
| **FTMO / MetaTrader 5** | `mt5.py` | `mt5` | `mt5` | demo (`--testnet`) → funded (`--mainnet`) |
| dry-run (any) | `fake.py` | — | any | none (in-memory) |

For FTMO use `config/ftmo-live.yaml` and follow **[`ftmo-runbook.md`](ftmo-runbook.md)**;
the real-capital lock generalises to *any* venue (`not dry-run and not testnet`),
and `--testnet` on MT5 means your FTMO **demo** account. The rest of this document
(the cycle, server-side protection, reconciliation, guardrails) is venue-agnostic
and applies identically.

---

## The cycle (and why the order is itself a safety property)

Cycles are **aligned to the candle clock**, not a blind poll (see
`application/scanning/cadence.py`). A **full cycle** (the numbered list below)
fires once per bar close plus a short grace (`scan.bar_close_grace_s`) — on the
*provider's* clock, so an MT5/FTMO 4h candle triggers on the broker server's
boundary — and between closes a **management-only sweep** runs every
`live.manage_poll_seconds` (default 60 s) doing just steps 1, 4 and 5 (kill
switch, reconcile, loss guard on real equity): risk truth moves tick-by-tick,
signals only exist on closed bars. Fetched candles pass a hygiene gate
(`domain/candles.py` — dedupe/sort, corrupt rows, and the forming-candle
no-lookahead guard), laggard symbols are re-fetched and then re-scanned early,
failed cycles retry on a jittered exponential backoff, and entries are refused
once a signal is older than `live.max_signal_age_bars` (a late market entry is
not the validated next-open fill). `scan.align_to_bar: false` (or `--poll N`)
restores the legacy fixed-interval loop.

A full `LiveTrader.step()` runs in this exact order:

1. **Kill switch first.** If `live.kill_switch_file` exists, flatten the whole
   book and halt. Checked before anything else so an operator can always stop it.
2. **Scan.** The same `Scanner` / signal pipeline as backtest + paper.
3. **Settle fills.** In dry-run, advance the in-memory exchange with the new
   marks (fires resting brackets). Live, the venue already did this autonomously.
4. **Reconcile** against the exchange snapshot (the single source of truth):
   * a live position with **no resting protective stop is re-armed immediately**
     — a naked position is the worst real-money state there is;
   * a managed position now flat on the venue is finalized and its OCO siblings
     cancelled (futures has no native OCO);
   * an **orphan** position the engine doesn't manage is alerted (and optionally
     given an emergency stop), never silently traded around.
5. **Loss guard** — the shared FTMO `LossGuard` evaluated on the broker's **real
   account equity**; a daily or static breach flattens + halts.
6. **Trail** — ratchet the server-side stop tighter (chandelier), never looser,
   by cancel-and-replace. The baseline stop is *always* resting on the exchange.
7. **Enter** — each fresh signal that clears the pre-trade risk gate becomes a
   MARKET entry; **on fill**, the protective bracket is armed sized to the *real*
   fill. If no protection can be armed, the just-opened position is closed
   immediately rather than carried naked.

### Server-side protection is the headline guarantee

Every position carries a `STOP_MARKET closePosition` order **resting on the
exchange**. If the bot process crashes, the network drops, or the machine dies,
the stop still executes at the venue. The Python loop only ever *tightens* it.
The reconciler's naked-position check re-arms protection within one cycle if a
stop ever goes missing.

### Crash recovery & idempotency

* Order placement is idempotent on a deterministic `client_order_id` derived from
  the signal id, so an at-least-once retry can never double-fill.
* The exchange is re-read every cycle; the only persisted state (SQLite) is the
  managed-position map, the trail sequence, the loss-guard permanent stop, and an
  append-only **order audit trail** (`orders` table) for forensics. On restart
  the trader reconciles persisted intent against the live account.

---

## Operational risk guardrails (`live:` block)

Applied **before** an order is sent, on top of strategy sizing:

* `max_gross_exposure` — cap Σ|notional| / equity across the whole book.
* `max_position_notional` / `max_position_pct` — per-position notional cap.
* `min_free_margin_frac` — refuse entries below this fraction of equity free.
* `max_open_positions` — hard position count.
* `max_consecutive_errors` — circuit breaker: after N back-to-back cycle
  failures, attempt a safety flatten and halt.
* `kill_switch_file` — `touch` it to flatten + halt.

---

## API key hygiene (non-negotiable for real capital)

* Create a **futures key with trade permission only — withdrawals DISABLED**.
  This client never calls a withdrawal endpoint; the key should make that
  impossible regardless.
* **IP-whitelist** the key.
* Provide it via environment variables (`BREAKQ_BINANCE_KEY` /
  `BREAKQ_BINANCE_SECRET`); never put a secret in a YAML/committed file.
* Use a **one-way** (not hedge) position-mode account — preflight refuses hedge
  mode rather than mis-routing orders.

---

## Deployment runbook (do not skip a step)

1. **Re-validate the edge** on the live config/venue data:
   `breakq robustness --config config/live-trading.yaml`. Trade only a config
   that is at least DEPLOYABLE.
2. **Dry-run** for a full market cycle and read `sessions/` + the `orders` audit:
   confirm sizes, brackets, trailing and reconciliation look right.
3. **Testnet soak** (`--live --testnet`) for days across real volatility. Verify:
   entries fill, brackets rest on the venue, stops fire, reconcile cleans OCO
   siblings, the loss guard and kill switch flatten, and a forced
   process-kill leaves the position protected (the resting stop survives).
4. **Mainnet, tiny size.** Drop `risk_per_trade` to a token value, set a low
   `max_gross_exposure`, and run `--live --mainnet --confirm-live` for a few real
   round-trips. Reconcile by hand against the exchange UI.
5. **Scale up** only after the above is boringly uneventful, and keep the kill
   switch and `breakq flatten` one keystroke away.

### What this layer does **not** do (operate these around it)

Process supervision/auto-restart, metrics/alerting dashboards, secrets vaulting,
multi-exchange routing, and tax/position reporting are deployment concerns to run
*around* the engine. The engine is built so a crash is safe (stops rest at the
venue, state reconciles on restart), but it is not itself a process supervisor.
```
