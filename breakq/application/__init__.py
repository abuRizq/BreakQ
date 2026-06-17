"""Application layer: use cases / orchestration.

The event-driven backtester, the live scanner & paper trader, the run-artifact
output tiers, and the QSIM / MOFP / WFO-CV validation protocols. Depends only on
``breakq.domain`` + ``breakq.shared``; concrete infrastructure adapters are
injected by the composition root (``breakq.interface.cli``).
"""
