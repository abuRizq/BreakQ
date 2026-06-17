"""Back-compat re-export.

The ``DataProvider`` abstraction + ``DataError`` are domain ports now; they live
in ``breakq.domain.ports``. This module re-exports them so the sibling provider
adapters (``binance``/``yahoo``/``synthetic``/``cached``) keep importing them
from ``.base`` unchanged.
"""
from __future__ import annotations

from breakq.domain.ports import DataError, DataProvider

__all__ = ["DataError", "DataProvider"]
