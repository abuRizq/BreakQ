"""Live market scanner: fetch closed bars, sanitize them, evaluate strategies
on the most recent closed bar, score, dedupe (cooldown) and emit signals.

Candle management (industry-standard live hygiene):

* every fetched window passes through ``domain.candles.sanitize_ohlcv`` before
  any indicator sees it (ordering/duplicates repaired, corrupt rows dropped,
  a leaked still-forming candle removed — the live no-lookahead guard);
* staleness is judged on the *provider's* clock (``clock_offset_s`` — an MT5
  server stamps bars in its own timezone);
* when a cycle is bar-aligned (``sync_to_bar=True``), symbols whose expected
  freshly-closed bar has not been published yet are re-fetched a few times so
  the whole cross-section — and its relative-strength ranking — evaluates the
  SAME bar; symbols still lagging are surfaced in ``last_laggards`` so the
  loops can schedule an early rescan instead of waiting a full bar.
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timedelta, timezone

import pandas as pd

from breakq.shared.config import EngineConfig
from breakq.domain.candles import sanitize_ohlcv
from breakq.domain.ports import DataError, DataProvider
from breakq.domain.fundamentals import NullFundamentalGate
from breakq.domain.narration import (
    BELOW_MIN_SCORE, COOLDOWN, DISABLED, QUALIFIED, REJECTED, VETOED,
    GateCheck, ScanDiagnostics, SetupDiagnosis,
)
from breakq.domain.telemetry.snapshot import build_signal_row
from breakq.domain.telemetry import NullLedgerWriter
from breakq.domain.models import Signal
from breakq.domain.signals import build_signal, enrich, rs_rank
from breakq.domain.signals.scoring import rs_component
from breakq.shared.timeframes import latest_closed_bar_open, tf_seconds
from .cadence import MAX_RESCANS_PER_BAR, RESCAN, CycleScheduler, sleep_until

log = logging.getLogger(__name__)

MIN_BARS = 60
TREND_FILTER_BARS = 210
MAX_STALE_BARS = 3  # reject series whose last closed bar is older than this


class Scanner:
    def __init__(self, provider: DataProvider, strategies: list, cfg: EngineConfig,
                 store=None, notifier=None, ledger=None, fundamentals=None,
                 collect_diagnostics: bool = True, clock=None):
        self.provider = provider
        self.strategies = strategies
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.ledger = ledger or NullLedgerWriter()
        self.fundamentals = fundamentals or NullFundamentalGate()
        # Injectable wall clock (aware UTC) so cadence/staleness are testable.
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.last_frames: dict = {}
        # Symbols whose expected freshly-closed bar was still unpublished after
        # the in-cycle bar-sync retries (they evaluated their previous bar this
        # cycle); the loops use this to schedule an early rescan.
        self.last_laggards: set[str] = set()
        # Full decision record of the most recent cycle (why every setup was or
        # wasn't traded), consumed by the narration layer.  Collection is a few
        # scalar reads per (symbol, strategy, direction) — negligible next to
        # the fetch + enrich work — and never alters signal behavior.
        self.collect_diagnostics = collect_diagnostics
        self.last_diagnostics: ScanDiagnostics | None = None
        self._last_emit: dict[tuple, object] = {}  # (sym, strat, dir) -> bar ts
        if cfg.scan.lookback_bars < TREND_FILTER_BARS:
            log.warning(
                "scan.lookback_bars=%d < %d: the EMA-200 trend filter will never "
                "be satisfied and trend-filtered strategies will not fire",
                cfg.scan.lookback_bars, TREND_FILTER_BARS,
            )

    def _in_cooldown(self, sig: Signal) -> bool:
        cooldown = timedelta(seconds=self.cfg.scan.cooldown_bars * tf_seconds(sig.timeframe))
        key = (sig.symbol, sig.strategy, sig.direction)
        last = self._last_emit.get(key)
        if last is not None and sig.ts - last < cooldown:
            return True
        if self.store is not None:
            since = (sig.ts - cooldown).isoformat()
            if self.store.has_recent_signal(sig.symbol, sig.strategy, sig.direction, since):
                return True
        return False

    @staticmethod
    def _snapshot(fdf) -> dict:
        """Small per-symbol feature snapshot of the evaluated bar, for the
        narrator's market-posture read (plain floats; NaN passes through)."""
        row = fdf.iloc[-1]
        return {k: float(row[k])
                for k in ("close", "ema_trend", "adx", "rsi", "vol_z", "atr")
                if k in fdf.columns}

    @staticmethod
    def _explain_safe(strat, sdf, i: int, direction: str) -> list:
        """Gate diagnostics must never break the scan."""
        try:
            return strat.explain(sdf, i, direction)
        except Exception:  # noqa: BLE001
            log.exception("gate diagnostics failed: %s %s", strat.name, direction)
            return []

    # ── candle management (fetch + hygiene + bar sync) ────────────────────────
    def _clock_offset(self) -> float:
        """The provider's bar-stamping clock offset vs UTC (0 when unknown)."""
        return float(getattr(self.provider, "clock_offset_s", 0.0) or 0.0)

    def _expected_bar_open(self, tf: str) -> pd.Timestamp:
        """Provider-stamped open of the newest bar that must be CLOSED by now —
        the bar a bar-aligned cycle is expected to evaluate on every symbol."""
        provider_now = self.clock() + timedelta(seconds=self._clock_offset())
        return pd.Timestamp(latest_closed_bar_open(provider_now, tf))

    def _fetch_frame(self, sym: str, tf: str, diag) -> pd.DataFrame | None:
        """Fetch + sanitize one symbol's raw (un-enriched) window; None (with
        the skip reason recorded) when the symbol is unusable this cycle."""
        cfg = self.cfg

        def _skip(reason: str) -> None:
            log.warning("skipping %s: %s", sym, reason)
            if diag is not None:
                diag.skipped[sym] = reason

        try:
            df = self.provider.fetch_ohlcv(sym, tf, limit=cfg.scan.lookback_bars)
        except DataError as exc:
            _skip(f"data error ({exc})")
            return None
        # Untrusted live input -> one hygiene gate before any indicator sees it.
        df, audit = sanitize_ohlcv(df, sym, tf, now=pd.Timestamp(self.clock()),
                                   clock_offset_s=self._clock_offset())
        if audit.fatal:
            _skip(f"unusable candles ({audit.fatal})")
            return None
        if audit.issues:
            log.warning("candle hygiene %s %s: %s", sym, tf, "; ".join(audit.issues))
        if len(df) < MIN_BARS:
            _skip(f"only {len(df)} bars of history (need >= {MIN_BARS})")
            return None
        # Staleness on the PROVIDER's clock (MT5 stamps bars in server time).
        provider_now = pd.Timestamp(self.clock()) + pd.Timedelta(seconds=self._clock_offset())
        age = provider_now - df.index[-1]
        if age > timedelta(seconds=(MAX_STALE_BARS + 1) * tf_seconds(tf)):
            _skip(f"stale data — last closed bar {df.index[-1]} (delisted/halted?)")
            return None
        return df

    def scan_once(self, *, sync_to_bar: bool = False) -> list[Signal]:
        cfg = self.cfg
        tf = cfg.scan.timeframe
        diag = (ScanDiagnostics(timeframe=tf, universe=tuple(cfg.scan.symbols))
                if self.collect_diagnostics else None)
        self.last_laggards = set()

        # Fetch every symbol, then (bar-aligned cycles only) converge the
        # cross-section onto the expected freshly-closed bar: symbols whose new
        # bar hasn't been published yet are re-fetched retries x backoff before
        # we accept evaluating their previous bar.
        raw: dict = {}
        pending = list(cfg.scan.symbols)
        retries = max(0, cfg.scan.bar_sync_retries) if sync_to_bar else 0
        for attempt in range(retries + 1):
            for sym in pending:
                fdf = self._fetch_frame(sym, tf, diag)
                if fdf is not None:
                    raw[sym] = fdf
                elif sym in raw and diag is not None:
                    # A laggard re-fetch failed: keep the previous window — the
                    # symbol is still evaluated, so it was not skipped.
                    diag.skipped.pop(sym, None)
            if not sync_to_bar:
                break
            expected = self._expected_bar_open(tf)
            laggards = sorted(s for s, f in raw.items() if f.index[-1] < expected)
            if not laggards:
                break
            if attempt < retries:
                log.info("bar sync: %d/%d symbols lag the expected %s bar %s "
                         "(%s) — re-fetch %d/%d",
                         len(laggards), len(raw), tf, expected,
                         ", ".join(laggards), attempt + 1, retries)
                pending = laggards
                if cfg.scan.bar_sync_backoff_s > 0:
                    time.sleep(cfg.scan.bar_sync_backoff_s)
            else:
                self.last_laggards = set(laggards)
                log.warning("bar sync: %s still lag the expected %s bar %s after "
                            "%d re-fetch(es) — evaluating their previous bar",
                            ", ".join(laggards), tf, expected, retries)

        frames = {sym: enrich(df) for sym, df in raw.items()}
        self.last_frames = frames
        if not frames:
            log.error("no market data available this cycle")
            self.last_diagnostics = diag
            return []

        ranks = rs_rank(frames)
        universe_size = len(frames)
        out: list[Signal] = []
        for sym, fdf in frames.items():
            if diag is not None:
                diag.snapshots[sym] = self._snapshot(fdf)
                ts = fdf.index[-1]
                if diag.bar_ts is None or ts > diag.bar_ts:
                    diag.bar_ts = ts
            for strat in self.strategies:
                if sym in getattr(strat, "exclude_symbols", set()):
                    continue
                try:
                    long_mask, short_mask, sdf = strat.compute(fdf)
                except Exception:  # noqa: BLE001 - one bad strategy must not kill the scan
                    log.exception("strategy %s failed on %s", strat.name, sym)
                    continue
                i = len(sdf) - 1
                atr_v = float(sdf["atr"].iloc[i])
                if not (math.isfinite(atr_v) and atr_v > 0):
                    if diag is not None:
                        bad_atr = GateCheck(
                            "atr_valid", "ATR validity", False,
                            f"ATR is {atr_v} at this bar — risk levels cannot "
                            "be constructed, so no setup is considered")
                        for direction in ("long", "short"):
                            diag.diagnoses.append(SetupDiagnosis(
                                sym, strat.name, direction, REJECTED,
                                checks=[bad_atr]))
                    continue
                for direction, mask in (("long", long_mask), ("short", short_mask)):
                    if not bool(mask.iloc[i]):
                        if diag is not None:
                            diag.diagnoses.append(SetupDiagnosis(
                                sym, strat.name, direction, REJECTED,
                                checks=self._explain_safe(strat, sdf, i, direction)))
                        continue
                    if direction == "short" and not cfg.risk.allow_short:
                        if diag is not None:
                            diag.diagnoses.append(SetupDiagnosis(
                                sym, strat.name, direction, DISABLED))
                        continue
                    comps = strat.components(sdf, i, direction)
                    rs_val = rs_component(ranks, sym, sdf.index[i], direction)
                    comps["rs"] = rs_val
                    decision = self.fundamentals.evaluate(sym, direction, sdf.index[i])
                    fund_snap = decision.to_snapshot() if self.fundamentals.enabled else None
                    if decision.component is not None:
                        comps["news"] = decision.component
                    sig = build_signal(
                        sym, tf, strat.name, direction, sdf, i,
                        comps, cfg.risk, cfg.score_weights,
                    )
                    def _diagnose(outcome: str, veto_reason: str = "",
                                  _sig=sig, _strat=strat, _sdf=sdf, _i=i,
                                  _sym=sym, _dir=direction) -> None:
                        if diag is None:
                            return
                        diag.diagnoses.append(SetupDiagnosis(
                            _sym, _strat.name, _dir, outcome,
                            checks=self._explain_safe(_strat, _sdf, _i, _dir),
                            score=_sig.score, grade=_sig.grade,
                            min_score=cfg.risk.min_score,
                            veto_reason=veto_reason))

                    if not decision.allowed:
                        log.info("%s %s %s vetoed by fundamentals (%s)",
                                 sym, strat.name, direction, decision.reason)
                        _diagnose(VETOED, veto_reason=decision.reason)
                        # HOOK 1: Write VETOED signal row (fundamental/news veto)
                        if cfg.ledger.include_vetoed:
                            row = build_signal_row(
                                sig, sdf, i, comps, cfg.score_weights,
                                rs_val, universe_size, "VETOED",
                                cfg.risk, veto_reason=decision.reason,
                                fundamentals=fund_snap,
                            )
                            self.ledger.write(row)
                        continue
                    if sig.score < cfg.risk.min_score:
                        log.info("%s %s %s below min score (%.0f)", sym, strat.name, direction, sig.score)
                        _diagnose(BELOW_MIN_SCORE)
                        # HOOK 1: Write VETOED signal row
                        if cfg.ledger.include_vetoed:
                            row = build_signal_row(
                                sig, sdf, i, comps, cfg.score_weights,
                                rs_val, universe_size, "VETOED",
                                cfg.risk, veto_reason="below_min_score",
                                fundamentals=fund_snap,
                            )
                            self.ledger.write(row)
                        continue
                    if self._in_cooldown(sig):
                        log.info("%s %s %s suppressed by cooldown", sym, strat.name, direction)
                        _diagnose(COOLDOWN)
                        continue
                    _diagnose(QUALIFIED)
                    # HOOK 1: Write QUALIFIED signal row
                    row = build_signal_row(
                        sig, sdf, i, comps, cfg.score_weights,
                        rs_val, universe_size, "QUALIFIED", cfg.risk,
                        fundamentals=fund_snap,
                    )
                    self.ledger.write(row)
                    self._last_emit[(sig.symbol, sig.strategy, sig.direction)] = sig.ts
                    if self.store is not None:
                        self.store.insert_signal(sig)
                    if self.notifier is not None:
                        self.notifier.notify(sig)
                    out.append(sig)
        self.last_diagnostics = diag
        self.ledger.flush()
        return out

    def run_loop(self, poll_seconds: int | None = None, once: bool = False) -> None:
        """Continuous scanning.  Bar-aligned by default: one full scan per bar
        close (+grace), an early rescan while laggards persist, exponential
        backoff on errors.  An explicit *poll_seconds* (the CLI --poll) forces
        the legacy fixed-interval loop at that cadence."""
        align = self.cfg.scan.align_to_bar and not poll_seconds
        sched = CycleScheduler(
            self.cfg.scan.timeframe, align=align,
            grace_s=self.cfg.scan.bar_close_grace_s,
            poll_s=poll_seconds or self.cfg.scan.poll_seconds,
            offset_fn=self._clock_offset)
        errors = 0
        rescans = 0
        while True:
            started = time.time()
            try:
                # kwarg only when syncing, so scan_once stand-ins keep working
                sigs = (self.scan_once(sync_to_bar=True) if align
                        else self.scan_once())
                errors = 0
                log.info(
                    "scan complete: %d symbols, %d signals, %.1fs",
                    len(self.last_frames), len(sigs), time.time() - started,
                )
            except Exception:  # noqa: BLE001 - the loop must survive transient errors
                errors += 1
                log.exception("scan cycle failed (%d consecutive)", errors)
                if once:
                    # A one-shot run is a diagnostic/scripted probe: surface the
                    # failure (non-zero exit / JSON error envelope) instead of
                    # masking it. The continuous loop keeps surviving below.
                    raise
                time.sleep(sched.backoff_s(errors))
                continue
            if once:
                return
            want_rescan = bool(self.last_laggards) and rescans < MAX_RESCANS_PER_BAR
            # Legacy fixed polling anchors on the cycle START (start-to-start =
            # poll, as before); aligned wakes are absolute bar boundaries.
            anchor = (datetime.now(timezone.utc) if align
                      else datetime.fromtimestamp(started, tz=timezone.utc))
            wake, kind = sched.next_wake(anchor, rescan=want_rescan)
            rescans = rescans + 1 if kind == RESCAN else 0
            log.info("next scan at %s (%s)", wake.strftime("%Y-%m-%d %H:%M:%S UTC"),
                     "laggard rescan" if kind == RESCAN else
                     ("bar close + grace" if align else f"fixed poll {sched.poll_s:.0f}s"))
            sleep_until(wake)
