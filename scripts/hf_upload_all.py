"""Upload the latest NEPSE data to every Hugging Face dataset in one go (seven datasets).

Usage (from the project root, with the venv):
    venv\\Scripts\\python scripts\\hf_upload_all.py                    # all seven datasets
    venv\\Scripts\\python scripts\\hf_upload_all.py --only indices prices

Each dataset has its own exporter (scripts/export_*_hf.py) that rebuilds the parquet
files from MySQL and uploads them; the Hub skips files whose bytes have not changed, so
running this often is cheap and creates no empty commits.

market_close_sync already pushes after each sync. This script is the safety net run by
the "NEPSE HF Upload 1700" task: it catches data that arrives after the 15:15 sync (for
example the index feed, which is often late) and any change to the financial-statement
or mutual-fund tables, which are filled by other jobs. Output goes to logs/hf_upload.log
via scripts/hf_upload_all.bat. Needs `hf auth login` (token stored for this Windows user)
or HF_TOKEN.

Exit code: 0 when every dataset uploaded (or was already current), 1 if any failed.
"""
import argparse
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# name -> (exporter script, Hugging Face dataset)
DATASETS = {
    "floorsheet": ("export_floorsheet_hf.py", "sandil716/Nepse_Floorsheet"),
    "indices": ("export_indices_hf.py", "sandil716/Index"),
    "prices": ("export_prices_hf.py", "sandil716/Price"),
    "financials": ("export_financials_hf.py", "sandil716/Financial_Financialstatement"),
    "mutualfund": ("export_mutualfund_hf.py", "sandil716/MutualFund"),
    "hydro": ("export_hydro_hf.py", "sandil716/Hydro_Research"),
    "nrb": ("export_nrb_hf.py", "sandil716/NRB_Bank_Monthly"),
}
TIMEOUT = 1800   # seconds per dataset; the floorsheet is the slow one


def run(name):
    script, repo = DATASETS[name]
    started = time.time()
    try:
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / script)], cwd=ROOT,
                           capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {TIMEOUT}s", time.time() - started
    lines = [l.strip() for l in (r.stdout + r.stderr).splitlines()
             if l.strip() and "skip (exists)" not in l and "UserWarning" not in l]
    if r.returncode != 0:
        return False, " | ".join(lines[-4:]) or f"exit {r.returncode}", time.time() - started
    unchanged = any("No files have been modified" in l for l in lines)
    detail = "already up to date" if unchanged else " | ".join(
        l for l in lines[-3:] if not l.startswith("uploading") and not l.startswith("done:"))
    return True, detail or "uploaded", time.time() - started


def status():
    """Print the newest trading day (and its row count) in each daily table."""
    import os
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
    import django
    django.setup()
    from django.db import connection
    checks = [("Floorsheet", "floorsheet_raw", "calculation_date"),
              ("Prices", "nepse_daily_stock_prices", "business_date"),
              ("Indices", "nepse_market_indices", "business_date")]
    with connection.cursor() as cur:
        for label, table, col in checks:
            cur.execute(f"SELECT MAX({col}) FROM {table}")
            day = cur.fetchone()[0]
            cur.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} = %s", [day])
            print(f"      {label:<11} {day}  ({cur.fetchone()[0]:,} rows that day)")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", nargs="+", choices=list(DATASETS), help="upload just these datasets")
    ap.add_argument("--status", action="store_true", help="only show the newest date in each table")
    args = ap.parse_args()
    if args.status:
        status()
        return 0
    names = args.only or list(DATASETS)

    print(f"[{datetime.now():%Y-%m-%d %H:%M}] Hugging Face upload: {', '.join(names)}", flush=True)
    failed = []
    for name in names:
        ok, detail, secs = run(name)
        mark = "OK  " if ok else "FAIL"
        print(f"  {mark} {name:<11} {secs:6.0f}s  {detail}", flush=True)
        if not ok:
            failed.append(name)
    print(f"  {'all done' if not failed else 'FAILED: ' + ', '.join(failed)}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
