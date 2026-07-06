"""Contract tests for the portfolio-campaign strategy families (B-E).

Every family must honor the two hard contracts the engine enforces on all
REGISTRY strategies:

1. **Narration honesty** — ``explain()`` agrees with ``compute()`` on every
   bar, both directions, including the NaN-laden warm-up (NaN comparisons are
   False on both sides).
2. **Causality** — covered generically by
   ``test_signals.py::test_no_lookahead_for_all_strategies`` (these classes
   are in its strategy tuple).

Plus: masks actually fire under permissive parameters (so the contract tests
aren't vacuous), and unknown parameters fail loudly.
"""
import numpy as np
import pandas as pd
import pytest

from breakq.domain.signals import (
    CompressionExpansion, SessionORB, SnapBack, TimeSeriesMomentum, enrich,
)


def _walk(n: int = 500, seed: int = 3, freq: str = "4h") -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq=freq, tz="UTC")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, n)))
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.01, n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.01, n))
    volume = 1000.0 * np.exp(rng.normal(0.0, 0.5, n))
    return pd.DataFrame({"open": open_, "high": high, "low": low,
                         "close": close, "volume": volume}, index=idx)


def _assert_explain_matches_mask(strat, df):
    fdf = enrich(df.copy())
    long_mask, short_mask, sdf = strat.compute(fdf)
    for direction, mask in (("long", long_mask), ("short", short_mask)):
        for i in range(len(sdf)):
            checks = strat.explain(sdf, i, direction)
            assert checks, f"{strat.name} returned no checks at bar {i}"
            verdict = all(c.passed for c in checks)
            assert verdict == bool(mask.iloc[i]), (
                f"{strat.name} {direction} bar {i}: explain() says {verdict} "
                f"but the mask says {bool(mask.iloc[i])} — "
                f"{[(c.name, c.passed) for c in checks]}")


PERMISSIVE = {
    CompressionExpansion: {"min_squeeze_bars": 1, "arm_grace_bars": 5},
    TimeSeriesMomentum: {"velocity_min": 0.1, "adx_min": 0,
                         "use_trend_filter": False},
    SnapBack: {"bb_k": 1.5, "stretch_atr_min": 0.0,
               "rsi_hi": 50.0, "rsi_lo": 50.0, "adx_max": 99.0},
    SessionORB: {"session": "week", "vol_z_min": -5.0},
}


@pytest.mark.parametrize("cls", list(PERMISSIVE))
def test_explain_matches_mask_everywhere_defaults(cls):
    for seed in (3, 7):
        _assert_explain_matches_mask(cls({}), _walk(seed=seed))


@pytest.mark.parametrize("cls,params", list(PERMISSIVE.items()))
def test_explain_matches_mask_everywhere_permissive(cls, params):
    for seed in (3, 7):
        _assert_explain_matches_mask(cls(dict(params)), _walk(seed=seed))


def test_session_orb_day_mode_contract_and_fires():
    strat = SessionORB({"session": "day", "vol_z_min": -5.0})
    df = _walk(n=600, seed=5, freq="1h")
    _assert_explain_matches_mask(strat, df)
    fdf = enrich(df.copy())
    l, s, _ = strat.compute(fdf)
    assert int(l.sum()) + int(s.sum()) > 0


@pytest.mark.parametrize("cls,params", list(PERMISSIVE.items()))
def test_permissive_params_actually_fire(cls, params):
    fires = 0
    for seed in (3, 5, 7, 11):
        fdf = enrich(_walk(seed=seed))
        l, s, _ = cls(dict(params)).compute(fdf)
        fires += int(l.sum()) + int(s.sum())
    assert fires > 0, f"{cls.name} never fires even with permissive params"


def test_session_orb_range_is_first_bars_extreme():
    """The stored range levels must equal the max/min of the session's first
    range_bars bars — and be NaN while the range is forming."""
    strat = SessionORB({"session": "day", "range_bars": 2, "vol_z_min": -5.0})
    df = _walk(n=96, seed=9, freq="1h")   # 4 full UTC days
    fdf = enrich(df.copy())
    _, _, sdf = strat.compute(fdf)
    day = sdf.index.normalize()
    for d in pd.unique(day):
        rows = sdf[day == d]
        if len(rows) < 3:
            continue
        expect_hi = rows["high"].iloc[:2].max()
        expect_lo = rows["low"].iloc[:2].min()
        assert np.isnan(rows["so_hi"].iloc[0]) and np.isnan(rows["so_hi"].iloc[1])
        assert rows["so_hi"].iloc[2:].eq(expect_hi).all()
        assert rows["so_lo"].iloc[2:].eq(expect_lo).all()


@pytest.mark.parametrize("cls", list(PERMISSIVE))
def test_unknown_param_rejected(cls):
    with pytest.raises(ValueError):
        cls({"definitely_not_a_param": 1})


def test_session_orb_bad_session_rejected():
    with pytest.raises(ValueError):
        SessionORB({"session": "hour"})


@pytest.mark.parametrize("cls,base_params,gate_params", [
    (CompressionExpansion, {"min_squeeze_bars": 1, "arm_grace_bars": 5},
     {"vol_z_min": 0.5, "max_ratio": 0.95, "use_trend_filter": True}),
    (SnapBack, {"bb_k": 1.5, "stretch_atr_min": 0.0,
                "rsi_hi": 50.0, "rsi_lo": 50.0, "adx_max": 99.0},
     {"natr_rank_max": 0.6}),
])
def test_round1_gates_subset_and_contract(cls, base_params, gate_params):
    """Every Round-1 opt-in gate may only REMOVE signals from the registered
    mask, and explain() must track the gated mask exactly."""
    base = cls(dict(base_params))
    gated = cls({**base_params, **gate_params})
    df = _walk(n=700, seed=11)
    bl, bs, _ = base.compute(enrich(df.copy()))
    gl, gs, _ = gated.compute(enrich(df.copy()))
    assert not (gl & ~bl).any() and not (gs & ~bs).any(), "gates added signals"
    assert int(gl.sum() + gs.sum()) < int(bl.sum() + bs.sum()), "gates never bind"
    _assert_explain_matches_mask(gated, df)


def test_snapback_reject_trigger_contract_and_fires():
    """Round-2 'reject' trigger: explain() tracks the mask exactly, the mask
    fires under permissive params, and it is disjoint from the pierce mask
    (a rejection bar is by definition back inside the band)."""
    params = {"bb_k": 1.5, "stretch_atr_min": 0.0,
              "rsi_hi": 50.0, "rsi_lo": 50.0, "adx_max": 99.0}
    rej = SnapBack({**params, "trigger": "reject"})
    fires = 0
    for seed in (3, 5, 7, 11):
        df = _walk(seed=seed)
        _assert_explain_matches_mask(rej, df)
        fdf = enrich(df.copy())
        rl, rs_, _ = rej.compute(fdf)
        fires += int(rl.sum()) + int(rs_.sum())
        fdf2 = enrich(df.copy())
        pl, ps, sdf = SnapBack(dict(params)).compute(fdf2)
        # a bar cannot be both a fresh pierce and a confirmed rejection
        assert not (rl & pl.reindex(rl.index, fill_value=False)).any()
        assert not (rs_ & ps.reindex(rs_.index, fill_value=False)).any()
    assert fires > 0, "reject trigger never fires even with permissive params"


def test_snapback_bad_trigger_rejected():
    with pytest.raises(ValueError):
        SnapBack({"trigger": "bounce"})


def test_tsmom_round1_er_gate_subset_and_contract():
    """The opt-in er_min gate may only REMOVE signals, and explain() must
    track it exactly (incl. NaN warm-up)."""
    base = TimeSeriesMomentum({"velocity_min": 0.1, "adx_min": 0,
                               "use_trend_filter": False})
    gated = TimeSeriesMomentum({"velocity_min": 0.1, "adx_min": 0,
                                "use_trend_filter": False, "er_min": 0.3})
    df = _walk(n=700, seed=11)
    bl, bs, _ = base.compute(enrich(df.copy()))
    gl, gs, _ = gated.compute(enrich(df.copy()))
    assert not (gl & ~bl).any() and not (gs & ~bs).any(), "gate added signals"
    assert int(gl.sum() + gs.sum()) < int(bl.sum() + bs.sum()), "gate never binds"
    _assert_explain_matches_mask(gated, df)


def test_session_orb_round1_gates_subset_and_contract():
    """The Round-1 opt-in gates (width bounds + trend filter) may only REMOVE
    signals from the ungated mask, and explain() must track them exactly."""
    base = SessionORB({"session": "week", "vol_z_min": -5.0})
    gated = SessionORB({"session": "week", "vol_z_min": -5.0,
                        "min_range_atr": 0.5, "max_range_atr": 4.0,
                        "use_trend_filter": True})
    df = _walk(n=700, seed=11)
    bl, bs, _ = base.compute(enrich(df.copy()))
    gl, gs, _ = gated.compute(enrich(df.copy()))
    assert not (gl & ~bl).any() and not (gs & ~bs).any(), "gates added signals"
    assert int(gl.sum() + gs.sum()) < int(bl.sum() + bs.sum()), "gates never bind"
    _assert_explain_matches_mask(gated, df)


def test_session_orb_defaults_unchanged_by_round1_gates():
    """Default params leave the mask byte-for-byte identical to the
    pre-Round-1 registered mechanism (gates off)."""
    df = _walk(n=600, seed=13)
    fdf = enrich(df.copy())
    strat = SessionORB({"vol_z_min": -5.0})
    l, s, sdf = strat.compute(fdf)
    # reconstruct the registered ungated mask from the stored levels
    c = sdf["close"]
    vol_ok = sdf["vol_z"] >= -5.0
    exp_l = strat._fresh(c > sdf["so_hi"]) & vol_ok
    exp_s = strat._fresh(c < sdf["so_lo"]) & vol_ok
    assert l.equals(exp_l) and s.equals(exp_s)
