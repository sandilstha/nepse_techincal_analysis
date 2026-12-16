"""Full backup for moving the platform to another PC: both MySQL databases + project code in ONE zip.

    venv\\Scripts\\python.exe scripts\\full_backup.py                 (saves to D:\\nepse_backup)
    venv\\Scripts\\python.exe scripts\\full_backup.py --out E:\\backup
    or just double-click scripts\\full_backup.bat

Unlike db_export.py (default database only, floorsheet rows optional), this includes everything:
nepse_database + nepse_data with all rows, plus the code, .env and data files. venv, staticfiles
and __pycache__ are left out because they are rebuilt on the new PC. mysqldump is streamed straight
into the zip, so no large .sql file is written to disk. About 2.3 GB / 10 minutes as of Nov 2026.
"""
import argparse
import datetime as dt
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
DATABASES = ["nepse_database", "nepse_data"]
SKIP_DIRS = {"venv", ".venv", "__pycache__", "staticfiles", ".tmp-breadth-profile"}

README = """NEPSE Analytics Platform - full backup ({stamp})

Contents
  database/nepse_full.sql  - MySQL databases: {dbs}
  project/                 - code, .env, migrations (venv and staticfiles left out)

Restore on the other PC
  1. Install MySQL 8.0 and Python 3.13.
  2. Unzip this file, e.g. to D:\\nepse_restore
  3. Load the databases (creates them; takes 20-40 minutes):
       cmd /c "\\"C:\\Program Files\\MySQL\\MySQL Server 8.0\\bin\\mysql.exe\\" -u root -p < D:\\nepse_restore\\database\\nepse_full.sql"
  4. Copy project\\ to e.g. Desktop\\nepse_analytics_platform, then in that folder:
       python -m venv venv
       venv\\Scripts\\activate
       pip install -r requirements.txt
       python manage.py collectstatic --noinput
       python manage.py runserver 0.0.0.0:8501
  5. If that PC's MySQL password differs, edit DB_PASSWORD in project\\.env
  6. NEPSE-API (live floorsheet, live prices for Bulk Kitta and Index Contributors):
       double-click project\\NEPSE-API\\run_server.bat  (creates its own .venv the first time,
       then serves http://127.0.0.1:7000). Its live data is in NEPSE-API\\data\\.
  7. Scheduled tasks: in the project folder, from PowerShell as the user who will be logged in:
       powershell -ExecutionPolicy Bypass -File scripts\\register_sync_tasks.ps1
     (post-close syncs, live floorsheet 10:45-15:05, NEPSE-API server 10:40, weekly
     reference sync, ...). Tasks run only while that user is logged in.
  8. Public site (optional): install Docker Desktop, then in the project folder
       docker compose -f docker-compose.nepwatch.yml up -d --build
     and install the Cloudflare tunnel service (cloudflared) with a NEW tunnel token.
  9. Hugging Face uploads: run  hf auth login  once with your token.

Keep this file private: project\\.env contains passwords.
"""


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default=r"D:\nepse_backup", help="folder for the zip (default D:\\nepse_backup)")
    args = ap.parse_args()

    os.chdir(PROJECT)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nepse_project.settings")
    import django
    django.setup()
    from django.conf import settings
    from scripts.db_export import find_mysqldump

    db = settings.DATABASES["default"]
    exe = find_mysqldump()
    if not exe:
        sys.exit("mysqldump.exe not found - install MySQL Server or add its bin folder to PATH.")

    stamp = dt.date.today().isoformat()
    out = Path(args.out) / f"nepse_full_backup_{stamp}.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_suffix(".zip.partial")
    t0 = time.time()
    print(f"Writing {out}")

    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
        z.writestr("README_RESTORE.txt", README.format(stamp=stamp, dbs=", ".join(DATABASES)))
        n = 0
        for root, dirs, files in os.walk(PROJECT):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for f in files:
                p = Path(root) / f
                if f.endswith((".pyc", ".partial")) or p.resolve() == partial.resolve():
                    continue
                try:
                    z.write(p, "project/" + p.relative_to(PROJECT).as_posix())
                    n += 1
                except OSError as e:
                    print(f"  skipped {p}: {e}")
        print(f"Project files: {n}", flush=True)

        env = dict(os.environ, MYSQL_PWD=db.get("PASSWORD") or "")
        cmd = [exe, "-u", db["USER"], "-h", db.get("HOST") or "127.0.0.1", "-P", str(db.get("PORT") or 3306),
               "--single-transaction", "--quick", "--routines", "--triggers", "--events", "--no-tablespaces",
               "--hex-blob", "--default-character-set=utf8mb4", "--databases", *DATABASES]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        written = 0
        with z.open("database/nepse_full.sql", "w", force_zip64=True) as dst:
            while chunk := proc.stdout.read(8 << 20):
                dst.write(chunk)
                before, written = written, written + len(chunk)
                if written >> 30 != before >> 30:
                    print(f"  database: {written / 2**30:.0f} GB dumped ({(time.time() - t0) / 60:.0f} min)", flush=True)
        err = proc.stderr.read().decode(errors="replace").strip()
        if proc.wait() != 0:
            partial.unlink(missing_ok=True)
            sys.exit(f"mysqldump failed: {err}")

    partial.replace(out)
    print(f"DONE  {out}\n  database {written / 2**30:.1f} GB -> zip {out.stat().st_size / 2**30:.1f} GB "
          f"in {(time.time() - t0) / 60:.0f} min")


if __name__ == "__main__":
    main()
