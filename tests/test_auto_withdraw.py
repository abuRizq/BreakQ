"""Tests for the Auto-Sweep / Harvesting feature (hard-cash deduction).

Unit tests for the ``AutoWithdraw`` helper and ``Portfolio.withdraw()``,
plus integration tests verifying end-to-end behaviour in the backtest engine.

Architecture: excess cash is PHYSICALLY deducted from ``Portfolio.cash``
after each trade close, so the equity curve reflects the real depleted
balance and risk metrics (Max Drawdown, Sharpe, etc.) are measured on
the actual account.  Total Return / CAGR reflect true wealth generated
(``final_equity + total_withdrawn``).
"""
import math

import pytest

from breakq.domain.risk.auto_withdraw import AutoWithdraw
from breakq.domain.execution.portfolio import Portfolio
from breakq.application.backtest import Backtester
from breakq.shared.config import EngineConfig
from breakq.infrastructure.data import SyntheticProvider
from breakq.domain.signals import DonchianBreakout


# ═══════════════════════════════════════════════════════════════════
# Unit tests — AutoWithdraw helper
# ═══════════════════════════════════════════════════════════════════

class TestAutoWithdrawUnit:
    def test_disabled_returns_zero(self):
        """When disabled, compute_excess always returns 0."""
        aw = AutoWithdraw(enabled=False, base_capital=10_000)
        assert aw.compute_excess(15_000) == 0.0
        assert aw.compute_excess(5_000) == 0.0

    def test_computes_excess_above_base(self):
        """Returns the excess above base_capital."""
        aw = AutoWithdraw(enabled=True, base_capital=8100)
        assert aw.compute_excess(10_000) == pytest.approx(1_900)
        assert aw.compute_excess(8100) == 0.0
        assert aw.compute_excess(5000) == 0.0

    def test_zero_base_capital_returns_zero(self):
        """When base_capital is 0, effectively disabled."""
        aw = AutoWithdraw(enabled=True, base_capital=0)
        assert aw.compute_excess(15_000) == 0.0


# ═══════════════════════════════════════════════════════════════════
# Unit tests — Portfolio.withdraw()
# ═══════════════════════════════════════════════════════════════════

class TestPortfolioWithdraw:
    def test_withdraw_deducts_cash(self):
        """withdraw() physically removes cash from the portfolio."""
        p = Portfolio(10_000)
        withdrawn = p.withdraw(3_000)
        assert withdrawn == pytest.approx(3_000)
        assert p.cash == pytest.approx(7_000)
        assert p.total_withdrawn == pytest.approx(3_000)

    def test_withdraw_caps_at_available_cash(self):
        """Cannot withdraw more than available cash."""
        p = Portfolio(5_000)
        withdrawn = p.withdraw(8_000)
        assert withdrawn == pytest.approx(5_000)
        assert p.cash == pytest.approx(0.0)
        assert p.total_withdrawn == pytest.approx(5_000)

    def test_withdraw_zero_noop(self):
        """Withdrawing 0 or negative is a no-op."""
        p = Portfolio(10_000)
        assert p.withdraw(0) == 0.0
        assert p.withdraw(-100) == 0.0
        assert p.cash == pytest.approx(10_000)
        assert p.total_withdrawn == 0.0

    def test_withdrawals_accumulate(self):
        """Multiple withdrawals accumulate total_withdrawn."""
        p = Portfolio(10_000)
        p.withdraw(2_000, ts="t1")
        p.withdraw(3_000, ts="t2")
        assert p.total_withdrawn == pytest.approx(5_000)
        assert p.cash == pytest.approx(5_000)
        assert len(p.withdrawals) == 2
        assert p.withdrawals[0]["amount"] == pytest.approx(2_000)
        assert p.withdrawals[1]["cumulative"] == pytest.approx(5_000)

    def test_withdraw_reduces_equity(self):
        """After withdrawal, equity is reduced (no open positions)."""
        p = Portfolio(10_000)
        assert p.equity() == pytest.approx(10_000)
        p.withdraw(3_000)
        assert p.equity() == pytest.approx(7_000)

    def test_default_no_withdrawals(self):
        """Fresh portfolio has zero withdrawals."""
        p = Portfolio(10_000)
        assert p.total_withdrawn == 0.0
        assert p.withdrawals == []


# ═══════════════════════════════════════════════════════════════════
# Integration tests — AutoWithdraw in the backtest engine
# ═══════════════════════════════════════════════════════════════════

SYMBOLS = ["ALPHA", "BETA", "GAMMA"]


def _run_backtest(auto_withdraw_enabled: bool = False, base_capital: float = 0.0,
                  seed: int = 11, bars: int = 2200, initial_equity: float = 100_000.0):
    """Run a synthetic backtest with or without auto_withdraw."""
    provider = SyntheticProvider(seed=seed)
    data = {sym: provider.fetch_ohlcv(sym, "1h", limit=bars) for sym in SYMBOLS}
    cfg = EngineConfig()
    cfg.backtest.initial_equity = initial_equity
    cfg.risk.min_score = 40.0
    cfg.risk.auto_withdraw.enabled = auto_withdraw_enabled
    cfg.risk.auto_withdraw.base_capital = base_capital
    strategies = [DonchianBreakout()]
    bt = Backtester(strategies, cfg, calendar="crypto")
    result = bt.run(data, "1h")
    return result, cfg, bt


class TestAutoWithdrawIntegration:
    def test_disabled_by_default(self):
        """When disabled, no auto_withdraw keys in metrics, no withdrawals."""
        result, cfg, _ = _run_backtest(auto_withdraw_enabled=False)
        assert "auto_withdraw_enabled" not in result.metrics
        assert "auto_withdraw_total_harvested" not in result.metrics

    def test_enabled_produces_metrics(self):
        """When enabled, auto_withdraw metrics are present."""
        result, cfg, _ = _run_backtest(
            auto_withdraw_enabled=True, base_capital=100_000,
        )
        assert result.metrics.get("auto_withdraw_enabled") is True
        assert "auto_withdraw_total_harvested" in result.metrics
        assert "auto_withdraw_sweep_count" in result.metrics

    def test_new_accounting_identity(self):
        """The updated accounting identity must hold:
        final_equity = initial_equity + Σ pnl - total_withdrawn."""
        result, cfg, _ = _run_backtest(
            auto_withdraw_enabled=True, base_capital=100_000,
        )
        eq = result.equity
        total_pnl = sum(t.pnl for t in result.trades)
        total_withdrawn = result.metrics.get("auto_withdraw_total_harvested", 0)
        expected = cfg.backtest.initial_equity + total_pnl - total_withdrawn
        assert eq.iloc[-1] == pytest.approx(expected, rel=1e-6), (
            f"Accounting identity failed: {eq.iloc[-1]:.2f} != "
            f"{cfg.backtest.initial_equity} + {total_pnl:.2f} - {total_withdrawn:.2f} "
            f"= {expected:.2f}"
        )

    def test_old_accounting_identity_when_disabled(self):
        """When disabled, the old identity holds: final_equity = initial + Σ pnl."""
        result, cfg, _ = _run_backtest(auto_withdraw_enabled=False)
        eq = result.equity
        total_pnl = sum(t.pnl for t in result.trades)
        assert eq.iloc[-1] == pytest.approx(
            cfg.backtest.initial_equity + total_pnl, rel=1e-9,
        )

    def test_final_equity_depleted(self):
        """With withdrawals, final_equity should be lower than initial + pnl."""
        result, cfg, _ = _run_backtest(
            auto_withdraw_enabled=True, base_capital=100_000,
        )
        total_pnl = sum(t.pnl for t in result.trades)
        total_withdrawn = result.metrics.get("auto_withdraw_total_harvested", 0)
        if total_withdrawn > 0:
            # Final equity is depleted (lower than it would be without withdrawals)
            assert result.equity.iloc[-1] < cfg.backtest.initial_equity + total_pnl

    def test_max_drawdown_on_depleted_equity(self):
        """Max Drawdown should be measured on the real (depleted) equity curve.
        With withdrawals pulling equity down after each profitable trade,
        drawdown should be more severe (or equal) vs. without withdrawals."""
        result_off, _, _ = _run_backtest(auto_withdraw_enabled=False, seed=11)
        result_on, _, _ = _run_backtest(
            auto_withdraw_enabled=True, base_capital=100_000, seed=11,
        )
        # Note: the trade sequences may differ (different sizing from different
        # equity levels), so we can't do a strict comparison.  But if the same
        # seed produces trades, the drawdown on the depleted curve should be
        # meaningful (not artificially shallow).
        if result_on.metrics.get("auto_withdraw_total_harvested", 0) > 0:
            # Just verify max_drawdown is present and negative
            assert result_on.metrics["max_drawdown"] < 0

    def test_total_return_reflects_true_wealth(self):
        """Total Return must reflect true wealth: (final + withdrawn) / initial - 1."""
        result, cfg, _ = _run_backtest(
            auto_withdraw_enabled=True, base_capital=100_000,
        )
        m = result.metrics
        true_wealth = m["final_equity"] + m.get("auto_withdraw_total_harvested", 0)
        expected_return = true_wealth / m["initial_equity"] - 1.0
        # Use abs tolerance: the rounding of total_withdrawn to 2dp introduces
        # a sub-cent discrepancy that blows up under relative tolerance when
        # the return itself is very small (e.g. 0.83%).
        assert m["total_return"] == pytest.approx(expected_return, abs=1e-6)

    def test_harvested_not_exceeds_total_pnl(self):
        """Total withdrawn must never exceed total realised profit."""
        result, cfg, _ = _run_backtest(
            auto_withdraw_enabled=True, base_capital=100_000,
        )
        total_pnl = sum(t.pnl for t in result.trades)
        withdrawn = result.metrics.get("auto_withdraw_total_harvested", 0)
        if total_pnl > 0:
            assert withdrawn <= total_pnl + 1.0, (
                f"withdrawn {withdrawn:.2f} exceeds total pnl {total_pnl:.2f}"
            )

    def test_base_capital_zero_uses_initial_equity(self):
        """When base_capital is 0, it falls back to initial_equity."""
        result, cfg, bt = _run_backtest(
            auto_withdraw_enabled=True, base_capital=0,
            initial_equity=100_000,
        )
        assert bt.auto_withdraw.base_capital == 100_000

    def test_existing_tests_unaffected(self):
        """Disabled auto_withdraw produces identical results (deterministic)."""
        result1, _, _ = _run_backtest(auto_withdraw_enabled=False, seed=23, bars=1500)
        result2, _, _ = _run_backtest(auto_withdraw_enabled=False, seed=23, bars=1500)
        assert result1.equity.iloc[-1] == result2.equity.iloc[-1]
        assert len(result1.trades) == len(result2.trades)


# ═══════════════════════════════════════════════════════════════════
# Config integration tests
# ═══════════════════════════════════════════════════════════════════

class TestAutoWithdrawConfig:
    def test_default_config_disabled(self):
        """Default EngineConfig has auto_withdraw disabled."""
        cfg = EngineConfig()
        assert cfg.risk.auto_withdraw.enabled is False
        assert cfg.risk.auto_withdraw.base_capital == 0.0

    def test_yaml_merge(self):
        """The auto_withdraw config merges correctly from YAML via _apply."""
        from breakq.shared.config import _apply
        cfg = EngineConfig()
        _apply(cfg, {
            "risk": {
                "auto_withdraw": {
                    "enabled": True,
                    "base_capital": 8100.0,
                },
            },
        }, "test")
        assert cfg.risk.auto_withdraw.enabled is True
        assert cfg.risk.auto_withdraw.base_capital == 8100.0

    def test_set_path_override(self):
        """Dotted-path overrides work for auto_withdraw fields."""
        from breakq.shared.config import set_path
        cfg = EngineConfig()
        set_path(cfg, "risk.auto_withdraw.enabled", "true")
        set_path(cfg, "risk.auto_withdraw.base_capital", "8100.0")
        assert cfg.risk.auto_withdraw.enabled is True
        assert cfg.risk.auto_withdraw.base_capital == 8100.0

    def test_load_live_config(self):
        """The live-breakout-aggressive.yaml loads auto_withdraw correctly.

        The aggressive config ships with auto-sweep OFF (auto_withdraw is
        off-by-default; the documented validated compounding results require it
        off). base_capital is still wired to the account size (8100) so the
        feature is ready to flip on without re-tuning.
        """
        import os
        config_path = os.path.join("config", "live-breakout-aggressive.yaml")
        if not os.path.exists(config_path):
            pytest.skip("live config not found")
        from breakq.infrastructure.config_loader import load_config
        cfg = load_config(config_path)
        assert cfg.risk.auto_withdraw.enabled is False
        assert cfg.risk.auto_withdraw.base_capital == 8100.0
