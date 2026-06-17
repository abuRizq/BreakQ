"""Interface layer: the CLI entry point and composition root.

Wires concrete infrastructure adapters (data providers, SQLite store, ledger
writer, alert sinks, fundamentals gate) into the application use-cases. May
import every layer; nothing imports it.
"""
