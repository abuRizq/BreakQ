"""Auto-Sweep / Harvesting: physically withdraw profits above base capital.

When enabled, after every trade close the engine checks whether the portfolio's
equity exceeds ``base_capital``.  If it does, the excess cash is **physically
deducted** from the portfolio via ``Portfolio.withdraw()``, exactly as if the
trader moved profits to a bank account.

This means:
- The equity curve reflects the *real, depleted* account balance.
- Max Drawdown is measured on the actual balance the trader holds.
- Position sizing naturally caps itself (less cash → smaller positions).
- Total Return / CAGR are adjusted to reflect true wealth generated
  (``final_equity + total_withdrawn``).

The accounting identity becomes::

    final_equity = initial_equity + Σ trade_pnl - total_withdrawn

Usage (called by the engine after each trade close)::

    excess = auto_withdraw.compute_excess(portfolio.equity(prices))
    if excess > 0:
        portfolio.withdraw(excess, ts=bar.ts)
"""
from __future__ import annotations


class AutoWithdraw:
    """Computes how much cash to withdraw after a trade close.

    This is a thin config-carrying helper.  The actual cash deduction is
    performed by ``Portfolio.withdraw()`` — this class never touches
    portfolio state directly.
    """

    __slots__ = ("enabled", "base_capital")

    def __init__(self, enabled: bool = False, base_capital: float = 0.0):
        self.enabled = bool(enabled)
        self.base_capital = float(base_capital)

    def compute_excess(self, current_equity: float) -> float:
        """Return the amount that should be withdrawn (excess above base).

        Returns 0.0 if disabled, base_capital is zero, or equity is at or
        below base_capital.
        """
        if not self.enabled or self.base_capital <= 0:
            return 0.0
        excess = current_equity - self.base_capital
        return max(excess, 0.0)

    def maybe_withdraw(self, portfolio, current_equity: float, ts=None) -> float:
        """Sweep any equity above ``base_capital`` out of *portfolio*.

        Computes the excess and physically deducts it via
        ``portfolio.withdraw()`` (which itself caps at available cash and
        no-ops on a non-positive amount).  Returns the amount actually
        withdrawn — 0.0 when disabled or nothing is above the base.
        """
        return portfolio.withdraw(self.compute_excess(current_equity), ts=ts)
