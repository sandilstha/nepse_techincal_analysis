"""sync_lockins - store promoter / MF lock-in periods in the promoter_lockins table.

    python manage.py sync_lockins            # fetch + store, then list expiries in the next 90 days
    python manage.py sync_lockins --days 180 # longer look-ahead in the summary
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import lockins


class Command(BaseCommand):
    help = "Sync promoter / MF lock-in periods (Hathway Stock lock-ins page) into promoter_lockins."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=90,
                            help="Look-ahead for the 'ending soon' summary (default 90).")

    def handle(self, *args, **opts):
        try:
            res = lockins.sync(log=self.stdout.write)
        except Exception as e:  # network error or page layout changed
            raise CommandError(f"lock-in sync failed: {e}")
        for kind, label in (("promoter", "Promoter"), ("mf", "MF & others")):
            rows = lockins.upcoming(days=opts["days"], kind=kind)
            self.stdout.write(f"{label} lock-ins ending within {opts['days']} days: {len(rows)}")
            for r in rows:
                pct = f", {r['locked_pct']}% of shares" if kind == "promoter" and r["locked_pct"] else ""
                self.stdout.write(f"  {r['symbol']:<8} {r['ends']} ({r['ends_bs']})  in {r['days_left']} days{pct}")
        self.stdout.write(self.style.SUCCESS(f"done: {res['rows']} companies, {res['new']} new"))
