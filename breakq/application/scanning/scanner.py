"""Live market scanner: fetch closed bars, evaluate strategies on the most
recent closed bar, score, dedupe (cooldown) and emit signals."""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timedelta, timezone

from breakq.shared.config import EngineConfig
from breakq.domain.ports import DataError, DataProvider
from breakq.domain.fundamentals import NullFundamentalGate
from breakq.domain.telemetry.snapshot import build_signal_row
from breakq.domain.telemetry import NullLedgerWriter
from breakq.domain.models import Signal
from breakq.domain.signals import build_signal, enrich, rs_rank
from breakq.domain.signals.scoring import rs_component
from breakq.shared.timeframes import tf_seconds

log = logging.getLogger(__name__)

MIN_BARS = 60
TREND_FILTER_BARS = 210
MAX_STALE_BARS = 3  # reject series whose last closed bar is older than this


class Scanner:
    def __init__(self, provider: DataProvider, strategies: list, cfg: EngineConfig,
                 store=None, notifier=None, ledger=None, fundamentals=None):
        self.provider = provider
        self.strategies = strategies
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.ledger = ledger or NullLedgerWriter()
        self.fundamentals = fundamentals or NullFundamentalGate()
        self.last_frames: dict = {}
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

    def scan_once(self) -> list[Signal]:
        cfg = self.cfg
        tf = cfg.scan.timeframe
        frames: dict = {}
        for sym in cfg.scan.symbols:
            try:
                df = self.provider.fetch_ohlcv(sym, tf, limit=cfg.scan.lookback_bars)
            except DataError as exc:
                log.warning("skipping %s: %s", sym, exc)
                continue
            if len(df) < MIN_BARS:
                log.warning("skipping %s: only %d bars", sym, len(df))
                continue
            age = datetime.now(timezone.utc) - df.index[-1]
            if age > timedelta(seconds=(MAX_STALE_BARS + 1) * tf_seconds(tf)):
                log.warning(
                    "skipping %s: stale data, last closed bar %s (delisted/halted?)",
                    sym, df.index[-1],
                )
                continue
            frames[sym] = enrich(df)
        self.last_frames = frames
        if not frames:
            log.error("no market data available this cycle")
            return []

        ranks = rs_rank(frames)
        universe_size = len(frames)
        out: list[Signal] = []
        for sym, fdf in frames.items():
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
                    continue
                for direction, mask in (("long", long_mask), ("short", short_mask)):
                    if not bool(mask.iloc[i]):
                        continue
                    if direction == "short" and not cfg.risk.allow_short:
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
                    if not decision.allowed:
                        log.info("%s %s %s vetoed by fundamentals (%s)",
                                 sym, strat.name, direction, decision.reason)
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
                        continue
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
        self.ledger.flush()
        return out

    def run_loop(self, poll_seconds: int | None = None, once: bool = False) -> None:
        poll = poll_seconds or self.cfg.scan.poll_seconds
        while True:
            started = time.time()
            try:
                sigs = self.scan_once()
                log.info(
                    "scan complete: %d symbols, %d signals, %.1fs",
                    len(self.last_frames), len(sigs), time.time() - started,
                )
            except Exception:  # noqa: BLE001 - the loop must survive transient errors
                log.exception("scan cycle failed")
                if once:
                    # A one-shot run is a diagnostic/scripted probe: surface the
                    # failure (non-zero exit / JSON error envelope) instead of
                    # masking it. The continuous loop keeps surviving below.
                    raise
            if once:
                return
            time.sleep(max(1.0, poll - (time.time() - started)))
