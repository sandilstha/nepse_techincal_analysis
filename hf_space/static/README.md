---
title: NEPSE Floorsheet Explorer
emoji: 📈
colorFrom: blue
colorTo: green
sdk: static
pinned: false
datasets:
- sandil716/Nepse_Floorsheet
short_description: Browse every NEPSE trade since 2023 in the browser
---

# NEPSE Floorsheet Explorer

Browse the [sandil716/Nepse_Floorsheet](https://huggingface.co/datasets/sandil716/Nepse_Floorsheet)
dataset (every executed trade on the Nepal Stock Exchange since 2023) right in the browser.

- **Trades**: filter by date range, symbol, buyer, seller or broker; page through results; CSV download
- **Day summary**: per-symbol open / high / low / close / VWAP, volume and turnover
- **Brokers**: buy / sell / net per broker for a period, optionally for one symbol
- **Symbol history**: daily OHLC series for a symbol
- **SQL**: run your own DuckDB SQL against `trades` and `daily`

There is no server. The page runs [DuckDB-WASM](https://duckdb.org/docs/api/wasm/overview)
and reads only the parts of the Parquet files it needs, straight from the dataset, so it
always shows the latest data pushed there.
