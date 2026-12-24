"""Export company financial statements (all sectors except mutual funds) to the HF dataset.

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\export_financials_hf.py              # export + upload
    venv\\Scripts\\python scripts\\export_financials_hf.py --no-upload  # export only

Source: fundamentals_financialstatdbs (one row per ticker x fiscal year x quarter x
statement x line item). Writes to --out (default: hf_data/hf_financials/ in the project):
    data/<sector>.parquet                  companies only, one file per sector, long format
    benchmarks/sector_benchmarks.parquet   sector median / simple avg / weighted avg rows
                                           (tickers like CB_INDS_MEDIAN), same columns
    coverage/missing_reports.parquet       quarters a company should have but does not,
                                           and reports lacking one of BS / IS / KS
    README.md                              dataset card, with one config per sector
Rebuilt in full each run (~1M rows); the Hub skips files whose bytes are unchanged.
Upload needs `hf auth login` or HF_TOKEN.
"""
import argparse
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
import django  # noqa: E402

django.setup()
from django.db import connection  # noqa: E402

REPO_ID = "sandil716/Financial_Financialstatement"
STATEMENTS = {"BS": "Balance Sheet", "IS": "Income Statement", "KS": "Key Statistics"}

SQL = """
SELECT sector, ticker, fiscal_year_ad, quarter, fs_type, sorting_code, item_code, item_name,
       unit, amount, remarks, data_source
FROM fundamentals_financialstatdbs
WHERE sector NOT LIKE '%%mutual%%'
ORDER BY sector, ticker, fiscal_year_ad, quarter, fs_type, CAST(sorting_code AS UNSIGNED), item_code
"""

SCHEMA = pa.schema([
    ("sector", pa.string()),
    ("ticker", pa.string()),
    ("fiscal_year_ad", pa.string()),
    ("fiscal_year_bs", pa.string()),
    ("quarter", pa.int8()),
    ("statement", pa.string()),
    ("statement_name", pa.string()),
    ("sorting_code", pa.string()),
    ("item_code", pa.string()),
    ("item_name", pa.string()),
    ("unit", pa.string()),
    ("amount", pa.float64()),
    ("remarks", pa.string()),
    ("data_source", pa.string()),
])

# Sector aggregate rows published alongside companies: CB_INDS_MEDIAN, HP_INDS_W_AVG, OT_EG_N_AVG...
BENCHMARK = re.compile(r"_(MEDIAN|N_AVG|W_AVG)$")

MISSING_SCHEMA = pa.schema([
    ("sector", pa.string()),
    ("ticker", pa.string()),
    ("fiscal_year_ad", pa.string()),
    ("fiscal_year_bs", pa.string()),
    ("quarter", pa.int8()),
    ("issue", pa.string()),               # missing_report | missing_statement
    ("missing_statements", pa.string()),  # e.g. "KS" or "BS,IS,KS"
])

CARD_HEAD = """---
license: other
pretty_name: NEPSE Company Financial Statements
task_categories:
- tabular-regression
- time-series-forecasting
tags:
- finance
- nepse
- nepal
- fundamentals
- financial-statements
configs:
- config_name: default
  data_files: "data/*.parquet"
- config_name: sector_benchmarks
  data_files: "benchmarks/sector_benchmarks.parquet"
- config_name: missing_reports
  data_files: "coverage/missing_reports.parquet"
{sector_configs}
---

# NEPSE Company Financial Statements

Quarterly published financial statements of companies listed on the Nepal Stock Exchange,
all sectors except mutual funds. Long format: one row per company x fiscal year x quarter x
statement x line item.

- Coverage: fiscal years {fy_min} to {fy_max}, {rows:,} line items, {tickers} companies,
  {n_sectors} sectors
- Statements: `BS` balance sheet, `IS` income statement, `KS` key statistics (ratios, EPS, ...)
- Amounts are in the row's `unit` (mostly `Rs. 000` = thousands of NPR; `%` for ratios)
- `quarter` 1-4 = cumulative figures to that quarter of the Nepali fiscal year (mid-July start)
- Pick one sector with its config, e.g. `load_dataset("{repo}", "commercial_banks")`

| sector | config | companies | rows |
|---|---|---|---|
{sector_table}

**sector_benchmarks**: {bm_tickers} sector aggregate series ({bm_rows:,} rows), same columns.
Ticker suffix `_MEDIAN` = sector median, `_N_AVG` = simple average, `_W_AVG` = weighted
average (e.g. `CB_INDS_W_AVG` = commercial banks, weighted). Kept out of the company
configs so counts and screens are not polluted.

**missing_reports**: known gaps, so you can tell "not published / not collected" apart from
zero. `issue = missing_report`: a quarter between a company's first report and its last
(or, for companies still reporting, the latest quarter most companies have filed:
{latest_q}) with no data. `issue = missing_statement`: the report exists but lacks
the listed statement(s). {n_missing:,} missing reports across {n_missing_co} companies,
{n_partial:,} incomplete reports.

| column | notes |
|---|---|
| sector, ticker | company classification and NEPSE symbol |
| fiscal_year_ad / fiscal_year_bs | e.g. `2025/26` / `2082/83` |
| quarter | 1-4 |
| statement, statement_name | BS / IS / KS |
| sorting_code | line order within the statement as published |
| item_code, item_name | stable machine code and the published line label |
| unit, amount | amount in that unit |
| remarks, data_source | as recorded |

```python
import pandas as pd
df = pd.read_parquet("hf://datasets/{repo}/data/commercial_banks.parquet")
nabil_eps = df[(df.ticker == "NABIL") & df.item_name.str.contains("EPS", case=False)]
```

REST API (no login):

```
https://datasets-server.huggingface.co/filter?dataset={repo}&config=default&split=train&where="ticker"='NABIL' AND "fiscal_year_ad"='{fy_max}' AND "statement"='IS'
```
"""


def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def to_bs(fy_ad):
    # Nepali fiscal year starts mid-July: AD 2025/26 == BS 2082/83 (offset 57 years).
    try:
        y = int(fy_ad[:4]) + 57
        return f"{y}/{(y + 1) % 100:02d}"
    except (TypeError, ValueError):
        return None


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


def missing_reports(reports):
    """Gaps per company, as a table, plus the label of the latest expected quarter.

    Expected quarters run from a company's first report to its last one; for a company
    still reporting (last report within a year of the latest quarter) they run on to the
    latest quarter that at least half as many companies have filed as the busiest one.
    So a delisted or merged company is not flagged for every quarter since it vanished.
    """
    def idx(fy, q):
        return int(fy[:4]) * 4 + int(q) - 1

    def label(i):
        y = i // 4
        return f"{y}/{(y + 1) % 100:02d}", i % 4 + 1

    # Keyed by ticker alone: a few companies are filed under two sectors over time
    # (JHAPA: Hydro Power and Others), and splitting them would invent gaps.
    by_co, sector_at, per_q = defaultdict(dict), {}, defaultdict(set)
    for (sector, ticker, fy, q), stmts in reports.items():
        try:
            i = idx(fy, q)
        except (TypeError, ValueError):
            continue
        by_co[ticker].setdefault(i, set()).update(stmts)
        if i >= sector_at.get(ticker, (-1, ""))[0]:
            sector_at[ticker] = (i, sector)     # label with the latest sector
        per_q[i].add(ticker)
    per_q = {i: len(t) for i, t in per_q.items()}
    busiest = max(per_q.values())
    latest = max(i for i, n in per_q.items() if n >= busiest / 2)

    out = {f.name: [] for f in MISSING_SCHEMA}

    def add(sector, ticker, i, issue, stmts):
        fy, q = label(i)
        for k, v in (("sector", sector), ("ticker", ticker), ("fiscal_year_ad", fy),
                     ("fiscal_year_bs", to_bs(fy)), ("quarter", q), ("issue", issue),
                     ("missing_statements", stmts)):
            out[k].append(v)

    for ticker in sorted(by_co, key=lambda t: (sector_at[t][1], t)):
        sector, have = sector_at[ticker][1], by_co[ticker]
        first, last = min(have), max(have)
        end = max(last, latest) if last >= latest - 4 else last
        for i in range(first, end + 1):
            if i not in have:
                add(sector, ticker, i, "missing_report", ",".join(STATEMENTS))
            elif set(STATEMENTS) - have[i]:
                add(sector, ticker, i, "missing_statement",
                    ",".join(s for s in STATEMENTS if s not in have[i]))
    fy, q = label(latest)
    return pa.table(out, schema=MISSING_SCHEMA), f"{fy} Q{q}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "hf_data" / "hf_financials"))
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)

    by_sector = defaultdict(lambda: {f.name: [] for f in SCHEMA})
    bench = {f.name: [] for f in SCHEMA}
    reports = defaultdict(set)       # (sector, ticker, fy, q) -> statements present
    with connection.cursor() as cur:
        cur.execute(SQL)
        while True:
            rows = cur.fetchmany(100_000)
            if not rows:
                break
            for (sector, ticker, fy, q, fs, sc, code, name, unit, amt, rem, src) in rows:
                if BENCHMARK.search(ticker or ""):
                    d = bench
                else:
                    d = by_sector[sector]
                    reports[(sector, ticker, fy, q)].add(fs)
                d["sector"].append(sector); d["ticker"].append(ticker)
                d["fiscal_year_ad"].append(fy); d["fiscal_year_bs"].append(to_bs(fy))
                d["quarter"].append(q); d["statement"].append(fs)
                d["statement_name"].append(STATEMENTS.get(fs, fs))
                d["sorting_code"].append(sc); d["item_code"].append(code)
                d["item_name"].append(name); d["unit"].append(unit)
                d["amount"].append(None if amt is None else float(amt))
                d["remarks"].append(rem or None); d["data_source"].append(src)

    # Drop files of sectors that no longer exist so the folder mirrors the table.
    keep = {slug(s) + ".parquet" for s in by_sector}
    for old in (out / "data").glob("*.parquet") if (out / "data").exists() else []:
        if old.name not in keep:
            old.unlink()

    total, tickers, fys, table_rows, configs = 0, set(), set(), [], []
    for sector in sorted(by_sector):
        t = pa.table(by_sector[sector], schema=SCHEMA)
        write(t, out / "data" / f"{slug(sector)}.parquet")
        n_t = len(set(by_sector[sector]["ticker"]))
        total += t.num_rows
        tickers |= set(by_sector[sector]["ticker"])
        fys |= set(by_sector[sector]["fiscal_year_ad"])
        table_rows.append(f"| {sector} | `{slug(sector)}` | {n_t} | {t.num_rows:,} |")
        configs.append(f"- config_name: {slug(sector)}\n  data_files: \"data/{slug(sector)}.parquet\"")
        print(f"  {sector:<30} {n_t:>4} companies {t.num_rows:>9,} rows")

    bt = pa.table(bench, schema=SCHEMA)
    write(bt, out / "benchmarks" / "sector_benchmarks.parquet")
    bm_tickers = len(set(bench["ticker"]))
    print(f"  {'sector benchmarks':<30} {bm_tickers:>4} series    {bt.num_rows:>9,} rows")

    missing, latest_q = missing_reports(reports)
    write(missing, out / "coverage" / "missing_reports.parquet")
    issues = missing["issue"].to_pylist()
    n_missing = issues.count("missing_report")
    n_missing_co = len({t for t, i in zip(missing["ticker"].to_pylist(), issues)
                        if i == "missing_report"})
    print(f"  missing reports: {n_missing:,} across {n_missing_co} companies, "
          f"{issues.count('missing_statement'):,} incomplete; latest quarter {latest_q}")

    (out / "README.md").write_text(CARD_HEAD.format(
        sector_configs="\n".join(configs), fy_min=min(fys), fy_max=max(fys), rows=total,
        tickers=len(tickers), n_sectors=len(by_sector), sector_table="\n".join(table_rows),
        bm_tickers=bm_tickers, bm_rows=bt.num_rows, latest_q=latest_q, n_missing=n_missing,
        n_missing_co=n_missing_co, n_partial=issues.count("missing_statement"),
        repo=REPO_ID), encoding="utf-8")
    print(f"financials: {total:,} rows, {len(tickers)} companies, {len(by_sector)} sectors, "
          f"FY {min(fys)} .. {max(fys)}")

    if args.no_upload:
        return
    from huggingface_hub import HfApi
    api = HfApi()
    api.create_repo(REPO_ID, repo_type="dataset", exist_ok=True)
    print(f"uploading to {REPO_ID} as {api.whoami()['name']} ...")
    api.upload_folder(repo_id=REPO_ID, repo_type="dataset", folder_path=str(out),
                      allow_patterns=["README.md", "data/*.parquet",
                                      "benchmarks/*.parquet", "coverage/*.parquet"],
                      delete_patterns=["data/*.parquet", "benchmarks/*.parquet",
                                       "coverage/*.parquet"],
                      commit_message=f"Financial statements FY {min(fys)} .. {max(fys)} ({total:,} rows)")
    print("done: https://huggingface.co/datasets/" + REPO_ID)


if __name__ == "__main__":
    main()
