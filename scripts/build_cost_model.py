#!/usr/bin/env python
"""Cost model + screen universes — Phase 0 of the portfolio campaign.

Folds the measured census artifacts (01-venue-census.json, 03-feed-census.json)
and the verified FTMO fee schedule (02-ftmo-rulebook.md sources) into the
per-class cost parameters and screen universes every Phase-2 cell charges.

Choices encoded here (registered before any screen run):
  * census venue groups -> economic screen classes (crypto/forex/indices/
    metals/energy/ags; equities excluded — no measurable liquidity sample);
  * screen universe = a class's tradeable symbols with a measured spread
    <= 60 bps, ranked tightest-first, capped at 12; crypto additionally
    requires a live binance USD-M mapping (measured in the feed census) so the
    venue and hybrid cells share one universe;
  * slippage_bps = round(median half-spread) + 2 bps impact allowance
    (legacy slippage at the screen; TCA enters at tuning/assembly);
  * commission_bps per side from FTMO's published schedule:
    crypto 3.25 (0.0325%/side), indices 0, forex 0.15 (~$3/lot round-turn),
    metals 0.25 (conservative — public sources conflict), energy/ags 0;
  * swap_annual_pct = -(median over the universe of mean(|swap_long|,
    |swap_short|)) — the engine charges ONE symmetric number, so directional
    carry (FX) is charged as a symmetric cost: conservative, documented.

    python scripts/build_cost_model.py

Outputs: docs/portfolio-campaign/04-cost-model.{json,md}
"""
from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

OUT_DIR = Path("docs/portfolio-campaign")

CLASS_MAP = {
    "Crypto I CFD": "crypto", "Crypto II CFD": "crypto",
    "Forex": "forex", "Exotics": "forex",
    "Metals CFD": "metals",
    "Agriculture": "ags",
    "Cash CFD": "indices", "Cash II CFD": "indices", "Cash III CFD": "indices",
    "Commodities": "energy",
    # Equities I/II excluded: zero tick/liquidity sample at census time
}
SYMBOL_CLASS_OVERRIDES = {
    "UKOIL.cash": "energy", "USOIL.cash": "energy",
    "DXY.cash": None,             # a dollar index CFD is not a tradeable class here
}
MAX_SPREAD_BPS = 60.0
MAX_UNIVERSE = 12

COMMISSION_BPS_PER_SIDE = {
    "crypto": 3.25, "indices": 0.0, "forex": 0.15,
    "metals": 0.25, "energy": 0.0, "ags": 0.0,
}
LEVERAGE = {"crypto": 2.0, "forex": 10.0, "indices": 10.0,
            "metals": 10.0, "energy": 10.0, "ags": 10.0}

# FTMO ticker abbreviations -> canonical base coin (for the binance mapping)
BASE_FIX = {"AVA": "AVAX", "LNK": "LINK", "NER": "NEAR", "MAN": "MANA",
            "VEC": "VET", "ALG": "ALGO", "SAN": "SAND", "GAL": "GALA",
            "AAV": "AAVE"}


def main() -> int:
    venue = json.loads((OUT_DIR / "01-venue-census.json").read_text(encoding="utf-8"))
    feed = json.loads((OUT_DIR / "03-feed-census.json").read_text(encoding="utf-8"))

    # binance availability: symbols with actual 4h bars in the feed census
    binance_ok = {r["symbol"] for r in feed["rows"]
                  if r["feed"] == "binance_futures" and r["timeframe"] == "4h"
                  and r.get("bars", 0) > 0}

    by_class: dict[str, list[dict]] = {}
    for r in venue["symbols"]:
        cls = SYMBOL_CLASS_OVERRIDES.get(
            r["symbol"], CLASS_MAP.get(r["asset_class"]))
        if cls is None:
            continue
        if r["trade_mode"] != "full" or r["spread_bps"] is None:
            continue
        if r["spread_bps"] > MAX_SPREAD_BPS:
            continue
        r = dict(r)
        r["screen_class"] = cls
        by_class.setdefault(cls, []).append(r)

    model: dict = {"generated_utc": datetime.now(timezone.utc).isoformat(),
                   "classes": {}}
    for cls, rows in sorted(by_class.items()):
        rows.sort(key=lambda r: r["spread_bps"])
        universe = rows[:MAX_UNIVERSE]
        symbol_map = {}
        if cls == "crypto":
            mapped = []
            for r in rows:
                base = r["symbol"][:-3]          # strip 'USD'
                base = BASE_FIX.get(base, base)
                b_sym = f"{base}USDT"
                if b_sym in binance_ok:
                    symbol_map[r["symbol"]] = b_sym
                    mapped.append(r)
                if len(mapped) >= MAX_UNIVERSE:
                    break
            universe = mapped
            symbol_map = {r["symbol"]: symbol_map[r["symbol"]] for r in universe}

        spreads = [r["spread_bps"] for r in universe]
        med_spread = statistics.median(spreads) if spreads else None
        swaps = [
            (abs(r["swap_long_annual_pct"]) + abs(r["swap_short_annual_pct"])) / 2.0
            for r in universe
            if r.get("swap_long_annual_pct") is not None
            and r.get("swap_short_annual_pct") is not None
        ]
        med_swap = statistics.median(swaps) if swaps else 0.0

        hist = {}
        for r in universe:
            h = r.get("history")
            if h:
                hist[r["symbol"]] = {tf: h.get(tf, {}).get("bars", 0)
                                     for tf in ("1h", "2h", "4h", "1d")}
                hist[r["symbol"]]["4h_since"] = (
                    h.get("4h", {}).get("first_bar_utc", "")[:10])

        model["classes"][cls] = {
            "universe": [r["symbol"] for r in universe],
            "symbol_map": symbol_map or None,
            "median_spread_bps": med_spread,
            "slippage_bps": (round(med_spread / 2.0) + 2.0
                             if med_spread is not None else None),
            "commission_bps": COMMISSION_BPS_PER_SIDE[cls],
            "swap_annual_pct": -round(med_swap, 2),
            "leverage": LEVERAGE[cls],
            "venue_history_bars": hist,
        }

    (OUT_DIR / "04-cost-model.json").write_text(
        json.dumps(model, indent=1), encoding="utf-8")

    md = ["# Cost Model + Screen Universes (Phase 0)", "",
          f"Generated {model['generated_utc']} from the census artifacts. "
          "Charging rules are documented in the script header "
          "(`scripts/build_cost_model.py`).", ""]
    for cls, m in model["classes"].items():
        md.append(f"## {cls}")
        md.append("")
        md.append(f"- universe ({len(m['universe'])}): {', '.join(m['universe'])}")
        if m["symbol_map"]:
            md.append(f"- hybrid map: "
                      + ", ".join(f"{k}→{v}" for k, v in m["symbol_map"].items()))
        md.append(f"- median spread {m['median_spread_bps']} bps → slippage "
                  f"{m['slippage_bps']} bps; commission {m['commission_bps']} "
                  f"bps/side; swap {m['swap_annual_pct']}%/yr symmetric; "
                  f"leverage cap {m['leverage']}x")
        md.append("")
    (OUT_DIR / "04-cost-model.md").write_text("\n".join(md), encoding="utf-8")
    print(f"[ok] wrote {OUT_DIR / '04-cost-model.json'} and {OUT_DIR / '04-cost-model.md'}")
    for cls, m in model["classes"].items():
        print(f"  {cls:8s} n={len(m['universe']):2d} slip={m['slippage_bps']} "
              f"comm={m['commission_bps']} swap={m['swap_annual_pct']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
