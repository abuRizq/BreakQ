#!/usr/bin/env python
"""Standalone MetaTrader 5 login + balance preflight for BreakQ (FTMO).

A dependency-light sanity check (only needs the `MetaTrader5` package — no breakq
imports) that proves the Python API can reach the running MT5 terminal, log in to
the FTMO account, and read the account balance. Run this FIRST, before the
package-integrated `scripts/ftmo_preflight.py` and before `breakq live`.

    pip install MetaTrader5            # Windows only

    python scripts/mt5_login_check.py

Prereqs: the MetaTrader 5 desktop terminal is open and "Algo Trading" is enabled
(Tools > Options > Expert Advisors > Allow algorithmic trading).

Credentials: these default to the FTMO **demo/trial** account below. For anything
real, override them from the environment instead of editing the file:
    $env:BREAKQ_MT5_LOGIN    = "1513840109"
    $env:BREAKQ_MT5_PASSWORD = "..."
    $env:BREAKQ_MT5_SERVER   = "FTMO-Demo"
Never commit a real (funded) password.
"""
from __future__ import annotations

import os
import sys

# ── FTMO demo/trial credentials (env vars override these) ──────────────────────
LOGIN = int(os.environ.get("BREAKQ_MT5_LOGIN", "1513840109"))
PASSWORD = os.environ.get("BREAKQ_MT5_PASSWORD", "2gKg@W1tN*@$")
SERVER = os.environ.get("BREAKQ_MT5_SERVER", "FTMO-Demo")

EXPECTED_BALANCE = 10_000.0   # FTMO 10k trial — informational sanity check only


def main() -> int:
    # Import is deferred so a missing package gives a clean, actionable message.
    try:
        import MetaTrader5 as mt5
    except Exception as exc:  # noqa: BLE001 - ImportError or a DLL load failure
        print("[FAIL] could not import the 'MetaTrader5' package.")
        print(f"       {exc}")
        print("       Fix: pip install MetaTrader5   (Windows only)")
        return 2

    try:
        # 1. Initialize the connection to the (already-running) MT5 terminal.
        if not mt5.initialize():
            print(f"[FAIL] mt5.initialize() failed: {mt5.last_error()}")
            print("       Is the MetaTrader 5 terminal open? Is Algo Trading enabled?")
            return 1
        term = mt5.terminal_info()
        print(f"[ok]   terminal connected"
              f"{f' (build {term.build})' if term else ''}.")
        if term is not None and not getattr(term, "trade_allowed", True):
            print("[warn] 'Algo Trading' is DISABLED in the terminal — enable it "
                  "before sending orders (read-only checks still work).")

        # 2. Explicitly log in to the FTMO account.
        if not mt5.login(LOGIN, password=PASSWORD, server=SERVER):
            print(f"[FAIL] mt5.login({LOGIN}, server='{SERVER}') failed: "
                  f"{mt5.last_error()}")
            print("       Check the login/password/server (these are FTMO-Demo "
                  "trial credentials; the server name must match the terminal).")
            return 1
        print(f"[ok]   logged in to account {LOGIN} on '{SERVER}'.")

        # 3. Fetch and print the account balance (+ a little context).
        info = mt5.account_info()
        if info is None:
            print(f"[FAIL] account_info() returned None: {mt5.last_error()}")
            return 1
        print("\n" + "=" * 48)
        print("  FTMO account snapshot")
        print("=" * 48)
        print(f"  Login    : {info.login}")
        print(f"  Name     : {getattr(info, 'name', '')}")
        print(f"  Server    : {info.server}")
        print(f"  Currency : {info.currency}")
        print(f"  Balance  : {info.balance:,.2f} {info.currency}")
        print(f"  Equity   : {info.equity:,.2f} {info.currency}")
        print(f"  Free margin: {info.margin_free:,.2f} {info.currency}")
        print(f"  Leverage : 1:{info.leverage}")
        print("=" * 48)

        if abs(info.balance - EXPECTED_BALANCE) < 1.0:
            print(f"[ok]   balance reads the expected "
                  f"~{EXPECTED_BALANCE:,.0f} {info.currency}. READY.")
        else:
            print(f"[warn] balance {info.balance:,.2f} differs from the expected "
                  f"~{EXPECTED_BALANCE:,.0f}; confirm this is the right account.")
        return 0

    except Exception as exc:  # noqa: BLE001 - never crash without a clear message
        print(f"[FAIL] unexpected error talking to MT5: {exc!r}")
        return 1
    finally:
        # 4. Always release the terminal connection.
        try:
            mt5.shutdown()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
