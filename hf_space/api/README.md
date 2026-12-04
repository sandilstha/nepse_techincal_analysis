---
title: NEPSE Floorsheet API
emoji: 📈
colorFrom: blue
colorTo: green
sdk: docker
app_port: 7860
pinned: false
datasets:
- sandil716/Nepse_Floorsheet
short_description: REST API over the NEPSE trade-level floorsheet
---

# NEPSE Floorsheet API

REST API over [sandil716/Nepse_Floorsheet](https://huggingface.co/datasets/sandil716/Nepse_Floorsheet):
every executed trade on the Nepal Stock Exchange since 2023. The data refreshes
automatically (checked every 30 minutes) when a new day lands in the dataset.

Interactive docs: `/docs`

| endpoint | what |
|---|---|
| `GET /health` | status, date range, row count |
| `GET /dates?start=&end=` | trading days with trades and turnover |
| `GET /symbols?date=` | symbols traded on a day |
| `GET /floorsheet?date=&start=&end=&symbol=&buyer=&seller=&broker=&sector=&limit=&offset=` | raw trades (default: latest day, max 10,000 per page) |
| `GET /trade/{id}` | one trade |
| `GET /summary?date=&sector=` | per-symbol OHLC / VWAP / volume / turnover for a day |
| `GET /symbol/{symbol}/daily?start=&end=` | daily OHLC series for a symbol |
| `GET /brokers?date=&start=&end=&symbol=` | broker buy / sell / net, ranked by net amount |
| `GET /broker/{id}?date=&start=&end=` | one broker's net position by symbol |

```python
import requests
base = "https://sandil716-nepse-floorsheet-api.hf.space"
requests.get(f"{base}/floorsheet", params={"symbol": "NABIL", "date": "2026-12-02"}).json()
```
