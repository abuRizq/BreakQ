"""Live (real-capital) trading orchestration.

The application-layer use case that drives the SAME signal pipeline as the
scanner/backtester but routes intents to a real broker through the OMS, with
reconciliation, server-side protective stops, a real-equity loss guard, a
pre-trade risk gate and a kill switch.  Depends only on domain + shared; the
concrete broker is injected by the composition root (the CLI).
"""
from __future__ import annotations

from .trader import LiveTrader

__all__ = ["LiveTrader"]
