"""Store NRB's interest rates (T-bills, interbank, repo, auctions, policy, deposit and lending rates).

    python manage.py sync_nrb_rates           # last 60 days; full history for rates not stored yet
    python manage.py sync_nrb_rates --full    # re-read everything since 2007

About 80 small requests, one second apart. See services/nrb_rates.py.
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import nrb_rates


class Command(BaseCommand):
    help = "Download NRB short-term, policy and deposit/lending rates."

    def add_arguments(self, parser):
        parser.add_argument("--full", action="store_true", help="re-read the whole history")

    def handle(self, *args, **opts):
        try:
            stats = nrb_rates.sync(full=opts["full"], log=self.stdout.write)
        except nrb_rates.NrbRatesError as exc:
            raise CommandError(str(exc))
        self.stdout.write(f"NRB rates: {stats['rates']} checked, {stats['dates']} date(s) new or changed")
        for e in stats["errors"]:
            self.stdout.write(self.style.WARNING(f"  error {e}"))
        if stats["errors"]:
            raise CommandError(f"{len(stats['errors'])} rate(s) failed")
