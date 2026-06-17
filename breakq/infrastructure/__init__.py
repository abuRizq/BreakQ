"""Infrastructure layer: adapters implementing the domain ports.

Holds all IO/framework concerns (yaml config loading, data providers, the
SQLite store, ledger file writers, alert sinks, run-artifact writers, and the
fundamentals/news adapters). Depends on ``breakq.domain`` + ``breakq.shared``;
never imported by them.
"""
