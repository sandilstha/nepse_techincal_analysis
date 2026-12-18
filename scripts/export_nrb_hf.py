"""Export NRB monthly bank-wise statistics to the HF dataset sandil716/NRB_Bank_Monthly.

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\export_nrb_hf.py              # export + upload
    venv\\Scripts\\python scripts\\export_nrb_hf.py --no-upload  # export only

Writes to --out (default: hf_data/hf_nrb/ in the project):
    data/lines.parquet         nrb_bfi_monthly: every line of every institution, every month, as published
    data/bank_monthly.parquet  one row per institution-month: key figures + derived ratios + month's own P&L
    data/institutions.parquet  nrb_institution: NRB short code -> full name, group, NEPSE symbol
    data/kfi_quarterly.parquet nrb_kfi: quarterly Key Financial Indicators of commercial banks
                               (spread, base rate, NPL, CAR, CCAR, CD ratio, ...), one row per bank-quarter
    README.md                  dataset card
Rebuilt in full each run; the Hub skips files whose bytes are unchanged.
Source tables are filled by `manage.py sync_nrb_monthly` (services/nrb_monthly.py).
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

from core_analysis.services import nrb_monthly as nrb  # noqa: E402

REPO_ID = "sandil716/NRB_Bank_Monthly"
F, S, I = pa.float64(), pa.string(), pa.int64()
MONTHS = ["", "Baishakh", "Jestha", "Ashadh", "Shrawan", "Bhadra", "Ashwin",
          "Kartik", "Mangsir", "Poush", "Magh", "Falgun", "Chaitra"]
SHEET_NAME = {"BS": "balance_sheet", "PL": "profit_loss", "LOAN": "loans"}


def month_label(period):
    return f"{MONTHS[int(period[5:7])]} {period[:4]}"


def fiscal_year(period):
    """Nepali fiscal year starts in Shrawan: 2083-04 .. 2084-03 is FY 2083/84."""
    y, m = int(period[:4]), int(period[5:7])
    start = y if m >= 4 else y - 1
    return f"{start}/{str(start + 1)[-2:]}"


def write(t, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    pq.write_table(t, tmp, compression="zstd", compression_level=9)
    for attempt in range(20):  # Windows AV/indexer may briefly lock the new file
        try:
            tmp.replace(path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(1.5)


def institutions():
    with connection.cursor() as cur:
        cur.execute("""SELECT i.nrb_code, i.full_name, i.`group`, i.symbol,
                              MIN(m.period), MAX(m.period)
                       FROM nrb_institution i LEFT JOIN nrb_bfi_monthly m ON m.nrb_code = i.nrb_code
                       GROUP BY i.nrb_code, i.full_name, i.`group`, i.symbol ORDER BY i.nrb_code""")
        rows = cur.fetchall()
    cols = list(zip(*rows)) if rows else [[]] * 6
    return pa.table({
        "nrb_code": list(cols[0]), "full_name": [x or None for x in cols[1]],
        "group": [x or None for x in cols[2]], "symbol": [x or None for x in cols[3]],
        "first_period": list(cols[4]), "last_period": list(cols[5]),
    }, schema=pa.schema([("nrb_code", S), ("full_name", S), ("group", S), ("symbol", S),
                         ("first_period", S), ("last_period", S)]))


def lines(symbols):
    with connection.cursor() as cur:
        cur.execute("""SELECT period, sheet, nrb_code, position, item, value
                       FROM nrb_bfi_monthly ORDER BY period, sheet, nrb_code, position""")
        rows = cur.fetchall()
    return pa.table({
        "period": [r[0] for r in rows],
        "month": [month_label(r[0]) for r in rows],
        "fiscal_year": [fiscal_year(r[0]) for r in rows],
        "statement": [SHEET_NAME.get(r[1], r[1]) for r in rows],
        "nrb_code": [r[2] for r in rows],
        "symbol": [symbols.get(r[2]) for r in rows],
        "position": [r[3] for r in rows],
        "item": [r[4] for r in rows],
        "value_npr_mn": [None if r[5] is None else float(r[5]) for r in rows],
    }, schema=pa.schema([("period", S), ("month", S), ("fiscal_year", S), ("statement", S),
                         ("nrb_code", S), ("symbol", S), ("position", I), ("item", S),
                         ("value_npr_mn", F)]))


KFI_METRICS = ["spread", "base_rate", "npl", "net_npl", "car", "ccar", "cd_ratio", "net_liquidity", "slr",
               "core_capital", "total_capital", "total_deposit", "lcy_deposit", "total_loan", "lcy_loan",
               "agriculture_pct", "energy_pct", "tourism_pct", "msme_pct", "it_pct", "export_pct",
               "prescribed_total_pct", "individual_deposit"]


def kfi_quarterly(symbols):
    with connection.cursor() as cur:
        cur.execute("SELECT period, bank_name, nrb_code, metric, value FROM nrb_kfi")
        raw = cur.fetchall()
    by = {}
    for period, name, code, metric, value in raw:
        r = by.setdefault((period, name), {"period": period, "bank_name": name, "nrb_code": code or None})
        r[metric] = None if value is None else float(value)
    rows = [by[k] for k in sorted(by)]
    for r in rows:
        r["quarter"] = month_label(r["period"])
        r["fiscal_year"] = fiscal_year(r["period"])
        r["symbol"] = symbols.get(r["nrb_code"]) if r["nrb_code"] else None
    spec = [("period", S), ("quarter", S), ("fiscal_year", S), ("bank_name", S), ("nrb_code", S),
            ("symbol", S)] + [(m, F) for m in KFI_METRICS]
    return pa.table({n: [r.get(n) for r in rows] for n, _ in spec}, schema=pa.schema(spec))


KEYS = list(nrb.METRICS) + ["nii_ytd", "loan_deposit_pct", "net_profit_month", "nii_month",
                            "provision_month", "interest_income_month"]


def bank_monthly(inst_rows):
    out = []
    for code, name, group, symbol in inst_rows:
        series = nrb.monthly_flows(nrb.metrics(code))
        for period in sorted(series):
            m = series[period]
            out.append({"period": period, "month": month_label(period), "fiscal_year": fiscal_year(period),
                        "nrb_code": code, "symbol": symbol or None, "name": name or None,
                        "group": group or None, **{k: m.get(k) for k in KEYS}})
    spec = [("period", S), ("month", S), ("fiscal_year", S), ("nrb_code", S), ("symbol", S),
            ("name", S), ("group", S)] + [(k, F) for k in KEYS]
    return pa.table({n: [r.get(n) for r in out] for n, _ in spec}, schema=pa.schema(spec))


CARD = """---
license: other
pretty_name: NRB Bank Monthly Statistics (Nepal)
task_categories:
- time-series-forecasting
- tabular-regression
tags:
- finance
- banking
- nepal
- nepse
- nrb
configs:
- config_name: default
  data_files: "data/bank_monthly.parquet"
- config_name: lines
  data_files: "data/lines.parquet"
- config_name: institutions
  data_files: "data/institutions.parquet"
- config_name: kfi_quarterly
  data_files: "data/kfi_quarterly.parquet"
---

# NRB Bank Monthly Statistics (Nepal)

Bank-by-bank monthly figures for Nepal's commercial banks, development banks and finance
companies, from Nepal Rastra Bank's **"Banking and Financial Statistics, Monthly"**
(https://www.nrb.org.np/category/monthly-statistics/?department=bfr). {n_months} months,
{first} to {last} ({first_label} to {last_label}), {n_inst} institutions.

| config | file | rows | contents |
|---|---|---|---|
{table}

**Units.** Money is **NPR million**, exactly as NRB publishes it (divide by 10 for crore).
Months are Nepali (Bikram Sambat): `period` `2083-07` = Kartik 2083 (mid-October to mid-November 2026).
The fiscal year starts in Shrawan (`-04`).

**Statements** (`lines.statement`):
- `balance_sheet`: statement of assets and liabilities (month-end balances)
- `profit_loss`: income and expenses, **fiscal-year-to-date** (Shrawan to the month)
- `loans`: loans by sector, by product and by collateral

`item` is the line's full path as NRB nests it, e.g. `Liabilities / DEPOSITS / Savings / Domestic`,
with list numbering removed so a line keeps its name when NRB renumbers the sheet.

**bank_monthly** (default config): one row per institution-month with the most used lines
pulled out (`deposits`, `loans`, `total_assets`, `capital_fund`, `loan_loss_provision`,
`interest_income_ytd`, `net_profit_ytd`, `provision_ytd`, `loan_hydro`, `loan_margin`, ...) plus:
- `nii_ytd` = interest income − interest expense (year to date)
- `loan_deposit_pct` = loans ÷ deposits × 100 (a simple ratio, not NRB's regulatory CD ratio)
- `*_month` = the month's own figure: this month's year-to-date less last month's
  (Shrawan's year-to-date is already the month)

**kfi_quarterly**: NRB's quarterly *Key Financial Indicators of Commercial Banks*
(https://www.nrb.org.np/category/key-financial-indicators/?department=bsd), one row per
bank-quarter: `spread`, `base_rate`, `npl`, `net_npl`, `car`, `ccar`, `cd_ratio` (NRB's
regulatory ratio), liquidity, capital (NPR million) and priority-sector lending shares, all in
percent unless noted. `period` is the quarter-end month (Ashwin `-06` = Q1, Poush `-09`,
Chaitra `-12`, Ashadh `-03` = Q4). {kfi_quarters} quarters, {kfi_first} to {kfi_last}; spread and
base rate are published from Chaitra 2077. Banks that later merged into another keep their old
name with a blank `nrb_code`. Commercial banks only; NRB publishes no such table for
development banks or finance companies in this series. A few quarters NRB posted without a
file are missing.

**Notes.** Figures are unaudited monthly returns; banks book most provisions at quarter-end, so
monthly profit swings in Ashwin, Poush, Chaitra and Ashadh. `symbol` is the NEPSE ticker where
the institution is listed (blank for e.g. Rastriya Banijya Bank). Parsed lines were checked
against an independent copy (funda.aurasrp.com.np) for several months: all compared lines matched.
Source: Nepal Rastra Bank. This dataset is a re-formatted copy, not an official NRB product.

```python
import pandas as pd
base = "hf://datasets/{repo}/data/"
banks = pd.read_parquet(base + "bank_monthly.parquet")
nimb = banks[banks.symbol == "NIMB"][["period", "deposits", "loans", "net_profit_month"]]
lines = pd.read_parquet(base + "lines.parquet")
lines[(lines.symbol == "NABIL") & (lines.item == "Liabilities / DEPOSITS")]
```

Companion datasets: [prices](https://huggingface.co/datasets/sandil716/Price),
[financial statements](https://huggingface.co/datasets/sandil716/Financial_Financialstatement),
[floorsheet](https://huggingface.co/datasets/sandil716/Nepse_Floorsheet),
[indices](https://huggingface.co/datasets/sandil716/Index),
[mutual funds](https://huggingface.co/datasets/sandil716/MutualFund),
[hydropower](https://huggingface.co/datasets/sandil716/Hydro_Research).
"""

DESCR = {
    "bank_monthly": "One row per institution-month: key figures, ratios, month's own P&L",
    "lines": "Every published line: balance sheet, P&L (year to date), loans",
    "institutions": "NRB short code, full name, group, NEPSE symbol",
    "kfi_quarterly": "Quarterly KFI per commercial bank: spread, NPL, CAR, CD ratio, base rate",
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "hf_data" / "hf_nrb"))
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)

    inst = institutions()
    symbols = {c: s for c, s in zip(inst["nrb_code"].to_pylist(), inst["symbol"].to_pylist()) if s}
    with_data = [(c, n, g, s) for c, n, g, s, f in zip(
        inst["nrb_code"].to_pylist(), inst["full_name"].to_pylist(), inst["group"].to_pylist(),
        inst["symbol"].to_pylist(), inst["first_period"].to_pylist()) if f]
    tables = {"bank_monthly": bank_monthly(with_data), "lines": lines(symbols), "institutions": inst,
              "kfi_quarterly": kfi_quarterly(symbols)}

    rows = []
    for name, t in tables.items():
        write(t, out / "data" / f"{name}.parquet")
        cfg = "default" if name == "bank_monthly" else name
        rows.append(f"| {cfg} | `data/{name}.parquet` | {t.num_rows:,} | {DESCR[name]} |")
        print(f"  {name:<14} {t.num_rows:>8,} rows")

    periods = sorted(set(tables["lines"]["period"].to_pylist()))
    if not periods:
        print("nrb: no data loaded yet; run manage.py sync_nrb_monthly first")
        return
    kq = sorted(set(tables["kfi_quarterly"]["period"].to_pylist()))
    (out / "README.md").write_text(CARD.format(
        table="\n".join(rows), repo=REPO_ID, n_months=len(periods), first=periods[0], last=periods[-1],
        first_label=month_label(periods[0]), last_label=month_label(periods[-1]),
        n_inst=len(with_data), kfi_quarters=len(kq), kfi_first=kq[0] if kq else "-",
        kfi_last=kq[-1] if kq else "-"), encoding="utf-8")
    print(f"nrb: {len(with_data)} institutions, {len(periods)} months {periods[0]} .. {periods[-1]}")

    if args.no_upload:
        return
    from huggingface_hub import HfApi
    api = HfApi()
    api.create_repo(REPO_ID, repo_type="dataset", exist_ok=True)
    print(f"uploading to datasets/{REPO_ID} as {api.whoami()['name']} ...")
    api.upload_folder(repo_id=REPO_ID, repo_type="dataset", folder_path=str(out),
                      allow_patterns=["README.md", "data/*.parquet"],
                      commit_message=f"NRB bank monthly: {len(periods)} months to {periods[-1]}")
    print("done: https://huggingface.co/datasets/" + REPO_ID)


if __name__ == "__main__":
    main()
