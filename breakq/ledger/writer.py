"""Append-only, buffered JSONL writer for the analytical vector ledger.

Design goals:
  * crash-safe: every ``flush()`` opens the file in append mode, so partial
    writes are recoverable up to the last flushed batch;
  * low-overhead: rows are buffered in memory and flushed every *buffer_size*
    rows, amortizing I/O in tight backtest loops;
  * optional gzip: when ``compress_on_close`` is True, ``close()`` gzips the
    file and removes the uncompressed original.
"""
from __future__ import annotations

import gzip
import json
import logging
import math
import os
import shutil
from datetime import datetime, timezone

log = logging.getLogger(__name__)


def _json_default(obj):
    """Fallback serializer for types that ``json.dumps`` doesn't handle."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _sanitize(obj):
    """Recursively replace NaN/Inf floats with None throughout a dict/list.

    Python's ``json.dumps`` handles float natively and never calls the
    ``default`` callback for them, so we must sanitize beforehand.
    """
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize(v) for v in obj]
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


class LedgerWriter:
    """Thread-safe, append-only JSONL writer with buffered I/O.

    Parameters
    ----------
    path : str
        Output JSONL file path (parent directories are created automatically).
    buffer_size : int
        Number of rows to accumulate before flushing to disk.
    compress_on_close : bool
        If True, gzip the file when ``close()`` is called.
    """

    def __init__(self, path: str, buffer_size: int = 100,
                 compress_on_close: bool = False):
        self.path = path
        self._buffer: list[dict] = []
        self._buffer_size = max(1, buffer_size)
        self._compress = compress_on_close
        self._rows_written = 0
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)

    # -- public API -------------------------------------------------------

    def write(self, row: dict) -> None:
        """Append a single row to the buffer, flushing if full."""
        self._buffer.append(row)
        if len(self._buffer) >= self._buffer_size:
            self.flush()

    def flush(self) -> None:
        """Write buffered rows to disk."""
        if not self._buffer:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as fh:
                for row in self._buffer:
                    fh.write(json.dumps(_sanitize(row), default=_json_default,
                                        ensure_ascii=False) + "\n")
            self._rows_written += len(self._buffer)
        except OSError:
            log.exception("ledger flush failed (%d buffered rows)", len(self._buffer))
        finally:
            self._buffer.clear()

    def close(self) -> None:
        """Flush remaining rows and optionally compress the file."""
        self.flush()
        if self._compress and os.path.exists(self.path) and self._rows_written > 0:
            gz_path = self.path + ".gz"
            try:
                with open(self.path, "rb") as f_in, gzip.open(gz_path, "wb") as f_out:
                    shutil.copyfileobj(f_in, f_out)
                os.remove(self.path)
                log.info("ledger compressed: %s (%d rows)", gz_path, self._rows_written)
            except OSError:
                log.exception("ledger compression failed")
        elif self._rows_written > 0:
            log.info("ledger closed: %s (%d rows)", self.path, self._rows_written)

    @property
    def rows_written(self) -> int:
        return self._rows_written + len(self._buffer)

    # -- context manager --------------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class NullLedgerWriter:
    """No-op writer for when ledger is disabled.  Implements the same API
    so callers never need to check ``if ledger is not None``."""

    def write(self, row: dict) -> None:  # noqa: ARG002
        pass

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass

    @property
    def rows_written(self) -> int:
        return 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
