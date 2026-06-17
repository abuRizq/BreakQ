"""Fitness inputs — a decoupled, normalized view of one backtest.

The MOFP engines never touch the backtest engine's internal ``BacktestResult``
directly.  Instead everything they need is distilled into :class:`FitnessInputs`,
which can be built from *any* object exposing ``.metrics`` (a dict) and
``.trades`` (a list of :class:`~breakq.models.Trade`), optionally ``.equity``
(a ``pd.Series``) and ``.n_bars`` — so it works equally for a ``BacktestResult``
and for the QSIM ``EvalResult``.  This keeps MOFP a pure *evaluator* with no
coupling to how the run was produced.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from breakq.shared.timeframes import bars_per_year as _bars_per_year


def longest_drawdown_bars(equity) -> int:
    """Longest underwater stretch: the most bars equity spent below a prior peak.

    This is the *time-to-recovery* dimension of risk (a strategy can have a
    shallow but interminable drawdown, which is operationally just as ruinous as
    a deep one).  Counted as the longest run of consecutive bars that fail to
    make a new equity high.
    """
    if equity is None:
        return 0
    try:
        vals = [float(v) for v in list(equity)]
    except TypeError:
        return 0
    if len(vals) < 2:
        return 0
    peak = vals[0]
    longest = 0
    current = 0
    for v in vals:
        if v >= peak:
            peak = v
            current = 0
        else:
            current += 1
            if current > longest:
                longest = current
    return int(longest)


def profit_concentration(trades) -> tuple[float, float, str | None, int]:
    """Concentration of *positive* PnL across assets.

    Returns ``(herfindahl, top_share, top_symbol, n_contributing_assets)``:

    * ``herfindahl``  — sum of squared positive-PnL shares; 1/N (perfectly
      diversified) to 1.0 (a single asset carries every winning dollar).
    * ``top_share``   — the single largest asset's fraction of positive PnL.

    A book whose alpha lives in one asset is fragile: that asset's edge may be a
    historical accident.  With no positive PnL at all the result is degenerate
    and reported as maximally concentrated (1.0 / 1.0).
    """
    pos: dict[str, float] = {}
    for t in trades:
        if t.pnl > 0:
            pos[t.symbol] = pos.get(t.symbol, 0.0) + float(t.pnl)
    total = sum(pos.values())
    if total <= 0 or not pos:
        return 1.0, 1.0, None, 0
    shares = {s: v / total for s, v in pos.items()}
    herfindahl = float(sum(x * x for x in shares.values()))
    top_symbol = max(shares, key=shares.get)
    return herfindahl, float(shares[top_symbol]), top_symbol, len(pos)


@dataclass
class FitnessInputs:
    """The minimal multi-dimensional view MOFP needs to judge a strategy.

    All fields are plain floats/ints so the report is trivially serializable.
    Drawdown is stored as a negative fraction (matching the engine convention).
    """

    label: str = ""
    # Growth
    cagr: float = 0.0
    profit_factor: float = 0.0
    # Capital protection
    max_drawdown: float = 0.0            # negative fraction, e.g. -0.077
    max_dd_duration_bars: int = 0
    max_dd_duration_frac: float = 0.0    # duration / total bars
    # Operational health
    win_rate: float = 0.0
    avg_r: float = 0.0
    trades: int = 0
    trades_per_year: float = 0.0
    # Structural
    profit_concentration: float = 0.0    # Herfindahl of positive PnL by asset
    top_asset_share: float = 0.0
    top_asset: str | None = None
    n_assets: int = 0
    # carry-throughs for reporting / context
    total_return: float = 0.0
    sharpe: float = 0.0
    sortino: float = 0.0
    n_bars: int = 0
    bars_per_year: float = 0.0
    extras: dict = field(default_factory=dict)

    @classmethod
    def from_result(cls, result, *, timeframe: str | None = None,
                    bars_per_year: float | None = None, calendar: str = "crypto",
                    label: str = "") -> "FitnessInputs":
        metrics = dict(getattr(result, "metrics", {}) or {})
        trades = list(getattr(result, "trades", []) or [])
        equity = getattr(result, "equity", None)

        n_bars = int(getattr(result, "n_bars", 0) or metrics.get("bars", 0) or
                     (len(equity) if equity is not None else 0))

        if bars_per_year is None:
            bars_per_year = _bars_per_year(timeframe, calendar) if timeframe else 0.0
        years = (n_bars / bars_per_year) if bars_per_year > 0 and n_bars > 0 else 0.0
        trades_per_year = (len(trades) / years) if years > 0 else 0.0

        dd_dur = longest_drawdown_bars(equity)
        dd_frac = (dd_dur / n_bars) if n_bars > 0 else 0.0

        herf, top_share, top_sym, n_assets = profit_concentration(trades)
        # If the trade list spans more symbols than just the profitable ones,
        # count the true breadth so the concentration gate is fair.
        all_syms = {t.symbol for t in trades}
        n_assets = max(n_assets, len(all_syms))

        pf = metrics.get("profit_factor", 0.0)
        # an infinite PF (no losers) is "perfect" growth-wise; clamp for math.
        if pf == float("inf"):
            pf = 999.0

        return cls(
            label=label or getattr(result, "label", "") or "",
            cagr=float(metrics.get("cagr", 0.0) or 0.0),
            profit_factor=float(pf or 0.0),
            max_drawdown=float(metrics.get("max_drawdown", 0.0) or 0.0),
            max_dd_duration_bars=dd_dur,
            max_dd_duration_frac=float(dd_frac),
            win_rate=float(metrics.get("win_rate", 0.0) or 0.0),
            avg_r=float(metrics.get("avg_r", 0.0) or 0.0),
            trades=len(trades),
            trades_per_year=float(trades_per_year),
            profit_concentration=float(herf),
            top_asset_share=float(top_share),
            top_asset=top_sym,
            n_assets=int(n_assets),
            total_return=float(metrics.get("total_return", 0.0) or 0.0),
            sharpe=float(metrics.get("sharpe", 0.0) or 0.0),
            sortino=float(metrics.get("sortino", 0.0) or 0.0),
            n_bars=n_bars,
            bars_per_year=float(bars_per_year or 0.0),
        )

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "cagr": round(self.cagr, 6),
            "profit_factor": round(self.profit_factor, 4),
            "max_drawdown": round(self.max_drawdown, 6),
            "max_dd_duration_bars": self.max_dd_duration_bars,
            "max_dd_duration_frac": round(self.max_dd_duration_frac, 4),
            "win_rate": round(self.win_rate, 4),
            "avg_r": round(self.avg_r, 4),
            "trades": self.trades,
            "trades_per_year": round(self.trades_per_year, 2),
            "profit_concentration": round(self.profit_concentration, 4),
            "top_asset_share": round(self.top_asset_share, 4),
            "top_asset": self.top_asset,
            "n_assets": self.n_assets,
            "total_return": round(self.total_return, 6),
            "sharpe": round(self.sharpe, 4),
            "sortino": round(self.sortino, 4),
            "n_bars": self.n_bars,
        }
