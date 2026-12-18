"""Load NRB's monthly bank-wise statistics (balance sheet, P&L, loans).

    python manage.py sync_nrb_monthly              # newest list page (~10 months), new months only
    python manage.py sync_nrb_monthly --pages 4    # ~3 years of history
    python manage.py sync_nrb_monthly --force      # re-load months already stored
    python manage.py sync_nrb_monthly --no-check   # skip the funda.aurasrp cross-check

See services/nrb_monthly.py for the source and the parsing rules.
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import nrb_monthly as nrb


class Command(BaseCommand):
    help = "Download and load NRB 'Banking and Financial Statistics, Monthly' workbooks."

    def add_arguments(self, parser):
        parser.add_argument("--pages", type=int, default=1, help="list pages to scan (10 months each)")
        parser.add_argument("--force", action="store_true", help="re-load months already stored")
        parser.add_argument("--limit", type=int, default=None, help="load at most N months")
        parser.add_argument("--no-check", action="store_true", help="skip the funda cross-check")

    def handle(self, *args, **opts):
        try:
            stats = nrb.sync(pages=opts["pages"], force=opts["force"], limit=opts["limit"],
                             log=self.stdout.write)
        except nrb.NrbError as exc:
            raise CommandError(str(exc))
        self.stdout.write(f"NRB monthly: {len(stats['loaded'])} month(s) loaded "
                          f"of {stats['listed']} listed")
        for s in stats["skipped"]:
            self.stdout.write(f"  skipped {s}")
        for e in stats["errors"]:
            self.stdout.write(self.style.WARNING(f"  error {e}"))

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
        if stats["errors"]:
            raise CommandError(f"{len(stats['errors'])} month(s) failed")
