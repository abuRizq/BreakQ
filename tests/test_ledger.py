"""Comprehensive tests for the Analytical Vector JSONL Ledger system.

Covers: writer I/O, snapshot builders, reconstruction/joining, schema
conformance, no-lookahead invariant, and end-to-end backtest integration.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import uuid

import pandas as pd
import pytest

from breakq.backtest import Backtester
from breakq.config import EngineConfig, LedgerConfig
from breakq.data import SyntheticProvider
from breakq.ledger import (
    LedgerWriter,
    NullLedgerWriter,
    build_blocked_update,
    build_filled_update,
    build_signal_row,
    build_terminal_update,
    build_tp1_update,
    build_trailing_update,
    generate_signal_id,
    load_raw,
    reconstruct_ledger,
    signal_features_df,
    terminal_outcomes_df,
)
from breakq.ledger.schema import SCHEMA_VERSION
from breakq.models import ExitFill, Position, Signal, Trade
from breakq.signals import DonchianBreakout, MomentumPullback, SqueezeBreakout, enrich


# ─────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────

@pytest.fixture
def tmp_path_str(tmp_path):
    return str(tmp_path / "test_ledger.jsonl")


@pytest.fixture
def sample_signal():
    return Signal(
        ts=pd.Timestamp("2026-01-15T08:00:00Z"),
        symbol="BTCUSDT",
        timeframe="4h",
        strategy="breakout",
        direction="long",
        entry=42780.0,
        stop=41620.0,
        targets=(43940.0, 45100.0, 46260.0),
        atr=580.0,
        score=66.2,
        grade="B",
        components={"trend": 0.72, "momentum": 0.45, "volume": 0.62,
                    "quality": 0.88, "structure": 0.54, "rs": 0.80},
        signal_id=generate_signal_id(),
    )


@pytest.fixture
def sample_fdf():
    """Enriched DataFrame with enough columns for snapshot extraction."""
    provider = SyntheticProvider(seed=42)
    df = provider.fetch_ohlcv("TESTUSDT", "4h", limit=300)
    return enrich(df)


@pytest.fixture
def sample_position(sample_signal):
    return Position(
        symbol="BTCUSDT",
        direction="long",
        qty=0.862,
        entry_price=42828.0,
        entry_ts=pd.Timestamp("2026-01-15T12:00:00Z"),
        stop=41620.0,
        targets=[43940.0, 45100.0, 46260.0],
        atr=580.0,
        strategy="breakout",
        score=66.2,
        initial_qty=0.862,
        initial_stop=41620.0,
        high_water=45200.0,
        tp1_done=True,
        fees_paid=7.50,
        realized_gross=1264.49,
        exits=[
            ExitFill(ts=pd.Timestamp("2026-01-16T20:00:00Z"), price=43940.0,
                     qty=0.431, reason="tp1"),
            ExitFill(ts=pd.Timestamp("2026-01-18T04:00:00Z"), price=44650.0,
                     qty=0.431, reason="stop"),
        ],
        signal_id=sample_signal.signal_id,
    )


@pytest.fixture
def sample_trade():
    return Trade(
        symbol="BTCUSDT",
        strategy="breakout",
        direction="long",
        entry_ts=pd.Timestamp("2026-01-15T12:00:00Z"),
        exit_ts=pd.Timestamp("2026-01-18T04:00:00Z"),
        entry_price=42828.0,
        exit_price=44295.0,
        qty=0.862,
        pnl=1256.99,
        fees=7.50,
        r_multiple=1.08,
        reason="stop",
        bars_held=10.0,
        score=66.2,
    )


# ─────────────────────────────────────────────────────────────────
# Writer tests
# ─────────────────────────────────────────────────────────────────

class TestLedgerWriter:
    def test_write_and_flush(self, tmp_path_str):
        with LedgerWriter(tmp_path_str, buffer_size=10) as writer:
            writer.write({"test": 1})
            writer.write({"test": 2})
            # not flushed yet (buffer_size=10)
            assert not os.path.exists(tmp_path_str) or os.path.getsize(tmp_path_str) == 0

        # after close, all rows flushed
        with open(tmp_path_str) as f:
            lines = f.readlines()
        assert len(lines) == 2

    def test_auto_flush_at_buffer_size(self, tmp_path_str):
        writer = LedgerWriter(tmp_path_str, buffer_size=3)
        writer.write({"a": 1})
        writer.write({"a": 2})
        writer.write({"a": 3})  # should trigger flush

        with open(tmp_path_str) as f:
            lines = f.readlines()
        assert len(lines) == 3
        writer.close()

    def test_rows_written_count(self, tmp_path_str):
        with LedgerWriter(tmp_path_str, buffer_size=100) as writer:
            for i in range(50):
                writer.write({"i": i})
            assert writer.rows_written == 50

    def test_nan_inf_serialization(self, tmp_path_str):
        with LedgerWriter(tmp_path_str, buffer_size=1) as writer:
            writer.write({"nan": float("nan"), "inf": float("inf"), "val": 42.0})
        with open(tmp_path_str) as f:
            row = json.loads(f.readline())
        assert row["nan"] is None
        assert row["inf"] is None
        assert row["val"] == 42.0

    def test_creates_parent_directories(self, tmp_path):
        deep_path = str(tmp_path / "a" / "b" / "c" / "test.jsonl")
        with LedgerWriter(deep_path, buffer_size=1) as writer:
            writer.write({"test": True})
        assert os.path.exists(deep_path)

    def test_compress_on_close(self, tmp_path_str):
        with LedgerWriter(tmp_path_str, buffer_size=1, compress_on_close=True) as writer:
            writer.write({"test": "data"})
        assert os.path.exists(tmp_path_str + ".gz")
        assert not os.path.exists(tmp_path_str)


class TestNullLedgerWriter:
    def test_noop(self):
        writer = NullLedgerWriter()
        writer.write({"test": 1})
        writer.flush()
        writer.close()
        assert writer.rows_written == 0

    def test_context_manager(self):
        with NullLedgerWriter() as writer:
            writer.write({"test": 1})
        assert writer.rows_written == 0


# ─────────────────────────────────────────────────────────────────
# Snapshot builder tests
# ─────────────────────────────────────────────────────────────────

class TestSnapshotBuilders:
    def test_generate_signal_id_is_uuid(self):
        sid = generate_signal_id()
        # Should be valid UUID v4
        parsed = uuid.UUID(sid)
        assert parsed.version == 4

    def test_signal_row_structure(self, sample_signal, sample_fdf):
        cfg = EngineConfig()
        i = len(sample_fdf) - 1
        comps = {"trend": 0.72, "momentum": 0.45, "volume": 0.62,
                 "quality": 0.88, "structure": 0.54, "rs": 0.80}
        row = build_signal_row(
            sample_signal, sample_fdf, i, comps, cfg.score_weights,
            0.8, 10, "QUALIFIED", cfg.risk,
        )
        assert row["meta"]["row_type"] == "signal"
        assert row["meta"]["signal_id"] == sample_signal.signal_id
        assert row["meta"]["version"] == SCHEMA_VERSION
        assert row["signal"]["symbol"] == "BTCUSDT"
        assert row["lifecycle"]["state"] == "QUALIFIED"
        assert row["features"]["price"]["close"] is not None
        assert row["features"]["volatility"]["atr"] is not None
        assert row["scoring"]["composite_score"] > 0

    def test_signal_row_vetoed(self, sample_signal, sample_fdf):
        cfg = EngineConfig()
        i = len(sample_fdf) - 1
        comps = {"trend": 0.1, "momentum": 0.1, "volume": 0.1,
                 "quality": 0.1, "structure": 0.1, "rs": 0.1}
        row = build_signal_row(
            sample_signal, sample_fdf, i, comps, cfg.score_weights,
            0.5, 10, "VETOED", cfg.risk, veto_reason="below_min_score",
        )
        assert row["lifecycle"]["state"] == "VETOED"
        assert row["lifecycle"]["veto_reason"] == "below_min_score"
        # Features should still be present for vetoed signals
        assert "features" in row
        assert row["features"]["price"]["close"] is not None

    def test_no_features_in_update_rows(self, sample_signal):
        blocked = build_blocked_update(sample_signal.signal_id, "BLOCKED_LIMIT",
                                       "max_positions", None)
        assert "features" not in blocked
        assert "scoring" not in blocked
        assert blocked["meta"]["row_type"] == "update"

    def test_filled_update(self, sample_signal, sample_position):
        cfg = EngineConfig()
        row = build_filled_update(
            sample_signal.signal_id, sample_position, 42828.0, 100000.0,
            cfg.execution,
        )
        assert row["lifecycle"]["state"] == "FILLED"
        assert row["sizing"]["qty"] == 0.862
        assert row["sizing"]["equity_at_signal"] == 100000.0
        assert "features" not in row

    def test_tp1_update(self, sample_signal):
        row = build_tp1_update(sample_signal.signal_id)
        assert row["lifecycle"]["state"] == "TP1_HIT"
        assert row["meta"]["row_type"] == "update"

    def test_trailing_update(self, sample_signal):
        row = build_trailing_update(sample_signal.signal_id)
        assert row["lifecycle"]["state"] == "TRAILING"

    def test_terminal_update(self, sample_signal, sample_position, sample_trade):
        row = build_terminal_update(sample_signal.signal_id, sample_position,
                                    sample_trade)
        assert row["lifecycle"]["state"] == "CLOSED"
        assert row["execution"]["terminal_reason"] == "stop"
        assert row["execution"]["r_multiple"] == 1.08
        assert row["execution"]["tp1_done"] is True
        assert len(row["execution"]["exits"]) == 2
        assert "features" not in row

    def test_blocked_update_states(self, sample_signal):
        for state, reason in [
            ("BLOCKED_LIMIT", "max_positions"),
            ("BLOCKED_DUPLICATE", "symbol_in_positions"),
            ("BLOCKED_SIZING", "gap_beyond_stop"),
        ]:
            row = build_blocked_update(sample_signal.signal_id, state, reason)
            assert row["lifecycle"]["state"] == state
            assert row["lifecycle"]["veto_reason"] == reason


# ─────────────────────────────────────────────────────────────────
# Reader / reconstruction tests
# ─────────────────────────────────────────────────────────────────

class TestReader:
    def _write_lifecycle(self, path, signal_id):
        """Write a complete signal lifecycle to a file."""
        rows = [
            {
                "meta": {"signal_id": signal_id, "row_type": "signal",
                         "row_ts": "2026-01-15T08:00:00Z", "version": 1},
                "signal": {"ts": "2026-01-15T08:00:00Z", "symbol": "BTCUSDT",
                           "timeframe": "4h", "strategy": "breakout", "direction": "long"},
                "lifecycle": {"state": "QUALIFIED", "state_ts": "2026-01-15T08:00:00Z"},
                "features": {
                    "price": {"open": 42100, "high": 42850, "low": 41900, "close": 42780,
                              "volume": 15234.5, "ema_trend": 41200},
                    "volatility": {"atr": 580, "natr": 0.01356, "natr_rank": 0.62},
                    "momentum_trend": {"adx": 28.4, "plus_di": 32.1, "minus_di": 18.7,
                                       "rsi": 62.3, "vol_z": 1.85, "rs_mom": 0.34},
                    "cross_sectional": {"rs_rank": 0.8, "universe_size": 10},
                    "strategy_features": None,
                },
                "scoring": {
                    "components": {"trend": 0.72, "momentum": 0.45, "volume": 0.62,
                                   "quality": 0.88, "structure": 0.54, "rs": 0.8},
                    "weights": {"trend": 0.22, "momentum": 0.18, "volume": 0.18,
                                "quality": 0.18, "structure": 0.14, "rs": 0.1},
                    "composite_score": 66.2, "grade": "B",
                },
                "risk": {"entry": 42780, "stop": 41620, "initial_stop": 41620,
                         "targets": [43940, 45100, 46260], "risk_per_unit": 1160,
                         "stop_atr_mult": 2.0, "risk_pct": 0.01},
            },
            {
                "meta": {"signal_id": signal_id, "row_type": "update",
                         "row_ts": "2026-01-15T12:00:00Z", "version": 1},
                "lifecycle": {"state": "FILLED", "state_ts": "2026-01-15T12:00:00Z"},
                "sizing": {"equity_at_signal": 100000, "qty": 0.862, "notional": 36918.44,
                           "position_pct": 0.369, "fill_price": 42828, "slippage_bps": 5,
                           "commission_bps": 10, "entry_fee": 3.69},
            },
            {
                "meta": {"signal_id": signal_id, "row_type": "update",
                         "row_ts": "2026-01-18T04:00:00Z", "version": 1},
                "lifecycle": {"state": "CLOSED", "state_ts": "2026-01-18T04:00:00Z"},
                "execution": {
                    "fill_ts": "2026-01-15T12:00:00Z",
                    "exits": [{"ts": "2026-01-16T20:00:00Z", "price": 43940, "qty": 0.431,
                               "reason": "tp1", "fee": 1.89}],
                    "exit_ts": "2026-01-18T04:00:00Z",
                    "avg_exit_price": 44295, "pnl_gross": 1264.49, "pnl_net": 1256.99,
                    "total_fees": 7.5, "r_multiple": 1.08, "bars_held": 10.0,
                    "high_water": 45200, "final_stop": 43460, "tp1_done": True,
                    "terminal_reason": "stop",
                },
            },
        ]
        with open(path, "w") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")

    def test_load_raw(self, tmp_path):
        path = str(tmp_path / "test.jsonl")
        self._write_lifecycle(path, "test-id-123")
        rows = load_raw(path)
        assert len(rows) == 3
        assert rows[0]["meta"]["row_type"] == "signal"
        assert rows[1]["meta"]["row_type"] == "update"
        assert rows[2]["meta"]["row_type"] == "update"

    def test_reconstruct_ledger_joins_correctly(self, tmp_path):
        path = str(tmp_path / "test.jsonl")
        sid = "lifecycle-test-001"
        self._write_lifecycle(path, sid)
        df = reconstruct_ledger(path)

        assert len(df) == 1
        row = df.iloc[0]
        # Features from Phase 1
        assert row["features_price_close"] == 42780
        assert row["features_volatility_atr"] == 580
        # Lifecycle from final update
        assert row["lifecycle_state"] == "CLOSED"
        # Sizing from FILLED update
        assert row["sizing_qty"] == 0.862
        # Execution from CLOSED update
        assert row["execution_r_multiple"] == 1.08
        assert row["execution_terminal_reason"] == "stop"

    def test_no_lookahead_in_signal_features(self, tmp_path):
        """Features from Phase 1 should never contain execution data."""
        path = str(tmp_path / "test.jsonl")
        self._write_lifecycle(path, "test-no-lookahead")
        features_df = signal_features_df(path)

        assert len(features_df) == 1
        cols = features_df.columns
        # No execution-related columns in signal rows
        exec_cols = [c for c in cols if "execution" in c or "sizing" in c]
        assert len(exec_cols) == 0, f"Found execution columns in signal: {exec_cols}"

    def test_terminal_outcomes_df(self, tmp_path):
        path = str(tmp_path / "test.jsonl")
        self._write_lifecycle(path, "test-terminal")
        df = terminal_outcomes_df(path)
        assert len(df) == 1
        assert df.iloc[0]["lifecycle_state"] == "CLOSED"

    def test_multiple_signals_reconstruct(self, tmp_path):
        path = str(tmp_path / "multi.jsonl")
        with open(path, "w") as f:
            for sid_suffix in ["aaa", "bbb"]:
                sid = f"multi-{sid_suffix}"
                # Signal row
                f.write(json.dumps({
                    "meta": {"signal_id": sid, "row_type": "signal",
                             "row_ts": "2026-01-15T00:00:00Z", "version": 1},
                    "signal": {"ts": "2026-01-15T00:00:00Z", "symbol": f"SYM{sid_suffix.upper()}",
                               "timeframe": "4h", "strategy": "breakout", "direction": "long"},
                    "lifecycle": {"state": "QUALIFIED"},
                    "features": {"price": {"close": 100}, "volatility": {"atr": 5},
                                 "momentum_trend": {}, "cross_sectional": {"rs_rank": 0.5, "universe_size": 2},
                                 "strategy_features": None},
                    "scoring": {"components": {}, "weights": {}, "composite_score": 70, "grade": "B"},
                    "risk": {"entry": 100, "stop": 90, "initial_stop": 90, "targets": [110],
                             "risk_per_unit": 10, "stop_atr_mult": 2, "risk_pct": 0.01},
                }) + "\n")
                # Different terminal states
                if sid_suffix == "aaa":
                    f.write(json.dumps({
                        "meta": {"signal_id": sid, "row_type": "update",
                                 "row_ts": "2026-01-16T00:00:00Z", "version": 1},
                        "lifecycle": {"state": "BLOCKED_LIMIT", "veto_reason": "max_positions"},
                    }) + "\n")
                else:
                    f.write(json.dumps({
                        "meta": {"signal_id": sid, "row_type": "update",
                                 "row_ts": "2026-01-16T00:00:00Z", "version": 1},
                        "lifecycle": {"state": "FILLED"},
                    }) + "\n")

        df = reconstruct_ledger(path)
        assert len(df) == 2
        states = set(df["lifecycle_state"])
        assert "BLOCKED_LIMIT" in states
        assert "FILLED" in states


# ─────────────────────────────────────────────────────────────────
# End-to-end backtest integration
# ─────────────────────────────────────────────────────────────────

SYMBOLS = ["ALPHA", "BETA", "GAMMA"]


class TestBacktestLedgerIntegration:
    def _run_with_ledger(self, tmp_path):
        ledger_path = str(tmp_path / "backtest.jsonl")
        provider = SyntheticProvider(seed=11)
        data = {sym: provider.fetch_ohlcv(sym, "1h", limit=2200) for sym in SYMBOLS}
        cfg = EngineConfig()
        cfg.risk.min_score = 40.0
        cfg.ledger.include_vetoed = True
        strategies = [DonchianBreakout(), SqueezeBreakout(), MomentumPullback()]
        ledger = LedgerWriter(ledger_path, buffer_size=50)
        bt = Backtester(strategies, cfg, calendar="crypto", ledger=ledger)
        result = bt.run(data, "1h")
        ledger.close()
        return result, ledger_path

    def test_ledger_file_created(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        assert os.path.exists(path)
        rows = load_raw(path)
        assert len(rows) > 0, "Ledger should contain rows"

    def test_all_qualified_signals_have_gate_update(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        rows = load_raw(path)

        signal_ids = set()
        qualified_ids = set()
        update_ids = set()

        for row in rows:
            sid = row["meta"]["signal_id"]
            if row["meta"]["row_type"] == "signal":
                signal_ids.add(sid)
                if row["lifecycle"]["state"] == "QUALIFIED":
                    qualified_ids.add(sid)
            else:
                update_ids.add(sid)

        # Every qualified signal should have at least one update (FILLED or BLOCKED_*)
        missing = qualified_ids - update_ids
        assert len(missing) == 0, (
            f"{len(missing)} qualified signals have no gate update"
        )

    def test_all_filled_have_terminal(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        rows = load_raw(path)

        filled_ids = set()
        closed_ids = set()

        for row in rows:
            if row["meta"]["row_type"] != "update":
                continue
            sid = row["meta"]["signal_id"]
            state = row["lifecycle"]["state"]
            if state == "FILLED":
                filled_ids.add(sid)
            elif state == "CLOSED":
                closed_ids.add(sid)

        # Every filled signal should reach CLOSED
        missing = filled_ids - closed_ids
        assert len(missing) == 0, (
            f"{len(missing)} filled signals never reached CLOSED"
        )

    def test_vetoed_signals_logged(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        rows = load_raw(path)

        vetoed = [r for r in rows
                  if r["meta"]["row_type"] == "signal"
                  and r["lifecycle"]["state"] == "VETOED"]
        # With min_score=40 there should be some vetoed
        assert len(vetoed) > 0, "Expected some vetoed signals with min_score=40"

    def test_features_never_in_updates(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        rows = load_raw(path)

        for row in rows:
            if row["meta"]["row_type"] == "update":
                assert "features" not in row, (
                    f"Update row for {row['meta']['signal_id']} contains features (lookahead leak!)"
                )

    def test_reconstruct_matches_trades(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        df = reconstruct_ledger(path)

        closed = df[df["lifecycle_state"] == "CLOSED"]
        # Number of closed signals should match number of trades
        assert len(closed) == len(result.trades), (
            f"Reconstructed {len(closed)} closed signals but backtest produced {len(result.trades)} trades"
        )

    def test_signal_row_has_all_feature_groups(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        rows = load_raw(path)

        signal_rows = [r for r in rows if r["meta"]["row_type"] == "signal"]
        assert len(signal_rows) > 0

        for row in signal_rows[:10]:  # check first 10
            f = row["features"]
            assert "price" in f
            assert "volatility" in f
            assert "momentum_trend" in f
            assert "cross_sectional" in f
            assert f["price"]["close"] is not None or row["lifecycle"]["state"] == "STALE"

    def test_schema_version_consistent(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        rows = load_raw(path)

        for row in rows:
            assert row["meta"]["version"] == SCHEMA_VERSION

    def test_signal_id_format(self, tmp_path):
        result, path = self._run_with_ledger(tmp_path)
        rows = load_raw(path)

        for row in rows[:20]:
            sid = row["meta"]["signal_id"]
            # Must be valid UUID
            parsed = uuid.UUID(sid)
            assert parsed.version == 4


# ─────────────────────────────────────────────────────────────────
# Model extension tests
# ─────────────────────────────────────────────────────────────────

class TestModelExtensions:
    def test_signal_has_signal_id(self, sample_signal):
        assert sample_signal.signal_id
        assert uuid.UUID(sample_signal.signal_id).version == 4

    def test_signal_to_dict_includes_signal_id(self, sample_signal):
        d = sample_signal.to_dict()
        assert "signal_id" in d
        assert d["signal_id"] == sample_signal.signal_id

    def test_position_signal_id_roundtrip(self, sample_position):
        d = sample_position.to_dict()
        assert "signal_id" in d
        restored = Position.from_dict(d)
        assert restored.signal_id == sample_position.signal_id

    def test_position_trailing_emitted_default(self):
        pos = Position(
            symbol="X", direction="long", qty=1, entry_price=100,
            entry_ts=pd.Timestamp("2026-01-01"), stop=90, targets=[110],
            atr=5, strategy="test", score=60, initial_qty=1, initial_stop=90,
        )
        assert pos._trailing_emitted is False
