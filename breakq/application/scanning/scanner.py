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
from breakq.domain.narration import (
    BELOW_MIN_SCORE, COOLDOWN, DISABLED, QUALIFIED, REJECTED, VETOED,
    GateCheck, ScanDiagnostics, SetupDiagnosis,
)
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
                 store=None, notifier=None, ledger=None, fundamentals=None,
                 collect_diagnostics: bool = True):
        self.provider = provider
        self.strategies = strategies
        self.cfg = cfg
        self.store = store
        self.notifier = notifier
        self.ledger = ledger or NullLedgerWriter()
        self.fundamentals = fundamentals or NullFundamentalGate()
        self.last_frames: dict = {}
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

    def scan_once(self) -> list[Signal]:
        cfg = self.cfg
        tf = cfg.scan.timeframe
        frames: dict = {}
        diag = (ScanDiagnostics(timeframe=tf, universe=tuple(cfg.scan.symbols))
                if self.collect_diagnostics else None)
        for sym in cfg.scan.symbols:
            try:
                df = self.provider.fetch_ohlcv(sym, tf, limit=cfg.scan.lookback_bars)
            except DataError as exc:
                log.warning("skipping %s: %s", sym, exc)
                if diag is not None:
                    diag.skipped[sym] = f"data error ({exc})"
                continue
            if len(df) < MIN_BARS:
                log.warning("skipping %s: only %d bars", sym, len(df))
                if diag is not None:
                    diag.skipped[sym] = (f"only {len(df)} bars of history "
                                         f"(need >= {MIN_BARS})")
                continue
            age = datetime.now(timezone.utc) - df.index[-1]
            if age > timedelta(seconds=(MAX_STALE_BARS + 1) * tf_seconds(tf)):
                log.warning(
                    "skipping %s: stale data, last closed bar %s (delisted/halted?)",
                    sym, df.index[-1],
                )
                if diag is not None:
                    diag.skipped[sym] = (f"stale data — last closed bar "
                                         f"{df.index[-1]} (delisted/halted?)")
                continue
            frames[sym] = enrich(df)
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
