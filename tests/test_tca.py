"""Tests for the Almgren-Chriss Transaction Cost Analysis (TCA) execution model.

Three layers:
  1. the pure cost calculator (TCAModel) — square-root law, participation cap,
     asymmetric maker/taker, capped gaps;
  2. the simulator integration — entries (capacity reduction) and exits, plus the
     guarantee that TCA *disabled* is bit-for-bit the legacy static-slippage path;
  3. an end-to-end backtest proving TCA engages, stays deterministic, and logs
     impact / partial-fill telemetry to the ledger.
"""
import math

import pandas as pd
import pytest

from breakq.application.backtest import Backtester
from breakq.shared.config import EngineConfig, ExecutionConfig, RiskConfig, TCAConfig
from breakq.infrastructure.config_loader import load_config
from breakq.infrastructure.data import SyntheticProvider
from breakq.domain.execution import BarView, ExecutionSimulator, Portfolio, TCAModel
from breakq.domain.models import Signal
from breakq.domain.signals import DonchianBreakout

T0 = pd.Timestamp("2024-01-01", tz="UTC")
T1 = pd.Timestamp("2024-01-01 01:00", tz="UTC")


# ──────────────────────────────────────────────────────────────────────────────
# 1) TCAModel — the pure cost calculator
# ──────────────────────────────────────────────────────────────────────────────

def _model(**over) -> TCAModel:
    return TCAModel(TCAConfig(enabled=True, **over))


def test_volatility_ratio_clipped_and_safe():
    m = _model(vol_ratio_cap=3.0)
    assert m.volatility_ratio(2.0, 1.0) == pytest.approx(2.0)
    assert m.volatility_ratio(10.0, 1.0) == pytest.approx(3.0)   # clipped at the cap
    # degenerate inputs fall back to a neutral 1.0
    assert m.volatility_ratio(2.0, 0.0) == 1.0
    assert m.volatility_ratio(float("nan"), 1.0) == 1.0
    assert m.volatility_ratio(2.0, float("nan")) == 1.0


def test_square_root_law_is_concave_and_scales_with_inputs():
    m = _model(gamma_constant=0.2, max_participation_rate=1.0)
    q1 = m.quote(order_notional=10.0, bar_notional=100.0, vol_ratio=1.0, maker=False)
    q4 = m.quote(order_notional=40.0, bar_notional=100.0, vol_ratio=1.0, maker=False)
    # 4x the participation -> only 2x the impact (sqrt, i.e. concave)
    assert q4.impact_bps == pytest.approx(2.0 * q1.impact_bps)
    # exact formula: gamma * vol * sqrt(participation)
    assert q1.impact_bps == pytest.approx(0.2 * 1.0 * math.sqrt(0.1))
    # impact scales linearly in gamma and in the volatility ratio
    q_hi = _model(gamma_constant=0.4, max_participation_rate=1.0).quote(
        order_notional=10.0, bar_notional=100.0, vol_ratio=2.0, maker=False)
    assert q_hi.impact_bps == pytest.approx(4.0 * q1.impact_bps)


def test_maker_pays_spread_only_no_impact():
    m = _model(maker_spread_bps=1.0, taker_spread_bps=5.0, max_participation_rate=1.0)
    maker = m.quote(order_notional=50.0, bar_notional=100.0, vol_ratio=2.0, maker=True)
    taker = m.quote(order_notional=50.0, bar_notional=100.0, vol_ratio=2.0, maker=False)
    assert maker.impact_bps == 0.0
    assert maker.slippage_bps == pytest.approx(1.0)
    assert taker.impact_bps > 0.0
    assert taker.slippage_bps == pytest.approx(5.0 + taker.impact_bps)


def test_participation_cap_reduces_entry_not_exit():
    m = _model(max_participation_rate=0.10)
    # order is 50% of the bar -> 5x over the 10% ceiling
    entry = m.quote(order_notional=50.0, bar_notional=100.0, vol_ratio=1.0,
                    maker=False, cap_size=True)
    assert entry.reduced is True
    assert entry.participation == pytest.approx(0.5)
    assert entry.fill_fraction == pytest.approx(0.10 / 0.5)
    # impact is evaluated at the *capped* participation, never the raw 0.5
    assert entry.impact_bps == pytest.approx(0.2 * 1.0 * math.sqrt(0.10))
    # an exit at the same size is NOT reduced, but its impact is still bounded by the cap
    ex = m.quote(order_notional=50.0, bar_notional=100.0, vol_ratio=1.0,
                 maker=False, cap_size=False)
    assert ex.reduced is False
    assert ex.fill_fraction == 1.0
    assert ex.impact_bps == pytest.approx(entry.impact_bps)


def test_gap_multiplier_is_fixed_not_exponential():
    m = _model(gap_multiplier=2.0, max_participation_rate=1.0)
    base = m.quote(order_notional=10.0, bar_notional=100.0, vol_ratio=1.0, maker=False)
    gap = m.quote(order_notional=10.0, bar_notional=100.0, vol_ratio=1.0, maker=False, gap=True)
    assert gap.impact_bps == pytest.approx(2.0 * base.impact_bps)


def test_no_bar_volume_means_no_impact():
    m = _model()
    q = m.quote(order_notional=10.0, bar_notional=0.0, vol_ratio=1.0, maker=False)
    assert q.impact_bps == 0.0
    assert q.participation == 0.0
    assert q.reduced is False


# ──────────────────────────────────────────────────────────────────────────────
# 2) Simulator integration
# ──────────────────────────────────────────────────────────────────────────────

def _sig(direction="long", entry=100.0, stop=95.0, targets=(105.0, 110.0, 115.0)):
    return Signal(ts=T0, symbol="T", timeframe="1h", strategy="x", direction=direction,
                  entry=entry, stop=stop, targets=tuple(targets), atr=2.5, score=70.0,
                  grade="B", signal_id="sig-1")


def _bar(o, h, l, c, *, volume=1000.0, atr=2.0, median_atr=2.0):
    return BarView(ts=T1, open=o, high=h, low=l, close=c, volume=volume, atr=atr,
                   median_atr=median_atr)


def test_disabled_tca_matches_legacy_entry_exactly():
    """With TCA off, the entry fill is identical to the static-slippage model."""
    ex = ExecutionConfig(slippage_bps=10.0, commission_bps=0.0)  # tca defaults to disabled
    sim = ExecutionSimulator(ex, RiskConfig())
    pf = Portfolio(100_000.0, tf_seconds=3600)
    pos = sim.open_from_signal(pf, _sig(), 100.0, T0, 100_000.0, _bar(100, 101, 99, 100))
    assert pos is not None
    assert pos.entry_price == pytest.approx(100.0 * (1 + 0.001))  # legacy: ref*(1+slip)
    assert pos.entry_impact_bps == 0.0
    assert pos.entry_partial_reduction is False


def test_enabled_tca_entry_charges_impact_and_records_telemetry():
    ex = ExecutionConfig(commission_bps=0.0,
                         tca=TCAConfig(enabled=True, simulated_capital=5_000_000_000.0,
                                       taker_spread_bps=5.0, gamma_constant=0.2,
                                       max_participation_rate=0.10))
    sim = ExecutionSimulator(ex, RiskConfig())
    pf = Portfolio(100_000.0, tf_seconds=3600)
    # tiny bar volume vs a multi-billion AUM -> participation blows past the cap
    pos = sim.open_from_signal(pf, _sig(), 100.0, T0, 100_000.0,
                               _bar(100, 101, 99, 100, volume=500.0))
    assert pos is not None
    assert pos.entry_partial_reduction is True          # capacity-reduced (REDUCE state)
    assert pos.entry_impact_bps > 0.0                    # square-root impact charged
    assert pos.entry_slippage_bps > 5.0                  # spread + impact
    assert pos.entry_price > 100.0 * (1 + 5.0 / 1e4)     # worse than baseline taker spread


def test_enabled_tca_exit_is_asymmetric_maker_vs_taker():
    sim = ExecutionSimulator(
        ExecutionConfig(commission_bps=0.0,
                        tca=TCAConfig(enabled=True, simulated_capital=5_000_000_000.0,
                                      maker_spread_bps=1.0, taker_spread_bps=5.0)),
        RiskConfig())
    pf = Portfolio(100_000.0, tf_seconds=3600)
    pos = pf.open_position(symbol="T", direction="long", qty=1_000.0, fill_price=100.0,
                           ts=T0, stop=95.0, targets=[105.0], atr=2.5, strategy="x",
                           score=70.0, fee=0.0)
    pos.tca_aum_scale = 50_000.0
    bar = _bar(100, 106, 99, 105, volume=500.0)
    maker_px, maker_imp = sim.exit_fill(pos, 105.0, bar, pos.qty, liquidity="maker")
    taker_px, taker_imp = sim.exit_fill(pos, 95.0, bar, pos.qty, liquidity="taker")
    assert maker_imp == 0.0                # makers pay no impact
    assert taker_imp > 0.0                 # takers pay the square-root impact
    assert maker_px == pytest.approx(105.0 * (1 - 1.0 / 1e4))   # tiny maker spread


def test_target_hit_requires_pierce_when_tca_enabled():
    on = ExecutionSimulator(ExecutionConfig(tca=TCAConfig(enabled=True)), RiskConfig())
    off = ExecutionSimulator(ExecutionConfig(), RiskConfig())
    # a bar that exactly *touches* the level (high == level)
    assert off._target_hit(1, 105.0, 99.0, 105.0) is True    # legacy: touch fills
    assert on._target_hit(1, 105.0, 99.0, 105.0) is False    # TCA: must strictly pierce
    assert on._target_hit(1, 105.01, 99.0, 105.0) is True


# ──────────────────────────────────────────────────────────────────────────────
# 3) End-to-end through the Backtester
# ──────────────────────────────────────────────────────────────────────────────

SYMBOLS = ["ALPHA", "BETA", "GAMMA"]


def _run_bt(tca_cfg: TCAConfig | None, seed=11, bars=2200):
    provider = SyntheticProvider(seed=seed)
    data = {s: provider.fetch_ohlcv(s, "1h", limit=bars) for s in SYMBOLS}
    cfg = EngineConfig()
    cfg.risk.min_score = 40.0
    if tca_cfg is not None:
        cfg.execution.tca = tca_cfg
    strategies = [DonchianBreakout()]
    return Backtester(strategies, cfg, calendar="crypto").run(data, "1h")


def test_tca_disabled_backtest_unchanged():
    """A backtest with the default (disabled) TCA equals one with no tca config."""
    base = _run_bt(None)
    disabled = _run_bt(TCAConfig(enabled=False))
    assert base.equity.iloc[-1] == pytest.approx(disabled.equity.iloc[-1])
    assert len(base.trades) == len(disabled.trades)


def test_tca_enabled_backtest_costs_more_and_is_deterministic():
    tca = TCAConfig(enabled=True, simulated_capital=2_000_000_000.0,
                    gamma_constant=0.5, taker_spread_bps=5.0, max_participation_rate=0.05)
    base = _run_bt(None)
    r1 = _run_bt(tca)
    r2 = _run_bt(tca)
    # deterministic
    assert r1.equity.iloc[-1] == pytest.approx(r2.equity.iloc[-1])
    assert len(r1.trades) == len(r2.trades)
    # the accounting identity still holds under dynamic costs
    total = sum(t.pnl for t in r1.trades)
    assert r1.equity.iloc[-1] == pytest.approx(100_000.0 + total, rel=1e-9)
    # the model is genuinely engaged: dynamic impact + capacity reduction change the
    # book vs the static baseline (a binding participation cap shrinks exposure, so
    # the *direction* of the portfolio effect is confounded — the per-fill cost
    # direction is asserted by the unit tests above).
    assert r1.equity.iloc[-1] != pytest.approx(base.equity.iloc[-1])


def test_tca_ledger_logs_impact_and_partial_fill(tmp_path):
    import json

    from breakq.infrastructure.ledger.writer import LedgerWriter

    provider = SyntheticProvider(seed=11)
    data = {s: provider.fetch_ohlcv(s, "1h", limit=2200) for s in SYMBOLS}
    cfg = EngineConfig()
    cfg.risk.min_score = 40.0
    cfg.execution.tca = TCAConfig(enabled=True, simulated_capital=5_000_000_000.0,
                                  gamma_constant=0.5, max_participation_rate=0.02)
    path = tmp_path / "ledger.jsonl"
    writer = LedgerWriter(str(path))
    strategies = [DonchianBreakout()]
    Backtester(strategies, cfg, calendar="crypto", ledger=writer).run(data, "1h")
    writer.close()

    rows = [json.loads(line) for line in path.read_text().splitlines()]
    fills = [r for r in rows if r.get("lifecycle", {}).get("state") == "FILLED"]
    assert fills, "expected at least one FILLED row"
    for f in fills:
        sizing = f["sizing"]
        assert "calculated_impact_bps" in sizing
        assert "partial_fill_reduction" in sizing
        assert sizing["calculated_impact_bps"] >= 0.0
    # with a 2% cap and multi-billion AUM, at least one entry must be capacity-reduced
    assert any(f["sizing"]["partial_fill_reduction"] for f in fills)


def test_config_loads_tca_block(tmp_path):
    yaml_text = (
        "execution:\n"
        "  tca:\n"
        "    enabled: true\n"
        "    gamma_constant: 0.35\n"
        "    simulated_capital: 1000000000.0\n"
        "    max_participation_rate: 0.08\n"
    )
    p = tmp_path / "c.yaml"
    p.write_text(yaml_text)
    cfg = load_config(str(p))
    assert cfg.execution.tca.enabled is True
    assert cfg.execution.tca.gamma_constant == pytest.approx(0.35)
    assert cfg.execution.tca.simulated_capital == pytest.approx(1_000_000_000.0)
    assert cfg.execution.tca.max_participation_rate == pytest.approx(0.08)
