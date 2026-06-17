import math

import pandas as pd

from breakq.application.backtest import compute_metrics, max_drawdown


def test_max_drawdown_known_curve():
    eq = pd.Series([100.0, 110.0, 105.0, 115.0, 92.0, 120.0])
    assert math.isclose(max_drawdown(eq), 92.0 / 115.0 - 1.0)


def test_metrics_empty_trades():
    eq = pd.Series([100.0, 101.0, 102.0])
    m = compute_metrics(eq, [], bars_per_year=8760)
    assert m["trades"] == 0
    assert m["win_rate"] == 0.0
    assert m["total_return"] > 0
    assert math.isfinite(m["sharpe"])
