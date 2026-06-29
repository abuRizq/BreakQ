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
from datetime import datetime, timezone

from rich.console import Console
from rich.table import Table

from breakq.shared.config import EngineConfig
from breakq.domain.models import dir_sign
from breakq.domain.execution import OrderPlanner, Reconciler, client_order_id
from breakq.domain.execution.orders import (
    BrokerError, OrderRejected, OrderRole, OrderSide, OrderStatus,
)
from breakq.domain.risk import LossGuard
from breakq.domain.telemetry import NullLedgerWriter

log = logging.getLogger(__name__)

_EPS = 1e-9


class LiveTrader:
    def __init__(self, scanner, broker, cfg: EngineConfig, *, store=None,
                 console: Console | None = None, ledger=None,
                 dry_run: bool = True):
        self.scanner = scanner
        self.broker = broker
        self.cfg = cfg
        self.store = store
        self.console = console or Console()
        self.ledger = ledger or NullLedgerWriter()
        self.dry_run = dry_run
        self.planner = OrderPlanner(cfg.risk, cfg.execution,
                                    leverage=cfg.live.leverage, id_prefix="bq")
        self.reconciler = Reconciler()
        self._consec_errors = 0
        self.halted = False

        snap = broker.account_snapshot()
        self.guard = LossGuard(cfg.risk.daily_brake, snap.equity)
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

    # ── preflight ─────────────────────────────────────────────────────────────
    def preflight(self) -> None:
        """Set leverage per symbol and run the broker's connectivity/safety
        checks (real venue only).  Raises on a hard failure so we never start
        trading a misconfigured account."""
        preflight = getattr(self.broker, "preflight", None)
        if callable(preflight):
            diag = preflight()
            self.console.print(f"[bold green]preflight OK[/bold green] {diag}")
            log.info("preflight: %s", diag)
        for sym in self.cfg.scan.symbols:
            try:
                self.broker.set_leverage(sym, self.cfg.live.leverage)
            except BrokerError as exc:
                log.warning("could not set leverage for %s: %s", sym, exc)
        if self.cfg.live.reconcile_on_start:
            snap = self.broker.account_snapshot()
            self._reconcile(snap, frames={})

    # ── one cycle ─────────────────────────────────────────────────────────────
    def step(self) -> None:
        cfg = self.cfg
        # 1) kill switch (always first)
        if self._kill_switch_tripped():
            self.console.print("[bold red]KILL SWITCH[/bold red] file present: "
                               "flattening and halting")
            snap = self.broker.account_snapshot()
            self._flatten_all(snap, reason="kill_switch")
            self.halted = True
            self._persist()
            return

        # 2) scan (same pipeline as backtest/paper)
        signals = self.scanner.scan_once()
        frames = self.scanner.last_frames
        last_price = {s: float(f["close"].iloc[-1]) for s, f in frames.items()}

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
        now_ts = max(frames.values(), key=len).index[-1] if frames else \
            datetime.now(timezone.utc)
        decision = self.guard.evaluate(now_ts, snap.equity)
        if decision.flatten:
            self._flatten_all(snap, reason=decision.reason)
            snap = self.broker.account_snapshot()
            self.guard.settle(snap.equity)
            self.console.print(f"[bold red]LOSS GUARD[/bold red] {decision.reason}: "
                               "book flattened, new entries halted")

        # 6) trail server-side stops
        if cfg.live.trail_enabled:
            self._trail(snap, frames)

        # 7) open new positions
        self._enter(signals, snap, last_price)

        self.ledger.flush()
        self._persist()
        self._print_status(snap)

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
            self._event("REARM_STOP", symbol=sym, stop=stop_px)
        except OrderRejected as exc:
            log.error("could not re-arm stop on %s: %s", sym, exc)
            self.console.print(f"[bold red]STOP RE-ARM FAILED[/bold red] {sym}: {exc}")

    # ── trailing ──────────────────────────────────────────────────────────────
    def _trail(self, snap, frames) -> None:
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
            meta["tp1_done"] = meta.get("tp1_done", False) or tp1_done
            if not (meta["tp1_done"] or self.cfg.execution.trail_from_entry):
                continue
            filters = self.broker.exchange_filters(sym)
            new_stop = self.planner.trail_stop_price(
                direction, meta["high_water"], atr, meta["stop"], filters)
            if new_stop is None:
                continue
            # Replace the resting stop: cancel old, place tighter.
            old_cid = client_order_id(meta["signal_id"], OrderRole.STOP,
                                      seq=meta.get("trail_seq", 0))
            try:
                self.broker.cancel_order(sym, old_cid)
            except BrokerError as exc:
                log.warning("trail cancel old stop %s failed: %s", sym, exc)
            seq = meta.get("trail_seq", 0) + 1
            req = self.planner.stop_replacement(meta["signal_id"], sym, direction,
                                                new_stop, seq)
            try:
                rep = self.broker.place_order(req)
                self._record(rep, signal_id=meta["signal_id"])
                meta["stop"] = new_stop
                meta["trail_seq"] = seq
                self._event("TRAIL", symbol=sym, stop=new_stop)
            except OrderRejected as exc:
                # Tightened stop rejected (e.g. would immediately trigger): the old
                # stop is already cancelled, so re-arm at the current level.
                log.warning("trail replace on %s rejected (%s); re-arming", sym, exc)
                self._rearm_stop(sym, snap, frames)

    # ── entries ───────────────────────────────────────────────────────────────
    def _enter(self, signals, snap, last_price) -> None:
        cfg = self.cfg
        max_open = cfg.live.max_open_positions or cfg.risk.max_open_positions
        # snap is a frozen per-cycle snapshot: live positions and the throttle
        # scale are constant across the loop, so compute them once.
        live = snap.live_positions()
        scale = self.guard.throttle_scale(snap.equity)
        for sig in sorted(signals, key=lambda s: -s.score):
            if self.guard.entries_blocked:
                self._event("BLOCKED", symbol=sig.symbol,
                            reason=self.guard.block_reason)
                continue
            if sig.symbol in live or sig.symbol in self.managed:
                continue
            if len(live) >= max_open:
                break
            filters = self.broker.exchange_filters(sig.symbol)
            plan = self.planner.plan_entry(
                sig, filters, snap.equity,
                available_margin=snap.available_balance, scale=scale)
            if plan is None:
                self._event("BLOCKED", symbol=sig.symbol, reason="unsizeable")
                continue
            ok, reason = self._risk_gate(plan, snap)
            if not ok:
                self.console.print(f"[yellow]RISK GATE[/yellow] {sig.symbol} blocked: {reason}")
                self._event("BLOCKED", symbol=sig.symbol, reason=reason)
                continue
            self._open(plan, sig, filters)

    def _risk_gate(self, plan, snap) -> tuple[bool, str]:
        """Pre-trade operational risk checks (in addition to strategy sizing).
        Returns (allowed, reason)."""
        cfg = self.cfg
        equity = snap.equity
        if equity <= 0:
            return False, "non_positive_equity"
        # free-margin floor
        if snap.available_balance < cfg.live.min_free_margin_frac * equity:
            return False, "insufficient_free_margin"
        # per-position notional cap
        cap = cfg.live.max_position_notional or (cfg.risk.max_position_pct * equity)
        if cap > 0 and plan.notional > cap * 1.0001:
            return False, f"notional>{cap:.0f}"
        # gross exposure cap
        if cfg.live.max_gross_exposure > 0:
            gross = sum(p.notional for p in snap.live_positions().values())
            if (gross + plan.notional) / equity > cfg.live.max_gross_exposure:
                return False, "gross_exposure_cap"
        return True, ""

    def _open(self, plan, sig, filters) -> None:
        """Place the entry, then (on fill) arm the protective bracket."""
        try:
            entry = self.broker.place_order(plan.entry)
        except OrderRejected as exc:
            self.console.print(f"[red]ENTRY REJECTED[/red] {sig.symbol}: {exc}")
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
        self.managed[sig.symbol] = {
            "signal_id": sig.signal_id, "direction": sig.direction,
            "init_qty": filled, "entry_price": avg, "atr": float(sig.atr),
            "stop": filters.round_stop_price(
                plan.stop_price, OrderSide.for_exit(sig.direction)),
            "high_water": avg, "trail_seq": 0, "tp1_done": False,
        }
        self.console.print(
            f"[bold green]OPEN[/bold green] {sig.direction} {sig.symbol} "
            f"qty {filled:,.6g} @ {avg:,.6g} stop {self.managed[sig.symbol]['stop']:,.6g} "
            f"({sig.strategy}, score {sig.score:.0f}) +{armed} protective orders")
        self._event("OPEN", symbol=sig.symbol, direction=sig.direction, qty=filled,
                    entry=avg, stop=self.managed[sig.symbol]["stop"],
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
        poll = poll_seconds or self.cfg.live.poll_seconds or self.cfg.scan.poll_seconds
        while True:
            started = time.time()
            try:
                self.step()
                self._consec_errors = 0
            except Exception:  # noqa: BLE001 - the loop must survive transient errors
                self._consec_errors += 1
                log.exception("live cycle failed (%d consecutive)", self._consec_errors)
                if once:
                    raise
                if self._consec_errors >= self.cfg.live.max_consecutive_errors:
                    self.console.print(
                        "[bold red]CIRCUIT BREAKER[/bold red] too many consecutive "
                        "errors; attempting a safety flatten and halting")
                    try:
                        self.flatten_all()
                    except Exception:  # noqa: BLE001
                        log.exception("safety flatten failed")
                    raise
            if self.halted:
                self.console.print("[dim]halted.[/dim]")
                return
            if once:
                return
            time.sleep(max(1.0, poll - (time.time() - started)))
