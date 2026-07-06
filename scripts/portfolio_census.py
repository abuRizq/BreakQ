#!/usr/bin/env python
"""FTMO venue census — Phase 0 of the zero-inheritance portfolio campaign.

Enumerates EVERY instrument the logged-in FTMO MT5 terminal offers and records,
per symbol: asset class (terminal path group), tradeability, contract size,
tick size/value, volume limits, live spread sample (with tick freshness),
swap mode + raw long/short swap and a best-effort annualized-% conversion,
and — for a per-class most-liquid shortlist — bar-history depth per timeframe
(1h/2h/4h/1d, with first/last bar timestamps).

Dependency-light on purpose (MetaTrader5 + stdlib only, no breakq imports):
this is a measurement instrument; its output artifacts are the campaign's
only permitted source of venue facts.

    python scripts/portfolio_census.py                # full census
    python scripts/portfolio_census.py --skip-history # specs/spreads only

Outputs (overwritten each run):
    docs/portfolio-campaign/01-venue-census.json   (full, machine tier)
    docs/portfolio-campaign/01-venue-census.md     (summary, human tier)

Credentials: same env overrides as scripts/mt5_login_check.py
(BREAKQ_MT5_LOGIN / BREAKQ_MT5_PASSWORD / BREAKQ_MT5_SERVER).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

LOGIN = int(os.environ.get("BREAKQ_MT5_LOGIN", "1513840109"))
PASSWORD = os.environ.get("BREAKQ_MT5_PASSWORD", "2gKg@W1tN*@$")
SERVER = os.environ.get("BREAKQ_MT5_SERVER", "FTMO-Demo")

# timeframe name -> (mt5 constant attr, generous bar-count request ceiling)
TIMEFRAMES = {
    "1h": ("TIMEFRAME_H1", 150_000),
    "2h": ("TIMEFRAME_H2", 80_000),
    "4h": ("TIMEFRAME_H4", 40_000),
    "1d": ("TIMEFRAME_D1", 9_000),
}

SWAP_MODES = {
    0: "disabled", 1: "points", 2: "currency_symbol", 3: "currency_margin",
    4: "currency_deposit", 5: "interest_current", 6: "interest_open",
    7: "reopen_current", 8: "reopen_bid",
}

TRADE_MODES = {0: "disabled", 1: "long_only", 2: "short_only", 3: "close_only", 4: "full"}


def annualized_swap_pct(mode: int, swap_val: float, point: float,
                        contract_size: float, price: float):
    """Best-effort conversion of one night's swap to an annualized % of notional.

    points mode: value is points/lot/night. interest modes: value is already an
    annual %. currency modes: value is currency/lot/night (assumes profit
    currency == deposit currency, true for this USD account's USD-quoted CFDs).
    Returns None when the mode can't be converted honestly.
    """
    if price <= 0 or contract_size <= 0:
        return None
    if mode == 1:
        return swap_val * point / price * 365.0 * 100.0
    if mode in (5, 6):
        return swap_val
    if mode in (2, 3, 4):
        return swap_val / (contract_size * price) * 365.0 * 100.0
    return None


def fetch_history_depth(mt5, name: str, retries: int = 5):
    """Bar depth per timeframe, re-polling the terminal's lazy history sync."""
    out = {}
    for tf_name, (attr, want) in TIMEFRAMES.items():
        tf = getattr(mt5, attr)
        best = None
        for attempt in range(retries):
            rates = mt5.copy_rates_from_pos(name, tf, 0, want)
            n = 0 if rates is None else len(rates)
            if best is None or n > best[0]:
                best = (n, rates)
            # history often completes syncing between polls; stop when stable
            if attempt > 0 and best[0] == n and n > 0:
                break
            time.sleep(0.4 * (attempt + 1))
        n, rates = best
        entry = {"bars": int(n)}
        if n > 0:
            entry["first_bar_utc"] = datetime.fromtimestamp(
                int(rates[0]["time"]), tz=timezone.utc).isoformat()
            entry["last_bar_utc"] = datetime.fromtimestamp(
                int(rates[-1]["time"]), tz=timezone.utc).isoformat()
        out[tf_name] = entry
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--top-per-class", type=int, default=14,
                    help="liquidity shortlist size per asset class for the history pass")
    ap.add_argument("--skip-history", action="store_true")
    ap.add_argument("--classes", default="",
                    help="comma-separated asset classes to run the history pass "
                         "for (default all); other classes keep any history "
                         "already recorded in the existing census JSON")
    ap.add_argument("--out-dir", default="docs/portfolio-campaign")
    args = ap.parse_args()

    try:
        import MetaTrader5 as mt5
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] cannot import MetaTrader5: {exc}")
        return 2

    if not mt5.initialize():
        print(f"[FAIL] mt5.initialize(): {mt5.last_error()}")
        return 1
    try:
        if not mt5.login(LOGIN, password=PASSWORD, server=SERVER):
            print(f"[FAIL] mt5.login({LOGIN}, '{SERVER}'): {mt5.last_error()}")
            return 1
        acct = mt5.account_info()
        print(f"[ok] {acct.login}@{acct.server} {acct.currency} "
              f"balance={acct.balance:,.2f} leverage=1:{acct.leverage}")

        now = datetime.now(timezone.utc)
        symbols = mt5.symbols_get()
        print(f"[ok] terminal offers {len(symbols)} symbols; sampling specs + spreads ...")

        rows = []
        for s in symbols:
            name = s.name
            was_visible = bool(s.visible)
            if not was_visible:
                mt5.symbol_select(name, True)
            info = mt5.symbol_info(name)
            tick = mt5.symbol_info_tick(name)
            if info is None:
                continue
            bid = float(getattr(tick, "bid", 0.0) or 0.0)
            ask = float(getattr(tick, "ask", 0.0) or 0.0)
            mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 else 0.0
            spread_bps = ((ask - bid) / mid * 1e4) if mid > 0 else None
            tick_time = int(getattr(tick, "time", 0) or 0)
            tick_age_s = (now.timestamp() - tick_time) if tick_time else None
            swap_mode = int(info.swap_mode)
            row = {
                "symbol": name,
                "path": info.path,
                "asset_class": (info.path.split("\\")[0] if info.path else "?"),
                "description": info.description,
                "trade_mode": TRADE_MODES.get(int(info.trade_mode), str(info.trade_mode)),
                "currency_base": info.currency_base,
                "currency_profit": info.currency_profit,
                "currency_margin": info.currency_margin,
                "contract_size": float(info.trade_contract_size),
                "point": float(info.point),
                "digits": int(info.digits),
                "tick_size": float(info.trade_tick_size),
                "tick_value": float(info.trade_tick_value),
                "volume_min": float(info.volume_min),
                "volume_max": float(info.volume_max),
                "volume_step": float(info.volume_step),
                "margin_initial": float(info.margin_initial),
                "bid": bid, "ask": ask,
                "spread_bps": (round(spread_bps, 3) if spread_bps is not None else None),
                "tick_age_s": (round(tick_age_s, 1) if tick_age_s is not None else None),
                "swap_mode": SWAP_MODES.get(swap_mode, str(swap_mode)),
                "swap_long_raw": float(info.swap_long),
                "swap_short_raw": float(info.swap_short),
                "swap_rollover3days": int(getattr(info, "swap_rollover3days", -1)),
                "swap_long_annual_pct": annualized_swap_pct(
                    swap_mode, float(info.swap_long), float(info.point),
                    float(info.trade_contract_size), mid),
                "swap_short_annual_pct": annualized_swap_pct(
                    swap_mode, float(info.swap_short), float(info.point),
                    float(info.trade_contract_size), mid),
            }
            for k in ("swap_long_annual_pct", "swap_short_annual_pct"):
                if row[k] is not None:
                    row[k] = round(row[k], 2)
            rows.append(row)
            if not was_visible:
                mt5.symbol_select(name, False)

        # liquidity shortlist per class: tradeable, tightest live spread first
        by_class: dict[str, list[dict]] = {}
        for r in rows:
            by_class.setdefault(r["asset_class"], []).append(r)
        shortlists: dict[str, list[str]] = {}
        for cls, cls_rows in sorted(by_class.items()):
            liquid = [r for r in cls_rows
                      if r["trade_mode"] == "full" and r["spread_bps"] is not None]
            liquid.sort(key=lambda r: r["spread_bps"])
            shortlists[cls] = [r["symbol"] for r in liquid[: args.top_per_class]]

        # history recorded by earlier shards is carried forward (merge mode)
        prev_hist: dict[str, dict] = {}
        prev_json = Path(args.out_dir) / "01-venue-census.json"
        if prev_json.exists():
            for r in json.loads(prev_json.read_text(encoding="utf-8"))["symbols"]:
                if r.get("history"):
                    prev_hist[r["symbol"]] = r["history"]

        if not args.skip_history:
            wanted = ({c.strip() for c in args.classes.split(",") if c.strip()}
                      if args.classes else set(shortlists))
            todo = {c: names for c, names in shortlists.items() if c in wanted}
            n_short = sum(len(v) for v in todo.values())
            print(f"[ok] history pass over {n_short} shortlisted symbols "
                  f"({', '.join(f'{c}:{len(v)}' for c, v in todo.items())}) ...")
            hist_by_symbol = {}
            for cls, names in todo.items():
                for name in names:
                    mt5.symbol_select(name, True)
                    hist_by_symbol[name] = fetch_history_depth(mt5, name)
                    d4 = hist_by_symbol[name].get("4h", {})
                    print(f"    {name:12s} 4h bars={d4.get('bars', 0):>6}"
                          f"  since {d4.get('first_bar_utc', '-')[:10]}")
            for r in rows:
                if r["symbol"] in hist_by_symbol:
                    r["history"] = hist_by_symbol[r["symbol"]]
                elif r["symbol"] in prev_hist:
                    r["history"] = prev_hist[r["symbol"]]
        else:
            for r in rows:
                if r["symbol"] in prev_hist:
                    r["history"] = prev_hist[r["symbol"]]

        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        census = {
            "generated_utc": now.isoformat(),
            "account": {"login": acct.login, "server": acct.server,
                        "currency": acct.currency, "leverage": int(acct.leverage),
                        "balance": float(acct.balance)},
            "note_tick_freshness": ("tick_age_s is seconds since the venue's last tick "
                                    "at census time; large values mean the market was "
                                    "closed (weekend) and the spread sample is stale."),
            "shortlists": shortlists,
            "symbols": rows,
        }
        json_path = out_dir / "01-venue-census.json"
        json_path.write_text(json.dumps(census, indent=1), encoding="utf-8")

        md = [
            "# FTMO Venue Census (Phase 0)",
            "",
            f"Generated {now.isoformat()} against `{acct.login}@{acct.server}` "
            f"({acct.currency}, 1:{acct.leverage}). Full data: `01-venue-census.json`.",
            "",
            "Spread samples taken at census time — symbols with a large `tick age` were "
            "closed (weekend) and carry a stale last-known spread.",
            "",
        ]
        for cls, cls_rows in sorted(by_class.items()):
            tradeable = [r for r in cls_rows if r["trade_mode"] == "full"]
            md.append(f"## {cls} — {len(cls_rows)} symbols ({len(tradeable)} fully tradeable)")
            md.append("")
            md.append("| symbol | spread bps | tick age s | contract | swap mode | "
                      "swapL %yr | swapS %yr | 1h bars | 4h bars | 1d bars | 4h since |")
            md.append("|---|---|---|---|---|---|---|---|---|---|---|")
            for r in sorted(cls_rows, key=lambda r: (r["spread_bps"] is None,
                                                     r["spread_bps"] or 9e9)):
                if r["symbol"] not in shortlists.get(cls, []) and r["trade_mode"] != "full":
                    continue
                h = r.get("history", {})
                md.append(
                    f"| {r['symbol']} | {r['spread_bps'] if r['spread_bps'] is not None else '-'} "
                    f"| {r['tick_age_s'] if r['tick_age_s'] is not None else '-'} "
                    f"| {r['contract_size']:g} | {r['swap_mode']} "
                    f"| {r['swap_long_annual_pct'] if r['swap_long_annual_pct'] is not None else '-'} "
                    f"| {r['swap_short_annual_pct'] if r['swap_short_annual_pct'] is not None else '-'} "
                    f"| {h.get('1h', {}).get('bars', '-')} | {h.get('4h', {}).get('bars', '-')} "
                    f"| {h.get('1d', {}).get('bars', '-')} "
                    f"| {h.get('4h', {}).get('first_bar_utc', '-')[:10]} |")
            md.append("")
        md_path = out_dir / "01-venue-census.md"
        md_path.write_text("\n".join(md), encoding="utf-8")
        print(f"[ok] wrote {json_path} and {md_path}")
        return 0
    finally:
        try:
            mt5.shutdown()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    raise SystemExit(main())
