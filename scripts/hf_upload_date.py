"""Upload ONE trading day's data to Hugging Face (floorsheet, prices, indices).

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\hf_upload_date.py                     # latest day in the database
    venv\\Scripts\\python scripts\\hf_upload_date.py --date 2026-12-07
    venv\\Scripts\\python scripts\\hf_upload_date.py --date 2026-12-07 --only indices

For the chosen day, each dataset is uploaded only if the database holds rows for that
day; otherwise it is skipped (e.g. the index feed has not delivered yet). Only the files
that contain the day are rebuilt and sent:

    floorsheet  data/YYYY/YYYY-MM.parquet + summary/YYYY/YYYY-MM.parquet (that month)
    prices      data/prices.parquet          (one file holds every day)
    indices     data/indices.parquet         (one file holds every day)

plus each dataset's README (its date range/row counts). Hugging Face stores files in
chunks and transfers only changed chunks, so little more than the new day is sent. The
commit message names the day. Financial statements and mutual funds are not daily data;
use scripts/hf_upload_all.py for those.

Needs `hf auth login` (token stored for this Windows user) or HF_TOKEN.
Exit code: 0 if every dataset uploaded or was skipped cleanly, 1 if any upload failed.
"""
import argparse
import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import pyarrow.compute as pc
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
import django  # noqa: E402

django.setup()
from django.db import connection  # noqa: E402

# name -> (table, date column, HF repo, local export folder)
DATASETS = {
    "floorsheet": ("floorsheet_raw", "calculation_date", "sandil716/Nepse_Floorsheet", ROOT / "hf_data" / "hf_floorsheet"),
    "prices": ("nepse_daily_stock_prices", "business_date", "sandil716/Price", ROOT / "hf_data" / "hf_price"),
    "indices": ("nepse_market_indices", "business_date", "sandil716/Index", ROOT / "hf_data" / "hf_index"),
}


def rows_on(table, col, day):
    with connection.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} = %s", [day])
        return cur.fetchone()[0]


def latest_day():
    with connection.cursor() as cur:
        days = []
        for table, col, _, _ in DATASETS.values():
            cur.execute(f"SELECT MAX({col}) FROM {table}")
            days.append(cur.fetchone()[0])
    return max(d for d in days if d)


def rows_in_file(path, col, day):
    t = pq.read_table(path, columns=[col])
    return int(pc.sum(pc.equal(t[col], day)).as_py() or 0)


def build_floorsheet(day, out):
    """Rebuild only the month that contains `day` (trades + daily summary) and the card."""
    import export_floorsheet_hf as fx
    rel = f"data/{day.year}/{day.year}-{day.month:02d}.parquet"
    n = fx.export_month(day.year, day.month, out / rel)
    with connection.cursor() as cur:
        cur.execute("SELECT MIN(calculation_date), MAX(calculation_date), COUNT(DISTINCT calculation_date) FROM floorsheet_raw")
        first, last, days = cur.fetchone()
    total = sum(pq.ParquetFile(p).metadata.num_rows for p in out.glob("data/*/*.parquet"))
    (out / "README.md").write_text(fx.CARD.format(start=first, end=last, days=days, rows=total, repo=fx.REPO_ID),
                                   encoding="utf-8")
    summ = f"summary/{day.year}/{day.year}-{day.month:02d}.parquet"
    return [rel, summ, "README.md"], out / rel, "business_date", n


def build_with_exporter(script, rel, col, out):
    """Prices / indices are one file each: rebuild locally with the exporter, no upload."""
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / script), "--no-upload"], cwd=ROOT,
                       capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        raise RuntimeError((r.stdout + r.stderr).strip().splitlines()[-1])
    return [rel, "README.md"], out / rel, col, None


def upload(repo, out, files, message):
    from huggingface_hub import HfApi
    from huggingface_hub.utils import logging as hf_logging
    hf_logging.set_verbosity_error()   # the 'No files have been modified' notice; we report it ourselves
    api = HfApi()
    before = api.list_repo_commits(repo, repo_type="dataset")[0].commit_id
    api.upload_folder(repo_id=repo, repo_type="dataset", folder_path=str(out),
                      allow_patterns=files, commit_message=message)
    after = api.list_repo_commits(repo, repo_type="dataset")[0].commit_id
    return after != before


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", help="trading day YYYY-MM-DD (default: latest day in the database)")
    ap.add_argument("--only", nargs="+", choices=list(DATASETS))
    args = ap.parse_args()
    day = date.fromisoformat(args.date) if args.date else latest_day()
    print(f"Hugging Face upload for {day}:", flush=True)

    failed = False
    for name in args.only or list(DATASETS):
        table, col, repo, out = DATASETS[name]
        n_db = rows_on(table, col, day)
        if not n_db:
            print(f"  SKIP {name:<11} no {name} rows for {day} in the database yet", flush=True)
            continue
        try:
            if name == "floorsheet":
                files, path, fcol, _ = build_floorsheet(day, out)
            elif name == "prices":
                files, path, fcol, _ = build_with_exporter("export_prices_hf.py", "data/prices.parquet", "date", out)
            else:
                files, path, fcol, _ = build_with_exporter("export_indices_hf.py", "data/indices.parquet", "date", out)
            n_file = rows_in_file(path, fcol, day)
            if n_file != n_db:
                raise RuntimeError(f"file has {n_file:,} rows for {day} but the database has {n_db:,}")
            changed = upload(repo, out, files, f"{name.capitalize()} {day} ({n_db:,} rows)")
            note = "uploaded" if changed else "already on Hugging Face (no change)"
            print(f"  OK   {name:<11} {n_db:>7,} rows for {day} - {note} ({', '.join(files[:-1])})", flush=True)
        except Exception as exc:
            failed = True
            print(f"  FAIL {name:<11} {exc}", flush=True)
    print("  done" if not failed else "  some uploads FAILED", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
