"""Export nepse_market_indices (NEPSE + all sub-indices, daily OHLC) to the HF dataset.

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\export_indices_hf.py              # export + upload
    venv\\Scripts\\python scripts\\export_indices_hf.py --no-upload  # export only

Writes to --out (default: hf_data/hf_index/ in the project):
    data/indices.parquet   every index, every day (small: one file)
    README.md              dataset card
The whole table is small (~65k rows), so it is rebuilt in full each run; the upload is
skipped by the Hub when the bytes are unchanged. Upload needs `hf auth login` or HF_TOKEN.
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

REPO_ID = "sandil716/Index"

SCHEMA = pa.schema([
    ("date", pa.date32()),
    ("index_name", pa.string()),
    ("open", pa.float64()),
    ("high", pa.float64()),
    ("low", pa.float64()),
    ("close", pa.float64()),
    ("change", pa.float64()),
    ("pct_change", pa.float64()),
    ("turnover", pa.float64()),
    ("volume", pa.int64()),
    ("transactions", pa.int64()),
    ("week52_high", pa.float64()),
    ("week52_low", pa.float64()),
])

SQL = """
SELECT business_date, sector_name, open_index, high_index, low_index, close_index,
       absolute_change, percentage_change, turnover_values, turnover_volume,
       total_transaction, number_52_weeks_high, number_52_weeks_low
FROM nepse_market_indices
ORDER BY sector_name, business_date
"""

CARD = """---
license: other
pretty_name: NEPSE Indices
task_categories:
- time-series-forecasting
tags:
- finance
- nepse
- nepal
- stock-market
- index
configs:
- config_name: default
  data_files: "data/indices.parquet"
---

# NEPSE Indices

Daily open / high / low / close of the NEPSE index and every NEPSE sub-index.

- Coverage: {start} to {end} ({days:,} trading days, {rows:,} rows, {n_idx} indices)
- File: `data/indices.parquet`, sorted by index then date
- Companion dataset: trade-level floorsheet at
  [sandil716/Nepse_Floorsheet](https://huggingface.co/datasets/sandil716/Nepse_Floorsheet)

| index_name | from | rows |
|---|---|---|
{index_table}

| column | type | notes |
|---|---|---|
| date | date | trading day |
| index_name | string | e.g. `NEPSE INDEX`, `BANKING SUBINDEX`, `HYDROPOWER INDEX` |
| open / high / low / close | float | index points |
| change / pct_change | float | vs previous close (points / percent) |
| turnover | float | NPR traded in the index's stocks |
| volume | int | shares traded |
| transactions | int | number of trades |
| week52_high / week52_low | float | 52-week range |

```python
import pandas as pd
df = pd.read_parquet("hf://datasets/{repo}/data/indices.parquet")
nepse = df[df.index_name == "NEPSE INDEX"]
```

REST API (no login), e.g. NEPSE index rows for a date:

```
https://datasets-server.huggingface.co/filter?dataset={repo}&config=default&split=train&where="index_name"='NEPSE INDEX' AND "date"='{end}'
```
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "hf_data" / "hf_index"))
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)

    with connection.cursor() as cur:
        cur.execute(SQL)
        rows = cur.fetchall()
    cols = list(zip(*rows))
    to_f = lambda seq: [None if v is None else float(v) for v in seq]  # noqa: E731
    table = pa.table({
        "date": cols[0], "index_name": cols[1],
        "open": to_f(cols[2]), "high": to_f(cols[3]), "low": to_f(cols[4]), "close": to_f(cols[5]),
        "change": to_f(cols[6]), "pct_change": to_f(cols[7]), "turnover": to_f(cols[8]),
        "volume": cols[9], "transactions": cols[10],
        "week52_high": to_f(cols[11]), "week52_low": to_f(cols[12]),
    }, schema=SCHEMA)

    path = out / "data" / "indices.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    pq.write_table(table, tmp, compression="zstd", compression_level=9)
    for attempt in range(20):  # Windows AV/indexer may briefly lock the new file
        try:
            tmp.replace(path)
            break
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(1.5)

    dates = sorted(set(cols[0]))
    per = {}
    for d, name in zip(cols[0], cols[1]):
        first, n = per.get(name, (d, 0))
        per[name] = (min(first, d), n + 1)
    index_table = "\n".join(f"| {k} | {v[0]} | {v[1]:,} |" for k, v in sorted(per.items()))
    (out / "README.md").write_text(CARD.format(
        start=dates[0], end=dates[-1], days=len(dates), rows=len(rows), n_idx=len(per),
        index_table=index_table, repo=REPO_ID), encoding="utf-8")
    print(f"indices: {len(rows):,} rows, {len(per)} indices, {dates[0]} .. {dates[-1]}"
          f" -> {path} ({path.stat().st_size / 1e6:.1f} MB)")

    if args.no_upload:
        return
    from huggingface_hub import HfApi
    api = HfApi()
    api.create_repo(REPO_ID, repo_type="dataset", exist_ok=True)
    print(f"uploading to {REPO_ID} as {api.whoami()['name']} ...")
    api.upload_folder(repo_id=REPO_ID, repo_type="dataset", folder_path=str(out),
                      allow_patterns=["README.md", "data/indices.parquet"],
                      commit_message=f"Indices {dates[0]} .. {dates[-1]} ({len(rows):,} rows)")
    print("done: https://huggingface.co/datasets/" + REPO_ID)


if __name__ == "__main__":
    main()
