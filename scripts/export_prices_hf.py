"""Export daily stock prices (raw + corporate-action adjusted) to the HF dataset.

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\export_prices_hf.py              # export + upload
    venv\\Scripts\\python scripts\\export_prices_hf.py --no-upload  # export only

Writes to --out (default: hf_data/hf_price/ in the project):
    data/prices.parquet     nepse_daily_stock_prices: one row per symbol per day
    adjusted/adjusted.parquet  nepse_todayprice_adj: split/bonus-adjusted OHLC
    README.md
Small tables (~300k rows), rebuilt in full each run; the Hub skips unchanged bytes.
Upload needs `hf auth login` or HF_TOKEN.
"""
import argparse
import os
import sys
import time
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
import django  # noqa: E402

django.setup()
from django.db import connection  # noqa: E402

REPO_ID = "sandil716/Price"

PRICES_SQL = """
SELECT business_date, symbol, security_name, security_id, open_price, high_price, low_price,
       close_price, previous_close, average_traded_price, total_traded_quantity,
       total_traded_value, total_trades, market_capitalization, fifty_two_week_high,
       fifty_two_week_low
FROM nepse_daily_stock_prices ORDER BY symbol, business_date
"""
PRICES = [  # (output column, arrow type)
    ("date", pa.date32()), ("symbol", pa.string()), ("security_name", pa.string()),
    ("security_id", pa.string()), ("open", pa.float64()), ("high", pa.float64()),
    ("low", pa.float64()), ("close", pa.float64()), ("previous_close", pa.float64()),
    ("vwap", pa.float64()), ("volume", pa.int64()), ("turnover", pa.float64()),
    ("trades", pa.int64()), ("market_cap", pa.float64()), ("week52_high", pa.float64()),
    ("week52_low", pa.float64()),
]

ADJ_SQL = """
SELECT business_date, symbol, open_price, high_price, low_price, close_price,
       open_price_adj, high_price_adj, low_price_adj, close_price_adj,
       adjustment_factor, average_traded_price_adj
FROM nepse_todayprice_adj ORDER BY symbol, business_date
"""
ADJ = [
    ("date", pa.date32()), ("symbol", pa.string()), ("open", pa.float64()),
    ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
    ("open_adj", pa.float64()), ("high_adj", pa.float64()), ("low_adj", pa.float64()),
    ("close_adj", pa.float64()), ("adjustment_factor", pa.float64()), ("vwap_adj", pa.float64()),
]

CARD = """---
license: other
pretty_name: NEPSE Daily Stock Prices
task_categories:
- time-series-forecasting
tags:
- finance
- nepse
- nepal
- stock-market
configs:
- config_name: default
  data_files: "data/prices.parquet"
- config_name: adjusted
  data_files: "adjusted/adjusted.parquet"
---

# NEPSE Daily Stock Prices

End-of-day prices for every security traded on the Nepal Stock Exchange.

- **default**: {p_start} to {p_end}, {p_rows:,} rows, {p_syms} symbols (`data/prices.parquet`)
- **adjusted**: split/bonus-adjusted OHLC, {a_start} to {a_end}, {a_rows:,} rows
  (`adjusted/adjusted.parquet`). `close_adj = close x adjustment_factor`.

Sorted by symbol, then date. Companion datasets:
[floorsheet](https://huggingface.co/datasets/sandil716/Nepse_Floorsheet) (every trade) and
[indices](https://huggingface.co/datasets/sandil716/Index).

**default columns**: date, symbol, security_name, security_id, open, high, low, close,
previous_close, vwap (average traded price), volume (shares), turnover (NPR), trades,
market_cap, week52_high, week52_low.

```python
import pandas as pd
df = pd.read_parquet("hf://datasets/{repo}/data/prices.parquet")
nabil = df[df.symbol == "NABIL"]
```

REST API (no login), e.g. NABIL's latest row:

```
https://datasets-server.huggingface.co/filter?dataset={repo}&config=default&split=train&where="symbol"='NABIL' AND "date"='{p_end}'
```
"""


def fetch(sql, spec):
    with connection.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    cols = list(zip(*rows)) if rows else [[] for _ in spec]
    data = {}
    for (name, typ), col in zip(spec, cols):
        if typ == pa.float64():
            col = [None if v is None else float(v) for v in col]
        elif typ == pa.string():
            col = [None if v is None else str(v) for v in col]
        if name == "market_cap":  # feed sends 0 when it has no figure: that is unknown, not zero
            col = [None if not v else v for v in col]
        data[name] = col
    return pa.table(data, schema=pa.schema(spec))


def write(table, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    pq.write_table(table, tmp, compression="zstd", compression_level=9, row_group_size=100_000)
    for attempt in range(20):  # Windows AV/indexer may briefly lock the new file
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(1.5)


def span(t):
    d = t["date"]
    return min(d.to_pylist()), max(d.to_pylist())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "hf_data" / "hf_price"))
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)

    prices, adj = fetch(PRICES_SQL, PRICES), fetch(ADJ_SQL, ADJ)
    write(prices, out / "data" / "prices.parquet")
    write(adj, out / "adjusted" / "adjusted.parquet")
    (ps, pe), (as_, ae) = span(prices), span(adj)
    (out / "README.md").write_text(CARD.format(
        p_start=ps, p_end=pe, p_rows=prices.num_rows, p_syms=len(set(prices["symbol"].to_pylist())),
        a_start=as_, a_end=ae, a_rows=adj.num_rows, repo=REPO_ID), encoding="utf-8")
    print(f"prices: {prices.num_rows:,} rows {ps} .. {pe} | adjusted: {adj.num_rows:,} rows {as_} .. {ae}")

    if args.no_upload:
        return
    from huggingface_hub import HfApi
    api = HfApi()
    api.create_repo(REPO_ID, repo_type="dataset", exist_ok=True)
    print(f"uploading to datasets/{REPO_ID} as {api.whoami()['name']} ...")
    api.upload_folder(repo_id=REPO_ID, repo_type="dataset", folder_path=str(out),
                      allow_patterns=["README.md", "data/prices.parquet", "adjusted/adjusted.parquet"],
                      commit_message=f"Prices {ps} .. {pe} ({prices.num_rows:,} rows)")
    print("done: https://huggingface.co/datasets/" + REPO_ID)


if __name__ == "__main__":
    main()
