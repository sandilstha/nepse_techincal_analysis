"""Export all hydropower data (hydro desk) to the HF dataset sandil716/Hydro_Research.

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\export_hydro_hf.py              # export + upload
    venv\\Scripts\\python scripts\\export_hydro_hf.py --no-upload  # export only

Writes to --out (default: hf_data/hf_hydro/ in the project):
    data/plants.parquet          doed_hydro_plants: every DoED-licensed plant, location, river, MW
    data/companies.parquet       hydro desk summary per listed company (12-month generation, PLF, ...)
    data/energy_monthly.parquet  doed_hydro_energy_months: generation, revenue, royalty per plant-month
    data/royalty_years.parquet   doed_hydro_royalty_years: royalty receivable / received / due per FY
    data/research.parquet        hydro_company_research with desk edits applied (+ my_notes)
    data/disruptions.parquet     hydro_disruptions: production drops / stoppages per plant-month
    data/nea_energy_days.parquet nea_energy_days: NEA daily energy balance
    grid/power_grid.json         transmission lines + substations (OpenStreetMap, ODbL)
    README.md                    dataset card, one config per table
Small tables, rebuilt in full each run; the Hub skips files whose bytes are unchanged.

Plant locations: DoED coordinates where the DoED record has them (location_source "doed");
else the Nepal Hydropower Portal (Niti Foundation / NAXA) point ("naxa"); else the plant is
placed in the district DoED gives ("district", approximate). Checked
against every DoED record on 2026-12-07; corrections where DoED is wrong or silent are in
LOCATION_FIXES below ("fixed"). The raw DoED address is not exported: for some plants it
holds junk test strings saved in DoED's own database.
Upload needs `hf auth login` or HF_TOKEN.
"""
import argparse
import json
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

from core_analysis.services import doed_hydro  # noqa: E402

REPO_ID = "sandil716/Hydro_Research"

# doed_id -> (district, lat, lon, note). lat/lon None = district-level (approximate).
LOCATION_FIXES = {
    105: ("Solukhumbu", None, None, "DoED district field says Sankhuwasabha, but its municipality (Garma, Salleri) is in Solukhumbu"),
    63: ("Lalitpur", None, None, "DoED gives no district; Lalitpur per nwrmap"),
    64: ("Lalitpur", None, None, "DoED gives no district; Lalitpur per Wikipedia / nwrmap"),
    72: ("Mustang", 28.7089, 83.6478, "DoED gives only a Kathmandu office address; Mustang (Tukuche) per Wikipedia / Kathmandu Post"),
    73: ("Ramechhap", None, None, "DoED gives only a Kathmandu office address; Ramechhap per Wikipedia"),
    74: ("Kaski", 28.3333, 84.0, "DoED gives only a Kathmandu office address; Kaski (Sardikhola) per Wikipedia"),
}

F, S, I, B = pa.float64(), pa.string(), pa.int64(), pa.bool_()


def q(sql, params=None):
    with connection.cursor() as cur:
        cur.execute(sql, params or [])
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def table(rows, spec):
    data = {}
    for name, typ in spec:
        vals = [r.get(name) for r in rows]
        if typ == F:
            vals = [None if v is None or v == "" else float(v) for v in vals]
        elif typ == I:
            vals = [None if v is None or v == "" else int(v) for v in vals]
        elif typ == S:
            vals = [None if v is None or v == "" else str(v) for v in vals]
        elif typ == B:
            vals = [None if v is None else bool(v) for v in vals]
        data[name] = vals
    return pa.table(data, schema=pa.schema(spec))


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


def plants():
    cents = doed_hydro._centroids()
    rows = q("""SELECT doed_id, license_no, name AS plant, company_name AS company, symbol, river,
                       capacity_kw, district, province, municipality, lat, lon, loc_source, coords_raw,
                       issue_date_bs, cod_bs, validity_bs
                FROM doed_hydro_plants ORDER BY doed_id""")
    for r in rows:
        r["capacity_mw"] = round((r["capacity_kw"] or 0) / 1000, 3)
        r["location_source"] = r["loc_source"] or None
        r["location_note"] = None
        r["doed_coords_raw"] = None if (r["coords_raw"] or "").startswith("39.7817") else r["coords_raw"]
        # A fix only stands in for a missing point: DoED or naxa coordinates win.
        fix = LOCATION_FIXES.get(r["doed_id"]) if r["loc_source"] not in ("doed", "naxa") else None
        if fix:
            dist, la, lo, note = fix
            c = cents.get(dist) or {}
            r["district"] = dist
            r["province"] = c.get("province") or r["province"]
            r["lat"] = la if la is not None else c.get("lat")
            r["lon"] = lo if lo is not None else c.get("lon")
            r["location_source"] = "fixed"
            r["location_note"] = note
        elif r["loc_source"] == "district":
            r["location_note"] = "DoED record has no coordinates; point is the district location (approximate)"
        elif r["loc_source"] == "naxa":
            r["location_note"] = "DoED record has no usable coordinates; point from the Nepal Hydropower Portal (Niti Foundation / NAXA)"
    spec = [("doed_id", I), ("license_no", S), ("plant", S), ("company", S), ("symbol", S), ("river", S),
            ("capacity_mw", F), ("district", S), ("province", S), ("municipality", S), ("lat", F), ("lon", F),
            ("location_source", S), ("location_note", S), ("doed_coords_raw", S),
            ("issue_date_bs", S), ("cod_bs", S), ("validity_bs", S)]
    return table(rows, spec)


def energy_monthly():
    rows = q("""SELECT e.plant_id AS doed_id, p.name AS plant, p.symbol, e.fiscal_year, e.doed_label, e.bs_year, e.bs_month,
                       e.metered_kwh, e.additional_kwh, e.total_kwh, e.rate, e.revenue, e.royalty_chargeable,
                       e.royalty, e.remarks
                FROM doed_hydro_energy_months e JOIN doed_hydro_plants p ON p.doed_id = e.plant_id
                ORDER BY e.plant_id, e.bs_year, e.bs_month""")
    for r in rows:
        # DoED's 13th row of a fiscal year ("2082/13") is a year-end adjustment (royalty
        # corrections, back-billed energy), not a calendar month: keep it, but label it so.
        if r["bs_month"] == doed_hydro.ADJUSTMENT_MONTH:   # stored as month 13 of the FY's closing year
            r["row_type"] = "year_end_adjustment"
            r["month_bs"], r["approx_ad_month"] = None, None
        else:
            r["row_type"] = "month"
            r["month_bs"] = f"{r['bs_year']}-{r['bs_month']:02d}"
            r["approx_ad_month"] = f"{doed_hydro.bs_to_ad(r['bs_year'], r['bs_month']):%Y-%m}"
        r["gwh"] = None if r["total_kwh"] is None else round(r["total_kwh"] / 1e6, 6)
    spec = [("doed_id", I), ("plant", S), ("symbol", S), ("fiscal_year", S), ("row_type", S), ("bs_year", I), ("bs_month", I),
            ("month_bs", S), ("approx_ad_month", S), ("metered_kwh", F), ("additional_kwh", F), ("total_kwh", F),
            ("gwh", F), ("rate", F), ("revenue", F), ("royalty_chargeable", F), ("royalty", F), ("remarks", S)]
    return table(rows, spec)


def royalty_years():
    rows = q("""SELECT r.plant_id AS doed_id, p.name AS plant, p.symbol, r.fiscal_year,
                       r.prev_balance, r.receivable, r.received, r.due
                FROM doed_hydro_royalty_years r JOIN doed_hydro_plants p ON p.doed_id = r.plant_id
                ORDER BY r.plant_id, r.fiscal_year""")
    spec = [("doed_id", I), ("plant", S), ("symbol", S), ("fiscal_year", S), ("prev_balance", F),
            ("receivable", F), ("received", F), ("due", F)]
    return table(rows, spec)


def companies():
    rows = doed_hydro.build_hydro_desk().get("companies", [])
    spec = [("symbol", S), ("name", S), ("plants", I), ("plant_names", S), ("mw", F), ("gen12_gwh", F),
            ("rev12_m", F), ("plf", F), ("yoy", F), ("tariff", F), ("royalty_rate", F), ("step_up_in", F),
            ("license_left", F), ("latest", S), ("stale", B), ("flag", S), ("royalty_paid", F),
            ("royalty_due_m", F), ("royalty_arrears", B), ("price", F), ("chg30", F), ("grade", S), ("signal", S)]
    return table(rows, spec)


def research():
    from core_analysis.hydro_views import _research_rows
    rows = _research_rows()
    for r in rows:
        r["edited_fields"] = ", ".join(r.get("edited") or []) or None
    spec = [("symbol", S), ("company", S), ("review_priority", S), ("risk_tags", S), ("capacity_mw", F),
            ("project_stage", S), ("contracted_gwh", F), ("energy_basis", S), ("issuer_rating", S),
            ("rating_band", S), ("rating_agency", S), ("rating_date", S), ("direct_projects", S),
            ("investments", S), ("construction_progress", S), ("watchouts", S), ("promoters", S),
            ("my_notes", S), ("edited_fields", S), ("synced_at", S)]
    return table(rows, spec)


def disruptions():
    rows = doed_hydro.disruption_rows()
    for r in rows:
        r["doed_id"] = r["plant_id"]
        r["month_bs"] = r["ym"].replace("/", "-")
        r["month_label"] = r["label"]
        r["approx_ad_month"] = r["ad"]
        r["dry_season"] = r["dry"]
    spec = [("doed_id", I), ("symbol", S), ("plant", S), ("company", S), ("mw", F), ("month_bs", S),
            ("month_label", S), ("approx_ad_month", S), ("dry_season", B), ("kind", S), ("gwh", F),
            ("prev_gwh", F), ("yoy_pct", F), ("revenue_m", F), ("prev_revenue_m", F), ("revenue_loss_m", F),
            ("cause", S)]
    return table(rows, spec)


def nea_energy():
    rows = q("""SELECT published_on, nea_mwh, nea_subsidiary_mwh, ipp_mwh, import_mwh, export_mwh,
                       interruption_mwh, total_demand_mwh, national_demand_mwh, total_peak_mw, national_peak_mw
                FROM nea_energy_days ORDER BY published_on""")
    spec = [("published_on", pa.date32())] + [(k, F) for k in (
        "nea_mwh", "nea_subsidiary_mwh", "ipp_mwh", "import_mwh", "export_mwh", "interruption_mwh",
        "total_demand_mwh", "national_demand_mwh", "total_peak_mw", "national_peak_mw")]
    data = {"published_on": [r["published_on"] for r in rows]}
    for k, _ in spec[1:]:
        data[k] = [None if r[k] is None else float(r[k]) for r in rows]
    return pa.table(data, schema=pa.schema(spec))


CARD = """---
license: other
pretty_name: NEPSE Hydropower Research
task_categories:
- tabular-classification
- time-series-forecasting
tags:
- finance
- nepse
- nepal
- hydropower
- energy
configs:
- config_name: default
  data_files: "data/plants.parquet"
- config_name: companies
  data_files: "data/companies.parquet"
- config_name: energy_monthly
  data_files: "data/energy_monthly.parquet"
- config_name: royalty_years
  data_files: "data/royalty_years.parquet"
- config_name: research
  data_files: "data/research.parquet"
- config_name: disruptions
  data_files: "data/disruptions.parquet"
- config_name: nea_energy_days
  data_files: "data/nea_energy_days.parquet"
---

# NEPSE Hydropower Research

Hydropower plants licensed by Nepal's Department of Electricity Development (DoED), their
monthly generation and royalty, the listed hydropower companies that own them, analyst
research notes, production disruptions and NEA's daily energy balance.

| config | file | rows | contents |
|---|---|---|---|
{table}

- Months are Nepali (Bikram Sambat). `month_bs` = `2083-04`; `approx_ad_month` is within a few days.
- `energy_monthly.row_type`: `month`, or `year_end_adjustment` for DoED's 13th row of a fiscal year
  (royalty corrections and back-billed energy; `bs_month` = 13, `bs_year` = the year the fiscal year ends, no `month_bs`). Exclude these when
  you want calendar months only; include them for fiscal-year totals.
- Energy in kWh (and `gwh`); money in NPR (`revenue`, `royalty`) or NPR millions (`*_m`).
- `grid/power_grid.json`: transmission lines and substations from OpenStreetMap
  (© OpenStreetMap contributors, ODbL 1.0).

**Plant locations** (`plants`): `location_source` = `doed` (DoED coordinates, {n_doed} plants),
`naxa` (DoED gives no usable coordinates; point from the Nepal Hydropower Portal datasets table,
a DoED-derived snapshot, {n_naxa} plants), `fixed` (corrected from DoED's own municipality field
or web sources, {n_fix} plants; see `location_note`) or `district` (no coordinates anywhere;
placed at the district, approximate, {n_dist} plants). Checked against every DoED record on
2026-12-10. naxa points agree with DoED's own coordinates where both exist (35 of 36 within 2 km).
Portal data: Nepal Hydropower Portal (https://hydro.naxa.com.np), Niti Foundation, developed by
NAXA, supported by The Asia Foundation, UK Aid and Development Initiatives.

**companies**: the hydro desk's per-company summary: 12-month generation (`gen12_gwh`),
revenue (`rev12_m`), plant load factor (`plf`), year-on-year change, tariff, royalty status,
latest price and 30-day change, and the desk's own `grade` / `signal`.

**disruptions**: months where a plant's DoED generation fell sharply versus the same month last
year (`drop`) or went to zero (`stopped`). `cause` is filled in by hand and is often empty.

```python
import pandas as pd
base = "hf://datasets/{repo}/data/"
plants = pd.read_parquet(base + "plants.parquet")
energy = pd.read_parquet(base + "energy_monthly.parquet")
energy[energy.symbol == "UPPER"].groupby("fiscal_year").gwh.sum()
```

REST API (no login):

```
https://datasets-server.huggingface.co/filter?dataset={repo}&config=companies&split=train&where="symbol"='UPPER'
```

Companion datasets: [floorsheet](https://huggingface.co/datasets/sandil716/Nepse_Floorsheet),
[prices](https://huggingface.co/datasets/sandil716/Price), [indices](https://huggingface.co/datasets/sandil716/Index),
[financial statements](https://huggingface.co/datasets/sandil716/Financial_Financialstatement),
[mutual funds](https://huggingface.co/datasets/sandil716/MutualFund).
"""

DESCR = {
    "plants": "DoED-licensed plants: licence, company, symbol, river, MW, district, location",
    "companies": "Hydro desk summary per listed company",
    "energy_monthly": "Generation, revenue and royalty per plant per month",
    "royalty_years": "Royalty receivable / received / due per plant per fiscal year",
    "research": "Analyst research sheet (ratings, projects, watchouts) with desk edits",
    "disruptions": "Production drops and stoppages per plant-month",
    "nea_energy_days": "NEA daily energy balance (demand, IPP, import, export)",
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "hf_data" / "hf_hydro"))
    ap.add_argument("--no-upload", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)

    tables = {"plants": plants(), "companies": companies(), "energy_monthly": energy_monthly(),
              "royalty_years": royalty_years(), "research": research(), "disruptions": disruptions(),
              "nea_energy_days": nea_energy()}
    lines = []
    for name, t in tables.items():
        write(t, out / "data" / f"{name}.parquet")
        cfg = "default" if name == "plants" else name
        lines.append(f"| {cfg} | `data/{name}.parquet` | {t.num_rows:,} | {DESCR[name]} |")
        print(f"  {name:<16} {t.num_rows:>7,} rows")

    grid = ROOT / "core_analysis" / "data" / "power_grid.json"
    if grid.exists():
        (out / "grid").mkdir(parents=True, exist_ok=True)
        (out / "grid" / "power_grid.json").write_bytes(grid.read_bytes())

    src = tables["plants"]["location_source"].to_pylist()
    (out / "README.md").write_text(CARD.format(
        table="\n".join(lines), repo=REPO_ID, n_doed=src.count("doed"), n_dist=src.count("district"),
        n_fix=src.count("fixed"), n_naxa=src.count("naxa")), encoding="utf-8")
    latest = max((m for m in tables["energy_monthly"]["month_bs"].to_pylist() if m), default="-")
    print(f"hydro: {tables['plants'].num_rows} plants, {tables['companies'].num_rows} companies, "
          f"energy to BS {latest}")

    if args.no_upload:
        return
    from huggingface_hub import HfApi
    api = HfApi()
    api.create_repo(REPO_ID, repo_type="dataset", exist_ok=True)
    print(f"uploading to datasets/{REPO_ID} as {api.whoami()['name']} ...")
    api.upload_folder(repo_id=REPO_ID, repo_type="dataset", folder_path=str(out),
                      allow_patterns=["README.md", "data/*.parquet", "grid/*.json"],
                      commit_message=f"Hydro research: {tables['plants'].num_rows} plants, energy to BS {latest}")
    print("done: https://huggingface.co/datasets/" + REPO_ID)


if __name__ == "__main__":
    main()
