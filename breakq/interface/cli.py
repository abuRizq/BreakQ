"""BreakQ command-line interface.

  breakq scan      one scan of the universe, print qualifying setups
  breakq run       continuous live scanning loop
  breakq paper     live scanning + paper execution simulator
  breakq backtest  historical simulation with full metrics
  breakq news      inspect fundamental/news filter state per symbol
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from contextlib import contextmanager
from datetime import datetime, timezone

from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from breakq import __version__
from breakq.infrastructure.alerts import build_notifier
from breakq.application.artifacts import RunWorkspace, finalize_backtest
from breakq.application.backtest import Backtester
from breakq.application.backtest.reports import generate_detailed_reports
from breakq.shared.config import EngineConfig, set_path
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import (
    BinanceFuturesProvider,
    BinanceProvider,
    CachedProvider,
    DataError,
    MT5Provider,
    SymbolMappedProvider,
    SyntheticProvider,
    YahooProvider,
)
from breakq.application.scanning import PaperTrader, Scanner
from breakq.application.live import LiveTrader
from breakq.infrastructure.broker import build_broker
from breakq.domain.execution.orders import BrokerError
from breakq.infrastructure.fundamentals import FundamentalFilter, base_asset
from breakq.infrastructure.ledger.writer import LedgerWriter, NullLedgerWriter
from breakq.domain.signals import REGISTRY
from breakq.infrastructure.store import SignalStore

log = logging.getLogger(__name__)
console = Console()

BANNER = (
    f"BreakQ v{__version__} - quantitative breakout signal engine. "
    "Research/educational tool: simulated execution only, not financial advice."
)


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler(console=console, show_path=False, rich_tracebacks=True)],
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# session-dir mode for a given command (where its persistent log file lives)
_SESSION_MODE = {"live": "live", "flatten": "live", "reconcile": "live",
                 "paper": "paper", "run": "scan"}

# Console-free logger the LiveTrader's lifecycle sink writes to; owned here (the
# composition root) and injected into LiveTrader as a callable, so the name lives
# in exactly one place instead of being a magic string shared across layers.
_EVENTS_LOGGER = "breakq.live.events"


def _attach_session_logfile(cfg: EngineConfig, mode: str) -> str | None:
    """Attach a persistent, rotating plain-text log file for a long-running
    session (live / paper / run) so the bot's actions are reviewable after the
    fact — a full timestamped trail of every cycle, fill, reconciliation and
    error that the rich console shows only transiently.

    The file handler is added to the *root* logger (capturing every module's
    records: broker fills, reconciliation, loss-guard, errors) AND to the
    console-free ``_EVENTS_LOGGER`` that backs the ``LiveTrader``'s injected
    lifecycle sink — so those are persisted to the file without being
    double-printed on the rich console.
    """
    import os
    from logging.handlers import RotatingFileHandler
    try:
        log_dir = os.path.join(cfg.paths.sessions_dir, mode)
        os.makedirs(log_dir, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
        path = os.path.join(log_dir, f"{mode}_{stamp}.log")
        fh = RotatingFileHandler(path, maxBytes=10_000_000, backupCount=7,
                                 encoding="utf-8")
        fh.setLevel(logging.INFO)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"))
        logging.getLogger().addHandler(fh)
        events = logging.getLogger(_EVENTS_LOGGER)
        events.setLevel(logging.INFO)
        events.propagate = False   # file only — the rich console renders these itself
        events.addHandler(fh)
        console.print(f"[dim]session log -> {path}[/dim]")
        return path
    except OSError as exc:
        log.warning("could not open session log file: %s", exc)
        return None


def make_provider(name: str, cfg: EngineConfig):
    if name == "binance":
        provider = BinanceProvider()
    elif name in ("binance_futures", "binance-futures"):
        provider = BinanceFuturesProvider()
    elif name == "yahoo":
        provider = YahooProvider()
    elif name in ("mt5", "metatrader5", "ftmo"):
        provider = MT5Provider(
            sync_attempts=cfg.scan.history_sync_attempts,
            sync_backoff_s=cfg.scan.history_sync_backoff_s,
        )
    elif name == "synthetic":
        provider = SyntheticProvider()
    else:
        raise SystemExit(
            f"unknown provider {name!r} "
            "(choose binance | binance_futures | mt5 | yahoo | synthetic)"
        )
    if cfg.scan.symbol_map:
        # Hybrid signal-feed: the engine speaks the execution venue's tickers
        # while this feed serves the mapped signal symbols (see ScanConfig).
        # Call sites wrap CachedProvider OUTSIDE this, so cache files are keyed
        # by the venue ticker — feed-keyed caches are re-fetched once per venue
        # name (bounded, one-time) in exchange for a single wrap point here.
        provider = SymbolMappedProvider(provider, cfg.scan.symbol_map)
    return provider


def build_strategies(cfg: EngineConfig) -> list:
    out = []
    for name, params in cfg.strategies.items():
        cls = REGISTRY.get(name)
        if cls is None:
            log.warning("unknown strategy %r in config; skipping", name)
            continue
        if not (params or {}).get("enabled", True):
            continue
        out.append(cls(params))
    if not out:
        raise SystemExit("no strategies enabled")
    return out


def _apply_overrides(cfg: EngineConfig, args) -> None:
    if getattr(args, "provider", None):
        cfg.scan.provider = args.provider
    if getattr(args, "symbols", None):
        # Uppercase is a convenience for plain tickers (btcusdt -> BTCUSDT);
        # venue-suffixed instruments (MT5's US100.cash / SUGAR.c) are
        # case-sensitive, so any token with a separator passes verbatim.
        cfg.scan.symbols = [
            t if any(ch in t for ch in "._-") else t.upper()
            for t in (s.strip() for s in args.symbols.split(","))
            if t
        ]
    if getattr(args, "timeframe", None):
        cfg.scan.timeframe = args.timeframe
    if getattr(args, "equity", None):
        cfg.backtest.initial_equity = args.equity
    if getattr(args, "bars", None):
        cfg.backtest.bars = args.bars
    if getattr(args, "min_score", None) is not None:
        cfg.risk.min_score = args.min_score
    if getattr(args, "no_fundamentals", False):
        cfg.fundamentals.enabled = False
    if getattr(args, "start", None):
        cfg.backtest.start_date = args.start
    if getattr(args, "end", None):
        cfg.backtest.end_date = args.end


# ---------------------------------------------------------------- agent I/O
# A closed-loop optimizer agent needs two things the human CLI never did: a way
# to *inject* a specific parameter set without authoring a YAML file (``--set``),
# and a way to *read back* a rich, machine-parseable verdict that explains WHY a
# strategy failed so the agent can adjust (``--json``).  Both are additive: when
# neither flag is given the CLI behaves exactly as before.

def _apply_set_overrides(cfg: EngineConfig, args) -> None:
    """Apply every repeated ``--set KEY=VALUE`` onto the loaded config.

    The dotted-path walking + coercion lives in ``shared.config.set_path`` (the
    layer that owns the dataclasses); here we just parse the CLI token and map a
    bad key/value to a clean usage error.  Unlike a YAML merge, a typo is fatal —
    an override the agent *thinks* it applied silently doing nothing is dangerous.
    """
    for item in getattr(args, "set", None) or []:
        if "=" not in item:
            raise SystemExit(f"--set expects KEY=VALUE, got {item!r}")
        key, _, raw = item.partition("=")
        try:
            set_path(cfg, key, raw)
        except (KeyError, ValueError) as exc:
            raise SystemExit(f"--set {item!r}: {exc}") from exc


def _report_verdict(report) -> str:
    """The headline verdict of any protocol report (schema-agnostic)."""
    for attr in ("final_verdict", "overall", "status"):
        v = getattr(report, attr, None)
        if v:
            return v
    return "UNKNOWN"


def _write_envelope(payload: dict) -> None:
    """Serialize one agent envelope to stdout — the single clean JSON channel."""
    sys.stdout.write(json.dumps(payload, indent=2, default=str) + "\n")
    sys.stdout.flush()


def _emit_json(command: str, report, exit_code: int, *, workspace=None,
               artifacts=None) -> int:
    """Write one agent-facing JSON envelope to stdout and return ``exit_code``.

    ``feedback`` is the protocol's curated agent-tier ``summary()`` — the verdict
    plus the per-engine reasons and scalar metrics that explain *why*, which is
    what an optimizer reads to deduce the next parameter move.  The full granular
    ``to_dict()`` is intentionally *not* duplicated here (it is a strict superset
    of the summary and can be bulky); it is written to the run workspace's
    ``machine/<protocol>.json``, reachable via ``workspace`` / ``artifacts``.
    """
    payload = {
        "schema": "breakq.agent/1",
        "command": command,
        "verdict": _report_verdict(report),
        "passed": exit_code == 0,
        "exit_code": exit_code,
        "feedback": report.summary(),
    }
    if workspace:
        payload["workspace"] = str(workspace)
    if artifacts:
        payload["artifacts"] = artifacts
    _write_envelope(payload)
    return exit_code


def _emit_json_error(command: str, message: str) -> int:
    """Emit a JSON envelope for an early failure (e.g. no data) to stdout."""
    _write_envelope({
        "schema": "breakq.agent/1",
        "command": command,
        "verdict": "ERROR",
        "passed": False,
        "exit_code": 1,
        "error": message,
    })
    return 1


def _finish_protocol(command, report, rc, cfg, args, *, render_console,
                     write_workspace, label, human_extra_key=None) -> int:
    """Shared tail for the validation-protocol commands.

    Seals the run workspace, then either emits the agent JSON envelope (``--json``)
    or renders the console verdict + tier paths.  ``render_console`` /
    ``write_workspace`` are the protocol's own reporters (each lives in its own
    package), ``label`` is both the console header and the ``machine`` artifact key
    (they coincide for every protocol), and ``human_extra_key`` appends a second
    human-tier artifact (wfocv's tearsheet).
    """
    out = write_workspace(report, cfg.paths.runs_dir)
    if getattr(args, "json", False):
        return _emit_json(command, report, rc, workspace=out["root"],
                          artifacts=out["artifacts"])
    render_console(report, console)
    arts = out["artifacts"]
    human = arts["human"]["report"]
    if human_extra_key:
        human += f" | {arts['human'][human_extra_key]}"
    console.print(f"\n[bold]{label} workspace[/bold] -> {out['root']}")
    console.print(f"  [cyan]machine[/cyan] {arts['machine'][label]}")
    console.print(f"  [cyan]agent[/cyan]   {arts['agent']['summary']}")
    console.print(f"  [cyan]human[/cyan]   {human}")
    return rc


def make_fundamentals(cfg: EngineConfig) -> FundamentalFilter:
    """Build the fundamental/news filter from config (no-op when disabled)."""
    if not cfg.fundamentals.enabled:
        return FundamentalFilter.disabled()
    try:
        flt = FundamentalFilter(cfg.fundamentals)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"fundamentals config error: {exc}") from exc
    log.info(
        "fundamentals filter enabled (news=%s, calendar=%s, veto=%.2f, blackout=%-.0fh/+%.0fh)",
        cfg.fundamentals.news_provider, cfg.fundamentals.calendar_file or "none",
        cfg.fundamentals.sentiment_veto, cfg.fundamentals.blackout_pre_hours,
        cfg.fundamentals.blackout_post_hours,
    )
    return flt


def _build_scanner(cfg: EngineConfig, with_store: bool = True,
                   ledger=None) -> Scanner:
    provider = make_provider(cfg.scan.provider, cfg)
    strategies = build_strategies(cfg)
    store = SignalStore(cfg.paths.db_path) if with_store else None
    notifier = build_notifier(cfg.alerts, cfg.paths, console)
    return Scanner(provider, strategies, cfg, store=store, notifier=notifier,
                   ledger=ledger, fundamentals=make_fundamentals(cfg))


def _make_ledger(cfg: EngineConfig, mode: str):
    """Create a LedgerWriter (or NullLedgerWriter if disabled) from config."""
    if not cfg.ledger.enabled:
        return NullLedgerWriter()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    path = cfg.ledger.path_template.format(mode=mode, date=stamp)
    return LedgerWriter(
        path=path,
        buffer_size=cfg.ledger.buffer_size,
        compress_on_close=cfg.ledger.compress_on_close,
    )


# ---------------------------------------------------------------- commands
def cmd_scan(cfg: EngineConfig, args) -> int:
    ledger = _make_ledger(cfg, "scan")
    scanner = _build_scanner(cfg, ledger=ledger)
    sigs = scanner.scan_once()
    if not sigs:
        console.print(
            f"[dim]No qualifying setups across {len(scanner.last_frames)} symbols "
            f"({cfg.scan.timeframe}, min score {cfg.risk.min_score:.0f}).[/dim]"
        )
    else:
        console.print(f"[bold]{len(sigs)} qualifying setup(s).[/bold]")
    ledger.close()
    return 0


def _cadence_label(cfg: EngineConfig, poll_arg) -> str:
    """Human description of the loop cadence (see application/scanning/cadence)."""
    if cfg.scan.align_to_bar and not poll_arg:
        return (f"aligned to {cfg.scan.timeframe} bar closes "
                f"(+{cfg.scan.bar_close_grace_s:.0f}s grace)")
    return f"fixed poll every {poll_arg or cfg.scan.poll_seconds}s (legacy)"


def cmd_run(cfg: EngineConfig, args) -> int:
    ledger = _make_ledger(cfg, "scan")
    scanner = _build_scanner(cfg, ledger=ledger)
    console.print(
        f"Scanning {len(cfg.scan.symbols)} symbols on {cfg.scan.timeframe}, "
        f"{_cadence_label(cfg, args.poll)}. Ctrl+C to stop."
    )
    try:
        scanner.run_loop(poll_seconds=args.poll, once=args.once)
    except KeyboardInterrupt:
        console.print("\n[dim]stopped.[/dim]")
    finally:
        ledger.close()
    return 0


def cmd_paper(cfg: EngineConfig, args) -> int:
    ledger = _make_ledger(cfg, "paper")
    scanner = _build_scanner(cfg, ledger=ledger)
    trader = PaperTrader(
        scanner, cfg, store=scanner.store,
        initial_equity=args.equity, console=console,
        ledger=ledger,
    )
    console.print(
        f"Paper trading {len(cfg.scan.symbols)} symbols on {cfg.scan.timeframe}, "
        f"{_cadence_label(cfg, args.poll)}; "
        f"state persists in {cfg.paths.db_path}. Ctrl+C to stop."
    )
    try:
        trader.run(poll_seconds=args.poll, once=args.once)
    except KeyboardInterrupt:
        console.print("\n[dim]stopped (positions persisted).[/dim]")
    finally:
        ledger.close()
    return 0


def _resolve_dry_run(cfg: EngineConfig, args) -> bool:
    """Resolve the dry-run flag: safe default True; --live opts into real orders,
    --dry-run forces simulation.  --testnet/--mainnet override the venue."""
    dry_run = cfg.live.dry_run
    if getattr(args, "live", False):
        dry_run = False
    if getattr(args, "dry_run", False):
        dry_run = True
    cfg.live.dry_run = dry_run
    if getattr(args, "testnet", None) is True:
        cfg.live.testnet = True
    if getattr(args, "mainnet", False):
        cfg.live.testnet = False
    return dry_run


def _build_live_broker(cfg: EngineConfig, args, dry_run: bool):
    """Construct the broker and enforce the real-capital confirmation gate.

    The gate is checked BEFORE constructing the real adapter, so an unconfirmed
    mainnet attempt never even opens a network connection.
    """
    # Any venue moving real money (not dry-run, not testnet/demo) needs the locks.
    real_capital = (not dry_run) and not cfg.live.testnet
    if real_capital and not (cfg.live.confirm_live and getattr(args, "confirm_live", False)):
        raise SystemExit(
            "REFUSING to trade REAL CAPITAL: set live.confirm_live: true in the "
            "config AND pass --confirm-live on the command line. (Use --dry-run "
            "or --testnet to practise safely first.)"
        )
    try:
        broker = build_broker(cfg, dry_run=dry_run)
    except BrokerError as exc:
        raise SystemExit(f"broker init failed: {exc}") from exc
    if getattr(broker, "is_live", False):
        console.print("[bold red on white] REAL CAPITAL MODE [/bold red on white] "
                      "orders will be sent to a live exchange account.")
    return broker


def _live_mode_label(cfg: EngineConfig, dry_run: bool) -> str:
    if dry_run:
        return "DRY-RUN (in-memory exchange, no real orders)"
    return "TESTNET" if cfg.live.testnet else "LIVE — REAL CAPITAL"


@contextmanager
def _live_trader(cfg: EngineConfig, args):
    """Build the live trader (broker + ledger + scanner) and guarantee teardown.

    Shared by `live`, `flatten` and `reconcile` so the safety-critical store/ledger
    close runs identically for all three.  Yields ``(trader, dry_run)``.
    """
    dry_run = _resolve_dry_run(cfg, args)
    broker = _build_live_broker(cfg, args, dry_run)
    ledger = _make_ledger(cfg, "live")
    scanner = _build_scanner(cfg, ledger=ledger)
    trader = LiveTrader(scanner, broker, cfg, store=scanner.store,
                        console=console, ledger=ledger, dry_run=dry_run,
                        events=logging.getLogger(_EVENTS_LOGGER).info)
    try:
        yield trader, dry_run
    finally:
        ledger.close()
        if scanner.store is not None:
            scanner.store.close()


def cmd_live(cfg: EngineConfig, args) -> int:
    """Live trading: scan -> reconcile -> protect -> enter, against a broker.

    Defaults to DRY-RUN against a deterministic in-memory exchange (no order
    leaves the machine).  --live engages the configured venue (testnet unless
    --mainnet), and real-capital trading additionally requires the explicit
    confirmation gate.
    """
    with _live_trader(cfg, args) as (trader, dry_run):
        manage_txt = (f", management sweep every {cfg.live.manage_poll_seconds}s"
                      if cfg.scan.align_to_bar and not args.poll
                      and cfg.live.manage_poll_seconds > 0 else "")
        console.print(
            f"[bold]Live trader[/bold] [{_live_mode_label(cfg, dry_run)}] — "
            f"{len(cfg.scan.symbols)} symbols on {cfg.scan.timeframe}, "
            f"{_cadence_label(cfg, args.poll)}{manage_txt}, "
            f"broker={trader.broker.name}. Ctrl+C to stop."
        )
        try:
            trader.preflight()
            trader.run(poll_seconds=args.poll, once=args.once)
        except KeyboardInterrupt:
            console.print("\n[dim]stopped (positions + protective orders remain on "
                          "the exchange; use `breakq flatten` to close).[/dim]")
    return 0


def cmd_flatten(cfg: EngineConfig, args) -> int:
    """Emergency: cancel all orders and market-close every open position."""
    with _live_trader(cfg, args) as (trader, dry_run):
        console.print(f"[bold red]FLATTEN[/bold red] [{_live_mode_label(cfg, dry_run)}]")
        trader.flatten_all()
        console.print("[bold]flatten complete[/bold] — book is flat.")
    return 0


def cmd_reconcile(cfg: EngineConfig, args) -> int:
    """Reconcile engine state with the exchange: re-arm any naked stop, cancel
    stale orders, and report orphan positions (no new entries)."""
    with _live_trader(cfg, args) as (trader, _dry_run):
        report = trader.reconcile_once()
        console.print(f"[bold]reconcile[/bold] {report}")
    return 0


def _fmt_metric(key: str, value) -> str:
    pct = {"total_return", "cagr", "max_drawdown", "win_rate", "volatility_ann"}
    if key in pct:
        return f"{value * 100:,.2f}%"
    if isinstance(value, float):
        return f"{value:,.3f}" if abs(value) < 1000 else f"{value:,.2f}"
    return str(value)


def _parse_date(date_str: str | None, label: str) -> "pd.Timestamp | None":
    """Parse a YYYY-MM-DD string into a UTC-aware Timestamp."""
    if date_str is None:
        return None
    import pandas as pd
    try:
        return pd.Timestamp(date_str, tz="UTC")
    except Exception as exc:
        raise SystemExit(f"Invalid {label} date {date_str!r}: {exc}") from exc


def _fetch_universe(cfg: EngineConfig, args) -> tuple[dict, object]:
    """Fetch OHLCV for the configured universe (shared by `backtest` and `qsim`).

    Honours `--no-cache`, the synthetic provider, and optional start/end bounds.
    Returns ``(data, provider)`` where *data* maps symbol -> DataFrame (symbols
    without enough history are skipped).
    """
    provider = make_provider(cfg.scan.provider, cfg)
    if cfg.scan.provider != "synthetic" and not getattr(args, "no_cache", False):
        provider = CachedProvider(provider, cache_dir=cfg.paths.cache_dir)

    # Resolve optional date bounds
    start_ts = _parse_date(cfg.backtest.start_date, "start_date")
    end_ts   = _parse_date(cfg.backtest.end_date,   "end_date")

    if start_ts is not None or end_ts is not None:
        # When bounds are given, ask for a large window; the engine will slice
        fetch_limit = cfg.backtest.bars * 4
        range_desc = (
            f"{start_ts.date() if start_ts else 'earliest'} -> "
            f"{end_ts.date() if end_ts else 'latest'}"
        )
        log.info("date-range run: %s (fetch limit=%d)", range_desc, fetch_limit)
    else:
        fetch_limit = cfg.backtest.bars
        start_ts = end_ts = None

    data: dict = {}
    for sym in cfg.scan.symbols:
        try:
            df = provider.fetch_ohlcv(
                sym, cfg.scan.timeframe,
                limit=fetch_limit,
                start=start_ts,
                end=end_ts,
            )
        except DataError as exc:
            log.warning("skipping %s: %s", sym, exc)
            continue
        if len(df) <= cfg.backtest.warmup_bars + 10:
            log.warning("skipping %s: only %d bars (< warmup)", sym, len(df))
            continue
        data[sym] = df
        log.info("%s: %d bars %s -> %s", sym, len(df), df.index[0].date(), df.index[-1].date())
    return data, provider


def cmd_backtest(cfg: EngineConfig, args) -> int:
    json_mode = getattr(args, "json", False)
    strategies = build_strategies(cfg)
    data, provider = _fetch_universe(cfg, args)
    if not data:
        if json_mode:
            return _emit_json_error("backtest", "no data available for any symbol")
        console.print("[red]no data available for any symbol[/red]")
        return 1

    # One self-contained workspace per run (machine / agent / human tiers).
    # The ledger streams into the machine tier live, so it is created up front.
    workspace = RunWorkspace(cfg.paths.runs_dir, mode="backtest")
    if cfg.ledger.enabled:
        ledger = LedgerWriter(
            str(workspace.machine("ledger.jsonl")),
            buffer_size=cfg.ledger.buffer_size,
            compress_on_close=cfg.ledger.compress_on_close,
        )
    else:
        ledger = NullLedgerWriter()
    bt = Backtester(strategies, cfg, calendar=provider.calendar,
                    ledger=ledger, fundamentals=make_fundamentals(cfg))
    result = bt.run(data, cfg.scan.timeframe)
    bt.ledger.close()

    m = result.metrics

    # per-strategy breakdown (used by both the table and the JSON envelope)
    by_strat: dict = {}
    for t in result.trades:
        by_strat.setdefault(t.strategy, []).append(t)
    per_strategy = {}
    for name, ts_ in sorted(by_strat.items()):
        wins = sum(1 for t in ts_ if t.pnl > 0)
        per_strategy[name] = {
            "trades": len(ts_),
            "win_rate": round(wins / len(ts_), 4),
            "avg_r": round(sum(t.r_multiple for t in ts_) / len(ts_), 4),
            "net_pnl": round(sum(t.pnl for t in ts_), 2),
        }

    if not json_mode:
        table = Table(title=f"Backtest - {len(data)} symbols, {cfg.scan.timeframe}, "
                            f"{', '.join(s.name for s in strategies)}")
        table.add_column("metric")
        table.add_column("value", justify="right")
        order = [
            "initial_equity", "final_equity", "total_return", "cagr", "sharpe", "sortino",
            "max_drawdown", "calmar", "volatility_ann", "trades", "win_rate", "profit_factor",
            "avg_r", "best_r", "worst_r", "avg_bars_held", "total_fees",
        ]
        for key in order:
            if key in m:
                table.add_row(key, _fmt_metric(key, m[key]))
        # Auto-withdraw / profit harvesting summary (hard-cash deduction)
        if m.get("auto_withdraw_enabled"):
            table.add_row("", "")  # visual separator
            table.add_row("auto_withdraw_base", f"{m['auto_withdraw_base_capital']:,.2f}")
            table.add_row("total_withdrawn", f"{m['auto_withdraw_total_harvested']:,.2f}")
            table.add_row("withdrawal_count", str(m['auto_withdraw_sweep_count']))
            table.add_row("true_total_wealth", f"{m['true_wealth']:,.2f}")
        console.print(table)
        console.print(
            f"signals: {result.signals_total} qualified, {result.signals_dropped} dropped "
            "(position limits / gaps / sizing)"
        )
        if per_strategy:
            st = Table(title="Per-strategy")
            for col in ("strategy", "trades", "win rate", "avg R", "net pnl"):
                st.add_column(col, justify="right")
            for name, ps in per_strategy.items():
                st.add_row(name, str(ps["trades"]), f"{ps['win_rate'] * 100:,.1f}%",
                           f"{ps['avg_r']:+.2f}", f"{ps['net_pnl']:,.2f}")
            console.print(st)

    if getattr(args, "detailed", False) and not json_mode:
        generate_detailed_reports(result, console)

    # Route every artifact to its consumer tier and seal the run.
    manifest = finalize_backtest(
        workspace, result, cfg,
        symbols=list(data.keys()),
        timeframe=cfg.scan.timeframe,
        strategies=[s.name for s in strategies],
        ledger_path=workspace.machine("ledger.jsonl"),
    )
    arts = manifest["artifacts"]

    if json_mode:
        payload = {
            "schema": "breakq.agent/1",
            "command": "backtest",
            "verdict": "OK",
            "passed": True,
            "exit_code": 0,
            "workspace": str(workspace.root),
            "feedback": {
                "metrics": m,
                "signals": {"qualified": result.signals_total,
                            "dropped": result.signals_dropped},
                "per_strategy": per_strategy,
                "symbols": list(data.keys()),
                "timeframe": cfg.scan.timeframe,
                "strategies": [s.name for s in strategies],
            },
            "artifacts": arts,
        }
        _write_envelope(payload)
        return 0

    console.print(f"\n[bold]run workspace[/bold] -> {workspace.root}")
    console.print(f"  [cyan]machine[/cyan] (ML)  {', '.join(arts['machine'].values()) or '-'}")
    console.print(f"  [cyan]agent[/cyan]   (LLM) {arts['agent'].get('summary', '-')}")
    console.print(
        f"  [cyan]human[/cyan]   (PM)  "
        f"{arts['human'].get('report', '-')} | {arts['human'].get('dashboard', '-')}"
    )
    return 0


_QSIM_ENGINE_KEYS = ("perturbation", "walkforward", "leave_one_out", "significance")


def cmd_qsim(cfg: EngineConfig, args) -> int:
    """Run the QSIM anti-overfitting Structural Immunity Matrix on the config.

    Exit code is 0 for IMMUNE / CONDITIONAL and 1 for FRAGILE so the matrix can
    gate a CI pipeline.
    """
    from breakq.application.qsim import QSIMHarness, QSIMMatrix, render_console, write_workspace

    if not cfg.qsim.enabled:
        console.print("[yellow]qsim.enabled is false in config; enabling for this run.[/yellow]")
        cfg.qsim.enabled = True

    # --quick: shrink the sample budget for a fast first pass.
    if getattr(args, "quick", False):
        cfg.qsim.perturbation.samples = min(cfg.qsim.perturbation.samples, 8)
        cfg.qsim.perturbation.grid_points = 2
        cfg.qsim.walkforward.n_splits = min(cfg.qsim.walkforward.n_splits, 4)
        cfg.qsim.significance.bootstrap = min(cfg.qsim.significance.bootstrap, 500)
        log.info("qsim: --quick reduced sample budget")

    # --engines: restrict to a subset.
    sel = getattr(args, "engines", None)
    if sel and sel.strip().lower() != "all":
        keys = {s.strip() for s in sel.split(",") if s.strip()}
        unknown = keys - set(_QSIM_ENGINE_KEYS)
        if unknown:
            raise SystemExit(
                f"unknown qsim engine(s) {sorted(unknown)}; "
                f"choose from {', '.join(_QSIM_ENGINE_KEYS)}"
            )
        cfg.qsim.perturbation.enabled = "perturbation" in keys
        cfg.qsim.walkforward.enabled = "walkforward" in keys
        cfg.qsim.leave_one_out.enabled = "leave_one_out" in keys
        cfg.qsim.significance.enabled = "significance" in keys

    data, provider = _fetch_universe(cfg, args)
    if not data:
        if getattr(args, "json", False):
            return _emit_json_error("qsim", "no data available for any symbol")
        console.print("[red]no data available for any symbol[/red]")
        return 1

    harness = QSIMHarness(cfg, data, timeframe=cfg.scan.timeframe,
                          calendar=provider.calendar)
    matrix = QSIMMatrix(harness, cfg)
    console.print(
        f"[dim]Running QSIM over {len(data)} assets x {harness.n_bars()} bars "
        f"({cfg.scan.timeframe}); this runs many backtests and may take a few minutes...[/dim]"
    )
    report = matrix.run(progress=lambda stage: console.print(f"  [dim]- {stage}[/dim]"))

    rc = 1 if report.fragile else 0
    return _finish_protocol("qsim", report, rc, cfg, args,
                            render_console=render_console,
                            write_workspace=write_workspace, label="qsim")


def _run_backtest(cfg: EngineConfig, args):
    """Run a single backtest and return ``(result, data, provider)``.

    Used by the MOFP fitness command, which needs the raw result object (not the
    artifact tiers).  Streams nothing to disk (NullLedgerWriter).
    """
    strategies = build_strategies(cfg)
    data, provider = _fetch_universe(cfg, args)
    if not data:
        return None, {}, provider
    bt = Backtester(strategies, cfg, calendar=provider.calendar,
                    ledger=NullLedgerWriter(), fundamentals=make_fundamentals(cfg))
    result = bt.run(data, cfg.scan.timeframe)
    return result, data, provider


def cmd_fitness(cfg: EngineConfig, args) -> int:
    """Run the MOFP Multi-Objective Fitness & Penalty Engine on the config.

    Evaluates the current config's backtest for holistic viability (composite
    fitness score + hard kill-switches).  With ``--baseline <config>`` it also
    runs that config and applies the trade-off degradation veto (did the change
    sacrifice a structural pillar to chase the headline metric?).

    Exit code is 0 for HEALTHY / ACCEPTABLE / WEAK and 1 for NON_VIABLE /
    REJECTED so it can gate a CI / promotion pipeline.
    """
    from breakq.application.mofp import MOFPEngine, render_console, write_workspace

    if not cfg.mofp.enabled:
        console.print("[yellow]mofp.enabled is false in config; enabling for this run.[/yellow]")
        cfg.mofp.enabled = True

    console.print("[dim]Running candidate backtest for fitness evaluation...[/dim]")
    result, data, provider = _run_backtest(cfg, args)
    if result is None:
        if getattr(args, "json", False):
            return _emit_json_error("fitness", "no data available for any symbol")
        console.print("[red]no data available for any symbol[/red]")
        return 1

    baseline_result = None
    if getattr(args, "baseline", None):
        console.print(f"[dim]Running baseline config {args.baseline!r} for trade-off comparison...[/dim]")
        base_cfg = load_config(args.baseline)
        _apply_overrides(base_cfg, args)
        baseline_result, _, _ = _run_backtest(base_cfg, args)
        if baseline_result is None:
            console.print("[yellow]baseline produced no data; evaluating candidate standalone.[/yellow]")

    engine = MOFPEngine(cfg.mofp)
    report = engine.evaluate(
        result, baseline=baseline_result,
        timeframe=cfg.scan.timeframe, calendar=provider.calendar,
        label="candidate",
        context={
            "symbols": list(data.keys()),
            "timeframe": cfg.scan.timeframe,
            "strategies": sorted(k for k, v in cfg.strategies.items()
                                 if (v or {}).get("enabled", True)),
            "baseline_config": getattr(args, "baseline", None),
        },
    )

    rc = 1 if (report.non_viable or report.rejected) else 0
    return _finish_protocol("fitness", report, rc, cfg, args,
                            render_console=render_console,
                            write_workspace=write_workspace, label="mofp")


def cmd_wfocv(cfg: EngineConfig, args) -> int:
    """Run the WFO-CV Hybrid Cross-Validation & Temporal Isolation protocol.

    Three engines (overlapping walk-forward, purged K-fold + bias audit, and
    combinatorial purged CV) re-run the production pipeline on REAL data under
    adversarial temporal periods and fold into one deterministic institutional
    verdict.  Exit code is 0 for INSTITUTIONAL_GRADE / ROBUST / DEPLOYABLE and 1
    for WEAK / OVERFIT so it can gate a promotion / CI pipeline.
    """
    from breakq.shared.timeframes import bars_per_year
    from breakq.application.wfocv import WFOCVHarness, WFOCVProtocol, render_console, write_workspace

    if not cfg.wfocv.enabled:
        console.print("[yellow]wfocv.enabled is false in config; enabling for this run.[/yellow]")
        cfg.wfocv.enabled = True

    # Honor the 24/6/6-month windows: fetch enough real history (train + test +
    # a couple of steps) unless the user pinned --bars or a date range.  The
    # engines still adapt downward if the universe is shorter than requested.
    w = cfg.wfocv.walkforward
    if getattr(args, "bars", None) is None and not (cfg.backtest.start_date or cfg.backtest.end_date):
        cal = "equities" if cfg.scan.provider == "yahoo" else "crypto"
        bpm = bars_per_year(cfg.scan.timeframe, cal) / 12.0
        needed_months = w.train_months + w.test_months + 2.0 * w.step_months
        required = int(needed_months * bpm * 1.1)
        if required > cfg.backtest.bars:
            log.info("wfocv: bumping fetch from %d to %d bars to honor %.0f-month windows",
                     cfg.backtest.bars, required, needed_months)
            cfg.backtest.bars = min(required, 12000)

    # --quick: shrink the budget for a fast first pass.  Only the CPCV path budget
    # is reduced — purged_cv.n_folds is left intact so the PSR/DSR bias audit (a
    # statistical verdict) is reproducible regardless of the speed flag.
    if getattr(args, "quick", False):
        cfg.wfocv.cpcv.n_groups = min(cfg.wfocv.cpcv.n_groups, 8)
        cfg.wfocv.cpcv.target_paths = min(cfg.wfocv.cpcv.target_paths, 300)
        log.info("wfocv: --quick reduced the validation budget")

    data, provider = _fetch_universe(cfg, args)
    if not data:
        if getattr(args, "json", False):
            return _emit_json_error("wfocv", "no data available for any symbol")
        console.print("[red]no data available for any symbol[/red]")
        return 1

    harness = WFOCVHarness(cfg, data, timeframe=cfg.scan.timeframe, calendar=provider.calendar)
    protocol = WFOCVProtocol(harness, cfg)
    console.print(
        f"[dim]Running WFO-CV over {len(data)} assets x {harness.n_bars()} bars "
        f"(~{harness.span_months():.0f} months, {cfg.scan.timeframe}); this runs many "
        f"backtests across time slices and may take a few minutes...[/dim]"
    )
    report = protocol.run(progress=lambda stage: console.print(f"  [dim]- {stage}[/dim]"))

    rc = 0 if report.deployable else 1
    return _finish_protocol("wfocv", report, rc, cfg, args,
                            render_console=render_console,
                            write_workspace=write_workspace, label="wfocv",
                            human_extra_key="tearsheet")


_ROBUSTNESS_PROTOCOLS = ("qsim", "mofp", "wfocv")


def cmd_robustness(cfg: EngineConfig, args) -> int:
    """Run the unified Robustness Framework over the configured strategy.

    Folds QSIM (structural immunity), MOFP (holistic health) and WFO-CV (temporal
    isolation) into one deterministic verdict.  Exit code is 0 for CERTIFIED /
    ROBUST / CONDITIONAL and 1 for FRAGILE / NON_VIABLE / INCONCLUSIVE so it can
    gate a promotion / CI pipeline.
    """
    from breakq.shared.timeframes import bars_per_year
    from breakq.application.robustness import RobustnessFramework, render_console, write_workspace

    if not cfg.robustness.enabled:
        console.print("[yellow]robustness.enabled is false in config; enabling for this run.[/yellow]")
        cfg.robustness.enabled = True

    # Resolve the protocol selection (--protocols overrides config); force-enable
    # the chosen protocols for this run so the facade actually drives them.
    sel = getattr(args, "protocols", None)
    if sel and sel.strip().lower() != "all":
        chosen = {s.strip() for s in sel.split(",") if s.strip()}
        unknown = chosen - set(_ROBUSTNESS_PROTOCOLS)
        if unknown:
            raise SystemExit(
                f"unknown protocol(s) {sorted(unknown)}; "
                f"choose from {', '.join(_ROBUSTNESS_PROTOCOLS)}"
            )
    else:
        chosen = set(cfg.robustness.protocols) & set(_ROBUSTNESS_PROTOCOLS)
    cfg.robustness.protocols = tuple(p for p in _ROBUSTNESS_PROTOCOLS if p in chosen)
    for p in chosen:
        setattr(getattr(cfg, p), "enabled", True)

    # WFO-CV needs enough real history to honor its 24/6/6-month calendar windows;
    # bump the fetch when it's selected (same logic as `breakq wfocv`).
    if "wfocv" in chosen and getattr(args, "bars", None) is None \
            and not (cfg.backtest.start_date or cfg.backtest.end_date):
        w = cfg.wfocv.walkforward
        cal = "equities" if cfg.scan.provider == "yahoo" else "crypto"
        bpm = bars_per_year(cfg.scan.timeframe, cal) / 12.0
        needed_months = w.train_months + w.test_months + 2.0 * w.step_months
        required = int(needed_months * bpm * 1.1)
        if required > cfg.backtest.bars:
            log.info("robustness: bumping fetch from %d to %d bars to honor WFO-CV windows",
                     cfg.backtest.bars, required)
            cfg.backtest.bars = min(required, 12000)

    # --quick: shrink the QSIM + WFO-CV budgets for a fast first pass.
    if getattr(args, "quick", False):
        cfg.qsim.perturbation.samples = min(cfg.qsim.perturbation.samples, 8)
        cfg.qsim.perturbation.grid_points = 2
        cfg.qsim.walkforward.n_splits = min(cfg.qsim.walkforward.n_splits, 4)
        cfg.qsim.significance.bootstrap = min(cfg.qsim.significance.bootstrap, 500)
        # NB: leave wfocv.purged_cv.n_folds untouched — shrinking it perturbs the
        # PSR/DSR bias audit (a statistical verdict must not depend on the speed
        # flag); the CPCV path budget below is where the real speed-up comes from.
        cfg.wfocv.cpcv.n_groups = min(cfg.wfocv.cpcv.n_groups, 8)
        cfg.wfocv.cpcv.target_paths = min(cfg.wfocv.cpcv.target_paths, 300)
        log.info("robustness: --quick reduced the validation budget")

    data, provider = _fetch_universe(cfg, args)
    if not data:
        if getattr(args, "json", False):
            return _emit_json_error("robustness", "no data available for any symbol")
        console.print("[red]no data available for any symbol[/red]")
        return 1

    framework = RobustnessFramework(cfg, data, timeframe=cfg.scan.timeframe,
                                    calendar=provider.calendar)
    console.print(
        f"[dim]Running the Robustness Framework ({', '.join(cfg.robustness.protocols)}) "
        f"over {len(data)} assets; this runs many backtests and may take several "
        f"minutes...[/dim]"
    )
    report = framework.run(progress=lambda stage: console.print(f"  [dim]- {stage}[/dim]"))

    rc = 0 if report.deployable else 1
    return _finish_protocol("robustness", report, rc, cfg, args,
                            render_console=render_console,
                            write_workspace=write_workspace, label="robustness")


def cmd_news(cfg: EngineConfig, args) -> int:
    """Inspect the fundamental/news state of the configured universe."""
    fcfg = cfg.fundamentals
    if not fcfg.enabled:
        console.print(
            "[yellow]fundamentals.enabled is false in config; evaluating anyway "
            "for inspection (signals would NOT be filtered).[/yellow]"
        )
        fcfg.enabled = True
    flt = make_fundamentals(cfg)
    now = datetime.now(timezone.utc)

    table = Table(
        title=f"Fundamental & news state - {now.strftime('%Y-%m-%d %H:%M UTC')} "
              f"(news={fcfg.news_provider}, lookback {fcfg.sentiment_lookback_hours:.0f}h)"
    )
    for col in ("symbol", "asset", "headlines", "sentiment", "long ok",
                "short ok", "blackout", "next event"):
        table.add_column(col, justify="left")

    for sym in cfg.scan.symbols:
        asset = base_asset(sym)
        d_long = flt.evaluate(sym, "long", now)
        d_short = flt.evaluate(sym, "short", now)
        sent = f"{d_long.sentiment:+.2f}" if d_long.sentiment is not None else "-"
        if d_long.sentiment is not None:
            color = "green" if d_long.sentiment > 0.1 else "red" if d_long.sentiment < -0.1 else "dim"
            sent = f"[{color}]{sent}[/{color}]"
        nxt = flt.calendar.next_event(sym, asset, now)
        nxt_str = "-"
        if nxt is not None:
            hours = (nxt.ts - now).total_seconds() / 3600.0
            nxt_str = f"{nxt.name} ({nxt.impact}) in {hours:,.0f}h"
        table.add_row(
            sym, asset, str(d_long.news_count), sent,
            "[green]yes[/green]" if d_long.allowed else f"[red]no[/red] ({d_long.reason})",
            "[green]yes[/green]" if d_short.allowed else f"[red]no[/red] ({d_short.reason})",
            d_long.blackout_event or "-", nxt_str,
        )
    console.print(table)
    return 0


# ---------------------------------------------------------------- argparse
def _add_live_flags(p: argparse.ArgumentParser) -> None:
    """Flags shared by the broker-facing commands (live / flatten / reconcile)."""
    g = p.add_mutually_exclusive_group()
    g.add_argument("--live", action="store_true",
                   help="engage the real broker (default is DRY-RUN, no real orders)")
    g.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="force dry-run against the in-memory exchange")
    venue = p.add_mutually_exclusive_group()
    venue.add_argument("--testnet", action="store_true", default=None,
                       help="use the exchange testnet (default for live)")
    venue.add_argument("--mainnet", action="store_true",
                       help="use the production exchange (REAL CAPITAL)")
    p.add_argument("--confirm-live", action="store_true", dest="confirm_live",
                   help="required, with live.confirm_live=true, to trade REAL CAPITAL")


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", help="YAML config file (see config/default.yaml)")
    p.add_argument("--provider",
                   choices=["binance", "binance_futures", "yahoo", "synthetic"])
    p.add_argument("--symbols", help="comma-separated symbol list")
    p.add_argument("--timeframe", help="bar interval, e.g. 15m 1h 4h 1d")
    p.add_argument("--min-score", type=float, dest="min_score")
    p.add_argument("--no-fundamentals", action="store_true", dest="no_fundamentals",
                   help="disable the fundamental/news filter for this run")
    p.add_argument("--set", action="append", metavar="KEY=VALUE", dest="set",
                   help="override a config value by dotted path, e.g. "
                        "--set strategies.breakout.lookback=30 "
                        "--set risk.stop_atr_mult=1.5 (repeatable)")
    p.add_argument("--json", action="store_true", dest="json",
                   help="emit a machine-readable JSON verdict to stdout "
                        "(decorative output goes to stderr); for agent/CI use")
    p.add_argument("-v", "--verbose", action="store_true")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="breakq", description=BANNER)
    parser.add_argument("--version", action="version", version=f"breakq {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="scan the universe once and print setups")
    _add_common(p_scan)

    p_run = sub.add_parser("run", help="continuous signal scanning loop")
    _add_common(p_run)
    p_run.add_argument("--poll", type=int,
                       help="legacy fixed poll: seconds between scans "
                            "(default: aligned to bar closes)")
    p_run.add_argument("--once", action="store_true")

    p_paper = sub.add_parser("paper", help="live paper-trading loop")
    _add_common(p_paper)
    p_paper.add_argument("--poll", type=int,
                         help="legacy fixed poll: seconds between cycles "
                              "(default: aligned to bar closes)")
    p_paper.add_argument("--once", action="store_true")
    p_paper.add_argument("--equity", type=float, help="reset paper equity to this amount")

    p_live = sub.add_parser(
        "live", help="LIVE trading via a broker (dry-run by default; real orders need --live)")
    _add_common(p_live)
    _add_live_flags(p_live)
    p_live.add_argument("--poll", type=int,
                        help="legacy fixed poll: seconds between full cycles "
                             "(default: bar-close-aligned scans + "
                             "manage sweeps every live.manage_poll_seconds)")
    p_live.add_argument("--once", action="store_true")

    p_flat = sub.add_parser("flatten", help="emergency: cancel all orders + close all positions")
    _add_common(p_flat)
    _add_live_flags(p_flat)

    p_rec = sub.add_parser("reconcile", help="reconcile engine state with the exchange (re-arm stops, clean orders)")
    _add_common(p_rec)
    _add_live_flags(p_rec)

    p_bt = sub.add_parser("backtest", help="historical simulation")
    _add_common(p_bt)
    p_bt.add_argument("--bars", type=int, help="history length in bars")
    p_bt.add_argument("--equity", type=float, help="initial equity")
    p_bt.add_argument("--no-cache", action="store_true", help="bypass the data cache")
    p_bt.add_argument("--detailed", action="store_true", help="print detailed breakdown reports")
    p_bt.add_argument("--start", metavar="YYYY-MM-DD",
                      help="backtest start date (inclusive, UTC); overrides start_date in config")
    p_bt.add_argument("--end", metavar="YYYY-MM-DD",
                      help="backtest end date (inclusive, UTC); overrides end_date in config")

    p_qsim = sub.add_parser(
        "qsim", help="run the QSIM anti-overfitting structural-immunity matrix")
    _add_common(p_qsim)
    p_qsim.add_argument("--bars", type=int, help="history length in bars")
    p_qsim.add_argument("--no-cache", action="store_true", help="bypass the data cache")
    p_qsim.add_argument("--quick", action="store_true",
                        help="reduced sample budget for a fast pass")
    p_qsim.add_argument("--engines",
                        help="comma list of engines to run "
                             "(perturbation,walkforward,leave_one_out,significance); default all")
    p_qsim.add_argument("--start", metavar="YYYY-MM-DD",
                        help="evaluation start date (inclusive, UTC)")
    p_qsim.add_argument("--end", metavar="YYYY-MM-DD",
                        help="evaluation end date (inclusive, UTC)")

    p_fit = sub.add_parser(
        "fitness", help="run the MOFP multi-objective fitness & penalty engine")
    _add_common(p_fit)
    p_fit.add_argument("--bars", type=int, help="history length in bars")
    p_fit.add_argument("--no-cache", action="store_true", help="bypass the data cache")
    p_fit.add_argument("--baseline", metavar="CONFIG",
                       help="baseline YAML config to compare against (enables the trade-off veto)")
    p_fit.add_argument("--start", metavar="YYYY-MM-DD",
                       help="evaluation start date (inclusive, UTC)")
    p_fit.add_argument("--end", metavar="YYYY-MM-DD",
                       help="evaluation end date (inclusive, UTC)")

    p_wfocv = sub.add_parser(
        "wfocv", help="run the WFO-CV hybrid cross-validation & temporal isolation protocol")
    _add_common(p_wfocv)
    p_wfocv.add_argument("--bars", type=int, help="history length in bars (default: auto from windows)")
    p_wfocv.add_argument("--no-cache", action="store_true", help="bypass the data cache")
    p_wfocv.add_argument("--quick", action="store_true",
                         help="reduced validation budget for a fast pass")
    p_wfocv.add_argument("--start", metavar="YYYY-MM-DD",
                         help="evaluation start date (inclusive, UTC)")
    p_wfocv.add_argument("--end", metavar="YYYY-MM-DD",
                         help="evaluation end date (inclusive, UTC)")

    p_robust = sub.add_parser(
        "robustness", help="run the unified Robustness Framework (QSIM + MOFP + WFO-CV)")
    _add_common(p_robust)
    p_robust.add_argument("--bars", type=int, help="history length in bars (default: auto from WFO-CV windows)")
    p_robust.add_argument("--no-cache", action="store_true", help="bypass the data cache")
    p_robust.add_argument("--quick", action="store_true",
                          help="reduced validation budget for a fast pass")
    p_robust.add_argument("--protocols",
                          help="comma list of protocols to run (qsim,mofp,wfocv); default all")
    p_robust.add_argument("--start", metavar="YYYY-MM-DD",
                          help="evaluation start date (inclusive, UTC)")
    p_robust.add_argument("--end", metavar="YYYY-MM-DD",
                          help="evaluation end date (inclusive, UTC)")

    p_news = sub.add_parser("news", help="inspect fundamental/news state per symbol")
    _add_common(p_news)

    args = parser.parse_args(argv)

    # In --json mode keep stdout a clean JSON channel: route every decorative
    # print and log record to stderr by swapping the module console.
    global console
    json_mode = getattr(args, "json", False)
    if json_mode:
        console = Console(stderr=True)
    _setup_logging(args.verbose)
    if not json_mode:
        console.print(f"[dim]{BANNER}[/dim]")

    cfg = load_config(args.config)
    _apply_overrides(cfg, args)
    _apply_set_overrides(cfg, args)

    # Persist a full timestamped log of long-running sessions (not in --json mode,
    # which must keep stdout/stderr uncluttered for the agent channel).
    if not json_mode and args.cmd in _SESSION_MODE:
        _attach_session_logfile(cfg, _SESSION_MODE[args.cmd])

    handlers = {"scan": cmd_scan, "run": cmd_run, "paper": cmd_paper,
                "live": cmd_live, "flatten": cmd_flatten, "reconcile": cmd_reconcile,
                "backtest": cmd_backtest, "qsim": cmd_qsim, "fitness": cmd_fitness,
                "wfocv": cmd_wfocv, "robustness": cmd_robustness, "news": cmd_news}
    try:
        return handlers[args.cmd](cfg, args)
    except Exception as exc:  # noqa: BLE001
        # In agent mode any failure (e.g. an invalid tuned param) must still come
        # back as a structured envelope, never a raw traceback on stderr.
        if json_mode:
            log.exception("command %s failed", args.cmd)
            return _emit_json_error(args.cmd, f"{type(exc).__name__}: {exc}")
        raise


if __name__ == "__main__":
    sys.exit(main())
