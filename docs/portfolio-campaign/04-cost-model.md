# Cost Model + Screen Universes (Phase 0)

Generated 2026-07-06T00:07:04.250749+00:00 from the census artifacts. Charging rules are documented in the script header (`scripts/build_cost_model.py`).

## ags

- universe (5): COFFEE.c, SOYBEAN.c, WHEAT.c, CORN.c, COCOA.c
- median spread 21.283 bps → slippage 13.0 bps; commission 0.0 bps/side; swap -8.33%/yr symmetric; leverage cap 10.0x

## crypto

- universe (12): BTCUSD, BNBUSD, AAVUSD, LNKUSD, ETHUSD, SOLUSD, UNIUSD, ICPUSD, XLMUSD, DASHUSD, FETUSD, IMXUSD
- hybrid map: BTCUSD→BTCUSDT, BNBUSD→BNBUSDT, AAVUSD→AAVEUSDT, LNKUSD→LINKUSDT, ETHUSD→ETHUSDT, SOLUSD→SOLUSDT, UNIUSD→UNIUSDT, ICPUSD→ICPUSDT, XLMUSD→XLMUSDT, DASHUSD→DASHUSDT, FETUSD→FETUSDT, IMXUSD→IMXUSDT
- median spread 3.7590000000000003 bps → slippage 4.0 bps; commission 3.25 bps/side; swap -30.0%/yr symmetric; leverage cap 2.0x

## energy

- universe (2): UKOIL.cash, USOIL.cash
- median spread 9.103 bps → slippage 7.0 bps; commission 0.0 bps/side; swap -8.29%/yr symmetric; leverage cap 10.0x

## forex

- universe (12): USDHKD, USDJPY, GBPUSD, EURUSD, NZDUSD, AUDUSD, USDCAD, AUDJPY, USDCHF, AUDNZD, AUDCAD, AUDCHF
- median spread 6.1505 bps → slippage 5.0 bps; commission 0.15 bps/side; swap -1.91%/yr symmetric; leverage cap 10.0x

## indices

- universe (4): US30.cash, US100.cash, US500.cash, US2000.cash
- median spread 0.611 bps → slippage 2.0 bps; commission 0.0 bps/side; swap -3.81%/yr symmetric; leverage cap 10.0x

## metals

- universe (3): XAUUSD, XCUUSD, XAGUSD
- median spread 8.757 bps → slippage 6.0 bps; commission 0.25 bps/side; swap -5.51%/yr symmetric; leverage cap 10.0x

> **FROZEN 2026-07-06.** Universes/costs were built from the census state after the crypto history shard (spec-pass spreads resample on every census run, so this JSON — not the census file — is the binding artifact). venue_history_bars covers crypto/fx/metals; agriculture/indices/energy depth lives in 01-venue-census.json. Do not rebuild mid-screen.
