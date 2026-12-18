"""Load NRB bank data: monthly bank-wise statistics + quarterly Key Financial Indicators.

    python manage.py sync_nrb_monthly                  # newest list pages, new files only
    python manage.py sync_nrb_monthly --pages 4        # ~3 years of monthly history
    python manage.py sync_nrb_monthly --kfi-pages 2    # ~5 years of quarterly KFI (spread, NPL, CAR)
    python manage.py sync_nrb_monthly --force          # re-load files already stored
    python manage.py sync_nrb_monthly --no-check       # skip the funda.aurasrp cross-checks
    python manage.py sync_nrb_monthly --skip-kfi       # monthly statistics only

See services/nrb_monthly.py and services/nrb_kfi.py for the sources and parsing rules.
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import nrb_kfi as kfi
from core_analysis.services import nrb_monthly as nrb


class Command(BaseCommand):
    help = "Download and load NRB monthly bank statistics and quarterly Key Financial Indicators."

    def add_arguments(self, parser):
        parser.add_argument("--pages", type=int, default=1, help="monthly list pages to scan (10 months each)")
        parser.add_argument("--kfi-pages", type=int, default=1, help="KFI list pages to scan (~20 quarters each)")
        parser.add_argument("--force", action="store_true", help="re-load files already stored")
        parser.add_argument("--limit", type=int, default=None, help="load at most N files of each kind")
        parser.add_argument("--no-check", action="store_true", help="skip the funda cross-checks")
        parser.add_argument("--skip-kfi", action="store_true", help="monthly statistics only")
        parser.add_argument("--skip-monthly", action="store_true", help="quarterly KFI only")

    def handle(self, *args, **opts):
        failed = 0
        if not opts["skip_monthly"]:
            failed += self._monthly(opts)
        if not opts["skip_kfi"]:
            failed += self._kfi(opts)
        if failed:
            raise CommandError(f"{failed} file(s) failed")

    def _report(self, label, stats):
        self.stdout.write(f"{label}: {len(stats['loaded'])} loaded of {stats['listed']} listed")
        for s in stats["skipped"]:
            self.stdout.write(f"  skipped {s}")
        for e in stats["errors"]:
            self.stdout.write(self.style.WARNING(f"  error {e}"))

    def _monthly(self, opts):
        try:
            stats = nrb.sync(pages=opts["pages"], force=opts["force"], limit=opts["limit"],
                             log=self.stdout.write)
        except nrb.NrbError as exc:
            self.stdout.write(self.style.ERROR(f"NRB monthly: {exc}"))
            return 1
        self._report("NRB monthly", stats)
        if not opts["no_check"] and stats["loaded"]:
            res = nrb.crosscheck(max(stats["loaded"]))
            if not res or not res["compared"]:
                self.stdout.write("  cross-check: funda.aurasrp had nothing to compare")
            else:
                bad = res["mismatches"]
                msg = (f"  cross-check NIMB {res['period']} vs funda.aurasrp: "
                       f"{res['compared']} lines compared, {len(bad)} differ")
                self.stdout.write(self.style.ERROR(msg) if bad else msg)
                for sheet, path, ours, theirs in bad[:10]:
                    self.stdout.write(f"    {sheet} {path}: ours {ours:,.4f} funda {theirs:,.4f}")
        return len(stats["errors"])

    def _kfi(self, opts):
        try:
            stats = kfi.sync(pages=opts["kfi_pages"], force=opts["force"], limit=opts["limit"],
                             log=self.stdout.write)
        except nrb.NrbError as exc:
            self.stdout.write(self.style.ERROR(f"NRB KFI: {exc}"))
            return 1
        self._report("NRB KFI (quarterly)", stats)
        if not opts["no_check"] and stats["loaded"]:
            res = kfi.crosscheck(max(stats["loaded"]))
            if not res or not res["compared"]:
                self.stdout.write("  cross-check: funda.aurasrp had nothing to compare")
            else:
                bad = res["mismatches"]
                msg = (f"  cross-check NIMB {res['period']} (funda {res['funda_quarter']}): "
                       f"{res['compared']} ratios compared, {len(bad)} differ")
                self.stdout.write(self.style.ERROR(msg) if bad else msg)
                for metric, ours, theirs in bad:
                    self.stdout.write(f"    {metric}: ours {ours} funda {theirs}")
        return len(stats["errors"])
