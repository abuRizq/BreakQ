#!/usr/bin/env python
"""Signal-feed census — Phase 0 of the zero-inheritance portfolio campaign.

Measures every candidate SIGNAL feed fresh (no inherited conclusions):
per (feed, symbol, timeframe) — history depth (bars, first/last timestamp),
volume fidelity (share of zero-volume bars, volume coefficient of variation,
share of bars where a rolling 20-bar volume z-score is even computable), and
gap structure (missing-bar fraction against the ideal 24/7 grid for 24/7
calendars; spacing percentiles for session-calendar feeds).

Feeds measured:
  * binance_futures — USD-M perpetual klines (candidate signal feed for crypto)
  * yahoo           — 1h/1d only by provider design (candidate for indices/metals)
  * mt5             — the FTMO venue's own feed (candidate for every class);
                      symbols come from the venue census shortlists
                      (docs/portfolio-campaign/01-venue-census.json)

    python scripts/feed_census.py
    python scripts/feed_census.py --feeds binance_futures,yahoo   # skip mt5

Outputs (overwritten each run):
    docs/portfolio-campaign/03-feed-census.json
    docs/portfolio-campaign/03-feed-census.md
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd                                                     # noqa: E402

from breakq.infrastructure.data import (                               # noqa: E402
    BinanceFuturesProvider, YahooProvider,
)
from breakq.shared.timeframes import tf_seconds                        # noqa: E402

BINANCE_SYMBOLS = [
    # USDT-perp mappings for every crypto CFD the FTMO venue census found
    # (01-venue-census.json); unlisted/delisted pairs simply record an error
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "ADAUSDT",
    "DOGEUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT", "NEARUSDT", "LTCUSDT",
    "FETUSDT", "UNIUSDT", "BCHUSDT", "ETCUSDT", "DASHUSDT", "AAVEUSDT",
    "XLMUSDT", "ICPUSDT", "XMRUSDT", "MANAUSDT", "IMXUSDT", "GRTUSDT",
    "VETUSDT", "ALGOUSDT", "SANDUSDT", "GALAUSDT", "NEOUSDT", "XTZUSDT",
]
YAHOO_SYMBOLS = [
    "GC=F", "SI=F",                      # metals
    "CL=F", "NG=F",                      # energy
    "^NDX", "^GSPC", "^DJI", "^GDAXI",   # indices
    "EURUSD=X", "GBPUSD=X", "USDJPY=X",  # FX
]
TIMEFRAMES = {"binance_futures": ["1h", "2h", "4h", "1d"],
              "yahoo": ["1h", "1d"],
              "mt5": ["1h", "2h", "4h", "1d"]}
FETCH_LIMIT = 100_000   # "everything you have" — providers clamp to availability
MT5_PER_CLASS = 6       # venue-feed sample size per asset class


def measure(df: pd.DataFrame, timeframe: str, calendar_24_7: bool) -> dict:
    n = len(df)
    out: dict = {"bars": int(n)}
    if n == 0:
        return out
    out["first_bar_utc"] = df.index[0].isoformat()
    out["last_bar_utc"] = df.index[-1].isoformat()
    vol = df["volume"].astype(float)
    out["pct_zero_volume"] = round(float((vol <= 0).mean()) * 100.0, 2)
    mean_v = float(vol.mean())
    out["volume_cv"] = round(float(vol.std() / mean_v), 3) if mean_v > 0 else None
    # can a 20-bar rolling volume z-score even be computed? (std must be > 0)
    roll_std = vol.rolling(20).std()
    valid = roll_std.dropna()
    out["pct_volz_computable"] = (
        round(float((valid > 0).mean()) * 100.0, 2) if len(valid) else 0.0)
    # gap structure
    if n >= 2:
        deltas = df.index.to_series().diff().dropna().dt.total_seconds()
        step = float(tf_seconds(timeframe))
        if calendar_24_7:
            span = (df.index[-1] - df.index[0]).total_seconds()
            ideal = int(span / step) + 1
            out["missing_bar_pct"] = round(max(0.0, 1.0 - n / ideal) * 100.0, 2)
            out["max_gap_bars"] = int(deltas.max() / step)
        else:
            out["median_gap_steps"] = round(float(deltas.median() / step), 2)
            out["p99_gap_steps"] = round(float(deltas.quantile(0.99) / step), 2)
    return out


def census_feed(feed: str, provider, symbols, calendar_24_7: bool) -> list[dict]:
    rows = []
    for sym in symbols:
        for tf in TIMEFRAMES[feed]:
            try:
                df = provider.fetch_ohlcv(sym, tf, FETCH_LIMIT)
                m = measure(df, tf, calendar_24_7)
                m["error"] = None
            except Exception as exc:  # noqa: BLE001 — a census records failures
                m = {"bars": 0, "error": f"{type(exc).__name__}: {exc}"}
            m.update({"feed": feed, "symbol": sym, "timeframe": tf})
            rows.append(m)
            depth = m.get("bars", 0)
            since = (m.get("first_bar_utc") or "-")[:10]
            print(f"  {feed:16s} {sym:10s} {tf:3s} bars={depth:>7} since {since}"
                  + (f"  ERR {m['error']}" if m.get("error") else ""))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--feeds", default="binance_futures,yahoo,mt5")
    ap.add_argument("--out-dir", default="docs/portfolio-campaign")
    args = ap.parse_args()
    feeds = [f.strip() for f in args.feeds.split(",") if f.strip()]
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict] = []
    if "binance_futures" in feeds:
        print("[feed] binance_futures ...")
        rows += census_feed("binance_futures", BinanceFuturesProvider(),
                            BINANCE_SYMBOLS, calendar_24_7=True)
    if "yahoo" in feeds:
        print("[feed] yahoo ...")
        rows += census_feed("yahoo", YahooProvider(), YAHOO_SYMBOLS,
                            calendar_24_7=False)
    if "mt5" in feeds:
        venue_json = out_dir / "01-venue-census.json"
        if not venue_json.exists():
            print("[warn] mt5 feed skipped: run scripts/portfolio_census.py first "
                  f"({venue_json} missing)")
        else:
            shortlists = json.loads(venue_json.read_text(encoding="utf-8"))["shortlists"]
            mt5_symbols = [s for names in shortlists.values()
                           for s in names[:MT5_PER_CLASS]]
            print(f"[feed] mt5 venue feed over {len(mt5_symbols)} shortlisted symbols ...")
            from breakq.infrastructure.data.mt5 import MT5Provider
            prov = MT5Provider()
            # crypto CFDs trade ~24/7; other classes have sessions — measure both
            # ways is wrong per-symbol, so use spacing percentiles for all mt5
            # rows (calendar-agnostic) and let the crypto rows' percentiles show
            # the 24/7 structure directly.
            rows += census_feed("mt5", prov, mt5_symbols, calendar_24_7=False)

    payload = {"generated_utc": datetime.now(timezone.utc).isoformat(), "rows": rows}
    (out_dir / "03-feed-census.json").write_text(
        json.dumps(payload, indent=1), encoding="utf-8")

    md = ["# Signal-Feed Census (Phase 0)", "",
          f"Generated {payload['generated_utc']}. Full data: `03-feed-census.json`.", ""]
    for feed in feeds:
        frows = [r for r in rows if r["feed"] == feed]
        if not frows:
            continue
        md.append(f"## {feed}")
        md.append("")
        md.append("| symbol | tf | bars | since | zero-vol % | vol CV | vol-z ok % | "
                  "gaps | error |")
        md.append("|---|---|---|---|---|---|---|---|---|")
        for r in frows:
            gaps = (f"miss {r['missing_bar_pct']}% max {r['max_gap_bars']}"
                    if "missing_bar_pct" in r else
                    (f"med {r.get('median_gap_steps', '-')} p99 {r.get('p99_gap_steps', '-')}"
                     if "median_gap_steps" in r else "-"))
            md.append(f"| {r['symbol']} | {r['timeframe']} | {r.get('bars', 0)} "
                      f"| {(r.get('first_bar_utc') or '-')[:10]} "
                      f"| {r.get('pct_zero_volume', '-')} | {r.get('volume_cv', '-')} "
                      f"| {r.get('pct_volz_computable', '-')} | {gaps} "
                      f"| {r.get('error') or '-'} |")
        md.append("")
    (out_dir / "03-feed-census.md").write_text("\n".join(md), encoding="utf-8")
    print(f"[ok] wrote {out_dir / '03-feed-census.json'} and {out_dir / '03-feed-census.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
