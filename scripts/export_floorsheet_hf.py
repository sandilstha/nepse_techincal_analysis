"""Export floorsheet_raw to monthly Parquet files and push them to the Hugging Face dataset.

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\export_floorsheet_hf.py                 # export + upload
    venv\\Scripts\\python scripts\\export_floorsheet_hf.py --no-upload     # export only
    venv\\Scripts\\python scripts\\export_floorsheet_hf.py --since 2026-11 # re-export from a month on

Layout written to --out (default: hf_data/hf_floorsheet/ in the project):
    data/2023/2023-01.parquet ... data/2026/2026-12.parquet
    README.md  (dataset card)

Months whose parquet already exists are skipped unless they fall in --since or are the
current/last month in the DB (those are always rebuilt so daily runs pick up new days).
Upload needs a token: run `hf auth login` once, or set HF_TOKEN.
"""
import argparse
import os
import sys
import time
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
import django  # noqa: E402

django.setup()
from django.db import connection  # noqa: E402

REPO_ID = "sandil716/Nepse_Floorsheet"

SCHEMA = pa.schema([
    ("id", pa.int64()),
    ("contract_no", pa.string()),
    ("business_date", pa.date32()),
    ("trade_time", pa.time64("us")),
    ("stock_symbol", pa.string()),
    ("sector", pa.string()),
    ("buyer", pa.int32()),
    ("seller", pa.int32()),
    ("quantity", pa.int64()),
    ("rate", pa.decimal128(10, 2)),
    ("amount", pa.decimal128(15, 2)),
])

SQL = """
SELECT id, contract_no, calculation_date, `time`, stock_symbol, sector,
       buyer, seller, quantity, rate, amount
FROM floorsheet_raw
WHERE calculation_date >= %s AND calculation_date < %s
ORDER BY stock_symbol, calculation_date, `time`, id
"""
# Sorted by symbol with small row groups so readers filtering on a symbol (the browser
# explorer reads over HTTP) can skip every row group but that symbol's via min/max stats.
ROW_GROUP = 100_000

SUMMARY_SCHEMA = pa.schema([
    ("business_date", pa.date32()),
    ("stock_symbol", pa.string()),
    ("sector", pa.string()),
    ("trades", pa.int64()),
    ("quantity", pa.int64()),
    ("turnover", pa.float64()),
    ("open", pa.float64()),
    ("high", pa.float64()),
    ("low", pa.float64()),
    ("close", pa.float64()),
    ("vwap", pa.float64()),
])

CARD = """---
license: other
pretty_name: NEPSE Floorsheet
task_categories:
- tabular-classification
- time-series-forecasting
tags:
- finance
- nepse
- nepal
- stock-market
configs:
- config_name: default
  data_files: "data/*/*.parquet"
- config_name: daily_summary
  data_files: "summary/*/*.parquet"
---

# NEPSE Floorsheet

Trade-level floorsheet of the Nepal Stock Exchange: one row per executed trade.

- Coverage: {start} to {end} ({days} trading days, {rows:,} trades)
- Files: one Parquet file per month under `data/YYYY/YYYY-MM.parquet`, rows sorted by
  symbol, date, time (filter on `stock_symbol` and readers skip the rest of the file)
- `daily_summary` config: one row per symbol per day under `summary/YYYY/YYYY-MM.parquet`
  with trades, quantity, turnover, open, high, low, close, vwap (computed from the trades)
- Browse it in the browser: [NEPSE Floorsheet Explorer](https://huggingface.co/spaces/sandil716/nepse-floorsheet-explorer)

| column | type | notes |
|---|---|---|
| id | int64 | exchange trade id (unique) |
| contract_no | string | contract number |
| business_date | date | trading day |
| trade_time | time | execution time (nullable) |
| stock_symbol | string | scrip symbol |
| sector | string | sector name |
| buyer / seller | int32 | broker numbers |
| quantity | int64 | units |
| rate | decimal(10,2) | price per unit (NPR) |
| amount | decimal(15,2) | quantity x rate (NPR) |

```python
from datasets import load_dataset
ds = load_dataset("{repo}", split="train")
```
"""


def month_iter(first: date, last: date):
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def next_month(y, m):
    return date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)


def export_month(y, m, path: Path) -> int:
    cols = {f.name: [] for f in SCHEMA}
    names = SCHEMA.names
    with connection.cursor() as cur:
        cur.execute(SQL, [date(y, m, 1), next_month(y, m)])
        while True:
            rows = cur.fetchmany(200_000)
            if not rows:
                break
            for row in rows:
                for n, v in zip(names, row):
                    cols[n].append(v)
    n = len(cols["id"])
    if n == 0:
        return 0
    table = pa.table(cols, schema=SCHEMA)
    write_atomic(table, path, ROW_GROUP)
    write_atomic(summarize(table), summary_path(path), 1_000_000)
    return n


def summary_path(data_path: Path) -> Path:
    # .../data/2025/2025-07.parquet -> .../summary/2025/2025-07.parquet
    return data_path.parent.parent.parent / "summary" / data_path.parent.name / data_path.name


def summarize(table: pa.Table) -> pa.Table:
    """Per (date, symbol) OHLC/VWAP from trades. Input is sorted symbol, date, time, id,
    so first/last in a single-threaded group_by are the day's open/close."""
    t = table.select(["business_date", "stock_symbol", "sector", "id", "quantity",
                      "rate", "amount"])
    t = t.set_column(t.schema.get_field_index("rate"), "rate", t["rate"].cast(pa.float64()))
    t = t.set_column(t.schema.get_field_index("amount"), "amount", t["amount"].cast(pa.float64()))
    g = t.group_by(["business_date", "stock_symbol"], use_threads=False).aggregate([
        ("sector", "first"), ("id", "count"), ("quantity", "sum"), ("amount", "sum"),
        ("rate", "first"), ("rate", "max"), ("rate", "min"), ("rate", "last"),
    ])
    qty, amt = g["quantity_sum"].to_pylist(), g["amount_sum"].to_pylist()
    vwap = [round(a / q, 2) if q else None for a, q in zip(amt, qty)]
    out = pa.table({
        "business_date": g["business_date"], "stock_symbol": g["stock_symbol"],
        "sector": g["sector_first"], "trades": g["id_count"], "quantity": g["quantity_sum"],
        "turnover": pc.round(g["amount_sum"], 2), "open": g["rate_first"], "high": g["rate_max"],
        "low": g["rate_min"], "close": g["rate_last"], "vwap": vwap,
    }).cast(SUMMARY_SCHEMA)
    return out.sort_by([("business_date", "ascending"), ("stock_symbol", "ascending")])


def write_atomic(table: pa.Table, path: Path, row_group: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    pq.write_table(table, tmp, compression="zstd", compression_level=9, row_group_size=row_group)
    # Windows: antivirus/indexer may briefly hold the fresh file open; retry the rename.
    for attempt in range(20):
        try:
            tmp.replace(path)
            break
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(1.5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "hf_data" / "hf_floorsheet"))
    ap.add_argument("--since", help="YYYY-MM: rebuild this month and later even if present")
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)

    with connection.cursor() as cur:
        cur.execute("SELECT MIN(calculation_date), MAX(calculation_date), "
                    "COUNT(DISTINCT calculation_date) FROM floorsheet_raw")
        first, last, days = cur.fetchone()
    since = tuple(map(int, args.since.split("-"))) if args.since else None
    print(f"floorsheet_raw: {first} .. {last}, {days} days -> {out}")

    for y, m in month_iter(first, last):
        path = out / "data" / f"{y}" / f"{y}-{m:02d}.parquet"
        force = (y, m) == (last.year, last.month) or (since and (y, m) >= since)
        if path.exists() and not force:
            if not summary_path(path).exists():
                write_atomic(summarize(pq.read_table(path)), summary_path(path), 1_000_000)
            print(f"  {y}-{m:02d} skip (exists)")
            continue
        n = export_month(y, m, path)
        size = path.stat().st_size / 1e6 if n else 0
        print(f"  {y}-{m:02d} {n:>10,} rows  {size:7.1f} MB", flush=True)

    total = sum(pq.ParquetFile(p).metadata.num_rows for p in out.glob("data/*/*.parquet"))
    (out / "README.md").write_text(
        CARD.format(start=first, end=last, days=days, rows=total, repo=REPO_ID), encoding="utf-8")
    print(f"total rows in parquet: {total:,}")

    if args.no_upload:
        return
    from huggingface_hub import HfApi
    api = HfApi()
    print(f"uploading to {REPO_ID} as {api.whoami()['name']} ...")
    # upload_folder only sends files whose content changed (Xet dedupes the rest).
    api.upload_folder(repo_id=REPO_ID, repo_type="dataset", folder_path=str(out),
                      allow_patterns=["README.md", "data/**/*.parquet", "summary/**/*.parquet"],
                      commit_message=f"Floorsheet {first} .. {last} ({total:,} trades)")
    print("done: https://huggingface.co/datasets/" + REPO_ID)


if __name__ == "__main__":
    main()
