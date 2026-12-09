"""Export NEPSE mutual fund data (NAV, profile, portfolio, holdings, statements) to the HF dataset.

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\export_mutualfund_hf.py              # export + upload
    venv\\Scripts\\python scripts\\export_mutualfund_hf.py --no-upload  # export only

Writes to --out (default: hf_data/hf_mutualfund/ in the project), one parquet per table:
    data/nav.parquet         mutual_fund_nav: monthly / weekly / daily NAV per fund
    data/profile.parquet     mutual_fund_profile: one row per fund
    data/portfolio.parquet   mutual_fund_portfolio: asset mix per fund per month
    data/holdings.parquet    mutual_fund_holding: every stock held, per fund per month
    data/statements.parquet  mutual_fund_statement_item: balance sheet / income statement
Small tables, rebuilt in full each run; the Hub skips unchanged bytes.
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

REPO_ID = "sandil716/MutualFund"

# Nepali months -> number, so "Ashadh 2083" sorts as "2083-03".
MONTHS = {"baishakh": 1, "baisakh": 1, "jestha": 2, "jeth": 2, "ashadh": 3, "asadh": 3,
          "asar": 3, "shrawan": 4, "sawan": 4, "bhadra": 5, "ashwin": 6, "asoj": 6,
          "kartik": 7, "mangsir": 8, "poush": 9, "push": 9, "magh": 10, "falgun": 11,
          "fagun": 11, "chaitra": 12, "chait": 12}
FUND_TYPES = {"0": "close-ended", "1": "matured", "2": "open-ended"}

F, S, D, I = pa.float64(), pa.string(), pa.date32(), pa.int64()

TABLES = {
    "nav": ("""
        SELECT symbol, fund_name, nav_period, fund_type, fund_size, maturity_date, maturity_period,
               nav_monthly, nav_weekly, nav_weekly_date, nav_daily, nav_daily_date, refund_nav,
               market_close, market_close_date, premium_discount_pct
        FROM mutual_fund_nav""",
        [("symbol", S), ("fund_name", S), ("period", S), ("fund_type", S), ("fund_size", F),
         ("maturity_date", D), ("maturity_period", S), ("nav_monthly", F), ("nav_weekly", F),
         ("nav_weekly_date", D), ("nav_daily", F), ("nav_daily_date", D), ("refund_nav", F),
         ("market_close", F), ("market_close_date", D), ("premium_discount_pct", F)]),
    "profile": ("""
        SELECT symbol, fund_name, amc, amc_member, fund_size, maturity_date, maturity_period,
               daily_nav, daily_nav_date, monthly_nav, monthly_nav_period
        FROM mutual_fund_profile""",
        [("symbol", S), ("fund_name", S), ("amc", S), ("amc_member", S), ("fund_size", F),
         ("maturity_date", D), ("maturity_period", S), ("daily_nav", F), ("daily_nav_date", D),
         ("monthly_nav", F), ("period", S)]),
    "portfolio": ("""
        SELECT symbol, fund_name, period, nav_monthly, nav_daily, ltp, net_assets, equity_value,
               fixed_income_value, cash_value, other_value
        FROM mutual_fund_portfolio""",
        [("symbol", S), ("fund_name", S), ("period", S), ("nav_monthly", F), ("nav_daily", F),
         ("ltp", F), ("net_assets", F), ("equity_value", F), ("fixed_income_value", F),
         ("cash_value", F), ("other_value", F)]),
    # Older imports store weights as fractions (sum ~1), newer as percent (sum ~100):
    # normalise everything to percent.
    "holdings": ("""
        SELECT p.symbol, p.period, h.script, h.company_name, h.sector, h.kitta, h.book_value,
               h.market_value,
               CASE WHEN w.s < 2 THEN h.weight_percent * 100 ELSE h.weight_percent END
        FROM mutual_fund_holding h
        JOIN mutual_fund_portfolio p ON p.id = h.portfolio_id
        JOIN (SELECT portfolio_id, SUM(weight_percent) s FROM mutual_fund_holding
              GROUP BY portfolio_id) w ON w.portfolio_id = h.portfolio_id""",
        [("symbol", S), ("period", S), ("stock_symbol", S), ("company_name", S),
         ("sector", S), ("units", F), ("book_value", F), ("market_value", F),
         ("weight_pct", F)]),
    "statements": ("""
        SELECT symbol, period, nav_date, fs_type, position, item_name, amount
        FROM mutual_fund_statement_item""",
        [("symbol", S), ("period", S), ("nav_date", D), ("statement", S), ("position", I),
         ("item_name", S), ("amount", F)]),
}
SORT = {"nav": ["symbol", "period_ym"], "profile": ["symbol"],
        "portfolio": ["symbol", "period_ym"],
        "holdings": ["symbol", "period_ym", "weight_pct"],
        "statements": ["symbol", "period_ym", "statement", "position"]}

CARD = """---
license: other
pretty_name: NEPSE Mutual Funds
task_categories:
- time-series-forecasting
tags:
- finance
- nepse
- nepal
- mutual-fund
- nav
configs:
- config_name: default
  data_files: "data/nav.parquet"
- config_name: profile
  data_files: "data/profile.parquet"
- config_name: portfolio
  data_files: "data/portfolio.parquet"
- config_name: holdings
  data_files: "data/holdings.parquet"
- config_name: statements
  data_files: "data/statements.parquet"
---

# NEPSE Mutual Funds

NAV, portfolio composition, stock holdings and financial statements of mutual funds listed
on the Nepal Stock Exchange. Months are Nepali (Bikram Sambat). `period` is as published
(e.g. `Ashadh 2083`); `period_ym` is the sortable form (`2083-03`).

| config | file | rows | funds | months |
|---|---|---|---|---|
{table}

- **default (nav)**: monthly NAV per fund, with weekly/daily NAV, market close and
  premium/discount to NAV. `fund_type`: close-ended / open-ended / matured.
- **profile**: one row per fund: asset manager (AMC), fund size, maturity, latest NAV.
- **portfolio**: asset mix per fund per month: equity / fixed income / cash / other (NPR).
- **holdings**: every stock a fund holds per month: units, book and market value (NPR),
  `weight_pct` = percent of the fund's equity portfolio.
- **statements**: published balance sheet (`BS`) and income statement (`IS`) line items.

Market prices of the fund units themselves are in
[sandil716/Price](https://huggingface.co/datasets/sandil716/Price).

```python
import pandas as pd
h = pd.read_parquet("hf://datasets/{repo}/data/holdings.parquet")
latest = h[h.period_ym == h.period_ym.max()]
latest.groupby("stock_symbol").market_value.sum().nlargest(20)   # most held stocks
```

REST API (no login):

```
https://datasets-server.huggingface.co/filter?dataset={repo}&config=holdings&split=train&where="symbol"='NIBLSF'&orderby="period_ym" DESC
```
"""


def period_ym(p):
    try:
        name, year = p.split()
        return f"{int(year)}-{MONTHS[name.lower()]:02d}"
    except (AttributeError, ValueError, KeyError):
        return None


def build(sql, spec):
    with connection.cursor() as cur:
        cur.execute(sql)
        rows = cur.fetchall()
    cols = list(zip(*rows)) if rows else [() for _ in spec]
    data = {}
    for (name, typ), col in zip(spec, cols):
        if typ in (F, S):
            conv = float if typ == F else str
            col = [None if v is None or v == "" else conv(v) for v in col]
        if name == "fund_type":
            col = [FUND_TYPES.get(v, v) for v in col]
        data[name] = col
    if "period" in data:
        data["period_ym"] = [period_ym(p) for p in data["period"]]
    names = [n for n, _ in spec] + (["period_ym"] if "period" in data else [])
    schema = pa.schema(spec + ([("period_ym", S)] if "period" in data else []))
    return pa.table({n: data[n] for n in names}, schema=schema)


def write(table, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    pq.write_table(table, tmp, compression="zstd", compression_level=9)
    for attempt in range(20):  # Windows AV/indexer may briefly lock the new file
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(1.5)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "hf_data" / "hf_mutualfund"))
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)

    lines, latest = [], ""
    for name, (sql, spec) in TABLES.items():
        t = build(sql, spec)
        order = [(c, "descending" if c == "weight_pct" else "ascending") for c in SORT[name]]
        t = t.sort_by(order)
        write(t, out / "data" / f"{name}.parquet")
        funds = len(set(t["symbol"].to_pylist()))
        months = (sorted({p for p in t["period_ym"].to_pylist() if p})
                  if "period_ym" in t.column_names else [])
        span = f"{months[0]} .. {months[-1]} ({len(months)})" if months else "-"
        if name == "nav" and months:
            latest = months[-1]
        cfg = "default" if name == "nav" else name
        lines.append(f"| {cfg} | `data/{name}.parquet` | {t.num_rows:,} | {funds} | {span} |")
        print(f"  {name:<11} {t.num_rows:>7,} rows {funds:>3} funds  {span}")

    (out / "README.md").write_text(CARD.format(table="\n".join(lines), repo=REPO_ID),
                                   encoding="utf-8")
    if args.no_upload:
        return
    from huggingface_hub import HfApi
    api = HfApi()
    api.create_repo(REPO_ID, repo_type="dataset", exist_ok=True)
    print(f"uploading to datasets/{REPO_ID} as {api.whoami()['name']} ...")
    api.upload_folder(repo_id=REPO_ID, repo_type="dataset", folder_path=str(out),
                      allow_patterns=["README.md", "data/*.parquet"],
                      commit_message=f"Mutual funds, NAV to {latest}")
    print("done: https://huggingface.co/datasets/" + REPO_ID)


if __name__ == "__main__":
    main()
