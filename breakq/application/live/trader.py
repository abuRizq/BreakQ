"""LiveTrader: the real-capital execution loop.

Every cycle, in this order (the ordering is itself a safety property):

  1. **Kill switch** — if the configured kill-switch file exists, flatten the
     whole book and halt.  Checked first so an operator can always stop the bot.
  2. **Scan** — run the SAME signal pipeline the backtest validated (no separate
     "live" signal code path; that is the core project invariant).
  3. **Settle fills** — in dry-run, advance the in-memory exchange with the new
     marks (which fires resting brackets); live, the venue has already done this.
  4. **Reconcile** — diff the exchange's reported truth against what we manage:
       * a live position with NO resting protective stop is re-armed IMMEDIATELY
         (a naked position is the worst real-money state there is);
       * a managed position now flat on the venue is finalized + its OCO siblings
         cancelled (futures has no native OCO);
       * an orphan position the engine doesn't manage is alerted (and optionally
         protected), never silently traded around.
  5. **Loss guard** — the shared FTMO ``LossGuard`` evaluated on the broker's REAL
     account equity; a breach flattens + halts (per-day or permanent).
  6. **Trail** — ratchet the server-side stop tighter (chandelier), never looser.
  7. **Enter** — for each fresh signal that clears the pre-trade risk gate, place
     a MARKET entry and, on fill, arm the protective bracket sized to the real
     fill.  The bracket's stop lives on the exchange, so a bot crash cannot leave
     the position unprotected.

State that must survive a restart (which signals we manage, the trail sequence,
the loss-guard permanent stop) is persisted to the SQLite store; everything else
is re-derived from the exchange each cycle, so the exchange is always the source
of truth.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from rich.console import Console
from rich.table import Table

from breakq.shared.config import EngineConfig
from breakq.shared.timeframes import tf_seconds
from breakq.domain.models import dir_sign
from breakq.domain.execution import OrderPlanner, Reconciler, client_order_id
from breakq.domain.execution.orders import (
    BrokerError, OrderRejected, OrderRole, OrderSide, OrderStatus,
)
from breakq.domain.narration import MarketAnalyst
from breakq.domain.risk import LossGuard
from breakq.domain.telemetry import NullLedgerWriter
from breakq.application.scanning.cadence import (
    MANAGE, MAX_RESCANS_PER_BAR, RESCAN, SIGNAL, CycleScheduler, sleep_until,
)

log = logging.getLogger(__name__)

_EPS = 1e-9


class LiveTrader:
    def __init__(self, scanner, broker, cfg: EngineConfig, *, store=None,
                 console: Console | None = None, ledger=None,
                 events: Callable[[str], None] | None = None,
                 dry_run: bool = True, clock=None):
        self.scanner = scanner
        self.broker = broker
        self.cfg = cfg
        self.store = store
        self.console = console or Console()
        self.ledger = ledger or NullLedgerWriter()
        # Injectable wall clock (aware UTC): the cycle cadence, the loss-guard
        # time base and the stale-signal gate all read it, so they are
        # deterministic under test.
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        # Console-free lifecycle sink (injected by the composition root): the CLI
        # binds it to the persistent session log so every entry/exit/guard action
        # is a greppable audit trail, while the rich console renders its own live
        # version (no double-printing).  Defaults to a no-op when not wired.
        self._events_sink = events
        self.dry_run = dry_run
        self.planner = OrderPlanner(cfg.risk, cfg.execution,
                                    leverage=cfg.live.leverage, id_prefix="bq")
        self.reconciler = Reconciler()
        # The analyst journal: composes the desk's written reasoning for the
        # session log (why signals were rejected, the score/sizing/loss-line
        # arithmetic).  Pure observability — never touches a trading decision.
        self.analyst = MarketAnalyst() if cfg.live.narration else None
        self._consec_errors = 0
        self._cycle = 0          # full (signal) cycles — the journal's cycle number
        self._manage_cycles = 0  # management-only sweeps between bar closes
        self._sched: CycleScheduler | None = None   # set by run()
        self.halted = False

        snap = broker.account_snapshot()
        self.guard = LossGuard(cfg.risk.daily_brake, snap.equity,
                               scaling=cfg.risk.equity_scaling)
        # managed: symbol -> {signal_id, direction, init_qty, entry_price, atr,
        #                     stop, high_water, trail_seq, tp1_done}
        self.managed: dict[str, dict] = {}
        if store is not None:
            raw = store.kv_get("live_managed")
            if raw:
                try:
                    self.managed = json.loads(raw)
                except (ValueError, TypeError):
                    log.warning("could not parse persisted live_managed; starting empty")
            saved_brake = store.kv_get("live_brake")
            if saved_brake:
                self.guard.load_state(json.loads(saved_brake))

    # ── persistence ───────────────────────────────────────────────────────────
    def _persist(self) -> None:
        if self.store is None:
            return
        self.store.kv_set("live_managed", json.dumps(self.managed))
        self.store.kv_set("live_brake", json.dumps(self.guard.state_dict()))

    def _record(self, report, *, signal_id: str = "") -> None:
        if self.store is not None:
            try:
                self.store.record_order(
                    report, signal_id=signal_id,
                    mode="dry_run" if self.dry_run else "live")
            except Exception:  # noqa: BLE001 - audit must never kill the loop
                log.exception("order audit write failed")

    def _event(self, event: str, **fields) -> None:
        """Append a structured live event to the ledger (best-effort)."""
        try:
            self.ledger.write({"event": event,
                               "ts": datetime.now(timezone.utc).isoformat(),
                               **fields})
        except Exception:  # noqa: BLE001
            log.exception("ledger write failed")

    def _say(self, line: str) -> None:
        """Emit one human-readable lifecycle line to the injected events sink
        (console-free; the rich console renders its own version).  No-op when no
        sink is wired (e.g. tests / dry-run without a session log)."""
        if self._events_sink is not None:
            self._events_sink(line)

    # ── preflight ─────────────────────────────────────────────────────────────
    def preflight(self) -> None:
        """Set leverage per symbol and run the broker's connectivity/safety
        checks (real venue only).  Raises on a hard failure so we never start
        trading a misconfigured account."""
        preflight = getattr(self.broker, "preflight", None)
        diag: dict = {}
        if callable(preflight):
            diag = preflight() or {}
            self.console.print(f"[bold green]preflight OK[/bold green] {diag}")
            log.info("preflight: %s", diag)

        # Warm the market-data history so the FIRST scan already has a full
        # indicator window (EMA-200 / trend filter) — the bot fires from its first
        # candle instead of waiting ~35 days (on 4h) for bars to accumulate live.
        self._warmup_history()

        # Leverage transparency: the account dial is the firm's (MT5 exposes no API
        # to change it); the engine enforces the effective ceiling instead.
        acct_lev = diag.get("leverage")
        cap = self.cfg.live.max_gross_exposure
        lev_msg = (
            "leverage policy | account={acct} (firm-set, not changeable via API) | "
            "engine margin-cap={eng}x | book effective-leverage ceiling={cap}"
        ).format(
            acct=f"1:{acct_lev}" if acct_lev else "n/a",
            eng=self.cfg.live.leverage,
            cap=f"{cap:.2f}x" if cap and cap > 0 else "off",
        )
        self.console.print(f"[cyan]{lev_msg}[/cyan]")
        log.info(lev_msg)
        if acct_lev and cap and cap > 0 and float(acct_lev) > cap:
            self.console.print(
                f"[dim]note: account offers up to 1:{acct_lev} headroom, but the "
                f"book is capped at {cap:.2f}x by max_gross_exposure.[/dim]")

        for sym in self.cfg.scan.symbols:
            try:
                self.broker.set_leverage(sym, self.cfg.live.leverage)
            except BrokerError as exc:
                log.warning("could not set leverage for %s: %s", sym, exc)
        if self.cfg.live.reconcile_on_start:
            snap = self.broker.account_snapshot()
            self._reconcile(snap, frames={})

    def _warmup_history(self) -> None:
        """Pre-load each symbol's bar history so the first scan has a complete
        indicator warm-up window (see ``MT5Provider.warmup``).  Best-effort: a
        provider without ``warmup`` (or a warmup failure) never blocks startup, but
        cold symbols — those still short of the trend-filter floor — are surfaced so
        the operator knows the bot cannot fire on them yet."""
        provider = getattr(self.scanner, "provider", None)
        warmup = getattr(provider, "warmup", None)
        if not callable(warmup):
            return
        from breakq.application.scanning.scanner import TREND_FILTER_BARS
        want = self.cfg.scan.lookback_bars
        try:
            counts = warmup(self.cfg.scan.symbols, self.cfg.scan.timeframe, want)
        except Exception:  # noqa: BLE001 - warmup must never block going live
            log.exception("history warmup failed; the first cycles may be cold")
            return
        ready = sum(1 for n in counts.values() if n >= TREND_FILTER_BARS)
        cold = {s: n for s, n in counts.items() if n < TREND_FILTER_BARS}
        self.console.print(
            f"[bold green]history warm[/bold green] {ready}/{len(counts)} symbols "
            f"have >= {TREND_FILTER_BARS} bars (target {want}) — ready to fire from "
            "the first candle")
        self._say(f"history warmup: {ready}/{len(counts)} symbols ready "
                  f"(>= {TREND_FILTER_BARS} bars, target {want}); counts={counts}")
        if cold:
            self.console.print(
                f"[yellow]cold symbols[/yellow] (< {TREND_FILTER_BARS} bars; the "
                f"trend filter stays inactive until they fill): {cold}")
            log.warning("cold symbols after warmup: %s", cold)

    # ── time base ─────────────────────────────────────────────────────────────
    def _clock_offset(self) -> float:
        provider = getattr(self.scanner, "provider", None)
        return float(getattr(provider, "clock_offset_s", 0.0) or 0.0)

    def _provider_now(self) -> datetime:
        """The wall clock shifted onto the data provider's bar-stamping clock —
        the time base for everything keyed to the FEED's bars (staleness, the
        stale-signal entry gate, cycle scheduling)."""
        return self.clock() + timedelta(seconds=self._clock_offset())

    def _venue_now(self) -> datetime:
        """The wall clock shifted onto the VENUE's day-anchor clock — the loss
        guard's single monotonic time base (full and manage cycles must share
        one base or the daily anchor would reset on every alternation).  A
        prop firm's daily loss line resets at the *server's* midnight, which
        the hybrid signal-feed book decouples from the provider clock (binance
        bars stay UTC while the FTMO day runs UTC+2/+3), so the guard follows
        the broker's clock when the adapter can estimate one and falls back to
        the provider's — which keeps every single-venue book byte-for-byte
        (mt5 broker and mt5 provider estimate the same offset; binance venues
        are UTC on both sides)."""
        offset = getattr(self.broker, "clock_offset_s", None)
        if offset is None:
            return self._provider_now()
        return self.clock() + timedelta(seconds=float(offset))

    # ── one cycle ─────────────────────────────────────────────────────────────
    def _check_kill_switch(self) -> bool:
        """Flatten + halt when the kill-switch file exists.  Checked first on
        EVERY cycle (full and manage) so an operator stop lands within one
        manage interval, not one bar."""
        if not self._kill_switch_tripped():
            return False
        self.console.print("[bold red]KILL SWITCH[/bold red] file present: "
                           "flattening and halting")
        self._say(f"cycle {self._cycle}: KILL SWITCH tripped -> flatten + halt")
        snap = self.broker.account_snapshot()
        self._flatten_all(snap, reason="kill_switch")
        self.halted = True
        self._persist()
        return True

    def _check_guard(self, snap):
        """Evaluate the loss lines on the broker's REAL equity; flatten + halt
        on a breach.  Returns the (possibly refreshed) snapshot."""
        decision = self.guard.evaluate(self._venue_now(), snap.equity)
        if decision.flatten:
            if self.analyst is not None:
                self._say(self.analyst.guard_trip(self.guard, snap.equity,
                                                  decision.reason))
            else:
                self._say(f"cycle {self._cycle}: LOSS GUARD {decision.reason} "
                          f"at equity {snap.equity:,.2f} -> flatten + halt new "
                          "entries")
            self._flatten_all(snap, reason=decision.reason)
            snap = self.broker.account_snapshot()
            self.guard.settle(snap.equity)
            self.console.print(f"[bold red]LOSS GUARD[/bold red] {decision.reason}: "
                               "book flattened, new entries halted")
        return snap

    def step(self, *, manage_only: bool = False, sync_to_bar: bool = False) -> None:
        """One cycle.  A FULL cycle scans and may enter (once per closed bar in
        aligned mode); a MANAGE cycle watches only the risk truth that moves
        tick-by-tick between bar closes — kill switch, venue fills / naked
        stops (reconcile), and the loss guard on real account equity — and by
        design cannot scan or open anything."""
        if manage_only:
            self._manage_cycles += 1
            if self._check_kill_switch():
                return
            snap = self.broker.account_snapshot()
            self._reconcile(snap, self.scanner.last_frames)
            snap = self._check_guard(snap)
            self._persist()
            log.debug("manage sweep %d | equity %.2f | free %.2f | open %d",
                      self._manage_cycles, snap.equity, snap.available_balance,
                      len(snap.live_positions()))
            return

        cfg = self.cfg
        self._cycle += 1
        # 1) kill switch (always first)
        if self._check_kill_switch():
            return

        # 2) scan (same pipeline as backtest/paper).  The kwarg is only passed
        #    when syncing so simple scanner stand-ins keep working unchanged.
        signals = (self.scanner.scan_once(sync_to_bar=True) if sync_to_bar
                   else self.scanner.scan_once())
        frames = self.scanner.last_frames
        last_price = {s: float(f["close"].iloc[-1]) for s, f in frames.items()}
        diagnostics = getattr(self.scanner, "last_diagnostics", None)
        if self.analyst is not None and diagnostics is not None:
            # The analyst journal: the cycle's full written assessment — market
            # posture, per-symbol gate-by-gate reasoning, and (for fired
            # signals) the score arithmetic and level construction.
            self._say(self.analyst.scan_brief(
                self._cycle, diagnostics, signals,
                weights=cfg.score_weights, risk_cfg=cfg.risk))
        elif signals:
            self._say("cycle {n}: scan -> {k} setup(s): {lst}".format(
                n=self._cycle, k=len(signals),
                lst=", ".join(f"{s.symbol} {s.direction} score={s.score:.0f}"
                              for s in sorted(signals, key=lambda x: -x.score))))
        else:
            self._say(f"cycle {self._cycle}: scan -> no qualifying setups "
                      f"across {len(frames)} symbol(s)")
        laggards = getattr(self.scanner, "last_laggards", None)
        if laggards:
            self._say(f"bar sync: {', '.join(sorted(laggards))} had not published "
                      "the freshly closed bar — evaluated their previous bar; an "
                      "early rescan is scheduled")

        # 3) settle fills: advance the in-memory exchange with the new marks so
        #    resting brackets fire (a real venue already did this — no-op).
        for rep in self.broker.settle_marks(last_price):
            self._event("FILL", symbol=rep.symbol, role=rep.role.value,
                        type=rep.type.value, qty=rep.executed_qty,
                        price=rep.avg_price)

        snap = self.broker.account_snapshot()

        # 4) reconcile (naked-stop re-arm, OCO cleanup, orphan alert)
        self._reconcile(snap, frames)

        # 5) loss guard on REAL equity
        snap = self._check_guard(snap)

        # 6) bank the by-price TP1 on hedging venues (a resting reduce-only
        #    limit would open a hedge leg there), then trail server-side stops
        #    (closed-bar chandelier — new data arrives only on full cycles, so
        #    manage cycles never move a stop)
        self._manage_tp1(snap, frames)
        if cfg.live.trail_enabled:
            self._trail(snap, frames)

        # 7) open new positions
        self._enter(signals, snap, last_price)
        if signals:
            # Re-snapshot so the status table and the cycle wrap report the
            # book as it stands AFTER this cycle's entries, not before them.
            snap = self.broker.account_snapshot()

        self.ledger.flush()
        self._persist()
        self._print_status(snap)

        # per-cycle heartbeat to the persistent log (equity / exposure / guard)
        max_open = cfg.live.max_open_positions or cfg.risk.max_open_positions
        live = snap.live_positions()
        gross = sum(p.notional for p in live.values())
        next_close = (self._sched.next_signal_time(self.clock())
                      if self._sched is not None and self._sched.align else None)
        if self.analyst is not None:
            self._say(self.analyst.heartbeat(
                self._cycle, equity=snap.equity, free=snap.available_balance,
                n_open=len(live), max_open=max_open, gross=gross,
                guard=self.guard, entries_halted=self.guard.entries_blocked,
                gross_cap=cfg.live.max_gross_exposure, next_close=next_close))
        else:
            self._say(
                "cycle {n} done | equity {eq:,.2f} | free {fr:,.2f} | open {no}/{mx} "
                "| gross {gr:,.0f} ({lev:.2f}x) | throttle {th:.2f}{halt}{nxt}".format(
                    n=self._cycle, eq=snap.equity, fr=snap.available_balance,
                    no=len(live), mx=max_open, gr=gross,
                    lev=(gross / snap.equity if snap.equity > 0 else 0.0),
                    th=self.guard.risk_scale(snap.equity),
                    halt=" | ENTRIES HALTED" if self.guard.entries_blocked else "",
                    nxt=(f" | next signal scan {next_close:%H:%M:%S} UTC"
                         if next_close is not None else "")))

    # ── reconciliation actions ────────────────────────────────────────────────
    def _reconcile(self, snap, frames) -> None:
        report = self.reconciler.reconcile(snap, set(self.managed))
        if not report.clean:
            log.info("reconcile: %s", report.to_dict())
            self._event("RECONCILE", **report.to_dict())

        # Managed positions that closed on the venue: finalize + clean siblings.
        for sym in report.closed:
            meta = self.managed.pop(sym, {})
            try:
                self.broker.cancel_all(sym)  # cancel OCO leftovers (no native OCO)
            except BrokerError as exc:
                log.warning("cancel_all on closed %s failed: %s", sym, exc)
            self.console.print(f"[bold]CLOSED[/bold] {sym} "
                               f"({meta.get('direction', '?')}) — finalized + cleaned")
            self._say(f"CLOSED {sym} ({meta.get('direction', '?')}) — exit filled on "
                      f"the venue; finalized + OCO siblings cancelled")
            self._event("POSITION_CLOSED", symbol=sym,
                        signal_id=meta.get("signal_id", ""))

        # Stale orders on a flat/unmanaged symbol: cancel them.
        for sym in report.stale_orders:
            if sym in self.managed:
                continue  # a managed position legitimately rests orders
            try:
                self.broker.cancel_all(sym)
                self._event("CANCEL_STALE", symbol=sym)
            except BrokerError as exc:
                log.warning("cancel stale orders on %s failed: %s", sym, exc)

        # Naked positions (no protective stop): re-arm IMMEDIATELY.
        for sym in report.protective_gaps:
            self._rearm_stop(sym, snap, frames)

        # Orphans (live position we don't manage): alert loudly.
        for sym in report.orphans:
            self.console.print(f"[bold yellow]ORPHAN[/bold yellow] live position "
                               f"on {sym} not managed by this engine")
            self._event("ORPHAN", symbol=sym)

    def _rearm_stop(self, sym, snap, frames) -> None:
        """Re-place a protective STOP_MARKET for a position that has none."""
        pos = snap.position(sym)
        if pos is None or pos.is_flat:
            return
        filters = self.broker.exchange_filters(sym)
        meta = self.managed.get(sym)
        if meta is not None:
            stop_px = meta["stop"]
            signal_id = meta.get("signal_id", sym)
            seq = meta.get("trail_seq", 0) + 1
            meta["trail_seq"] = seq
        else:
            # Orphan protection: an emergency stop at stop_atr_mult*ATR from entry
            # (only if we can see an ATR for the symbol; else alert-only).
            if not self.cfg.live.protect_orphans:
                return
            fdf = frames.get(sym)
            if fdf is None or "atr" not in fdf or not len(fdf):
                self.console.print(f"[bold red]NAKED ORPHAN[/bold red] {sym}: no "
                                   "ATR available to size an emergency stop")
                return
            atr = float(fdf["atr"].iloc[-1])
            s = dir_sign(pos.direction)
            stop_px = pos.entry_price - s * self.cfg.risk.stop_atr_mult * atr
            signal_id = f"orphan-{sym}"
            seq = 1
        exit_side = OrderSide.for_exit(pos.direction)
        stop_px = filters.round_stop_price(stop_px, exit_side)
        req = self.planner.stop_replacement(signal_id, sym, pos.direction, stop_px, seq)
        try:
            rep = self.broker.place_order(req)
            self._record(rep, signal_id=signal_id)
            self.console.print(f"[bold green]RE-ARMED STOP[/bold green] {sym} @ {stop_px}")
            self._say(f"RE-ARMED naked-position stop {sym} @ {stop_px:,.6g}")
            self._event("REARM_STOP", symbol=sym, stop=stop_px)
        except OrderRejected as exc:
            log.error("could not re-arm stop on %s: %s", sym, exc)
            self.console.print(f"[bold red]STOP RE-ARM FAILED[/bold red] {sym}: {exc}")

    # ── trailing ──────────────────────────────────────────────────────────────
    def _trail(self, snap, frames) -> None:
        # On a HEDGING venue the partial TP1 is skipped (no qty reduction), so the
        # trail activates by price instead; a NETTING venue's real TP1 fill reduces
        # qty, so the qty-based test below is authoritative there (and matches the
        # backtest simulator — the price path could otherwise trip it early).
        hedging = getattr(self.broker, "hedging", False)
        for sym, meta in list(self.managed.items()):
            pos = snap.position(sym)
            if pos is None or pos.is_flat:
                continue
            fdf = frames.get(sym)
            if fdf is None or not len(fdf):
                continue
            close = float(fdf["close"].iloc[-1])
            atr = float(fdf["atr"].iloc[-1]) if "atr" in fdf else float("nan")
            direction = meta["direction"]
            s = dir_sign(direction)
            meta["high_water"] = (max(meta.get("high_water", pos.entry_price), close)
                                  if s == 1 else
                                  min(meta.get("high_water", pos.entry_price), close))
            # Match the simulator: trail only after TP1 (unless trail_from_entry).
            tp1_done = abs(pos.qty) < meta.get("init_qty", abs(pos.qty)) - _EPS
            tp1_price = meta.get("tp1_price")
            if hedging and not tp1_done and tp1_price:
                hw = meta["high_water"]
                tp1_done = (hw >= tp1_price) if s == 1 else (hw <= tp1_price)
            meta["tp1_done"] = meta.get("tp1_done", False) or tp1_done
            if not (meta["tp1_done"] or self.cfg.execution.trail_from_entry):
                continue
            filters = self.broker.exchange_filters(sym)
            new_stop = self.planner.trail_stop_price(
                direction, meta["high_water"], atr, meta["stop"], filters)
            if new_stop is None:
                continue
            self._replace_stop(sym, meta, new_stop, snap, frames, event="TRAIL")

    def _replace_stop(self, sym, meta, new_stop, snap, frames,
                      event: str = "TRAIL") -> None:
        """Replace the resting protective stop with a tighter one: cancel old,
        place at *new_stop*; on rejection re-arm at the current level."""
        direction = meta["direction"]
        old_cid = client_order_id(meta["signal_id"], OrderRole.STOP,
                                  seq=meta.get("trail_seq", 0))
        try:
            self.broker.cancel_order(sym, old_cid)
        except BrokerError as exc:
            log.warning("%s cancel old stop %s failed: %s", event.lower(), sym, exc)
        seq = meta.get("trail_seq", 0) + 1
        req = self.planner.stop_replacement(meta["signal_id"], sym, direction,
                                            new_stop, seq)
        try:
            rep = self.broker.place_order(req)
            self._record(rep, signal_id=meta["signal_id"])
            meta["stop"] = new_stop
            meta["trail_seq"] = seq
            self._event(event, symbol=sym, stop=new_stop)
        except OrderRejected as exc:
            # Tightened stop rejected (e.g. would immediately trigger): the old
            # stop is already cancelled, so re-arm at the current level.
            log.warning("%s replace on %s rejected (%s); re-arming",
                        event.lower(), sym, exc)
            self._rearm_stop(sym, snap, frames)

    # ── hedging by-price TP1 ──────────────────────────────────────────────────
    def _manage_tp1(self, snap, frames) -> None:
        """Bank the partial TP1 BY PRICE on hedging venues.

        A hedging account cannot rest a reduce-only TP1 limit (the venue would
        open an opposite hedge leg instead of scaling out — the MT5 adapter
        skips it), so this reproduces the simulator's exact structure at the
        bar close: when the freshly closed bar's range touches the TP1 level,
        market-close ``tp1_fraction`` of the initial quantity and, when
        ``breakeven_after_tp1`` is on, ratchet the protective stop to entry.
        The only divergence from the backtest is the fill's liquidity (taker
        instead of maker) — bounded by the spread.  Netting venues keep their
        native resting TP1 and never enter this path."""
        frac = float(self.cfg.execution.tp1_fraction)
        if not getattr(self.broker, "hedging", False) or frac <= 0.0:
            return
        for sym, meta in list(self.managed.items()):
            if meta.get("tp1_banked") or meta.get("tp1_done") \
                    or not meta.get("tp1_price"):
                continue
            pos = snap.position(sym)
            if pos is None or pos.is_flat:
                continue
            fdf = frames.get(sym)
            if fdf is None or not len(fdf) or "high" not in fdf or "low" not in fdf:
                continue
            s = dir_sign(meta["direction"])
            t1 = float(meta["tp1_price"])
            hi = float(fdf["high"].iloc[-1])
            lo = float(fdf["low"].iloc[-1])
            if not ((hi >= t1) if s == 1 else (lo <= t1)):
                continue
            filters = self.broker.exchange_filters(sym)
            init_qty = float(meta.get("init_qty", abs(pos.qty)))
            bank = filters.round_qty(init_qty * frac)
            remainder = abs(pos.qty) - bank
            min_qty = float(getattr(filters, "min_qty", 0) or 0)
            if bank <= 0 or remainder < min_qty:
                bank = abs(pos.qty)   # the simulator's min-remainder fold: close all
            req = self.planner.plan_partial_close(pos, filters, bank,
                                                  signal_id=meta["signal_id"])
            try:
                rep = self.broker.place_order(req)
            except OrderRejected as exc:
                log.warning("TP1 bank on %s rejected: %s (position keeps riding "
                            "its stop/trail/final TP)", sym, exc)
                continue
            self._record(rep, signal_id=meta["signal_id"])
            meta["tp1_banked"] = True
            meta["tp1_done"] = True
            self._event("TP1_BANKED", symbol=sym, qty=rep.executed_qty,
                        price=rep.avg_price, level=t1)
            self._say(f"TP1 banked {sym}: closed {rep.executed_qty:,.6g} @ "
                      f"{rep.avg_price:,.6g} (level {t1:,.6g}, by price on a "
                      "hedging venue)")
            if self.cfg.execution.breakeven_after_tp1:
                entry = float(meta.get("entry_price", pos.entry_price))
                be = filters.round_stop_price(
                    entry, OrderSide.for_exit(meta["direction"]))
                cur = float(meta.get("stop", be))
                if (be > cur) if s == 1 else (be < cur):
                    self._replace_stop(sym, meta, be, snap, frames,
                                       event="BREAKEVEN")

    # ── entries ───────────────────────────────────────────────────────────────
    def _enter(self, signals, snap, last_price) -> None:
        cfg = self.cfg
        max_open = cfg.live.max_open_positions or cfg.risk.max_open_positions
        # snap is a frozen per-cycle snapshot: live positions and the throttle
        # scale are constant across the loop, so compute them once.
        live = snap.live_positions()
        scale = self.guard.risk_scale(snap.equity)
        for sig in sorted(signals, key=lambda s: -s.score):
            if self.guard.entries_blocked:
                self._event("BLOCKED", symbol=sig.symbol,
                            reason=self.guard.block_reason)
                self._say(f"BLOCKED {sig.symbol}: entries halted "
                          f"({self.guard.block_reason})")
                continue
            if sig.symbol in live or sig.symbol in self.managed:
                continue
            # Stale-signal gate: the backtest fills at the NEXT OPEN, i.e.
            # seconds after the signal bar closes.  A signal whose bar closed
            # much longer ago (a restart mid-bar, a long feed outage) is a
            # different trade than the one that was validated — refuse it.
            max_age = cfg.live.max_signal_age_bars
            if max_age > 0:
                tf_s = tf_seconds(sig.timeframe)
                bar_close = sig.ts + timedelta(seconds=tf_s)
                age_s = (self._provider_now() - bar_close).total_seconds()
                if age_s > max_age * tf_s:
                    self._event("BLOCKED", symbol=sig.symbol, reason="stale_signal")
                    self._say(
                        f"BLOCKED {sig.symbol}: stale signal — its bar closed "
                        f"{age_s / 60:.0f} min ago, past the entry window of "
                        f"{max_age:.2f} bars ({max_age * tf_s / 60:.0f} min); a "
                        "late market entry would not be the validated next-open fill")
                    continue
            if len(live) >= max_open:
                self._say(f"BLOCKED {sig.symbol}: at max_open_positions ({max_open})")
                break
            filters = self.broker.exchange_filters(sig.symbol)
            leg_scale = scale * float(
                cfg.risk.strategy_risk_scale.get(sig.strategy, 1.0))
            plan = self.planner.plan_entry(
                sig, filters, snap.equity,
                available_margin=snap.available_balance, scale=leg_scale)
            if plan is None:
                self._event("BLOCKED", symbol=sig.symbol, reason="unsizeable")
                self._say(f"BLOCKED {sig.symbol}: unsizeable (below min lot / no margin)")
                continue
            if self.analyst is not None:
                # The sizing arithmetic, step by step, before the ticket goes out.
                self._say(self.analyst.sizing_walkthrough(
                    sig, equity=snap.equity, risk_cfg=self.cfg.risk, scale=leg_scale,
                    plan_qty=plan.qty, notional=plan.notional,
                    leverage=self.planner.leverage,
                    available_margin=snap.available_balance))
            ok, reason, detail = self._risk_gate(plan, snap)
            if not ok:
                self.console.print(f"[yellow]RISK GATE[/yellow] {sig.symbol} blocked: {reason}")
                self._event("BLOCKED", symbol=sig.symbol, reason=reason)
                if self.analyst is not None:
                    self._say(self.analyst.gate_block(sig.symbol, reason, detail))
                else:
                    self._say(f"BLOCKED {sig.symbol}: risk gate ({reason})")
                continue
            self._open(plan, sig, filters, snap.equity)

    def _risk_gate(self, plan, snap) -> tuple[bool, str, str]:
        """Pre-trade operational risk checks (in addition to strategy sizing).
        Returns (allowed, reason, detail) — *detail* carries the arithmetic
        behind the verdict for the analyst journal."""
        cfg = self.cfg
        equity = snap.equity
        if equity <= 0:
            return False, "non_positive_equity", f"account equity is {equity:,.2f}"
        # free-margin floor
        floor = cfg.live.min_free_margin_frac * equity
        if snap.available_balance < floor:
            return False, "insufficient_free_margin", (
                f"free margin {snap.available_balance:,.2f} is below the floor "
                f"{cfg.live.min_free_margin_frac:.0%} × equity {equity:,.2f} "
                f"= {floor:,.2f}")
        # per-position notional cap
        cap = cfg.live.max_position_notional or (cfg.risk.max_position_pct * equity)
        if cap > 0 and plan.notional > cap * 1.0001:
            return False, f"notional>{cap:.0f}", (
                f"order notional {plan.notional:,.2f} exceeds the per-position "
                f"cap {cap:,.2f}")
        # gross exposure cap
        if cfg.live.max_gross_exposure > 0:
            gross = sum(p.notional for p in snap.live_positions().values())
            if (gross + plan.notional) / equity > cfg.live.max_gross_exposure:
                return False, "gross_exposure_cap", (
                    f"gross exposure would rise to (open {gross:,.2f} + new "
                    f"{plan.notional:,.2f}) / equity {equity:,.2f} = "
                    f"{(gross + plan.notional) / equity:.2f}x against a "
                    f"{cfg.live.max_gross_exposure:.2f}x ceiling")
        return True, "", ""

    def _open(self, plan, sig, filters, equity: float = 0.0) -> None:
        """Place the entry, then (on fill) arm the protective bracket."""
        try:
            entry = self.broker.place_order(plan.entry)
        except OrderRejected as exc:
            self.console.print(f"[red]ENTRY REJECTED[/red] {sig.symbol}: {exc}")
            self._say(f"ENTRY REJECTED {sig.symbol}: {exc}")
            self._event("ENTRY_REJECTED", symbol=sig.symbol, reason=str(exc))
            return
        self._record(entry, signal_id=sig.signal_id)
        filled = entry.executed_qty
        if entry.status not in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED) \
                or filled <= 0:
            self.console.print(f"[yellow]ENTRY NOT FILLED[/yellow] {sig.symbol} "
                               f"({entry.status.value})")
            return

        # Arm protection sized to the ACTUAL fill — the position is never naked.
        protection = self.planner.plan_protection(plan, filled, filters)
        armed = 0
        for req in protection:
            try:
                rep = self.broker.place_order(req)
                self._record(rep, signal_id=sig.signal_id)
                armed += 1
            except OrderRejected as exc:
                log.error("could not place %s for %s: %s", req.role.value, sig.symbol, exc)
        if armed == 0:
            # We hold a position with NO protection — this is an emergency.  Close
            # it immediately rather than carry naked risk.
            self.console.print(f"[bold red]NO PROTECTION ARMED[/bold red] {sig.symbol}: "
                               "closing the just-opened position for safety")
            snap = self.broker.account_snapshot()
            self._flatten_symbol(snap.position(sig.symbol), filters, "no_protection")
            return

        avg = entry.avg_price or sig.entry
        stop_px = filters.round_stop_price(plan.stop_price, OrderSide.for_exit(sig.direction))
        self.managed[sig.symbol] = {
            "signal_id": sig.signal_id, "direction": sig.direction,
            "init_qty": filled, "entry_price": avg, "atr": float(sig.atr),
            "stop": stop_px,
            # TP1 price is kept so the trail can activate by price on venues where
            # the partial TP1 does not reduce qty (hedging MT5 accounts).
            "tp1_price": float(plan.targets[0]) if plan.targets else None,
            "high_water": avg, "trail_seq": 0, "tp1_done": False,
        }
        notional = abs(filled) * float(avg)
        eff_lev = (notional / equity) if equity > 0 else 0.0
        self.console.print(
            f"[bold green]OPEN[/bold green] {sig.direction} {sig.symbol} "
            f"qty {filled:,.6g} @ {avg:,.6g} stop {stop_px:,.6g} "
            f"notional ${notional:,.0f} ({eff_lev:.2f}x) "
            f"({sig.strategy}, score {sig.score:.0f}) +{armed} protective orders")
        self._say(
            f"OPEN {sig.direction} {sig.symbol} qty={filled:,.6g} @ {avg:,.6g} "
            f"stop={stop_px:,.6g} notional=${notional:,.0f} eff_lev={eff_lev:.2f}x "
            f"risk={self.cfg.risk.risk_per_trade*100:.2f}% score={sig.score:.0f} "
            f"[{sig.strategy}] +{armed} protective order(s)")
        self._event("OPEN", symbol=sig.symbol, direction=sig.direction, qty=filled,
                    entry=avg, stop=stop_px, notional=notional, eff_leverage=eff_lev,
                    signal_id=sig.signal_id)

    # ── flatten ───────────────────────────────────────────────────────────────
    def _flatten_symbol(self, pos, filters, reason) -> None:
        if pos is None or pos.is_flat:
            return
        try:
            self.broker.cancel_all(pos.symbol)
        except BrokerError as exc:
            log.warning("cancel_all before flatten %s failed: %s", pos.symbol, exc)
        req = self.planner.plan_flatten(pos, filters, signal_id=f"flat-{pos.symbol}")
        try:
            rep = self.broker.place_order(req)
            self._record(rep)
            self._say(f"FLATTEN {pos.symbol} ({pos.direction}) qty={abs(pos.qty):,.6g} "
                      f"reason={reason}")
            self._event("FLATTEN", symbol=pos.symbol, reason=reason, qty=abs(pos.qty))
        except OrderRejected as exc:
            log.error("flatten %s failed: %s", pos.symbol, exc)
        self.managed.pop(pos.symbol, None)

    def _flatten_all(self, snap, reason) -> None:
        live = list(snap.live_positions().items())
        for sym, pos in live:
            filters = self.broker.exchange_filters(sym)
            self._flatten_symbol(pos, filters, reason)
        # advance the in-memory exchange so the reduce-only markets fill (a real
        # venue already settled them — no-op).
        self.broker.settle_marks({sym: (pos.mark_price or pos.entry_price)
                                  for sym, pos in live})

    def flatten_all(self) -> None:
        """Public emergency flatten (used by `breakq flatten`)."""
        snap = self.broker.account_snapshot()
        self._flatten_all(snap, reason="manual_flatten")
        self._persist()

    def reconcile_once(self) -> dict:
        """One-shot reconciliation + report (used by `breakq reconcile`).  Re-arms
        naked stops and cleans stale orders, then returns the diff."""
        snap = self.broker.account_snapshot()
        report = self.reconciler.reconcile(snap, set(self.managed))
        self._reconcile(snap, frames={})
        self._persist()
        self._print_status(snap)
        return report.to_dict()

    # ── kill switch ────────────────────────────────────────────────────────────
    def _kill_switch_tripped(self) -> bool:
        ksf = self.cfg.live.kill_switch_file
        return bool(ksf) and os.path.exists(ksf)

    # ── status ─────────────────────────────────────────────────────────────────
    def _print_status(self, snap) -> None:
        title = (f"LIVE [{'DRY-RUN' if self.dry_run else self.broker.name}] "
                 f"equity {snap.equity:,.2f} | free {snap.available_balance:,.2f}")
        table = Table(title=title)
        for col in ("symbol", "dir", "qty", "entry", "mark", "uPnL", "liq"):
            table.add_column(col)
        for sym, p in snap.live_positions().items():
            table.add_row(sym, p.direction, f"{p.qty:,.6g}", f"{p.entry_price:,.6g}",
                          f"{p.mark_price:,.6g}", f"{p.unrealized_pnl:,.2f}",
                          f"{p.liquidation_price:,.6g}")
        self.console.print(table)
        if snap.open_orders:
            self.console.print(f"[dim]{len(snap.open_orders)} resting protective "
                               f"order(s) on the exchange[/dim]")

    # ── run loop ───────────────────────────────────────────────────────────────
    def run(self, poll_seconds: int | None = None, once: bool = False) -> None:
        """The live loop.  Bar-aligned by default: a FULL cycle (scan -> enter)
        fires once per bar close (+grace, on the provider's clock), MANAGE
        sweeps watch the venue every ``live.manage_poll_seconds`` in between,
        laggard bars trigger an early rescan, and failed cycles retry on a
        jittered exponential backoff.  An explicit *poll_seconds* (the CLI
        --poll) forces the legacy fixed-interval loop of full cycles."""
        cfg = self.cfg
        align = cfg.scan.align_to_bar and not poll_seconds
        self._sched = CycleScheduler(
            cfg.scan.timeframe, align=align,
            grace_s=cfg.scan.bar_close_grace_s,
            manage_every_s=float(cfg.live.manage_poll_seconds),
            poll_s=poll_seconds or cfg.live.poll_seconds or cfg.scan.poll_seconds,
            offset_fn=self._clock_offset)
        kind = SIGNAL          # the startup cycle is always a full assessment
        rescans = 0
        pending_rescan = False
        while True:
            started = self.clock()
            try:
                self.step(manage_only=(kind == MANAGE),
                          sync_to_bar=align and kind != MANAGE)
                self._consec_errors = 0
            except Exception:  # noqa: BLE001 - the loop must survive transient errors
                self._consec_errors += 1
                log.exception("live cycle failed (%d consecutive)", self._consec_errors)
                if once:
                    raise
                if self._consec_errors >= cfg.live.max_consecutive_errors:
                    self.console.print(
                        "[bold red]CIRCUIT BREAKER[/bold red] too many consecutive "
                        "errors; attempting a safety flatten and halting")
                    try:
                        self.flatten_all()
                    except Exception:  # noqa: BLE001
                        log.exception("safety flatten failed")
                    raise
                # retry the SAME kind of cycle after a jittered backoff
                time.sleep(self._sched.backoff_s(self._consec_errors))
                continue
            if self.halted:
                self.console.print("[dim]halted.[/dim]")
                return
            if once:
                return
            if kind != MANAGE:
                # rescan bookkeeping happens only on full cycles: a bar-close
                # cycle resets the budget, each executed rescan consumes it.
                rescans = rescans + 1 if kind == RESCAN else 0
                pending_rescan = (bool(getattr(self.scanner, "last_laggards", None))
                                  and rescans < MAX_RESCANS_PER_BAR)
            # Legacy fixed polling anchors on the cycle START (start-to-start =
            # poll, as before); aligned wakes are absolute boundaries.
            anchor = self.clock() if align else started
            wake, kind = self._sched.next_wake(anchor, rescan=pending_rescan)
            log.debug("next %s cycle at %s", kind,
                      wake.strftime("%Y-%m-%d %H:%M:%S UTC"))
            sleep_until(wake)
