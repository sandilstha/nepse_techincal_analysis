"""Export daily stock prices (raw + corporate-action adjusted) to the HF dataset.

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\export_prices_hf.py              # export + upload
    venv\\Scripts\\python scripts\\export_prices_hf.py --no-upload  # export only

Writes to --out (default: hf_data/hf_price/ in the project):
    data/prices.parquet     nepse_daily_stock_prices: one row per symbol per day
    adjusted/adjusted.parquet  nepse_todayprice_adj: split/bonus-adjusted OHLC
    listed_shares/listed_shares.parquet  nepse_listed_shares: NEPSE listed share counts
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

# Our own adjusted table (build_adjusted_prices), current to the latest session.
# The upstream nepse_todayprice_adj froze on 2026-07-10. vwap_adj = the day's
# average traded price x the same factor.
ADJ_SQL = """
SELECT a.business_date, a.symbol, a.open_price, a.high_price, a.low_price, a.close_price,
       a.open_price_adj, a.high_price_adj, a.low_price_adj, a.close_price_adj,
       a.factor, p.average_traded_price * a.factor
FROM price_adjusted a
LEFT JOIN nepse_daily_stock_prices p ON p.symbol = a.symbol AND p.business_date = a.business_date
ORDER BY a.symbol, a.business_date
"""
ADJ = [
    ("date", pa.date32()), ("symbol", pa.string()), ("open", pa.float64()),
    ("high", pa.float64()), ("low", pa.float64()), ("close", pa.float64()),
    ("open_adj", pa.float64()), ("high_adj", pa.float64()), ("low_adj", pa.float64()),
    ("close_adj", pa.float64()), ("adjustment_factor", pa.float64()), ("vwap_adj", pa.float64()),
]

EVENTS_SQL = """
SELECT ex_date, symbol, factor, prior_close, adjusted_prior_close, reason, bonus_percent
FROM price_adjustment_event ORDER BY symbol, ex_date
"""
EVENTS = [
    ("ex_date", pa.date32()), ("symbol", pa.string()), ("factor", pa.float64()),
    ("prior_close", pa.float64()), ("adjusted_prior_close", pa.float64()),
    ("reason", pa.string()), ("bonus_percent", pa.float64()),
]

SHARES_SQL = """
SELECT symbol, security_id, security_name, sector, instrument, listed_shares,
       public_shares, promoter_shares, DATE(synced_at)
FROM nepse_listed_shares ORDER BY symbol
"""
SHARES = [
    ("symbol", pa.string()), ("security_id", pa.int64()), ("security_name", pa.string()),
    ("sector", pa.string()), ("instrument", pa.string()), ("listed_shares", pa.int64()),
    ("public_shares", pa.int64()), ("promoter_shares", pa.int64()), ("synced", pa.date32()),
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
- config_name: listed_shares
  data_files: "listed_shares/listed_shares.parquet"
- config_name: adjustment_events
  data_files: "adjustment_events/adjustment_events.parquet"
---

# NEPSE Daily Stock Prices

End-of-day prices for every security traded on the Nepal Stock Exchange.

- **default**: {p_start} to {p_end}, {p_rows:,} rows, {p_syms} symbols (`data/prices.parquet`)
- **adjusted**: bonus/rights-adjusted OHLC, {a_start} to {a_end}, {a_rows:,} rows
  (`adjusted/adjusted.parquet`). `close_adj = close x adjustment_factor`; the latest session
  is the anchor (factor 1). Computed from NEPSE's own data: on an ex-date NEPSE's
  `previous_close` is the adjusted prior close, so `previous_close / prior close` is the factor
  for every earlier day. Cash dividends are not adjusted (NEPSE does not adjust for them).
- **adjustment_events**: every ex-date found ({e_rows} events) with its factor and, where the
  dividend history explains it, the reason (e.g. "Bonus 10%"; otherwise "Rights / other").
- **listed_shares**: NEPSE's listed share count per stock ({s_rows} stocks, refreshed weekly;
  `listed_shares = public_shares + promoter_shares`). Market cap = listed_shares x price, which
  is what the NEPSE index weights by. Promoter-share securities (e.g. NIMBPO) are listed
  separately but their shares are already inside the company's count. `instrument`: EQ =
  ordinary shares (in the NEPSE index), CDS = mutual funds, NCD = debentures.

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
    shares = fetch(SHARES_SQL, SHARES)
    write(shares, out / "listed_shares" / "listed_shares.parquet")
    events = fetch(EVENTS_SQL, EVENTS)
    write(events, out / "adjustment_events" / "adjustment_events.parquet")
    (ps, pe), (as_, ae) = span(prices), span(adj)
    (out / "README.md").write_text(CARD.format(
        p_start=ps, p_end=pe, p_rows=prices.num_rows, p_syms=len(set(prices["symbol"].to_pylist())),
        a_start=as_, a_end=ae, a_rows=adj.num_rows, s_rows=shares.num_rows, e_rows=events.num_rows,
        repo=REPO_ID), encoding="utf-8")
    print(f"prices: {prices.num_rows:,} rows {ps} .. {pe} | adjusted: {adj.num_rows:,} rows {as_} .. {ae}"
          f" | listed shares: {shares.num_rows} | adjustment events: {events.num_rows}")

    if args.no_upload:
        return
    from huggingface_hub import HfApi
    api = HfApi()
    api.create_repo(REPO_ID, repo_type="dataset", exist_ok=True)
    print(f"uploading to datasets/{REPO_ID} as {api.whoami()['name']} ...")
    api.upload_folder(repo_id=REPO_ID, repo_type="dataset", folder_path=str(out),
                      allow_patterns=["README.md", "data/prices.parquet", "adjusted/adjusted.parquet",
                                      "listed_shares/listed_shares.parquet",
                                      "adjustment_events/adjustment_events.parquet"],
                      commit_message=f"Prices {ps} .. {pe} ({prices.num_rows:,} rows)")
    print("done: https://huggingface.co/datasets/" + REPO_ID)


if __name__ == "__main__":
    main()
