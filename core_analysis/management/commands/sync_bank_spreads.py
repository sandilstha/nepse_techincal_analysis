"""Read each bank's monthly interest spread and base rate from its own site; gaps from bankstatsnepal.com.

    python manage.py sync_bank_spreads              # every bank whose site allows it (~1 minute)
    python manage.py sync_bank_spreads NMB SANIMA   # only these

Links and hand-entered months: admin -> Bank spread sources / Bank spreads. See services/bank_spreads.py.
"""
from django.core.management.base import BaseCommand, CommandError

from core_analysis.services import bank_spreads


class Command(BaseCommand):
    help = "Update the banks' monthly interest spread and base rate."

    def add_arguments(self, parser):
        parser.add_argument("symbols", nargs="*")

    def handle(self, *args, **opts):
        stats = bank_spreads.sync({s.upper() for s in opts["symbols"]}, log=self.stdout.write)
        self.stdout.write(f"Bank spreads: {stats['changed']} month(s) new or changed, {stats['manual']} added by hand list, "
                          f"{stats.get('backup', 0)} filled from the backup site")
        if stats["errors"]:
            raise CommandError("; ".join(stats["errors"]))
