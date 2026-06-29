"""Broker adapters: concrete implementations of the ``domain.ports.Broker`` port.

  * :class:`~breakq.infrastructure.broker.fake.FakeBroker` — a deterministic
    in-memory USD-M futures exchange used for dry-run and tests.
  * :class:`~breakq.infrastructure.broker.binance_futures.BinanceFuturesBroker`
    — the real signed Binance USD-M perpetual-futures trading client.
  * :class:`~breakq.infrastructure.broker.mt5.MT5Broker` — the MetaTrader 5
    venue (FTMO and any other MT5 prop firm / broker).
"""
from __future__ import annotations

from .fake import FakeBroker

__all__ = ["FakeBroker", "build_broker"]


def build_broker(cfg, *, dry_run: bool):
    """Composition helper: build the broker the live trader should use.

    Dry-run (the safe default) always returns a :class:`FakeBroker` seeded from
    the configured starting equity, regardless of venue, so no real order can be
    sent.  Only an explicit live run constructs the real venue adapter.
    """
    if dry_run:
        return FakeBroker(
            balance=cfg.live.dry_run_equity,
            fee_rate=cfg.execution.commission_bps / 1e4,
            leverage=int(cfg.execution.futures.leverage),
            quote_asset=cfg.live.quote_asset,
        )
    venue = cfg.live.broker
    if venue in ("binance_futures", "binance-futures"):
        from .binance_futures import BinanceFuturesBroker
        return BinanceFuturesBroker.from_config(cfg)
    if venue in ("mt5", "metatrader5", "ftmo"):
        from .mt5 import MT5Broker
        return MT5Broker.from_config(cfg)
    raise ValueError(
        f"unknown live broker {venue!r} "
        "(choose binance_futures | mt5, or use --dry-run)"
    )
