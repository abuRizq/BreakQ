"""Worker-side task execution (also the serial in-process path).

``run_task`` is the ONE function that turns a :class:`TaskSpec` into an
:class:`EvalRecord` — the parallel backends call it in worker processes, the
serial backend calls it in-process, so parallel and serial runs share every
line of behavior by construction.

Worker state strategy (Windows ``spawn``-safe): tasks carry only a
``universe_token`` (the path of a joblib dump the parent wrote once); each
process keeps module-level caches of the loaded raw universe and its
enriched-once frames, so a 1000-task wave pays the load + enrich cost
``n_jobs`` times, not 1000 times.  Strategies are rebuilt from the config dict
inside the worker — strategy objects never cross process boundaries.
"""
from __future__ import annotations

import copy
import logging
import time

import numpy as np
import pandas as pd

from breakq.domain.signals import REGISTRY, enrich
from breakq.domain.telemetry import NullLedgerWriter
from breakq.shared.config import EngineConfig, set_path

from .nulls import RandomEntryNull
from .tasks import CAPTURE_FULL, EvalRecord, TaskSpec, TradeLite
from .transforms import apply_transform

log = logging.getLogger("breakq.validation.worker")

_RAW_CACHE: dict[str, dict[str, pd.DataFrame]] = {}
_ENRICHED_CACHE: dict[str, dict[str, pd.DataFrame]] = {}


def build_strategies(strategies_cfg: dict) -> list:
    """Instantiate enabled strategies from a ``cfg.strategies`` mapping.
    Unknown strategy names warn-and-skip; unknown params raise (loudly, in the
    Strategy constructor) — production behavior."""
    out = []
    for name, params in (strategies_cfg or {}).items():
        cls = REGISTRY.get(name)
        if cls is None:
            log.warning("validation: unknown strategy %r in config; skipping", name)
            continue
        if not (params or {}).get("enabled", True):
            continue
        out.append(cls(params))
    if not out:
        raise ValueError("validation: no strategies enabled")
    return out


def numeric_params(strategies_cfg: dict, *, allow: list | None = None,
                   off_sentinels: tuple = (), include_defaults: bool = False) -> dict:
    """``{strategy: {param: value}}`` of tunable numeric scalars — the genuine
    curve-fit surface (explicitly-set params only, unless ``include_defaults``).
    Booleans, tuples, exact zeros and configured off-sentinels are excluded."""
    out: dict = {}
    allow_set = set(allow or [])
    sentinels = {float(s) for s in off_sentinels}
    for name, params in (strategies_cfg or {}).items():
        cls = REGISTRY.get(name)
        if cls is None or not (params or {}).get("enabled", True):
            continue
        if include_defaults:
            source = {**cls.DEFAULTS, **{k: v for k, v in (params or {}).items()
                                         if k not in ("enabled", "exclude_symbols")}}
        else:
            source = {k: v for k, v in (params or {}).items()
                      if k not in ("enabled", "exclude_symbols")}
        chosen: dict = {}
        for key, val in source.items():
            if allow_set and key not in allow_set:
                continue
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            if float(val) == 0.0 or float(val) in sentinels:
                continue
            chosen[key] = val
        if chosen:
            out[name] = chosen
    return out


# ── universe caches ──────────────────────────────────────────────────────────

def _load_raw(token: str) -> dict[str, pd.DataFrame]:
    frames = _RAW_CACHE.get(token)
    if frames is None:
        import joblib

        frames = joblib.load(token)
        _RAW_CACHE[token] = frames
    return frames


def _load_enriched(token: str) -> dict[str, pd.DataFrame]:
    frames = _ENRICHED_CACHE.get(token)
    if frames is None:
        frames = {sym: enrich(df) for sym, df in _load_raw(token).items()}
        _ENRICHED_CACHE[token] = frames
    return frames


def seed_caches(token: str, raw: dict[str, pd.DataFrame],
                enriched: dict[str, pd.DataFrame] | None = None) -> None:
    """Pre-populate the caches in-process (the serial path never hits disk)."""
    _RAW_CACHE[token] = raw
    if enriched is not None:
        _ENRICHED_CACHE[token] = enriched


# ── task execution ───────────────────────────────────────────────────────────

def _slice_with_context(df: pd.DataFrame, start, end, context_bars: int):
    """Rows in [start, end] plus up to ``context_bars`` leading bars of warm
    indicator context (masked by the engine's warmup, so no signals fire in
    the context).  None when the window contains no bars."""
    idx = df.index
    lo = int(idx.searchsorted(start)) if start is not None else 0
    hi = int(idx.searchsorted(end, side="right")) if end is not None else len(idx)
    if hi <= lo:
        return None
    lead = max(0, lo - int(context_bars))
    return df.iloc[lead:hi]


def _scale_frictions(cfg: EngineConfig, scale: float) -> None:
    """Multiply every execution-cost knob by ``scale`` (the friction stress)."""
    ex = cfg.execution
    ex.slippage_bps *= scale
    ex.commission_bps *= scale
    ex.tca.maker_spread_bps *= scale
    ex.tca.taker_spread_bps *= scale
    ex.tca.gamma_constant *= scale
    fut = ex.futures
    fut.funding_rate *= scale
    fut.swap_annual_pct *= scale


def run_task(payload: dict) -> EvalRecord:
    """Execute one TaskSpec.  Never raises — failures come back as records."""
    task: TaskSpec = payload["task"]
    t0 = time.perf_counter()
    try:
        return _run_task_inner(payload, task, t0)
    except Exception as exc:  # noqa: BLE001 — a failed eval is data, not a crash
        return EvalRecord(
            key=task.cache_key(), task_id=task.task_id, ok=False,
            error=f"{type(exc).__name__}: {exc}", window=task.window,
            elapsed_s=time.perf_counter() - t0,
        )


def _run_task_inner(payload: dict, task: TaskSpec, t0: float) -> EvalRecord:
    from breakq.application.backtest.engine import Backtester

    token: str = payload["universe_token"]
    cfg: EngineConfig = payload["cfg"]
    timeframe: str = payload["timeframe"]
    calendar: str = payload["calendar"]
    context_bars: int = int(payload.get("context_bars", cfg.backtest.warmup_bars))

    if task.transform is not None and task.transform.name != "identity":
        raw = apply_transform(_load_raw(token), task.transform)
        enriched = {sym: enrich(df) for sym, df in raw.items()}
    else:
        enriched = _load_enriched(token)

    if task.symbols is not None:
        enriched = {s: enriched[s] for s in task.symbols if s in enriched}

    start = pd.Timestamp(task.window[0]) if task.window[0] else None
    end = pd.Timestamp(task.window[1]) if task.window[1] else None

    frames: dict[str, pd.DataFrame] = {}
    for sym, df in enriched.items():
        sliced = _slice_with_context(df, start, end, context_bars)
        if sliced is None or len(sliced) < 3:
            continue
        frame = sliced.copy()          # the engine/strategies mutate their frames
        frame.attrs["symbol"] = sym    # lets the random-entry null identify it
        frames[sym] = frame
    if not frames:
        return EvalRecord(key=task.cache_key(), task_id=task.task_id, ok=False,
                          error="no symbols have data in the window",
                          window=task.window, elapsed_s=time.perf_counter() - t0)

    cfg2 = copy.deepcopy(cfg)
    # Window slicing is explicit here; the config date range was already folded
    # into the service's effective bounds.
    cfg2.backtest.start_date = None
    cfg2.backtest.end_date = None
    for key, value in task.overrides:
        set_path(cfg2, key, value)
    if task.friction_scale != 1.0:
        _scale_frictions(cfg2, float(task.friction_scale))
    if task.simulated_capital is not None:
        cfg2.execution.tca.simulated_capital = float(task.simulated_capital)

    if task.null_entry is not None:
        strategies = [RandomEntryNull(dict(task.null_entry.entry_counts),
                                      task.null_entry.seed,
                                      warmup_bars=cfg2.backtest.warmup_bars)]
        cfg2.risk.min_score = 0.0      # the null must not interact with scoring
    else:
        strategies = build_strategies(cfg2.strategies)

    bt = Backtester(strategies, cfg2, calendar=calendar, ledger=NullLedgerWriter())
    res = bt.run(frames, timeframe, assume_enriched=True)

    equity: pd.Series = res.equity
    rets = equity.pct_change().dropna() if len(equity) else pd.Series(dtype=float)
    if start is not None:
        rets = rets[rets.index >= start]
    if end is not None:
        rets = rets[rets.index <= end]

    record = EvalRecord(
        key=task.cache_key(), task_id=task.task_id, ok=True,
        metrics=dict(res.metrics),
        n_trades=len(res.trades),
        n_symbols=len(frames),
        n_bars=int(max((len(f) for f in frames.values()), default=0)),
        returns=rets.to_numpy(dtype=np.float32),
        return_index=pd.DatetimeIndex(rets.index).as_unit("ns").asi8.copy(),
        window=task.window,
        elapsed_s=time.perf_counter() - t0,
    )
    if task.capture == CAPTURE_FULL:
        record.trades = [
            TradeLite(
                symbol=t.symbol, strategy=t.strategy, direction=t.direction,
                pnl=float(t.pnl), r_multiple=float(t.r_multiple),
                entry_time=str(t.entry_ts), exit_time=str(t.exit_ts),
                reason=t.reason,
            )
            for t in res.trades
        ]
        record.equity = equity
    return record
